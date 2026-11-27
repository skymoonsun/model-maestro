"""The path a request tried, and when a group may fall back to another member.

Bug 1: when a request failed over across nodes and group members, the client
only saw the error of the LAST attempt. The original cause (say, a 429 on the
first node) was lost and the final message pointed at a model the caller
never asked for.

Bug 2: a model requested directly by name fell back to the other members of
any group it happened to belong to — silently answering with a different,
often more expensive, model than the one requested.
"""

import pytest
from fastapi import HTTPException

from app import proxy
from app.services import attempt_trail as at


@pytest.fixture(autouse=True)
def _isolated_trail():
    """The trail lives in ContextVars; keep it from leaking between sync tests."""
    t1, t2 = at._trail_ctx.set(None), at._names_ctx.set(None)
    yield
    at._trail_ctx.reset(t1)
    at._names_ctx.reset(t2)


def _two_attempts():
    at.start()
    at.note_node("http://host.docker.internal:11434", "Local Ollama")
    at.record_upstream("glm-5.3-flash:cloud", "http://host.docker.internal:11434", 429, "weekly\nlimit")
    at.record_upstream("glm-5.3-flash:cloud", "https://api.example.com/v1", 503, "overloaded")


def test_summary_names_nodes_and_keeps_order():
    _two_attempts()

    assert at.summary() == (
        "Tried: glm-5.3-flash:cloud @ Local Ollama → 429 (weekly limit); "
        "glm-5.3-flash:cloud @ api.example.com/v1 → 503 (overloaded)"
    )


def test_single_attempt_has_no_summary():
    at.start()
    at.record_upstream("m", "http://a", 500, "x")

    assert at.summary() is None
    assert at.with_summary("err") == "err"


def test_nothing_is_recorded_outside_a_request():
    at.record_upstream("m", "http://a", 500, "x")
    at.record_upstream("m", "http://b", 500, "x")

    assert at.entries() == []
    assert at.summary() is None


def test_repeated_attempts_are_counted_once():
    _two_attempts()
    at.record_upstream("glm-5.3-flash:cloud", "http://host.docker.internal:11434", 429, "weekly limit")

    summary = at.summary()

    assert summary.count("Local Ollama") == 1
    assert "×2" in summary


def test_trail_is_bounded():
    at.start()
    for i in range(100):
        at.record_upstream("m", f"http://node-{i}", 500, "x" * 500)

    assert len(at.entries()) == 16
    assert len(at.summary()) <= 700


def test_error_body_gets_the_path_once():
    _two_attempts()

    body = at.annotate_error_body({"error": {"message": "upstream error", "code": 503}})
    again = at.annotate_error_body(body)

    assert body["error"]["message"].startswith("upstream error Tried: ")
    assert len(body["error"]["attempts"]) == 2
    assert body["error"]["code"] == 503
    assert again["error"]["message"].count("Tried:") == 1


@pytest.mark.asyncio
async def test_final_http_error_gets_the_path(monkeypatch):
    async def inner(self, **kw):
        at.record_upstream("m", "http://a", 502, "bad gateway")
        at.record_upstream("m", "http://b", 503, "down")
        raise HTTPException(status_code=503, detail="Ollama error: down")

    monkeypatch.setattr(proxy.OllamaProxy, "_proxy_request_inner", inner, raising=False)

    with pytest.raises(HTTPException) as ei:
        await proxy.ollama_proxy.proxy_request(
            method="POST", endpoint="/v1/chat/completions", data={"model": "m"},
        )

    assert ei.value.status_code == 503
    assert ei.value.detail.startswith("Ollama error: down Tried: m @ a → 502")


@pytest.mark.asyncio
async def test_each_request_starts_with_an_empty_trail(monkeypatch):
    seen = []

    async def inner(self, **kw):
        seen.append(at.entries())
        at.record_upstream("m", "http://a", 502, "bad gateway")
        return {"ok": True}

    monkeypatch.setattr(proxy.OllamaProxy, "_proxy_request_inner", inner, raising=False)

    for _ in range(2):
        await proxy.ollama_proxy.proxy_request(
            method="POST", endpoint="/v1/chat/completions", data={"model": "m"},
        )

    assert seen == [[], []]


@pytest.mark.asyncio
async def test_no_group_fallback_when_the_model_was_requested_directly(monkeypatch):
    def must_not_be_asked(*a, **k):
        raise AssertionError("group failover was considered for a direct model request")

    monkeypatch.setattr(proxy.OllamaProxy, "_should_model_group_failover", must_not_be_asked)
    token = proxy._group_fallback_ok_ctx.set(False)
    try:
        state = await proxy.ollama_proxy._apply_model_group_fallback(
            original_group="hermes-dev", failed_for_group="glm-5.3-flash:cloud", tried_models=set(),
            original_data={}, current_data={}, rsnap={}, endpoint="/v1/chat/completions",
            exclude_scoped=False, bypass_node_access=False, username="u", tried_nodes=set(),
            routing_catalog_names=None, status_code=429, attempt=0,
        )
    finally:
        proxy._group_fallback_ok_ctx.reset(token)

    assert state is None


@pytest.mark.asyncio
async def test_each_request_starts_with_group_fallback_allowed(monkeypatch):
    seen = []

    async def inner(self, **kw):
        seen.append(proxy._group_fallback_ok_ctx.get())
        proxy._group_fallback_ok_ctx.set(False)  # as a direct request would
        return {"ok": True}

    monkeypatch.setattr(proxy.OllamaProxy, "_proxy_request_inner", inner, raising=False)

    for _ in range(2):
        await proxy.ollama_proxy.proxy_request(
            method="POST", endpoint="/v1/chat/completions", data={"model": "m"},
        )

    assert seen == [True, True]


# A connection failure takes its own path to the next group member (it does
# not go through _apply_model_group_fallback); the same rule must hold there.

def _unreachable_proxy(monkeypatch):
    import httpx

    p = proxy.OllamaProxy()
    asked = []

    def unreachable(request):
        raise httpx.ConnectError("All connection attempts failed", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(unreachable))

    async def get_client():
        return client

    async def no_more_nodes(*a, **kw):
        return ("", None, "ollama", None, False)

    async def noop(*a, **kw):
        return None

    def next_member(group_name, failed_model, tried_models=None, needs_vision=False):
        asked.append(failed_model)
        return None

    monkeypatch.setattr(p, "_get_http_client", get_client)
    monkeypatch.setattr(p, "_select_node_url", no_more_nodes)
    monkeypatch.setattr(p, "_get_fallback_model", next_member)
    monkeypatch.setattr(p, "_log_user_activity", noop)
    monkeypatch.setattr(p, "_record_node_metric_bg", noop)
    monkeypatch.setattr(proxy.model_group_manager, "get_max_failover_retries", lambda g, d: 2)
    monkeypatch.setattr(proxy.model_group_manager, "is_fail_cache_enabled", lambda g: False)
    return p, asked


async def _send_to_unreachable_node(p, stream):
    import time

    endpoint = "/v1/chat/completions"
    url = f"http://node-a:8000{endpoint}"
    data = {"model": "member-a", "messages": [{"role": "user", "content": "hi"}]}
    if stream:
        response = await p._stream_with_failover(
            url=url, data=data, is_openai_endpoint=True, username=None, original_group="grp",
            tried_models={"member-a"}, tried_nodes=set(), original_data=dict(data), endpoint=endpoint,
            base_url="http://node-a:8000", api_key=None, start_time=time.monotonic(),
            node_type="vllm", bypass_node_access=True,
        )
        async for _ in response.body_iterator:
            pass
        return
    with pytest.raises(HTTPException):
        await p._non_streaming_with_failover(
            url=url, method="POST", data=data, endpoint=endpoint, is_openai_endpoint=True,
            username=None, original_group="grp", tried_models={"member-a"}, tried_nodes=set(),
            model_name="member-a", api_key=None, start_time=time.monotonic(),
            node_type="vllm", bypass_node_access=True,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_connection_failure_of_a_direct_request_does_not_fall_back_either(monkeypatch, stream):
    p, asked = _unreachable_proxy(monkeypatch)
    token = proxy._group_fallback_ok_ctx.set(False)
    try:
        await _send_to_unreachable_node(p, stream)
    finally:
        proxy._group_fallback_ok_ctx.reset(token)

    assert asked == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_connection_failure_of_a_group_request_still_asks_for_the_next_member(monkeypatch, stream):
    p, asked = _unreachable_proxy(monkeypatch)

    await _send_to_unreachable_node(p, stream)

    assert asked == ["member-a"]

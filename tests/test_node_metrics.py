"""Per-node request statistics are actually recorded.

Bug: a node's average response time and request counters stayed at zero.
``NodeLoadMetricRepository`` could store them, but nothing on the request path
ever called it (``load_balancer.record_response_time`` had no callers), so the
node page showed "0 requests" and no latency for nodes serving real traffic —
and nothing could tell a failing node from a healthy one.

Every upstream attempt is now attributed to its node, successful or not.
A failed attempt is recorded BEFORE the retry decision; otherwise a failure
that failover recovers from would never be counted and the node's error rate
would look perfect.
"""

import asyncio
import json
import time

import httpx
import pytest
from fastapi import HTTPException
from starlette.responses import StreamingResponse

from app.models_db import NodeLoadMetric
from app.proxy import OllamaProxy
from app.repositories.node_repository import NodeLoadMetricRepository
from tests._sqlite_session import open_sqlite_session


# --------------------------------------------------------------------------
# Repository: the arithmetic, against real SQL
# --------------------------------------------------------------------------

@pytest.fixture
def repo():
    return NodeLoadMetricRepository(open_sqlite_session([NodeLoadMetric.__table__]))


@pytest.mark.asyncio
async def test_first_request_creates_the_metric_row(repo):
    await repo.record_request(node_id=42, duration_ms=80, ok=False)

    load = await repo.get_current_load(42)
    assert load["total_requests"] == 1
    assert load["error_count"] == 1
    assert load["avg_response_time_ms"] == 80
    assert load["last_request_at"] is not None


@pytest.mark.asyncio
async def test_average_and_error_rate_accumulate(repo):
    await repo.record_request(node_id=1, duration_ms=50, ok=True)
    await repo.record_request(node_id=1, duration_ms=150, ok=False)
    await repo.record_request(node_id=1, duration_ms=250, ok=False)
    await repo.record_request(node_id=1, duration_ms=350, ok=True)

    load = await repo.get_current_load(1)
    assert load["total_requests"] == 4
    assert load["total_requests_today"] == 4
    assert load["error_count"] == 2
    assert load["error_rate"] == 0.5
    assert load["avg_response_time_ms"] == 200  # (50 + 150 + 250 + 350) / 4


@pytest.mark.asyncio
async def test_nodes_are_counted_separately(repo):
    await repo.record_request(node_id=1, duration_ms=100, ok=True)
    await repo.record_request(node_id=2, duration_ms=900, ok=False)

    assert (await repo.get_current_load(1))["error_rate"] == 0.0
    assert (await repo.get_current_load(2))["error_rate"] == 1.0


@pytest.mark.asyncio
async def test_a_row_without_requests_has_a_zero_error_rate(repo):
    repo.session.add(NodeLoadMetric(node_id=9, active_requests=0, total_requests_today=0))
    await repo.session.commit()

    load = await repo.get_current_load(9)
    assert load["total_requests"] == 0
    assert load["error_rate"] == 0.0


@pytest.mark.asyncio
async def test_recording_never_raises_into_the_request_path():
    class BrokenSession:
        async def execute(self, statement):
            raise RuntimeError("db unreachable")

        async def rollback(self):
            raise RuntimeError("still unreachable")

    await NodeLoadMetricRepository(BrokenSession()).record_request(node_id=1, duration_ms=100, ok=True)


@pytest.mark.asyncio
async def test_all_loads_report_counters_and_error_rate():
    # DISTINCT ON is Postgres-only, so this one runs against a fake result.
    rows = [
        NodeLoadMetric(node_id=1, active_requests=2, total_requests_today=10, avg_response_time_ms=100,
                       total_requests=4, error_count=1),
        NodeLoadMetric(node_id=2, active_requests=0, total_requests_today=0, avg_response_time_ms=None,
                       total_requests=0, error_count=0),
    ]

    class Result:
        def scalars(self):
            return self

        def all(self):
            return rows

    class Session:
        async def execute(self, statement):
            return Result()

    loads = await NodeLoadMetricRepository(Session()).get_all_loads()

    assert loads[1]["total_requests"] == 4
    assert loads[1]["error_count"] == 1
    assert loads[1]["error_rate"] == pytest.approx(0.25)
    assert loads[1]["avg_response_time_ms"] == 100
    assert loads[2]["error_rate"] == 0.0


# --------------------------------------------------------------------------
# Proxy: every attempt is attributed to its node
# --------------------------------------------------------------------------

CHAT = {
    "id": "c1", "object": "chat.completion", "model": "m",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}
CHAT_SSE = (
    b'data: {"id":"c1","object":"chat.completion.chunk","model":"m",'
    b'"choices":[{"index":0,"delta":{"role":"assistant","content":"ok"},"finish_reason":null}]}\n\n'
    b"data: [DONE]\n\n"
)


def _proxy(monkeypatch, handler=None, next_nodes=()):
    """A proxy with a fake upstream; returns it with the (host, ok) pairs it records."""
    proxy = OllamaProxy()
    recorded = []
    selections = list(next_nodes)

    async def record(base_url, duration_ms, ok):
        assert duration_ms >= 0
        recorded.append((httpx.URL(base_url).host, ok))

    async def select_node(model_name, **kw):
        return selections.pop(0) if selections else ("", None, "ollama", None, False)

    async def rebind(data, snapshot, base_url):
        return data

    async def noop(*a, **kw):
        return None

    monkeypatch.setattr(proxy, "_record_node_metric_bg", record)
    monkeypatch.setattr(proxy, "_select_node_url", select_node)
    monkeypatch.setattr(proxy, "_rebind_body_to_node", rebind)
    monkeypatch.setattr(proxy, "_apply_model_group_fallback", noop)
    monkeypatch.setattr(proxy, "_log_user_activity", noop)
    if handler is not None:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

        async def get_client():
            return client

        monkeypatch.setattr(proxy, "_get_http_client", get_client)
    return proxy, recorded


async def _post(proxy, node_type="vllm"):
    endpoint = "/v1/chat/completions"
    return await proxy._non_streaming_with_failover(
        url=f"http://node-a:8000{endpoint}", method="POST",
        data={"model": "m", "messages": [{"role": "user", "content": "hi"}]},
        endpoint=endpoint, is_openai_endpoint=True, username="ayse", original_group=None,
        tried_models={"m"}, tried_nodes=set(), model_name="m", api_key=None,
        start_time=time.monotonic(), node_type=node_type, bypass_node_access=True,
    )


async def _stream(proxy, node_type="vllm"):
    endpoint = "/v1/chat/completions"
    data = {"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": True}
    response = await proxy._stream_with_failover(
        url=f"http://node-a:8000{endpoint}", data=data, is_openai_endpoint=True, username="ayse",
        original_group=None, tried_models={"m"}, tried_nodes=set(), original_data=dict(data),
        endpoint=endpoint, base_url="http://node-a:8000", api_key=None,
        start_time=time.monotonic(), node_type=node_type, bypass_node_access=True,
    )
    return b"".join([c if isinstance(c, bytes) else c.encode() async for c in response.body_iterator])


def _ok(stream):
    if stream:
        return lambda request: httpx.Response(200, stream=httpx.ByteStream(CHAT_SSE))
    return lambda request: httpx.Response(200, json=CHAT)


def _a_fails_b_answers(stream):
    def upstream(request):
        if request.url.host == "node-a":
            return httpx.Response(500, json={"error": {"message": "boom"}})
        return _ok(stream)(request)

    return upstream


def _unreachable(request):
    raise httpx.ConnectError("All connection attempts failed", request=request)


NODE_B = ("http://node-b:8000", None, "vllm", None, False)
SEND = {False: _post, True: _stream}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_a_served_request_is_recorded_as_a_success(monkeypatch, stream):
    proxy, recorded = _proxy(monkeypatch, _ok(stream))

    await SEND[stream](proxy)

    assert recorded == [("node-a", True)]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_a_failure_recovered_by_failover_still_counts_against_its_node(monkeypatch, stream):
    proxy, recorded = _proxy(monkeypatch, _a_fails_b_answers(stream), next_nodes=[NODE_B])

    await SEND[stream](proxy)

    assert recorded == [("node-a", False), ("node-b", True)]


@pytest.mark.asyncio
async def test_a_terminal_upstream_error_is_recorded_once(monkeypatch):
    proxy, recorded = _proxy(monkeypatch, lambda request: httpx.Response(500, json={"error": "boom"}))

    with pytest.raises(HTTPException):
        await _post(proxy)

    assert recorded == [("node-a", False)]


@pytest.mark.asyncio
async def test_a_terminal_stream_error_is_recorded_once(monkeypatch):
    proxy, recorded = _proxy(monkeypatch, lambda request: httpx.Response(500, json={"error": "boom"}))

    await _stream(proxy)

    assert recorded == [("node-a", False)]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_an_unreachable_node_is_recorded_as_a_failure(monkeypatch, stream):
    proxy, recorded = _proxy(monkeypatch, _unreachable)

    if stream:
        await _stream(proxy)
    else:
        with pytest.raises(HTTPException):
            await _post(proxy)

    assert recorded == [("node-a", False)]


@pytest.mark.asyncio
async def test_specialized_provider_attempts_are_recorded(monkeypatch):
    proxy, recorded = _proxy(monkeypatch)

    async def answers(**kwargs):
        return dict(CHAT)

    monkeypatch.setattr(proxy, "_try_specialized_node_proxy", answers)
    await _post(proxy, node_type="bedrock")

    async def provider_stream():
        yield b'data: {"choices":[{"index":0,"delta":{"content":"ok"}}]}\n\n'
        yield b"data: [DONE]\n\n"

    async def streams(**kwargs):
        return StreamingResponse(provider_stream())

    monkeypatch.setattr(proxy, "_try_specialized_node_proxy", streams)
    await _stream(proxy, node_type="bedrock")

    async def fails(**kwargs):
        raise HTTPException(status_code=429, detail="quota exhausted")

    monkeypatch.setattr(proxy, "_try_specialized_node_proxy", fails)
    await _stream(proxy, node_type="bedrock")
    with pytest.raises(HTTPException):
        await _post(proxy, node_type="bedrock")

    assert recorded == [("node-a", True), ("node-a", True), ("node-a", False), ("node-a", False)]


# --------------------------------------------------------------------------
# The recorder itself
# --------------------------------------------------------------------------

async def _drain_background_tasks():
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_recorder_writes_to_the_node_that_owns_the_base_url(monkeypatch):
    import app.database as database
    import app.repositories.node_repository as node_repository

    proxy = OllamaProxy()
    written = []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class Repo:
        def __init__(self, session):
            pass

        async def record_request(self, node_id, duration_ms, ok):
            written.append((node_id, duration_ms, ok))

    async def node_id_for(base_url):
        return {"http://node-a:8000": 7}.get(base_url)

    monkeypatch.setattr(proxy, "_resolve_selected_node_id", node_id_for)
    monkeypatch.setattr(database, "async_session_maker", lambda: Session())
    monkeypatch.setattr(node_repository, "NodeLoadMetricRepository", Repo)

    await proxy._record_node_metric_bg("http://node-a:8000", 120, ok=False)
    await proxy._record_node_metric_bg("http://unknown-node:8000", 50, ok=True)
    await proxy._record_node_metric_bg(None, 50, ok=True)
    await _drain_background_tasks()

    assert written == [(7, 120, False)]


@pytest.mark.asyncio
async def test_recorder_never_raises(monkeypatch):
    proxy = OllamaProxy()

    async def broken(base_url):
        raise RuntimeError("db unreachable")

    monkeypatch.setattr(proxy, "_resolve_selected_node_id", broken)

    await proxy._record_node_metric_bg("http://node-a:8000", 120, ok=True)
    await _drain_background_tasks()

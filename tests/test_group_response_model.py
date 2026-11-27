"""A request addressed to a model group is answered under the group's name.

The client asked for ``model: "grp"``. The answer used to carry the name of
whichever member the gateway picked (``model: "member-a"``), which exposes an
internal routing decision, changes between requests of the same conversation
when the group fails over, and confuses clients that check the model they got
against the one they asked for.

A request for a model by its own name still gets that model's name back.
"""

import json
import time
from types import SimpleNamespace

import httpx
import pytest
from starlette.responses import StreamingResponse

from app.config import model_group_manager
from app.proxy import OllamaProxy

CHAT = {
    "id": "c1", "object": "chat.completion", "model": "member-a",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}
CHAT_SSE = (
    b'data: {"id":"c1","object":"chat.completion.chunk","model":"member-a",'
    b'"choices":[{"index":0,"delta":{"role":"assistant","content":"Mer"},"finish_reason":null}]}\n\n'
    b'data: {"id":"c1","object":"chat.completion.chunk","model":"member-a",'
    b'"choices":[{"index":0,"delta":{"content":"haba"},"finish_reason":"stop"}]}\n\n'
    b"data: [DONE]\n\n"
)
NATIVE = {"model": "member-a", "message": {"role": "assistant", "content": "ok"}, "done": True,
          "prompt_eval_count": 1, "eval_count": 1}
NATIVE_NDJSON = b"".join(json.dumps(line).encode() + b"\n" for line in [
    {"model": "member-a", "message": {"role": "assistant", "content": "Mer"}, "done": False},
    {"model": "member-a", "message": {"role": "assistant", "content": "haba"}, "done": True,
     "prompt_eval_count": 1, "eval_count": 1},
])


def _proxy(monkeypatch, handler=None):
    proxy = OllamaProxy()

    async def noop(*a, **kw):
        return None

    monkeypatch.setattr(proxy, "_log_user_activity", noop)
    monkeypatch.setattr(proxy, "_record_node_metric_bg", noop)
    monkeypatch.setattr(model_group_manager, "_groups", {"grp": {
        "group": SimpleNamespace(name="grp", max_failover_retries=None, fail_cache_enabled=False),
        "members": [SimpleNamespace(model_display_name="member-a")],
    }})
    if handler is not None:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

        async def get_client():
            return client

        monkeypatch.setattr(proxy, "_get_http_client", get_client)
    return proxy


async def _post(proxy, *, group_request, endpoint="/v1/chat/completions", node_type="vllm"):
    return await proxy._non_streaming_with_failover(
        url=f"http://node-a:8000{endpoint}", method="POST",
        data={"model": "member-a", "messages": [{"role": "user", "content": "hi"}]},
        endpoint=endpoint, is_openai_endpoint=endpoint.startswith("/v1/"), username=None,
        original_group="grp", tried_models={"member-a"}, tried_nodes=set(), model_name="member-a",
        api_key=None, start_time=time.monotonic(), node_type=node_type, bypass_node_access=True,
        is_group_request=group_request,
    )


async def _stream(proxy, *, group_request, endpoint="/v1/chat/completions", node_type="vllm"):
    data = {"model": "member-a", "messages": [{"role": "user", "content": "hi"}], "stream": True}
    response = await proxy._stream_with_failover(
        url=f"http://node-a:8000{endpoint}", data=data, is_openai_endpoint=endpoint.startswith("/v1/"),
        username=None, original_group="grp", tried_models={"member-a"}, tried_nodes=set(),
        original_data=dict(data), endpoint=endpoint, base_url="http://node-a:8000", api_key=None,
        start_time=time.monotonic(), node_type=node_type, bypass_node_access=True,
        is_group_request=group_request,
    )
    return b"".join([c if isinstance(c, bytes) else c.encode() async for c in response.body_iterator])


def _sse_models(body):
    models = []
    for block in body.decode().split("\n\n"):
        block = block.strip()
        if block.startswith("data: ") and block != "data: [DONE]":
            payload = json.loads(block[6:])
            if "model" in payload:
                models.append(payload["model"])
    return models


def _ndjson_models(body):
    return [json.loads(line)["model"] for line in body.decode().splitlines() if line.strip()]


# --------------------------------------------------------------------------
# Non-streaming
# --------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("group_request, expected", [(True, "grp"), (False, "member-a")])
async def test_openai_response_model(monkeypatch, group_request, expected):
    proxy = _proxy(monkeypatch, lambda request: httpx.Response(200, json=CHAT))

    response = await _post(proxy, group_request=group_request)

    assert response["model"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("group_request, expected", [(True, "grp"), (False, "member-a")])
async def test_native_ollama_response_model(monkeypatch, group_request, expected):
    proxy = _proxy(monkeypatch, lambda request: httpx.Response(200, json=NATIVE))

    response = await _post(proxy, group_request=group_request, endpoint="/api/chat", node_type="ollama")

    assert response["model"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("group_request, expected", [(True, "grp"), (False, "member-a")])
async def test_specialized_provider_response_model(monkeypatch, group_request, expected):
    proxy = _proxy(monkeypatch)

    async def provider(**kwargs):
        return dict(CHAT)

    monkeypatch.setattr(proxy, "_try_specialized_node_proxy", provider)

    response = await _post(proxy, group_request=group_request, node_type="bedrock")

    assert response["model"] == expected


# --------------------------------------------------------------------------
# Streaming
# --------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("group_request, expected", [(True, "grp"), (False, "member-a")])
async def test_every_openai_stream_chunk_carries_the_model(monkeypatch, group_request, expected):
    proxy = _proxy(monkeypatch, lambda request: httpx.Response(200, stream=httpx.ByteStream(CHAT_SSE)))

    body = await _stream(proxy, group_request=group_request)

    models = _sse_models(body)
    assert models and set(models) == {expected}
    assert b"Mer" in body and b"haba" in body


@pytest.mark.asyncio
@pytest.mark.parametrize("group_request, expected", [(True, "grp"), (False, "member-a")])
async def test_every_native_stream_line_carries_the_model(monkeypatch, group_request, expected):
    proxy = _proxy(monkeypatch, lambda request: httpx.Response(200, stream=httpx.ByteStream(NATIVE_NDJSON)))

    body = await _stream(proxy, group_request=group_request, endpoint="/api/chat", node_type="ollama")

    assert _ndjson_models(body) == [expected, expected]


@pytest.mark.asyncio
@pytest.mark.parametrize("group_request, expected", [(True, "grp"), (False, "member-a")])
async def test_specialized_provider_stream_chunks_carry_the_model(monkeypatch, group_request, expected):
    proxy = _proxy(monkeypatch)

    async def chunks():
        for chunk in CHAT_SSE.split(b"\n\n"):
            if chunk:
                yield chunk + b"\n\n"

    async def provider(**kwargs):
        return StreamingResponse(chunks())

    monkeypatch.setattr(proxy, "_try_specialized_node_proxy", provider)

    body = await _stream(proxy, group_request=group_request, node_type="bedrock")

    models = _sse_models(body)
    assert models and set(models) == {expected}
    assert body.endswith(b"data: [DONE]\n\n")


# --------------------------------------------------------------------------
# The request flow tells the loops what the client asked for
# --------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("requested, expected", [("grp", True), ("member-a", False)])
@pytest.mark.parametrize("stream", [False, True])
async def test_the_loops_are_told_whether_the_group_was_addressed(monkeypatch, requested, expected, stream):
    from app.services.system_prompt_service import system_prompt_service

    proxy = _proxy(monkeypatch)
    seen = {}

    async def noop(*a, **kw):
        return None

    async def resolve(data):
        data = dict(data)
        if data.get("model") == "grp":
            data["model"] = "member-a"
        return data

    async def select_node(model_name, **kw):
        return ("http://node-a:8000", None, "vllm", None, False)

    async def dispatch(**kw):
        seen.update(kw)
        return {}

    async def passthrough(data, **kw):
        return data

    monkeypatch.setattr(proxy, "_ensure_mappings_loaded", noop)
    monkeypatch.setattr(proxy, "_resolve_model_groups", resolve)
    monkeypatch.setattr(proxy, "_select_node_url", select_node)
    monkeypatch.setattr(proxy, "_resolve_selected_node", noop)
    monkeypatch.setattr(proxy, "_non_streaming_with_failover", dispatch)
    monkeypatch.setattr(proxy, "_stream_with_failover", dispatch)
    monkeypatch.setattr(system_prompt_service, "apply_to_request", passthrough)

    await proxy.proxy_request(
        method="POST", endpoint="/v1/chat/completions", stream=stream,
        data={"model": requested, "messages": [{"role": "user", "content": "hi"}]},
    )

    assert seen["is_group_request"] is expected

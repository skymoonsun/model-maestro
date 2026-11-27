"""A streamed request that ends in an error is visible to the client and in the logs.

A streaming reply commits HTTP 200 with its headers, so nothing downstream of
the proxy can tell that it failed.

Bug 1: on the Ollama-native endpoints the terminal error was framed as SSE and
dropped by NDJSON clients (see test_stream_error_frames.py).

Bug 2: the failure was never written to the activity log — a request that
exhausted every node left no row at all in Request Logs.
"""

import json
import time

import httpx
import pytest
from fastapi import HTTPException

from app.proxy import OllamaProxy


def _proxy(monkeypatch, handler=None):
    """A proxy with a fake upstream and no further node or group member to fail over to."""
    proxy = OllamaProxy()
    logged = []

    async def log_activity(**kwargs):
        logged.append(kwargs)

    async def no_more_nodes(*a, **kw):
        return ("", None, "ollama", None, False)

    async def no_group_fallback(*a, **kw):
        return None

    monkeypatch.setattr(proxy, "_log_user_activity", log_activity)
    monkeypatch.setattr(proxy, "_select_node_url", no_more_nodes)
    monkeypatch.setattr(proxy, "_apply_model_group_fallback", no_group_fallback)
    if handler is not None:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

        async def get_client():
            return client

        monkeypatch.setattr(proxy, "_get_http_client", get_client)
    return proxy, logged


async def _stream(proxy, endpoint, node_type="ollama"):
    base_url = "http://node-1:11434"
    data = {"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": True}
    response = await proxy._stream_with_failover(
        url=f"{base_url}{endpoint}",
        data=data,
        is_openai_endpoint=endpoint.startswith("/v1/"),
        username="ayse",
        original_group=None,
        tried_models={"m"},
        tried_nodes=set(),
        original_data=dict(data),
        endpoint=endpoint,
        base_url=base_url,
        api_key=None,
        start_time=time.monotonic(),
        node_type=node_type,
        bypass_node_access=True,
    )
    chunks = [c if isinstance(c, bytes) else c.encode() async for c in response.body_iterator]
    return b"".join(chunks)


def _upstream_500(request):
    return httpx.Response(500, json={"error": {"message": "model runner crashed"}})


def _unreachable(request):
    raise httpx.ConnectError("All connection attempts failed", request=request)


def _ndjson_lines(body):
    return [json.loads(line) for line in body.decode().splitlines() if line.strip()]


@pytest.mark.asyncio
async def test_native_stream_error_is_a_parsable_ndjson_line(monkeypatch):
    proxy, _ = _proxy(monkeypatch, _upstream_500)

    body = await _stream(proxy, "/api/chat")

    assert b"data:" not in body
    [line] = _ndjson_lines(body)
    assert "model runner crashed" in line["error"]
    assert line["done"] is True


@pytest.mark.asyncio
async def test_openai_stream_error_stays_sse(monkeypatch):
    proxy, _ = _proxy(monkeypatch, _upstream_500)

    body = await _stream(proxy, "/v1/chat/completions", node_type="vllm")

    assert body.startswith(b"data: ")
    assert body.endswith(b"data: [DONE]\n\n")
    assert b"model runner crashed" in body


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint, node_type", [("/api/chat", "ollama"), ("/v1/chat/completions", "vllm")])
async def test_failed_stream_is_written_to_the_activity_log(monkeypatch, endpoint, node_type):
    proxy, logged = _proxy(monkeypatch, _upstream_500)

    await _stream(proxy, endpoint, node_type)

    assert len(logged) == 1
    assert logged[0]["username"] == "ayse"
    assert logged[0]["model_name"] == "m"
    assert logged[0]["status_code"] == 500
    assert "model runner crashed" in logged[0]["error_message"]


@pytest.mark.asyncio
async def test_unreachable_node_is_reported_and_logged(monkeypatch):
    proxy, logged = _proxy(monkeypatch, _unreachable)

    body = await _stream(proxy, "/api/chat")

    [line] = _ndjson_lines(body)
    assert "Connection error" in line["error"]
    assert [row["status_code"] for row in logged] == [503]


@pytest.mark.asyncio
async def test_specialized_provider_failure_is_reported_and_logged(monkeypatch):
    proxy, logged = _proxy(monkeypatch)

    async def provider_fails(**kwargs):
        raise HTTPException(status_code=429, detail="quota exhausted on this node")

    monkeypatch.setattr(proxy, "_try_specialized_node_proxy", provider_fails)

    body = await _stream(proxy, "/v1/chat/completions", node_type="bedrock")

    assert b"quota exhausted" in body
    assert [row["status_code"] for row in logged] == [429]


@pytest.mark.asyncio
async def test_a_logging_failure_does_not_break_the_error_reply(monkeypatch):
    proxy, _ = _proxy(monkeypatch, _upstream_500)

    async def broken_log(**kwargs):
        raise RuntimeError("redis is down")

    monkeypatch.setattr(proxy, "_log_user_activity", broken_log)

    body = await _stream(proxy, "/api/chat")

    assert "model runner crashed" in _ndjson_lines(body)[0]["error"]

"""What the proxy sends upstream, how it reads the answer, and what it logs.

Each test drives the real failover wrappers against a fake upstream
(``httpx.MockTransport``) or a fake specialized provider.

Bugs covered:
- Compressed upstream streams were read with ``aiter_raw()``, which does not
  undo Content-Encoding: a gzip-compressed SSE stream produced no parsable
  line and the client received an empty answer.
- Browser / agent headers (Origin, Referer, Sec-Fetch-*, X-Kilo-*) were
  forwarded upstream, where they trip WAFs and leak client metadata.
- Native Ollama streams (``/api/chat``) were logged with 0 tokens: the
  counts on the final ``done`` line were never read.
- Requests served by a specialized provider (Bedrock / Cursor / Antigravity)
  returned before the activity log was written and never appeared in it.
"""

import gzip
import json
import time

import httpx
import pytest
from starlette.responses import StreamingResponse

from app import google_proxy
from app.proxy import OllamaProxy

BROWSER_HEADERS = {
    "Origin": "https://chat.example.com",
    "Referer": "https://chat.example.com/c/1",
    "DNT": "1",
    "Priority": "u=1, i",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "cross-site",
    "Sec-Ch-Ua": '"Chromium";v="124"',
    "Sec-Ch-Ua-Platform": '"macOS"',
    "X-Kilo-Agent": "code",
    "X-Kilo-Future-Field": "1",
    "X-Agent-Manager-Session-Id": "s-1",
    "X-Forwarded-For": "203.0.113.9",
    "X-Custom-Trace": "t-1",
}
MUST_NOT_REACH_UPSTREAM = [name.lower() for name in BROWSER_HEADERS if name != "X-Custom-Trace"]

CHAT_SSE = (
    b'data: {"id":"c1","object":"chat.completion.chunk","model":"m",'
    b'"choices":[{"index":0,"delta":{"role":"assistant","content":"Merhaba"},"finish_reason":null}]}\n\n'
    b"data: [DONE]\n\n"
)


def _proxy(monkeypatch, handler=None):
    """A proxy wired to a fake upstream; returns it with the activity rows it logs."""
    proxy = OllamaProxy()
    logged = []

    async def log_activity(**kwargs):
        logged.append(kwargs)

    monkeypatch.setattr(proxy, "_log_user_activity", log_activity)
    if handler is not None:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

        async def get_client():
            return client

        monkeypatch.setattr(proxy, "_get_http_client", get_client)
    return proxy, logged


async def _stream(proxy, *, endpoint="/v1/chat/completions", node_type="vllm", username=None, client_headers=None):
    base_url = "http://node-1:8000"
    data = {"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": True}
    response = await proxy._stream_with_failover(
        url=f"{base_url}{endpoint}",
        data=data,
        is_openai_endpoint=endpoint.startswith("/v1/"),
        username=username,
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
        client_headers=client_headers,
    )
    chunks = [c if isinstance(c, bytes) else c.encode() async for c in response.body_iterator]
    return b"".join(chunks)


async def _post(proxy, *, node_type="vllm", username=None, client_headers=None):
    base_url = "http://node-1:8000"
    endpoint = "/v1/chat/completions"
    return await proxy._non_streaming_with_failover(
        url=f"{base_url}{endpoint}",
        method="POST",
        data={"model": "m", "messages": [{"role": "user", "content": "hi"}]},
        endpoint=endpoint,
        is_openai_endpoint=True,
        username=username,
        original_group=None,
        tried_models={"m"},
        tried_nodes=set(),
        model_name="m",
        api_key=None,
        start_time=time.monotonic(),
        node_type=node_type,
        bypass_node_access=True,
        client_headers=client_headers,
    )


# --------------------------------------------------------------------------
# Compressed streams
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_gzip_compressed_stream_reaches_the_client_decoded(monkeypatch):
    def upstream(request):
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream", "content-encoding": "gzip"},
            stream=httpx.ByteStream(gzip.compress(CHAT_SSE)),
        )

    proxy, _ = _proxy(monkeypatch, upstream)

    body = await _stream(proxy)

    assert b"Merhaba" in body
    assert b"\x1f\x8b" not in body  # no raw gzip bytes passed through


def test_antigravity_stream_is_read_decoded():
    # The Antigravity path needs live Google OAuth to drive end to end; pin
    # the read call instead (same defect, same one-word fix).
    import inspect

    assert "aiter_raw(" not in inspect.getsource(google_proxy)


# --------------------------------------------------------------------------
# Headers forwarded upstream
# --------------------------------------------------------------------------

def _capturing_upstream(captured, response):
    def upstream(request):
        captured.update({k.lower(): v for k, v in request.headers.items()})
        return response()

    return upstream


@pytest.mark.asyncio
async def test_streaming_request_does_not_forward_browser_or_agent_headers(monkeypatch):
    sent = {}
    proxy, _ = _proxy(monkeypatch, _capturing_upstream(
        sent, lambda: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=httpx.ByteStream(CHAT_SSE),
        ),
    ))

    await _stream(proxy, client_headers=BROWSER_HEADERS)

    assert [name for name in MUST_NOT_REACH_UPSTREAM if name in sent] == []
    assert sent["x-custom-trace"] == "t-1"


@pytest.mark.asyncio
async def test_non_streaming_request_does_not_forward_browser_or_agent_headers(monkeypatch):
    sent = {}
    proxy, _ = _proxy(monkeypatch, _capturing_upstream(
        sent, lambda: httpx.Response(200, json={
            "id": "c1", "object": "chat.completion", "model": "m",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }),
    ))

    await _post(proxy, client_headers=BROWSER_HEADERS)

    assert [name for name in MUST_NOT_REACH_UPSTREAM if name in sent] == []
    assert sent["x-custom-trace"] == "t-1"


# --------------------------------------------------------------------------
# Token usage in the activity log
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_native_ollama_stream_logs_the_token_counts_of_the_done_line(monkeypatch):
    ndjson = b"".join(json.dumps(line).encode() + b"\n" for line in [
        {"model": "m", "message": {"role": "assistant", "content": "Mer"}, "done": False},
        {"model": "m", "message": {"role": "assistant", "content": "haba"}, "done": False},
        {"model": "m", "message": {"role": "assistant", "content": ""}, "done": True,
         "prompt_eval_count": 11, "eval_count": 7},
    ])
    proxy, logged = _proxy(monkeypatch, lambda request: httpx.Response(
        200, headers={"content-type": "application/x-ndjson"}, stream=httpx.ByteStream(ndjson),
    ))

    body = await _stream(proxy, endpoint="/api/chat", node_type="ollama", username="ayse")

    assert b"haba" in body
    assert len(logged) == 1
    assert logged[0]["status_code"] == 200
    assert (logged[0]["prompt_tokens"], logged[0]["completion_tokens"]) == (11, 7)


@pytest.mark.parametrize("chunk, expected", [
    (b'data: {"choices":[],"usage":{"prompt_tokens":21,"completion_tokens":9,"total_tokens":30}}\n\n',
     {"prompt_tokens": 21, "completion_tokens": 9}),
    (b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n', None),
    (b'data: {"choices":[],"usage":null}\n\n', None),
    (b'data: {"usage":{"prompt_tokens":0,"completion_tokens":0,"total_tokens":0}}\n\n', None),
    (b"data: [DONE]\n\n", None),
    (b"data: {not json\n\n", None),
    (b"", None),
])
def test_usage_from_sse_chunk(chunk, expected):
    assert OllamaProxy._usage_from_sse_chunk(chunk) == expected


def _specialized_returning(monkeypatch, proxy, result_factory):
    async def specialized(**kwargs):
        return result_factory()

    monkeypatch.setattr(proxy, "_try_specialized_node_proxy", specialized)


@pytest.mark.asyncio
async def test_specialized_provider_stream_is_logged_with_its_usage(monkeypatch):
    proxy, logged = _proxy(monkeypatch)

    async def provider_stream():
        yield b'data: {"choices":[{"index":0,"delta":{"content":"Merhaba"}}]}\n\n'
        yield b'data: {"choices":[],"usage":{"prompt_tokens":21,"completion_tokens":9,"total_tokens":30}}\n\n'
        yield b"data: [DONE]\n\n"

    _specialized_returning(monkeypatch, proxy, lambda: StreamingResponse(provider_stream()))

    body = await _stream(proxy, node_type="bedrock", username="ayse")

    assert b"Merhaba" in body
    assert len(logged) == 1
    assert logged[0]["username"] == "ayse"
    assert logged[0]["model_name"] == "m"
    assert logged[0]["status_code"] == 200
    assert (logged[0]["prompt_tokens"], logged[0]["completion_tokens"]) == (21, 9)


@pytest.mark.asyncio
async def test_specialized_provider_response_is_logged_with_its_usage(monkeypatch):
    proxy, logged = _proxy(monkeypatch)
    answer = {
        "id": "c1", "object": "chat.completion", "model": "m",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
    }
    _specialized_returning(monkeypatch, proxy, lambda: dict(answer))

    result = await _post(proxy, node_type="bedrock", username="ayse")

    assert result == answer
    assert len(logged) == 1
    assert logged[0]["username"] == "ayse"
    assert logged[0]["status_code"] == 200
    assert (logged[0]["prompt_tokens"], logged[0]["completion_tokens"]) == (5, 3)


@pytest.mark.asyncio
async def test_specialized_provider_without_a_user_is_not_logged(monkeypatch):
    proxy, logged = _proxy(monkeypatch)
    _specialized_returning(monkeypatch, proxy, lambda: {"choices": [], "usage": {"prompt_tokens": 1}})

    await _post(proxy, node_type="bedrock", username=None)

    assert logged == []

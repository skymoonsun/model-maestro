"""An Ollama-native client is served by an OpenAI-compatible node.

``/api/chat`` (and the embedding endpoints) had no meaning on an ``openai`` or
``vllm`` node: the request went to ``<base>/api/chat``, which those nodes do
not have. Now the node is called on its OpenAI endpoint with an OpenAI body
and the answer is handed back in Ollama's format — NDJSON frames when the
client streams — so a model can live on either kind of node.

Each test drives the real failover loops against a fake upstream.
"""

import json
import time

import httpx
import pytest

from app.proxy import OllamaProxy

BASE_URL = "https://api.provider.example/v1"

CHAT_SSE = (
    b'data: {"id":"c1","model":"up","choices":[{"index":0,"delta":{"role":"assistant","content":"Mer"},"finish_reason":null}]}\n\n'
    b'data: {"id":"c1","model":"up","choices":[{"index":0,"delta":{"content":"haba"},"finish_reason":null}]}\n\n'
    b'data: {"id":"c1","model":"up","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
    b'data: {"id":"c1","model":"up","choices":[],"usage":{"prompt_tokens":12,"completion_tokens":4}}\n\n'
    b"data: [DONE]\n\n"
)


def _proxy(monkeypatch, handler):
    """A proxy wired to a fake upstream; returns it with the requests it sent and the rows it logged."""
    proxy = OllamaProxy()
    sent, logged = [], []

    def recording_handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return handler(request)

    async def log_activity(**kwargs):
        logged.append(kwargs)

    async def no_metric(*args, **kwargs):
        return None

    client = httpx.AsyncClient(transport=httpx.MockTransport(recording_handler))

    async def get_client():
        return client

    monkeypatch.setattr(proxy, "_log_user_activity", log_activity)
    monkeypatch.setattr(proxy, "_record_node_metric_bg", no_metric)
    monkeypatch.setattr(proxy, "_get_http_client", get_client)
    return proxy, sent, logged


def _sse_upstream(body=CHAT_SSE, status=200):
    def handler(request):
        return httpx.Response(status, headers={"content-type": "text/event-stream"},
                              stream=httpx.ByteStream(body))
    return handler


async def _stream(proxy, data, *, node_type="openai", base_url=BASE_URL, group=None, username="alice"):
    from app.upstream_urls import compose_upstream_url

    response = await proxy._stream_with_failover(
        url=compose_upstream_url(base_url, "/api/chat", node_type),
        data=data,
        is_openai_endpoint=False,
        username=username,
        original_group=group,
        is_group_request=group is not None,
        tried_models={data["model"]},
        tried_nodes=set(),
        original_data=dict(data),
        endpoint="/api/chat",
        base_url=base_url,
        api_key="sk-node",
        start_time=time.monotonic(),
        node_type=node_type,
        bypass_node_access=True,
    )
    raw = b"".join([c if isinstance(c, bytes) else c.encode() async for c in response.body_iterator])
    return raw


async def _post(proxy, data, *, endpoint="/api/chat", node_type="openai", base_url=BASE_URL,
                group=None, username="alice"):
    from app.upstream_urls import compose_upstream_url

    return await proxy._non_streaming_with_failover(
        url=compose_upstream_url(base_url, endpoint, node_type),
        method="POST",
        data=data,
        endpoint=endpoint,
        is_openai_endpoint=False,
        username=username,
        original_group=group,
        is_group_request=group is not None,
        tried_models={data["model"]},
        tried_nodes=set(),
        model_name=data["model"],
        api_key="sk-node",
        start_time=time.monotonic(),
        node_type=node_type,
        bypass_node_access=True,
    )


def _chat(**extra):
    return {"model": "m", "messages": [{"role": "user", "content": "hi"}], **extra}


def _lines(raw):
    return [json.loads(line) for line in raw.decode().splitlines() if line.strip()]


# --- streaming ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_streamed_native_chat_is_sent_to_the_openai_endpoint_as_an_openai_request(monkeypatch):
    proxy, sent, _ = _proxy(monkeypatch, _sse_upstream())

    await _stream(proxy, _chat(stream=True, options={"temperature": 0.2, "num_ctx": 8192},
                               keep_alive="5m"))

    request = sent[0]
    assert str(request.url) == "https://api.provider.example/v1/chat/completions"
    body = json.loads(request.content)
    assert body == {
        "model": "m", "messages": [{"role": "user", "content": "hi"}],
        "stream": True, "temperature": 0.2,
    }
    assert request.headers["authorization"] == "Bearer sk-node"


@pytest.mark.asyncio
async def test_streamed_answer_reaches_the_client_as_ollama_ndjson(monkeypatch):
    proxy, _, _ = _proxy(monkeypatch, _sse_upstream())

    raw = await _stream(proxy, _chat(stream=True))

    assert b"data:" not in raw
    frames = _lines(raw)
    assert [f["message"]["content"] for f in frames] == ["Mer", "haba", ""]
    assert [f["done"] for f in frames] == [False, False, True]
    assert frames[-1]["done_reason"] == "stop"
    assert (frames[-1]["prompt_eval_count"], frames[-1]["eval_count"]) == (12, 4)


@pytest.mark.asyncio
async def test_streamed_answer_is_logged_with_the_upstream_token_counts(monkeypatch):
    proxy, _, logged = _proxy(monkeypatch, _sse_upstream())

    await _stream(proxy, _chat(stream=True))

    assert len(logged) == 1
    assert logged[0]["status_code"] == 200
    assert (logged[0]["prompt_tokens"], logged[0]["completion_tokens"]) == (12, 4)


@pytest.mark.asyncio
async def test_streamed_group_answer_carries_the_group_name(monkeypatch):
    proxy, _, _ = _proxy(monkeypatch, _sse_upstream())

    frames = _lines(await _stream(proxy, _chat(stream=True), group="fast-models"))

    assert {f["model"] for f in frames} == {"fast-models"}


@pytest.mark.asyncio
async def test_stream_without_a_trailing_newline_or_done_marker_is_still_closed(monkeypatch):
    body = (
        b'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":null}]}\n\n'
        b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}'
    )
    proxy, _, _ = _proxy(monkeypatch, _sse_upstream(body))

    frames = _lines(await _stream(proxy, _chat(stream=True)))

    assert [(f["message"]["content"], f["done"]) for f in frames] == [("ok", False), ("", True)]


@pytest.mark.asyncio
async def test_error_event_inside_the_stream_reaches_the_client_and_the_request_log(monkeypatch):
    body = (
        b'data: {"choices":[{"index":0,"delta":{"content":"par"},"finish_reason":null}]}\n\n'
        b'data: {"error":{"message":"upstream overloaded","code":529}}\n\n'
    )
    proxy, _, logged = _proxy(monkeypatch, _sse_upstream(body))

    frames = _lines(await _stream(proxy, _chat(stream=True)))

    assert frames[-1] == {"error": "upstream overloaded"}
    assert not any(f.get("done") for f in frames)
    assert len(logged) == 1
    assert logged[0]["status_code"] >= 500
    assert "upstream overloaded" in logged[0]["error_message"]


@pytest.mark.asyncio
async def test_upstream_rejection_is_reported_in_ollama_format(monkeypatch):
    def handler(request):
        return httpx.Response(400, json={"error": {"message": "bad request body"}})

    proxy, _, _ = _proxy(monkeypatch, handler)

    frames = _lines(await _stream(proxy, _chat(stream=True)))

    assert len(frames) == 1
    assert "bad request body" in json.dumps(frames[0]["error"])


@pytest.mark.asyncio
async def test_native_stream_from_an_ollama_node_is_untouched(monkeypatch):
    ndjson = (
        b'{"model":"m","message":{"role":"assistant","content":"hi"},"done":false}\n'
        b'{"model":"m","message":{"role":"assistant","content":""},"done":true,"prompt_eval_count":3,"eval_count":1}\n'
    )

    def handler(request):
        return httpx.Response(200, stream=httpx.ByteStream(ndjson))

    proxy, sent, _ = _proxy(monkeypatch, handler)

    raw = await _stream(proxy, _chat(stream=True, options={"num_ctx": 8192}),
                        node_type="ollama", base_url="http://ollama:11434")

    assert str(sent[0].url) == "http://ollama:11434/api/chat"
    assert json.loads(sent[0].content)["options"] == {"num_ctx": 8192}
    assert [f["done"] for f in _lines(raw)] == [False, True]


# --- not streaming ------------------------------------------------------------

def _completion_upstream(content="Merhaba"):
    def handler(request):
        return httpx.Response(200, json={
            "id": "c1", "object": "chat.completion", "model": "up",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16},
        })
    return handler


@pytest.mark.asyncio
async def test_native_chat_without_streaming_is_answered_in_ollama_format(monkeypatch):
    proxy, sent, logged = _proxy(monkeypatch, _completion_upstream())

    answer = await _post(proxy, _chat(options={"num_predict": 64}))

    assert str(sent[0].url) == "https://api.provider.example/v1/chat/completions"
    assert json.loads(sent[0].content) == {
        "model": "m", "messages": [{"role": "user", "content": "hi"}],
        "stream": False, "max_tokens": 64,
    }
    assert answer["message"] == {"role": "assistant", "content": "Merhaba"}
    assert answer["done"] is True
    assert (answer["prompt_eval_count"], answer["eval_count"]) == (12, 4)
    assert "choices" not in answer
    assert (logged[0]["prompt_tokens"], logged[0]["completion_tokens"]) == (12, 4)


@pytest.mark.asyncio
async def test_group_answer_without_streaming_carries_the_group_name(monkeypatch):
    proxy, _, _ = _proxy(monkeypatch, _completion_upstream())

    answer = await _post(proxy, _chat(), group="fast-models")

    assert answer["model"] == "fast-models"


@pytest.mark.asyncio
async def test_vllm_node_serves_native_chat_too(monkeypatch):
    proxy, sent, _ = _proxy(monkeypatch, _completion_upstream())

    answer = await _post(proxy, _chat(), node_type="vllm", base_url="http://vllm:8000")

    assert str(sent[0].url) == "http://vllm:8000/v1/chat/completions"
    assert answer["message"]["content"] == "Merhaba"


@pytest.mark.asyncio
async def test_native_embed_is_served_by_the_openai_embeddings_endpoint(monkeypatch):
    def handler(request):
        return httpx.Response(200, json={
            "object": "list", "model": "up",
            "data": [{"index": 0, "embedding": [0.1, 0.2]}, {"index": 1, "embedding": [0.3, 0.4]}],
            "usage": {"prompt_tokens": 6, "total_tokens": 6},
        })

    proxy, sent, _ = _proxy(monkeypatch, handler)

    answer = await _post(proxy, {"model": "m", "input": ["a", "b"], "truncate": True},
                         endpoint="/api/embed")

    assert str(sent[0].url) == "https://api.provider.example/v1/embeddings"
    assert json.loads(sent[0].content) == {"model": "m", "input": ["a", "b"]}
    assert answer["embeddings"] == [[0.1, 0.2], [0.3, 0.4]]
    assert "data" not in answer


@pytest.mark.asyncio
async def test_legacy_embeddings_endpoint_gets_a_single_vector(monkeypatch):
    def handler(request):
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1, 0.2]}]})

    proxy, sent, _ = _proxy(monkeypatch, handler)

    answer = await _post(proxy, {"model": "m", "prompt": "hello"}, endpoint="/api/embeddings")

    assert json.loads(sent[0].content) == {"model": "m", "input": "hello"}
    assert answer == {"embedding": [0.1, 0.2]}


@pytest.mark.asyncio
async def test_native_chat_on_an_ollama_node_is_untouched_without_streaming(monkeypatch):
    def handler(request):
        return httpx.Response(200, json={
            "model": "m", "message": {"role": "assistant", "content": "hi"}, "done": True,
            "prompt_eval_count": 3, "eval_count": 1,
        })

    proxy, sent, _ = _proxy(monkeypatch, handler)

    answer = await _post(proxy, _chat(options={"num_ctx": 8192}),
                         node_type="ollama", base_url="http://ollama:11434")

    assert str(sent[0].url) == "http://ollama:11434/api/chat"
    assert json.loads(sent[0].content)["options"] == {"num_ctx": 8192}
    assert answer["message"]["content"] == "hi"


# --- failover between the two kinds of node -----------------------------------

NATIVE_NDJSON = (
    b'{"model":"m","message":{"role":"assistant","content":"native"},"done":false}\n'
    b'{"model":"m","message":{"role":"assistant","content":""},"done":true}\n'
)
NATIVE_ANSWER = {"model": "m", "message": {"role": "assistant", "content": "native"}, "done": True}
OPENAI_ANSWER = {
    "id": "c1", "object": "chat.completion", "model": "up",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "bridged"}, "finish_reason": "stop"}],
}
OPENAI_SSE = (
    b'data: {"choices":[{"index":0,"delta":{"content":"bridged"},"finish_reason":"stop"}]}\n\n'
    b"data: [DONE]\n\n"
)


def _failover_proxy(monkeypatch, next_node, stream):
    """First node answers 500; the node handed out by node selection answers in its own format."""
    proxy = OllamaProxy()
    sent = {}

    def upstream(request):
        sent[request.url.host] = (request.url.path, json.loads(request.content))
        if request.url.host == "first-node":
            return httpx.Response(500, json={"error": {"message": "boom"}})
        if request.url.path.endswith("/chat/completions"):
            return (httpx.Response(200, stream=httpx.ByteStream(OPENAI_SSE)) if stream
                    else httpx.Response(200, json=OPENAI_ANSWER))
        return (httpx.Response(200, stream=httpx.ByteStream(NATIVE_NDJSON)) if stream
                else httpx.Response(200, json=NATIVE_ANSWER))

    client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    selections = [next_node]

    async def get_client():
        return client

    async def select_node(model_name, **kw):
        return selections.pop(0) if selections else ("", None, "ollama", None, False)

    async def rebind(data, snapshot, base_url):
        return data

    async def noop(*args, **kw):
        return None

    monkeypatch.setattr(proxy, "_get_http_client", get_client)
    monkeypatch.setattr(proxy, "_select_node_url", select_node)
    monkeypatch.setattr(proxy, "_rebind_body_to_node", rebind)
    monkeypatch.setattr(proxy, "_log_user_activity", noop)
    monkeypatch.setattr(proxy, "_record_node_metric_bg", noop)
    return proxy, sent


async def _send_with_failover(proxy, first_base, first_type, stream):
    from app.upstream_urls import compose_upstream_url

    data = _chat(options={"temperature": 0.2, "num_ctx": 8192})
    common = dict(
        url=compose_upstream_url(first_base, "/api/chat", first_type), data=data,
        is_openai_endpoint=False, username=None, original_group=None, tried_models={"m"},
        tried_nodes=set(), endpoint="/api/chat", api_key=None, start_time=time.monotonic(),
        node_type=first_type, bypass_node_access=True,
    )
    if stream:
        response = await proxy._stream_with_failover(
            original_data=dict(data), base_url=first_base, **common)
        raw = b"".join([c if isinstance(c, bytes) else c.encode() async for c in response.body_iterator])
        frames = _lines(raw)
        return "".join(f["message"]["content"] for f in frames), frames[-1]["done"]
    answer = await proxy._non_streaming_with_failover(method="POST", model_name="m", **common)
    return answer["message"]["content"], answer["done"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_failover_from_an_ollama_node_to_an_openai_node_starts_translating(monkeypatch, stream):
    proxy, sent = _failover_proxy(monkeypatch, ("https://second-node/v1", None, "openai", None, False), stream)

    text, done = await _send_with_failover(proxy, "http://first-node:11434", "ollama", stream)

    assert sent["first-node"][0] == "/api/chat"
    assert sent["first-node"][1]["options"] == {"temperature": 0.2, "num_ctx": 8192}
    path, body = sent["second-node"]
    assert path == "/v1/chat/completions"
    assert "options" not in body and body["temperature"] == 0.2 and body["stream"] is stream
    assert (text, done) == ("bridged", True)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_failover_from_an_openai_node_to_an_ollama_node_stops_translating(monkeypatch, stream):
    proxy, sent = _failover_proxy(monkeypatch, ("http://second-node:11434", None, "ollama", None, False), stream)

    text, done = await _send_with_failover(proxy, "https://first-node/v1", "openai", stream)

    assert sent["first-node"][0] == "/v1/chat/completions"
    assert "options" not in sent["first-node"][1]
    path, body = sent["second-node"]
    assert path == "/api/chat"
    assert body["options"] == {"temperature": 0.2, "num_ctx": 8192}
    assert "temperature" not in body
    assert (text, done) == ("native", True)

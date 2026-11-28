"""The request body is adapted to the node it is sent to — on every attempt.

Bug 1: Ollama-only parameters (``keep_alive``, ``options.num_ctx`` ...) and
the parameters strict providers reject were stripped once, for the node
chosen first. After a failover the body went to the next node unadapted:
an OpenAI-compatible node received Ollama parameters and answered 4xx.

Bug 2: the default ``max_tokens`` injected for OpenAI-compatible nodes (4096)
is too small for Anthropic's OpenAI-compatible endpoint: thinking is on by
default there and is not returned, so the whole budget went to invisible
thinking and the stream ended with empty content and finish_reason "length".
"""

import json
import time

import httpx
import pytest

from app.proxy import (
    ANTHROPIC_DEFAULT_MAX_TOKENS,
    DEFAULT_MAX_TOKENS,
    OllamaProxy,
    _default_max_tokens,
    _strip_internal_for_wire,
    _strip_node_specific_params,
)

OLLAMA_BODY = {
    "model": "m",
    "messages": [{"role": "user", "content": "hi"}],
    "keep_alive": -1,
    "options": {"num_ctx": 8192, "temperature": 0.2},
}


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------

@pytest.mark.parametrize("node_type", ["openai", "vllm"])
def test_ollama_only_params_are_not_sent_to_openai_compatible_nodes(node_type):
    wire = _strip_node_specific_params(OLLAMA_BODY, node_type, "http://vllm:8000")

    assert "keep_alive" not in wire
    assert wire["options"] == {"temperature": 0.2}
    assert OLLAMA_BODY["keep_alive"] == -1  # input untouched
    assert OLLAMA_BODY["options"] == {"num_ctx": 8192, "temperature": 0.2}


def test_options_left_empty_are_dropped():
    wire = _strip_node_specific_params({"model": "m", "options": {"num_ctx": 8192}}, "vllm")

    assert "options" not in wire


@pytest.mark.parametrize("node_type", ["ollama", "antigravity", "bedrock", "cursor"])
def test_other_node_types_get_the_body_unchanged(node_type):
    assert _strip_node_specific_params(OLLAMA_BODY, node_type) == OLLAMA_BODY


def test_nvidia_endpoints_get_only_the_params_they_accept():
    body = {**OLLAMA_BODY, "tools": [{"type": "function"}], "tool_choice": "auto",
            "stream_options": {"include_usage": True}, "user": "ayse", "temperature": 0.1}

    wire = _strip_node_specific_params(body, "vllm", "https://integrate.api.nvidia.com")

    assert set(wire) == {"model", "messages", "temperature"}


@pytest.mark.parametrize("node_type", ["openai", "vllm"])
def test_adaptive_thinking_is_not_sent_to_openai_compatible_nodes(node_type):
    body = {"model": "opus-5-5", "messages": [], "thinking": {"type": "adaptive", "display": "summarized"}}

    wire = _strip_node_specific_params(body, node_type, "https://api.anthropic.com/v1")

    assert "thinking" not in wire
    assert body["thinking"] == {"type": "adaptive", "display": "summarized"}


def test_enabled_thinking_is_still_sent_to_openai_compatible_nodes():
    body = {"model": "opus-5-5", "messages": [], "thinking": {"type": "enabled", "budget_tokens": 2048}}

    wire = _strip_node_specific_params(body, "vllm", "https://api.anthropic.com/v1")

    assert wire["thinking"] == {"type": "enabled", "budget_tokens": 2048}


def test_non_dict_bodies_pass_through():
    assert _strip_node_specific_params(None, "vllm") is None
    assert _strip_internal_for_wire(None) is None


def test_internal_keys_never_reach_the_wire():
    body = {"model": "m", "_preferred_node_ids": [1], "_routing_trace": object(), "messages": []}

    wire = _strip_internal_for_wire(body)

    assert wire == {"model": "m", "messages": []}
    assert "_preferred_node_ids" in body  # input untouched


def test_anthropic_gets_room_for_thinking_plus_answer():
    assert _default_max_tokens("https://api.anthropic.com/v1") == ANTHROPIC_DEFAULT_MAX_TOKENS
    assert ANTHROPIC_DEFAULT_MAX_TOKENS > DEFAULT_MAX_TOKENS
    # Anthropic can reject long non-streaming requests above roughly 21k.
    assert ANTHROPIC_DEFAULT_MAX_TOKENS < 21000


def test_other_hosts_keep_the_default():
    for url in ("http://vllm:8000/v1", "https://api.openai.com/v1", None, ""):
        assert _default_max_tokens(url) == DEFAULT_MAX_TOKENS


def test_lookalike_host_is_not_treated_as_anthropic():
    assert _default_max_tokens("https://evilanthropic.com/v1") == DEFAULT_MAX_TOKENS
    assert _default_max_tokens("https://api.anthropic.com.evil.io/v1") == DEFAULT_MAX_TOKENS


# --------------------------------------------------------------------------
# Every attempt sends a body adapted to its own node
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


def _failover_proxy(monkeypatch, next_node, stream):
    """First node answers 500, the node returned by node selection answers 200; records each body sent."""
    proxy = OllamaProxy()
    sent = {}

    def upstream(request):
        sent[request.url.host] = json.loads(request.content)
        if request.url.host == "first-node":
            return httpx.Response(500, json={"error": {"message": "boom"}})
        if stream:
            return httpx.Response(200, stream=httpx.ByteStream(CHAT_SSE))
        return httpx.Response(200, json=CHAT)

    client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    selections = [next_node]

    async def get_client():
        return client

    async def select_node(model_name, **kw):
        return selections.pop(0) if selections else ("", None, "ollama", None, False)

    async def rebind(data, snapshot, base_url):
        return data

    async def noop(**kw):
        return None

    monkeypatch.setattr(proxy, "_get_http_client", get_client)
    monkeypatch.setattr(proxy, "_select_node_url", select_node)
    monkeypatch.setattr(proxy, "_rebind_body_to_node", rebind)
    monkeypatch.setattr(proxy, "_log_user_activity", noop)
    return proxy, sent


async def _send(proxy, first_type, stream):
    endpoint = "/v1/chat/completions"
    url = f"http://first-node:8000{endpoint}"
    data = dict(OLLAMA_BODY)
    if stream:
        response = await proxy._stream_with_failover(
            url=url, data=data, is_openai_endpoint=True, username=None, original_group=None,
            tried_models={"m"}, tried_nodes=set(), original_data=dict(data), endpoint=endpoint,
            base_url="http://first-node:8000", api_key=None, start_time=time.monotonic(),
            node_type=first_type, bypass_node_access=True,
        )
        async for _ in response.body_iterator:
            pass
        return
    await proxy._non_streaming_with_failover(
        url=url, method="POST", data=data, endpoint=endpoint, is_openai_endpoint=True,
        username=None, original_group=None, tried_models={"m"}, tried_nodes=set(),
        model_name="m", api_key=None, start_time=time.monotonic(),
        node_type=first_type, bypass_node_access=True,
    )


VLLM_NODE = ("http://second-node:8000", None, "vllm", None, False)
OLLAMA_NODE = ("http://second-node:11434", None, "ollama", None, False)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_failover_from_ollama_to_an_openai_compatible_node_drops_ollama_params(monkeypatch, stream):
    proxy, sent = _failover_proxy(monkeypatch, VLLM_NODE, stream)

    await _send(proxy, "ollama", stream)

    assert sent["first-node"]["keep_alive"] == -1
    assert sent["first-node"]["options"]["num_ctx"] == 8192
    assert "keep_alive" not in sent["second-node"]
    assert sent["second-node"]["options"] == {"temperature": 0.2}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_failover_from_an_openai_compatible_node_to_ollama_keeps_ollama_params(monkeypatch, stream):
    proxy, sent = _failover_proxy(monkeypatch, OLLAMA_NODE, stream)

    await _send(proxy, "vllm", stream)

    assert "keep_alive" not in sent["first-node"]
    assert sent["first-node"]["options"] == {"temperature": 0.2}
    assert sent["second-node"]["keep_alive"] == -1
    assert sent["second-node"]["options"]["num_ctx"] == 8192


# --------------------------------------------------------------------------
# Default max_tokens
# --------------------------------------------------------------------------

async def _body_dispatched_to(monkeypatch, base_url, body, endpoint="/v1/chat/completions"):
    """The body the proxy hands to the failover wrapper for a request routed to ``base_url``."""
    from app.services.system_prompt_service import system_prompt_service

    proxy = OllamaProxy()
    captured = {}

    async def noop(*a, **kw):
        return None

    async def identity(data):
        return dict(data)

    async def select_node(model_name, **kw):
        return (base_url, None, "vllm", None, False)

    async def dispatch(**kw):
        captured.update(kw["data"])
        return {}

    async def no_system_prompts(data, **kw):
        return data

    monkeypatch.setattr(proxy, "_ensure_mappings_loaded", noop)
    monkeypatch.setattr(proxy, "_resolve_model_groups", identity)
    monkeypatch.setattr(proxy, "_select_node_url", select_node)
    monkeypatch.setattr(proxy, "_resolve_selected_node", noop)
    monkeypatch.setattr(proxy, "_non_streaming_with_failover", dispatch)
    monkeypatch.setattr(system_prompt_service, "apply_to_request", no_system_prompts)

    await proxy.proxy_request(method="POST", endpoint=endpoint, data=body)
    return captured


@pytest.mark.asyncio
@pytest.mark.parametrize("base_url, expected", [
    ("https://api.anthropic.com/v1", ANTHROPIC_DEFAULT_MAX_TOKENS),
    ("http://vllm:8000", DEFAULT_MAX_TOKENS),
])
async def test_default_max_tokens_depends_on_the_node(monkeypatch, base_url, expected):
    sent = await _body_dispatched_to(monkeypatch, base_url, {"model": "m", "messages": []})

    assert sent["max_tokens"] == expected


@pytest.mark.asyncio
async def test_a_client_supplied_limit_is_left_alone(monkeypatch):
    sent = await _body_dispatched_to(
        monkeypatch, "https://api.anthropic.com/v1", {"model": "m", "messages": [], "max_tokens": 512},
    )

    assert sent["max_tokens"] == 512


@pytest.mark.asyncio
async def test_an_ollama_client_limit_counts_as_a_client_supplied_limit(monkeypatch):
    # /api/chat carries its output limit in options.num_predict; a default
    # max_tokens added on top would silently replace it on the node.
    sent = await _body_dispatched_to(
        monkeypatch, "http://vllm:8000",
        {"model": "m", "messages": [], "options": {"num_predict": 64}}, endpoint="/api/chat",
    )

    assert "max_tokens" not in sent
    assert sent["options"] == {"num_predict": 64}


@pytest.mark.asyncio
async def test_an_unlimited_ollama_client_still_gets_the_default(monkeypatch):
    # num_predict -1 means "no limit" to Ollama; there is nothing to send to
    # an OpenAI-compatible node, which then needs the default like any other.
    sent = await _body_dispatched_to(
        monkeypatch, "http://vllm:8000",
        {"model": "m", "messages": [], "options": {"num_predict": -1}}, endpoint="/api/chat",
    )

    assert sent["max_tokens"] == DEFAULT_MAX_TOKENS


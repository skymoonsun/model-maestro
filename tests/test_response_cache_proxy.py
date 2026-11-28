"""The response cache in the request path: a repeated request is answered without asking a model again."""

import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.responses import StreamingResponse

import app.background_tasks as bt
from app.proxy import OllamaProxy

CHAT = "/v1/chat/completions"
ANSWER = {"id": "x", "model": "big", "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
              "role": "assistant", "content": None,
              "tool_calls": [{"id": "call_1", "type": "function",
                              "function": {"name": "lookup", "arguments": '{"q": 1}'}}]}}],
          "usage": {"prompt_tokens": 30, "completion_tokens": 12, "total_tokens": 42}}
SSE = (b'data: {"id":"x","model":"big","choices":[{"index":0,"delta":{"role":"assistant","content":"hel"}}]}\n\n'
       b'data: {"id":"x","model":"big","choices":[{"index":0,"delta":{"content":"lo"},"finish_reason":"stop"}]}\n\n'
       b'data: {"id":"x","model":"big","choices":[],"usage":{"prompt_tokens":9,"completion_tokens":2,"total_tokens":11}}\n\n'
       b"data: [DONE]\n\n")


class _Redis:
    def __init__(self):
        self.store = {}

    async def get(self, key):
        return self.store.get(key)

    async def setex(self, key, ttl, value):
        self.store[key] = value

    async def hset(self, *a):
        return None

    async def hdel(self, *a):
        return 0

    async def publish(self, *a):
        return None


@pytest.fixture
def gateway(monkeypatch):
    """A proxy with one upstream, the cache switched on for group 'fast', and what it logged."""
    import app.redis as redis_module
    from app.config import model_group_manager
    from app.services import config_manager
    from app.services.system_prompt_service import system_prompt_service

    state = SimpleNamespace(upstream_calls=0, status=200, logs=[], redis=_Redis(), prompt="",
                            settings={"cache.enabled": "true", "cache.ttl_sec": "600"},
                            groups={"fast": (True, "isolated")})

    def upstream(request):
        state.upstream_calls += 1
        if state.status != 200:
            return httpx.Response(state.status, json={"error": {"message": "nope"}})
        if json.loads(request.content).get("stream"):
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=httpx.ByteStream(SSE))
        return httpx.Response(200, json=ANSWER)

    client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    proxy = OllamaProxy()

    async def noop(*a, **kw):
        return None

    async def resolve_groups(data):
        return {**data, "model": "big"} if data.get("model") == "fast" else dict(data)

    async def select_node(model_name, **kw):
        return ("https://api.openai.com/v1", "key", "openai", None, False)

    async def get_client(*a, **kw):
        return client

    async def inject(data, **kw):
        if not state.prompt:
            return data
        return {**data, "messages": [{"role": "system", "content": state.prompt}, *data["messages"]]}

    async def queue(**kwargs):
        state.logs.append(kwargs)

    monkeypatch.setattr(redis_module, "redis_manager", SimpleNamespace(redis_client=state.redis, _connected=True))
    monkeypatch.setattr(config_manager, "_config_cache", state.settings)
    monkeypatch.setattr(model_group_manager, "is_group", lambda name: name in state.groups)
    monkeypatch.setattr(model_group_manager, "get_cache_settings",
                        lambda name: state.groups.get(name, (False, "isolated")))
    monkeypatch.setattr(proxy, "_ensure_mappings_loaded", noop)
    monkeypatch.setattr(proxy, "_resolve_model_groups", resolve_groups)
    monkeypatch.setattr(proxy, "_select_node_url", select_node)
    monkeypatch.setattr(proxy, "_resolve_selected_node", noop)
    monkeypatch.setattr(proxy, "_resolve_selected_node_id", noop)
    monkeypatch.setattr(proxy, "_get_http_client", get_client)
    monkeypatch.setattr(proxy, "_enforce_auto_limits", noop)
    monkeypatch.setattr(proxy, "_find_group_for_model", lambda name: name if name in state.groups else None)
    monkeypatch.setattr(system_prompt_service, "apply_to_request", inject)
    monkeypatch.setattr(bt, "queue_activity_log_async", queue)
    state.proxy = proxy
    return state


async def _ask(gateway, text="hi", model="fast", user="alice", stream=False, headers=None, temperature=0):
    body = {"model": model, "messages": [{"role": "user", "content": text}], "temperature": temperature}
    if stream:
        body["stream"] = True
    result = await gateway.proxy.proxy_request(
        method="POST", endpoint=CHAT, data=body, stream=stream, username=user, client_headers=headers)
    if isinstance(result, StreamingResponse):
        chunks = [chunk async for chunk in result.body_iterator]
        return b"".join(c if isinstance(c, bytes) else c.encode() for c in chunks), result
    return result, None


# --- plain answers ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_repeated_request_is_answered_from_the_cache_exactly_as_before(gateway):
    first, _ = await _ask(gateway)
    second, _ = await _ask(gateway)

    assert gateway.upstream_calls == 1
    assert second == first and second["choices"][0]["message"]["tool_calls"][0]["id"] == "call_1"


@pytest.mark.asyncio
async def test_a_hit_is_logged_as_one_with_what_it_saved(gateway):
    await _ask(gateway)
    await _ask(gateway)

    miss, hit = gateway.logs
    assert (miss["prompt_tokens"], miss.get("cache_status")) == (30, None)
    assert (hit["cache_status"], hit["prompt_tokens"], hit["completion_tokens"], hit["status_code"]) == ("hit", 0, 0, 200)
    assert hit["cache_saved"]["prompt_tokens"] == 30 and hit["cache_saved"]["completion_tokens"] == 12
    assert hit["cache_saved"]["served_base_url"].startswith("https://api.openai.com")
    assert (hit["model_name"], hit["model_group"]) == ("big", "fast")


@pytest.mark.asyncio
async def test_another_question_user_or_system_prompt_is_not_a_hit(gateway):
    await _ask(gateway)
    await _ask(gateway, text="something else")
    await _ask(gateway, user="bob")
    gateway.prompt = "Answer in French."
    await _ask(gateway)

    assert gateway.upstream_calls == 4


@pytest.mark.asyncio
async def test_a_group_with_global_scope_shares_answers_between_users(gateway):
    gateway.groups["fast"] = (True, "global")

    await _ask(gateway, user="alice")
    await _ask(gateway, user="bob")

    assert gateway.upstream_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["master-off", "group-off", "warm", "plain-model"])
async def test_nothing_is_cached_unless_it_is_switched_on(gateway, change):
    kwargs = {}
    if change == "master-off":
        gateway.settings["cache.enabled"] = "false"
    elif change == "group-off":
        gateway.groups["fast"] = (False, "isolated")
    elif change == "warm":
        kwargs["temperature"] = 0.8
    else:
        kwargs["model"] = "big"

    await _ask(gateway, **kwargs)
    await _ask(gateway, **kwargs)

    assert gateway.upstream_calls == 2 and gateway.redis.store == {}


@pytest.mark.asyncio
async def test_a_failed_request_is_not_cached(gateway):
    from fastapi import HTTPException

    gateway.status = 400
    with pytest.raises(HTTPException):
        await _ask(gateway)
    after_failure = gateway.upstream_calls
    assert gateway.redis.store == {}
    gateway.status = 200
    answer, _ = await _ask(gateway)

    assert gateway.redis.store != {} and gateway.upstream_calls == after_failure + 1  # asked again: nothing was kept
    assert answer == ANSWER | {"model": "fast"}


@pytest.mark.asyncio
async def test_the_client_can_ask_for_a_fresh_answer_or_stay_out(gateway):
    await _ask(gateway)
    await _ask(gateway, headers={"X-Maestro-Cache": "no-cache"})   # asks again, and refreshes the entry
    await _ask(gateway)                                            # served from it
    await _ask(gateway, text="private", headers={"x-maestro-cache": "no-store"})
    await _ask(gateway, text="private", headers={"x-maestro-cache": "no-store"})

    assert gateway.upstream_calls == 4 and len(gateway.redis.store) == 1


@pytest.mark.asyncio
async def test_a_plain_answer_from_the_cache_tells_the_client_so(gateway):
    from fastapi.responses import JSONResponse

    from app.proxy import with_cache_headers

    miss, _ = await _ask(gateway)
    passed_through = with_cache_headers(miss)
    hit, _ = await _ask(gateway)
    marked = with_cache_headers(hit)

    assert passed_through is miss
    assert isinstance(marked, JSONResponse) and marked.headers["x-maestro-cache"] == "HIT"
    assert json.loads(marked.body) == miss and int(marked.headers["x-maestro-cache-age"]) >= 0


# --- streamed answers -------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_streamed_answer_is_replayed_chunk_for_chunk(gateway):
    first, _ = await _ask(gateway, stream=True)
    second, response = await _ask(gateway, stream=True)

    assert gateway.upstream_calls == 1
    assert second == first and b"[DONE]" in second
    assert response.headers["x-maestro-cache"] == "HIT" and response.media_type.startswith("text/event-stream")
    assert gateway.logs[1]["cache_status"] == "hit" and gateway.logs[1]["cache_saved"]["prompt_tokens"] == 9


@pytest.mark.asyncio
async def test_plain_and_streamed_answers_are_cached_apart(gateway):
    await _ask(gateway)
    await _ask(gateway, stream=True)
    plain, _ = await _ask(gateway)
    streamed, _ = await _ask(gateway, stream=True)

    assert gateway.upstream_calls == 2
    assert isinstance(plain, dict) and streamed.startswith(b"data: ")


@pytest.mark.asyncio
async def test_the_caches_header_is_not_sent_to_the_provider(gateway, monkeypatch):
    seen = {}
    original = gateway.proxy._get_http_client

    def upstream(request):
        seen.update(request.headers)
        return httpx.Response(200, json=ANSWER)

    client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))

    async def get_client(*a, **kw):
        return client

    monkeypatch.setattr(gateway.proxy, "_get_http_client", get_client)

    await _ask(gateway, headers={"X-Maestro-Cache": "no-cache", "X-Custom": "kept"})

    assert "x-maestro-cache" not in seen and seen.get("x-custom") == "kept"
    assert original is not None

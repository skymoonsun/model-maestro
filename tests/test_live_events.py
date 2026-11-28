"""The live view: which requests are in flight, and a feed of them starting and ending."""

import asyncio
import json
import time

import httpx
import pytest

from app import request_facts
from app.proxy import OllamaProxy
from app.services import live_events


class _PubSub:
    def __init__(self, redis):
        self._redis, self._queue = redis, asyncio.Queue()

    async def subscribe(self, channel):
        self._redis.subscribers.append(self._queue)

    async def get_message(self, ignore_subscribe_messages=True, timeout=None):
        try:
            return {"type": "message", "data": await asyncio.wait_for(self._queue.get(), timeout)}
        except asyncio.TimeoutError:
            return None

    async def unsubscribe(self, channel):
        self._redis.subscribers.remove(self._queue)

    async def close(self):
        self._redis.closed += 1


class _Redis:
    def __init__(self):
        self.hash, self.published, self.subscribers, self.closed = {}, [], [], 0

    async def hset(self, key, field, value):
        self.hash[field] = value

    async def hdel(self, key, *fields):
        return sum(1 for field in fields if self.hash.pop(field, None) is not None)

    async def hgetall(self, key):
        return dict(self.hash)

    async def publish(self, channel, message):
        self.published.append(json.loads(message))
        for queue in self.subscribers:
            queue.put_nowait(message)

    def pubsub(self):
        return _PubSub(self)


@pytest.fixture
def redis(monkeypatch):
    import app.redis as redis_module
    from types import SimpleNamespace

    fake = _Redis()
    monkeypatch.setattr(redis_module, "redis_manager", SimpleNamespace(redis_client=fake, _connected=True))
    request_facts.start()
    return fake


def _types(redis):
    return [event["type"] for event in redis.published]


# --- one request's life ---------------------------------------------------------

@pytest.mark.asyncio
async def test_a_request_is_in_flight_from_its_start_to_its_end(redis):
    await live_events.start_current("alice", "fast", "OpenAI-Compatible", "/v1/chat/completions")
    (during,) = await live_events.get_inflight()
    await live_events.end_current(200, duration_ms=120, total_tokens=42)

    assert (during["username"], during["model"], during["url_path"]) == ("alice", "fast", "/v1/chat/completions")
    assert await live_events.get_inflight() == []
    start, end = redis.published
    assert start["rid"] == end["rid"] and _types(redis) == ["start", "end"]
    assert (end["status_code"], end["duration_ms"], end["total_tokens"]) == (200, 120, 42)


@pytest.mark.asyncio
async def test_the_feed_follows_the_model_that_serves_the_request(redis):
    await live_events.start_current("alice", "fast", None, "/api/chat")
    await live_events.update_current(model="big", group="fast")
    await live_events.update_current(model="big", group="fast")  # nothing new: no event
    await live_events.update_current(model="spare")

    assert _types(redis) == ["start", "update", "update"]
    assert [(e["model"], e["group"]) for e in redis.published] == [("fast", None), ("big", "fast"), ("spare", "fast")]
    assert (await live_events.get_inflight())[0]["model"] == "spare"


@pytest.mark.asyncio
async def test_a_request_ends_once_and_is_not_brought_back(redis):
    await live_events.start_current("alice", "m", None, "/api/chat")
    await live_events.end_current(502, total_tokens=0)
    await live_events.end_current(200)                 # the fallback, after the real end
    await live_events.update_current(model="late")     # must not recreate the entry

    assert _types(redis) == ["start", "end"] and redis.published[-1]["status_code"] == 502
    assert await live_events.get_inflight() == [] and not live_events.is_tracked()


@pytest.mark.asyncio
async def test_a_request_that_was_never_announced_publishes_nothing(redis):
    await live_events.update_current(model="x")
    await live_events.end_current(200)

    assert redis.published == []


@pytest.mark.asyncio
async def test_without_redis_there_is_no_live_view_and_no_error(monkeypatch):
    import app.redis as redis_module

    monkeypatch.setattr(redis_module, "redis_manager", None)
    request_facts.start()

    await live_events.start_current("alice", "m", None, "/api/chat")
    await live_events.end_current(200)

    assert await live_events.get_inflight() == []


@pytest.mark.asyncio
async def test_a_long_request_stays_but_one_that_never_ended_is_dropped(redis):
    now = time.time()
    redis.hash["long"] = json.dumps({"rid": "long", "ts": now - 900, "model": "m"})
    redis.hash["dead"] = json.dumps({"rid": "dead", "ts": now - live_events.STALE_AFTER_SEC - 5, "model": "m"})
    redis.hash["junk"] = "{not json"

    assert [entry["rid"] for entry in await live_events.get_inflight()] == ["long"]
    assert sorted(redis.hash) == ["long"]


# --- streamed answers -----------------------------------------------------------

@pytest.mark.asyncio
async def test_a_stream_ends_when_its_body_is_over(redis):
    async def body():
        yield b"a"
        yield b"b"

    await live_events.start_current(None, "m", None, "/api/chat")
    chunks = [chunk async for chunk in live_events.end_after_body(body())]

    assert chunks == [b"a", b"b"] and redis.published[-1]["status_code"] == 200


@pytest.mark.asyncio
async def test_a_stream_the_client_walked_away_from_ends_as_aborted(redis):
    async def body():
        yield b"a"
        yield b"b"

    await live_events.start_current(None, "m", None, "/api/chat")
    stream = live_events.end_after_body(body())
    await stream.__anext__()
    await stream.aclose()

    assert (redis.published[-1]["type"], redis.published[-1]["status_code"]) == ("end", 499)


@pytest.mark.asyncio
async def test_the_loggers_outcome_wins_over_the_streams_fallback(redis):
    async def body():
        yield b"a"
        await live_events.end_current(429, total_tokens=7)  # what the request logger does at the end

    await live_events.start_current("alice", "m", None, "/api/chat")
    _ = [chunk async for chunk in live_events.end_after_body(body())]

    assert _types(redis) == ["start", "end"] and redis.published[-1]["status_code"] == 429


# --- the feed -------------------------------------------------------------------

@pytest.mark.asyncio
async def test_feed_opens_with_a_snapshot_then_relays_events_and_keeps_the_line_open(redis):
    await live_events.start_current("alice", "m", None, "/api/chat")
    feed = live_events.stream_events(keepalive_sec=0.05)

    snapshot = await feed.__anext__()
    await live_events.end_current(200)
    relayed = await feed.__anext__()
    idle = await feed.__anext__()
    await feed.aclose()

    assert snapshot.startswith("event: snapshot\ndata: ") and '"model": "m"' in snapshot
    assert json.loads(relayed[len("data: "):])["type"] == "end"
    assert idle == ": keep-alive\n\n"
    assert redis.subscribers == [] and redis.closed == 1


# --- through the proxy ----------------------------------------------------------

def _proxy(monkeypatch, status=200):
    from app.services.system_prompt_service import system_prompt_service

    proxy = OllamaProxy()
    body = {"model": "big", "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}}
    client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(status, json=body if status == 200 else {"error": "nope"})))

    async def noop(*a, **kw):
        return None

    async def resolve_groups(data):
        return {**data, "model": "big"} if data.get("model") == "fast" else dict(data)

    async def select_node(model_name, **kw):
        return ("https://api.openai.com/v1", "key", "openai", None, False)

    async def get_client(*a, **kw):
        return client

    async def unchanged(data, **kw):
        return data

    from app.config import model_group_manager

    monkeypatch.setattr(proxy, "_ensure_mappings_loaded", noop)
    monkeypatch.setattr(proxy, "_resolve_model_groups", resolve_groups)
    monkeypatch.setattr(proxy, "_select_node_url", select_node)
    monkeypatch.setattr(proxy, "_resolve_selected_node", noop)
    monkeypatch.setattr(proxy, "_resolve_selected_node_id", noop)
    monkeypatch.setattr(proxy, "_get_http_client", get_client)
    monkeypatch.setattr(proxy, "_enforce_auto_limits", noop)
    monkeypatch.setattr(proxy, "_find_group_for_model", lambda name: None)
    monkeypatch.setattr(model_group_manager, "is_group", lambda name: name == "fast")
    monkeypatch.setattr(system_prompt_service, "apply_to_request", unchanged)
    import app.background_tasks as bt

    monkeypatch.setattr(bt, "queue_activity_log_async", noop)
    return proxy


def _chat(model="fast"):
    return {"model": model, "messages": [{"role": "user", "content": "hi"}]}


@pytest.mark.asyncio
async def test_a_group_request_is_announced_resolved_and_ended_with_its_outcome(redis, monkeypatch):
    proxy = _proxy(monkeypatch)

    await proxy.proxy_request(method="POST", endpoint="/v1/chat/completions", data=_chat(), username="alice",
                              source="OpenAI-Compatible", url_path="/v1/chat/completions")

    start, update, end = redis.published
    assert (start["type"], start["model"], start["username"], start["source"]) == (
        "start", "fast", "alice", "OpenAI-Compatible")
    assert (update["type"], update["model"], update["group"]) == ("update", "big", "fast")
    assert (end["type"], end["status_code"], end["total_tokens"], end["model"]) == ("end", 200, 7, "big")
    assert redis.hash == {}


@pytest.mark.asyncio
async def test_a_failed_request_ends_with_its_status(redis, monkeypatch):
    from fastapi import HTTPException

    proxy = _proxy(monkeypatch, status=400)

    with pytest.raises(HTTPException):
        await proxy.proxy_request(method="POST", endpoint="/v1/chat/completions", data=_chat("big"), username="alice")

    assert _types(redis) == ["start", "end"] and redis.published[-1]["status_code"] == 400
    assert redis.hash == {}


@pytest.mark.asyncio
async def test_a_request_nobody_is_logged_for_still_ends(redis, monkeypatch):
    proxy = _proxy(monkeypatch)

    await proxy.proxy_request(method="POST", endpoint="/v1/chat/completions", data=_chat("big"), username=None)

    assert _types(redis) == ["start", "end"] and redis.hash == {}


@pytest.mark.asyncio
async def test_listing_models_and_the_gateways_own_calls_are_not_announced(redis, monkeypatch):
    import app.proxy as proxy_module
    from app import internal_calls

    proxy = _proxy(monkeypatch)
    monkeypatch.setattr(proxy_module, "ollama_proxy", proxy)

    await internal_calls.chat_text("big", [{"role": "user", "content": "classify"}], 5.0)
    try:
        await proxy.proxy_request(method="GET", endpoint="/api/tags")
    except Exception:
        pass

    assert redis.published == []

"""Exact response cache: when an answer may be reused, under which key, and how it is kept."""

import json
from types import SimpleNamespace

import pytest

from app import request_facts, response_cache
from app.response_cache import (
    CachePlan,
    client_directive,
    exact_key,
    is_cacheable_request,
    is_cacheable_response,
    plan_for,
    scope_for,
)

CHAT = "/v1/chat/completions"


def _body(text="hi", **extra):
    return {"model": "big", "messages": [{"role": "user", "content": text}], "temperature": 0, **extra}


# --- which requests ---------------------------------------------------------------

@pytest.mark.parametrize("endpoint, body, expected", [
    (CHAT, _body(), (True, "")),
    ("/api/chat", {"messages": [{"role": "user", "content": "x"}], "options": {"temperature": 0}}, (True, "")),
    ("/api/generate", _body(), (False, "endpoint")),
    ("/v1/embeddings", _body(), (False, "endpoint")),
    (CHAT, {"temperature": 0}, (False, "no-messages")),
    (CHAT, _body(temperature=0.7), (False, "temperature")),
    (CHAT, {"messages": [{"role": "user", "content": "x"}]}, (False, "temperature")),
    (CHAT, _body(temperature=False), (False, "temperature")),
    (CHAT, "not a body", (False, "no-messages")),
], ids=["chat", "native", "generate", "embeddings", "no-messages", "warm", "unset-temperature", "bool", "garbage"])
def test_only_deterministic_chat_requests_are_reusable(endpoint, body, expected):
    assert is_cacheable_request(endpoint, body) == expected


def test_an_admin_can_allow_any_temperature():
    assert is_cacheable_request(CHAT, _body(temperature=1.2), allow_nonzero_temperature=True) == (True, "")


# --- the key ----------------------------------------------------------------------

def _key(body=None, model="fast", stream=False, scope="user:alice", endpoint=CHAT):
    return exact_key(endpoint, body or _body(), model, stream, scope)


def test_same_request_same_key_whatever_the_order_of_its_fields():
    shuffled = {"temperature": 0, "messages": [{"content": "hi", "role": "user"}], "model": "big"}

    assert _key() == _key(shuffled) and _key().startswith("maestro:cache:v1:")


@pytest.mark.parametrize("other", [
    {"body": _body("something else")},
    {"body": _body(max_tokens=10)},
    {"body": _body(tools=[{"type": "function", "function": {"name": "f"}}])},
    {"model": "other-group"},
    {"stream": True},
    {"scope": "user:bob"},
    {"scope": "global"},
    {"endpoint": "/api/chat"},
], ids=["text", "parameter", "tools", "requested-model", "shape", "user", "global", "endpoint"])
def test_anything_that_could_change_the_answer_changes_the_key(other):
    assert _key(**other) != _key()


def test_what_does_not_change_the_answer_does_not_change_the_key():
    assert _key(_body(stream=True, stream_options={"include_usage": True})) == _key()
    assert _key(_body(_flow_state={"group": "fast"}, _auth={"username": "alice"})) == _key()
    # the member a group happened to resolve to
    assert _key({**_body(), "model": "small"}) == _key()


def test_scope():
    assert scope_for("alice", "isolated") == "user:alice" and scope_for("alice", None) == "user:alice"
    assert scope_for("alice", "global") == "global" and scope_for(None, "global") == "global"
    assert scope_for(None, "isolated") is None  # nobody to keep it for


# --- what the client asks for -------------------------------------------------------

def test_client_directive():
    assert client_directive({"X-Maestro-Cache": "No-Cache"}) == "no-cache"
    assert client_directive({"x-maestro-cache": " no-store "}) == "no-store"
    assert client_directive({"x-maestro-cache": "please"}) is None
    assert client_directive({"cache-control": "no-cache"}) is None  # browsers send this on their own
    assert client_directive(None) is None


# --- the decision -------------------------------------------------------------------

@pytest.fixture
def config(monkeypatch):
    from app.config import model_group_manager
    from app.services import config_manager

    values = {"cache.enabled": "true", "cache.ttl_sec": "600"}
    groups = {"fast": (True, "isolated"), "shared": (True, "global"), "off": (False, "isolated")}
    monkeypatch.setattr(config_manager, "_config_cache", values)
    monkeypatch.setattr(model_group_manager, "get_cache_settings", lambda name: groups.get(name, (False, "isolated")))
    return values


def _plan(**overrides):
    args = dict(method="POST", endpoint=CHAT, body=_body(), requested_model="fast", stream=False,
                username="alice", group="fast", headers=None)
    return plan_for(**{**args, **overrides})


def test_a_group_with_the_cache_on_gets_a_plan(config):
    plan = _plan()

    assert plan == CachePlan(key=_key(), ttl=600, lookup=True, store=True)


@pytest.mark.parametrize("overrides", [
    {"group": "off"}, {"group": "unknown"}, {"group": None, "requested_model": "big"},
    {"method": "GET"}, {"endpoint": "/api/generate"}, {"body": _body(temperature=1)},
    {"username": None}, {"headers": {"x-maestro-cache": "no-store"}}, {"requested_model": None},
], ids=["group-off", "no-such-group", "plain-model", "get", "endpoint", "warm", "nobody", "no-store", "no-model"])
def test_when_the_cache_stays_out_of_it(config, overrides):
    assert _plan(**overrides) is None


def test_the_master_switch_and_a_zero_ttl_turn_everything_off(config):
    config["cache.enabled"] = "false"
    assert _plan() is None
    config.update({"cache.enabled": "true", "cache.ttl_sec": "0"})
    assert _plan() is None


def test_requests_that_name_a_model_need_their_own_switch(config):
    config["cache.ungrouped_enabled"] = "true"

    plan = _plan(group=None, requested_model="big")

    assert plan is not None and plan.key == _key(model="big")


def test_a_global_group_serves_everyone_and_no_cache_only_skips_the_lookup(config):
    shared = _plan(group="shared", requested_model="shared", username=None)
    fresh = _plan(headers={"X-Maestro-Cache": "no-cache"})

    assert shared.key == _key(model="shared", scope="global")
    assert (fresh.lookup, fresh.store, fresh.key) == (False, True, _key())


def test_any_temperature_when_the_admin_allows_it(config):
    config["cache.allow_nonzero_temperature"] = "true"

    assert _plan(body=_body(temperature=0.9)) is not None


# --- which answers ------------------------------------------------------------------

@pytest.mark.parametrize("body, expected", [
    ({"choices": [{"message": {"content": "x"}, "finish_reason": "stop"}]}, True),
    ({"choices": [{"message": {"tool_calls": [{"id": "1"}]}, "finish_reason": "tool_calls"}]}, True),
    ({"message": {"role": "assistant", "content": "x"}, "done": True}, True),
    ({"choices": []}, False),
    ({"error": {"message": "nope"}}, False),
    ({"choices": [{"message": {}}], "error": "partial"}, False),
    ("text", False),
], ids=["completion", "tool-call", "native", "no-choices", "error", "error-with-choices", "not-json"])
def test_only_real_answers_are_kept(body, expected):
    assert is_cacheable_response(body) is expected


# --- storage ------------------------------------------------------------------------

class _Redis:
    def __init__(self):
        self.store, self.ttls = {}, {}

    async def get(self, key):
        return self.store.get(key)

    async def setex(self, key, ttl, value):
        self.store[key], self.ttls[key] = value, ttl

    async def delete(self, *keys):
        return sum(1 for key in keys if self.store.pop(key, None) is not None)

    async def scan_iter(self, match=None, count=None):
        prefix = (match or "").rstrip("*")
        for key in list(self.store):
            if key.startswith(prefix):
                yield key


@pytest.fixture
def redis(monkeypatch):
    import app.redis as redis_module

    fake = _Redis()
    monkeypatch.setattr(redis_module, "redis_manager", SimpleNamespace(redis_client=fake, _connected=True))
    request_facts.start()
    return fake


PLAN = CachePlan(key="maestro:cache:v1:abc", ttl=600)
ANSWER = {"choices": [{"message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}]}


@pytest.mark.asyncio
async def test_a_plain_answer_is_kept_with_what_it_cost(redis):
    request_facts.note(final_model="big", final_prompt_tokens=10, final_completion_tokens=4,
                       served_base_url="https://api.openai.com/v1")

    assert await response_cache.store_plain(PLAN, ANSWER) is True

    entry = await response_cache.get(PLAN.key)
    assert (entry["kind"], entry["payload"], redis.ttls[PLAN.key]) == ("plain", ANSWER, 600)
    assert entry["meta"] == {"model": "big", "prompt_tokens": 10, "completion_tokens": 4,
                             "served_base_url": "https://api.openai.com/v1"}
    assert response_cache.hit_headers(entry)["X-Maestro-Cache"] == "HIT"


@pytest.mark.asyncio
async def test_errors_oversized_answers_and_no_store_plans_are_not_kept(redis, monkeypatch):
    assert await response_cache.store_plain(PLAN, {"error": "nope"}) is False
    assert await response_cache.store_plain(CachePlan(key=PLAN.key, ttl=600, store=False), ANSWER) is False
    monkeypatch.setattr(response_cache, "MAX_ENTRY_BYTES", 50)
    assert await response_cache.store_plain(PLAN, ANSWER) is False
    assert redis.store == {}


@pytest.mark.asyncio
async def test_a_miss_an_unreadable_entry_and_no_redis_are_all_misses(redis, monkeypatch):
    import app.redis as redis_module

    assert await response_cache.get("maestro:cache:v1:none") is None
    redis.store["maestro:cache:v1:bad"] = "{not json"
    redis.store["maestro:cache:v1:odd"] = json.dumps({"kind": "something"})
    assert await response_cache.get("maestro:cache:v1:bad") is None
    assert await response_cache.get("maestro:cache:v1:odd") is None
    monkeypatch.setattr(redis_module, "redis_manager", None)
    assert await response_cache.get(PLAN.key) is None and await response_cache.put(PLAN, "plain", ANSWER) is False


async def _stream(*chunks, fail=False):
    for chunk in chunks:
        yield chunk
    if fail:
        raise RuntimeError("upstream died")


@pytest.mark.asyncio
async def test_a_stream_is_kept_chunk_for_chunk_once_it_ended_well(redis):
    chunks = [b'data: {"choices":[{"delta":{"content":"he"}}]}\n\n',
              b'data: {"choices":[{"delta":{"tool_calls":[{"id":"1"}]},"finish_reason":"tool_calls"}]}\n\n',
              b"data: [DONE]\n\n"]
    recorded = response_cache.record_stream(PLAN, _stream(*chunks), "text/event-stream")
    passed_on = []
    async for chunk in recorded:
        passed_on.append(chunk)
        if len(passed_on) == len(chunks):
            request_facts.note(final_status=200)  # the logger, at the end of the stream

    entry = await response_cache.get(PLAN.key)
    replayed = [chunk async for chunk in response_cache.replay_stream(entry["payload"])]
    assert passed_on == chunks and replayed == chunks
    assert (entry["kind"], entry["media_type"]) == ("stream", "text/event-stream")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["failed-inside", "broke", "abandoned", "never-logged"])
async def test_a_stream_that_did_not_end_well_is_not_kept(redis, case):
    recorded = response_cache.record_stream(PLAN, _stream(b"a", b"b", fail=case == "broke"), "text/event-stream")
    if case == "failed-inside":
        request_facts.note(final_status=502)
    try:
        async for _ in recorded:
            if case == "abandoned":
                request_facts.note(final_status=200)
                break
    except RuntimeError:
        pass
    await recorded.aclose()

    assert redis.store == {}


@pytest.mark.asyncio
async def test_purge_removes_every_answer_and_nothing_else(redis):
    redis.store.update({"maestro:cache:v1:a": "1", "maestro:cache:v1:b": "2", "maestro:live:inflight": "x"})

    assert await response_cache.count() == 2
    assert await response_cache.purge() == 2
    assert list(redis.store) == ["maestro:live:inflight"]

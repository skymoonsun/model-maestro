"""Fail cache: a group stops sending a model to a node that just failed it.

Opt-in per model group (``fail_cache_enabled`` + ``fail_cache_ttl``). When a
node fails a request for a group member with a retryable error, the
(group, member, node) triple is remembered in Redis for the TTL. While it
cools down the proxy leaves that node out for that member, instead of paying
for the same failure on every request.

The entry is per MEMBER: model-a failing on node-1 does not take node-1 away
from model-b of the same group.
"""

import fnmatch
import time
from types import SimpleNamespace

import httpx
import pytest

import app.redis as redis_module
from app.config import model_group_manager
from app.proxy import OllamaProxy


class FakeRedisClient:
    def __init__(self):
        self.store = {}
        self.ttls = {}

    async def setex(self, key, ttl, value):
        self.store[key] = value
        self.ttls[key] = ttl

    async def get(self, key):
        return self.store.get(key)

    async def scan_iter(self, match=None, count=None):
        for key in list(self.store):
            if match is None or fnmatch.fnmatch(key, match):
                yield key


def _group(enabled=True, ttl=120):
    return {
        "group": SimpleNamespace(fail_cache_enabled=enabled, fail_cache_ttl=ttl, max_failover_retries=None),
        "members": [SimpleNamespace(model_display_name="m"), SimpleNamespace(model_display_name="other")],
    }


@pytest.fixture
def redis(monkeypatch):
    client = FakeRedisClient()
    monkeypatch.setattr(redis_module, "redis_manager", SimpleNamespace(redis_client=client, _connected=True))
    return client


@pytest.fixture
def groups(monkeypatch):
    groups = {"grp": _group(), "plain": _group(enabled=False)}
    monkeypatch.setattr(model_group_manager, "_groups", groups)
    return groups


# --------------------------------------------------------------------------
# The cache itself
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_failed_node_is_remembered_for_that_member_only(redis, groups):
    await model_group_manager.mark_node_failed("grp", "http://node-a:8000", member_name="m")

    assert await model_group_manager.get_failed_nodes("grp", "m") == {"http://node-a:8000"}
    assert await model_group_manager.get_failed_nodes("grp", "other") == set()
    assert await model_group_manager.get_failed_nodes("plain", "m") == set()


@pytest.mark.asyncio
async def test_entries_expire_after_the_groups_ttl(redis, groups):
    await model_group_manager.mark_node_failed("grp", "http://node-a:8000", member_name="m")

    assert list(redis.ttls.values()) == [120]


def test_fail_cache_is_off_unless_the_group_enables_it(groups):
    assert model_group_manager.is_fail_cache_enabled("grp") is True
    assert model_group_manager.is_fail_cache_enabled("plain") is False
    assert model_group_manager.is_fail_cache_enabled("unknown") is False
    assert model_group_manager.is_fail_cache_enabled(None) is False
    assert model_group_manager.get_fail_cache_ttl("unknown") == 600


@pytest.mark.asyncio
@pytest.mark.parametrize("manager", [None, SimpleNamespace(redis_client=None, _connected=False)])
async def test_redis_being_unavailable_never_breaks_a_request(monkeypatch, groups, manager):
    monkeypatch.setattr(redis_module, "redis_manager", manager)

    await model_group_manager.mark_node_failed("grp", "http://node-a:8000", member_name="m")

    assert await model_group_manager.get_failed_nodes("grp", "m") == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("group, status, marked", [
    ("grp", 500, True),
    ("grp", 429, True),
    ("grp", 401, False),   # not a node-level failure
    ("plain", 500, False),  # group did not opt in
    (None, 500, False),
])
async def test_only_retryable_failures_of_opted_in_groups_are_cached(redis, groups, group, status, marked):
    await OllamaProxy()._mark_node_fail_cache(group, "http://node-a:8000", status, member_name="m")

    assert bool(redis.store) is marked


# --------------------------------------------------------------------------
# The failover loops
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
NODE_C = ("http://node-c:8000", None, "vllm", None, False)


def _proxy(monkeypatch, stream, failing_hosts=("node-b",)):
    """A proxy whose upstream fails for ``failing_hosts``; records what node selection was asked to exclude."""
    proxy = OllamaProxy()
    excluded = []

    def upstream(request):
        if request.url.host in failing_hosts:
            return httpx.Response(503, json={"error": {"message": "overloaded"}})
        if stream:
            return httpx.Response(200, stream=httpx.ByteStream(CHAT_SSE))
        return httpx.Response(200, json=CHAT)

    client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    selections = [NODE_C]

    async def get_client():
        return client

    async def select_node(model_name, **kw):
        excluded.append(sorted(kw.get("exclude_nodes") or []))
        return selections.pop(0) if selections else ("", None, "ollama", None, False)

    async def rebind(data, snapshot, base_url):
        return data

    async def noop(*a, **kw):
        return None

    monkeypatch.setattr(proxy, "_get_http_client", get_client)
    monkeypatch.setattr(proxy, "_select_node_url", select_node)
    monkeypatch.setattr(proxy, "_rebind_body_to_node", rebind)
    monkeypatch.setattr(proxy, "_log_user_activity", noop)
    monkeypatch.setattr(proxy, "_record_node_metric_bg", noop)
    return proxy, excluded


async def _send(proxy, stream, group="grp"):
    endpoint = "/v1/chat/completions"
    url = f"http://node-b:8000{endpoint}"
    data = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    if stream:
        response = await proxy._stream_with_failover(
            url=url, data=data, is_openai_endpoint=True, username=None, original_group=group,
            tried_models={"m"}, tried_nodes=set(), original_data=dict(data), endpoint=endpoint,
            base_url="http://node-b:8000", api_key=None, start_time=time.monotonic(),
            node_type="vllm", bypass_node_access=True,
        )
        async for _ in response.body_iterator:
            pass
        return
    await proxy._non_streaming_with_failover(
        url=url, method="POST", data=data, endpoint=endpoint, is_openai_endpoint=True,
        username=None, original_group=group, tried_models={"m"}, tried_nodes=set(),
        model_name="m", api_key=None, start_time=time.monotonic(),
        node_type="vllm", bypass_node_access=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_a_node_that_fails_a_group_member_is_put_in_the_cache(monkeypatch, redis, groups, stream):
    proxy, _ = _proxy(monkeypatch, stream)

    await _send(proxy, stream)

    assert await model_group_manager.get_failed_nodes("grp", "m") == {"http://node-b:8000"}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_cooling_nodes_are_excluded_from_the_retry(monkeypatch, redis, groups, stream):
    await model_group_manager.mark_node_failed("grp", "http://node-a:8000", member_name="m")
    proxy, excluded = _proxy(monkeypatch, stream)

    await _send(proxy, stream)

    # node-a was never tried in this request; it is excluded because it is cooling down.
    assert excluded[0] == ["http://node-a:8000", "http://node-b:8000"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_groups_without_fail_cache_keep_the_old_behaviour(monkeypatch, redis, groups, stream):
    proxy, excluded = _proxy(monkeypatch, stream)

    await _send(proxy, stream, group="plain")

    assert redis.store == {}
    assert excluded[0] == ["http://node-b:8000"]


@pytest.mark.asyncio
async def test_a_fallback_member_starts_without_its_cooling_nodes(monkeypatch, redis, groups):
    await model_group_manager.mark_node_failed("grp", "http://node-a:8000", member_name="other")
    proxy = OllamaProxy()

    async def select_node(model_name, **kw):
        return ("http://node-c:8000", None, "vllm", None, False)

    async def resolve(data):
        return dict(data)

    async def rebind(data, snapshot, base_url):
        return data

    monkeypatch.setattr(proxy, "_select_node_url", select_node)
    monkeypatch.setattr(proxy, "_resolve_model_groups", resolve)
    monkeypatch.setattr(proxy, "_rebind_body_to_node", rebind)
    monkeypatch.setattr(proxy, "_get_413_fallback_model", lambda g, f: None)
    monkeypatch.setattr(proxy, "_get_fallback_model", lambda g, f, t, needs_vision=False: "other")
    tried_nodes = {"http://node-b:8000"}

    state = await proxy._apply_model_group_fallback(
        original_group="grp", failed_for_group="m", tried_models={"m"},
        original_data={"model": "m"}, current_data={"model": "m"}, rsnap={},
        endpoint="/v1/chat/completions", exclude_scoped=False, bypass_node_access=True,
        username=None, tried_nodes=tried_nodes, routing_catalog_names=None,
        status_code=503, attempt=0,
    )

    assert state is not None
    assert tried_nodes == {"http://node-c:8000", "http://node-a:8000"}


# --------------------------------------------------------------------------
# The first node choice
# --------------------------------------------------------------------------

async def _first_selection(monkeypatch, only_cooling_node_available=False):
    from app.services.system_prompt_service import system_prompt_service

    proxy = OllamaProxy()
    calls = []
    dispatched = {}

    async def noop(*a, **kw):
        return None

    async def resolve(data):
        data = dict(data)
        if data.get("model") == "grp":
            data["model"] = "m"
        return data

    async def select_node(model_name, **kw):
        exclude = sorted(kw.get("exclude_nodes") or [])
        calls.append(exclude)
        if only_cooling_node_available and exclude:
            return ("", None, "ollama", None, False)
        return ("http://node-a:8000" if not exclude else "http://node-c:8000", None, "vllm", None, False)

    async def dispatch(**kw):
        dispatched.update(kw)
        return {}

    async def passthrough(data, **kw):
        return data

    monkeypatch.setattr(proxy, "_ensure_mappings_loaded", noop)
    monkeypatch.setattr(proxy, "_resolve_model_groups", resolve)
    monkeypatch.setattr(proxy, "_select_node_url", select_node)
    monkeypatch.setattr(proxy, "_resolve_selected_node", noop)
    monkeypatch.setattr(proxy, "_non_streaming_with_failover", dispatch)
    monkeypatch.setattr(system_prompt_service, "apply_to_request", passthrough)

    await proxy.proxy_request(
        method="POST", endpoint="/v1/chat/completions",
        data={"model": "grp", "messages": [{"role": "user", "content": "hi"}]},
    )
    return calls, dispatched


@pytest.mark.asyncio
async def test_the_first_node_choice_skips_a_cooling_node(monkeypatch, redis, groups):
    await model_group_manager.mark_node_failed("grp", "http://node-a:8000", member_name="m")

    calls, dispatched = await _first_selection(monkeypatch)

    assert calls == [["http://node-a:8000"]]
    assert dispatched["url"].startswith("http://node-c:8000")


@pytest.mark.asyncio
async def test_a_cooling_node_is_still_used_when_it_is_the_only_one(monkeypatch, redis, groups):
    await model_group_manager.mark_node_failed("grp", "http://node-a:8000", member_name="m")

    calls, dispatched = await _first_selection(monkeypatch, only_cooling_node_available=True)

    assert calls == [["http://node-a:8000"], []]
    assert dispatched["url"].startswith("http://node-a:8000")

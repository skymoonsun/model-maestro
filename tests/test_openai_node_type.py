"""The ``openai`` node type: any OpenAI-compatible provider, addressed by its API root.

Before, the only OpenAI-compatible type was ``vllm``, which always puts
``/v1`` in front of the path. Providers whose API root is not ``<host>/v1``
(DeepInfra ``/v1/openai``, Zhipu ``/api/paas/v4``, Perplexity with no version
at all) could not be configured: the request went to ``/v1/v1/...`` or to a
path the provider does not serve.
"""

import json
import time
from types import SimpleNamespace

import httpx
import pytest

from app import proxy as proxy_module
from app.node_manager import node_manager
from app.proxy import OllamaProxy

OPENAI_ROOT = "https://api.openai.com/v1"
DEEPINFRA_ROOT = "https://api.deepinfra.com/v1/openai"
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


def _proxy(monkeypatch, handler, next_nodes=()):
    proxy = OllamaProxy()
    state = SimpleNamespace(urls=[], bodies=[], headers=[], excluded=[], metrics=[])
    selections = list(next_nodes)

    def upstream(request):
        state.urls.append(str(request.url))
        state.bodies.append(json.loads(request.content) if request.content else None)
        state.headers.append({k.lower(): v for k, v in request.headers.items()})
        return handler(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))

    async def get_client():
        return client

    async def select_node(model_name, **kw):
        state.excluded.append(sorted(kw.get("exclude_nodes") or []))
        return selections.pop(0) if selections else ("", None, "ollama", None, False)

    async def rebind(data, snapshot, base_url):
        return data

    async def record(base_url, duration_ms, ok):
        state.metrics.append((base_url, ok))

    async def noop(*a, **kw):
        return None

    monkeypatch.setattr(proxy, "_get_http_client", get_client)
    monkeypatch.setattr(proxy, "_select_node_url", select_node)
    monkeypatch.setattr(proxy, "_rebind_body_to_node", rebind)
    monkeypatch.setattr(proxy, "_record_node_metric_bg", record)
    monkeypatch.setattr(proxy, "_apply_model_group_fallback", noop)
    monkeypatch.setattr(proxy, "_log_user_activity", noop)
    return proxy, state


async def _send(proxy, base_url, node_type, stream, node_headers=None, group=None):
    endpoint = "/v1/chat/completions"
    url = proxy_module._compose_upstream_url(base_url, endpoint, node_type)
    data = {"model": "m", "messages": [{"role": "user", "content": "hi"}], "keep_alive": -1}
    if stream:
        response = await proxy._stream_with_failover(
            url=url, data=data, is_openai_endpoint=True, username=None, original_group=group,
            tried_models={"m"}, tried_nodes=set(), original_data=dict(data), endpoint=endpoint,
            base_url=base_url, api_key="sk-key", start_time=time.monotonic(),
            node_type=node_type, node_headers=node_headers, bypass_node_access=True,
        )
        return b"".join([c if isinstance(c, bytes) else c.encode() async for c in response.body_iterator])
    return await proxy._non_streaming_with_failover(
        url=url, method="POST", data=data, endpoint=endpoint, is_openai_endpoint=True,
        username=None, original_group=group, tried_models={"m"}, tried_nodes=set(),
        model_name="m", api_key="sk-key", start_time=time.monotonic(),
        node_type=node_type, node_headers=node_headers, bypass_node_access=True,
    )


def _ok(stream):
    if stream:
        return lambda request: httpx.Response(200, stream=httpx.ByteStream(CHAT_SSE))
    return lambda request: httpx.Response(200, json=CHAT)


# --------------------------------------------------------------------------
# Requests go to the provider's own path
# --------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("base_url, expected", [
    (OPENAI_ROOT, "https://api.openai.com/v1/chat/completions"),
    (DEEPINFRA_ROOT, "https://api.deepinfra.com/v1/openai/chat/completions"),
    ("https://api.perplexity.ai", "https://api.perplexity.ai/chat/completions"),
])
async def test_openai_node_is_called_at_its_api_root(monkeypatch, stream, base_url, expected):
    proxy, state = _proxy(monkeypatch, _ok(stream))

    await _send(proxy, base_url, "openai", stream)

    assert state.urls == [expected]
    assert "keep_alive" not in state.bodies[0]  # treated as OpenAI-compatible


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_failover_to_another_openai_node_uses_that_nodes_root(monkeypatch, stream):
    def upstream(request):
        if request.url.host == "api.openai.com":
            return httpx.Response(503, json={"error": {"message": "overloaded"}})
        return _ok(stream)(request)

    proxy, state = _proxy(monkeypatch, upstream, next_nodes=[(DEEPINFRA_ROOT, "sk-2", "openai", None, False)])

    await _send(proxy, OPENAI_ROOT, "openai", stream)

    assert state.urls == [
        "https://api.openai.com/v1/chat/completions",
        "https://api.deepinfra.com/v1/openai/chat/completions",
    ]
    assert [ok for _, ok in state.metrics] == [False, True]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_the_failed_openai_node_is_named_so_it_can_be_excluded(monkeypatch, stream):
    proxy, state = _proxy(monkeypatch, lambda request: httpx.Response(503, json={"error": "x"}))

    try:
        await _send(proxy, OPENAI_ROOT, "openai", stream)
    except Exception:
        pass

    from app.upstream_urls import same_base
    assert len(state.excluded[0]) == 1
    assert same_base(state.excluded[0][0], OPENAI_ROOT)
    assert same_base(state.metrics[0][0], OPENAI_ROOT)


# --------------------------------------------------------------------------
# A node is recognised by its address, with or without the version segment
# --------------------------------------------------------------------------

def _candidates():
    return [
        {"node_id": 1, "name": "openai", "base_url": OPENAI_ROOT, "node_type": "openai", "priority": 10},
        {"node_id": 2, "name": "deepinfra", "base_url": DEEPINFRA_ROOT, "node_type": "openai", "priority": 5},
    ]


@pytest.fixture
def selection(monkeypatch):
    """Real node selection over two openai nodes; the load balancer takes the highest priority."""
    import app.load_balancer as load_balancer_module

    proxy = OllamaProxy()

    async def gather(model_name, routing_catalog_names=None):
        return _candidates(), model_name

    async def select_node(nodes, strategy="priority"):
        return max(nodes, key=lambda n: n["priority"]) if nodes else None

    monkeypatch.setattr(proxy, "_gather_nodes_for_model_candidates", gather)
    monkeypatch.setattr(load_balancer_module.load_balancer, "select_node", select_node)
    monkeypatch.setattr(proxy_module.model_mapper, "_mapping_lookup_key", lambda name: name)
    return proxy


@pytest.mark.asyncio
async def test_selection_prefers_the_highest_priority_node(selection):
    base_url, _, node_type, _, _ = await selection._select_node_url("m")

    assert (base_url, node_type) == (OPENAI_ROOT, "openai")


@pytest.mark.asyncio
@pytest.mark.parametrize("tried", [OPENAI_ROOT, "https://api.openai.com", "https://api.openai.com/v1/"])
async def test_a_tried_node_is_excluded_however_its_address_was_recovered(selection, tried):
    base_url, _, _, _, _ = await selection._select_node_url("m", exclude_nodes=[tried])

    assert base_url == DEEPINFRA_ROOT


@pytest.mark.asyncio
async def test_node_id_is_resolved_from_an_address_without_the_version_segment(monkeypatch):
    import app.database as database
    import app.repositories.node_repository as node_repository

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class Repo:
        def __init__(self, session):
            pass

        async def list_active(self):
            return [
                SimpleNamespace(id=1, name="openai", code="oa", base_url=OPENAI_ROOT),
                SimpleNamespace(id=2, name="vllm", code=None, base_url="http://vllm:8000"),
            ]

    monkeypatch.setattr(database, "async_session_maker", lambda: Session())
    monkeypatch.setattr(node_repository, "NodeRepository", Repo)
    proxy = OllamaProxy()

    assert await proxy._resolve_selected_node_id("https://api.openai.com") == 1
    assert await proxy._resolve_selected_node_id(OPENAI_ROOT) == 1
    assert await proxy._resolve_node_id_by_url("https://api.openai.com") == 1
    assert (await proxy._resolve_selected_node("https://api.openai.com"))["id"] == 1
    assert await proxy._resolve_selected_node_id("http://vllm:8000") == 2
    assert await proxy._resolve_selected_node_id("https://unknown.example") is None


# --------------------------------------------------------------------------
# Request preparation treats openai like the other OpenAI-compatible type
# --------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("node_type", ["openai", "vllm"])
async def test_openai_compatible_nodes_get_a_default_max_tokens(monkeypatch, node_type):
    from app.services.system_prompt_service import system_prompt_service

    proxy = OllamaProxy()
    dispatched = {}

    async def noop(*a, **kw):
        return None

    async def identity(data):
        return dict(data)

    async def select_node(model_name, **kw):
        return (OPENAI_ROOT, "sk-key", node_type, None, False)

    async def dispatch(**kw):
        dispatched.update(kw)
        return {}

    async def passthrough(data, **kw):
        return data

    monkeypatch.setattr(proxy, "_ensure_mappings_loaded", noop)
    monkeypatch.setattr(proxy, "_resolve_model_groups", identity)
    monkeypatch.setattr(proxy, "_select_node_url", select_node)
    monkeypatch.setattr(proxy, "_resolve_selected_node", noop)
    monkeypatch.setattr(proxy, "_non_streaming_with_failover", dispatch)
    monkeypatch.setattr(system_prompt_service, "apply_to_request", passthrough)

    await proxy.proxy_request(
        method="POST", endpoint="/v1/chat/completions", data={"model": "m", "messages": []},
    )

    assert dispatched["data"]["max_tokens"] == 4096
    assert dispatched["url"] == "https://api.openai.com/v1/chat/completions"
    assert dispatched["node_type"] == node_type


# --------------------------------------------------------------------------
# Health check and model discovery
# --------------------------------------------------------------------------

@pytest.fixture
def node_api(monkeypatch):
    seen = SimpleNamespace(urls=[], auth=[])

    def upstream(request):
        seen.urls.append(str(request.url))
        seen.auth.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"object": "list", "data": [
            {"id": "gpt-x", "max_model_len": 128000}, {"id": "embed-y"},
        ]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))

    async def get_client():
        return client

    monkeypatch.setattr(node_manager, "get_client", get_client)
    return seen


@pytest.mark.asyncio
@pytest.mark.parametrize("node_type, base_url, expected", [
    ("openai", OPENAI_ROOT, "https://api.openai.com/v1/models"),
    ("openai", DEEPINFRA_ROOT, "https://api.deepinfra.com/v1/openai/models"),
    ("vllm", "http://vllm:8000", "http://vllm:8000/v1/models"),
    ("vllm", "http://vllm:8000/v1", "http://vllm:8000/v1/models"),
    ("ollama", "http://ollama:11434", "http://ollama:11434/api/tags"),
])
async def test_health_check_asks_the_nodes_own_models_endpoint(node_api, node_type, base_url, expected):
    healthy, error, _ = await node_manager.health_check_node(base_url, api_key="sk-key", node_type=node_type)

    assert (healthy, error) == (True, None)
    assert node_api.urls == [expected]
    assert node_api.auth == ["Bearer sk-key"]


@pytest.mark.asyncio
@pytest.mark.parametrize("node_type, base_url, expected", [
    ("openai", DEEPINFRA_ROOT, "https://api.deepinfra.com/v1/openai/models"),
    ("vllm", "http://vllm:8000", "http://vllm:8000/v1/models"),
])
async def test_model_discovery_reads_the_openai_models_list(node_api, node_type, base_url, expected):
    ok, models, error, _ = await node_manager.discover_models_from_node(
        base_url, api_key="sk-key", node_type=node_type,
    )

    assert (ok, error) == (True, None)
    assert node_api.urls == [expected]
    assert [m["name"] for m in models] == ["gpt-x", "embed-y"]
    assert models[0]["details"] == {"max_model_len": 128000}


# --------------------------------------------------------------------------
# After a CONNECTION failure the next node is used as itself
# --------------------------------------------------------------------------
# The connection-failure paths switch node (and group member) on their own.
# They used to keep the previous node's custom headers — and, when moving to
# another group member, its node type too.

def _node_a_is_unreachable(stream):
    def upstream(request):
        if request.url.host == "node-a":
            raise httpx.ConnectError("All connection attempts failed", request=request)
        return _ok(stream)(request)

    return upstream


NODE_B = (DEEPINFRA_ROOT, "sk-b", "openai", {"X-Org": "org-b"}, False)
NO_NODE = ("", None, "ollama", None, False)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_node_retry_after_a_connection_failure_uses_the_new_node_as_itself(monkeypatch, stream):
    proxy, state = _proxy(monkeypatch, _node_a_is_unreachable(stream), next_nodes=[NODE_B])

    await _send(proxy, "http://node-a:11434", "ollama", stream, node_headers={"X-Node-A-Auth": "secret-a"})

    assert state.urls[-1] == "https://api.deepinfra.com/v1/openai/chat/completions"
    sent = state.headers[-1]
    assert "x-node-a-auth" not in sent
    assert sent["x-org"] == "org-b"
    assert sent["authorization"] == "Bearer sk-b"
    assert "keep_alive" not in state.bodies[-1]  # adapted to the new node's type


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_group_fallback_after_a_connection_failure_uses_the_new_node_as_itself(monkeypatch, stream):
    proxy, state = _proxy(monkeypatch, _node_a_is_unreachable(stream), next_nodes=[NO_NODE, NODE_B])

    async def identity(data):
        return dict(data)

    monkeypatch.setattr(proxy, "_get_fallback_model", lambda g, f, t=None, needs_vision=False: "other")
    monkeypatch.setattr(proxy, "_resolve_model_groups", identity)

    await _send(proxy, "http://node-a:11434", "ollama", stream,
                node_headers={"X-Node-A-Auth": "secret-a"}, group="grp")

    assert state.urls[-1] == "https://api.deepinfra.com/v1/openai/chat/completions"
    sent = state.headers[-1]
    assert "x-node-a-auth" not in sent
    assert sent["x-org"] == "org-b"
    assert sent["authorization"] == "Bearer sk-b"
    assert state.bodies[-1]["model"] == "other"
    assert "keep_alive" not in state.bodies[-1]


# --------------------------------------------------------------------------
# Admin side: model listing, capability sync, WAF cookie refresh
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_openai_compatible_model_list_includes_openai_nodes(monkeypatch):
    import app.admin_models as admin_models
    import app.database as database

    statements = []

    class Result:
        def all(self):
            return []

    class Session:
        async def execute(self, statement):
            statements.append(str(statement.compile(compile_kwargs={"literal_binds": True})))
            return Result()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    async def loaded():
        return None

    monkeypatch.setattr(database, "async_session_maker", lambda: Session())
    monkeypatch.setattr(admin_models.model_mapper, "ensure_loaded", loaded)

    assert await admin_models.list_vllm_models(admin="admin") == []

    assert "node_type IN ('openai', 'vllm')" in statements[0]


@pytest.mark.asyncio
async def test_capability_sync_asks_an_openai_node_at_its_api_root(monkeypatch):
    import app.admin_models as admin_models
    import app.node_manager as node_manager_module

    urls = []

    def upstream(request):
        urls.append(str(request.url))
        return httpx.Response(200, json={"data": [{"id": "m", "max_model_len": 64000}]})

    async def nodes_for(model_name, session=None, **kw):
        return [{"base_url": DEEPINFRA_ROOT, "node_type": "openai", "api_key": "sk-key"}]

    monkeypatch.setattr(node_manager_module.node_manager, "get_nodes_for_model", nodes_for)
    mapping = SimpleNamespace(display_name="m", real_name="m", capabilities=None, context_length=None)

    target = await admin_models._sync_target_for(mapping, session=None)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        meta = await admin_models._fetch_mapping_meta(client, mapping, target)

    assert urls == ["https://api.deepinfra.com/v1/openai/models"]
    assert meta["context_length"] == 64000


@pytest.mark.asyncio
async def test_waf_cookie_refresh_probes_an_openai_nodes_models_endpoint(monkeypatch):
    from app import waf_cookie_handler as waf

    urls = []

    def upstream(request):
        urls.append(str(request.url))
        return httpx.Response(200)  # no challenge: every probe is tried

    real_client = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(upstream)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(waf.httpx, "AsyncClient", client)

    await waf.refresh_waf_cookie(DEEPINFRA_ROOT, node_type="openai")

    assert "https://api.deepinfra.com/v1/openai/models" in urls
    assert not [u for u in urls if u.endswith("/api/tags")]

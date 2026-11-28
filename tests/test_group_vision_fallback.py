"""A request with images stays on vision-capable members when it fails over.

Group resolution already picked a vision-tagged member for a request that
carries images. Failover did not: the next member was simply the next by
priority, so the retry could land on a text-only model that cannot see the
image.

Members can also be flagged ``is_vision_source``: for a vision request those
are chosen first, before other members that are merely tagged "vision".
"""

import time
from types import SimpleNamespace

import httpx
import pytest

from app.config import model_group_manager
from app.proxy import OllamaProxy


def _member(name, priority, tags=None, vision_source=False):
    return SimpleNamespace(
        id=priority + 1, model_display_name=name, priority=priority, weight=1,
        capability_tags=tags or [], is_vision_source=vision_source, preferred_nodes=[],
    )


@pytest.fixture
def group(monkeypatch):
    members = [
        _member("text-fast", 0),
        _member("vision-basic", 1, tags=["vision"]),
        _member("text-big", 2),
        _member("vision-best", 3, tags=["vision"], vision_source=True),
    ]
    monkeypatch.setattr(model_group_manager, "_groups", {"grp": {
        "group": SimpleNamespace(name="grp", strategy="priority", max_failover_retries=None,
                                 fail_cache_enabled=False),
        "members": members,
    }})
    monkeypatch.setattr(model_group_manager, "_member_node_prio", {})

    async def loaded():
        return None

    monkeypatch.setattr(model_group_manager, "ensure_loaded", loaded)


IMAGE_MESSAGES = [{"role": "user", "content": [
    {"type": "text", "text": "what is this?"},
    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
]}]
TEXT_MESSAGES = [{"role": "user", "content": "hi"}]


# --------------------------------------------------------------------------
# Choosing a member
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_vision_request_goes_to_the_vision_source_member_first(group):
    resolved, _, _ = await model_group_manager.resolve_model_with_metadata("grp", {"messages": IMAGE_MESSAGES})

    assert resolved == "vision-best"


@pytest.mark.asyncio
async def test_a_text_request_follows_the_group_strategy(group):
    resolved, _, _ = await model_group_manager.resolve_model_with_metadata("grp", {"messages": TEXT_MESSAGES})

    assert resolved == "text-fast"


def test_vision_fallback_prefers_vision_sources_then_vision_tagged_then_anyone(group):
    def next_after(*tried):
        return model_group_manager.get_fallback("grp", tried[-1], set(tried), needs_vision=True)

    assert next_after("vision-basic") == "vision-best"
    assert next_after("vision-best") == "vision-basic"
    # No vision member left: do not dead-end the request.
    assert next_after("vision-best", "vision-basic") == "text-fast"
    assert next_after("vision-best", "vision-basic", "text-fast", "text-big") is None


def test_text_fallback_keeps_plain_priority_order(group):
    assert model_group_manager.get_fallback("grp", "text-fast", {"text-fast"}) == "vision-basic"
    assert model_group_manager.get_fallback("grp", "text-fast", {"text-fast"}, needs_vision=False) == "vision-basic"


# --------------------------------------------------------------------------
# The failover loops tell the fallback whether the request needs vision
# --------------------------------------------------------------------------

def _proxy(monkeypatch):
    proxy = OllamaProxy()
    asked = []

    def upstream(request):
        return httpx.Response(503, json={"error": {"message": "overloaded"}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))

    async def get_client():
        return client

    async def no_more_nodes(*a, **kw):
        return ("", None, "ollama", None, False)

    async def group_fallback(**kw):
        asked.append(kw.get("needs_vision"))
        return None

    async def noop(*a, **kw):
        return None

    monkeypatch.setattr(proxy, "_get_http_client", get_client)
    monkeypatch.setattr(proxy, "_select_node_url", no_more_nodes)
    monkeypatch.setattr(proxy, "_apply_model_group_fallback", group_fallback)
    monkeypatch.setattr(proxy, "_log_user_activity", noop)
    monkeypatch.setattr(proxy, "_record_node_metric_bg", noop)
    return proxy, asked


async def _send(proxy, messages, stream):
    endpoint = "/v1/chat/completions"
    url = f"http://node-a:8000{endpoint}"
    data = {"model": "vision-basic", "messages": messages}
    if stream:
        response = await proxy._stream_with_failover(
            url=url, data=data, is_openai_endpoint=True, username=None, original_group="grp",
            tried_models={"vision-basic"}, tried_nodes=set(), original_data=dict(data),
            endpoint=endpoint, base_url="http://node-a:8000", api_key=None,
            start_time=time.monotonic(), node_type="vllm", bypass_node_access=True,
        )
        async for _ in response.body_iterator:
            pass
        return
    try:
        await proxy._non_streaming_with_failover(
            url=url, method="POST", data=data, endpoint=endpoint, is_openai_endpoint=True,
            username=None, original_group="grp", tried_models={"vision-basic"}, tried_nodes=set(),
            model_name="vision-basic", api_key=None, start_time=time.monotonic(),
            node_type="vllm", bypass_node_access=True,
        )
    except Exception:
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("messages, expected", [(IMAGE_MESSAGES, True), (TEXT_MESSAGES, False)])
async def test_failover_knows_whether_the_request_carries_images(monkeypatch, group, stream, messages, expected):
    proxy, asked = _proxy(monkeypatch)

    await _send(proxy, messages, stream)

    assert asked == [expected]


@pytest.mark.asyncio
async def test_group_fallback_picks_a_vision_member_for_a_vision_request(monkeypatch, group):
    proxy = OllamaProxy()
    chosen = []

    async def select_node(model_name, **kw):
        chosen.append(model_name)
        return ("http://node-b:8000", None, "vllm", None, False)

    async def resolve(data):
        return dict(data)

    async def rebind(data, snapshot, base_url):
        return data

    monkeypatch.setattr(proxy, "_select_node_url", select_node)
    monkeypatch.setattr(proxy, "_resolve_model_groups", resolve)
    monkeypatch.setattr(proxy, "_rebind_body_to_node", rebind)

    state = await proxy._apply_model_group_fallback(
        original_group="grp", failed_for_group="vision-basic", tried_models={"vision-basic"},
        original_data={"model": "vision-basic"}, current_data={"model": "vision-basic"}, rsnap={},
        endpoint="/v1/chat/completions", exclude_scoped=False, bypass_node_access=True,
        username=None, tried_nodes=set(), routing_catalog_names=None,
        status_code=503, attempt=0, needs_vision=True,
    )

    assert state is not None
    assert chosen == ["vision-best"]

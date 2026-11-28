"""A group on the flow strategy, end to end through the gateway's routing.

The flow picks the member for a request, and when that member fails the flow
— not the group's priority order — says who is next, including "nobody".
"""

import time

import httpx
import pytest

from app import admin_groups
from app.config import model_group_manager
from app.models import ModelGroupCreateRequest, ModelGroupMemberRequest, ModelGroupUpdateRequest
from app.models_db import (
    Credential,
    ModelGroup,
    ModelGroupMember,
    OllamaNode,
    model_group_member_nodes,
)
from app.proxy import OllamaProxy, _group_fallback_ok_ctx, _strip_internal_for_wire
from tests._sqlite_session import open_sqlite_session, session_maker_for

NODE = ("http://node-{name}:11434", None, "ollama", None, False)


@pytest.fixture
def session(monkeypatch):
    import app.database as database

    adapter = open_sqlite_session([
        Credential.__table__, OllamaNode.__table__, ModelGroup.__table__,
        ModelGroupMember.__table__, model_group_member_nodes,
    ])
    maker = session_maker_for(adapter)
    monkeypatch.setattr(admin_groups, "async_session_maker", maker)
    monkeypatch.setattr(database, "async_session_maker", maker)
    monkeypatch.setattr(admin_groups, "_invalidate_public_models_cache", lambda: None)
    yield adapter
    model_group_manager.invalidate_cache()


async def _flow_group(status_edges=(), default_target=None, rule=None):
    """Group 'fast': long requests -> big, the rest -> small; 'spare' is only reached by failover."""
    await admin_groups.create_model_group(ModelGroupCreateRequest(name="fast"), admin="root")
    ids = {}
    for priority, name in enumerate(("small", "big", "spare")):
        added = await admin_groups.add_group_member(
            "fast", ModelGroupMemberRequest(model_display_name=name, priority=priority), admin="root")
        ids[name] = added.id
    rule = rule or [{"field": "input_chars", "op": ">", "value": 20}]
    flow = {
        "nodes": [{"id": "in", "type": "entry"}, {"id": "r", "type": "router", "router": "rule"},
                  *({"id": name, "type": "member", "member_id": ids[name]} for name in ids)],
        "edges": [
            {"id": "e0", "from": "in", "to": "r", "kind": "route"},
            {"id": "e1", "from": "r", "to": "big", "kind": "route", "when": {"conditions": rule}},
            {"id": "e2", "from": "r", "to": "small", "kind": "route", "when": {"else": True}},
            *status_edges,
        ],
        "default_target": default_target,
    }
    await admin_groups.update_model_group(
        "fast", ModelGroupUpdateRequest(strategy="flow", flow_config=flow), admin="root")
    return ids


def _status(edge_id, source, target, action=None, **when):
    edge = {"id": edge_id, "from": source, "to": target, "kind": "status"}
    if when:
        edge["when"] = when
    if action:
        edge["action"] = action
    return edge


def _chat(text="hi", **extra):
    return {"model": "fast", "messages": [{"role": "user", "content": text}], **extra}


LONG = "a" * 50


# --- the first pick -----------------------------------------------------------

@pytest.mark.asyncio
async def test_group_request_is_resolved_through_the_flow(session):
    await _flow_group()
    long_request, short_request = _chat(LONG), _chat()

    long_pick = await model_group_manager.resolve_model_with_metadata("fast", long_request)
    short_pick = await model_group_manager.resolve_model_with_metadata("fast", short_request)

    assert (long_pick[0], short_pick[0]) == ("big", "small")
    assert long_request["_flow_state"]["member_node_id"] == "big"


@pytest.mark.asyncio
async def test_flow_that_reaches_no_usable_member_falls_back_to_priority_order(session):
    ids = await _flow_group()
    for name in ("big", "small"):
        await admin_groups.update_group_member(
            "fast", ids[name], ModelGroupMemberRequest(model_display_name=name, is_active=False), admin="root")
    request = _chat()

    picked = await model_group_manager.resolve_model_with_metadata("fast", request)

    assert picked[0] == "spare"
    assert "_flow_state" not in request


@pytest.mark.asyncio
async def test_rules_can_use_the_caller_and_the_bookkeeping_never_reaches_a_node(session, monkeypatch):
    from app.services.system_prompt_service import system_prompt_service

    await _flow_group(rule=[{"field": "username", "op": "in", "value": ["alice"]}])
    proxy = OllamaProxy()
    dispatched = {}

    async def noop(*a, **kw):
        return None

    async def select_node(model_name, **kw):
        return ("http://node:11434", None, "ollama", None, False)

    async def dispatch(**kw):
        dispatched.update(kw["data"])
        return {}

    async def unchanged(data, **kw):
        return data

    monkeypatch.setattr(proxy, "_ensure_mappings_loaded", noop)
    monkeypatch.setattr(proxy, "_select_node_url", select_node)
    monkeypatch.setattr(proxy, "_resolve_selected_node", noop)
    monkeypatch.setattr(proxy, "_non_streaming_with_failover", dispatch)
    monkeypatch.setattr(system_prompt_service, "apply_to_request", unchanged)

    picks = {}
    for user in ("alice", "bob"):
        await proxy.proxy_request(method="POST", endpoint="/api/chat", data=_chat(), username=user)
        picks[user] = dispatched["model"]

    assert picks == {"alice": "big", "bob": "small"}
    assert dispatched["_flow_state"]["group"] == "fast"
    assert not [key for key in _strip_internal_for_wire(dispatched) if key.startswith("_")]


# --- which failures count -----------------------------------------------------

@pytest.mark.asyncio
async def test_a_status_named_on_a_status_edge_becomes_failover_eligible(session):
    await _flow_group(status_edges=[_status("s", "big", "spare", codes=[418])])
    proxy = OllamaProxy()

    assert proxy._should_model_group_failover(418, "fast", 0) is True
    assert proxy._should_model_group_failover(422, "fast", 0) is False
    assert proxy._should_model_group_failover(503, "fast", 0) is True


@pytest.mark.asyncio
async def test_other_groups_keep_the_default_set_of_statuses(session):
    await admin_groups.create_model_group(ModelGroupCreateRequest(name="plain"), admin="root")
    await admin_groups.add_group_member("plain", ModelGroupMemberRequest(model_display_name="m"), admin="root")
    await model_group_manager.ensure_loaded()

    assert OllamaProxy()._should_model_group_failover(418, "plain", 0) is False


# --- who is next --------------------------------------------------------------

def _routing_proxy(monkeypatch):
    proxy = OllamaProxy()

    async def select_node(model_name, **kw):
        return (f"http://node-{model_name}:11434", None, "ollama", None, False)

    async def rebind(data, snapshot, base_url):
        return data

    async def nothing(*a, **kw):
        return set()

    async def allowed(*a, **kw):
        return True

    monkeypatch.setattr(proxy, "_select_node_url", select_node)
    monkeypatch.setattr(proxy, "_rebind_body_to_node", rebind)
    monkeypatch.setattr(proxy, "_cooling_nodes", nothing)
    monkeypatch.setattr(proxy, "_check_user_node_access", allowed)
    monkeypatch.setattr(proxy, "_resolve_node_id_by_url", nothing)
    return proxy


async def _fallback(proxy, request, tried, status=503):
    _group_fallback_ok_ctx.set(True)
    state = await proxy._apply_model_group_fallback(
        original_group="fast", failed_for_group=request["model"], tried_models=tried,
        original_data=dict(request), current_data=request, rsnap={"model": request["model"]},
        endpoint="/api/chat", exclude_scoped=False, bypass_node_access=True, username=None,
        tried_nodes=set(), routing_catalog_names=None, status_code=status, attempt=0,
        failed_base_url=f"http://node-{request['model']}:11434",
    )
    return state[0] if state else None


async def _resolved(text=LONG):
    request = _chat(text)
    model, _, _ = await model_group_manager.resolve_model_with_metadata("fast", request)
    request["model"] = model
    return request


@pytest.mark.asyncio
async def test_failover_follows_the_status_edge_not_the_priority_order(session, monkeypatch):
    # By priority the next member after 'big' would be 'small'; the flow says 'spare'.
    await _flow_group(status_edges=[_status("s", "big", "spare", codes=["5xx"])])
    request = await _resolved()

    after = await _fallback(_routing_proxy(monkeypatch), request, tried={"big"})

    assert after["model"] == "spare"
    assert after["_flow_state"]["member_node_id"] == "spare"


@pytest.mark.asyncio
async def test_when_the_flow_gives_up_no_other_member_is_tried(session, monkeypatch):
    await _flow_group()  # no status edges, no default: 'big' has nowhere to go
    request = await _resolved()

    assert await _fallback(_routing_proxy(monkeypatch), request, tried={"big"}) is None


@pytest.mark.asyncio
async def test_a_member_can_be_retried_although_it_was_already_tried(session, monkeypatch):
    await _flow_group(status_edges=[
        _status("again", "big", "big", action={"max_retries": 1, "retry_delay_sec": 0}),
        _status("s", "big", "spare"),
    ])
    proxy = _routing_proxy(monkeypatch)
    request = await _resolved()

    retried = await _fallback(proxy, request, tried={"big"})
    moved_on = await _fallback(proxy, retried, tried={"big"})

    assert (retried["model"], moved_on["model"]) == ("big", "spare")


@pytest.mark.asyncio
async def test_retry_delay_is_waited_but_capped(session, monkeypatch):
    import app.proxy as proxy_module

    await _flow_group(status_edges=[
        _status("again", "big", "big", action={"max_retries": 1, "retry_delay_sec": 3600}),
    ])
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(proxy_module.asyncio, "sleep", fake_sleep)
    request = await _resolved()

    await _fallback(_routing_proxy(monkeypatch), request, tried={"big"})

    assert slept == [proxy_module.FLOW_MAX_RETRY_DELAY_SEC]


@pytest.mark.asyncio
async def test_a_group_without_a_flow_keeps_its_priority_fallback(session, monkeypatch):
    await admin_groups.create_model_group(ModelGroupCreateRequest(name="fast", strategy="priority"), admin="root")
    for priority, name in enumerate(("small", "big", "spare")):
        await admin_groups.add_group_member(
            "fast", ModelGroupMemberRequest(model_display_name=name, priority=priority), admin="root")
    request = _chat()
    request["model"] = "small"

    after = await _fallback(_routing_proxy(monkeypatch), request, tried={"small"})

    assert after["model"] == "big"


# --- a node that cannot be reached at all -------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_connection_failure_also_follows_the_flow(session, monkeypatch, stream):
    await _flow_group(status_edges=[_status("s", "big", "spare", codes=["5xx"])])
    proxy = OllamaProxy()
    sent = []

    def upstream(request):
        sent.append(request.url.host)
        if request.url.host == "node-big":
            raise httpx.ConnectError("refused")
        body = b'{"model":"spare","message":{"role":"assistant","content":"ok"},"done":true}\n'
        return httpx.Response(200, stream=httpx.ByteStream(body))

    client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))

    async def get_client():
        return client

    async def select_node(model_name, exclude_nodes=None, **kw):
        url = f"http://node-{model_name}:11434"
        if any("node-" + model_name in str(n) for n in (exclude_nodes or [])):
            return ("", None, "ollama", None, False)
        return (url, None, "ollama", None, False)

    async def rebind(data, snapshot, base_url):
        return data

    async def noop(*a, **kw):
        return None

    monkeypatch.setattr(proxy, "_get_http_client", get_client)
    monkeypatch.setattr(proxy, "_select_node_url", select_node)
    monkeypatch.setattr(proxy, "_rebind_body_to_node", rebind)
    monkeypatch.setattr(proxy, "_log_user_activity", noop)
    monkeypatch.setattr(proxy, "_record_node_metric_bg", noop)
    monkeypatch.setattr(proxy, "_resolve_node_id_by_url", noop)
    _group_fallback_ok_ctx.set(True)
    request = await _resolved()
    request["stream"] = stream
    common = dict(
        url="http://node-big:11434/api/chat", data=request, is_openai_endpoint=False, username=None,
        original_group="fast", is_group_request=True, tried_models={"big"}, tried_nodes={"http://node-big:11434"},
        endpoint="/api/chat", api_key=None, start_time=time.monotonic(), node_type="ollama",
        bypass_node_access=True, routing_snapshot={"model": "big"},
    )

    if stream:
        response = await proxy._stream_with_failover(
            original_data=dict(request), base_url="http://node-big:11434", **common)
        async for _ in response.body_iterator:
            pass
    else:
        await proxy._non_streaming_with_failover(method="POST", model_name="big", **common)

    assert sent[0] == "node-big"
    assert sent[-1] == "node-spare"
    assert "node-small" not in sent


# --- internal bookkeeping stays inside the gateway ----------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_provider_specific_proxies_never_see_the_gateways_own_keys(monkeypatch, stream):
    proxy = OllamaProxy()
    seen = {}

    async def specialized(**kwargs):
        seen.update(kwargs["data"])
        return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}

    async def noop(*a, **kw):
        return None

    monkeypatch.setattr(proxy, "_try_specialized_node_proxy", specialized)
    monkeypatch.setattr(proxy, "_log_user_activity", noop)
    monkeypatch.setattr(proxy, "_record_node_metric_bg", noop)
    data = {"model": "m", "messages": [], "stream": stream,
            "_auth": {"username": "alice"}, "_flow_state": {"group": "fast"}}
    common = dict(
        url="https://bedrock-runtime.eu-west-1.amazonaws.com/v1/chat/completions", data=data,
        is_openai_endpoint=True, username="alice", original_group=None, tried_models={"m"},
        tried_nodes=set(), endpoint="/v1/chat/completions", api_key=None,
        start_time=time.monotonic(), node_type="bedrock", bypass_node_access=True,
    )

    if stream:
        response = await proxy._stream_with_failover(
            original_data=dict(data), base_url="https://bedrock-runtime.eu-west-1.amazonaws.com", **common)
        async for _ in response.body_iterator:
            pass
    else:
        await proxy._non_streaming_with_failover(method="POST", model_name="m", **common)

    assert seen["model"] == "m"
    assert not [key for key in seen if key.startswith("_")]


# --- routing by what the request is about -------------------------------------

@pytest.mark.asyncio
async def test_a_request_is_classified_by_a_model_called_through_the_gateway_itself(session, monkeypatch):
    """The classifier is asked in process, as a request of the gateway's own — and the user's request is none the worse."""
    import asyncio

    import app.proxy as proxy_module
    from app import routing_trace
    from app.services.system_prompt_service import system_prompt_service

    await admin_groups.create_model_group(ModelGroupCreateRequest(name="fast"), admin="root")
    ids = {}
    for name in ("big", "small"):
        added = await admin_groups.add_group_member(
            "fast", ModelGroupMemberRequest(model_display_name=name), admin="root")
        ids[name] = added.id
    await admin_groups.update_model_group("fast", ModelGroupUpdateRequest(
        strategy="flow", router_model="router-model",
        content_categories=[{"name": "code", "description": "Programming"},
                            {"name": "legal", "description": "Contracts"}],
        flow_config={
            "nodes": [{"id": "in", "type": "entry"}, {"id": "c", "type": "router", "router": "content"},
                      {"id": "big", "type": "member", "member_id": ids["big"]},
                      {"id": "small", "type": "member", "member_id": ids["small"]}],
            "edges": [{"id": "e0", "from": "in", "to": "c", "kind": "route"},
                      {"id": "e1", "from": "c", "to": "big", "kind": "route", "when": {"category": "code"}},
                      {"id": "e2", "from": "c", "to": "small", "kind": "route", "when": {"category": "legal"}}],
        }), admin="root")

    proxy = OllamaProxy()
    dispatched, prompted, stored = [], [], []

    async def noop(*a, **kw):
        return None

    async def select_node(model_name, **kw):
        return ("http://node:11434", None, "ollama", None, False)

    async def dispatch(**kw):
        dispatched.append(kw)
        if kw["data"]["model"] == "router-model":
            return {"choices": [{"message": {"role": "assistant", "content": "legal"}}]}
        return {"message": {"role": "assistant", "content": "the answer"}}

    async def apply_to_request(data, **kw):
        prompted.append(kw["mapping"])
        return data

    async def persist(row):
        stored.append(row)

    monkeypatch.setattr(proxy_module, "ollama_proxy", proxy)
    monkeypatch.setattr(proxy, "_ensure_mappings_loaded", noop)
    monkeypatch.setattr(proxy, "_select_node_url", select_node)
    monkeypatch.setattr(proxy, "_resolve_selected_node", noop)
    monkeypatch.setattr(proxy, "_non_streaming_with_failover", dispatch)
    monkeypatch.setattr(system_prompt_service, "apply_to_request", apply_to_request)
    monkeypatch.setattr(routing_trace, "_persist", persist)

    await proxy.proxy_request(
        method="POST", endpoint="/api/chat", data=_chat("is this clause enforceable"), username="alice")
    await asyncio.sleep(0.05)  # the trace is stored in the background

    classifier_call, user_call = dispatched
    assert classifier_call["data"]["model"] == "router-model" and classifier_call["username"] is None
    assert classifier_call["data"]["messages"][-1] == {"role": "user", "content": "is this clause enforceable"}
    assert user_call["data"]["model"] == "small" and user_call["username"] == "alice"
    assert prompted == ["small"]  # admin prompts go to the user's request only
    (trace,) = stored  # the user's request; the classifier call routed through no group
    assert (trace["group_name"], trace["username"], trace["selected_model"]) == ("fast", "alice", "small")
    assert [step["type"] for step in trace["path"]] == ["classify", "pick"]
    assert trace["path"][0]["label"] == "legal"


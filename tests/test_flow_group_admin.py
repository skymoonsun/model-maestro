"""Saving a flow on a model group, and what the gateway keeps in memory of it."""

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app import admin_groups
from app.config import model_group_manager
from app.models import ModelGroupCreateRequest, ModelGroupMemberRequest, ModelGroupUpdateRequest
from app.models_db import (
    Credential,
    ModelGroup,
    ModelGroupMember,
    OllamaNode,
    RoutingTrace,
    model_group_member_nodes,
)
from tests._sqlite_session import open_sqlite_session, session_maker_for


@pytest.fixture
def session(monkeypatch):
    import app.database as database

    adapter = open_sqlite_session([
        Credential.__table__, OllamaNode.__table__, ModelGroup.__table__,
        ModelGroupMember.__table__, model_group_member_nodes, RoutingTrace.__table__,
    ])
    maker = session_maker_for(adapter)
    monkeypatch.setattr(admin_groups, "async_session_maker", maker)
    monkeypatch.setattr(database, "async_session_maker", maker)
    monkeypatch.setattr(admin_groups, "_invalidate_public_models_cache", lambda: None)
    yield adapter
    model_group_manager.invalidate_cache()


async def _group(name="fast", members=("big", "small")):
    await admin_groups.create_model_group(ModelGroupCreateRequest(name=name), admin="root")
    ids = []
    for model in members:
        added = await admin_groups.add_group_member(
            name, ModelGroupMemberRequest(model_display_name=model), admin="root")
        ids.append(added.id)
    return ids


def _flow(big, small):
    return {
        "nodes": [
            {"id": "in", "type": "entry"},
            {"id": "r", "type": "router", "router": "rule"},
            {"id": "big", "type": "member", "member_id": big},
            {"id": "small", "type": "member", "member_id": small},
        ],
        "edges": [
            {"id": "e0", "from": "in", "to": "r", "kind": "route"},
            {"id": "e1", "from": "r", "to": "big", "kind": "route",
             "when": {"conditions": [{"field": "input_chars", "op": ">", "value": 4000}]}},
            {"id": "e2", "from": "r", "to": "small", "kind": "route", "when": {"else": True}},
            {"id": "s1", "from": "big", "to": "small", "kind": "status", "when": {"codes": ["5xx"]}},
        ],
        "default_target": "small",
    }


async def _update(name, **fields):
    return await admin_groups.update_model_group(name, ModelGroupUpdateRequest(**fields), admin="root")


async def _stored_flow(session, name="fast"):
    return (await session.execute(select(ModelGroup.flow_config).where(ModelGroup.name == name))).scalar_one()


# --- saving -------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_valid_flow_is_stored_and_returned(session):
    big, small = await _group()

    updated = await _update("fast", strategy="flow", flow_config=_flow(big, small))

    assert updated.strategy == "flow"
    assert updated.flow_config == _flow(big, small)
    assert await _stored_flow(session) == _flow(big, small)


@pytest.mark.asyncio
async def test_an_invalid_flow_is_refused_with_every_reason(session):
    big, small = await _group()
    broken = _flow(big, small)
    broken["nodes"][2]["member_id"] = 999
    broken["default_target"] = "nowhere"

    with pytest.raises(HTTPException) as exc:
        await _update("fast", flow_config=broken)

    assert exc.value.status_code == 422
    errors = " | ".join(exc.value.detail["flow_config"])
    assert "unknown member_id 999" in errors and "default_target" in errors
    assert await _stored_flow(session) is None


@pytest.mark.asyncio
async def test_a_flow_may_only_name_members_of_its_own_group(session):
    await _group()
    (other_member,) = await _group("slow", members=("elsewhere",))
    foreign = {"nodes": [{"id": "in", "type": "entry"},
                         {"id": "m", "type": "member", "member_id": other_member}],
               "edges": [{"id": "e0", "from": "in", "to": "m", "kind": "route"}]}

    with pytest.raises(HTTPException) as exc:
        await _update("fast", flow_config=foreign)

    assert exc.value.status_code == 422


@pytest.mark.asyncio
async def test_the_flow_strategy_needs_a_flow_that_reaches_a_member(session):
    big, small = await _group()
    unfinished = _flow(big, small)
    unfinished["edges"] = [e for e in unfinished["edges"] if e["id"] != "e0"]

    for fields in ({"strategy": "flow"}, {"strategy": "flow", "flow_config": unfinished}):
        with pytest.raises(HTTPException) as exc:
            await _update("fast", **fields)
        assert exc.value.status_code == 422
        assert "reach" in str(exc.value.detail)

    assert (await _update("fast", description="still round robin")).strategy == "round_robin"


@pytest.mark.asyncio
async def test_an_unfinished_flow_can_be_saved_while_the_group_uses_another_strategy(session):
    big, small = await _group()
    unfinished = _flow(big, small)
    unfinished["edges"] = [e for e in unfinished["edges"] if e["id"] != "e0"]

    updated = await _update("fast", flow_config=unfinished)

    assert updated.strategy == "round_robin"
    assert updated.flow_config == unfinished


@pytest.mark.asyncio
async def test_a_group_on_the_flow_strategy_cannot_have_its_flow_broken_or_removed(session):
    big, small = await _group()
    await _update("fast", strategy="flow", flow_config=_flow(big, small))
    unfinished = _flow(big, small)
    unfinished["edges"] = []

    for fields in ({"flow_config": unfinished}, {"flow_config": None}):
        with pytest.raises(HTTPException) as exc:
            await _update("fast", **fields)
        assert exc.value.status_code == 422

    assert await _stored_flow(session) == _flow(big, small)


@pytest.mark.asyncio
async def test_leaving_the_flow_out_of_an_update_keeps_it_and_null_removes_it(session):
    big, small = await _group()
    await _update("fast", flow_config=_flow(big, small))

    kept = await _update("fast", description="unrelated edit")
    removed = await _update("fast", flow_config=None)

    assert kept.flow_config == _flow(big, small)
    assert removed.flow_config is None


@pytest.mark.asyncio
async def test_deleting_a_member_takes_it_out_of_the_flow(session):
    big, small = await _group()
    await _update("fast", flow_config=_flow(big, small))

    await admin_groups.remove_group_member("fast", small, admin="root")

    stored = await _stored_flow(session)
    assert [n["id"] for n in stored["nodes"]] == ["in", "r", "big"]
    assert [e["id"] for e in stored["edges"]] == ["e0", "e1"]
    assert stored["default_target"] is None


# --- cost of a member ---------------------------------------------------------

@pytest.mark.asyncio
async def test_a_member_can_carry_a_cost_for_cost_based_routing(session):
    await _group(members=())
    added = await admin_groups.add_group_member(
        "fast", ModelGroupMemberRequest(model_display_name="big", cost_per_1m=2.5), admin="root")

    untouched = await admin_groups.update_group_member(
        "fast", added.id, ModelGroupMemberRequest(model_display_name="big", weight=3), admin="root")
    changed = await admin_groups.update_group_member(
        "fast", added.id, ModelGroupMemberRequest(model_display_name="big", cost_per_1m=0.4), admin="root")

    assert (added.cost_per_1m, untouched.cost_per_1m, changed.cost_per_1m) == (2.5, 2.5, 0.4)


# --- what the gateway keeps in memory ----------------------------------------

@pytest.mark.asyncio
async def test_the_manager_knows_the_strategy_flow_and_members_of_a_group(session):
    big, small = await _group()
    await _update("fast", strategy="flow", flow_config=_flow(big, small))

    assert model_group_manager.get_strategy("fast") == "flow"
    flow = model_group_manager.get_flow("fast")
    assert [n.id for n in flow.nodes] == ["in", "r", "big", "small"]
    assert model_group_manager.member_by_id("fast", small).model_display_name == "small"
    assert model_group_manager.member_by_id("fast", 999) is None


@pytest.mark.asyncio
async def test_a_group_without_a_usable_flow_has_none(session):
    big, small = await _group()
    await _update("fast", flow_config=_flow(big, small))  # saved, but the group is not on flow

    row = (await session.execute(select(ModelGroup).where(ModelGroup.name == "fast"))).scalar_one()
    row.strategy = "flow"
    row.flow_config = {"nodes": "not a flow"}
    await session.commit()
    await model_group_manager.reload()

    assert model_group_manager.get_strategy("fast") == "flow"
    assert model_group_manager.get_flow("fast") is None
    assert model_group_manager.get_flow("missing") is None


# --- seeing what a flow does --------------------------------------------------

def _trace(group="fast", model="big", status=200):
    return {"group_name": group, "strategy": "flow", "username": "alice", "status_code": status,
            "outcome": "ok" if status < 400 else "error", "selected_model": model, "attempts": 1,
            "duration_ms": 12, "context": {"input_chars": 5}, "path": [{"type": "pick", "model": model}]}


@pytest.mark.asyncio
async def test_traces_of_a_group_are_listed_newest_first(session):
    from app.repositories.routing_trace_repository import RoutingTraceRepository

    await _group()
    repo = RoutingTraceRepository(session)
    for model in ("big", "small", "spare"):
        await repo.insert(_trace(model=model))
    await repo.insert(_trace(group="other"))

    first = await admin_groups.list_routing_traces("fast", limit=2, before_id=None, admin="root")
    rest = await admin_groups.list_routing_traces("fast", limit=2, before_id=first[-1].id, admin="root")

    assert [t.selected_model for t in first] == ["spare", "small"]
    assert [t.selected_model for t in rest] == ["big"]
    assert first[0].path == [{"type": "pick", "model": "spare"}] and first[0].created_at is not None


@pytest.mark.asyncio
async def test_traces_of_an_unknown_group_are_404(session):
    with pytest.raises(HTTPException) as exc:
        await admin_groups.list_routing_traces("missing", limit=10, before_id=None, admin="root")

    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_simulation_shows_where_a_request_would_go_without_sending_or_recording_it(session, monkeypatch):
    from app import routing_trace

    stored = []

    async def persist(row):
        stored.append(row)

    monkeypatch.setattr(routing_trace, "_persist", persist)
    big, small = await _group()
    await _update("fast", strategy="flow", flow_config=_flow(big, small))

    long_one = await admin_groups.simulate_model_group(
        "fast", admin_groups.SimulateRequest(prompt="a" * 5000, username="alice"), admin="root")
    short_one = await admin_groups.simulate_model_group(
        "fast", admin_groups.SimulateRequest(messages=[{"role": "user", "content": "hi"}]), admin="root")

    assert (long_one.resolved_model, short_one.resolved_model) == ("big", "small")
    assert long_one.steps == [{"type": "pick", "path": ["in", "r", "big"], "model": "big"}]
    assert long_one.context["input_chars"] == 5000 and long_one.context["username"] == "alice"
    assert stored == []


@pytest.mark.asyncio
async def test_simulation_works_for_a_group_without_a_flow_and_fails_for_no_group(session):
    await _group()

    plain = await admin_groups.simulate_model_group(
        "fast", admin_groups.SimulateRequest(prompt="hi"), admin="root")

    assert plain.resolved_model in ("big", "small") and plain.steps == []
    with pytest.raises(HTTPException) as exc:
        await admin_groups.simulate_model_group("missing", admin_groups.SimulateRequest(prompt="hi"), admin="root")
    assert exc.value.status_code == 404


# --- routing by what a request is about ---------------------------------------

CATEGORIES = [{"name": "code", "description": "Programming"}, {"name": "legal", "description": "Contracts"}]


def _content_flow(big, small, **router):
    return {
        "nodes": [{"id": "in", "type": "entry"},
                  {"id": "c", "type": "router", "router": "content", **router},
                  {"id": "big", "type": "member", "member_id": big},
                  {"id": "small", "type": "member", "member_id": small}],
        "edges": [{"id": "e0", "from": "in", "to": "c", "kind": "route"},
                  {"id": "e1", "from": "c", "to": "big", "kind": "route", "when": {"category": "code"}},
                  {"id": "e2", "from": "c", "to": "small", "kind": "route", "when": {"category": "legal"}}],
    }


async def _refused(name, **fields):
    with pytest.raises(HTTPException) as exc:
        await _update(name, **fields)
    assert exc.value.status_code == 422
    return exc.value.detail


@pytest.mark.asyncio
async def test_categories_and_the_classifier_model_are_stored_returned_and_can_be_cleared(session):
    await _group()

    saved = await _update("fast", router_model=" router-model ", content_categories=[
        {"name": " code ", "description": "Programming", "junk": 1}, {"name": "legal", "description": "Contracts"}])
    kept = await _update("fast", description="unrelated edit")
    cleared = await _update("fast", router_model=None, content_categories=None)

    assert (saved.router_model, saved.content_categories) == ("router-model", CATEGORIES)
    assert (kept.router_model, kept.content_categories) == ("router-model", CATEGORIES)
    assert (cleared.router_model, cleared.content_categories) == (None, None)


@pytest.mark.asyncio
async def test_malformed_categories_are_refused(session):
    await _group()

    detail = await _refused("fast", content_categories=[{"name": "a"}, {"name": "A"}])

    assert "duplicate" in " ".join(detail["content_categories"])


@pytest.mark.asyncio
async def test_a_content_router_needs_the_groups_categories_and_a_classifier(session):
    big, small = await _group()
    flow = _content_flow(big, small)

    no_categories = await _refused("fast", flow_config=flow, router_model="router-model")
    no_classifier = await _refused("fast", flow_config=flow, content_categories=CATEGORIES)
    together = await _update("fast", strategy="flow", flow_config=flow,
                             content_categories=CATEGORIES, router_model="router-model")

    assert "categories" in " ".join(no_categories["flow_config"])
    assert "classifier model" in " ".join(no_classifier["flow_config"])
    assert together.flow_config == flow and together.strategy == "flow"


@pytest.mark.asyncio
async def test_a_category_or_classifier_the_flow_relies_on_cannot_be_taken_away(session):
    big, small = await _group()
    await _update("fast", strategy="flow", flow_config=_content_flow(big, small),
                  content_categories=CATEGORIES, router_model="router-model")

    without_legal = await _refused("fast", content_categories=CATEGORIES[:1])
    without_classifier = await _refused("fast", router_model=None)
    own_classifier = await _update("fast", router_model=None,
                                   flow_config=_content_flow(big, small, router_model="tiny-classifier"))

    assert "unknown category 'legal'" in " ".join(without_legal["flow_config"])
    assert "classifier model" in " ".join(without_classifier["flow_config"])
    assert (own_classifier.router_model, own_classifier.content_categories) == (None, CATEGORIES)


@pytest.mark.asyncio
async def test_the_manager_hands_the_flow_its_categories_and_classifier(session):
    big, small = await _group()
    await _update("fast", strategy="flow", flow_config=_content_flow(big, small),
                  content_categories=CATEGORIES, router_model="router-model")
    await _group("plain", members=("other",))

    assert model_group_manager.routing_settings("fast") == {"categories": CATEGORIES, "router_model": "router-model"}
    assert model_group_manager.routing_settings("plain") == {"categories": [], "router_model": None}
    assert model_group_manager.routing_settings("missing") is None
    assert model_group_manager.get_flow("fast") is not None  # the flow is checked against the group's categories


class _Classifier:
    """Stands in for the gateway's own proxy: the classifier model answers with a fixed category."""

    def __init__(self, answer):
        self.answer, self.calls = answer, []

    async def proxy_request(self, **kwargs):
        self.calls.append(kwargs)
        return {"choices": [{"message": {"role": "assistant", "content": self.answer}}]}


@pytest.mark.asyncio
async def test_a_group_routes_by_content_and_the_simulation_shows_why(session, monkeypatch):
    import app.proxy as proxy_module

    big, small = await _group()
    await _update("fast", strategy="flow", flow_config=_content_flow(big, small),
                  content_categories=CATEGORIES, router_model="router-model")
    classifier = _Classifier("legal")
    monkeypatch.setattr(proxy_module, "ollama_proxy", classifier)

    resolved = await model_group_manager.resolve_model_with_metadata(
        "fast", {"model": "fast", "messages": [{"role": "user", "content": "review my contract"}]})
    simulated = await admin_groups.simulate_model_group(
        "fast", admin_groups.SimulateRequest(prompt="review my contract"), admin="root")

    assert resolved[0] == "small" and simulated.resolved_model == "small"
    assert simulated.steps == [
        {"type": "classify", "router": "c", "kind": "content", "model": "router-model", "label": "legal"},
        {"type": "pick", "path": ["in", "c", "small"], "model": "small"},
    ]
    assert [call["data"]["model"] for call in classifier.calls] == ["router-model", "router-model"]


# --- response cache switches of a group -------------------------------------------

@pytest.mark.asyncio
async def test_a_group_can_take_part_in_the_response_cache(session):
    await _group()

    by_default = await _update("fast", description="untouched")
    switched_on = await _update("fast", cache_enabled=True, cache_scope="global")
    kept = await _update("fast", description="unrelated edit")
    switched_off = await _update("fast", cache_enabled=False)

    assert (by_default.cache_enabled, by_default.cache_scope) == (False, "isolated")
    assert (switched_on.cache_enabled, switched_on.cache_scope) == (True, "global")
    assert (kept.cache_enabled, kept.cache_scope) == (True, "global")
    assert (switched_off.cache_enabled, switched_off.cache_scope) == (False, "global")
    assert model_group_manager.get_cache_settings("fast") == (False, "global")
    assert model_group_manager.get_cache_settings("missing") == (False, "isolated")


def test_an_unknown_cache_scope_is_refused():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ModelGroupUpdateRequest(cache_scope="everyone")


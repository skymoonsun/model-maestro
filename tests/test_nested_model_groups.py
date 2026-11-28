"""A model group can have another group as a member.

Resolving the parent picks a member by the parent's strategy; when that
member is itself a group, resolution continues inside the child group (its
own strategy, its own members' preferred nodes). Cycles are rejected when a
member is added and, as a second line of defence, cut off at resolution time.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.config import ModelGroupManager, _MAX_GROUP_NESTING_DEPTH
from app.proxy import OllamaProxy


def _member(name, priority=0, tags=None, member_id=None):
    return SimpleNamespace(
        id=member_id, model_display_name=name, priority=priority, weight=1,
        capability_tags=tags or [], is_vision_source=False, is_active=True, preferred_nodes=[],
    )


def _group(name, members, strategy="priority"):
    return {
        "group": SimpleNamespace(name=name, strategy=strategy, is_active=True,
                                 max_failover_retries=None, fail_cache_enabled=False),
        "members": members,
    }


@pytest.fixture
def manager():
    manager = ModelGroupManager()
    manager._cache_loaded = True
    return manager


def _install(manager, **groups):
    manager._groups = {name: _group(name, members) for name, members in groups.items()}


# --------------------------------------------------------------------------
# Resolution
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_group_member_resolves_through_the_child_group(manager):
    _install(manager, parent=[_member("child")], child=[_member("real-model")])

    model, _, _ = await manager.resolve_model_with_metadata("parent")

    assert model == "real-model"


@pytest.mark.asyncio
async def test_the_childs_strategy_picks_the_model(manager):
    _install(manager, parent=[_member("child")],
             child=[_member("second", priority=5), _member("first", priority=1)])

    model, _, _ = await manager.resolve_model_with_metadata("parent")

    assert model == "first"


@pytest.mark.asyncio
async def test_the_childs_preferred_nodes_win_over_the_parent_links(manager):
    link = _member("child", member_id=1)
    leaf = _member("real-model", member_id=2)
    _install(manager, parent=[link], child=[leaf])
    manager.preferred_node_ids_for_member = lambda member: {1: [99], 2: [7, 8]}.get(member.id)
    manager.node_priority_overrides_for_member = lambda member: None

    model, node_ids, _ = await manager.resolve_model_with_metadata("parent")

    assert (model, node_ids) == ("real-model", [7, 8])


@pytest.mark.asyncio
async def test_a_group_that_contains_itself_resolves_to_its_own_name(manager):
    _install(manager, loop=[_member("loop")])

    model, node_ids, _ = await manager.resolve_model_with_metadata("loop")

    assert (model, node_ids) == ("loop", None)


@pytest.mark.asyncio
async def test_an_indirect_cycle_terminates(manager):
    _install(manager, a=[_member("b")], b=[_member("a")])

    model, _, _ = await manager.resolve_model_with_metadata("a")

    assert model == "a"


@pytest.mark.asyncio
async def test_nesting_is_bounded(manager):
    depth = _MAX_GROUP_NESTING_DEPTH + 3
    chain = {f"g{i}": [_member(f"g{i + 1}")] for i in range(depth)}
    chain[f"g{depth}"] = [_member("real-model")]
    _install(manager, **chain)

    model, _, _ = await manager.resolve_model_with_metadata("g0")

    assert model == f"g{_MAX_GROUP_NESTING_DEPTH}"  # cut off, did not recurse to the end


@pytest.mark.asyncio
async def test_a_chain_within_the_limit_resolves_fully(manager):
    _install(manager, top=[_member("mid")], mid=[_member("low")], low=[_member("real-model")])

    model, _, _ = await manager.resolve_model_with_metadata("top")

    assert model == "real-model"


# --------------------------------------------------------------------------
# Cycle detection
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_would_create_cycle(manager):
    _install(manager, a=[_member("b")], b=[_member("real")], c=[])

    assert await manager.would_create_cycle("a", "a") is True       # self-containment
    assert await manager.would_create_cycle("b", "a") is True       # a already contains b
    assert await manager.would_create_cycle("a", "real") is False   # a plain model never cycles
    assert await manager.would_create_cycle("a", "c") is False      # unrelated group
    assert await manager.would_create_cycle("c", "a") is False      # nesting without a loop


@pytest.mark.asyncio
async def test_transitive_containment_is_detected(manager):
    _install(manager, a=[_member("b")], b=[_member("c")], c=[_member("real")])

    assert await manager.would_create_cycle("c", "a") is True
    assert await manager.group_contains_transitively("a", "real") is True
    assert await manager.group_contains_transitively("c", "a") is False


# --------------------------------------------------------------------------
# Admin API refuses to create a cycle
# --------------------------------------------------------------------------

class _ACM:
    async def __aenter__(self):
        session = MagicMock()
        session.commit = AsyncMock()
        return session

    async def __aexit__(self, *exc):
        return False


@pytest.fixture
def admin(manager):
    import app.admin_groups as admin_groups

    _install(manager, a=[_member("b")], b=[_member("real")])
    manager.reload = AsyncMock()
    repo = MagicMock()
    repo.get_group_by_name = AsyncMock(return_value=SimpleNamespace(id=1, name="b"))
    repo.add_member = AsyncMock()
    existing = _member("real", member_id=5)
    repo.get_members_by_group_name = AsyncMock(return_value=[existing])
    with patch.object(admin_groups, "model_group_manager", manager), \
            patch.object(admin_groups, "ModelGroupRepository", MagicMock(return_value=repo)), \
            patch.object(admin_groups, "async_session_maker", lambda: _ACM()):
        yield SimpleNamespace(module=admin_groups, repo=repo, member=existing)


@pytest.mark.asyncio
async def test_adding_a_member_that_closes_a_loop_is_rejected(admin):
    from app.models import ModelGroupMemberRequest

    with pytest.raises(HTTPException) as exc:
        await admin.module.add_group_member(
            "b", ModelGroupMemberRequest(model_display_name="a"), admin="admin",
        )

    assert exc.value.status_code == 400
    assert "cycle" in exc.value.detail
    admin.repo.add_member.assert_not_awaited()


@pytest.mark.asyncio
async def test_pointing_an_existing_member_at_a_group_that_closes_a_loop_is_rejected(admin):
    from app.models import ModelGroupMemberRequest

    with pytest.raises(HTTPException) as exc:
        await admin.module.update_group_member(
            "b", 5, ModelGroupMemberRequest(model_display_name="a"), admin="admin",
        )

    assert exc.value.status_code == 400
    assert admin.member.model_display_name == "real"  # unchanged


# --------------------------------------------------------------------------
# Failing over to a member that is a group
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fallback_to_a_group_member_routes_through_the_child_groups_nodes(monkeypatch, manager):
    import app.proxy as proxy_module

    link = _member("child", priority=1, member_id=1)
    leaf = _member("real-model", member_id=2)
    _install(manager, parent=[_member("first", priority=0, member_id=3), link], child=[leaf])
    manager.preferred_node_ids_for_member = lambda member: {1: [99], 2: [7, 8]}.get(member.id)
    manager.node_priority_overrides_for_member = lambda member: None
    monkeypatch.setattr(proxy_module, "model_group_manager", manager)

    proxy = OllamaProxy()
    selected = {}

    async def select_node(model_name, **kw):
        selected["model"] = model_name
        selected["allowed_node_ids"] = kw.get("allowed_node_ids")
        return ("http://node-b:8000", None, "vllm", None, False)

    async def rebind(data, snapshot, base_url):
        return data

    monkeypatch.setattr(proxy, "_select_node_url", select_node)
    monkeypatch.setattr(proxy, "_rebind_body_to_node", rebind)

    state = await proxy._apply_model_group_fallback(
        original_group="parent", failed_for_group="first", tried_models={"first"},
        original_data={"model": "first"}, current_data={"model": "first"}, rsnap={},
        endpoint="/v1/chat/completions", exclude_scoped=False, bypass_node_access=True,
        username=None, tried_nodes=set(), routing_catalog_names=None,
        status_code=503, attempt=0,
    )

    assert state is not None
    assert selected == {"model": "real-model", "allowed_node_ids": [7, 8]}


@pytest.mark.asyncio
async def test_a_new_group_cannot_list_itself_as_a_member(admin):
    from app.models import ModelGroupCreateRequest, ModelGroupMemberRequest

    admin.repo.group_exists = AsyncMock(return_value=False)
    admin.repo.create_group = AsyncMock()

    with pytest.raises(HTTPException) as exc:
        await admin.module.create_model_group(
            ModelGroupCreateRequest(name="new", members=[
                ModelGroupMemberRequest(model_display_name="real"),
                ModelGroupMemberRequest(model_display_name="new"),
            ]),
            admin="admin",
        )

    assert exc.value.status_code == 400
    admin.repo.create_group.assert_not_awaited()

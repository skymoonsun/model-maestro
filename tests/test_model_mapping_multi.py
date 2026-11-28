"""Several mappings for one display name: storage, the write rules and the admin API."""

import pytest
from fastapi import HTTPException

from app import admin
from app.config import ModelMappingManager
from app.models import CreateMappingRequest
from app.models_db import Credential, ModelMapping, OllamaNode, model_mapping_nodes
from app.repositories.model_mapping_repository import ModelMappingRepository
from tests._sqlite_session import open_sqlite_session, session_maker_for


@pytest.fixture
def session(monkeypatch):
    import app.database as database

    adapter = open_sqlite_session(
        [Credential.__table__, OllamaNode.__table__, ModelMapping.__table__, model_mapping_nodes]
    )
    monkeypatch.setattr(database, "async_session_maker", session_maker_for(adapter))
    return adapter


@pytest.fixture
def nodes(session):
    """Three nodes with ids 1, 2 and 3."""
    for name in ("n1", "n2", "n3"):
        session.add(OllamaNode(name=name, base_url=f"http://{name}", node_type="ollama"))
    session._session.commit()
    return [1, 2, 3]


@pytest.fixture
def manager(session, tmp_path):
    return ModelMappingManager(cache_dir=str(tmp_path))


async def _stored(manager):
    return sorted(
        (m["display_name"], m["real_name"], tuple(m["node_ids"])) for m in await manager.list_mappings()
    )


# --- schema -------------------------------------------------------------------

def test_a_mapping_is_unique_by_display_and_real_name_not_by_display_name_alone():
    table = ModelMapping.__table__

    assert table.c.display_name.unique is not True
    assert not any(index.unique for index in table.indexes if "display_name" in index.name)
    assert [
        tuple(col.name for col in constraint.columns)
        for constraint in table.constraints
        if constraint.__class__.__name__ == "UniqueConstraint"
    ] == [("display_name", "real_name")]


# --- repository ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_two_real_names_can_share_a_display_name(session, nodes):
    repo = ModelMappingRepository(session)
    await repo.upsert("gpt-oss", "gpt-oss:cloud", [1])
    _, is_new = await repo.upsert("gpt-oss", "openai/gpt-oss", [2])

    assert is_new is True
    assert [m.real_name for m in await repo.list_by_display_name("gpt-oss")] == [
        "gpt-oss:cloud", "openai/gpt-oss",
    ]


@pytest.mark.asyncio
async def test_same_pair_again_updates_the_row_instead_of_adding_one(session, nodes):
    repo = ModelMappingRepository(session)
    await repo.upsert("gpt-oss", "gpt-oss:cloud", [1], context_length=4096)

    mapping, is_new = await repo.upsert("gpt-oss", "gpt-oss:cloud", [2], context_length=8192)

    assert is_new is False
    assert mapping.context_length == 8192
    assert len(await repo.list_all()) == 1


@pytest.mark.asyncio
async def test_lookup_by_display_name_alone_survives_several_rows(session, nodes):
    repo = ModelMappingRepository(session)
    await repo.upsert("gpt-oss", "gpt-oss:cloud", [1])
    await repo.upsert("gpt-oss", "openai/gpt-oss", [2])

    assert (await repo.get_by_display_name("gpt-oss")).real_name == "gpt-oss:cloud"
    assert (await repo.get_by_display_name("gpt-oss", "openai/gpt-oss")).real_name == "openai/gpt-oss"
    assert await repo.get_by_display_name("gpt-oss", "missing") is None
    assert await repo.exists("gpt-oss") is True
    assert await repo.exists("gpt-oss", "missing") is False
    assert (await repo.get_by_real_name("openai/gpt-oss")).display_name == "gpt-oss"


@pytest.mark.asyncio
async def test_delete_takes_one_row_or_the_whole_display_name(session, nodes):
    repo = ModelMappingRepository(session)
    await repo.upsert("gpt-oss", "gpt-oss:cloud", [1])
    await repo.upsert("gpt-oss", "openai/gpt-oss", [2])
    await repo.upsert("gpt-oss", "other/gpt-oss", [3])

    assert await repo.delete("gpt-oss", "openai/gpt-oss") is True
    assert [m.real_name for m in await repo.list_by_display_name("gpt-oss")] == [
        "gpt-oss:cloud", "other/gpt-oss",
    ]

    assert await repo.delete("gpt-oss") is True
    assert await repo.list_by_display_name("gpt-oss") == []


# --- manager: create ----------------------------------------------------------

@pytest.mark.asyncio
async def test_second_mapping_for_a_display_name_is_added_and_resolved_per_node(manager, nodes):
    await manager.create_or_update_mapping("gpt-oss", "gpt-oss:cloud", node_ids=[1])
    created = await manager.create_or_update_mapping("gpt-oss", "openai/gpt-oss", node_ids=[2, 3])

    assert created["is_new"] is True
    assert created["node_ids"] == [2, 3]
    assert await _stored(manager) == [
        ("gpt-oss", "gpt-oss:cloud", (1,)), ("gpt-oss", "openai/gpt-oss", (2, 3)),
    ]
    assert manager.get_real_model_name_for_node("gpt-oss", 3) == "openai/gpt-oss"
    assert manager.get_restricted_node_ids("gpt-oss") == [1, 2, 3]


@pytest.mark.asyncio
async def test_a_second_global_mapping_is_refused(manager, nodes):
    await manager.create_or_update_mapping("gpt-oss", "gpt-oss:cloud")

    with pytest.raises(ValueError, match="all nodes"):
        await manager.create_or_update_mapping("gpt-oss", "openai/gpt-oss")

    assert await _stored(manager) == [("gpt-oss", "gpt-oss:cloud", ())]


@pytest.mark.asyncio
async def test_a_node_cannot_be_claimed_by_two_mappings_of_one_display_name(manager, nodes):
    await manager.create_or_update_mapping("gpt-oss", "gpt-oss:cloud", node_ids=[1, 2])

    with pytest.raises(ValueError, match=r"node\(s\) \[2\]"):
        await manager.create_or_update_mapping("gpt-oss", "openai/gpt-oss", node_ids=[2, 3])


@pytest.mark.asyncio
async def test_global_and_pinned_mappings_can_coexist(manager, nodes):
    await manager.create_or_update_mapping("gpt-oss", "gpt-oss:cloud")
    await manager.create_or_update_mapping("gpt-oss", "openai/gpt-oss", node_ids=[2])

    assert manager.get_real_model_name_for_node("gpt-oss", 2) == "openai/gpt-oss"
    assert manager.get_real_model_name_for_node("gpt-oss", 1) == "gpt-oss:cloud"


@pytest.mark.asyncio
async def test_resending_a_mapping_does_not_conflict_with_itself(manager, nodes):
    await manager.create_or_update_mapping("gpt-oss", "gpt-oss:cloud", node_ids=[1])

    again = await manager.create_or_update_mapping("gpt-oss", "gpt-oss:cloud", node_ids=[1, 2])

    assert again["is_new"] is False
    assert await _stored(manager) == [("gpt-oss", "gpt-oss:cloud", (1, 2))]


@pytest.mark.asyncio
async def test_resending_without_nodes_keeps_the_stored_nodes(manager, nodes):
    await manager.create_or_update_mapping("gpt-oss", "gpt-oss:cloud", node_ids=[1])
    await manager.create_or_update_mapping("gpt-oss", "openai/gpt-oss", node_ids=[2])

    again = await manager.create_or_update_mapping("gpt-oss", "gpt-oss:cloud", context_length=4096)

    assert again["node_ids"] == [1]
    assert manager.get_context_length("gpt-oss") == 4096


# --- manager: update ----------------------------------------------------------

@pytest.mark.asyncio
async def test_update_changes_the_mapping_named_by_its_old_real_name(manager, nodes):
    await manager.create_or_update_mapping("gpt-oss", "gpt-oss:cloud", node_ids=[1])
    await manager.create_or_update_mapping("gpt-oss", "openai/gpt-oss", node_ids=[2])

    updated = await manager.update_mapping(
        "gpt-oss", real_name="openai/gpt-oss-120b", old_real_name="openai/gpt-oss",
    )

    assert updated["real_name"] == "openai/gpt-oss-120b"
    assert updated["node_ids"] == [2]
    assert await _stored(manager) == [
        ("gpt-oss", "gpt-oss:cloud", (1,)), ("gpt-oss", "openai/gpt-oss-120b", (2,)),
    ]


@pytest.mark.asyncio
async def test_update_without_old_real_name_changes_the_only_mapping(manager, nodes):
    await manager.create_or_update_mapping("serve", "serve:cloud")

    await manager.update_mapping("serve", "serve-renamed", "serve:cloud-v2")

    assert await _stored(manager) == [("serve-renamed", "serve:cloud-v2", ())]
    assert manager.get_real_model_name("serve") == "serve"
    assert manager.get_real_model_name("serve-renamed") == "serve:cloud-v2"


@pytest.mark.asyncio
async def test_update_without_old_real_name_matches_the_unchanged_real_name(manager, nodes):
    await manager.create_or_update_mapping("gpt-oss", "gpt-oss:cloud", node_ids=[1])
    await manager.create_or_update_mapping("gpt-oss", "openai/gpt-oss", node_ids=[2])

    await manager.update_mapping("gpt-oss", real_name="openai/gpt-oss", node_ids=[2, 3])

    assert await _stored(manager) == [
        ("gpt-oss", "gpt-oss:cloud", (1,)), ("gpt-oss", "openai/gpt-oss", (2, 3)),
    ]


@pytest.mark.asyncio
async def test_update_that_cannot_tell_which_mapping_is_meant_is_refused(manager, nodes):
    await manager.create_or_update_mapping("gpt-oss", "gpt-oss:cloud", node_ids=[1])
    await manager.create_or_update_mapping("gpt-oss", "openai/gpt-oss", node_ids=[2])

    with pytest.raises(ValueError, match="old_real_name"):
        await manager.update_mapping("gpt-oss", real_name="brand/new-name")


@pytest.mark.asyncio
async def test_update_cannot_turn_a_mapping_into_a_duplicate(manager, nodes):
    await manager.create_or_update_mapping("gpt-oss", "gpt-oss:cloud", node_ids=[1])
    await manager.create_or_update_mapping("gpt-oss", "openai/gpt-oss", node_ids=[2])

    with pytest.raises(ValueError, match="already exists"):
        await manager.update_mapping("gpt-oss", real_name="gpt-oss:cloud", old_real_name="openai/gpt-oss")


@pytest.mark.asyncio
async def test_update_cannot_make_a_second_global_mapping(manager, nodes):
    await manager.create_or_update_mapping("gpt-oss", "gpt-oss:cloud")
    await manager.create_or_update_mapping("gpt-oss", "openai/gpt-oss", node_ids=[2])

    with pytest.raises(ValueError, match="all nodes"):
        await manager.update_mapping("gpt-oss", node_ids=[], old_real_name="openai/gpt-oss")


@pytest.mark.asyncio
async def test_renaming_into_another_display_name_respects_its_mappings(manager, nodes):
    await manager.create_or_update_mapping("gpt-oss", "gpt-oss:cloud", node_ids=[1])
    await manager.create_or_update_mapping("other", "openai/gpt-oss", node_ids=[1])

    with pytest.raises(ValueError, match=r"node\(s\) \[1\]"):
        await manager.update_mapping("other", "gpt-oss", old_real_name="openai/gpt-oss")


@pytest.mark.asyncio
async def test_updating_a_missing_mapping_is_an_error(manager, nodes):
    await manager.create_or_update_mapping("gpt-oss", "gpt-oss:cloud")

    with pytest.raises(ValueError, match="not found"):
        await manager.update_mapping("gpt-oss", old_real_name="missing")
    with pytest.raises(ValueError, match="not found"):
        await manager.update_mapping("missing", real_name="x")


# --- manager: delete ----------------------------------------------------------

@pytest.mark.asyncio
async def test_delete_with_a_real_name_removes_only_that_mapping(manager, nodes):
    await manager.create_or_update_mapping("gpt-oss", "gpt-oss:cloud", node_ids=[1])
    await manager.create_or_update_mapping("gpt-oss", "openai/gpt-oss", node_ids=[2])

    await manager.delete_mapping("gpt-oss", "gpt-oss:cloud")

    assert await _stored(manager) == [("gpt-oss", "openai/gpt-oss", (2,))]
    assert manager.get_all_real_names("gpt-oss") == ["openai/gpt-oss"]


@pytest.mark.asyncio
async def test_delete_without_a_real_name_removes_the_display_name(manager, nodes):
    await manager.create_or_update_mapping("gpt-oss", "gpt-oss:cloud", node_ids=[1])
    await manager.create_or_update_mapping("gpt-oss", "openai/gpt-oss", node_ids=[2])

    await manager.delete_mapping("gpt-oss")

    assert await _stored(manager) == []
    assert manager.get_real_model_name("gpt-oss") == "gpt-oss"


@pytest.mark.asyncio
async def test_deleting_a_missing_mapping_is_an_error(manager, nodes):
    await manager.create_or_update_mapping("gpt-oss", "gpt-oss:cloud")

    with pytest.raises(ValueError, match="not found"):
        await manager.delete_mapping("gpt-oss", "missing")


# --- manager: loading ---------------------------------------------------------

@pytest.mark.asyncio
async def test_failed_reload_keeps_the_mappings_already_in_memory(manager, nodes, monkeypatch):
    import app.database as database

    await manager.create_or_update_mapping("gpt-oss", "gpt-oss:cloud")

    def down():
        raise RuntimeError("database is down")

    monkeypatch.setattr(database, "async_session_maker", down)
    await manager.reload()

    assert manager.get_real_model_name("gpt-oss") == "gpt-oss:cloud"


# --- admin API ----------------------------------------------------------------

@pytest.fixture
def api(manager, monkeypatch):
    monkeypatch.setattr(admin, "model_mapper", manager)
    return manager


def _request(**fields):
    return CreateMappingRequest(**fields)


@pytest.mark.asyncio
async def test_api_lists_every_mapping_of_a_display_name(api, nodes):
    await admin.create_or_update_model_mapping(
        _request(display_name="gpt-oss", real_name="gpt-oss:cloud", node_ids=[1]), admin="admin")
    await admin.create_or_update_model_mapping(
        _request(display_name="gpt-oss", real_name="openai/gpt-oss", node_ids=[2]), admin="admin")

    listed = await admin.list_model_mappings(admin="admin")

    assert sorted((m.display_name, m.real_name, m.node_names) for m in listed) == [
        ("gpt-oss", "gpt-oss:cloud", ["n1"]), ("gpt-oss", "openai/gpt-oss", ["n2"]),
    ]


@pytest.mark.asyncio
async def test_api_reports_an_overlapping_mapping_as_a_bad_request(api, nodes):
    await admin.create_or_update_model_mapping(
        _request(display_name="gpt-oss", real_name="gpt-oss:cloud"), admin="admin")

    with pytest.raises(HTTPException) as exc:
        await admin.create_or_update_model_mapping(
            _request(display_name="gpt-oss", real_name="openai/gpt-oss"), admin="admin")

    assert exc.value.status_code == 400
    assert "all nodes" in exc.value.detail


@pytest.mark.asyncio
async def test_api_update_uses_old_real_name_to_pick_the_mapping(api, nodes):
    await api.create_or_update_mapping("gpt-oss", "gpt-oss:cloud", node_ids=[1])
    await api.create_or_update_mapping("gpt-oss", "openai/gpt-oss", node_ids=[2])

    updated = await admin.update_model_mapping(
        "gpt-oss",
        _request(display_name="gpt-oss", real_name="openai/gpt-oss-120b",
                 old_real_name="openai/gpt-oss", node_ids=[2, 3]),
        admin="admin",
    )

    assert (updated.real_name, updated.node_ids) == ("openai/gpt-oss-120b", [2, 3])
    assert await _stored(api) == [
        ("gpt-oss", "gpt-oss:cloud", (1,)), ("gpt-oss", "openai/gpt-oss-120b", (2, 3)),
    ]


@pytest.mark.asyncio
async def test_api_delete_takes_the_real_name_as_a_query_parameter(api, nodes):
    await api.create_or_update_mapping("gpt-oss", "gpt-oss:cloud", node_ids=[1])
    await api.create_or_update_mapping("gpt-oss", "openai/gpt-oss", node_ids=[2])

    await admin.delete_model_mapping("gpt-oss", real_name="openai/gpt-oss", admin="admin")

    assert await _stored(api) == [("gpt-oss", "gpt-oss:cloud", (1,))]


@pytest.mark.asyncio
async def test_api_delete_of_a_missing_mapping_is_404(api, nodes):
    with pytest.raises(HTTPException) as exc:
        await admin.delete_model_mapping("gpt-oss", real_name="missing", admin="admin")

    assert exc.value.status_code == 404


# --- seed ---------------------------------------------------------------------

@pytest.mark.asyncio
async def test_seed_can_run_again_after_a_seeded_name_got_a_second_mapping(session):
    import importlib

    seed = importlib.import_module("app.seeds.001_initial_model_mappings")
    await seed.run(session)
    await session.commit()
    seeded = seed.MODEL_MAPPINGS[0]["display_name"]
    session.add(ModelMapping(display_name=seeded, real_name="another/real-name"))
    await session.commit()

    await seed.run(session)
    await session.commit()

    repo = ModelMappingRepository(session)
    assert len(await repo.list_by_display_name(seeded)) == 2
    assert len(await repo.list_all()) == len(seed.MODEL_MAPPINGS) + 1

"""Model metadata is collected while a node is synced, and can be set by hand.

Discovery stores each model's context length (and, for Ollama, its
capabilities) on its ``node_models`` row, so a model works with sensible
values without anyone creating a mapping for it. A value an admin types in
locks the row: later syncs leave it alone.
"""

import json
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app import admin_models
from app.config import ModelMappingManager
from app.crypto import encrypt_secret
from app.models import ModelMetadataUpdateRequest
from app.models_db import Credential, NodeModel, OllamaNode
from app.node_manager import node_manager
from app.repositories.node_repository import NodeModelRepository
from tests._sqlite_session import open_sqlite_session, session_maker_for


@pytest.fixture
def session():
    return open_sqlite_session([Credential.__table__, OllamaNode.__table__, NodeModel.__table__])


async def _node(session, name="n1", node_type="ollama", base_url=None, **columns):
    node = OllamaNode(
        name=name, node_type=node_type, is_active=True, health_status="healthy",
        base_url=base_url or ("http://ollama:11434" if node_type == "ollama" else "https://api.provider.example/v1"),
        **columns,
    )
    session.add(node)
    await session.commit()
    return node


async def _rows(session, node_id=None):
    stmt = select(NodeModel).order_by(NodeModel.id)
    if node_id is not None:
        stmt = stmt.where(NodeModel.node_id == node_id)
    return (await session.execute(stmt)).scalars().all()


def _upstream(monkeypatch, handler):
    """Route the node manager's HTTP client to ``handler``; returns the requests it received."""
    received = []

    def recording(request):
        received.append(request)
        return handler(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(recording))
    monkeypatch.setattr(node_manager, "get_client", AsyncMock(return_value=client))
    return received


@pytest.fixture(autouse=True)
def quiet_side_effects(monkeypatch):
    """Sync touches the process-wide mapping manager and caches; keep the tests away from them."""
    from app import config

    monkeypatch.setattr(config.model_mapper, "reload_node_metadata", AsyncMock())
    monkeypatch.setattr(node_manager, "invalidate_cache", AsyncMock())


# --- storing ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_metadata_is_stored_with_a_new_model(session):
    node = await _node(session)

    row = await NodeModelRepository(session).upsert(
        node.id, "qwen3", context_length=262144, capabilities=["completion", "tools"])

    assert (row.context_length, row.capabilities, row.metadata_locked) == (
        262144, ["completion", "tools"], False,
    )


@pytest.mark.asyncio
async def test_a_sync_that_learns_nothing_keeps_what_was_known(session):
    node = await _node(session)
    repo = NodeModelRepository(session)
    await repo.upsert(node.id, "qwen3", context_length=262144, capabilities=["completion"])

    row = await repo.upsert(node.id, "qwen3")

    assert (row.context_length, row.capabilities) == (262144, ["completion"])


@pytest.mark.asyncio
async def test_a_sync_that_learns_a_new_value_updates_it(session):
    node = await _node(session)
    repo = NodeModelRepository(session)
    await repo.upsert(node.id, "qwen3", context_length=32768)

    row = await repo.upsert(node.id, "qwen3", context_length=262144, capabilities=["vision"])

    assert (row.context_length, row.capabilities) == (262144, ["vision"])


@pytest.mark.asyncio
async def test_locked_metadata_is_not_overwritten_by_a_sync(session):
    node = await _node(session)
    repo = NodeModelRepository(session)
    row = await repo.upsert(node.id, "qwen3", context_length=100_000, capabilities=["completion"])
    row.metadata_locked = True
    await session.commit()

    row = await repo.upsert(node.id, "qwen3", context_length=262144, capabilities=["vision"])

    assert (row.context_length, row.capabilities) == (100_000, ["completion"])


# --- OpenAI-compatible nodes: the listing already says it ----------------------

@pytest.mark.asyncio
async def test_context_length_from_an_openai_listing_is_stored(session, monkeypatch):
    node = await _node(session, node_type="openai", api_key="sk-node")

    def handler(request):
        return httpx.Response(200, json={"data": [
            {"id": "big", "context_length": 200000},
            {"id": "vllm-style", "max_model_len": 32768},
            {"id": "silent"},
        ]})

    _upstream(monkeypatch, handler)

    result = await node_manager.sync_node_models(node.id, session)

    assert result["success"] is True
    assert {r.model_name: r.context_length for r in await _rows(session)} == {
        "big": 200000, "vllm-style": 32768, "silent": None,
    }


# --- Ollama nodes: ask /api/show for what is missing ----------------------------

def _ollama(show=None, tags=("qwen3:latest", "llama3:8b")):
    show = show or {}

    def handler(request):
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": name, "details": {}} for name in tags]})
        if request.url.path == "/api/show":
            name = json.loads(request.content)["model"]
            answer = show.get(name)
            if isinstance(answer, int):
                return httpx.Response(answer, json={"error": "gone"})
            if answer is None:
                raise httpx.ConnectError("node unreachable")
            return httpx.Response(200, json=answer)
        return httpx.Response(404)

    return handler


QWEN_SHOW = {"capabilities": ["completion", "tools"],
             "model_info": {"general.architecture": "qwen3", "qwen3.context_length": 262144}}
LLAMA_SHOW = {"capabilities": ["completion"], "model_info": {"llama.context_length": 8192}}


@pytest.mark.asyncio
async def test_ollama_models_get_their_metadata_from_show(session, monkeypatch):
    node = await _node(session)
    _upstream(monkeypatch, _ollama({"qwen3:latest": QWEN_SHOW, "llama3:8b": LLAMA_SHOW}))

    await node_manager.sync_node_models(node.id, session)

    assert {r.model_name: (r.context_length, r.capabilities) for r in await _rows(session)} == {
        "qwen3:latest": (262144, ["completion", "tools"]),
        "llama3:8b": (8192, ["completion"]),
    }


@pytest.mark.asyncio
async def test_models_that_already_have_metadata_are_not_asked_again(session, monkeypatch):
    node = await _node(session)
    await NodeModelRepository(session).upsert(
        node.id, "qwen3:latest", context_length=262144, capabilities=["completion"])
    received = _upstream(monkeypatch, _ollama({"qwen3:latest": QWEN_SHOW, "llama3:8b": LLAMA_SHOW}))

    await node_manager.sync_node_models(node.id, session)

    asked = [json.loads(r.content)["model"] for r in received if r.url.path == "/api/show"]
    assert asked == ["llama3:8b"]


@pytest.mark.asyncio
async def test_a_locked_model_is_not_asked_and_not_changed(session, monkeypatch):
    node = await _node(session)
    row = await NodeModelRepository(session).upsert(node.id, "qwen3:latest", context_length=1000)
    row.metadata_locked = True
    await session.commit()
    received = _upstream(monkeypatch, _ollama({"qwen3:latest": QWEN_SHOW, "llama3:8b": LLAMA_SHOW}))

    await node_manager.sync_node_models(node.id, session)

    asked = [json.loads(r.content)["model"] for r in received if r.url.path == "/api/show"]
    assert "qwen3:latest" not in asked
    stored = {r.model_name: (r.context_length, r.capabilities) for r in await _rows(session)}
    assert stored["qwen3:latest"] == (1000, None)


@pytest.mark.asyncio
async def test_a_model_the_node_cannot_describe_does_not_block_the_others(session, monkeypatch):
    node = await _node(session)
    _upstream(monkeypatch, _ollama({"qwen3:latest": 410, "llama3:8b": LLAMA_SHOW}))

    result = await node_manager.sync_node_models(node.id, session)

    assert result["success"] is True
    stored = {r.model_name: r.context_length for r in await _rows(session)}
    assert stored == {"qwen3:latest": None, "llama3:8b": 8192}


@pytest.mark.asyncio
async def test_an_unreachable_node_is_given_up_on_after_a_few_failures(session, monkeypatch):
    node = await _node(session)
    names = tuple(f"m{i}" for i in range(30))
    received = _upstream(monkeypatch, _ollama({}, tags=names))

    result = await node_manager.sync_node_models(node.id, session)

    assert result["success"] is True  # the listing itself worked
    asked = [r for r in received if r.url.path == "/api/show"]
    assert len(asked) < len(names)


@pytest.mark.asyncio
async def test_show_requests_carry_the_node_credentials(session, monkeypatch):
    credential = Credential(name="c", slug="c", service_key="ollama",
                            secret_encrypted=encrypt_secret({"api_key": "sk-vault"}))
    session.add(credential)
    await session.commit()
    node = await _node(session, credential_id=credential.id, headers={"X-Team": "a"})
    received = _upstream(monkeypatch, _ollama({"qwen3:latest": QWEN_SHOW}, tags=("qwen3:latest",)))

    await node_manager.sync_node_models(node.id, session)

    show = next(r for r in received if r.url.path == "/api/show")
    assert show.headers["authorization"] == "Bearer sk-vault"
    assert show.headers["x-team"] == "a"


@pytest.mark.asyncio
async def test_openai_nodes_are_not_asked_for_show(session, monkeypatch):
    node = await _node(session, node_type="openai")
    received = _upstream(monkeypatch, lambda request: httpx.Response(200, json={"data": [{"id": "m"}]}))

    await node_manager.sync_node_models(node.id, session)

    assert not [r for r in received if r.url.path.endswith("/api/show")]


@pytest.mark.asyncio
async def test_the_mapping_manager_is_refreshed_after_a_sync(session, monkeypatch):
    from app import config

    node = await _node(session)
    _upstream(monkeypatch, _ollama({"qwen3:latest": QWEN_SHOW}, tags=("qwen3:latest",)))

    await node_manager.sync_node_models(node.id, session)

    config.model_mapper.reload_node_metadata.assert_awaited()


# --- reading it back ----------------------------------------------------------

@pytest.mark.asyncio
async def test_the_mapping_manager_reads_node_metadata_from_the_database(session):
    first = await _node(session, "n1")
    second = await _node(session, "n2")
    repo = NodeModelRepository(session)
    await repo.upsert(first.id, "qwen3", context_length=262144, capabilities=["completion", "vision"])
    await repo.upsert(second.id, "qwen3", context_length=32768)
    await repo.upsert(second.id, "bare")
    manager = ModelMappingManager()

    await manager._load_node_metadata(session)

    assert manager.get_context_length("qwen3") == 32768
    assert manager.get_capabilities("qwen3") == ["completion", "vision"]
    assert manager.get_capabilities("bare") is None


# --- setting it by hand -------------------------------------------------------

@pytest.fixture
def api(session, monkeypatch):
    import app.database as database

    monkeypatch.setattr(database, "async_session_maker", session_maker_for(session))
    reload = AsyncMock()
    monkeypatch.setattr(admin_models.model_mapper, "reload_node_metadata", reload)
    return reload


async def _set(model_name, **fields):
    return await admin_models.update_model_metadata(
        model_name, ModelMetadataUpdateRequest(**fields), admin="admin")


@pytest.mark.asyncio
async def test_a_value_set_by_hand_is_written_to_every_node_and_locked(session, api):
    first = await _node(session, "n1")
    second = await _node(session, "n2")
    repo = NodeModelRepository(session)
    await repo.upsert(first.id, "nvidia/model")
    await repo.upsert(second.id, "nvidia/model", context_length=4096)

    result = await _set("nvidia/model", context_length=131072, capabilities=["completion", "tools"])

    assert (result.updated_rows, result.context_length, result.metadata_locked) == (2, 131072, True)
    assert [(r.context_length, r.capabilities, r.metadata_locked) for r in await _rows(session)] == [
        (131072, ["completion", "tools"], True), (131072, ["completion", "tools"], True),
    ]
    api.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_field_that_is_not_sent_is_left_alone(session, api):
    node = await _node(session)
    await NodeModelRepository(session).upsert(node.id, "m", context_length=4096, capabilities=["completion"])

    result = await _set("m", capabilities=["completion", "vision"])

    assert (result.context_length, result.capabilities) == (4096, ["completion", "vision"])


@pytest.mark.asyncio
async def test_unlocking_returns_the_model_to_automatic_sync(session, api):
    node = await _node(session)
    repo = NodeModelRepository(session)
    await repo.upsert(node.id, "m")
    await _set("m", context_length=1000)

    result = await _set("m", locked=False)
    row = await repo.upsert(node.id, "m", context_length=262144)

    assert result.metadata_locked is False
    assert row.context_length == 262144


@pytest.mark.asyncio
async def test_a_value_can_be_cleared_without_locking_the_row_open(session, api):
    node = await _node(session)
    await NodeModelRepository(session).upsert(node.id, "m", context_length=4096)

    result = await _set("m", context_length=None, locked=False)

    assert (result.context_length, result.metadata_locked) == (None, False)


@pytest.mark.asyncio
async def test_model_names_with_slashes_and_colons_are_accepted(session, api):
    node = await _node(session)
    await NodeModelRepository(session).upsert(node.id, "meta/llama-3.1:70b")

    assert (await _set("meta/llama-3.1:70b", context_length=128000)).updated_rows == 1


@pytest.mark.asyncio
async def test_setting_metadata_of_an_unknown_model_is_404(session, api):
    with pytest.raises(HTTPException) as exc:
        await _set("missing", context_length=1000)

    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_an_empty_update_is_rejected(session, api):
    node = await _node(session)
    await NodeModelRepository(session).upsert(node.id, "m")

    with pytest.raises(HTTPException) as exc:
        await _set("m")

    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_a_nonsense_context_length_is_rejected():
    with pytest.raises(ValueError):
        ModelMetadataUpdateRequest(context_length=0)


# --- routing of the endpoint --------------------------------------------------

def _endpoint_for(method, path):
    from starlette.routing import Match

    from app.main import app

    scope = {"type": "http", "method": method, "path": path, "root_path": "", "query_string": b"", "headers": []}
    for route in app.router.routes:
        match, _ = route.matches(scope)
        if match == Match.FULL:
            return route.endpoint.__name__
    return None


def test_metadata_route_takes_model_names_that_contain_slashes():
    assert _endpoint_for("PATCH", "/admin/models/meta/llama-3.1:70b/metadata") == "update_model_metadata"
    assert _endpoint_for("PATCH", "/admin/models/qwen3/metadata") == "update_model_metadata"


def test_metadata_route_does_not_shadow_the_capabilities_route():
    assert _endpoint_for("PATCH", "/admin/models/qwen3/capabilities") == "update_model_capabilities"

""""Sync capabilities" finishes even when a node does not answer.

The sync asks a node about every mapped model (``/api/show`` on Ollama,
``/v1/models`` on OpenAI-compatible nodes).

Bug: it did so one model at a time and kept asking a node that had stopped
answering. With one unreachable node (or an unreachable default URL) the
request took (number of models x timeout), ran into the caller's timeout and
showed up as a 500 in the admin UI.

Now the calls run concurrently, and a node that fails to answer several times
in a row is given up on: its remaining models are reported as skipped. An
HTTP error status is the MODEL's problem (retired model, broken file) and
does not count against the node.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import app.admin_models as admin_models

LIVE = "http://live-node:11434"
DEAD = "http://dead-node:11434"
VLLM = "http://vllm-node:8000"


def _mapping(name, context_length=None, capabilities=None):
    return SimpleNamespace(display_name=name, real_name=name, capabilities=capabilities,
                           context_length=context_length)


class _Session:
    def __init__(self):
        self.commit = AsyncMock()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.fixture
def sync(monkeypatch):
    """Run the sync against a fake fleet; ``calls`` lists the upstream requests that were made."""
    import app.database as database
    import app.node_manager as node_manager_module
    import app.repositories.model_mapping_repository as mapping_repository

    state = SimpleNamespace(calls=[], in_flight=0, max_in_flight=0, node_of={}, retired=set(),
                            session=_Session())

    async def upstream(request):
        state.in_flight += 1
        state.max_in_flight = max(state.max_in_flight, state.in_flight)
        try:
            await asyncio.sleep(0.005)
            base = f"{request.url.scheme}://{request.url.host}:{request.url.port}"
            state.calls.append(base)
            if base == DEAD:
                raise httpx.ConnectError("All connection attempts failed", request=request)
            if base == VLLM:
                return httpx.Response(200, json={"data": [{"id": "vllm-model", "max_model_len": 32768}]})
            import json
            model = json.loads(request.content)["name"]
            if model in state.retired:
                return httpx.Response(410, json={"error": "model was retired"})
            return httpx.Response(200, json={"capabilities": ["completion", "tools"]})
        finally:
            state.in_flight -= 1

    real_client = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(upstream)
        return real_client(*args, **kwargs)

    async def nodes_for(model_name, session=None, **kw):
        base = state.node_of.get(model_name)
        if not base:
            return []
        return [{"base_url": base, "node_type": "vllm" if base == VLLM else "ollama", "api_key": None}]

    repo = MagicMock()
    monkeypatch.setattr(admin_models.httpx, "AsyncClient", client)
    monkeypatch.setattr(database, "async_session_maker", lambda: state.session)
    monkeypatch.setattr(mapping_repository, "ModelMappingRepository", lambda session: repo)
    monkeypatch.setattr(node_manager_module.node_manager, "get_nodes_for_model", nodes_for)
    monkeypatch.setattr(admin_models.model_mapper, "reload", AsyncMock())
    monkeypatch.setattr(admin_models, "_get_ollama_url", lambda: DEAD)

    async def run(mappings, node_of):
        state.node_of = node_of
        repo.list_all = AsyncMock(return_value=mappings)
        return await admin_models.sync_all_capabilities(admin="admin")

    state.run = run
    return state


def _by_status(response):
    grouped = {}
    for row in response.results:
        grouped.setdefault(row["status"], []).append(row["display_name"])
    return grouped


@pytest.mark.asyncio
async def test_capabilities_and_context_length_are_stored(sync):
    ollama = _mapping("llama")
    vllm = _mapping("vllm-model")

    response = await sync.run([ollama, vllm], {"llama": LIVE, "vllm-model": VLLM})

    assert (response.synced, response.failed) == (2, 0)
    assert ollama.capabilities == ["completion", "tools"]
    assert vllm.context_length == 32768
    sync.session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_an_unreachable_node_is_given_up_on(sync):
    dead = [_mapping(f"dead-{i}") for i in range(40)]
    live = [_mapping(f"live-{i}") for i in range(5)]
    node_of = {**{m.display_name: DEAD for m in dead}, **{m.display_name: LIVE for m in live}}

    response = await sync.run(dead + live, node_of)

    statuses = _by_status(response)
    assert sorted(statuses["synced"]) == sorted(m.display_name for m in live)
    assert len(statuses["skipped"]) + len(statuses["failed"]) == 40
    assert len(statuses["skipped"]) >= 20
    # The dead node was asked a handful of times, not once per model.
    assert sync.calls.count(DEAD) <= 16
    assert response.synced == 5
    assert response.skipped == len(statuses["skipped"])


@pytest.mark.asyncio
async def test_models_without_a_node_fall_back_to_the_default_url_and_share_its_fate(sync):
    orphans = [_mapping(f"orphan-{i}") for i in range(30)]

    response = await sync.run(orphans, {})  # default URL is the dead one

    assert response.synced == 0
    assert sync.calls.count(DEAD) <= 16
    assert response.skipped >= 14


@pytest.mark.asyncio
async def test_an_http_error_is_the_models_problem_not_the_nodes(sync):
    models = [_mapping(f"m-{i}") for i in range(20)]
    sync.retired = {f"m-{i}" for i in range(12)}  # more than the give-up threshold

    response = await sync.run(models, {m.display_name: LIVE for m in models})

    assert (response.synced, response.failed, response.skipped) == (8, 12, 0)
    assert sync.calls.count(LIVE) == 20  # every model was still asked


@pytest.mark.asyncio
async def test_a_failed_model_keeps_its_stored_capabilities(sync):
    kept = _mapping("m-0", capabilities=["vision"])
    sync.retired = {"m-0"}

    response = await sync.run([kept], {"m-0": LIVE})

    assert kept.capabilities == ["vision"]
    assert response.results[0]["capabilities"] == ["vision"]
    assert "retired" in response.results[0]["error"] or "410" in response.results[0]["error"]


@pytest.mark.asyncio
async def test_nodes_are_asked_concurrently_but_within_a_limit(sync):
    models = [_mapping(f"m-{i}") for i in range(40)]

    await sync.run(models, {m.display_name: LIVE for m in models})

    assert 1 < sync.max_in_flight <= 8

"""Every path that talks to a node uses the node's vault credential.

A node that points at a credential has no key on its own row. Routing, health
checks, model discovery and the provider-specific proxies must all take the
key from the credential — and one node whose credential cannot be used must
not take the other nodes down with it.
"""

import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.crypto import decrypt_secret, encrypt_secret
from app.models_db import Credential, NodeModel, OllamaNode
from app.node_credentials import persist_oauth_tokens
from app.node_manager import node_manager
from app.repositories.node_repository import NodeModelRepository, NodeRepository
from tests._sqlite_session import open_sqlite_session

ANTHROPIC_HEADERS = {"x-api-key": "sk-ant", "anthropic-version": "2023-06-01"}


@pytest.fixture
def session():
    return open_sqlite_session([Credential.__table__, OllamaNode.__table__, NodeModel.__table__])


async def _credential(session, slug, service_key, secret, is_active=True):
    row = Credential(
        name=slug, slug=slug, service_key=service_key,
        secret_encrypted=encrypt_secret(secret), is_active=is_active,
    )
    session.add(row)
    await session.commit()
    return row


async def _node(session, name, credential=None, models=(), **columns):
    fields = dict(
        name=name, base_url=f"https://{name}.example/v1", node_type="openai",
        health_status="healthy", is_active=True, priority=0, weight=100,
    )
    fields.update(columns)
    node = OllamaNode(credential_id=credential.id if credential else None, **fields)
    session.add(node)
    await session.commit()
    for model_name in models:
        session.add(NodeModel(node_id=node.id, model_name=model_name, is_available=True))
    await session.commit()
    return node


def _plain_node(**kw):
    base = dict(
        id=1, name="n1", base_url="https://n1.example/v1", service_key=None, credential_id=None,
        credential=None, api_key=None, aws_secret_key=None, aws_region=None,
        aws_session_token=None, oauth_tokens=None, project_id=None, headers=None,
        node_type="openai", priority=0, weight=100, health_status="healthy",
        scoped_models=False, is_active=True, bedrock_auth_mode=None, health_check_url=None,
        auto_cookie_refresh=False,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _vault(service_key, secret, is_active=True):
    return SimpleNamespace(
        id=5, slug="vault", name="Vault", service_key=service_key,
        secret_encrypted=encrypt_secret(secret), is_active=is_active,
    )


# --- routing ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_nodes_for_a_model_carry_the_credential_key(session):
    cred = await _credential(session, "team", "openai", {"api_key": "sk-cred"})
    await _node(session, "vaulted", cred, models=["gpt-x"])

    nodes = await NodeModelRepository(session).get_nodes_for_model("gpt-x")

    assert [n["api_key"] for n in nodes] == ["sk-cred"]


@pytest.mark.asyncio
async def test_node_with_an_unusable_credential_is_left_out_of_routing(session):
    disabled = await _credential(session, "off", "openai", {"api_key": "sk-off"}, is_active=False)
    await _node(session, "broken", disabled, models=["gpt-x"], priority=9)
    await _node(session, "plain", models=["gpt-x"], api_key="sk-plain")

    nodes = await NodeModelRepository(session).get_nodes_for_model("gpt-x")

    assert [n["node_name"] for n in nodes] == ["plain"]


@pytest.mark.asyncio
async def test_node_listing_reports_service_and_credential_without_the_secret(session):
    cred = await _credential(session, "team", "anthropic", {"api_key": "sk-ant"})
    await _node(session, "vaulted", cred, service_key="anthropic")

    rows = await NodeRepository(session).get_nodes_with_models()

    assert rows[0]["service_key"] == "anthropic"
    assert rows[0]["credential_id"] == cred.id
    assert rows[0]["api_key"] is None
    assert "sk-ant" not in repr(rows)


@pytest.fixture
def active_nodes(monkeypatch):
    """Replace the node table read by ``get_all_active_healthy_nodes``."""
    import app.database as database
    import app.repositories.node_repository as node_repo

    holder = {"nodes": []}

    class _Repo:
        def __init__(self, session):
            pass

        async def list_active(self):
            return holder["nodes"]

        async def get_by_id(self, node_id):
            return next((n for n in holder["nodes"] if n.id == node_id), None)

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(database, "async_session_maker", lambda: _Session())
    monkeypatch.setattr(node_repo, "NodeRepository", _Repo)
    return holder


@pytest.mark.asyncio
async def test_fallback_node_list_uses_credentials_and_skips_unusable_ones(active_nodes):
    broken = SimpleNamespace(id=9, slug="broken", service_key="openai",
                             secret_encrypted="not-a-token", is_active=True)
    active_nodes["nodes"] = [
        _plain_node(id=1, name="broken", credential_id=9, credential=broken),
        _plain_node(id=2, name="vaulted", credential_id=5,
                    credential=_vault("openai", {"api_key": "sk-cred"})),
        _plain_node(id=3, name="plain", api_key="sk-plain", node_type="ollama"),
    ]

    nodes = await node_manager.get_all_active_healthy_nodes()

    assert [(n["node_id"], n["api_key"]) for n in nodes] == [(2, "sk-cred"), (3, "sk-plain")]


@pytest.mark.asyncio
async def test_nodes_loaded_by_id_skip_only_the_unusable_one(active_nodes):
    from app.proxy import ollama_proxy

    disabled = _vault("openai", {"api_key": "k"}, is_active=False)
    active_nodes["nodes"] = [
        _plain_node(id=1, name="off", credential_id=5, credential=disabled),
        _plain_node(id=2, name="plain", api_key="sk-plain"),
    ]

    nodes = await ollama_proxy._fetch_nodes_by_ids([1, 2])

    assert [n["node_id"] for n in nodes] == [2]


def test_node_loaded_by_id_carries_the_credential_key_and_cookie_flag():
    from app.proxy import ollama_proxy

    node = _plain_node(credential_id=5, credential=_vault("openai", {"api_key": "sk-cred"}),
                       auto_cookie_refresh=True)

    routed = ollama_proxy._node_dict_from_orm(node)

    assert routed["api_key"] == "sk-cred"
    assert routed["auto_cookie_refresh"] is True


# --- shared cache -------------------------------------------------------------

class _FakeRedis:
    def __init__(self):
        self.store = {}

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value, expire=None):
        self.store[key] = value


@pytest.fixture
def redis(monkeypatch):
    import app.redis as redis_module

    fake = _FakeRedis()
    monkeypatch.setattr(redis_module, "redis_manager", fake)
    return fake


@pytest.mark.asyncio
async def test_node_list_is_cached_without_plaintext_keys(redis, monkeypatch):
    found = [{"node_id": 1, "base_url": "http://a", "api_key": "sk-secret", "headers": None}]
    lookup = AsyncMock(return_value=found)
    monkeypatch.setattr(NodeModelRepository, "get_nodes_for_model", lookup)

    first = await node_manager.get_nodes_for_model("gpt-x", session=object())
    second = await node_manager.get_nodes_for_model("gpt-x", session=object())

    assert first == found and second == found
    assert lookup.await_count == 1
    assert all("sk-secret" not in value for value in redis.store.values())


@pytest.mark.asyncio
async def test_unreadable_cache_entry_falls_back_to_the_database(redis, monkeypatch):
    from app.redis import CACHE_KEYS

    redis.store[CACHE_KEYS["MODEL_NODES"].format(model_name="gpt-x")] = (
        '[{"node_id": 1, "_sealed": "not-a-token"}]'
    )
    found = [{"node_id": 2, "base_url": "http://b", "api_key": "k"}]
    monkeypatch.setattr(NodeModelRepository, "get_nodes_for_model", AsyncMock(return_value=found))

    assert await node_manager.get_nodes_for_model("gpt-x", session=object()) == found


# --- health check and discovery -----------------------------------------------

@pytest.mark.asyncio
async def test_health_check_sends_the_credential_as_the_service_expects(monkeypatch):
    check = AsyncMock(return_value=(True, None, None))
    monkeypatch.setattr(node_manager, "health_check_node", check)
    node = _plain_node(credential_id=5, credential=_vault("anthropic", {"api_key": "sk-ant"}),
                       headers={"X-Team": "a"})

    healthy, error, to_store = await node_manager.health_check_node_row(node, timeout=3.0)

    assert (healthy, error, to_store) == (True, None, None)
    args, kwargs = check.await_args
    assert args == ("https://n1.example/v1", None)
    assert kwargs["headers"] == {"X-Team": "a", **ANTHROPIC_HEADERS}
    assert kwargs["timeout"] == 3.0


@pytest.mark.asyncio
async def test_health_check_passes_bedrock_credentials_from_the_vault(monkeypatch):
    check = AsyncMock(return_value=(True, None, None))
    monkeypatch.setattr(node_manager, "health_check_node", check)
    cred = _vault("bedrock", {"access_key_id": "AKIA", "secret_access_key": "shh",
                              "region": "eu-west-1"})
    node = _plain_node(node_type="bedrock", credential_id=5, credential=cred)

    await node_manager.health_check_node_row(node, timeout=12.0)

    args, kwargs = check.await_args
    assert args[1] == "AKIA"
    assert kwargs["aws_secret_key"] == "shh"
    assert kwargs["aws_region"] == "eu-west-1"


@pytest.mark.asyncio
async def test_refreshed_cookie_is_stored_without_the_injected_key(monkeypatch):
    returned = {"X-Team": "a", "Cookie": "waf=1", **ANTHROPIC_HEADERS}
    monkeypatch.setattr(node_manager, "health_check_node", AsyncMock(return_value=(True, None, returned)))
    node = _plain_node(credential_id=5, credential=_vault("anthropic", {"api_key": "sk-ant"}),
                       headers={"X-Team": "a"})

    _, _, to_store = await node_manager.health_check_node_row(node, timeout=3.0)

    assert to_store == {"X-Team": "a", "Cookie": "waf=1"}


@pytest.mark.asyncio
async def test_node_with_a_disabled_credential_is_unhealthy_without_being_called(monkeypatch):
    check = AsyncMock(return_value=(True, None, None))
    monkeypatch.setattr(node_manager, "health_check_node", check)
    node = _plain_node(credential_id=5,
                       credential=_vault("openai", {"api_key": "k"}, is_active=False))

    healthy, error, to_store = await node_manager.health_check_node_row(node, timeout=3.0)

    assert healthy is False
    assert "disabled" in error
    assert to_store is None
    check.assert_not_awaited()


@pytest.mark.asyncio
async def test_model_discovery_uses_the_credential_key(session, monkeypatch):
    cred = await _credential(session, "team", "openai", {"api_key": "sk-cred"})
    node = await _node(session, "vaulted", cred)
    discover = AsyncMock(return_value=(False, [], "unreachable", None))
    monkeypatch.setattr(node_manager, "discover_models_from_node", discover)

    result = await node_manager.sync_node_models(node.id, session)

    assert result["success"] is False
    args, _ = discover.await_args
    assert args == ("https://vaulted.example/v1", "sk-cred")


@pytest.mark.asyncio
async def test_model_discovery_reports_an_unusable_credential(session, monkeypatch):
    cred = await _credential(session, "off", "openai", {"api_key": "k"}, is_active=False)
    node = await _node(session, "vaulted", cred)
    discover = AsyncMock()
    monkeypatch.setattr(node_manager, "discover_models_from_node", discover)

    result = await node_manager.sync_node_models(node.id, session)

    assert result["success"] is False
    assert "disabled" in result["error"]
    discover.assert_not_awaited()


# --- provider-specific proxies ------------------------------------------------

async def _specialized(monkeypatch, node, node_type):
    from app.proxy import ollama_proxy

    monkeypatch.setattr(ollama_proxy, "_get_active_node_by_base_url", AsyncMock(return_value=node))
    return await ollama_proxy._try_specialized_node_proxy(
        node_type=node_type, base_url=node.base_url, data={"model": "m", "messages": []},
        stream=False, endpoint="/v1/chat/completions", model_name="m", username="u",
        node_headers=None,
    )


@pytest.mark.asyncio
async def test_bedrock_request_signs_with_the_vault_credentials(monkeypatch):
    import app.bedrock_proxy as bedrock_proxy

    sent = AsyncMock(return_value="ok")
    monkeypatch.setattr(bedrock_proxy, "proxy_bedrock_request", sent)
    cred = _vault("bedrock", {"access_key_id": "AKIA", "secret_access_key": "shh",
                              "region": "eu-west-1", "session_token": "tok"})
    node = _plain_node(node_type="bedrock", credential_id=5, credential=cred)

    assert await _specialized(monkeypatch, node, "bedrock") == "ok"
    kwargs = sent.await_args.kwargs
    assert (kwargs["access_key"], kwargs["secret_key"], kwargs["region"], kwargs["session_token"]) == (
        "AKIA", "shh", "eu-west-1", "tok",
    )


@pytest.mark.asyncio
async def test_antigravity_request_uses_the_vault_oauth_tokens(monkeypatch):
    import app.proxy as proxy

    sent = AsyncMock(return_value="ok")
    monkeypatch.setattr(proxy, "proxy_antigravity_request", sent)
    cred = _vault("antigravity", {"oauth_tokens": {"access_token": "ya29"}, "project_id": "proj"})
    node = _plain_node(node_type="antigravity", base_url="antigravity://a", credential_id=5,
                       credential=cred)

    assert await _specialized(monkeypatch, node, "antigravity") == "ok"
    kwargs = sent.await_args.kwargs
    assert kwargs["oauth_tokens"] == {"access_token": "ya29"}
    assert kwargs["project_id"] == "proj"


@pytest.mark.asyncio
async def test_cursor_request_uses_the_vault_key(monkeypatch):
    import app.cursor_proxy as cursor_proxy

    sent = AsyncMock(return_value="ok")
    monkeypatch.setattr(cursor_proxy, "proxy_cursor_request", sent)
    cred = _vault("cursor", {"api_key": "crsr_vault_key"})
    node = _plain_node(node_type="cursor", credential_id=5, credential=cred)

    assert await _specialized(monkeypatch, node, "cursor") == "ok"
    assert sent.await_args.kwargs["api_key"] == "crsr_vault_key"


@pytest.mark.asyncio
async def test_specialized_proxy_declines_a_node_whose_credential_is_unusable(monkeypatch):
    import app.bedrock_proxy as bedrock_proxy

    sent = AsyncMock(return_value="ok")
    monkeypatch.setattr(bedrock_proxy, "proxy_bedrock_request", sent)
    cred = _vault("bedrock", {"api_key": "k", "region": "eu-west-1"}, is_active=False)
    node = _plain_node(node_type="bedrock", credential_id=5, credential=cred)

    assert await _specialized(monkeypatch, node, "bedrock") is None
    sent.assert_not_awaited()


# --- OAuth tokens are written to wherever the node keeps them -----------------

@pytest.mark.asyncio
async def test_oauth_tokens_of_a_vaulted_node_go_into_the_credential(session):
    cred = await _credential(session, "google", "antigravity", {"oauth_tokens": {"access_token": "old"}})
    node = await _node(session, "ag", cred, node_type="antigravity")

    await persist_oauth_tokens(session, node, {"access_token": "new"}, project_id="proj",
                               email="someone@example.com")

    stored = decrypt_secret((await session.execute(
        Credential.__table__.select().where(Credential.id == cred.id)
    )).one().secret_encrypted)
    assert stored == {"oauth_tokens": {"access_token": "new"}, "project_id": "proj",
                      "email": "someone@example.com"}
    assert node.oauth_tokens is None


@pytest.mark.asyncio
async def test_oauth_tokens_of_a_plain_node_stay_on_the_node(session):
    node = await _node(session, "ag", node_type="antigravity")

    await persist_oauth_tokens(session, node, {"access_token": "new"}, project_id="proj")

    refreshed = await NodeRepository(session).get_by_id(node.id)
    assert refreshed.oauth_tokens == {"access_token": "new"}
    assert refreshed.project_id == "proj"


# --- nothing reads a node's secret columns behind the vault's back ------------

_DIRECT_SECRET_READ = re.compile(
    r"\b\w*node\w*\.(api_key|aws_secret_key|aws_session_token|oauth_tokens)\b"
    r"|getattr\(\s*\w*node\w*,\s*['\"](api_key|aws_secret_key|aws_session_token|oauth_tokens)['\"]"
)
# Files that legitimately touch the stored columns: the bridge itself, the
# masking of admin responses, the node admin API (it edits those columns) and
# the legacy write-back of refreshed Google tokens.
_MAY_READ_NODE_COLUMNS = {
    "node_credentials.py", "node_redaction.py", "admin_nodes.py", "google_auth.py",
}


def test_node_secret_columns_are_only_read_through_the_vault_bridge():
    app_dir = Path(__file__).resolve().parents[1] / "app"
    offenders = []
    for path in sorted(app_dir.rglob("*.py")):
        if path.name in _MAY_READ_NODE_COLUMNS:
            continue
        for number, line in enumerate(path.read_text().splitlines(), start=1):
            if _DIRECT_SECRET_READ.search(line):
                offenders.append(f"{path.relative_to(app_dir)}:{number}: {line.strip()}")

    assert offenders == [], (
        "A node that uses a vault credential has no secret on its own row; "
        "read secrets with app.node_credentials.resolve_node_secrets instead:\n" + "\n".join(offenders)
    )

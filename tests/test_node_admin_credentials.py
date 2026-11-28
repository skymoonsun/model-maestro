"""Attaching a vault credential and a catalog service to a node through the admin API."""

from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app import admin_nodes
from app.crypto import decrypt_secret, encrypt_secret
from app.models import OllamaNodeCreate, OllamaNodeUpdate
from app.models_db import AuditLog, Credential, NodeModel, OllamaNode
from app.node_credentials import resolve_node_secrets
from app.repositories.node_repository import NodeRepository
from tests._sqlite_session import open_sqlite_session, session_maker_for


@pytest.fixture
def session(monkeypatch):
    adapter = open_sqlite_session(
        [Credential.__table__, OllamaNode.__table__, NodeModel.__table__, AuditLog.__table__]
    )
    monkeypatch.setattr(admin_nodes, "async_session_maker", session_maker_for(adapter))
    monkeypatch.setattr(admin_nodes.node_manager, "invalidate_cache", AsyncMock())
    monkeypatch.setattr(admin_nodes.load_balancer, "invalidate_cache", AsyncMock())
    return adapter


async def _credential(session, slug, service_key, secret):
    row = Credential(name=slug, slug=slug, service_key=service_key,
                     secret_encrypted=encrypt_secret(secret))
    session.add(row)
    await session.commit()
    return row


async def _create(**fields):
    return await admin_nodes.create_node(OllamaNodeCreate(**fields), admin="admin")


async def _update(node_id, **fields):
    return await admin_nodes.update_node(node_id, OllamaNodeUpdate(**fields), admin="admin")


async def _stored(session, node_id):
    return await NodeRepository(session).get_by_id(node_id)


# --- create -------------------------------------------------------------------

@pytest.mark.asyncio
async def test_service_supplies_the_node_type_and_default_address(session):
    created = await _create(name="oa", service_key="openai")

    assert created.node_type == "openai"
    assert created.base_url == "https://api.openai.com/v1"
    assert created.service_key == "openai"


@pytest.mark.asyncio
async def test_address_given_on_the_node_wins_over_the_service_default(session):
    created = await _create(name="oa", service_key="openai", base_url="https://proxy.example/v1")

    assert created.base_url == "https://proxy.example/v1"


@pytest.mark.asyncio
async def test_unknown_service_is_rejected(session):
    with pytest.raises(HTTPException) as exc:
        await _create(name="x", service_key="no-such-service", base_url="http://x")

    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_node_without_any_address_is_rejected(session):
    with pytest.raises(HTTPException) as exc:
        await _create(name="x", node_type="openai")

    assert exc.value.status_code == 400
    assert "base_url" in exc.value.detail


@pytest.mark.asyncio
async def test_node_created_with_a_credential_uses_its_key(session):
    cred = await _credential(session, "team", "openai", {"api_key": "sk-cred"})

    created = await _create(name="oa", service_key="openai", credential_id=cred.id)

    assert created.credential_id == cred.id
    assert created.api_key_set is False
    assert resolve_node_secrets(await _stored(session, created.id)).api_key == "sk-cred"


@pytest.mark.asyncio
async def test_credential_that_does_not_exist_is_rejected(session):
    with pytest.raises(HTTPException) as exc:
        await _create(name="oa", service_key="openai", credential_id=999)

    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_credential_of_another_service_is_rejected(session):
    cred = await _credential(session, "ant", "anthropic", {"api_key": "sk-ant"})

    with pytest.raises(HTTPException) as exc:
        await _create(name="oa", service_key="openai", credential_id=cred.id)

    assert exc.value.status_code == 400
    assert "service" in exc.value.detail


@pytest.mark.asyncio
async def test_credential_must_fit_the_node_type_when_no_service_is_named(session):
    bedrock = await _credential(session, "aws", "bedrock", {"api_key": "k", "region": "eu-west-1"})

    with pytest.raises(HTTPException) as exc:
        await _create(name="x", node_type="openai", base_url="https://x/v1", credential_id=bedrock.id)

    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_key_typed_on_a_node_that_uses_a_credential_is_rejected(session):
    cred = await _credential(session, "team", "openai", {"api_key": "sk-cred"})

    with pytest.raises(HTTPException) as exc:
        await _create(name="oa", service_key="openai", credential_id=cred.id, api_key="sk-typed")

    assert exc.value.status_code == 400
    assert "credential" in exc.value.detail


@pytest.mark.asyncio
async def test_bedrock_node_takes_keys_and_region_from_its_credential(session):
    cred = await _credential(session, "aws", "bedrock", {
        "access_key_id": "AKIA", "secret_access_key": "shh", "region": "eu-west-1",
    })

    created = await _create(name="br", service_key="bedrock", credential_id=cred.id)

    assert created.node_type == "bedrock"
    assert created.base_url == "https://bedrock-runtime.eu-west-1.amazonaws.com"
    resolved = resolve_node_secrets(await _stored(session, created.id))
    assert (resolved.api_key, resolved.aws_secret_access_key, resolved.aws_region) == (
        "AKIA", "shh", "eu-west-1",
    )


@pytest.mark.asyncio
async def test_cursor_node_accepts_the_key_from_its_credential(session):
    cred = await _credential(session, "cur", "cursor", {"api_key": "crsr_vault_key"})

    created = await _create(name="cur", service_key="cursor", credential_id=cred.id)

    assert created.node_type == "cursor"
    assert created.base_url


@pytest.mark.asyncio
async def test_antigravity_node_needs_no_address(session):
    created = await _create(name="My Google", service_key="antigravity")

    assert created.node_type == "antigravity"
    assert created.base_url == "antigravity://my-google"


# --- update -------------------------------------------------------------------

@pytest.mark.asyncio
async def test_attaching_a_credential_switches_the_node_to_its_key(session):
    cred = await _credential(session, "team", "openai", {"api_key": "sk-cred"})
    created = await _create(name="oa", node_type="openai", base_url="https://x/v1", api_key="sk-old")

    updated = await _update(created.id, credential_id=cred.id)

    assert updated.credential_id == cred.id
    assert resolve_node_secrets(await _stored(session, created.id)).api_key == "sk-cred"


@pytest.mark.asyncio
async def test_zero_detaches_the_credential(session):
    cred = await _credential(session, "team", "openai", {"api_key": "sk-cred"})
    created = await _create(name="oa", service_key="openai", credential_id=cred.id)

    updated = await _update(created.id, credential_id=0)

    assert updated.credential_id is None
    assert resolve_node_secrets(await _stored(session, created.id)).api_key is None


@pytest.mark.asyncio
async def test_update_rejects_a_credential_of_another_service(session):
    cred = await _credential(session, "ant", "anthropic", {"api_key": "sk-ant"})
    created = await _create(name="oa", service_key="openai")

    with pytest.raises(HTTPException) as exc:
        await _update(created.id, credential_id=cred.id)

    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_update_rejects_a_credential_that_does_not_fit_the_node_type(session):
    bedrock = await _credential(session, "aws", "bedrock", {"api_key": "k", "region": "eu-west-1"})
    created = await _create(name="x", node_type="openai", base_url="https://x/v1")

    with pytest.raises(HTTPException) as exc:
        await _update(created.id, credential_id=bedrock.id)

    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_update_rejects_a_key_on_a_node_that_uses_a_credential(session):
    cred = await _credential(session, "team", "openai", {"api_key": "sk-cred"})
    created = await _create(name="oa", service_key="openai", credential_id=cred.id)

    with pytest.raises(HTTPException) as exc:
        await _update(created.id, api_key="sk-typed")

    assert exc.value.status_code == 400
    assert "credential" in exc.value.detail


@pytest.mark.asyncio
async def test_masked_key_on_a_credential_node_is_not_a_new_key(session):
    from app.node_redaction import MASKED_VALUE

    cred = await _credential(session, "team", "openai", {"api_key": "sk-cred"})
    created = await _create(name="oa", service_key="openai", credential_id=cred.id)

    updated = await _update(created.id, api_key=MASKED_VALUE, priority=5)

    assert updated.priority == 5


@pytest.mark.asyncio
async def test_bedrock_node_with_a_credential_can_be_edited_without_keys_on_the_node(session):
    cred = await _credential(session, "aws", "bedrock", {"api_key": "k", "region": "eu-west-1"})
    created = await _create(name="br", service_key="bedrock", credential_id=cred.id)

    updated = await _update(created.id, is_active=False)

    assert updated.is_active is False


@pytest.mark.asyncio
async def test_changing_the_service_changes_the_node_type(session):
    created = await _create(name="n", node_type="ollama", base_url="http://o:11434")

    updated = await _update(created.id, service_key="groq")

    assert updated.service_key == "groq"
    assert updated.node_type == "openai"


@pytest.mark.asyncio
async def test_changing_the_node_type_away_from_the_service_drops_the_service(session):
    created = await _create(name="oa", service_key="openai")

    updated = await _update(created.id, node_type="vllm")

    assert updated.node_type == "vllm"
    assert updated.service_key is None


@pytest.mark.asyncio
async def test_resending_the_same_node_type_keeps_the_service(session):
    created = await _create(name="oa", service_key="openai")

    updated = await _update(created.id, node_type="openai", priority=3)

    assert updated.service_key == "openai"


@pytest.mark.asyncio
async def test_empty_service_clears_it(session):
    created = await _create(name="oa", service_key="openai")

    updated = await _update(created.id, service_key="")

    assert updated.service_key is None
    assert updated.node_type == "openai"


# --- health check and OAuth on a node that uses a credential ------------------

@pytest.mark.asyncio
async def test_health_check_endpoint_uses_the_credential(session, monkeypatch):
    cred = await _credential(session, "team", "openai", {"api_key": "sk-cred"})
    created = await _create(name="oa", service_key="openai", credential_id=cred.id)
    check = AsyncMock(return_value=(True, None, None))
    monkeypatch.setattr(admin_nodes.node_manager, "health_check_node", check)

    result = await admin_nodes.check_node_health(created.id, admin="admin")

    assert result["health_status"] == "healthy"
    assert check.await_args.args == ("https://api.openai.com/v1", "sk-cred")


@pytest.mark.asyncio
async def test_manual_token_refresh_writes_into_the_credential(session, monkeypatch):
    import app.config as config
    import app.google_auth as google_auth
    from types import SimpleNamespace

    cred = await _credential(session, "google", "antigravity", {
        "oauth_tokens": {"access_token": "old", "refresh_token": "1//r", "expires_in": 3600},
    })
    created = await _create(name="ag", service_key="antigravity", credential_id=cred.id)
    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(
        google_client_id="cid", google_client_secret="secret", google_redirect_uri="http://cb",
    ))
    monkeypatch.setattr(google_auth.GoogleOAuthManager, "refresh_access_token", AsyncMock(
        return_value={"access_token": "new", "expires_in": 3599, "obtained_at": "2026-11-27T10:00:00+00:00"},
    ))

    result = await admin_nodes.google_refresh_token(created.id, admin="admin")

    assert result["success"] is True
    stored = decrypt_secret(cred.secret_encrypted)["oauth_tokens"]
    assert stored["access_token"] == "new"
    assert stored["refresh_token"] == "1//r"
    assert (await _stored(session, created.id)).oauth_tokens is None

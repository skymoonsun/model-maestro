"""The credential vault's admin API: secrets go in, never come back out."""

import json
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app import admin_credentials
from app.crypto import decrypt_secret
from app.models import CredentialCreate, CredentialUpdate
from app.models_db import AuditLog, Credential, OllamaNode
from tests._sqlite_session import open_sqlite_session, session_maker_for


@pytest.fixture
def session(monkeypatch):
    adapter = open_sqlite_session([Credential.__table__, OllamaNode.__table__, AuditLog.__table__])
    monkeypatch.setattr(admin_credentials, "async_session_maker", session_maker_for(adapter))
    return adapter


@pytest.fixture
def caches(monkeypatch):
    """The routing caches that must be dropped when a credential changes."""
    node_cache = AsyncMock()
    lb_cache = AsyncMock()
    monkeypatch.setattr(admin_credentials.node_manager, "invalidate_cache", node_cache)
    monkeypatch.setattr(admin_credentials.load_balancer, "invalidate_cache", lb_cache)
    return node_cache, lb_cache


async def _create(**overrides):
    fields = dict(name="Team OpenAI", slug="team-openai", service_key="openai",
                  secret={"api_key": "sk-secret-abc"})
    fields.update(overrides)
    return await admin_credentials.create_credential(CredentialCreate(**fields), admin="admin")


async def _patch(credential_id, **fields):
    return await admin_credentials.update_credential(
        credential_id, CredentialUpdate(**fields), admin="admin"
    )


async def _row(session, credential_id):
    return (await session.execute(
        select(Credential).where(Credential.id == credential_id)
    )).scalar_one()


async def _attach_node(session, credential_id, name="n1", is_active=True):
    node = OllamaNode(name=name, base_url=f"https://{name}.example/v1", node_type="openai",
                      credential_id=credential_id, is_active=is_active)
    session.add(node)
    await session.commit()
    return node


# --- create -------------------------------------------------------------------

@pytest.mark.asyncio
async def test_created_credential_never_shows_its_secret(session, caches):
    created = await _create()

    assert "sk-secret-abc" not in created.model_dump_json()
    assert created.has_secret_fields == {"api_key": True}
    assert created.node_count == 0
    assert created.is_active is True


@pytest.mark.asyncio
async def test_secret_is_stored_encrypted(session, caches):
    created = await _create()

    stored = (await _row(session, created.id)).secret_encrypted
    assert "sk-secret-abc" not in stored
    assert decrypt_secret(stored) == {"api_key": "sk-secret-abc"}


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides, status", [
    ({"slug": "Bad Slug"}, 400),
    ({"service_key": "no-such-service"}, 400),
    ({"secret": {}}, 400),
    ({"secret": {"api_key": "k", "region": "eu-west-1"}}, 400),
], ids=["bad-slug", "unknown-service", "missing-secret", "unknown-field"])
async def test_invalid_credential_is_rejected(session, caches, overrides, status):
    with pytest.raises(HTTPException) as exc:
        await _create(**overrides)

    assert exc.value.status_code == status


@pytest.mark.asyncio
async def test_slug_must_be_unique(session, caches):
    await _create()

    with pytest.raises(HTTPException) as exc:
        await _create(name="Other")

    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_empty_secret_fields_are_not_stored(session, caches):
    created = await _create(slug="aws", service_key="bedrock", secret={
        "api_key": "bedrock-key", "region": "eu-west-1", "access_key_id": "", "session_token": "",
    })

    assert decrypt_secret((await _row(session, created.id)).secret_encrypted) == {
        "api_key": "bedrock-key", "region": "eu-west-1",
    }


# --- read ---------------------------------------------------------------------

@pytest.mark.asyncio
async def test_list_can_be_narrowed_to_one_service(session, caches):
    await _create()
    await _create(name="Ant", slug="ant", service_key="anthropic", secret={"api_key": "sk-ant"})

    everything = await admin_credentials.list_credentials(service_key=None, admin="admin")
    only_anthropic = await admin_credentials.list_credentials(service_key="anthropic", admin="admin")

    assert sorted(c.slug for c in everything) == ["ant", "team-openai"]
    assert [c.slug for c in only_anthropic] == ["ant"]
    assert "sk-" not in json.dumps([c.model_dump() for c in everything])


@pytest.mark.asyncio
async def test_missing_credential_is_404(session, caches):
    with pytest.raises(HTTPException) as exc:
        await admin_credentials.get_credential(999, admin="admin")

    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_response_counts_the_nodes_that_use_it(session, caches):
    created = await _create()
    await _attach_node(session, created.id)

    assert (await admin_credentials.get_credential(created.id, admin="admin")).node_count == 1


@pytest.mark.asyncio
async def test_oauth_credential_reports_what_the_sign_in_stored(session, caches):
    from app.crypto import encrypt_secret

    created = await _create(name="Google", slug="google", service_key="antigravity", secret={})
    row = await _row(session, created.id)
    row.secret_encrypted = encrypt_secret({"oauth_tokens": {"access_token": "a"}, "email": "x@example.com"})
    await session.commit()

    shown = await admin_credentials.get_credential(created.id, admin="admin")

    assert shown.has_secret_fields == {"oauth_tokens": True, "email": True}
    assert "x@example.com" not in shown.model_dump_json()


@pytest.mark.asyncio
async def test_credential_written_with_another_key_is_reported_unreadable(session, caches):
    created = await _create()
    row = await _row(session, created.id)
    row.secret_encrypted = "not-a-token"
    await session.commit()

    shown = await admin_credentials.get_credential(created.id, admin="admin")

    assert shown.readable is False
    assert shown.has_secret_fields == {"api_key": False}


# --- update -------------------------------------------------------------------

@pytest.mark.asyncio
async def test_editing_the_description_keeps_the_secret(session, caches):
    created = await _create()

    updated = await _patch(created.id, description="rotated quarterly")

    assert updated.description == "rotated quarterly"
    assert decrypt_secret((await _row(session, created.id)).secret_encrypted) == {"api_key": "sk-secret-abc"}
    caches[0].assert_not_awaited()


@pytest.mark.asyncio
async def test_secret_patch_changes_only_the_given_fields(session, caches):
    created = await _create(slug="aws", service_key="bedrock", secret={
        "access_key_id": "AKIA", "secret_access_key": "shh", "region": "us-east-1",
    })

    await _patch(created.id, secret={"region": "eu-west-1"})

    assert decrypt_secret((await _row(session, created.id)).secret_encrypted) == {
        "access_key_id": "AKIA", "secret_access_key": "shh", "region": "eu-west-1",
    }


@pytest.mark.asyncio
async def test_empty_value_removes_a_field_so_bedrock_can_switch_auth_mode(session, caches):
    created = await _create(slug="aws", service_key="bedrock", secret={
        "access_key_id": "AKIA", "secret_access_key": "shh", "region": "us-east-1",
    })

    await _patch(created.id, secret={"api_key": "bedrock-key", "access_key_id": "", "secret_access_key": ""})

    assert decrypt_secret((await _row(session, created.id)).secret_encrypted) == {
        "api_key": "bedrock-key", "region": "us-east-1",
    }


@pytest.mark.asyncio
async def test_secret_patch_that_breaks_the_schema_is_rejected(session, caches):
    created = await _create()

    with pytest.raises(HTTPException) as exc:
        await _patch(created.id, secret={"api_key": ""})

    assert exc.value.status_code == 400
    assert decrypt_secret((await _row(session, created.id)).secret_encrypted) == {"api_key": "sk-secret-abc"}


@pytest.mark.asyncio
async def test_new_secret_drops_the_routing_caches_and_rechecks_its_nodes(session, caches, monkeypatch):
    created = await _create()
    node = await _attach_node(session, created.id)
    await _attach_node(session, created.id, name="idle", is_active=False)
    check = AsyncMock(return_value={"node_name": "n1", "health_status": "healthy", "error": None})
    monkeypatch.setattr(admin_credentials, "_check_node_health", check)

    updated = await _patch(created.id, secret={"api_key": "sk-new"})

    caches[0].assert_awaited_once()
    caches[1].assert_awaited_once()
    check.assert_awaited_once_with(node.id, "admin")
    assert [(h.node_id, h.health_status) for h in updated.node_health] == [(node.id, "healthy")]
    assert "sk-new" not in updated.model_dump_json()


@pytest.mark.asyncio
async def test_failing_recheck_is_reported_not_raised(session, caches, monkeypatch):
    created = await _create()
    node = await _attach_node(session, created.id)
    monkeypatch.setattr(admin_credentials, "_check_node_health",
                        AsyncMock(side_effect=RuntimeError("node unreachable")))

    updated = await _patch(created.id, secret={"api_key": "sk-new"})

    assert [(h.node_id, h.health_status) for h in updated.node_health] == [(node.id, "unknown")]


@pytest.mark.asyncio
async def test_disabling_a_credential_drops_the_routing_caches(session, caches):
    created = await _create()

    updated = await _patch(created.id, is_active=False)

    assert updated.is_active is False
    caches[0].assert_awaited_once()
    caches[1].assert_awaited_once()


@pytest.mark.asyncio
async def test_unreadable_credential_can_be_given_a_new_secret(session, caches):
    created = await _create()
    row = await _row(session, created.id)
    row.secret_encrypted = "not-a-token"
    await session.commit()

    updated = await _patch(created.id, secret={"api_key": "sk-reentered"})

    assert updated.readable is True
    assert decrypt_secret((await _row(session, created.id)).secret_encrypted) == {"api_key": "sk-reentered"}


# --- delete -------------------------------------------------------------------

@pytest.mark.asyncio
async def test_unused_credential_can_be_deleted(session, caches):
    created = await _create()

    await admin_credentials.delete_credential(created.id, admin="admin")

    with pytest.raises(HTTPException) as exc:
        await admin_credentials.get_credential(created.id, admin="admin")
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_credential_in_use_cannot_be_deleted(session, caches):
    created = await _create()
    await _attach_node(session, created.id)

    with pytest.raises(HTTPException) as exc:
        await admin_credentials.delete_credential(created.id, admin="admin")

    assert exc.value.status_code == 409


# --- audit --------------------------------------------------------------------

@pytest.mark.asyncio
async def test_changes_are_audited_without_secret_values(session, caches):
    created = await _create()
    await _patch(created.id, secret={"api_key": "sk-rotated"}, description="rotated")
    await admin_credentials.delete_credential(created.id, admin="admin")

    logs = (await session.execute(select(AuditLog).order_by(AuditLog.id))).scalars().all()

    assert [log.action for log in logs] == [
        "create_credential", "update_credential", "delete_credential",
    ]
    assert all(log.entity_type == "credential" for log in logs)
    assert logs[1].details["secret_fields_changed"] == ["api_key"]
    written = json.dumps([log.details for log in logs])
    assert "sk-secret-abc" not in written and "sk-rotated" not in written


# --- catalog ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_catalog_lists_services_with_their_credential_fields():
    services = await admin_credentials.list_ai_services(admin="admin")

    openai = next(s for s in services if s["key"] == "openai")
    assert openai["node_type"] == "openai"
    assert openai["default_base_url"] == "https://api.openai.com/v1"
    assert openai["credential_fields"] == [
        {"name": "api_key", "label": "API Key", "type": "password", "required": True},
    ]


# --- wiring -------------------------------------------------------------------

def test_vault_endpoints_are_served_and_require_the_admin_token():
    from fastapi.testclient import TestClient

    from app.main import app

    client = TestClient(app)

    assert client.get("/admin/credentials").status_code in (401, 403)
    assert client.get("/admin/credentials/services").status_code in (401, 403)
    assert client.post("/admin/credentials", json={}).status_code in (401, 403)

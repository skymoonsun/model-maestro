"""Node credentials stay out of admin API responses and audit logs.

Bug: every node endpoint returned ``api_key``, the AWS secret key / session
token, the OAuth access and refresh tokens and all custom header values in
clear text, and ``update_node`` wrote the same values into ``audit_logs``.

Responses now carry a fixed mask where a secret is stored, plus ``*_set``
flags. A client that sends the mask back (an edit form saved without touching
the field) leaves the stored secret unchanged.
"""

import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models import (
    NodePriorityBatchRequest,
    NodePriorityItem,
    OAuthTokens,
    OllamaNodeCreate,
    OllamaNodeDetailResponse,
    OllamaNodeResponse,
    OllamaNodeUpdate,
)
from app.node_redaction import (
    MASKED_VALUE,
    is_sensitive_header,
    mask_headers,
    mask_oauth_tokens,
    public_node_fields,
    redact_node_changes,
    restore_masked_headers,
    restore_masked_oauth_tokens,
    unmask_secret,
)

SECRETS = (
    "sk-live-123", "AWS-SECRET-xyz", "STS-session-abc", "ya29.access", "1//refresh",
    "Bearer hdr-secret", "waf=cookie",
)

OAUTH = {
    "access_token": "ya29.access",
    "refresh_token": "1//refresh",
    "expires_in": 3600,
    "token_type": "Bearer",
    "scope": "openid email",
    "obtained_at": "2026-11-20T10:00:00+00:00",
}


def _node(**overrides):
    base = dict(
        id=3,
        name="claude-direct",
        base_url="https://api.example.com/v1",
        api_key="sk-live-123",
        aws_secret_key="AWS-SECRET-xyz",
        aws_session_token="STS-session-abc",
        oauth_tokens=dict(OAUTH),
        headers={"Authorization": "Bearer hdr-secret", "Cookie": "waf=cookie", "X-Team": "core"},
        priority=1,
        weight=100,
        is_active=True,
        node_type="vllm",
        warmup_enabled=True,
        auto_sync_enabled=True,
        code="cd",
        health_status="healthy",
        last_health_check=datetime(2026, 11, 20, tzinfo=timezone.utc),
        created_at=None,
        updated_at=None,
        project_id="proj-1",
        aws_region="eu-west-1",
        bedrock_auth_mode=None,
        scoped_models=None,
        auto_cookie_refresh=True,
        service_key=None,
        credential_id=None,
        credential=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _assert_no_secrets(payload):
    dumped = json.dumps(payload, default=str, ensure_ascii=False)
    for secret in SECRETS:
        assert secret not in dumped, secret


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------

def test_public_node_fields_masks_secrets_and_reports_flags():
    fields = public_node_fields(_node())

    _assert_no_secrets(fields)
    assert fields["api_key"] == MASKED_VALUE
    assert fields["aws_secret_key"] == MASKED_VALUE
    assert fields["aws_session_token"] == MASKED_VALUE
    assert fields["api_key_set"] is True
    assert fields["aws_secret_key_set"] is True
    assert fields["aws_session_token_set"] is True
    assert fields["oauth_tokens_set"] is True
    assert fields["headers"] == {"Authorization": MASKED_VALUE, "Cookie": MASKED_VALUE, "X-Team": "core"}
    # Non-secret OAuth metadata the UI shows survives; the tokens do not.
    assert fields["oauth_tokens"] == {
        **OAUTH, "access_token": MASKED_VALUE, "refresh_token": MASKED_VALUE,
    }
    assert fields["scoped_models"] is False
    assert fields["last_health_check"] == "2026-11-20T00:00:00+00:00"
    assert fields["name"] == "claude-direct"


def test_public_node_fields_for_a_node_without_secrets():
    fields = public_node_fields(_node(
        api_key=None, aws_secret_key=None, aws_session_token=None, oauth_tokens=None, headers=None,
    ))

    assert fields["api_key"] is None
    assert fields["aws_secret_key"] is None
    assert fields["aws_session_token"] is None
    assert fields["oauth_tokens"] is None
    assert fields["headers"] is None
    assert fields["api_key_set"] is False
    assert fields["aws_secret_key_set"] is False
    assert fields["aws_session_token_set"] is False
    assert fields["oauth_tokens_set"] is False


@pytest.mark.parametrize("model", [OllamaNodeResponse, OllamaNodeDetailResponse])
def test_response_models_accept_the_public_fields(model):
    body = model(**public_node_fields(_node())).model_dump()

    _assert_no_secrets(body)
    assert body["api_key_set"] is True
    assert body["aws_secret_key_set"] is True
    assert body["aws_session_token_set"] is True
    assert body["oauth_tokens_set"] is True


@pytest.mark.parametrize("name", [
    "Authorization", "x-api-key", "XI-API-KEY", "Cookie", "X-Auth-Token", "x-client-secret",
])
def test_sensitive_headers(name):
    assert is_sensitive_header(name)


@pytest.mark.parametrize("name", ["X-Team", "anthropic-version", "Content-Type", "User-Agent"])
def test_non_sensitive_headers(name):
    assert not is_sensitive_header(name)


def test_mask_headers_keeps_empty_values_and_none():
    assert mask_headers(None) is None
    assert mask_headers({"Authorization": ""}) == {"Authorization": ""}


def test_restore_masked_headers_round_trip():
    existing = {"Authorization": "Bearer hdr-secret", "Cookie": "waf=cookie", "X-Team": "core"}
    incoming = {"authorization": MASKED_VALUE, "Cookie": "waf=new", "X-Team": "ops", "X-Ghost": MASKED_VALUE}

    assert restore_masked_headers(incoming, existing) == {
        "authorization": "Bearer hdr-secret",
        "Cookie": "waf=new",
        "X-Team": "ops",
    }
    assert restore_masked_headers(mask_headers(existing), existing) == existing
    assert restore_masked_headers(None, existing) is None
    assert restore_masked_headers({}, existing) == {}


def test_unmask_secret():
    assert unmask_secret(MASKED_VALUE) is None
    assert unmask_secret("sk-new") == "sk-new"
    assert unmask_secret(None) is None


def test_oauth_tokens_mask_and_restore_round_trip():
    masked = mask_oauth_tokens(OAUTH)

    assert masked["access_token"] == MASKED_VALUE
    assert masked["refresh_token"] == MASKED_VALUE
    assert masked["obtained_at"] == OAUTH["obtained_at"]
    assert OAUTH["access_token"] == "ya29.access"  # input untouched
    assert mask_oauth_tokens(None) is None
    assert restore_masked_oauth_tokens(masked, OAUTH) == OAUTH
    # A genuinely new token replaces the stored one; the masked one is kept.
    rotated = {**masked, "access_token": "ya29.new"}
    assert restore_masked_oauth_tokens(rotated, OAUTH) == {**OAUTH, "access_token": "ya29.new"}


def test_redact_node_changes_masks_secrets_without_mutating_input():
    changes = {
        "priority": 5,
        "api_key": "sk-live-123",
        "aws_secret_key": None,
        "oauth_tokens": {"access_token": "ya29.access"},
        "headers": {"Authorization": "Bearer hdr-secret", "X-Team": "core"},
    }

    redacted = redact_node_changes(changes)

    _assert_no_secrets(redacted)
    assert redacted["priority"] == 5
    assert redacted["api_key"] == MASKED_VALUE
    assert redacted["aws_secret_key"] is None
    assert redacted["oauth_tokens"] == MASKED_VALUE
    assert redacted["headers"] == {"Authorization": MASKED_VALUE, "X-Team": "core"}
    assert changes["api_key"] == "sk-live-123"


# --------------------------------------------------------------------------
# Endpoints
# --------------------------------------------------------------------------

class _ACM:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *exc):
        return False


class _Admin:
    """app.admin_nodes with its database and cache collaborators replaced."""

    def __init__(self, repo, model_repo=None):
        import app.admin_nodes as mod

        self.mod = mod
        self.repo = repo
        self.audit = MagicMock()
        self.audit.create = AsyncMock()
        session = MagicMock()
        session.commit = AsyncMock()
        session.refresh = AsyncMock()
        self._patches = [
            patch.object(mod, "async_session_maker", MagicMock(return_value=_ACM(session))),
            patch.object(mod, "NodeRepository", MagicMock(return_value=repo)),
            patch.object(mod, "NodeModelRepository", MagicMock(return_value=model_repo or MagicMock())),
            patch.object(mod, "AuditLogRepository", MagicMock(return_value=self.audit)),
            patch.object(mod.node_manager, "invalidate_cache", AsyncMock()),
            patch.object(mod.load_balancer, "invalidate_cache", AsyncMock()),
        ]

    def __enter__(self):
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()
        return False


def _repo(existing=None, updated=None):
    repo = MagicMock()
    repo.get_by_id = AsyncMock(return_value=existing)
    repo.get_by_name = AsyncMock(return_value=None)
    repo.get_by_code = AsyncMock(return_value=None)
    repo.update = AsyncMock(return_value=updated if updated is not None else existing)
    return repo


async def _run_update(existing, updated, payload):
    with _Admin(_repo(existing, updated)) as admin:
        response = await admin.mod.update_node(existing.id, payload, admin="admin")
    return response, admin.repo, admin.audit


@pytest.mark.asyncio
async def test_update_node_restores_masked_headers_and_redacts_audit():
    existing = _node()
    updated = _node(api_key="sk-rotated-999")
    payload = OllamaNodeUpdate(
        api_key="sk-rotated-999",
        priority=7,
        headers={"Authorization": MASKED_VALUE, "Cookie": MASKED_VALUE, "X-Team": "ops"},
    )

    response, repo, audit = await _run_update(existing, updated, payload)

    written = repo.update.await_args.kwargs
    assert written["api_key"] == "sk-rotated-999"
    assert written["headers"] == {"Authorization": "Bearer hdr-secret", "Cookie": "waf=cookie", "X-Team": "ops"}

    details = audit.create.await_args.kwargs["details"]
    assert details["api_key"] == MASKED_VALUE
    assert details["priority"] == 7
    assert details["headers"] == {"Authorization": MASKED_VALUE, "Cookie": MASKED_VALUE, "X-Team": "ops"}
    assert "sk-rotated-999" not in json.dumps(details, ensure_ascii=False)
    _assert_no_secrets(details)

    body = response.model_dump()
    assert "sk-rotated-999" not in json.dumps(body, default=str, ensure_ascii=False)
    _assert_no_secrets(body)


@pytest.mark.asyncio
async def test_update_node_ignores_masked_secret_values():
    existing = _node()
    payload = OllamaNodeUpdate(
        api_key=MASKED_VALUE,
        aws_secret_key=MASKED_VALUE,
        aws_session_token=MASKED_VALUE,
        oauth_tokens=OAuthTokens(**mask_oauth_tokens(OAUTH)),
        weight=50,
    )

    _response, repo, _audit = await _run_update(existing, existing, payload)

    written = repo.update.await_args.kwargs
    assert "api_key" not in written
    assert "aws_secret_key" not in written
    assert "aws_session_token" not in written
    assert written["oauth_tokens"] == OAUTH
    assert written["weight"] == 50


@pytest.mark.asyncio
async def test_create_node_response_is_secret_free_and_ignores_a_masked_key():
    created = _node()
    repo = _repo()
    repo.create = AsyncMock(return_value=created)

    with _Admin(repo) as admin:
        response = await admin.mod.create_node(
            OllamaNodeCreate(name="n1", base_url="http://node:11434", api_key=MASKED_VALUE),
            admin="admin",
        )

    assert repo.create.await_args.kwargs["api_key"] is None
    _assert_no_secrets(response.model_dump())


@pytest.mark.asyncio
async def test_get_node_is_secret_free():
    model_repo = MagicMock()
    model_repo.get_models_for_node = AsyncMock(return_value=[
        SimpleNamespace(model_name="m", model_size=1, model_family=None, is_available=True),
    ])

    with _Admin(_repo(_node()), model_repo) as admin:
        response = await admin.mod.get_node(3, admin="admin")

    body = response.model_dump()
    _assert_no_secrets(body)
    assert body["api_key_set"] is True
    assert body["model_count"] == 1


@pytest.mark.asyncio
async def test_list_nodes_is_secret_free():
    repo = _repo()
    repo.get_nodes_with_models = AsyncMock(return_value=[{
        "id": 3, "name": "claude-direct", "base_url": "https://api.example.com/v1",
        "api_key": "sk-live-123", "api_key_set": True, "is_active": True,
        "headers": {"Authorization": "Bearer hdr-secret", "X-Team": "core"},
        "oauth_tokens": dict(OAUTH),
        "aws_secret_key": "AWS-SECRET-xyz", "aws_session_token": "STS-session-abc",
        "model_count": 0, "models": [],
    }])

    with _Admin(repo) as admin:
        rows = await admin.mod.list_nodes(active_only=False, admin="admin")

    _assert_no_secrets(rows)
    assert rows[0]["api_key"] == MASKED_VALUE
    assert rows[0]["api_key_set"] is True
    assert rows[0]["aws_secret_key_set"] is True
    assert rows[0]["oauth_tokens_set"] is True
    assert rows[0]["headers"] == {"Authorization": MASKED_VALUE, "X-Team": "core"}
    OllamaNodeDetailResponse(**rows[0])  # still a valid response body


@pytest.mark.asyncio
async def test_batch_priority_response_is_secret_free():
    with _Admin(_repo(_node())) as admin:
        response = await admin.mod.update_node_priorities(
            NodePriorityBatchRequest(priorities=[NodePriorityItem(node_id=3, priority=9)]),
            admin="admin",
        )

    _assert_no_secrets(response.model_dump())


# --------------------------------------------------------------------------
# Historical audit rows
# --------------------------------------------------------------------------

def _load_migration():
    versions = Path(__file__).resolve().parents[1] / "alembic" / "versions"
    path = versions / "e9a1c5d7b3f2_redact_node_secrets_in_audit_logs.py"
    spec = importlib.util.spec_from_file_location("redact_audit_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_redacts_legacy_audit_details():
    migration = _load_migration()
    details = {
        "priority": 2,
        "api_key": "sk-live-123",
        "aws_session_token": "STS-session-abc",
        "headers": {"Cookie": "waf=cookie", "X-Team": "core"},
    }

    redacted, changed = migration.redact_details(details)

    assert changed is True
    assert redacted == {
        "priority": 2,
        "api_key": MASKED_VALUE,
        "aws_session_token": MASKED_VALUE,
        "headers": {"Cookie": MASKED_VALUE, "X-Team": "core"},
    }
    assert migration.redact_details(redacted) == (redacted, False)
    assert migration.redact_details({"name": "n1"}) == ({"name": "n1"}, False)
    assert migration.redact_details(None) == (None, False)


def test_migration_extends_the_current_head():
    assert _load_migration().down_revision == "d4e5f6a7b8c9"


def test_public_fields_name_the_service_and_credential_of_a_node():
    from app.node_redaction import public_node_fields

    fields = public_node_fields(_node(service_key="anthropic", credential_id=7, api_key=None))

    assert fields["service_key"] == "anthropic"
    assert fields["credential_id"] == 7
    assert fields["api_key_set"] is False

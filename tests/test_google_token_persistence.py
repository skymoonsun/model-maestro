"""A refreshed Antigravity (Google OAuth) token is written back to its node.

Bug: ``ensure_fresh_token`` refreshed an expired access token, updated the
dict it was handed and left persisting "to the caller" — and no proxy,
health-check or discovery caller did. The stored token stayed expired
forever, so every single request paid for a new refresh round-trip to Google
and the admin UI showed the node as disconnected.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import google_auth

EXPIRED = {
    "access_token": "ya29.old",
    "refresh_token": "1//refresh-a",
    "expires_in": 3600,
    "obtained_at": "2026-01-01T00:00:00+00:00",
}
REFRESHED = {
    "access_token": "ya29.new",
    "expires_in": 3599,
    "obtained_at": "2026-11-27T10:00:00+00:00",
    "scope": "openid email",
}


@pytest.fixture
def google(monkeypatch):
    """Google's token endpoint, replaced: records the refresh tokens it was asked to refresh."""
    refresh = AsyncMock(return_value=dict(REFRESHED))
    monkeypatch.setattr(google_auth.GoogleOAuthManager, "refresh_access_token", refresh)
    monkeypatch.setattr(
        google_auth, "get_google_oauth_manager",
        lambda: SimpleNamespace(client_id="cid", client_secret="csecret"),
    )
    return refresh


class _Session:
    def __init__(self, nodes):
        self._nodes = nodes
        self.commit = AsyncMock()

    async def execute(self, statement):
        result = MagicMock()
        result.scalars.return_value.all.return_value = self._nodes
        return result

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _use_session(monkeypatch, session):
    import app.database as database

    monkeypatch.setattr(database, "async_session_maker", lambda: session)


@pytest.mark.asyncio
async def test_refreshed_token_is_persisted_after_refresh(google, monkeypatch):
    persisted = AsyncMock()
    monkeypatch.setattr(google_auth, "_persist_refreshed_tokens", persisted, raising=False)
    tokens = dict(EXPIRED)

    access_token = await google_auth.ensure_fresh_token(tokens)

    assert access_token == "ya29.new"
    google.assert_awaited_once_with("1//refresh-a")
    persisted.assert_awaited_once_with("1//refresh-a", tokens)
    assert tokens["access_token"] == "ya29.new"
    assert tokens["refresh_token"] == "1//refresh-a"


@pytest.mark.asyncio
async def test_valid_token_is_neither_refreshed_nor_persisted(google, monkeypatch):
    persisted = AsyncMock()
    monkeypatch.setattr(google_auth, "_persist_refreshed_tokens", persisted, raising=False)
    monkeypatch.setattr(google_auth, "is_token_expired", lambda tokens: False)

    assert await google_auth.ensure_fresh_token(dict(EXPIRED)) == "ya29.old"

    google.assert_not_awaited()
    persisted.assert_not_awaited()


@pytest.mark.asyncio
async def test_tokens_are_written_to_the_node_that_owns_the_refresh_token(monkeypatch):
    owner = SimpleNamespace(id=1, oauth_tokens=dict(EXPIRED))
    other = SimpleNamespace(id=2, oauth_tokens={**EXPIRED, "refresh_token": "1//refresh-b"})
    no_oauth = SimpleNamespace(id=3, oauth_tokens=None)
    session = _Session([no_oauth, other, owner])
    _use_session(monkeypatch, session)
    updated = {**EXPIRED, **REFRESHED}

    await google_auth._persist_refreshed_tokens("1//refresh-a", updated)

    assert owner.oauth_tokens == updated
    assert owner.oauth_tokens is not updated  # a copy, not the caller's live dict
    assert other.oauth_tokens["access_token"] == "ya29.old"
    assert no_oauth.oauth_tokens is None
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_matching_node_writes_nothing(monkeypatch):
    other = SimpleNamespace(id=2, oauth_tokens={**EXPIRED, "refresh_token": "1//refresh-b"})
    session = _Session([other])
    _use_session(monkeypatch, session)

    await google_auth._persist_refreshed_tokens("1//refresh-a", {**EXPIRED, **REFRESHED})

    assert other.oauth_tokens["access_token"] == "ya29.old"
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_database_failure_does_not_fail_the_request(google, monkeypatch):
    import app.database as database

    def broken_session_maker():
        raise RuntimeError("database is down")

    monkeypatch.setattr(database, "async_session_maker", broken_session_maker)

    assert await google_auth.ensure_fresh_token(dict(EXPIRED)) == "ya29.new"


@pytest.mark.asyncio
async def test_refresh_falls_back_to_the_configured_client_credentials(google, monkeypatch):
    # The global OAuth manager only exists in the process that ran app startup;
    # background tasks and workers must still be able to refresh.
    import app.config as config

    monkeypatch.setattr(google_auth, "get_google_oauth_manager", lambda: None)
    monkeypatch.setattr(google_auth, "_persist_refreshed_tokens", AsyncMock(), raising=False)
    monkeypatch.setattr(
        config, "get_settings",
        lambda: SimpleNamespace(google_client_id="cid", google_client_secret="csecret"),
    )

    assert await google_auth.ensure_fresh_token(dict(EXPIRED)) == "ya29.new"

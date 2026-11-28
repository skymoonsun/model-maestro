"""An Antigravity node is healthy only if the API it serves traffic through answers.

All of an Antigravity node's traffic goes to Google's ``v1internal`` API.

Bug: its health check asked ``oauth2/v2/userinfo`` instead. That endpoint
accepts a different audience / scope, so a token could look valid there while
``v1internal`` rejected it: the node showed "healthy" in the admin UI while
every request and model discovery failed, and the admin could not see why.
"""

from unittest.mock import AsyncMock

import httpx
import pytest

from app import google_proxy
from app.node_manager import node_manager

TOKENS = {"access_token": "ya29.token", "refresh_token": "1//r", "expires_in": 3600,
          "obtained_at": "2026-11-27T10:00:00+00:00"}


@pytest.fixture
def google(monkeypatch):
    """Google, replaced: userinfo always accepts the token; v1internal answers as configured."""
    v1internal = AsyncMock(return_value=(200, {}, "https://cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels"))
    monkeypatch.setattr(google_proxy, "call_v1internal", v1internal)
    monkeypatch.setattr(google_proxy, "ensure_fresh_token", AsyncMock(return_value="ya29.token"))

    real_client = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs.pop("http2", None)
        kwargs["transport"] = httpx.MockTransport(lambda request: httpx.Response(200, json={"email": "a@b.c"}))
        return real_client(*args, **kwargs)

    monkeypatch.setattr(google_proxy.httpx, "AsyncClient", client)
    return v1internal


@pytest.mark.asyncio
async def test_healthy_when_v1internal_answers(google):
    assert await google_proxy.health_check_antigravity(TOKENS, project_id="proj-1") == (True, None)

    call = google.await_args
    assert call.args[0] == "fetchAvailableModels" or call.kwargs.get("method") == "fetchAvailableModels"
    assert call.kwargs["access_token"] == "ya29.token"
    assert call.kwargs["project_id"] == "proj-1"


@pytest.mark.asyncio
async def test_unhealthy_when_v1internal_rejects_a_token_userinfo_would_accept(google):
    google.return_value = (401, {"error": {"status": "UNAUTHENTICATED", "message": "Request had invalid credentials."}}, "u")

    healthy, error = await google_proxy.health_check_antigravity(TOKENS)

    assert healthy is False
    assert "401" in error
    assert "UNAUTHENTICATED" in error
    assert "invalid credentials" in error


@pytest.mark.asyncio
async def test_error_without_a_body_still_reports_the_status(google):
    google.return_value = (503, "upstream unavailable", "u")

    assert await google_proxy.health_check_antigravity(TOKENS) == (
        False, "v1internal fetchAvailableModels failed: HTTP 503",
    )


@pytest.mark.asyncio
async def test_a_token_that_cannot_be_refreshed_is_unhealthy(google, monkeypatch):
    monkeypatch.setattr(google_proxy, "ensure_fresh_token", AsyncMock(side_effect=Exception("invalid_grant")))

    assert await google_proxy.health_check_antigravity(TOKENS) == (False, "Token refresh failed: invalid_grant")
    google.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure, expected", [
    (httpx.TimeoutException("slow"), "Request timeout"),
    (httpx.ConnectError("no route"), "Connection error: no route"),
    (RuntimeError("boom"), "boom"),
])
async def test_transport_failures_are_reported_not_raised(google, failure, expected):
    google.side_effect = failure

    assert await google_proxy.health_check_antigravity(TOKENS) == (False, expected)


@pytest.mark.asyncio
async def test_the_node_health_check_passes_the_nodes_project(monkeypatch):
    seen = {}

    async def health_check(oauth_tokens, timeout=15.0, project_id=None):
        seen.update(tokens=oauth_tokens, project_id=project_id)
        return True, None

    monkeypatch.setattr(google_proxy, "health_check_antigravity", health_check)

    result = await node_manager.health_check_node(
        "https://cloudcode-pa.googleapis.com", node_type="antigravity",
        oauth_tokens=TOKENS, project_id="proj-1",
    )

    assert result == (True, None, None)
    assert seen == {"tokens": TOKENS, "project_id": "proj-1"}


@pytest.mark.asyncio
async def test_a_hanging_api_does_not_hang_the_health_check(google, monkeypatch):
    # v1internal has a five-minute read timeout of its own (it also serves
    # long generations); a health check must give up far sooner.
    import asyncio

    async def hangs(*args, **kwargs):
        await asyncio.sleep(30)

    google.side_effect = hangs
    monkeypatch.setattr(google_proxy, "_HEALTH_CHECK_MIN_TIMEOUT", 0.01)

    assert await google_proxy.health_check_antigravity(TOKENS, timeout=0.01) == (False, "Request timeout")

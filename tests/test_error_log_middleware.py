"""ErrorOnlyLogMiddleware: which failed requests become activity rows, and for whom.

Bug 1: the username was read with ``jwt.decode(...)`` without an audience,
but user tokens carry ``aud="llm-api"``. PyJWT rejects that with
InvalidAudienceError, so every failed request was logged as ``anonymous``.

Bug 2: every 4xx/5xx — admin API, docs, health — was written to the activity
log with model ``unknown``, polluting Request Logs and the dashboard's
model / user statistics with rows that are not model traffic.
"""

import asyncio
import json

import pytest
from starlette.requests import Request

from app.main import ErrorOnlyLogMiddleware
from app.user_manager import UserManager


def _request(path, headers=None, method="POST"):
    return Request({
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "scheme": "http",
        "server": ("testserver", 80),
    })


def _body(payload):
    return [{"type": "http.request", "body": json.dumps(payload).encode(), "more_body": False}]


@pytest.fixture
def queued(monkeypatch):
    rows = []

    async def fake_queue(**kwargs):
        rows.append(kwargs)

    monkeypatch.setattr("app.background_tasks.queue_activity_log_async", fake_queue)
    return rows


async def _emit(path, status_code, *, headers=None, body=None, method="POST"):
    middleware = ErrorOnlyLogMiddleware(app=None)
    middleware._emit(
        request=_request(path, headers=headers, method=method),
        status_code=status_code,
        duration_ms=4,
        buffered_messages=_body(body) if body is not None else [],
    )
    await asyncio.sleep(0)  # let the fire-and-forget task run


def test_username_is_resolved_from_a_real_user_token():
    token = UserManager()._generate_token("ayse")
    request = _request("/v1/chat/completions", headers={"Authorization": f"Bearer {token}"})

    assert ErrorOnlyLogMiddleware._resolve_username_from_request(request) == "ayse"


def test_username_is_none_for_a_token_signed_with_another_key():
    import jwt

    forged = jwt.encode({"sub": "ayse", "aud": "llm-api"}, "not-the-gateway-key", algorithm="HS256")
    request = _request("/v1/chat/completions", headers={"Authorization": f"Bearer {forged}"})

    assert ErrorOnlyLogMiddleware._resolve_username_from_request(request) is None


@pytest.mark.asyncio
async def test_failed_model_request_is_logged_for_its_user(queued):
    token = UserManager()._generate_token("ayse")

    await _emit(
        "/v1/chat/completions", 429,
        headers={"Authorization": f"Bearer {token}"},
        body={"model": "gpt-oss:120b"},
    )

    assert len(queued) == 1
    assert queued[0]["username"] == "ayse"
    assert queued[0]["model_name"] == "gpt-oss:120b"
    assert queued[0]["status_code"] == 429


@pytest.mark.asyncio
@pytest.mark.parametrize("path, method", [
    ("/admin/users/ghost", "GET"),
    ("/admin/nodes/999", "PATCH"),
    ("/api/docs", "GET"),
    ("/api/openapi.json", "GET"),
    ("/health", "GET"),
    ("/favicon.ico", "GET"),
])
async def test_non_model_errors_are_not_written_as_activity_rows(queued, path, method):
    await _emit(path, 404, method=method)

    assert queued == []


@pytest.mark.parametrize("path, expected", [
    ("/v1/chat/completions", True),
    ("/v1/embeddings", True),
    ("/api/chat", True),
    ("/api/generate", True),
    ("/claude/v1/messages", True),
    ("/codex/responses", True),
    ("/cursor/chat/completions", True),
    ("/openclaw/v1/chat/completions", True),
    ("/grafana/assistant/chat", True),
    ("/res/v1/web/search", True),
    ("/API/Chat", True),
    ("/api/docs", False),
    ("/api/redoc", False),
    ("/api/openapi.json", False),
    ("/admin/users", False),
    ("/health", False),
    ("/", False),
])
def test_is_llm_request(path, expected):
    assert ErrorOnlyLogMiddleware._is_llm_request(path) is expected

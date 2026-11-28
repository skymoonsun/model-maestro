"""OpenClaw /chat/completions asks the upstream for token usage when streaming.

Bug: OpenAI-compatible upstreams only send the final ``usage`` chunk of a
stream when the request carries ``stream_options.include_usage``. The main
/v1 endpoint added it; the OpenClaw endpoint did not, so every streamed
OpenClaw request was logged with 0 tokens.
"""
import os

os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-testing")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("ADMIN_TOKEN", "test-admin-token")

import pytest


class _Req:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return dict(self._body)


async def _call(monkeypatch, body):
    from app import openclaw

    sent = {}

    async def fake_proxy(**kw):
        sent.update(kw)
        return {}

    async def allow(*a, **k):
        return True

    monkeypatch.setattr(openclaw, "check_model_access", allow)
    monkeypatch.setattr(openclaw.ollama_proxy, "check_user_limits", allow)
    monkeypatch.setattr(openclaw.ollama_proxy, "proxy_request", fake_proxy)
    monkeypatch.setattr(openclaw, "get_context_length_for_model", lambda m: 8192)
    await openclaw.openclaw_v1_chat_completions(_Req(body), username="u")
    return sent["data"]


@pytest.mark.asyncio
async def test_streaming_request_asks_upstream_for_usage(monkeypatch):
    data = await _call(monkeypatch, {"model": "m", "stream": True, "messages": []})
    assert data["stream_options"] == {"include_usage": True}


@pytest.mark.asyncio
async def test_client_stream_options_and_non_stream_are_left_alone(monkeypatch):
    data = await _call(monkeypatch, {"model": "m", "stream": True, "messages": [],
                                     "stream_options": {"include_usage": False}})
    assert data["stream_options"] == {"include_usage": False}
    data = await _call(monkeypatch, {"model": "m", "stream": False, "messages": []})
    assert "stream_options" not in data

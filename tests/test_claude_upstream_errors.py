"""/claude/v1/messages: upstream failures reach Claude clients as errors.

Bug 1: when the upstream answered a streamed request with an error chunk
(``{"error": {...}}``, no ``choices``), the Anthropic stream translator
skipped it and closed the stream normally — the client saw an empty assistant
message instead of the failure.

Bug 2: ``thinking.display`` values the upstream does not accept (anything but
``summarized`` / ``omitted``) were passed through and rejected with a 400.
"""

import json
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.responses import StreamingResponse

import app.claude as claude
from app.claude import _anthropic_error_event, _upstream_thinking


@pytest.mark.parametrize(
    "thinking, expected",
    [
        ({"type": "adaptive"}, {"type": "adaptive"}),
        ({"type": "adaptive", "display": "summarized"}, {"type": "adaptive", "display": "summarized"}),
        ({"type": "adaptive", "display": "omitted"}, {"type": "adaptive", "display": "omitted"}),
        ({"type": "adaptive", "display": "full"}, {"type": "adaptive", "display": "summarized"}),
        ({"type": "adaptive", "display": None}, {"type": "adaptive"}),
        ({"type": "enabled", "budget_tokens": 2048}, {"type": "enabled", "budget_tokens": 2048}),
    ],
)
def test_upstream_thinking_only_sends_supported_display(thinking, expected):
    original = dict(thinking)

    assert _upstream_thinking(thinking) == expected
    assert thinking == original


def _parse_events(frames):
    events = []
    for frame in frames:
        for block in frame.strip().split("\n\n"):
            lines = block.split("\n")
            event = lines[0].removeprefix("event: ")
            data = json.loads(lines[1].removeprefix("data: "))
            events.append((event, data))
    return events


@pytest.mark.parametrize(
    "code, error_type",
    [(400, "invalid_request_error"), (401, "authentication_error"), (429, "rate_limit_error"),
     (529, "overloaded_error"), (500, "api_error"), ("context_length_exceeded", "invalid_request_error"),
     (None, "api_error")],
)
def test_anthropic_error_event_maps_status(code, error_type):
    [(event, data)] = _parse_events([_anthropic_error_event({"message": "boom", "code": code})])

    assert event == "error"
    assert data == {"type": "error", "error": {"type": error_type, "message": "boom"}}


def test_anthropic_error_event_accepts_a_plain_string():
    [(event, data)] = _parse_events([_anthropic_error_event("node unreachable")])

    assert event == "error"
    assert data["error"] == {"type": "api_error", "message": "node unreachable"}


async def _stream_events(upstream_frames):
    async def gen():
        for frame in upstream_frames:
            yield frame

    upstream = StreamingResponse(gen(), media_type="text/event-stream")
    with patch.object(claude.ollama_proxy, "proxy_request", AsyncMock(return_value=upstream)):
        response = await claude._handle_claude_streaming(
            {"model": "opus-5-5", "messages": [], "stream": True}, "claude-opus-5-5", "u"
        )
        frames = [c if isinstance(c, str) else c.decode() async for c in response.body_iterator]
    return _parse_events(frames)


@pytest.mark.asyncio
async def test_stream_forwards_upstream_error_instead_of_empty_message():
    error = {"error": {"message": "OpenAI upstream error: thinking.adaptive.display: bad", "type": "api_error", "code": 400}}

    events = await _stream_events([b"data: " + json.dumps(error).encode() + b"\n\n", b"data: [DONE]\n\n"])

    assert [name for name, _ in events] == ["message_start", "error"]
    assert events[1][1]["error"] == {
        "type": "invalid_request_error",
        "message": "OpenAI upstream error: thinking.adaptive.display: bad",
    }


@pytest.mark.asyncio
async def test_stream_success_still_ends_with_message_stop():
    chunk = {"choices": [{"index": 0, "delta": {"content": "OK"}, "finish_reason": None}]}
    done = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}

    events = await _stream_events([
        b"data: " + json.dumps(chunk).encode() + b"\n\n",
        b"data: " + json.dumps(done).encode() + b"\n\n",
        b"data: [DONE]\n\n",
    ])

    names = [name for name, _ in events]
    assert names[0] == "message_start"
    assert names[-1] == "message_stop"
    assert "error" not in names
    assert "".join(d["delta"]["text"] for n, d in events if n == "content_block_delta") == "OK"


class _Request:
    headers: dict = {}

    def __init__(self, body):
        self._body = body

    async def json(self):
        return dict(self._body)


@pytest.mark.asyncio
async def test_messages_endpoint_sends_only_a_supported_thinking_display(monkeypatch):
    sent = {}

    async def allow(*args, **kwargs):
        return True

    async def resolve_model(name, desktop=False):
        return name

    async def capture(body, model_name, username):
        sent.update(body)
        return {}

    monkeypatch.setattr(claude, "check_model_access", allow)
    monkeypatch.setattr(claude.ollama_proxy, "check_user_limits", allow)
    monkeypatch.setattr(claude, "_resolve_claude_request_model", resolve_model)
    monkeypatch.setattr(claude, "_is_claude_desktop_client", lambda request: False)
    monkeypatch.setattr(claude, "_handle_claude_non_streaming", capture)

    await claude.claude_messages(
        _Request({
            "model": "opus-5-5",
            "messages": [{"role": "user", "content": "hi"}],
            "thinking": {"type": "adaptive", "display": "full"},
        }),
        username="u",
    )

    assert sent["thinking"] == {"type": "adaptive", "display": "summarized"}

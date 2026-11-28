"""A terminal stream error is framed in the protocol the client speaks.

Bug: ``/api/chat`` answers ``application/x-ndjson``, but a terminal error was
written as SSE (``data: {...}`` + ``data: [DONE]``). NDJSON clients run
``json.loads`` on every line; those lines fail to parse and are skipped, so
the caller saw an empty answer with no error at all (ollama-python and
Open WebUI both drop it that way).
"""

import json

import pytest

from app.proxy import _stream_error_frames
from app.services import attempt_trail as at

ERROR = {
    "error": {
        "message": "Connection error: All connection attempts failed",
        "type": "connection_error",
        "code": 503,
    }
}


@pytest.fixture(autouse=True)
def _isolated_trail():
    t1, t2 = at._trail_ctx.set(None), at._names_ctx.set(None)
    yield
    at._trail_ctx.reset(t1)
    at._names_ctx.reset(t2)


def test_openai_endpoint_keeps_sse_framing():
    frames = _stream_error_frames(ERROR, is_openai_endpoint=True, model="test-group")

    assert frames[0].startswith(b"data: ")
    assert frames[-1] == b"data: [DONE]\n\n"
    payload = json.loads(frames[0][len(b"data: "):].decode())
    assert payload == ERROR


def test_ollama_endpoint_emits_parsable_ndjson():
    frames = _stream_error_frames(ERROR, is_openai_endpoint=False, model="test-group")

    assert len(frames) == 1
    line = frames[0]
    assert line.endswith(b"\n")
    assert not line.startswith(b"data:")

    # What an NDJSON client does: parse each line as-is.
    obj = json.loads(line.decode())
    assert obj["error"] == "Connection error: All connection attempts failed"
    assert obj["done"] is True
    assert obj["model"] == "test-group"
    assert obj["created_at"]


def test_ndjson_error_survives_a_naive_line_parser():
    """A client loop that skips lines it cannot parse must still see the error."""
    frames = _stream_error_frames(ERROR, is_openai_endpoint=False, model="m")

    seen = []
    for line in b"".join(frames).splitlines():
        if not line:
            continue
        try:
            seen.append(json.loads(line.decode()))
        except json.JSONDecodeError:
            continue

    assert len(seen) == 1
    assert seen[0]["error"]


def test_missing_message_falls_back_to_generic_text():
    frames = _stream_error_frames({}, is_openai_endpoint=False, model=None)
    obj = json.loads(frames[0].decode())

    assert obj["error"] == "upstream error"
    assert obj["model"] == "unknown"


def test_frames_carry_the_attempted_path():
    at.start()
    at.note_node("http://node-a:11434", "Node A")
    at.record_upstream("m", "http://node-a:11434", 429, "rate limited")
    at.record_upstream("m", "http://node-b:11434", 502, "bad gateway")

    [ndjson] = _stream_error_frames({"error": {"message": "upstream error", "code": 502}}, False, "m")
    sse = _stream_error_frames({"error": {"message": "upstream error", "code": 502}}, True, "m")[0]

    assert "Node A → 429" in json.loads(ndjson.decode())["error"]
    assert sse.decode().count("Tried:") == 1

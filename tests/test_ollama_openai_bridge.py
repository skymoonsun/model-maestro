"""Ollama-native requests served by OpenAI-compatible nodes.

A client that speaks Ollama's ``/api/chat`` can be routed to a node that only
speaks the OpenAI API. The request is rewritten into an OpenAI one and the
answer is rewritten back, so the client cannot tell the difference.
"""

import json

import pytest

from app.ollama_openai_bridge import (
    OpenAIStreamToOllama,
    is_bridged,
    ollama_chat_to_openai,
    ollama_embed_to_openai,
    openai_completion_to_ollama,
    openai_embed_to_ollama,
)


# --- when the bridge applies --------------------------------------------------

@pytest.mark.parametrize("endpoint, node_type, expected", [
    ("/api/chat", "openai", True),
    ("/api/chat", "vllm", True),
    ("/api/embed", "openai", True),
    ("/api/embeddings", "vllm", True),
    ("/api/chat", "ollama", False),
    ("/v1/chat/completions", "openai", False),
    ("/api/generate", "openai", False),
    ("/api/tags", "openai", False),
])
def test_bridge_applies_to_native_chat_and_embeddings_on_openai_nodes(endpoint, node_type, expected):
    assert is_bridged(endpoint, node_type) is expected


# --- request: /api/chat -> /v1/chat/completions -------------------------------

def test_plain_chat_request_keeps_model_and_messages():
    body = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}

    out = ollama_chat_to_openai(body, stream=False)

    assert out == {"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": False}


def test_stream_flag_is_always_explicit():
    # Ollama streams by default, OpenAI does not: the node must be told.
    assert ollama_chat_to_openai({"model": "m", "messages": []}, stream=True)["stream"] is True
    assert ollama_chat_to_openai({"model": "m", "messages": [], "stream": True}, stream=False)["stream"] is False


def test_request_is_not_modified_in_place():
    body = {"model": "m", "messages": [{"role": "user", "content": "hi", "images": ["iVBORw0KGgo="]}],
            "options": {"temperature": 0.2}}
    before = json.loads(json.dumps(body))

    ollama_chat_to_openai(body, stream=True)

    assert body == before


def test_options_become_openai_parameters():
    body = {"model": "m", "messages": [], "options": {
        "temperature": 0.2, "top_p": 0.9, "seed": 7, "stop": ["END"], "num_predict": 256,
        "frequency_penalty": 0.1, "presence_penalty": 0.3,
    }}

    out = ollama_chat_to_openai(body, stream=False)

    assert "options" not in out
    assert (out["temperature"], out["top_p"], out["seed"], out["stop"], out["max_tokens"]) == (
        0.2, 0.9, 7, ["END"], 256,
    )
    assert (out["frequency_penalty"], out["presence_penalty"]) == (0.1, 0.3)


def test_options_without_an_openai_counterpart_are_dropped():
    body = {"model": "m", "messages": [], "options": {"num_ctx": 8192, "top_k": 40, "mirostat": 1}}

    out = ollama_chat_to_openai(body, stream=False)

    assert set(out) == {"model", "messages", "stream"}


def test_unlimited_num_predict_is_not_sent_as_a_negative_max_tokens():
    out = ollama_chat_to_openai({"model": "m", "messages": [], "options": {"num_predict": -1}}, stream=False)

    assert "max_tokens" not in out


def test_parameter_given_at_the_openai_level_wins_over_options():
    body = {"model": "m", "messages": [], "temperature": 1.0, "options": {"temperature": 0.1}}

    assert ollama_chat_to_openai(body, stream=False)["temperature"] == 1.0


def test_ollama_only_keys_are_dropped():
    body = {"model": "m", "messages": [], "keep_alive": "5m", "template": "x", "context": [1],
            "raw": True, "think": True}

    assert set(ollama_chat_to_openai(body, stream=False)) == {"model", "messages", "stream"}


def test_json_format_becomes_response_format():
    out = ollama_chat_to_openai({"model": "m", "messages": [], "format": "json"}, stream=False)

    assert out["response_format"] == {"type": "json_object"}
    assert "format" not in out


def test_schema_format_becomes_a_json_schema_response_format():
    schema = {"type": "object", "properties": {"age": {"type": "integer"}}, "required": ["age"]}

    out = ollama_chat_to_openai({"model": "m", "messages": [], "format": schema}, stream=False)

    assert out["response_format"] == {
        "type": "json_schema", "json_schema": {"name": "response", "schema": schema},
    }


def test_tools_pass_through():
    tools = [{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}]

    assert ollama_chat_to_openai({"model": "m", "messages": [], "tools": tools}, stream=False)["tools"] == tools


def test_images_become_image_parts():
    body = {"model": "m", "messages": [
        {"role": "user", "content": "what is this?", "images": ["iVBORw0KGgoAAA", "/9j/4AAQSkZJRg"]},
    ]}

    message = ollama_chat_to_openai(body, stream=False)["messages"][0]

    assert message == {"role": "user", "content": [
        {"type": "text", "text": "what is this?"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgoAAA"}},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,/9j/4AAQSkZJRg"}},
    ]}


def test_image_only_message_has_no_empty_text_part():
    body = {"model": "m", "messages": [{"role": "user", "content": "", "images": ["R0lGODlhAQAB"]}]}

    message = ollama_chat_to_openai(body, stream=False)["messages"][0]

    assert message["content"] == [
        {"type": "image_url", "image_url": {"url": "data:image/gif;base64,R0lGODlhAQAB"}},
    ]


def test_tool_call_arguments_become_json_strings_with_ids():
    body = {"model": "m", "messages": [
        {"role": "user", "content": "weather?"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"function": {"name": "get_weather", "arguments": {"city": "Paris"}}},
        ]},
        {"role": "tool", "content": "22C", "tool_name": "get_weather"},
    ]}

    messages = ollama_chat_to_openai(body, stream=False)["messages"]

    call = messages[1]["tool_calls"][0]
    assert call["type"] == "function"
    assert call["function"] == {"name": "get_weather", "arguments": '{"city": "Paris"}'}
    assert call["id"]
    assert messages[2] == {"role": "tool", "content": "22C", "tool_call_id": call["id"]}


def test_tool_results_are_matched_to_their_calls_by_name_then_order():
    body = {"model": "m", "messages": [
        {"role": "assistant", "content": "", "tool_calls": [
            {"function": {"name": "a", "arguments": {}}},
            {"function": {"name": "b", "arguments": {}}},
            {"function": {"name": "a", "arguments": {"n": 2}}},
        ]},
        {"role": "tool", "content": "b-result", "tool_name": "b"},
        {"role": "tool", "content": "a-first", "tool_name": "a"},
        {"role": "tool", "content": "unnamed"},
    ]}

    messages = ollama_chat_to_openai(body, stream=False)["messages"]

    ids = [c["id"] for c in messages[0]["tool_calls"]]
    assert len(set(ids)) == 3
    assert [m["tool_call_id"] for m in messages[1:]] == [ids[1], ids[0], ids[2]]


def test_ids_the_client_already_sent_are_kept():
    body = {"model": "m", "messages": [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_abc", "function": {"name": "a", "arguments": {}}},
        ]},
        {"role": "tool", "content": "r", "tool_call_id": "call_abc"},
    ]}

    messages = ollama_chat_to_openai(body, stream=False)["messages"]

    assert messages[0]["tool_calls"][0]["id"] == "call_abc"
    assert messages[1]["tool_call_id"] == "call_abc"


def test_thinking_of_earlier_turns_is_not_sent_upstream():
    body = {"model": "m", "messages": [{"role": "assistant", "content": "4", "thinking": "2+2..."}]}

    assert ollama_chat_to_openai(body, stream=False)["messages"] == [{"role": "assistant", "content": "4"}]


# --- response: completion -> /api/chat answer ---------------------------------

def _completion(**message):
    return {
        "id": "chatcmpl-1", "object": "chat.completion", "model": "upstream-name",
        "choices": [{"index": 0, "message": {"role": "assistant", **message}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 5, "total_tokens": 16},
    }


def test_completion_becomes_a_final_ollama_message():
    out = openai_completion_to_ollama(_completion(content="hello"), model="display-name")

    assert out["model"] == "display-name"
    assert out["message"] == {"role": "assistant", "content": "hello"}
    assert out["done"] is True
    assert out["done_reason"] == "stop"
    assert (out["prompt_eval_count"], out["eval_count"]) == (11, 5)
    assert out["created_at"].endswith("Z")


def test_reasoning_is_returned_as_thinking():
    out = openai_completion_to_ollama(
        _completion(content="4", reasoning_content="2+2 is 4"), model="m")

    assert out["message"] == {"role": "assistant", "content": "4", "thinking": "2+2 is 4"}


def test_tool_calls_come_back_with_object_arguments():
    out = openai_completion_to_ollama(_completion(content=None, tool_calls=[
        {"id": "call_1", "type": "function",
         "function": {"name": "get_weather", "arguments": '{"city": "Paris"}'}},
    ]), model="m")

    assert out["message"]["content"] == ""
    assert out["message"]["tool_calls"] == [
        {"id": "call_1", "function": {"name": "get_weather", "arguments": {"city": "Paris"}}},
    ]


def test_arguments_that_are_not_json_are_kept_rather_than_lost():
    out = openai_completion_to_ollama(_completion(content="", tool_calls=[
        {"id": "c", "type": "function", "function": {"name": "f", "arguments": "not json"}},
    ]), model="m")

    assert out["message"]["tool_calls"][0]["function"]["arguments"] == {"_raw": "not json"}


def test_completion_without_usage_reports_no_counts():
    completion = _completion(content="x")
    del completion["usage"]

    out = openai_completion_to_ollama(completion, model="m")

    assert "prompt_eval_count" not in out and "eval_count" not in out


def test_length_finish_is_reported_as_length():
    completion = _completion(content="x")
    completion["choices"][0]["finish_reason"] = "length"

    assert openai_completion_to_ollama(completion, model="m")["done_reason"] == "length"


# --- response: SSE stream -> NDJSON stream ------------------------------------

def _sse(payload):
    return b"data: " + json.dumps(payload).encode()


def _delta(index=0, finish=None, usage=None, **delta):
    chunk = {"choices": [{"index": index, "delta": delta, "finish_reason": finish}]}
    if usage is not None:
        chunk["usage"] = usage
    return _sse(chunk)


def _frames(stream, *lines, finish=True):
    out = []
    for line in lines:
        out.extend(stream.feed(line))
    if finish:
        out.extend(stream.finish())
    return [json.loads(frame) for frame in out]


def test_text_deltas_become_ndjson_frames():
    stream = OpenAIStreamToOllama(model="display")

    frames = _frames(stream, _delta(role="assistant", content="Hel"), _delta(content="lo"),
                     _delta(finish="stop"), b"data: [DONE]")

    assert [f["message"]["content"] for f in frames] == ["Hel", "lo", ""]
    assert [f["done"] for f in frames] == [False, False, True]
    assert all(f["model"] == "display" for f in frames)
    assert frames[-1]["done_reason"] == "stop"


def test_every_frame_is_one_json_line():
    stream = OpenAIStreamToOllama(model="m")

    raw = stream.feed(_delta(content="a")) + stream.feed(b"data: [DONE]")

    assert all(frame.endswith(b"\n") and frame.count(b"\n") == 1 for frame in raw)


def test_usage_sent_after_the_finish_chunk_reaches_the_final_frame():
    stream = OpenAIStreamToOllama(model="m")

    frames = _frames(
        stream, _delta(content="hi"), _delta(finish="stop"),
        _sse({"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 3}}),
        b"data: [DONE]",
    )

    assert [f["done"] for f in frames] == [False, True]
    assert (frames[-1]["prompt_eval_count"], frames[-1]["eval_count"]) == (9, 3)
    assert (stream.prompt_tokens, stream.completion_tokens) == (9, 3)


def test_reasoning_deltas_become_thinking_frames():
    stream = OpenAIStreamToOllama(model="m")

    frames = _frames(stream, _delta(reasoning_content="let me think"), _delta(reasoning="more"),
                     _delta(content="4"), b"data: [DONE]")

    assert frames[0]["message"] == {"role": "assistant", "content": "", "thinking": "let me think"}
    assert frames[1]["message"]["thinking"] == "more"
    assert frames[2]["message"] == {"role": "assistant", "content": "4"}


def test_tool_call_fragments_are_assembled_into_one_frame():
    stream = OpenAIStreamToOllama(model="m")

    frames = _frames(
        stream,
        _delta(tool_calls=[{"index": 0, "id": "call_1", "type": "function",
                            "function": {"name": "get_weather", "arguments": ""}}]),
        _delta(tool_calls=[{"index": 0, "function": {"arguments": '{"city": '}}]),
        _delta(tool_calls=[{"index": 0, "function": {"arguments": '"Paris"}'}}]),
        _delta(tool_calls=[{"index": 1, "id": "call_2", "type": "function",
                            "function": {"name": "get_time", "arguments": "{}"}}]),
        _delta(finish="tool_calls"),
        b"data: [DONE]",
    )

    assert [f["done"] for f in frames] == [False, True]
    assert frames[0]["message"]["tool_calls"] == [
        {"id": "call_1", "function": {"name": "get_weather", "arguments": {"city": "Paris"}}},
        {"id": "call_2", "function": {"name": "get_time", "arguments": {}}},
    ]


def test_stream_that_ends_without_a_done_marker_is_still_closed():
    stream = OpenAIStreamToOllama(model="m")

    frames = _frames(stream, _delta(content="hi"), _delta(finish="stop"))

    assert [f["done"] for f in frames] == [False, True]


def test_final_frame_is_sent_once():
    stream = OpenAIStreamToOllama(model="m")

    frames = _frames(stream, _delta(content="hi"), b"data: [DONE]", b"data: [DONE]")

    assert [f["done"] for f in frames] == [False, True]


def test_comment_and_blank_lines_produce_nothing():
    stream = OpenAIStreamToOllama(model="m")

    assert stream.feed(b": keep-alive") == []
    assert stream.feed(b"") == []
    assert stream.feed(b"event: message") == []


def test_unparseable_line_is_skipped_without_breaking_the_stream():
    stream = OpenAIStreamToOllama(model="m")

    frames = _frames(stream, b"data: {not json", _delta(content="ok"), b"data: [DONE]")

    assert [f["message"]["content"] for f in frames] == ["ok", ""]


def test_error_event_is_delivered_as_an_ollama_error_and_ends_the_stream():
    stream = OpenAIStreamToOllama(model="m")

    frames = _frames(stream, _delta(content="par"),
                     _sse({"error": {"message": "upstream overloaded", "code": 529}}),
                     b"data: [DONE]")

    assert frames[0]["message"]["content"] == "par"
    assert frames[1] == {"error": "upstream overloaded"}
    assert len(frames) == 2
    assert stream.error == "upstream overloaded"


# --- embeddings ---------------------------------------------------------------

def test_embed_request_becomes_an_openai_embeddings_request():
    assert ollama_embed_to_openai({"model": "m", "input": ["a", "b"], "truncate": True}) == {
        "model": "m", "input": ["a", "b"],
    }


def test_legacy_embeddings_request_uses_its_prompt_as_input():
    assert ollama_embed_to_openai({"model": "m", "prompt": "hello"}) == {"model": "m", "input": "hello"}


def test_embed_dimensions_are_kept():
    assert ollama_embed_to_openai({"model": "m", "input": "a", "dimensions": 256})["dimensions"] == 256


def test_embeddings_come_back_in_ollama_shape_in_input_order():
    upstream = {"model": "up", "data": [
        {"index": 1, "embedding": [0.3, 0.4]}, {"index": 0, "embedding": [0.1, 0.2]},
    ], "usage": {"prompt_tokens": 6}}

    out = openai_embed_to_ollama(upstream, "/api/embed", model="display")

    assert out == {"model": "display", "embeddings": [[0.1, 0.2], [0.3, 0.4]], "prompt_eval_count": 6}


def test_legacy_embeddings_answer_is_a_single_vector():
    upstream = {"data": [{"index": 0, "embedding": [0.1, 0.2]}]}

    assert openai_embed_to_ollama(upstream, "/api/embeddings", model="m") == {"embedding": [0.1, 0.2]}


def test_embeddings_error_body_is_passed_through():
    error = {"error": {"message": "bad input"}}

    assert openai_embed_to_ollama(error, "/api/embed", model="m") is error

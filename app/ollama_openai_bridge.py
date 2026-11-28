"""Serve Ollama-native requests from nodes that only speak the OpenAI API.

A client that calls ``/api/chat`` (or ``/api/embed``) may be routed to an
``openai`` or ``vllm`` node. Those have no such endpoint: the request goes to
``/v1/chat/completions`` instead (see ``app/upstream_urls.py``), and this
module rewrites the body on the way out and the answer on the way back, so the
client sees a normal Ollama response — NDJSON frames when it streams.

Everything here is a pure translation between the two wire formats; routing,
failover and logging stay in the proxy.
"""

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.upstream_urls import NATIVE_TO_OPENAI_ENDPOINT, is_openai_compatible

logger = logging.getLogger(__name__)

_EMBED_ENDPOINTS = ("/api/embed", "/api/embeddings")

# Ollama ``options`` that have an OpenAI parameter of the same meaning.
_OPTION_TO_OPENAI = {
    "temperature": "temperature",
    "top_p": "top_p",
    "seed": "seed",
    "stop": "stop",
    "num_predict": "max_tokens",
    "frequency_penalty": "frequency_penalty",
    "presence_penalty": "presence_penalty",
}

# Body keys only an Ollama daemon understands.
_OLLAMA_ONLY_KEYS = ("keep_alive", "template", "context", "raw", "think")

# Message keys only Ollama uses (handled or dropped below).
_OLLAMA_MESSAGE_KEYS = ("images", "thinking", "tool_name")

_IMAGE_MIME_BY_BASE64_PREFIX = (
    ("/9j/", "image/jpeg"),
    ("iVBOR", "image/png"),
    ("R0lGOD", "image/gif"),
    ("UklGR", "image/webp"),
)


def is_bridged(endpoint: str, node_type: Optional[str]) -> bool:
    """Is this Ollama-native endpoint served through the OpenAI API on this node type?"""
    return endpoint in NATIVE_TO_OPENAI_ENDPOINT and is_openai_compatible(node_type)


def is_embed_endpoint(endpoint: str) -> bool:
    """Is this one of Ollama's embedding endpoints?"""
    return endpoint in _EMBED_ENDPOINTS


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# --- request ------------------------------------------------------------------

def _image_url(image: Any) -> str:
    text = str(image)
    if text.startswith(("data:", "http://", "https://")):
        return text
    mime = next((m for prefix, m in _IMAGE_MIME_BY_BASE64_PREFIX if text.startswith(prefix)), "image/png")
    return f"data:{mime};base64,{text}"


def _messages_to_openai(messages: List[Any]) -> List[Any]:
    """Ollama chat messages as OpenAI ones.

    Three things differ: images are a separate list instead of content parts,
    tool-call arguments are objects instead of JSON strings, and tool calls
    carry no id — OpenAI needs one on the call and on the tool result that
    answers it, so ids are assigned here and results matched to their calls
    by tool name, then by order.
    """
    out: List[Any] = []
    pending: List[Dict[str, Any]] = []  # calls of the last assistant turn that have no result yet
    counter = 0
    for message in messages:
        if not isinstance(message, dict):
            out.append(message)
            continue
        converted = {k: v for k, v in message.items() if k not in _OLLAMA_MESSAGE_KEYS}
        role = message.get("role")

        if role == "assistant" and message.get("tool_calls"):
            calls: List[Dict[str, Any]] = []
            pending = []
            for call in message["tool_calls"]:
                call = call if isinstance(call, dict) else {}
                function = call.get("function") or {}
                arguments = function.get("arguments")
                if not isinstance(arguments, str):
                    arguments = json.dumps(arguments if arguments is not None else {})
                call_id = call.get("id") or f"call_{counter}"
                counter += 1
                calls.append({
                    "id": call_id,
                    "type": "function",
                    "function": {"name": function.get("name"), "arguments": arguments},
                })
                pending.append({"id": call_id, "name": function.get("name")})
            converted["tool_calls"] = calls
        elif role == "tool":
            call_id = converted.get("tool_call_id")
            if call_id:
                pending = [call for call in pending if call["id"] != call_id]
            elif pending:
                name = message.get("tool_name") or message.get("name")
                match = next((call for call in pending if name and call["name"] == name), pending[0])
                pending.remove(match)
                converted["tool_call_id"] = match["id"]

        images = message.get("images")
        if images:
            content = message.get("content")
            parts: List[Any] = list(content) if isinstance(content, list) else (
                [{"type": "text", "text": content}] if content else []
            )
            parts.extend({"type": "image_url", "image_url": {"url": _image_url(image)}} for image in images)
            converted["content"] = parts

        out.append(converted)
    return out


def ollama_chat_to_openai(body: Dict[str, Any], stream: bool) -> Dict[str, Any]:
    """An ``/api/chat`` body as a ``/v1/chat/completions`` body.

    ``stream`` is how the gateway is going to read the answer. It is always
    written out explicitly: Ollama streams unless told otherwise, OpenAI does
    the opposite. A parameter the caller set at the OpenAI level is never
    overwritten by one from ``options``. ``body`` is not modified.
    """
    out = {k: v for k, v in body.items() if k not in ("options", "format", *_OLLAMA_ONLY_KEYS)}
    dropped = [key for key in _OLLAMA_ONLY_KEYS if body.get(key) is not None]

    options = body.get("options")
    if isinstance(options, dict):
        for name, value in options.items():
            target = _OPTION_TO_OPENAI.get(name)
            if target is None:
                dropped.append(f"options.{name}")
                continue
            if target in out:
                continue
            if name == "num_predict" and (not isinstance(value, int) or value < 0):
                # -1 / -2 mean "no limit" / "fill the context" to Ollama;
                # a negative max_tokens is an error to OpenAI.
                continue
            out[target] = value

    fmt = body.get("format")
    if isinstance(fmt, str) and fmt.strip().lower() == "json":
        out.setdefault("response_format", {"type": "json_object"})
    elif isinstance(fmt, dict):
        out.setdefault("response_format", {
            "type": "json_schema", "json_schema": {"name": "response", "schema": fmt},
        })
    elif fmt not in (None, ""):
        dropped.append("format")

    if isinstance(body.get("messages"), list):
        out["messages"] = _messages_to_openai(body["messages"])
    out["stream"] = bool(stream)

    if dropped:
        logger.debug(f"[Bridge] /api/chat parameters without an OpenAI equivalent dropped: {', '.join(dropped)}")
    return out


def ollama_embed_to_openai(body: Dict[str, Any]) -> Dict[str, Any]:
    """An ``/api/embed`` or ``/api/embeddings`` body as a ``/v1/embeddings`` body."""
    out: Dict[str, Any] = {"model": body.get("model"), "input": body.get("input", body.get("prompt", ""))}
    if body.get("dimensions"):
        out["dimensions"] = body["dimensions"]
    return out


# --- response -----------------------------------------------------------------

def _done_reason(finish_reason: Optional[str]) -> str:
    # Ollama reports a turn that ends in tool calls as a normal stop.
    if finish_reason in (None, "", "tool_calls", "function_call"):
        return "stop"
    return finish_reason


def _parse_arguments(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if raw in (None, ""):
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        parsed = None
    # Ollama's arguments are an object. Text that is not one is kept under
    # "_raw" rather than dropped, so a malformed call stays visible.
    return parsed if isinstance(parsed, dict) else {"_raw": raw}


def _tool_call_to_ollama(call_id: Optional[str], name: Optional[str], arguments: Any) -> Dict[str, Any]:
    call: Dict[str, Any] = {"function": {"name": name, "arguments": _parse_arguments(arguments)}}
    if call_id:
        call = {"id": call_id, **call}
    return call


def _usage_counts(usage: Any) -> Dict[str, int]:
    if not isinstance(usage, dict):
        return {}
    return {
        "prompt_eval_count": int(usage.get("prompt_tokens") or 0),
        "eval_count": int(usage.get("completion_tokens") or 0),
    }


def openai_completion_to_ollama(response: Dict[str, Any], model: Optional[str]) -> Dict[str, Any]:
    """A ``/v1/chat/completions`` answer as the final ``/api/chat`` answer."""
    choices = response.get("choices") or [{}]
    choice = choices[0] if isinstance(choices[0], dict) else {}
    upstream_message = choice.get("message") or {}

    message: Dict[str, Any] = {"role": "assistant", "content": upstream_message.get("content") or ""}
    thinking = upstream_message.get("reasoning_content") or upstream_message.get("reasoning")
    if thinking:
        message["thinking"] = thinking
    if upstream_message.get("tool_calls"):
        message["tool_calls"] = [
            _tool_call_to_ollama(
                call.get("id"), (call.get("function") or {}).get("name"),
                (call.get("function") or {}).get("arguments"),
            )
            for call in upstream_message["tool_calls"] if isinstance(call, dict)
        ]

    return {
        "model": model or response.get("model"),
        "created_at": _now(),
        "message": message,
        "done": True,
        "done_reason": _done_reason(choice.get("finish_reason")),
        **_usage_counts(response.get("usage")),
    }


def openai_embed_to_ollama(response: Any, endpoint: str, model: Optional[str]) -> Any:
    """A ``/v1/embeddings`` answer in the shape of the Ollama endpoint that was called.

    Anything that is not an embeddings answer (an error body, say) is returned as it is.
    """
    if not isinstance(response, dict) or not isinstance(response.get("data"), list):
        return response
    rows = sorted((d for d in response["data"] if isinstance(d, dict)), key=lambda d: d.get("index", 0))
    vectors = [d.get("embedding") or [] for d in rows]
    if endpoint == "/api/embeddings":
        return {"embedding": vectors[0] if vectors else []}
    usage = response.get("usage") or {}
    return {
        "model": model or response.get("model"),
        "embeddings": vectors,
        "prompt_eval_count": int(usage.get("prompt_tokens") or 0),
    }


class OpenAIStreamToOllama:
    """Turns an OpenAI SSE chat stream into Ollama NDJSON frames.

    Feed it the upstream stream one line at a time; every call returns the
    frames (complete ``...\\n`` lines) to send to the client. ``finish()`` must
    be called when the upstream stream ends: it closes the answer for
    providers that never send ``[DONE]``.

    The closing frame is held back until the stream is over because the token
    usage, when the provider reports it, arrives AFTER the chunk that carries
    the finish reason. Tool calls arrive in fragments and are sent as one
    frame, as Ollama does.
    """

    def __init__(self, model: Optional[str]):
        self.model = model
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.error: Optional[str] = None
        self._finish_reason: Optional[str] = None
        self._tool_calls: Dict[int, Dict[str, Any]] = {}
        self._closed = False

    def _frame(self, message: Dict[str, Any], **extra: Any) -> bytes:
        payload = {"model": self.model, "created_at": _now(), "message": message, **extra}
        return json.dumps(payload).encode("utf-8") + b"\n"

    def feed(self, line: bytes) -> List[bytes]:
        """Frames produced by one line of the upstream stream."""
        line = line.strip()
        if self._closed or not line.startswith(b"data:"):
            return []
        payload = line[5:].strip()
        if payload == b"[DONE]":
            return self.finish()
        try:
            data = json.loads(payload)
        except ValueError:
            return []
        if not isinstance(data, dict):
            return []

        if data.get("error") and not data.get("choices"):
            error = data["error"]
            self.error = str(error.get("message") or error) if isinstance(error, dict) else str(error)
            self._closed = True
            return [json.dumps({"error": self.error}).encode("utf-8") + b"\n"]

        if isinstance(data.get("usage"), dict):
            self.prompt_tokens = int(data["usage"].get("prompt_tokens") or 0)
            self.completion_tokens = int(data["usage"].get("completion_tokens") or 0)

        frames: List[bytes] = []
        for choice in data.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
            thinking = delta.get("reasoning_content") or delta.get("reasoning")
            if isinstance(thinking, str) and thinking:
                frames.append(self._frame(
                    {"role": "assistant", "content": "", "thinking": thinking}, done=False))
            content = delta.get("content")
            if isinstance(content, str) and content:
                frames.append(self._frame({"role": "assistant", "content": content}, done=False))
            for fragment in delta.get("tool_calls") or []:
                if not isinstance(fragment, dict):
                    continue
                call = self._tool_calls.setdefault(
                    int(fragment.get("index") or 0), {"id": None, "name": None, "arguments": ""})
                function = fragment.get("function") or {}
                call["id"] = fragment.get("id") or call["id"]
                call["name"] = function.get("name") or call["name"]
                if isinstance(function.get("arguments"), str):
                    call["arguments"] += function["arguments"]
            if choice.get("finish_reason"):
                self._finish_reason = choice["finish_reason"]
        return frames

    def finish(self) -> List[bytes]:
        """The frames that close the answer; empty when it is already closed."""
        if self._closed:
            return []
        self._closed = True
        frames: List[bytes] = []
        if self._tool_calls:
            frames.append(self._frame({
                "role": "assistant", "content": "",
                "tool_calls": [
                    _tool_call_to_ollama(call["id"], call["name"], call["arguments"])
                    for _, call in sorted(self._tool_calls.items())
                ],
            }, done=False))
        counts = (
            {"prompt_eval_count": self.prompt_tokens, "eval_count": self.completion_tokens}
            if self.prompt_tokens or self.completion_tokens else {}
        )
        frames.append(self._frame(
            {"role": "assistant", "content": ""},
            done=True, done_reason=_done_reason(self._finish_reason), **counts,
        ))
        return frames

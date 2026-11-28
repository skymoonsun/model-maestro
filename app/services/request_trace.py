"""Exporting each model request as an OpenTelemetry trace (OTLP).

Off unless ``OTLP_ENDPOINT`` is set. When it is, every model request becomes
one trace: a root span for the request as the client saw it, and one child
span per upstream attempt (the node asked, how long it took, how it ended),
so a failover is visible as the attempts it was made of. Any OTLP/HTTP
collector can receive it; span attributes follow the OpenInference naming
that LLM trace viewers understand.

What is exported is metadata: models, nodes, user, timings, token counts,
status. The content of prompts and answers is exported only when
``TRACING_CAPTURE_CONTENT`` is switched on, and then cut to
``TRACING_MAX_ATTR_CHARS``.

The OpenTelemetry packages are optional. Without them, or without an
endpoint, every function here is a no-op. Nothing here raises into a request.

A client's ``traceparent`` header is honoured: the gateway's spans then
continue the client's trace.
"""

import json
import logging
import threading
import time
from typing import Any, Dict, List, Mapping, Optional

from app import request_facts

logger = logging.getLogger(__name__)

_FACT = "trace"  # the open trace of the current request, in its facts
_lock = threading.Lock()
_provider: Any = None  # a TracerProvider once tracing is set up; False once it is known to be unavailable


def _settings() -> Any:
    from app.config import get_settings

    return get_settings()


def tracing_enabled() -> bool:
    """Is a collector configured (or a provider installed by ``configure``)?"""
    return bool(_provider) or (_provider is None and bool((_settings().otlp_endpoint or "").strip()))


def configure(provider: Any) -> None:
    """Use this TracerProvider instead of building one from the settings (tests; embedding). None resets."""
    global _provider
    with _lock:
        _provider = provider


def _headers(raw: Optional[str]) -> Dict[str, str]:
    """``k=v,k2=v2`` as a dict."""
    found: Dict[str, str] = {}
    for part in (raw or "").split(","):
        name, sep, value = part.partition("=")
        if sep and name.strip():
            found[name.strip()] = value.strip()
    return found


def _traces_url(endpoint: str) -> str:
    endpoint = endpoint.strip().rstrip("/")
    return endpoint if endpoint.endswith("/v1/traces") else f"{endpoint}/v1/traces"


def _tracer() -> Any:
    """The tracer, built on first use; None when tracing is off or unavailable."""
    global _provider
    if _provider is False:
        return None
    if _provider is None:
        with _lock:
            if _provider is None:
                settings = _settings()
                endpoint = (settings.otlp_endpoint or "").strip()
                if not endpoint:
                    return None
                try:
                    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
                    from opentelemetry.sdk.resources import Resource
                    from opentelemetry.sdk.trace import TracerProvider
                    from opentelemetry.sdk.trace.export import BatchSpanProcessor

                    provider = TracerProvider(resource=Resource.create({"service.name": settings.otlp_service_name}))
                    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(
                        endpoint=_traces_url(endpoint), headers=_headers(settings.otlp_headers) or None,
                    )))
                    _provider = provider
                    logger.info(f"[Tracing] exporting traces to {_traces_url(endpoint)}")
                except Exception as exc:  # noqa: BLE001 — packages missing, bad endpoint
                    logger.warning(f"[Tracing] disabled: {exc}")
                    _provider = False
                    return None
    try:
        return _provider.get_tracer("model-maestro")
    except Exception:  # noqa: BLE001
        return None


def _capture_content() -> bool:
    return bool(_settings().tracing_capture_content)


def _cut(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    limit = max(int(_settings().tracing_max_attr_chars or 0), 0)
    return text if len(text) <= limit else text[:limit] + "…[cut]"


def _ns(seconds: float) -> int:
    return int(seconds * 1_000_000_000)


def start(
    *,
    endpoint: str,
    model: Optional[str],
    username: Optional[str],
    source: Optional[str],
    stream: bool,
    headers: Optional[Mapping[str, str]] = None,
    body: Any = None,
) -> None:
    """Open the trace of the current request. Call right after ``request_facts.start()``."""
    tracer = _tracer()
    if tracer is None:
        return
    try:
        from opentelemetry.propagate import extract
        from opentelemetry.trace import SpanKind

        parent = extract({str(k).lower(): str(v) for k, v in (headers or {}).items()}) if headers else None
        span = tracer.start_span(f"{endpoint}", context=parent, kind=SpanKind.SERVER)
        span.set_attribute("openinference.span.kind", "CHAIN")
        span.set_attribute("http.route", endpoint)
        span.set_attribute("maestro.stream", bool(stream))
        if model:
            span.set_attribute("maestro.requested_model", model)
        if username:
            span.set_attribute("user.id", username)
        if source:
            span.set_attribute("maestro.source", source)
        if _capture_content() and isinstance(body, Mapping):
            content = body.get("messages") if body.get("messages") is not None else body.get("prompt")
            if content is not None:
                span.set_attribute("input.value", _cut(content))
                span.set_attribute("input.mime_type", "application/json")
        request_facts.note(**{_FACT: {
            "span": span, "trace_id": format(span.get_span_context().trace_id, "032x"),
            "attempts": [], "open": True,
        }})
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[Tracing] trace not started: {exc}")


def is_open() -> bool:
    """Does the current request have a trace that has not been finished?"""
    trace = request_facts.get(_FACT)
    return bool(trace and trace.get("open"))


def current_trace_id() -> Optional[str]:
    """The trace id of the current request (32 hex characters), or None."""
    trace = request_facts.get(_FACT)
    return trace.get("trace_id") if trace else None


def note_routing(group: Optional[str] = None, model: Optional[str] = None) -> None:
    """Record the group the request belongs to and the member that serves it."""
    trace = request_facts.get(_FACT)
    if not trace or not trace.get("open"):
        return
    try:
        if group:
            trace["span"].set_attribute("maestro.group", group)
        if model:
            trace["span"].set_attribute("maestro.resolved_model", model)
    except Exception:  # noqa: BLE001
        pass


def note_cache_hit() -> None:
    """Record that the answer came from the response cache."""
    trace = request_facts.get(_FACT)
    if trace and trace.get("open"):
        try:
            trace["span"].set_attribute("maestro.cache", "hit")
        except Exception:  # noqa: BLE001
            pass


def add_attempt(
    base_url: Optional[str], duration_ms: int, ok: bool,
    model: Optional[str] = None, status: Optional[int] = None, error: Optional[str] = None,
) -> None:
    """Record one finished upstream attempt; it becomes a child span when the trace is finished."""
    trace = request_facts.get(_FACT)
    if not trace or not trace.get("open"):
        return
    ended = time.time()
    trace["attempts"].append({
        "node": base_url, "start": ended - max(duration_ms, 0) / 1000.0, "end": ended, "ok": bool(ok),
        "model": model, "status": status, "error": error,
    })


def note_output(text: Any) -> None:
    """Keep the answer's text for the trace — only when content capture is on."""
    trace = request_facts.get(_FACT)
    if trace and trace.get("open") and text and _capture_content():
        trace["output"] = text


def finish(
    status_code: Optional[int],
    *,
    model: Optional[str] = None,
    prompt_tokens: Optional[int] = None,
    completion_tokens: Optional[int] = None,
    error: Optional[str] = None,
) -> None:
    """Close the trace of the current request and hand it to the exporter. Only the first call counts."""
    trace = request_facts.get(_FACT)
    if not trace or not trace.get("open"):
        return
    trace["open"] = False
    tracer = _tracer()
    try:
        from opentelemetry import trace as otel
        from opentelemetry.trace import SpanKind, Status, StatusCode

        root = trace["span"]
        attempts: List[Dict[str, Any]] = trace["attempts"]
        if tracer is not None:
            parent = otel.set_span_in_context(root)
            for number, attempt in enumerate(attempts, start=1):
                span = tracer.start_span(
                    f"attempt {number}", context=parent, kind=SpanKind.CLIENT, start_time=_ns(attempt["start"]))
                span.set_attribute("openinference.span.kind", "LLM")
                span.set_attribute("maestro.attempt", number)
                if attempt.get("node"):
                    span.set_attribute("maestro.node", attempt["node"])
                if attempt.get("model") or model:
                    span.set_attribute("llm.model_name", attempt.get("model") or model)
                if attempt.get("status") is not None:
                    span.set_attribute("http.response.status_code", int(attempt["status"]))
                if attempt["ok"]:
                    span.set_status(Status(StatusCode.OK))
                else:
                    span.set_status(Status(StatusCode.ERROR, attempt.get("error") or "attempt failed"))
                span.end(end_time=_ns(attempt["end"]))
        root.set_attribute("maestro.attempts", len(attempts))
        if model:
            root.set_attribute("llm.model_name", model)
        if status_code is not None:
            root.set_attribute("http.response.status_code", int(status_code))
        if prompt_tokens or completion_tokens:
            root.set_attribute("llm.token_count.prompt", int(prompt_tokens or 0))
            root.set_attribute("llm.token_count.completion", int(completion_tokens or 0))
            root.set_attribute("llm.token_count.total", int(prompt_tokens or 0) + int(completion_tokens or 0))
        if trace.get("output") is not None:
            root.set_attribute("output.value", _cut(trace["output"]))
        failed = status_code is not None and status_code >= 400
        root.set_status(Status(StatusCode.ERROR, _cut(error or f"HTTP {status_code}")) if failed
                        else Status(StatusCode.OK))
        root.end()
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[Tracing] trace not finished: {exc}")


def trace_url(trace_id: Optional[str]) -> Optional[str]:
    """A link to a trace in the operator's trace viewer, when ``TRACE_URL_TEMPLATE`` is set."""
    template = (_settings().trace_url_template or "").strip()
    if not trace_id or "{trace_id}" not in template:
        return None
    return template.replace("{trace_id}", trace_id)

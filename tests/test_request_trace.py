"""Model requests exported as OpenTelemetry traces: one root span, one child per upstream attempt."""

import sys

import httpx
import pytest
from fastapi import HTTPException
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

import app.background_tasks as bt
from app import request_facts
from app.config import get_settings
from app.proxy import OllamaProxy
from app.services import request_trace

CHAT = "/v1/chat/completions"


@pytest.fixture
def exported():
    """Tracing switched on, exporting into memory."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    request_trace.configure(provider)
    request_facts.start()
    yield exporter
    request_trace.configure(None)


def _spans(exporter):
    spans = exporter.get_finished_spans()
    roots = [s for s in spans if s.parent is None or s.name.startswith("/")]
    return roots, [s for s in spans if s not in roots]


def _start(**overrides):
    request_trace.start(**{"endpoint": CHAT, "model": "fast", "username": "alice", "source": "Cursor",
                           "stream": False, "headers": None,
                           "body": {"messages": [{"role": "user", "content": "the secret plan"}]}, **overrides})


# --- off by default -----------------------------------------------------------------

def test_without_a_collector_nothing_is_traced():
    request_trace.configure(None)
    request_facts.start()

    _start()
    request_trace.add_attempt("http://node", 10, True)
    request_trace.finish(200)

    assert request_trace.tracing_enabled() is False
    assert request_trace.current_trace_id() is None and request_trace.is_open() is False


def test_missing_packages_switch_tracing_off_instead_of_failing(monkeypatch):
    request_trace.configure(None)
    monkeypatch.setattr(get_settings(), "otlp_endpoint", "http://collector:4318")
    monkeypatch.setitem(sys.modules, "opentelemetry.exporter.otlp.proto.http.trace_exporter", None)
    request_facts.start()

    _start()
    request_trace.finish(200)

    assert request_trace.current_trace_id() is None
    assert request_trace.tracing_enabled() is False
    request_trace.configure(None)


# --- one request, one trace -----------------------------------------------------------

def test_a_request_becomes_a_root_span_with_a_child_per_attempt(exported):
    _start()
    request_trace.note_routing(group="fast", model="big")
    request_trace.add_attempt("http://node-a:11434", 120, False, model="big", status=503, error="overloaded")
    request_trace.add_attempt("http://node-b:11434", 80, True)
    trace_id = request_trace.current_trace_id()
    request_trace.finish(200, model="big", prompt_tokens=30, completion_tokens=12)

    (root,), attempts = _spans(exported)
    assert len(trace_id) == 32 and format(root.context.trace_id, "032x") == trace_id
    assert root.attributes["openinference.span.kind"] == "CHAIN" and root.status.status_code == StatusCode.OK
    assert (root.attributes["user.id"], root.attributes["maestro.group"], root.attributes["llm.model_name"]) == (
        "alice", "fast", "big")
    assert (root.attributes["maestro.attempts"], root.attributes["llm.token_count.total"]) == (2, 42)
    failed, served = sorted(attempts, key=lambda s: s.attributes["maestro.attempt"])
    assert {s.parent.span_id for s in attempts} == {root.context.span_id}
    assert (failed.attributes["maestro.node"], failed.attributes["http.response.status_code"]) == (
        "http://node-a:11434", 503)
    assert failed.status.status_code == StatusCode.ERROR and failed.status.description == "overloaded"
    assert served.status.status_code == StatusCode.OK and served.attributes["openinference.span.kind"] == "LLM"
    assert failed.end_time - failed.start_time == pytest.approx(120_000_000, rel=0.01)


def test_a_failed_request_is_an_error_span_and_finishing_twice_changes_nothing(exported):
    _start()
    request_trace.finish(502, error="all nodes failed")
    request_trace.finish(200)

    (root,), _ = _spans(exported)
    assert root.status.status_code == StatusCode.ERROR and root.status.description == "all nodes failed"
    assert root.attributes["http.response.status_code"] == 502 and not request_trace.is_open()


def test_content_is_not_exported_unless_switched_on(exported, monkeypatch):
    _start()
    request_trace.note_output("the secret answer")
    request_trace.finish(200)
    monkeypatch.setattr(get_settings(), "tracing_capture_content", True)
    monkeypatch.setattr(get_settings(), "tracing_max_attr_chars", 20)
    request_facts.start()
    _start()
    request_trace.note_output("the secret answer")
    request_trace.finish(200)

    (private, shared), _ = _spans(exported)
    assert "input.value" not in private.attributes and "output.value" not in private.attributes
    assert not any("secret" in str(value) for value in private.attributes.values())
    assert shared.attributes["output.value"] == "the secret answer"
    assert shared.attributes["input.value"].endswith("…[cut]") and len(shared.attributes["input.value"]) < 30


def test_a_clients_trace_is_continued(exported):
    _start(headers={"TraceParent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"})
    request_trace.finish(200)

    assert request_trace.current_trace_id() == "0af7651916cd43dd8448eb211c80319c"
    assert format(exported.get_finished_spans()[0].parent.span_id, "016x") == "b7ad6b7169203331"


def test_small_helpers(monkeypatch):
    assert request_trace._headers("api_key=abc, x-tenant = t1,broken") == {"api_key": "abc", "x-tenant": "t1"}
    assert request_trace._traces_url("http://c:4318/") == "http://c:4318/v1/traces"
    assert request_trace._traces_url("http://c:6006/v1/traces") == "http://c:6006/v1/traces"
    assert request_trace.trace_url("abc") is None
    monkeypatch.setattr(get_settings(), "trace_url_template", "https://viewer/traces/{trace_id}")
    assert request_trace.trace_url("abc") == "https://viewer/traces/abc" and request_trace.trace_url(None) is None


# --- through the proxy ------------------------------------------------------------------

ANSWER = {"model": "big", "choices": [{"message": {"role": "assistant", "content": "hello"}}],
          "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}}
SSE = (b'data: {"model":"big","choices":[{"index":0,"delta":{"content":"hi"},"finish_reason":"stop"}]}\n\n'
       b"data: [DONE]\n\n")


@pytest.fixture
def gateway(monkeypatch, exported):
    from app.config import model_group_manager
    from app.services.system_prompt_service import system_prompt_service

    proxy = OllamaProxy()
    state = {"logs": [], "down": {"node-a"}}

    def upstream(request):
        if request.url.host in state["down"]:
            return httpx.Response(503, json={"error": "overloaded"})
        import json as _json

        if _json.loads(request.content).get("stream"):
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=httpx.ByteStream(SSE))
        return httpx.Response(200, json=ANSWER)

    client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))

    async def noop(*a, **kw):
        return None

    async def unchanged(data, **kw):
        return dict(data)

    async def select_node(model_name, exclude_nodes=None, **kw):
        tried = " ".join(exclude_nodes or [])
        for host in ("node-a", "node-b"):
            if host not in tried:
                return (f"http://{host}:8000/v1", "key", "openai", None, False)
        return (None, None, "openai", None, False)

    async def get_client(*a, **kw):
        return client

    async def queue(**kwargs):
        state["logs"].append(kwargs)

    monkeypatch.setattr(proxy, "_ensure_mappings_loaded", noop)
    monkeypatch.setattr(proxy, "_resolve_model_groups", unchanged)
    monkeypatch.setattr(proxy, "_select_node_url", select_node)
    monkeypatch.setattr(proxy, "_resolve_selected_node", noop)
    monkeypatch.setattr(proxy, "_resolve_selected_node_id", noop)
    async def rebind(body, *a, **kw):
        return body

    monkeypatch.setattr(proxy, "_rebind_body_to_node", rebind)
    monkeypatch.setattr(proxy, "_get_http_client", get_client)
    monkeypatch.setattr(proxy, "_enforce_auto_limits", noop)
    monkeypatch.setattr(proxy, "_find_group_for_model", lambda name: None)
    monkeypatch.setattr(model_group_manager, "is_group", lambda name: False)
    monkeypatch.setattr(system_prompt_service, "apply_to_request", unchanged)
    monkeypatch.setattr(bt, "queue_activity_log_async", queue)
    state.update(proxy=proxy, exporter=exported)
    return state


def _body(stream=False):
    return {"model": "big", "messages": [{"role": "user", "content": "hi"}], **({"stream": True} if stream else {})}


@pytest.mark.asyncio
async def test_a_failover_shows_up_as_two_attempts_and_the_log_row_names_the_trace(gateway):
    await gateway["proxy"].proxy_request(method="POST", endpoint=CHAT, data=_body(), username="alice")

    (root,), attempts = _spans(gateway["exporter"])
    nodes = [s.attributes["maestro.node"] for s in sorted(attempts, key=lambda s: s.attributes["maestro.attempt"])]
    assert len(attempts) == 2 and "node-a" in nodes[0] and "node-b" in nodes[1]
    assert [s.status.status_code for s in sorted(attempts, key=lambda s: s.attributes["maestro.attempt"])] == [
        StatusCode.ERROR, StatusCode.OK]
    assert root.attributes["llm.token_count.prompt"] == 5 and root.status.status_code == StatusCode.OK
    assert gateway["logs"][0]["trace_id"] == format(root.context.trace_id, "032x")


@pytest.mark.asyncio
async def test_a_request_that_fails_everywhere_ends_its_trace_as_an_error(gateway):
    gateway["down"] = {"node-a", "node-b"}

    with pytest.raises(HTTPException):
        await gateway["proxy"].proxy_request(method="POST", endpoint=CHAT, data=_body(), username="alice")

    (root,), attempts = _spans(gateway["exporter"])
    assert root.status.status_code == StatusCode.ERROR and len(attempts) >= 2
    assert all(s.status.status_code == StatusCode.ERROR for s in attempts)


@pytest.mark.asyncio
async def test_a_streams_trace_ends_when_the_stream_does(gateway):
    gateway["down"] = set()

    response = await gateway["proxy"].proxy_request(
        method="POST", endpoint=CHAT, data=_body(stream=True), stream=True, username="alice")
    before = len(gateway["exporter"].get_finished_spans())
    _ = [chunk async for chunk in response.body_iterator]

    (root,), attempts = _spans(gateway["exporter"])
    assert before == 0 and len(attempts) == 1 and root.attributes["maestro.stream"] is True


@pytest.mark.asyncio
async def test_a_request_nobody_is_logged_for_still_gets_its_trace_closed(gateway):
    gateway["down"] = set()

    await gateway["proxy"].proxy_request(method="POST", endpoint=CHAT, data=_body(), username=None)

    (root,), _ = _spans(gateway["exporter"])
    assert root.status.status_code == StatusCode.OK and gateway["logs"] == []

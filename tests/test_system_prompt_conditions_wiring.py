"""Request headers reach system-prompt conditions without being sent upstream."""

from types import SimpleNamespace

import pytest

from app.proxy import OllamaProxy
from app.services.system_prompt_service import system_prompt_service


async def _dispatch(monkeypatch, endpoint, **proxy_kwargs):
    """Run a request up to the failover wrapper; return what the prompt service and the wrapper got."""
    proxy = OllamaProxy()
    seen = {}

    async def noop(*a, **kw):
        return None

    async def identity(data):
        return dict(data)

    async def select_node(model_name, **kw):
        return ("http://ollama:11434", None, "ollama", None, False)

    async def dispatch(**kw):
        seen["upstream_headers"] = kw.get("client_headers")
        return {}

    async def apply_to_request(data, **kw):
        seen["condition_headers"] = kw.get("client_headers")
        return data

    monkeypatch.setattr(proxy, "_ensure_mappings_loaded", noop)
    monkeypatch.setattr(proxy, "_resolve_model_groups", identity)
    monkeypatch.setattr(proxy, "_select_node_url", select_node)
    monkeypatch.setattr(proxy, "_resolve_selected_node", noop)
    monkeypatch.setattr(proxy, "_non_streaming_with_failover", dispatch)
    monkeypatch.setattr(system_prompt_service, "apply_to_request", apply_to_request)

    await proxy.proxy_request(
        method="POST", endpoint=endpoint,
        data={"model": "m", "messages": [{"role": "user", "content": "hi"}]}, **proxy_kwargs,
    )
    return seen


@pytest.mark.asyncio
async def test_headers_given_for_conditions_are_evaluated_but_not_forwarded(monkeypatch):
    seen = await _dispatch(monkeypatch, "/api/chat", condition_headers={"x-persona": "human"})

    assert seen["condition_headers"] == {"x-persona": "human"}
    assert seen["upstream_headers"] is None


@pytest.mark.asyncio
async def test_forwarded_client_headers_are_also_used_for_conditions(monkeypatch):
    seen = await _dispatch(monkeypatch, "/v1/chat/completions", client_headers={"x-persona": "human"})

    assert seen["condition_headers"] == {"x-persona": "human"}
    assert seen["upstream_headers"] == {"x-persona": "human"}


@pytest.mark.asyncio
@pytest.mark.parametrize("handler_name, body_model", [("chat", "OllamaChatRequest"), ("generate", "OllamaGenerateRequest")])
async def test_native_endpoints_hand_the_request_headers_to_conditions(monkeypatch, handler_name, body_model):
    from app import main, models

    captured = {}

    async def proxy_request(**kwargs):
        captured.update(kwargs)
        return {}

    async def allowed(*args, **kwargs):
        return True

    monkeypatch.setattr(main.ollama_proxy, "proxy_request", proxy_request)
    monkeypatch.setattr(main.ollama_proxy, "check_user_limits", allowed)
    monkeypatch.setattr(main, "check_model_access", allowed)
    body = getattr(models, body_model)(**(
        {"model": "m", "messages": [{"role": "user", "content": "hi"}]} if handler_name == "chat"
        else {"model": "m", "prompt": "hi"}
    ))
    http_request = SimpleNamespace(headers={
        "X-Persona": "human", "Cookie": "session=1", "Host": "gateway", "Content-Length": "10",
        "Authorization": "Bearer user-token",
    })

    await getattr(main, handler_name)(body, http_request, username="alice")

    assert captured["condition_headers"]["X-Persona"] == "human"
    lowered = {name.lower() for name in captured["condition_headers"]}
    assert not lowered & {"cookie", "host", "content-length", "authorization"}
    assert captured.get("client_headers") is None

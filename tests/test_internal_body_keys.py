"""Body keys that start with "_" are the gateway's own: a client cannot send them."""

import pytest

from app import internal_calls
from app.proxy import OllamaProxy
from app.services.system_prompt_service import system_prompt_service


def _proxy(monkeypatch):
    """A proxy that stops at the failover wrapper; returns it with what each stage saw."""
    proxy = OllamaProxy()
    seen = {"prompts": []}

    async def noop(*a, **kw):
        return None

    async def resolve_groups(data):
        seen["routed"] = dict(data)
        return dict(data)

    async def select_node(model_name, **kw):
        return ("http://ollama:11434", None, "ollama", None, False)

    async def dispatch(**kw):
        seen["dispatched"] = kw
        return {"choices": [{"message": {"role": "assistant", "content": "code"}}]}

    async def apply_to_request(data, **kw):
        seen["prompts"].append(kw)
        return data

    monkeypatch.setattr(proxy, "_ensure_mappings_loaded", noop)
    monkeypatch.setattr(proxy, "_resolve_model_groups", resolve_groups)
    monkeypatch.setattr(proxy, "_select_node_url", select_node)
    monkeypatch.setattr(proxy, "_resolve_selected_node", noop)
    monkeypatch.setattr(proxy, "_non_streaming_with_failover", dispatch)
    monkeypatch.setattr(system_prompt_service, "apply_to_request", apply_to_request)
    return proxy, seen


@pytest.mark.asyncio
async def test_internal_keys_sent_by_a_client_are_dropped(monkeypatch):
    proxy, seen = _proxy(monkeypatch)
    forged = {
        "model": "m", "messages": [{"role": "user", "content": "hi"}], "temperature": 0.2,
        "_preferred_node_ids": [99], "_preferred_node_id": 99, "_node_priority_overrides": {"99": 1000},
        "_flow_state": {"group": "someone-elses"}, "_auth": {"username": "root"}, "_internal": True,
    }

    await proxy.proxy_request(method="POST", endpoint="/v1/chat/completions", data=forged, username="alice")

    assert seen["routed"] == {
        "model": "m", "messages": [{"role": "user", "content": "hi"}], "temperature": 0.2,
        "_auth": {"username": "alice"},  # the gateway's own, not the client's
    }
    assert "_preferred_node_ids" in forged  # the caller's dict is left as it was


@pytest.mark.asyncio
async def test_admin_system_prompts_are_applied_to_a_clients_request(monkeypatch):
    proxy, seen = _proxy(monkeypatch)

    await proxy.proxy_request(
        method="POST", endpoint="/v1/chat/completions",
        data={"model": "m", "messages": [{"role": "user", "content": "hi"}], "_internal": True}, username="alice")

    assert len(seen["prompts"]) == 1  # claiming to be internal changes nothing


@pytest.mark.asyncio
async def test_admin_system_prompts_are_not_put_into_the_gateways_own_calls(monkeypatch):
    import app.proxy as proxy_module

    proxy, seen = _proxy(monkeypatch)
    monkeypatch.setattr(proxy_module, "ollama_proxy", proxy)

    answer = await internal_calls.chat_text("router-model", [{"role": "user", "content": "fix this bug"}], 8.0)

    assert answer == "code"
    assert seen["prompts"] == []
    assert seen["dispatched"]  # the call itself went through the gateway

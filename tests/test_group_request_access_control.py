"""Only a request addressed to a group name is a "group request".

Group requests bypass per-user node and node-model access control, because
the user targets an abstraction and the gateway picks the node. The proxy
decided "group request" with ``_find_group_for_model``, which also matches a
model that merely *belongs* to a group.

Bug: naming a group member directly (``model: "member-a"``) was therefore
treated as a group request — the user's node restrictions were skipped and
nodes reserved for scoped routing were opened to the request.
"""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import app.auth as auth
import app.proxy as proxy_module
from app.config import model_group_manager
from app.proxy import OllamaProxy
from app.services.system_prompt_service import system_prompt_service

NODE = {"id": 5, "name": "node-1", "code": None}


@pytest.fixture
def harness(monkeypatch):
    """A proxy whose routing collaborators are replaced; records the access decisions."""
    proxy = OllamaProxy()
    seen = SimpleNamespace(node_checks=[], node_model_checks=[], select_kwargs=None, dispatch_kwargs=None)

    monkeypatch.setattr(
        model_group_manager, "_groups",
        {"grp": {
            "group": SimpleNamespace(name="grp", max_failover_retries=None, fail_cache_enabled=False),
            "members": [SimpleNamespace(model_display_name="member-a")],
        }},
    )

    async def noop(*a, **kw):
        return None

    async def resolve_groups(data):
        data = dict(data)
        if data.get("model") == "grp":
            data["model"] = "member-a"
        return data

    async def select_node(model_name, **kw):
        seen.select_kwargs = kw
        return ("http://node-1:11434", None, "ollama", None, False)

    async def selected_node(base_url):
        return NODE

    async def dispatch(**kw):
        seen.dispatch_kwargs = kw
        seen.group_fallback_ok = proxy_module._group_fallback_ok_ctx.get()
        return {"ok": True}

    async def check_node_access(username, node_id):
        seen.node_checks.append((username, node_id))
        return seen.allow

    async def check_node_model_access(username, node_id, model_name):
        seen.node_model_checks.append((username, node_id, model_name))
        return True

    monkeypatch.setattr(proxy, "_ensure_mappings_loaded", noop)
    monkeypatch.setattr(proxy, "_resolve_model_groups", resolve_groups)
    monkeypatch.setattr(proxy, "_select_node_url", select_node)
    monkeypatch.setattr(proxy, "_resolve_selected_node", selected_node)
    monkeypatch.setattr(proxy, "_non_streaming_with_failover", dispatch)
    monkeypatch.setattr(proxy, "_log_user_activity", noop)
    monkeypatch.setattr(auth, "check_node_access", check_node_access)
    monkeypatch.setattr(auth, "check_node_model_access", check_node_model_access)

    async def no_system_prompts(data, **kw):
        return data

    monkeypatch.setattr(system_prompt_service, "apply_to_request", no_system_prompts)

    def send(model, allow=True):
        seen.allow = allow
        return asyncio.run(proxy.proxy_request(
            method="POST",
            endpoint="/v1/chat/completions",
            data={"model": model, "messages": [{"role": "user", "content": "hi"}]},
            username="ayse",
        ))

    return SimpleNamespace(send=send, seen=seen)


def test_direct_member_request_is_checked_against_the_users_node_access(harness):
    harness.send("member-a")

    assert harness.seen.node_checks == [("ayse", 5)]
    assert harness.seen.node_model_checks == [("ayse", 5, "member-a")]
    assert harness.seen.dispatch_kwargs["bypass_node_access"] is False


def test_direct_member_request_to_a_forbidden_node_is_rejected(harness):
    with pytest.raises(HTTPException) as exc:
        harness.send("member-a", allow=False)

    assert exc.value.status_code == 403
    assert harness.seen.dispatch_kwargs is None  # never reached the upstream


def test_direct_member_request_does_not_open_scoped_nodes(harness):
    harness.send("member-a")

    assert harness.seen.select_kwargs["exclude_scoped"] is True
    assert harness.seen.dispatch_kwargs["exclude_scoped"] is True


def test_direct_member_request_keeps_its_group_but_may_not_fall_back_to_other_members(harness):
    harness.send("member-a")

    assert harness.seen.dispatch_kwargs["original_group"] == "grp"  # still scopes system prompts
    assert harness.seen.group_fallback_ok is False


def test_group_request_still_bypasses_node_access_control(harness):
    harness.send("grp")

    assert harness.seen.node_checks == []
    assert harness.seen.node_model_checks == []
    assert harness.seen.select_kwargs["exclude_scoped"] is False
    assert harness.seen.dispatch_kwargs["bypass_node_access"] is True
    assert harness.seen.dispatch_kwargs["original_group"] == "grp"
    assert harness.seen.group_fallback_ok is True

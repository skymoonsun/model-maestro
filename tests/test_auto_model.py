"""The ``auto`` strategy: a few ordered rules pick the member, and two limits guard the group."""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import admin_groups, auto_model, routing_trace
from app.auto_model import estimate_input_tokens, evaluate_auto_rules, validate_auto_rules
from app.config import model_group_manager
from app.models import ModelGroupCreateRequest, ModelGroupMemberRequest, ModelGroupUpdateRequest
from app.models_db import (
    Credential,
    ModelGroup,
    ModelGroupMember,
    OllamaNode,
    RoutingTrace,
    model_group_member_nodes,
)
from app.proxy import OllamaProxy
from tests._sqlite_session import open_sqlite_session, session_maker_for

RULES = [
    {"condition": "is_vision", "target_model": "eyes"},
    {"condition": "input_tokens_gte", "value": 1000, "target_model": "big"},
]
LONG = "a" * 8000  # about 2000 tokens


def _chat(text="hi", image=False):
    content = [{"type": "text", "text": text}, {"type": "image_url", "image_url": {"url": "x"}}] if image else text
    return {"model": "auto", "messages": [{"role": "user", "content": content}]}


# --- size estimate ------------------------------------------------------------

def test_input_size_is_estimated_from_the_text_only():
    messages = [{"role": "system", "content": "a" * 40},
                {"role": "user", "content": [{"type": "text", "text": "b" * 40},
                                             {"type": "image_url", "image_url": {"url": "data:..." * 99}}]}]

    assert estimate_input_tokens({"messages": messages}) == 20


def test_a_generate_prompt_counts_too():
    assert estimate_input_tokens({"prompt": "a" * 400, "system": "b" * 400}) == 200


def test_malformed_input_counts_as_nothing():
    assert estimate_input_tokens({"messages": "nope"}) == 0
    assert estimate_input_tokens(None) == 0


# --- rules --------------------------------------------------------------------

def test_first_matching_rule_wins():
    members = ["small", "big", "eyes"]

    assert evaluate_auto_rules(RULES, members, _chat(LONG, image=True)) == (0, "eyes")
    assert evaluate_auto_rules(RULES, members, _chat(LONG)) == (1, "big")
    assert evaluate_auto_rules(RULES, members, _chat()) is None


def test_ollama_style_images_count_as_vision():
    request = {"messages": [{"role": "user", "content": "what is this", "images": ["iVBOR"]}]}

    assert evaluate_auto_rules(RULES, ["eyes"], request) == (0, "eyes")


def test_rule_whose_target_is_not_an_active_member_is_passed_over():
    assert evaluate_auto_rules(RULES, ["small", "big"], _chat(LONG, image=True)) == (1, "big")
    assert evaluate_auto_rules(RULES, ["small"], _chat(LONG, image=True)) is None


def test_no_rules_decide_nothing():
    assert evaluate_auto_rules(None, ["small"], _chat()) is None
    assert evaluate_auto_rules([], ["small"], _chat()) is None


def test_rules_are_checked_when_saved():
    cleaned, errors = validate_auto_rules([
        {"condition": "is_vision", "target_model": "eyes", "value": 5, "junk": 1},
        {"condition": "input_tokens_gte", "value": "1000", "target_model": "big"},
    ])

    assert errors == []
    assert cleaned == [
        {"condition": "is_vision", "target_model": "eyes"},
        {"condition": "input_tokens_gte", "value": 1000, "target_model": "big"},
    ]


@pytest.mark.parametrize("rule, fragment", [
    ({"condition": "moon_phase", "target_model": "x"}, "condition"),
    ({"condition": "is_vision"}, "target_model"),
    ({"condition": "input_tokens_gte", "target_model": "x"}, "value"),
    ({"condition": "input_tokens_gte", "value": "many", "target_model": "x"}, "value"),
    ({"condition": "input_tokens_gte", "value": -5, "target_model": "x"}, "value"),
    ("not a rule", "object"),
], ids=["condition", "target", "no-value", "text-value", "negative", "not-an-object"])
def test_a_malformed_rule_is_reported_not_dropped(rule, fragment):
    cleaned, errors = validate_auto_rules([rule])

    assert cleaned == [] and fragment in " ".join(errors)


def test_rules_must_be_a_list():
    assert validate_auto_rules("x") == ([], ["auto_rules must be a list"])
    assert validate_auto_rules(None) == ([], [])


# --- a group on the auto strategy ---------------------------------------------

@pytest.fixture
def session(monkeypatch):
    import app.database as database

    adapter = open_sqlite_session([
        Credential.__table__, OllamaNode.__table__, ModelGroup.__table__,
        ModelGroupMember.__table__, model_group_member_nodes, RoutingTrace.__table__,
    ])
    maker = session_maker_for(adapter)
    monkeypatch.setattr(admin_groups, "async_session_maker", maker)
    monkeypatch.setattr(database, "async_session_maker", maker)
    monkeypatch.setattr(admin_groups, "_invalidate_public_models_cache", lambda: None)
    yield adapter
    model_group_manager.invalidate_cache()


async def _auto_group(**fields):
    await admin_groups.create_model_group(ModelGroupCreateRequest(name="auto"), admin="root")
    for priority, name in enumerate(("small", "big", "eyes")):
        await admin_groups.add_group_member(
            "auto", ModelGroupMemberRequest(model_display_name=name, priority=priority), admin="root")
    return await admin_groups.update_model_group(
        "auto", ModelGroupUpdateRequest(strategy="auto", auto_rules=RULES, **fields), admin="root")


@pytest.mark.asyncio
async def test_auto_group_routes_by_its_rules_and_otherwise_by_priority(session):
    await _auto_group()

    async def pick(request):
        return (await model_group_manager.resolve_model_with_metadata("auto", request))[0]

    assert await pick(_chat(LONG)) == "big"
    assert await pick(_chat("look", image=True)) == "eyes"
    assert await pick(_chat()) == "small"


@pytest.mark.asyncio
async def test_the_rule_that_decided_is_recorded(session):
    await _auto_group()
    routing_trace.start()

    await model_group_manager.resolve_model_with_metadata("auto", {**_chat(LONG), "_auth": {"username": "alice"}})

    assert routing_trace.steps() == [{"type": "pick", "rule": RULES[1], "model": "big"}]
    assert routing_trace.context() == {"input_tokens": 2000, "has_vision": False, "username": "alice"}


@pytest.mark.asyncio
async def test_settings_are_stored_returned_and_can_be_cleared(session):
    saved = await _auto_group(auto_max_input_tokens=4000, auto_daily_request_cap=50)
    cleared = await admin_groups.update_model_group(
        "auto", ModelGroupUpdateRequest(auto_max_input_tokens=None, auto_rules=None), admin="root")

    assert (saved.strategy, saved.auto_rules, saved.auto_max_input_tokens, saved.auto_daily_request_cap) == (
        "auto", RULES, 4000, 50,
    )
    assert (cleared.auto_rules, cleared.auto_max_input_tokens, cleared.auto_daily_request_cap) == (None, None, 50)


@pytest.mark.asyncio
async def test_malformed_rules_are_refused(session):
    await _auto_group()

    with pytest.raises(HTTPException) as exc:
        await admin_groups.update_model_group(
            "auto", ModelGroupUpdateRequest(auto_rules=[{"condition": "moon_phase", "target_model": "x"}]),
            admin="root")

    assert exc.value.status_code == 422
    assert "condition" in str(exc.value.detail)


# --- limits -------------------------------------------------------------------

class _Counter:
    def __init__(self):
        self.values = {}
        self.deleted = []

    async def incr(self, key):
        self.values[key] = self.values.get(key, 0) + 1
        return self.values[key]

    async def delete(self, key):
        self.deleted.append(key)


@pytest.fixture
def counter(monkeypatch):
    import app.redis as redis_module

    fake = _Counter()
    monkeypatch.setattr(redis_module, "redis_manager", SimpleNamespace(redis_client=fake, _connected=True))
    return fake


@pytest.mark.asyncio
async def test_input_over_the_groups_ceiling_is_refused(session, counter):
    await _auto_group(auto_max_input_tokens=1500)
    proxy = OllamaProxy()

    with pytest.raises(HTTPException) as exc:
        await proxy._enforce_auto_limits("alice", "auto", _chat(LONG))
    await proxy._enforce_auto_limits("alice", "auto", _chat("short"))

    assert exc.value.status_code == 413
    assert "2000" in exc.value.detail and "1500" in exc.value.detail


@pytest.mark.asyncio
async def test_each_user_gets_the_daily_number_of_requests(session, counter):
    await _auto_group(auto_daily_request_cap=2)
    proxy = OllamaProxy()

    await proxy._enforce_auto_limits("alice", "auto", _chat())
    await proxy._enforce_auto_limits("alice", "auto", _chat())
    await proxy._enforce_auto_limits("bob", "auto", _chat())
    with pytest.raises(HTTPException) as exc:
        await proxy._enforce_auto_limits("alice", "auto", _chat())

    assert exc.value.status_code == 429
    assert len(counter.values) == 2 and len(counter.deleted) == 4  # yesterday's key is dropped each time


@pytest.mark.asyncio
async def test_an_oversized_request_does_not_use_up_the_daily_allowance(session, counter):
    await _auto_group(auto_max_input_tokens=1500, auto_daily_request_cap=1)
    proxy = OllamaProxy()

    with pytest.raises(HTTPException):
        await proxy._enforce_auto_limits("alice", "auto", _chat(LONG))
    await proxy._enforce_auto_limits("alice", "auto", _chat())

    assert list(counter.values.values()) == [1]


@pytest.mark.asyncio
async def test_limits_do_not_apply_to_other_groups_or_plain_models(session, counter):
    await _auto_group(auto_max_input_tokens=1, auto_daily_request_cap=1)
    await admin_groups.update_model_group("auto", ModelGroupUpdateRequest(strategy="priority"), admin="root")
    proxy = OllamaProxy()

    for _ in range(3):
        await proxy._enforce_auto_limits("alice", "auto", _chat(LONG))
        await proxy._enforce_auto_limits("alice", "some-model", _chat(LONG))

    assert counter.values == {}


@pytest.mark.asyncio
async def test_the_daily_limit_is_not_enforced_when_it_cannot_be_counted(session, monkeypatch):
    import app.redis as redis_module

    await _auto_group(auto_daily_request_cap=1)
    monkeypatch.setattr(redis_module, "redis_manager", None)
    proxy = OllamaProxy()

    for _ in range(3):
        await proxy._enforce_auto_limits("alice", "auto", _chat())


@pytest.mark.asyncio
async def test_limits_are_checked_before_a_request_is_routed(session, counter, monkeypatch):
    await _auto_group(auto_max_input_tokens=1500)
    proxy = OllamaProxy()
    reached_routing = []

    async def noop(*a, **kw):
        return None

    async def select_node(model_name, **kw):
        reached_routing.append(model_name)
        return ("http://node:11434", None, "ollama", None, False)

    monkeypatch.setattr(proxy, "_ensure_mappings_loaded", noop)
    monkeypatch.setattr(proxy, "_select_node_url", select_node)

    with pytest.raises(HTTPException) as exc:
        await proxy.proxy_request(method="POST", endpoint="/v1/chat/completions", data=_chat(LONG), username="alice")

    assert exc.value.status_code == 413
    assert reached_routing == []

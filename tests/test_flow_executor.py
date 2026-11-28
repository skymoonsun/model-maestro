"""Walking a flow: which member a request goes to, and where it goes when that member fails."""

from types import SimpleNamespace

import pytest

from app import flow_executor
from app.flow_executor import (
    GiveUp,
    GoTo,
    MarkCooldown,
    MAX_HOPS,
    RetrySelf,
    UseDefault,
    eval_conditions,
    expand_codes,
    next_after_status,
    walk_routes,
)
from app.flow_schema import validate_flow_config
from app.routing_context import RoutingContext, build_routing_context

MEMBERS = {1, 2, 3}


def _flow(nodes, edges, default_target=None):
    return validate_flow_config(
        {"nodes": nodes, "edges": edges, "default_target": default_target}, MEMBERS)


def _member(node_id, member_id):
    return {"id": node_id, "type": "member", "member_id": member_id}


def _route(edge_id, source, target, **when):
    edge = {"id": edge_id, "from": source, "to": target, "kind": "route"}
    if when:
        edge["when"] = when
    return edge


def _status(edge_id, source, target, action=None, **when):
    edge = {"id": edge_id, "from": source, "to": target, "kind": "status"}
    if when:
        edge["when"] = when
    if action:
        edge["action"] = action
    return edge


ENTRY = {"id": "in", "type": "entry"}
ROUND_ROBIN = {"id": "r", "type": "router", "router": "round_robin"}


# --- what a rule can see ------------------------------------------------------

def test_context_is_built_from_the_request():
    ctx = build_routing_context(
        request_data={
            "messages": [
                {"role": "system", "content": "be brief"},
                {"role": "user", "content": [{"type": "text", "text": "hello"},
                                             {"type": "image_url", "image_url": {"url": "x"}}]},
            ],
            "tools": [{"type": "function"}],
            "stream": True,
        },
        model_requested="fast", username="alice", has_vision=True,
        node_loads={7: {"active_requests": 3, "avg_response_time_ms": 120, "error_rate": 0.25}},
        node_health={7: "healthy"},
    )

    assert (ctx.input_chars, ctx.message_count) == (len("be brief") + len("hello"), 2)
    assert (ctx.has_vision, ctx.has_tools, ctx.stream, ctx.username) == (True, True, True, "alice")
    signals = ctx.node_snapshot[7]
    assert (signals.health_status, signals.active_requests, signals.avg_response_time_ms,
            signals.error_rate) == ("healthy", 3, 120, 0.25)


def test_tool_choice_alone_counts_as_using_tools():
    ctx = build_routing_context(request_data={"messages": [], "tool_choice": "auto"},
                                model_requested="m", username=None, has_vision=False,
                                node_loads={}, node_health={})

    assert ctx.has_tools is True and ctx.stream is False


def test_context_survives_being_stored_and_read_back():
    ctx = build_routing_context(
        request_data={"messages": [{"role": "user", "content": "hi"}]}, model_requested="m",
        username="alice", has_vision=False,
        node_loads={7: {"active_requests": 1}}, node_health={7: "unhealthy"},
    )

    assert RoutingContext.from_snapshot(ctx.snapshot()) == ctx


# --- rule conditions ----------------------------------------------------------

CTX = SimpleNamespace(input_chars=5000, message_count=3, has_vision=False, has_tools=True,
                      stream=True, username="alice")


@pytest.mark.parametrize("field, op, value, expected", [
    ("input_chars", ">", 4000, True),
    ("input_chars", "<=", 4000, False),
    ("message_count", "==", 3, True),
    ("has_tools", "==", True, True),
    ("has_vision", "==", True, False),
    ("username", "==", "alice", True),
    ("username", "in", ["bob", "alice"], True),
    ("username", "in", ["bob"], False),
    ("username", ">", 3, False),
    ("planet", "==", "earth", False),
])
def test_one_condition(field, op, value, expected):
    assert eval_conditions([{"field": field, "op": op, "value": value}], CTX) is expected


def test_all_conditions_must_hold_and_none_means_yes():
    assert eval_conditions([{"field": "stream", "op": "==", "value": True},
                            {"field": "input_chars", "op": ">", "value": 9999}], CTX) is False
    assert eval_conditions([], CTX) is True
    assert eval_conditions(None, CTX) is True


def test_conditions_without_a_context_never_hold():
    assert eval_conditions([{"field": "stream", "op": "==", "value": True}], None) is False


def test_status_code_groups_expand_to_their_ranges():
    assert expand_codes([429, "5xx"]) == {429, *range(500, 600)}
    assert 404 in expand_codes(["4xx"]) and 500 not in expand_codes(["4xx"])
    assert expand_codes(None) == set()


# --- the first pick -----------------------------------------------------------

def _first(node, edges):
    return edges[0]


def test_entry_can_lead_straight_to_a_member():
    flow = _flow([ENTRY, _member("a", 1)], [_route("e0", "in", "a")])

    node, path = walk_routes(flow, _first)

    assert (node.member_id, path) == (1, ["in", "a"])


def test_router_follows_the_edge_it_is_told_to():
    flow = _flow([ENTRY, ROUND_ROBIN, _member("a", 1), _member("b", 2)],
                 [_route("e0", "in", "r"), _route("e1", "r", "a"), _route("e2", "r", "b")])

    node, path = walk_routes(flow, lambda router, edges: next(e for e in edges if e.to == "b"))

    assert (node.id, path) == ("b", ["in", "r", "b"])


def test_walk_backs_out_of_a_branch_whose_member_cannot_be_used():
    flow = _flow([ENTRY, ROUND_ROBIN, _member("a", 1), _member("b", 2)],
                 [_route("e0", "in", "r"), _route("e1", "r", "a"), _route("e2", "r", "b")])

    node, path = walk_routes(flow, _first, skip_member_node_ids={"a"})

    assert (node.id, path) == ("b", ["in", "r", "b"])


def test_walk_finds_nothing_when_every_member_is_unusable_or_the_router_gives_up():
    flow = _flow([ENTRY, ROUND_ROBIN, _member("a", 1)],
                 [_route("e0", "in", "r"), _route("e1", "r", "a")])

    assert walk_routes(flow, _first, skip_member_node_ids={"a"}) is None
    assert walk_routes(flow, lambda router, edges: None) is None


def test_walk_can_start_from_a_router_in_the_middle():
    flow = _flow(
        [ENTRY, {"id": "top", "type": "router", "router": "round_robin"}, ROUND_ROBIN,
         _member("a", 1), _member("b", 2)],
        [_route("e0", "in", "top"), _route("e1", "top", "a"), _route("e2", "top", "r"),
         _route("e3", "r", "b")],
    )

    node, path = walk_routes(flow, _first, start="r")

    assert (node.id, path) == ("b", ["r", "b"])


# --- after a failure ----------------------------------------------------------

def _after(flow, member_node, status, failed_node=None, **state):
    defaults = dict(self_attempts={}, visited_member_node_ids=set(), hops=0,
                    default_used=False, cooled=set())
    defaults.update(state)
    return next_after_status(flow, member_node, status, failed_node, **defaults)


def _fallback_flow(*status_edges, default_target=None):
    return _flow([ENTRY, _member("a", 1), _member("b", 2), _member("c", 3)],
                 [_route("e0", "in", "a"), *status_edges], default_target=default_target)


def test_failed_member_hands_over_to_the_member_its_status_edge_names():
    flow = _fallback_flow(_status("s1", "a", "b", codes=["5xx"]))

    decisions = _after(flow, "a", 503)

    assert decisions == [GoTo(node_id="b")]
    assert (decisions[0].matched_edge_id, decisions[0].tier, decisions[0].matched_codes) == (
        "s1", "any", ["5xx"],
    )


def test_status_edge_for_other_codes_does_not_apply():
    flow = _fallback_flow(_status("s1", "a", "b", codes=[429]))

    assert _after(flow, "a", 503) == [GiveUp()]


def test_status_edge_without_codes_answers_to_any_failure():
    flow = _fallback_flow(_status("s1", "a", "b"))

    assert _after(flow, "a", 418) == [GoTo(node_id="b")]


def test_edge_for_the_node_that_failed_is_tried_before_the_general_one():
    flow = _fallback_flow(_status("general", "a", "b"), _status("scoped", "a", "c", node_scope=[7]))

    assert _after(flow, "a", 503, failed_node=7) == [GoTo(node_id="c")]
    assert _after(flow, "a", 503, failed_node=8) == [GoTo(node_id="b")]


def test_member_already_tried_or_cooling_is_passed_over():
    flow = _fallback_flow(_status("s1", "a", "b"), _status("s2", "a", "c"))

    assert _after(flow, "a", 503, visited_member_node_ids={"b"}) == [GoTo(node_id="c")]
    assert _after(flow, "a", 503, cooled={(2, None)}) == [GoTo(node_id="c")]
    assert _after(flow, "a", 503, cooled={(2, 5), (2, 6)}, member_preferred={2: [5, 6]}) == [GoTo(node_id="c")]
    assert _after(flow, "a", 503, cooled={(2, 5)}, member_preferred={2: [5, 6]}) == [GoTo(node_id="b")]


def test_self_edge_retries_then_cools_down_then_moves_on():
    flow = _fallback_flow(
        _status("again", "a", "a", action={"max_retries": 2, "retry_delay_sec": 0.5, "cooldown_sec": 30}),
        _status("s1", "a", "b"),
    )

    assert _after(flow, "a", 503, failed_node=7) == [RetrySelf(edge_id="again", delay_sec=0.5, attempt=1)]
    assert _after(flow, "a", 503, failed_node=7, self_attempts={"again": 1}) == [
        RetrySelf(edge_id="again", delay_sec=0.5, attempt=2)]
    assert _after(flow, "a", 503, failed_node=7, self_attempts={"again": 2}) == [
        MarkCooldown(member_id=1, node_id=7, seconds=30), GoTo(node_id="b")]


def test_default_target_is_the_last_resort_and_only_once():
    flow = _fallback_flow(default_target="c")

    assert _after(flow, "a", 503) == [UseDefault()]
    assert _after(flow, "a", 503, default_used=True) == [GiveUp()]


def test_nothing_to_fall_back_to_means_giving_up():
    assert _after(_fallback_flow(), "a", 503) == [GiveUp()]


def test_a_request_that_has_hopped_too_often_is_stopped():
    flow = _fallback_flow(_status("s1", "a", "b"))

    assert _after(flow, "a", 503, hops=MAX_HOPS) == [GiveUp()]


# --- cooldowns ----------------------------------------------------------------

class _Redis:
    def __init__(self):
        self.keys = {}

    async def exists(self, key):
        return key in self.keys

    async def set(self, key, value, expire=None):
        self.keys[key] = expire


@pytest.mark.asyncio
async def test_cooldown_is_remembered_per_member_and_node(monkeypatch):
    import app.redis as redis_module

    fake = _Redis()
    monkeypatch.setattr(redis_module, "redis_manager", fake)

    await flow_executor.set_cooldown("fast", member_id=1, node_id=7, seconds=30)
    await flow_executor.set_cooldown("fast", member_id=2, node_id=None, seconds=60)

    assert fake.keys == {"flow_cd:fast:1:7": 30, "flow_cd:fast:2:any": 60}
    assert await flow_executor.get_cooled_pairs("fast", [(1, 7), (1, 8), (2, None)]) == {(1, 7), (2, None)}
    assert await flow_executor.get_cooled_pairs("other", [(1, 7)]) == set()


@pytest.mark.asyncio
async def test_cooldowns_without_redis_never_break_routing(monkeypatch):
    import app.redis as redis_module

    class _Down:
        async def exists(self, key):
            raise ConnectionError("redis is down")

        async def set(self, key, value, expire=None):
            raise ConnectionError("redis is down")

    for manager in (None, _Down()):
        monkeypatch.setattr(redis_module, "redis_manager", manager)
        await flow_executor.set_cooldown("fast", 1, 7, 30)
        assert await flow_executor.get_cooled_pairs("fast", [(1, 7)]) == set()

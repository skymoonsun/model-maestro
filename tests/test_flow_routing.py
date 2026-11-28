"""A group on the flow strategy: who gets the request, and who gets it next."""

from types import SimpleNamespace

import pytest

from app import flow_routing
from app.flow_schema import validate_flow_config

BIG, SMALL, SPARE = 1, 2, 3


class _Manager:
    """The part of the group manager the flow needs."""

    def __init__(self, inactive=(), preferred=None, costs=None):
        self._inactive = set(inactive)
        self._preferred = preferred or {}
        self._costs = costs or {}

    def member_by_id(self, group, member_id):
        if member_id in self._inactive:
            return None
        return SimpleNamespace(id=member_id, model_display_name={BIG: "big", SMALL: "small", SPARE: "spare"}[member_id],
                               cost_per_1m=self._costs.get(member_id))

    def preferred_node_ids_for_member(self, member):
        return self._preferred.get(member.id)


def _flow(router, edges, extra_nodes=(), default_target=None):
    nodes = [{"id": "in", "type": "entry"}, router,
             {"id": "big", "type": "member", "member_id": BIG},
             {"id": "small", "type": "member", "member_id": SMALL},
             {"id": "spare", "type": "member", "member_id": SPARE}, *extra_nodes]
    return validate_flow_config(
        {"nodes": nodes, "edges": [{"id": "e0", "from": "in", "to": router["id"], "kind": "route"}, *edges],
         "default_target": default_target},
        {BIG, SMALL, SPARE},
    )


def _route(edge_id, target, source="r", **when):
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


RULE = {"id": "r", "type": "router", "router": "rule"}
BY_SIZE = [
    _route("long", "big", conditions=[{"field": "input_chars", "op": ">", "value": 20}]),
    _route("otherwise", "small", **{"else": True}),
]


def _request(text="hi", **extra):
    return {"model": "fast", "messages": [{"role": "user", "content": text}], **extra}


@pytest.fixture(autouse=True)
def no_io(monkeypatch):
    """No node metrics and no cooldowns unless a test supplies them."""
    state = {"signals": ({}, {}), "cooled": set(), "marked": []}

    async def signals():
        return state["signals"]

    async def cooled(group, pairs):
        return {pair for pair in pairs if pair in state["cooled"]}

    async def mark(group, member_id, node_id, seconds):
        state["marked"].append((group, member_id, node_id, seconds))

    monkeypatch.setattr(flow_routing, "_node_signals", signals)
    monkeypatch.setattr(flow_routing, "get_cooled_pairs", cooled)
    monkeypatch.setattr(flow_routing, "set_cooldown", mark)
    return state


async def _pick(flow, request, manager=None):
    member = await flow_routing.pick_initial("fast", flow, request, manager or _Manager())
    return member.model_display_name if member else None


# --- the first pick -----------------------------------------------------------

@pytest.mark.asyncio
async def test_rule_router_sends_long_requests_one_way_and_the_rest_another():
    flow = _flow(RULE, BY_SIZE)

    assert await _pick(flow, _request("a" * 50)) == "big"
    assert await _pick(flow, _request("short")) == "small"


@pytest.mark.asyncio
async def test_rule_can_look_at_who_is_asking():
    flow = _flow(RULE, [
        _route("vip", "big", conditions=[{"field": "username", "op": "in", "value": ["alice"]}]),
        _route("otherwise", "small", **{"else": True}),
    ])

    assert await _pick(flow, _request(_auth={"username": "alice"})) == "big"
    assert await _pick(flow, _request(_auth={"username": "bob"})) == "small"


@pytest.mark.asyncio
async def test_the_pick_is_remembered_on_the_request_for_later_failover():
    request = _request("a" * 50)

    await _pick(_flow(RULE, BY_SIZE), request)

    assert request["_flow_state"] == {
        "group": "fast", "member_node_id": "big", "self_attempts": {},
        "visited": ["big"], "hops": 3, "default_used": False,
    }


@pytest.mark.asyncio
async def test_score_router_prefers_the_cheapest_member_and_unknown_cost_loses():
    flow = _flow({"id": "r", "type": "router", "router": "score", "score_metric": "cost"},
                 [_route("a", "big"), _route("b", "small"), _route("c", "spare")])

    assert await _pick(flow, _request(), _Manager(costs={BIG: 3.0, SMALL: 0.5})) == "small"
    assert await _pick(flow, _request(), _Manager()) == "big"  # nothing known: first edge


@pytest.mark.asyncio
@pytest.mark.parametrize("metric, expected", [("latency", "small"), ("load", "big"), ("error_rate", "small")])
async def test_score_router_compares_members_by_their_best_node(no_io, metric, expected):
    flow = _flow({"id": "r", "type": "router", "router": "score", "score_metric": metric},
                 [_route("a", "big"), _route("b", "small")])
    no_io["signals"] = ({
        10: {"active_requests": 1, "avg_response_time_ms": 900, "error_rate": 0.5},
        20: {"active_requests": 9, "avg_response_time_ms": 100, "error_rate": 0.0},
        21: {"active_requests": 5, "avg_response_time_ms": 400, "error_rate": 0.2},
    }, {10: "healthy", 20: "healthy", 21: "healthy"})
    manager = _Manager(preferred={BIG: [10], SMALL: [20, 21]})

    assert await _pick(flow, _request(), manager) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["weighted", "canary"])
async def test_weighted_split_never_takes_an_edge_with_no_weight(kind):
    flow = _flow({"id": "r", "type": "router", "router": kind},
                 [_route("a", "big", weight=0), _route("b", "small", weight=100)])

    assert {await _pick(flow, _request()) for _ in range(20)} == {"small"}


@pytest.mark.asyncio
async def test_round_robin_router_takes_its_edges_in_turn():
    flow = _flow({"id": "rr-turns", "type": "router", "router": "round_robin"},
                 [_route("a", "big", source="rr-turns"), _route("b", "small", source="rr-turns")])

    picks = [await _pick(flow, _request()) for _ in range(4)]

    assert picks[0] != picks[1] and picks[:2] == picks[2:]


@pytest.mark.asyncio
async def test_a_member_that_is_switched_off_or_cooling_is_passed_over(no_io):
    flow = _flow(RULE, [_route("first", "big", conditions=[{"field": "stream", "op": "==", "value": False}]),
                        _route("otherwise", "small", **{"else": True}),
                        _status("again", "big", "big", action={"max_retries": 1, "cooldown_sec": 30})])

    assert await _pick(flow, _request(), _Manager(inactive={BIG})) == "small"

    no_io["cooled"] = {(BIG, None)}
    assert await _pick(flow, _request()) == "small"

    no_io["cooled"] = {(BIG, 10), (BIG, 11)}
    assert await _pick(flow, _request(), _Manager(preferred={BIG: [10, 11]})) == "small"
    assert await _pick(flow, _request(), _Manager(preferred={BIG: [10, 11, 12]})) == "big"


@pytest.mark.asyncio
async def test_a_flow_that_leads_nowhere_usable_picks_nothing_and_leaves_no_state():
    request = _request()

    assert await _pick(_flow(RULE, BY_SIZE), request, _Manager(inactive={BIG, SMALL})) is None
    assert "_flow_state" not in request


@pytest.mark.asyncio
async def test_the_state_of_an_outer_group_is_not_replaced_by_a_group_nested_in_it():
    request = _request()
    request["_flow_state"] = {"group": "outer", "member_node_id": "x"}

    await _pick(_flow(RULE, BY_SIZE), request)

    assert request["_flow_state"] == {"group": "outer", "member_node_id": "x"}


# --- after a failure ----------------------------------------------------------

async def _fail(flow, request, status=503, failed_node_id=None, manager=None):
    return await flow_routing.next_step("fast", flow, request, status, failed_node_id, manager or _Manager())


@pytest.mark.asyncio
async def test_a_failed_member_hands_over_along_its_status_edge():
    flow = _flow(RULE, BY_SIZE + [_status("s", "big", "spare", codes=["5xx"])])
    request = _request("a" * 50)
    await _pick(flow, request)

    step = await _fail(flow, request)

    assert (step.model, step.delay_sec) == ("spare", 0.0)
    assert request["_flow_state"]["member_node_id"] == "spare"
    assert request["_flow_state"]["visited"] == ["big", "spare"]


@pytest.mark.asyncio
async def test_handing_over_to_a_router_applies_its_rules_to_the_same_request():
    second = {"id": "r2", "type": "router", "router": "rule"}
    flow = _flow(RULE, [
        _route("always", "big", conditions=[{"field": "stream", "op": "==", "value": False}]),
        _route("otherwise", "big", **{"else": True}),
        _status("s", "big", "r2"),
        _route("long", "spare", source="r2", conditions=[{"field": "input_chars", "op": ">", "value": 20}]),
        _route("short", "small", source="r2", **{"else": True}),
    ], extra_nodes=[second])
    long_request, short_request = _request("a" * 50), _request("hi")
    await _pick(flow, long_request)
    await _pick(flow, short_request)

    assert (await _fail(flow, long_request)).model == "spare"
    assert (await _fail(flow, short_request)).model == "small"


@pytest.mark.asyncio
async def test_a_member_is_retried_then_cooled_down_then_left(no_io):
    flow = _flow(RULE, BY_SIZE + [
        _status("again", "big", "big", action={"max_retries": 2, "retry_delay_sec": 0.25, "cooldown_sec": 30}),
        _status("s", "big", "spare"),
    ])
    request = _request("a" * 50)
    await _pick(flow, request)

    first = await _fail(flow, request, failed_node_id=10)
    second = await _fail(flow, request, failed_node_id=10)
    third = await _fail(flow, request, failed_node_id=10)

    assert [(s.model, s.delay_sec) for s in (first, second, third)] == [
        ("big", 0.25), ("big", 0.25), ("spare", 0.0),
    ]
    assert no_io["marked"] == [("fast", BIG, 10, 30)]


@pytest.mark.asyncio
async def test_the_default_target_is_used_once_and_then_the_flow_gives_up():
    flow = _flow(RULE, BY_SIZE, default_target="spare")
    request = _request("a" * 50)
    await _pick(flow, request)

    first = await _fail(flow, request)
    second = await _fail(flow, request)

    assert first.model == "spare"
    assert (second.model, second.handled) == (None, True)


@pytest.mark.asyncio
async def test_a_request_the_flow_did_not_pick_is_not_the_flows_to_fail_over():
    flow = _flow(RULE, BY_SIZE + [_status("s", "big", "spare")])

    without_state = await _fail(flow, _request())
    other_group = await _fail(flow, {**_request(), "_flow_state": {"group": "outer", "member_node_id": "big"}})

    assert (without_state.handled, other_group.handled) == (False, False)


# --- which failures a flow answers to -----------------------------------------

def test_a_flow_answers_to_the_statuses_its_edges_name():
    flow = _flow(RULE, BY_SIZE + [_status("s", "big", "spare", codes=[404, "5xx"])])

    assert flow_routing.handles_status(flow, 404) is True
    assert flow_routing.handles_status(flow, 502) is True
    assert flow_routing.handles_status(flow, 400) is False


def test_an_edge_without_codes_answers_to_every_failure():
    flow = _flow(RULE, BY_SIZE + [_status("s", "big", "spare")])

    assert flow_routing.handles_status(flow, 400) is True


def test_no_flow_answers_to_nothing():
    assert flow_routing.handles_status(None, 503) is False

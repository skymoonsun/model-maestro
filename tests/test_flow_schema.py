"""A flow is a graph that decides which member of a group serves a request.

Nodes are the entry point, routers and members. ``route`` edges lead from the
entry through routers to a member; ``status`` edges leave a member and say
where to go when it fails. These tests cover what is accepted when a flow is
saved.
"""

import copy

import pytest

from app.flow_schema import (
    FlowValidationError,
    has_reachable_member,
    scrub_member_from_flow,
    validate_flow_config,
)

MEMBERS = {1, 2, 3}


def _flow(**changes):
    """entry -> rule router -> member 1 (long input) / member 2 (else); member 1 falls back to 2."""
    flow = {
        "nodes": [
            {"id": "in", "type": "entry"},
            {"id": "r", "type": "router", "router": "rule"},
            {"id": "big", "type": "member", "member_id": 1},
            {"id": "small", "type": "member", "member_id": 2},
        ],
        "edges": [
            {"id": "e0", "from": "in", "to": "r", "kind": "route"},
            {"id": "e1", "from": "r", "to": "big", "kind": "route",
             "when": {"conditions": [{"field": "input_chars", "op": ">", "value": 4000}]}},
            {"id": "e2", "from": "r", "to": "small", "kind": "route", "when": {"else": True}},
            {"id": "s1", "from": "big", "to": "small", "kind": "status", "when": {"codes": ["5xx", 429]}},
        ],
        "default_target": "small",
    }
    flow.update(changes)
    return flow


def _errors(flow):
    with pytest.raises(FlowValidationError) as exc:
        validate_flow_config(flow, MEMBERS)
    return " | ".join(exc.value.errors)


def _with_node(flow, node_id, **fields):
    flow = copy.deepcopy(flow)
    for node in flow["nodes"]:
        if node["id"] == node_id:
            node.update(fields)
    return flow


def _with_edge(flow, edge_id, **fields):
    flow = copy.deepcopy(flow)
    for edge in flow["edges"]:
        if edge["id"] == edge_id:
            edge.update(fields)
    return flow


# --- a valid flow -------------------------------------------------------------

def test_well_formed_flow_is_accepted():
    model = validate_flow_config(_flow(), MEMBERS)

    assert [n.id for n in model.nodes] == ["in", "r", "big", "small"]
    assert model.edges[1].from_ == "r"
    assert model.edges[2].when.else_ is True


def test_editor_positions_on_nodes_are_kept_out_of_the_way():
    validate_flow_config(_with_node(_flow(), "big", x=120, y=40), MEMBERS)


# --- structure ----------------------------------------------------------------

def test_node_ids_must_be_unique():
    flow = _flow()
    flow["nodes"].append({"id": "big", "type": "member", "member_id": 3})

    assert "unique" in _errors(flow)


def test_exactly_one_entry_is_required():
    flow = _flow()
    flow["nodes"].append({"id": "in2", "type": "entry"})

    assert "entry" in _errors(flow)


def test_router_needs_a_kind():
    assert "router type" in _errors(_with_node(_flow(), "r", router=None))


def test_member_node_must_name_a_member_of_the_group():
    assert "member_id" in _errors(_with_node(_flow(), "big", member_id=None))
    assert "unknown member_id 99" in _errors(_with_node(_flow(), "big", member_id=99))


def test_edge_must_join_existing_nodes():
    assert "unknown node" in _errors(_with_edge(_flow(), "e2", to="nowhere"))


def test_route_edge_cannot_leave_a_member():
    flow = _flow()
    flow["edges"].append({"id": "bad", "from": "big", "to": "small", "kind": "route"})

    assert "must leave entry/router" in _errors(flow)


def test_status_edge_must_leave_a_member():
    flow = _flow()
    flow["edges"].append({"id": "bad", "from": "r", "to": "small", "kind": "status"})

    assert "must leave a member" in _errors(flow)


def test_retry_action_is_only_for_an_edge_back_to_the_same_member():
    assert "self-loops" in _errors(_with_edge(_flow(), "s1", action={"max_retries": 2}))

    flow = _flow()
    flow["edges"].append({"id": "again", "from": "big", "to": "big", "kind": "status",
                          "action": {"max_retries": 2, "retry_delay_sec": 0.5, "cooldown_sec": 30}})
    validate_flow_config(flow, MEMBERS)


def test_route_edges_must_not_form_a_cycle():
    flow = _flow()
    flow["nodes"].append({"id": "r2", "type": "router", "router": "round_robin"})
    flow["edges"] += [
        {"id": "c1", "from": "r", "to": "r2", "kind": "route",
         "when": {"conditions": [{"field": "stream", "op": "==", "value": True}]}},
        {"id": "c2", "from": "r2", "to": "r", "kind": "route"},
    ]

    assert "cycle" in _errors(flow)


def test_default_target_must_be_a_node():
    assert "default_target" in _errors(_flow(default_target="nowhere"))


def test_unknown_fields_on_an_edge_are_rejected():
    assert _errors(_with_edge(_flow(), "e0", colour="red"))


@pytest.mark.parametrize("node", [
    {"id": "x", "type": "mcp"},
    {"id": "x", "type": "router", "router": "telepathy"},
], ids=["mcp-node", "unknown-router"])
def test_node_kinds_this_gateway_does_not_have_are_rejected(node):
    flow = _flow()
    flow["nodes"].append(node)

    assert _errors(flow)


# --- rule router --------------------------------------------------------------

def test_rule_router_needs_exactly_one_else_edge():
    assert "exactly one else edge" in _errors(_with_edge(_flow(), "e2", when=None))


def test_rule_edge_is_either_conditional_or_else():
    both = {"else": True, "conditions": [{"field": "stream", "op": "==", "value": True}]}

    assert "both else and conditional" in _errors(_with_edge(_flow(), "e2", when=both))
    assert "needs conditions or else" in _errors(_with_edge(_flow(), "e1", when={}))


@pytest.mark.parametrize("condition, fragment", [
    ({"field": "has_vision", "op": ">", "value": True}, "invalid for field"),
    ({"field": "username", "op": ">=", "value": "a"}, "invalid for field"),
    ({"field": "username", "op": "in", "value": "alice"}, "requires a list"),
], ids=["bool-compare", "text-compare", "in-without-list"])
def test_rule_condition_must_suit_its_field(condition, fragment):
    assert fragment in _errors(_with_edge(_flow(), "e1", when={"conditions": [condition]}))


def test_rule_condition_on_an_unknown_field_is_rejected():
    when = {"conditions": [{"field": "plan", "op": "==", "value": "pro"}]}

    assert _errors(_with_edge(_flow(), "e1", when=when))


# --- score router -------------------------------------------------------------

def _score_flow(**router_fields):
    router = {"id": "r", "type": "router", "router": "score", "score_metric": "latency"}
    router.update(router_fields)
    return {
        "nodes": [{"id": "in", "type": "entry"}, router,
                  {"id": "a", "type": "member", "member_id": 1},
                  {"id": "b", "type": "member", "member_id": 2}],
        "edges": [{"id": "e0", "from": "in", "to": "r", "kind": "route"},
                  {"id": "e1", "from": "r", "to": "a", "kind": "route"},
                  {"id": "e2", "from": "r", "to": "b", "kind": "route"}],
    }


def test_score_router_compares_its_members_by_a_metric():
    for metric in ("latency", "load", "error_rate", "cost"):
        validate_flow_config(_score_flow(score_metric=metric), MEMBERS)


def test_score_router_needs_a_metric_and_plain_edges_to_members():
    assert "score_metric" in _errors(_score_flow(score_metric=None))
    assert "unconditional" in _errors(_with_edge(_score_flow(), "e1", when={"else": True}))

    flow = _score_flow()
    flow["nodes"].append({"id": "r2", "type": "router", "router": "round_robin"})
    flow["edges"].append({"id": "e3", "from": "r", "to": "r2", "kind": "route"})
    assert "must target a member" in _errors(flow)

    flow = _score_flow()
    flow["edges"] = flow["edges"][:1]
    assert "at least one outgoing edge" in _errors(flow)


# --- weighted / canary --------------------------------------------------------

@pytest.mark.parametrize("kind", ["weighted", "canary"])
def test_weighted_split_needs_a_positive_total(kind):
    flow = _score_flow(router=kind, score_metric=None)
    flow = _with_edge(_with_edge(flow, "e1", when={"weight": 0}), "e2", when={"weight": 0})

    assert "weights must sum > 0" in _errors(flow)
    validate_flow_config(_with_edge(flow, "e1", when={"weight": 90}), MEMBERS)


# --- activation and upkeep ----------------------------------------------------

def test_flow_can_be_used_once_a_member_is_reachable_from_the_entry():
    assert has_reachable_member(_flow()) is True

    orphaned = _flow()
    orphaned["edges"] = [e for e in orphaned["edges"] if e["id"] != "e0"]
    assert has_reachable_member(orphaned) is False
    assert has_reachable_member({"nodes": [], "edges": []}) is False


def test_deleting_a_member_removes_its_node_edges_and_default():
    cleaned = scrub_member_from_flow(_flow(), member_id=2)

    assert [n["id"] for n in cleaned["nodes"]] == ["in", "r", "big"]
    assert [e["id"] for e in cleaned["edges"]] == ["e0", "e1"]
    assert cleaned["default_target"] is None


def test_deleting_an_unrelated_member_leaves_the_flow_alone():
    flow = _flow()

    assert scrub_member_from_flow(flow, member_id=3) == flow



# --- content and semantic routers ---------------------------------------------

CATEGORIES = {"code", "legal"}


def _category_flow(router="content", **router_fields):
    node = {"id": "r", "type": "router", "router": router}
    node.update(router_fields)
    return {
        "nodes": [{"id": "in", "type": "entry"}, node,
                  {"id": "a", "type": "member", "member_id": 1},
                  {"id": "b", "type": "member", "member_id": 2},
                  {"id": "c", "type": "member", "member_id": 3}],
        "edges": [{"id": "e0", "from": "in", "to": "r", "kind": "route"},
                  {"id": "e1", "from": "r", "to": "a", "kind": "route", "when": {"category": "code"}},
                  {"id": "e2", "from": "r", "to": "b", "kind": "route", "when": {"category": "legal"}},
                  {"id": "e3", "from": "r", "to": "c", "kind": "route"}],
    }


def _category_errors(flow, categories=CATEGORIES, has_router_model=True):
    with pytest.raises(FlowValidationError) as exc:
        validate_flow_config(flow, MEMBERS, category_names=categories, has_router_model=has_router_model)
    return " | ".join(exc.value.errors)


@pytest.mark.parametrize("router", ["content", "semantic"])
def test_category_router_sends_each_category_down_its_own_edge(router):
    model = validate_flow_config(_category_flow(router), MEMBERS, category_names=CATEGORIES, has_router_model=True)

    assert [e.when.category if e.when else None for e in model.edges] == [None, "code", "legal", None]


@pytest.mark.parametrize("router", ["content", "semantic"])
def test_category_router_needs_the_group_to_define_categories(router):
    assert "categories" in _category_errors(_category_flow(router), categories=set())


def test_edge_for_a_category_the_group_does_not_have_is_rejected():
    flow = _with_edge(_category_flow(), "e1", when={"category": "poetry"})

    assert "unknown category 'poetry'" in _category_errors(flow)


def test_category_router_has_at_most_one_edge_for_everything_else():
    flow = _with_edge(_category_flow(), "e2", when=None)

    assert "more than one default edge" in _category_errors(flow)


def test_content_router_needs_a_classifier_model_from_the_node_or_the_group():
    assert "classifier model" in _category_errors(_category_flow(), has_router_model=False)

    validate_flow_config(_category_flow(router_model="tiny-llm"), MEMBERS,
                         category_names=CATEGORIES, has_router_model=False)


def test_semantic_router_needs_no_classifier_and_takes_a_threshold():
    validate_flow_config(_category_flow("semantic", semantic_threshold=0.6), MEMBERS,
                         category_names=CATEGORIES, has_router_model=False)

    assert "semantic_threshold" in _category_errors(_category_flow("semantic", semantic_threshold=1.5))


def test_category_on_an_edge_of_another_kind_of_router_is_rejected():
    flow = _with_edge(_flow(), "e2", when={"else": True, "category": "code"})

    with pytest.raises(FlowValidationError) as exc:
        validate_flow_config(flow, MEMBERS, category_names=CATEGORIES, has_router_model=True)
    assert "category" in " | ".join(exc.value.errors)

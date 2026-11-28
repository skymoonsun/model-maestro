"""Routing a group request through the group's flow.

The glue between the pure flow engine (``app.flow_executor``) and the running
gateway: it gathers what the engine needs (the request's signals, node
metrics, cooldowns), turns a router's kind into an edge choice, and keeps the
position of a request in the flow so that a failure can continue from there.

That position travels in the request body under ``_flow_state`` (keys that
start with ``_`` never reach a node):

    {"group", "member_node_id", "self_attempts": {edge id: n},
     "visited": [member node ids], "hops", "default_used",
     "labels": {router node id: category or null}}

When a group is nested in another, the OUTERMOST group that picked through a
flow owns the state: its flow governs failover for the whole request.

A ``content`` or ``semantic`` router needs a model's answer before it can
choose (``app.content_routing``). The model is asked when the walk reaches
the router, once per request: the answer is kept in ``labels`` and reused
when a failure sends the request through the router again.
"""

import itertools
import logging
import random
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

from app.flow_executor import (
    GiveUp,
    GoTo,
    MarkCooldown,
    RetrySelf,
    UseDefault,
    eval_conditions,
    expand_codes,
    get_cooled_pairs,
    next_after_status,
    set_cooldown,
    walk_routes,
)
from app import content_routing, routing_trace
from app.config import get_settings
from app.flow_schema import FlowConfigModel, FlowEdgeModel, FlowNodeModel
from app.routing_context import RoutingContext, build_routing_context

logger = logging.getLogger(__name__)

STATE_KEY = "_flow_state"
AUTH_KEY = "_auth"

_NODE_METRICS = {"latency": "avg_response_time_ms", "load": "active_requests", "error_rate": "error_rate"}
_CATEGORY_ROUTERS = ("content", "semantic")

# What a request was classified as, per router node of the flow; None = no category.
Labels = Dict[str, Optional[str]]

# Position of every round-robin router, per (group, router node).
_round_robin: Dict[Tuple[str, str], "itertools.count[int]"] = {}


@dataclass(frozen=True)
class FlowStep:
    """What the flow says after a failure.

    ``handled`` is False when the request is not the flow's to fail over (it
    was not picked through this group's flow); the caller then uses the
    group's ordinary fallback. When it is True, ``model`` is the member to try
    next — after ``delay_sec`` — or None when the flow gives up.
    """
    handled: bool
    model: Optional[str] = None
    delay_sec: float = 0.0


async def _node_signals() -> Tuple[Dict[int, Dict[str, Any]], Dict[int, str]]:
    """Current load and health of every node; empty when they cannot be read."""
    try:
        from app.database import async_session_maker
        from app.repositories.node_repository import NodeLoadMetricRepository, NodeRepository

        async with async_session_maker() as session:
            loads = await NodeLoadMetricRepository(session).get_all_loads()
            nodes = await NodeRepository(session).list_active()
        return loads, {node.id: node.health_status for node in nodes}
    except Exception as exc:  # noqa: BLE001 — a score router then sees every member as equal
        logger.warning(f"[Flow] node metrics unavailable: {exc}")
        return {}, {}


def _needs_node_signals(flow: FlowConfigModel) -> bool:
    return any(n.type == "router" and n.router == "score" and n.score_metric in _NODE_METRICS for n in flow.nodes)


def _has_cooldowns(flow: FlowConfigModel) -> bool:
    return any(e.action is not None and e.action.cooldown_sec > 0 for e in flow.edges)


def _has_vision(request_data: Dict[str, Any]) -> bool:
    for message in request_data.get("messages") or []:
        if not isinstance(message, dict):
            continue
        if message.get("images"):
            return True
        content = message.get("content")
        if isinstance(content, list) and any(
            isinstance(part, dict) and part.get("type") in ("image_url", "image") for part in content
        ):
            return True
    return False


async def _context(flow: FlowConfigModel, request_data: Dict[str, Any], model_requested: str) -> RoutingContext:
    loads, health = await _node_signals() if _needs_node_signals(flow) else ({}, {})
    auth = request_data.get(AUTH_KEY) if isinstance(request_data.get(AUTH_KEY), dict) else {}
    return build_routing_context(
        request_data=request_data,
        model_requested=model_requested,
        username=auth.get("username"),
        has_vision=_has_vision(request_data),
        node_loads=loads,
        node_health=health,
    )


def _member_nodes(flow: FlowConfigModel) -> List[FlowNodeModel]:
    return [n for n in flow.nodes if n.type == "member" and n.member_id is not None]


async def _unusable(
    group: str, flow: FlowConfigModel, manager: Any
) -> Tuple[Set[str], Set[Tuple[int, Optional[int]]], Dict[int, List[int]]]:
    """Member nodes that cannot take a request now, with the cooldown facts behind it.

    A member is unusable when it is not an active member of the group, when
    it is cooling as a whole, or when every node it is tied to is cooling.
    """
    preferred: Dict[int, List[int]] = {}
    inactive: Set[str] = set()
    for node in _member_nodes(flow):
        member = manager.member_by_id(group, node.member_id)
        if member is None:
            inactive.add(node.id)
            continue
        preferred[node.member_id] = list(manager.preferred_node_ids_for_member(member) or [])

    cooled: Set[Tuple[int, Optional[int]]] = set()
    if _has_cooldowns(flow):
        pairs = [(member_id, None) for member_id in preferred]
        pairs += [(member_id, node_id) for member_id, nodes in preferred.items() for node_id in nodes]
        cooled = await get_cooled_pairs(group, pairs)

    skip = set(inactive)
    for node in _member_nodes(flow):
        nodes = preferred.get(node.member_id) or []
        if (node.member_id, None) in cooled or (nodes and all((node.member_id, n) in cooled for n in nodes)):
            skip.add(node.id)
    return skip, cooled, preferred


class _NeedsLabel(Exception):
    """A walk reached a content / semantic router whose category is not known yet."""

    def __init__(self, router: FlowNodeModel):
        self.router = router
        super().__init__(router.id)


async def _classify(
    group: str, router: FlowNodeModel, request_data: Dict[str, Any], manager: Any, record: bool
) -> Optional[str]:
    """The category a content / semantic router sees in the request, or None."""
    settings = get_settings()
    routing = manager.routing_settings(group) or {}
    categories = routing.get("categories") or []
    timeout = float(settings.content_router_timeout_sec)
    score: Optional[float] = None
    if router.router == "content":
        model = router.router_model or routing.get("router_model")
        label = await content_routing.classify_by_content(model, categories, request_data, timeout)
    else:
        model = router.router_model or settings.routing_embed_model
        found = await content_routing.classify_by_meaning(
            model, categories, request_data, timeout, threshold=router.semantic_threshold)
        label, score = found if found is not None else (None, None)
    if record:
        step: Dict[str, Any] = {"router": router.id, "kind": router.router, "model": model, "label": label}
        if score is not None:
            step["score"] = round(score, 4)
        routing_trace.add("classify", **step)
    logger.info(f"[Flow] group '{group}': {router.router} router '{router.id}' -> {label or 'no category'}")
    return label


def _chooser(group: str, flow: FlowConfigModel, ctx: RoutingContext, manager: Any, labels: Optional[Labels] = None):
    """How each kind of router picks among its outgoing edges.

    A choice is remembered for as long as the chooser lives: a walk that had
    to stop for a category is done again, and a random or round-robin router
    passed on the way must not decide a second time.
    """
    by_id = {n.id: n for n in flow.nodes}
    known: Labels = labels if labels is not None else {}
    decided: Dict[Tuple[str, Tuple[str, ...]], Optional[FlowEdgeModel]] = {}

    def metric(edge: FlowEdgeModel, name: str) -> float:
        target = by_id.get(edge.to)
        member = manager.member_by_id(group, target.member_id) if target is not None else None
        if member is None:
            return float("inf")
        if name == "cost":
            cost = getattr(member, "cost_per_1m", None)
            return float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else float("inf")
        # A member is as good as its best node.
        values = [
            getattr(ctx.node_snapshot[node_id], _NODE_METRICS[name])
            for node_id in (manager.preferred_node_ids_for_member(member) or [])
            if node_id in ctx.node_snapshot
        ]
        return float(min(values)) if values else float("inf")

    def pick(router: FlowNodeModel, edges: List[FlowEdgeModel]) -> Optional[FlowEdgeModel]:
        kind = router.router
        if kind in _CATEGORY_ROUTERS:
            if router.id not in known:
                raise _NeedsLabel(router)
            label = known[router.id]
            for edge in edges:
                if label is not None and edge.when and edge.when.category == label:
                    return edge
            # No category, or its edge is spent: the edge for everything else,
            # and failing that whatever is left — some member beats none.
            return next((e for e in edges if not (e.when and e.when.category)), edges[0])
        if kind == "rule":
            for edge in edges:
                if edge.when and edge.when.conditions and eval_conditions(edge.when.conditions, ctx):
                    return edge
            return next((e for e in edges if e.when and e.when.else_), None)
        if kind == "score":
            return min(edges, key=lambda e: metric(e, router.score_metric or "cost"))
        if kind in ("weighted", "canary"):
            weights = [max((e.when.weight or 0) if e.when else 0, 0) for e in edges]
            if sum(weights) <= 0:
                return None  # only weightless edges are left: they are never taken
            return random.choices(edges, weights=weights, k=1)[0]
        if kind == "round_robin":
            turn = next(_round_robin.setdefault((group, router.id), itertools.count()))
            return edges[turn % len(edges)]
        return edges[0]

    def choose(router: FlowNodeModel, edges: List[FlowEdgeModel]) -> Optional[FlowEdgeModel]:
        asked = (router.id, tuple(edge.id for edge in edges))
        if asked not in decided:
            decided[asked] = pick(router, edges)  # not remembered when it stops for a category
        return decided[asked]

    return choose


async def _walk(
    group: str,
    flow: FlowConfigModel,
    ctx: RoutingContext,
    manager: Any,
    request_data: Dict[str, Any],
    labels: Labels,
    *,
    start: Optional[str] = None,
    skip: Set[str] = frozenset(),
    record: bool = True,
) -> Optional[Tuple[FlowNodeModel, List[str]]]:
    """Walk the flow to a usable member, fetching a category whenever a router needs one.

    The walk cannot wait for a model, so it stops at such a router; the
    category is fetched into ``labels`` and the walk is done again.
    """
    choose = _chooser(group, flow, ctx, manager, labels)
    for _ in range(len(flow.nodes) + 1):  # each round settles one more router
        try:
            return walk_routes(flow, choose, start=start, skip_member_node_ids=skip)
        except _NeedsLabel as need:
            labels[need.router.id] = await _classify(group, need.router, request_data, manager, record)
    return None


async def pick_initial(
    group: str, flow: FlowConfigModel, request_data: Optional[Dict[str, Any]], manager: Any
) -> Optional[Any]:
    """The member the flow sends this request to, or None when it leads to no usable member.

    On success the position is recorded in ``request_data`` for failover —
    unless an outer group already recorded its own.
    """
    request_data = request_data if isinstance(request_data, dict) else {}
    # Only the outermost group owns the failover state and the trace.
    owns_request = STATE_KEY not in request_data
    try:
        ctx = await _context(flow, request_data, group)
        if owns_request:
            routing_trace.begin(group, "flow", ctx.username, ctx.snapshot())
        skip, _, _ = await _unusable(group, flow, manager)
        labels: Labels = {}
        found = await _walk(group, flow, ctx, manager, request_data, labels, skip=skip, record=owns_request)
    except Exception as exc:  # noqa: BLE001 — a flow must never fail a request by itself
        logger.warning(f"[Flow] group '{group}': the flow could not be evaluated: {exc}")
        if owns_request:
            routing_trace.add("degrade", reason=f"the flow could not be evaluated: {exc}")
        return None
    if found is None:
        logger.warning(f"[Flow] group '{group}': no usable member can be reached")
        if owns_request:
            routing_trace.add("degrade", reason="no usable member can be reached")
        return None

    node, path = found
    member = manager.member_by_id(group, node.member_id)
    if owns_request:
        request_data[STATE_KEY] = {
            "group": group, "member_node_id": node.id, "self_attempts": {},
            "visited": [node.id], "hops": len(path), "default_used": False,
            **({"labels": labels} if labels else {}),
        }
        routing_trace.add("pick", path=path, model=member.model_display_name)
    logger.info(f"[Flow] group '{group}': {' -> '.join(path)} ({member.model_display_name})")
    return member


async def next_step(
    group: str,
    flow: FlowConfigModel,
    request_data: Dict[str, Any],
    status: int,
    failed_node_id: Optional[int],
    manager: Any,
) -> FlowStep:
    """Where the request goes after the member it is on failed with ``status``."""
    state = request_data.get(STATE_KEY) if isinstance(request_data, dict) else None
    if not isinstance(state, dict) or state.get("group") != group or not state.get("member_node_id"):
        return FlowStep(handled=False)

    try:
        skip, cooled, preferred = await _unusable(group, flow, manager)
        visited: Set[str] = set(state.get("visited") or [])
        decisions = next_after_status(
            flow, state["member_node_id"], status, failed_node_id,
            self_attempts=state.setdefault("self_attempts", {}),
            visited_member_node_ids=visited | skip,
            hops=int(state.get("hops") or 0),
            default_used=bool(state.get("default_used")),
            cooled=cooled,
            member_preferred=preferred,
        )
        ctx: Optional[RoutingContext] = None
        labels: Labels = state["labels"] if isinstance(state.get("labels"), dict) else {}
        for decision in decisions:
            if isinstance(decision, MarkCooldown):
                await set_cooldown(group, decision.member_id, decision.node_id, decision.seconds)
                routing_trace.add("cooldown", member_id=decision.member_id, node_id=decision.node_id,
                                  seconds=decision.seconds)
                continue
            if isinstance(decision, RetrySelf):
                state["self_attempts"][decision.edge_id] = decision.attempt
                state["hops"] = int(state.get("hops") or 0) + 1
                current = next((n for n in flow.nodes if n.id == state["member_node_id"]), None)
                member = manager.member_by_id(group, current.member_id) if current is not None else None
                if member is None:
                    routing_trace.add("give_up", status=status)
                    return FlowStep(handled=True)
                routing_trace.add("retry", status=status, edge=decision.edge_id,
                                  model=member.model_display_name, attempt=decision.attempt,
                                  delay_sec=decision.delay_sec)
                return FlowStep(handled=True, model=member.model_display_name, delay_sec=decision.delay_sec)
            if isinstance(decision, GiveUp):
                routing_trace.add("give_up", status=status)
                return FlowStep(handled=True)

            # GoTo a node, or the default target: a member is taken as it is,
            # a router is walked from there with this request's own signals.
            if isinstance(decision, UseDefault):
                state["default_used"] = True
                target = flow.default_target
            elif isinstance(decision, GoTo):
                target = decision.node_id
            else:
                continue
            if ctx is None:
                ctx = await _context(flow, request_data, group)
            took_default = isinstance(decision, UseDefault)
            found = await _walk(
                group, flow, ctx, manager, request_data, labels, start=target, skip=visited | skip)
            if found is None and isinstance(decision, GoTo) and flow.default_target \
                    and not state.get("default_used"):
                state["default_used"] = True
                took_default = True
                found = await _walk(
                    group, flow, ctx, manager, request_data, labels,
                    start=flow.default_target, skip=visited | skip,
                )
            if labels:
                state["labels"] = labels
            if found is None:
                routing_trace.add("give_up", status=status)
                return FlowStep(handled=True)
            node, path = found
            member = manager.member_by_id(group, node.member_id)
            state["member_node_id"] = node.id
            state["visited"] = list(state.get("visited") or []) + [node.id]
            state["hops"] = int(state.get("hops") or 0) + len(path)
            if isinstance(decision, GoTo) and not took_default:
                routing_trace.add("goto", status=status, edge=decision.matched_edge_id, tier=decision.tier,
                                  codes=decision.matched_codes, path=path, model=member.model_display_name)
            else:
                routing_trace.add("default", status=status, path=path, model=member.model_display_name)
            return FlowStep(handled=True, model=member.model_display_name)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[Flow] group '{group}': failover could not be evaluated: {exc}")
    routing_trace.add("give_up", status=status)
    return FlowStep(handled=True)


def handles_status(flow: Optional[FlowConfigModel], status: int) -> bool:
    """Does the flow have a status edge that answers to this status?

    An edge without codes answers to every failure. This is what makes a
    status that is not failover-eligible by default eligible for a flow group.
    """
    if flow is None:
        return False
    for edge in flow.edges:
        if edge.kind != "status":
            continue
        codes = edge.when.codes if edge.when else None
        if not codes or status in expand_codes(codes):
            return True
    return False

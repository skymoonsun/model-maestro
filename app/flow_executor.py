"""Evaluating a flow: the first pick, and what to do after a failure.

Everything here is pure except the two cooldown helpers at the bottom, which
talk to Redis. A flow is validated when it is saved (``app.flow_schema``); this
module assumes a valid ``FlowConfigModel`` and only adds runtime guards.
"""

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from app.flow_schema import RULE_FIELDS, FlowConfigModel, FlowEdgeModel, FlowNodeModel

# A request never follows more than this many nodes, on the way in or across
# failovers: a bound against a graph that would keep it travelling.
MAX_HOPS = 10


# --- decisions after a failure ------------------------------------------------

@dataclass(frozen=True)
class RetrySelf:
    """Try the same member again (``attempt`` counts from 1), after ``delay_sec``."""
    edge_id: str
    delay_sec: float
    attempt: int


@dataclass(frozen=True)
class GoTo:
    """Continue at another node. Only ``node_id`` identifies the decision; the
    rest says why it was taken and is left out of comparisons."""
    node_id: str
    matched_edge_id: Optional[str] = field(default=None, compare=False)
    tier: Optional[str] = field(default=None, compare=False)  # "scoped" | "any"
    matched_codes: Optional[List[Any]] = field(default=None, compare=False)


@dataclass(frozen=True)
class MarkCooldown:
    """Stop offering this member (on this node, or everywhere when ``node_id`` is None) for a while."""
    member_id: int
    node_id: Optional[int]
    seconds: int


@dataclass(frozen=True)
class UseDefault:
    """Continue at the flow's ``default_target``."""


@dataclass(frozen=True)
class GiveUp:
    """The flow has nowhere left to go."""


# --- rule conditions ----------------------------------------------------------

def _get(obj: Any, key: str, default: Any = None) -> Any:
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def eval_condition(condition: Any, ctx: Any) -> bool:
    """Does one rule condition hold for this request?

    Never raises: without a context, for an unknown field or for a comparison
    the types do not allow, the answer is no.
    """
    if ctx is None:
        return False
    name, op, value = _get(condition, "field"), _get(condition, "op"), _get(condition, "value")
    if name not in RULE_FIELDS:
        return False
    actual = getattr(ctx, name, None)
    try:
        if op == "==":
            return actual == value
        if op == "in":
            return isinstance(value, (list, tuple)) and actual in value
        if actual is None:
            return False
        if op == ">":
            return actual > value
        if op == "<":
            return actual < value
        if op == ">=":
            return actual >= value
        if op == "<=":
            return actual <= value
    except TypeError:
        return False
    return False


def eval_conditions(conditions: Optional[Iterable[Any]], ctx: Any) -> bool:
    """Do ALL the conditions hold? No conditions means yes."""
    return all(eval_condition(condition, ctx) for condition in (conditions or []))


def expand_codes(codes: Optional[Iterable[Any]]) -> Set[int]:
    """Status codes of a status edge, with ``4xx`` / ``5xx`` spelled out."""
    out: Set[int] = set()
    for code in codes or []:
        if code == "4xx":
            out.update(range(400, 500))
        elif code == "5xx":
            out.update(range(500, 600))
        else:
            out.add(int(code))
    return out


# --- the first pick -----------------------------------------------------------

def _node(cfg: FlowConfigModel, node_id: str) -> Optional[FlowNodeModel]:
    return next((n for n in cfg.nodes if n.id == node_id), None)


def _route_out(cfg: FlowConfigModel, node_id: str) -> List[FlowEdgeModel]:
    return [e for e in cfg.edges if e.kind == "route" and e.from_ == node_id]


Chooser = Callable[[FlowNodeModel, List[FlowEdgeModel]], Optional[FlowEdgeModel]]


def walk_routes(
    cfg: FlowConfigModel,
    choose: Chooser,
    *,
    start: Optional[str] = None,
    skip_member_node_ids: Iterable[str] = (),
    _hops: int = 0,
) -> Optional[Tuple[FlowNodeModel, List[str]]]:
    """Follow route edges from ``start`` (default: the entry) to a usable member.

    ``choose(router, edges)`` picks among a router's outgoing edges; it is
    asked again, without the edge it picked, when that branch leads to no
    usable member, and may return None to give up on the router.

    Returns:
        ``(member_node, path)`` — ``path`` holds the node ids that led there —
        or None when no usable member can be reached.
    """
    skipped = set(skip_member_node_ids)
    current = _node(cfg, start) if start else next((n for n in cfg.nodes if n.type == "entry"), None)
    if current is None or _hops > MAX_HOPS:
        return None
    if current.type == "member":
        return None if current.id in skipped else (current, [current.id])

    remaining = _route_out(cfg, current.id)
    while remaining:
        edge = choose(current, remaining) if current.type == "router" else remaining[0]
        if edge is None:
            return None
        remaining = [e for e in remaining if e.id != edge.id]
        found = walk_routes(cfg, choose, start=edge.to, skip_member_node_ids=skipped, _hops=_hops + 1)
        if found is not None:
            node, tail = found
            return node, [current.id] + tail
    return None


# --- after a failure ----------------------------------------------------------

def _matching_status_edges(
    cfg: FlowConfigModel, member_node_id: str, status: int, failed_node_id: Optional[int]
) -> Tuple[Optional[FlowEdgeModel], List[Tuple[FlowEdgeModel, str]]]:
    """``(self_edge, others)`` for a member that failed with ``status``.

    An edge scoped to the node that failed is more specific than one for any
    node. Specificity ORDERS the candidates, it does not exclude: scoped edges
    come first, then the general ones (document order within each), so when
    every scoped target is unusable the walk falls through to the general
    rules. An edge without codes answers to any status.
    """
    scoped: List[FlowEdgeModel] = []
    general: List[FlowEdgeModel] = []
    for edge in cfg.edges:
        if edge.kind != "status" or edge.from_ != member_node_id:
            continue
        codes = edge.when.codes if edge.when else None
        if codes and status not in expand_codes(codes):
            continue
        scope = edge.when.node_scope if edge.when else "any"
        if scope == "any":
            general.append(edge)
        elif failed_node_id is not None and failed_node_id in scope:
            scoped.append(edge)
    self_edge = next((e for e in scoped if e.to == e.from_), None) \
        or next((e for e in general if e.to == e.from_), None)
    others = [(e, "scoped") for e in scoped if e.to != e.from_] \
        + [(e, "any") for e in general if e.to != e.from_]
    return self_edge, others


def _usable(
    cfg: FlowConfigModel,
    node_id: str,
    visited: Set[str],
    cooled: Set[Tuple[int, Optional[int]]],
    member_preferred: Dict[int, List[int]],
) -> bool:
    node = _node(cfg, node_id)
    if node is None:
        return False
    if node.type != "member":
        return True  # a router can always be entered; its members are filtered by the walk
    if node_id in visited or (node.member_id, None) in cooled:
        return False
    preferred = member_preferred.get(node.member_id) or []
    return not (preferred and all((node.member_id, n) in cooled for n in preferred))


def next_after_status(
    cfg: FlowConfigModel,
    member_node_id: str,
    status: int,
    failed_node_id: Optional[int],
    *,
    self_attempts: Dict[str, int],
    visited_member_node_ids: Set[str],
    hops: int,
    default_used: bool,
    cooled: Set[Tuple[int, Optional[int]]],
    member_preferred: Optional[Dict[int, List[int]]] = None,
) -> List[Any]:
    """What to do after the member at ``member_node_id`` failed with ``status``.

    In order: retry the same member while its self edge allows (then mark a
    cooldown, if one is configured); go to the first usable target of a
    matching status edge; use the default target, once; give up.

    Returns:
        The decisions to carry out, in order. The last one is always a
        ``RetrySelf``, ``GoTo``, ``UseDefault`` or ``GiveUp``; a
        ``MarkCooldown`` may come before it.
    """
    if hops >= MAX_HOPS:
        return [GiveUp()]

    self_edge, others = _matching_status_edges(cfg, member_node_id, status, failed_node_id)
    decisions: List[Any] = []

    if self_edge is not None:
        action = self_edge.action
        done = self_attempts.get(self_edge.id, 0)
        if done < (action.max_retries if action else 1):
            return [RetrySelf(edge_id=self_edge.id, delay_sec=action.retry_delay_sec if action else 0.0,
                              attempt=done + 1)]
        if action and action.cooldown_sec > 0:
            member = _node(cfg, member_node_id)
            decisions.append(MarkCooldown(
                member_id=member.member_id, node_id=failed_node_id, seconds=action.cooldown_sec))

    for edge, tier in others:
        if _usable(cfg, edge.to, visited_member_node_ids, cooled, member_preferred or {}):
            codes = list(edge.when.codes) if (edge.when and edge.when.codes) else None
            decisions.append(GoTo(node_id=edge.to, matched_edge_id=edge.id, tier=tier, matched_codes=codes))
            return decisions

    decisions.append(UseDefault() if (cfg.default_target and not default_used) else GiveUp())
    return decisions


# --- cooldowns (the only I/O) -------------------------------------------------

def flow_cooldown_key(group: str, member_id: int, node_id: Optional[int]) -> str:
    return f"flow_cd:{group}:{member_id}:{node_id if node_id is not None else 'any'}"


async def get_cooled_pairs(
    group: str, member_node_pairs: Iterable[Tuple[int, Optional[int]]]
) -> Set[Tuple[int, Optional[int]]]:
    """Which ``(member_id, node_id)`` pairs of a group are cooling down right now.

    Never raises: without Redis nothing is cooling, and routing goes on.
    """
    from app import redis as redis_module

    manager = redis_module.redis_manager
    if manager is None:
        return set()
    cooled: Set[Tuple[int, Optional[int]]] = set()
    try:
        for member_id, node_id in member_node_pairs:
            if await manager.exists(flow_cooldown_key(group, member_id, node_id)):
                cooled.add((member_id, node_id))
    except Exception:  # noqa: BLE001
        return set()
    return cooled


async def set_cooldown(group: str, member_id: int, node_id: Optional[int], seconds: int) -> None:
    """Start a cooldown. Never raises."""
    from app import redis as redis_module

    manager = redis_module.redis_manager
    if manager is None:
        return
    try:
        await manager.set(flow_cooldown_key(group, member_id, node_id), 1, expire=seconds)
    except Exception:  # noqa: BLE001
        pass

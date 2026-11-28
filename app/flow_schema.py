"""The ``flow`` strategy of a model group: its graph, and what may be saved.

A flow decides which member of a group serves a request:

    {"nodes": [{"id", "type": "entry" | "router" | "member", ...}],
     "edges": [{"id", "from", "to", "kind": "route" | "status", "when", "action"}],
     "default_target": node id or null}

- ``route`` edges lead from the entry through routers to a member. They must
  form a DAG. A router picks one of its outgoing edges by its kind: ``rule``
  (conditions on the request), ``score`` (best member by a live metric),
  ``weighted`` / ``canary`` (random split), ``round_robin``, or by what the
  request is about — ``content`` (a classifier model names one of the group's
  categories) and ``semantic`` (embeddings find the nearest one).
- ``status`` edges leave a member and say where to go when it fails with a
  given status. An edge back to the same member retries it, with an
  ``action`` (how often, how long to wait, how long to cool it down after).
- ``default_target`` is the last resort when no status edge leads anywhere.

Pure module: no DB, Redis or HTTP. The graph is evaluated by ``app.flow_executor``.
"""

from typing import Any, Dict, Iterable, List, Literal, Optional, Set, Union

from pydantic import BaseModel, ConfigDict, Field

# What a rule condition can look at, and how each kind of value may be compared.
RULE_FIELDS = {
    "input_chars": "int", "message_count": "int",
    "has_vision": "bool", "has_tools": "bool", "stream": "bool",
    "username": "str",
}
_OPS_BY_TYPE = {"int": {">", "<", ">=", "<=", "=="}, "bool": {"=="}, "str": {"==", "in"}}


class FlowValidationError(ValueError):
    """A flow that cannot be saved; ``errors`` lists every reason."""

    def __init__(self, errors: List[str]):
        self.errors = errors
        super().__init__("; ".join(errors))


class FlowConditionModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: Literal["input_chars", "message_count", "has_vision", "has_tools", "stream", "username"]
    op: Literal[">", "<", ">=", "<=", "==", "in"]
    value: Union[int, bool, str, List[str]]


class FlowEdgeWhen(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    # content / semantic router: the category this edge is for. One edge of
    # such a router may leave it out: that is the edge for everything else.
    category: Optional[str] = None
    weight: Optional[int] = None  # weighted / canary share
    # status edge: which statuses it answers to (empty = any failure) ...
    codes: Optional[List[Union[int, Literal["4xx", "5xx"]]]] = None
    # ... and on which nodes of the member ("any" or a list of node ids)
    node_scope: Union[Literal["any"], List[int]] = "any"
    conditions: Optional[List[FlowConditionModel]] = None  # rule router: all must hold
    else_: bool = Field(default=False, alias="else")  # rule router: taken when nothing else matches


class FlowEdgeAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_retries: int = 1
    retry_delay_sec: float = 0.0
    cooldown_sec: int = 0


class FlowNodeModel(BaseModel):
    model_config = ConfigDict(extra="allow")  # an editor may keep x/y positions here
    id: str
    type: Literal["entry", "router", "member"]
    router: Optional[Literal[
        "rule", "score", "weighted", "canary", "round_robin", "content", "semantic",
    ]] = None
    member_id: Optional[int] = None
    score_metric: Optional[Literal["latency", "load", "error_rate", "cost"]] = None
    # content router: the classifier model; semantic router: the embedding
    # model. Left out, the group's router model (content) or the gateway's
    # default embedding model (semantic) is used.
    router_model: Optional[str] = None
    # semantic router: the least similarity that still counts as a match.
    semantic_threshold: Optional[float] = None


class FlowEdgeModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")
    id: str
    from_: str = Field(alias="from")
    to: str
    kind: Literal["route", "status"]
    when: Optional[FlowEdgeWhen] = None
    action: Optional[FlowEdgeAction] = None


class FlowConfigModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    nodes: List[FlowNodeModel]
    edges: List[FlowEdgeModel]
    default_target: Optional[str] = None


def _has_route_cycle(model: FlowConfigModel) -> bool:
    edges = [(e.from_, e.to) for e in model.edges if e.kind == "route"]
    indegree: Dict[str, int] = {node: 0 for pair in edges for node in pair}
    following: Dict[str, List[str]] = {}
    for source, target in edges:
        indegree[target] += 1
        following.setdefault(source, []).append(target)
    queue = [node for node, degree in indegree.items() if degree == 0]
    reached = 0
    while queue:
        node = queue.pop()
        reached += 1
        for target in following.get(node, []):
            indegree[target] -= 1
            if indegree[target] == 0:
                queue.append(target)
    return reached != len(indegree)


def validate_flow_config(
    cfg: Dict[str, Any],
    member_ids: Set[int],
    category_names: Iterable[str] = (),
    has_router_model: bool = False,
) -> FlowConfigModel:
    """Check a flow before it is saved.

    Args:
        cfg: the flow as the client sent it.
        member_ids: ids of the group's members; member nodes must name one.
        category_names: names of the group's content categories; a content or
            semantic router needs them, and its edges must use them.
        has_router_model: whether the group names a classifier model, which a
            content router falls back to when it names none itself.

    Raises:
        FlowValidationError: with every problem found, not just the first.
    """
    try:
        model = FlowConfigModel.model_validate(cfg)
    except Exception as exc:  # a pydantic ValidationError, reported like our own
        raise FlowValidationError([str(exc)])

    errors: List[str] = []
    categories = set(category_names or ())
    by_id = {n.id: n for n in model.nodes}
    if len(by_id) != len(model.nodes):
        errors.append("node ids must be unique")
    entries = [n for n in model.nodes if n.type == "entry"]
    if len(entries) != 1:
        errors.append(f"exactly one entry node required (found {len(entries)})")

    for node in model.nodes:
        if node.type == "router" and node.router is None:
            errors.append(f"router node '{node.id}' missing router type")
        if node.type == "member":
            if node.member_id is None:
                errors.append(f"member node '{node.id}' missing member_id")
            elif node.member_id not in member_ids:
                errors.append(f"member node '{node.id}' references unknown member_id {node.member_id}")

    for edge in model.edges:
        source, target = by_id.get(edge.from_), by_id.get(edge.to)
        if source is None or target is None:
            errors.append(f"edge '{edge.id}' references unknown node")
            continue
        if edge.kind == "route" and source.type not in ("entry", "router"):
            errors.append(f"route edge '{edge.id}' must leave entry/router, not {source.type}")
        if edge.kind == "status" and source.type != "member":
            errors.append(f"status edge '{edge.id}' must leave a member node")
        if edge.action is not None and edge.from_ != edge.to:
            errors.append(f"action on edge '{edge.id}' is only allowed on self-loops")
        if edge.when and edge.when.category is not None and not (
            edge.kind == "route" and source.type == "router" and source.router in ("content", "semantic")
        ):
            errors.append(f"edge '{edge.id}': category is only for edges leaving a content or semantic router")

    for node in model.nodes:
        if node.type != "router":
            continue
        outgoing = [e for e in model.edges if e.from_ == node.id and e.kind == "route"]

        if node.router in ("weighted", "canary"):
            total = sum((e.when.weight or 0) for e in outgoing if e.when)
            if outgoing and total <= 0:
                errors.append(f"{node.router} router '{node.id}' outgoing weights must sum > 0")

        elif node.router == "rule":
            else_edges = [e for e in outgoing if e.when and e.when.else_]
            if len(else_edges) != 1:
                errors.append(
                    f"rule router '{node.id}' must have exactly one else edge (found {len(else_edges)})")
            for edge in outgoing:
                is_else = bool(edge.when and edge.when.else_)
                conditions = (edge.when.conditions or []) if edge.when else []
                if is_else and conditions:
                    errors.append(f"rule edge '{edge.id}' cannot be both else and conditional")
                if not is_else and not conditions:
                    errors.append(f"rule edge '{edge.id}' needs conditions or else")
                for condition in conditions:
                    if condition.op not in _OPS_BY_TYPE[RULE_FIELDS[condition.field]]:
                        errors.append(
                            f"rule edge '{edge.id}': op '{condition.op}' invalid for field '{condition.field}'")
                    if condition.op == "in" and not isinstance(condition.value, list):
                        errors.append(f"rule edge '{edge.id}': 'in' requires a list value")

        elif node.router in ("content", "semantic"):
            if not categories:
                errors.append(f"{node.router} router '{node.id}' requires the group to define content categories")
            if node.router == "content" and not node.router_model and not has_router_model:
                errors.append(
                    f"content router '{node.id}' needs a classifier model: set router_model on the node or the group")
            if node.semantic_threshold is not None and not -1.0 <= node.semantic_threshold <= 1.0:
                errors.append(f"semantic router '{node.id}': semantic_threshold must be between -1 and 1")
            if not outgoing:
                errors.append(f"{node.router} router '{node.id}' needs at least one outgoing edge")
            defaults = 0
            for edge in outgoing:
                category = edge.when.category if edge.when else None
                if category is None:
                    defaults += 1
                elif categories and category not in categories:
                    errors.append(f"route edge '{edge.id}' uses unknown category '{category}'")
            if defaults > 1:
                errors.append(
                    f"{node.router} router '{node.id}' has more than one default edge (an edge without a category)")

        elif node.router == "score":
            if node.score_metric is None:
                errors.append(f"score router '{node.id}' requires score_metric")
            if not outgoing:
                errors.append(f"score router '{node.id}' needs at least one outgoing edge")
            for edge in outgoing:
                if edge.when and (edge.when.conditions or edge.when.else_):
                    errors.append(f"score edge '{edge.id}' must be unconditional")
                target = by_id.get(edge.to)
                if target is not None and target.type != "member":
                    errors.append(f"score edge '{edge.id}' must target a member node")

    if _has_route_cycle(model):
        errors.append("route edges must form a DAG (cycle detected)")
    if model.default_target is not None and model.default_target not in by_id:
        errors.append(f"default_target '{model.default_target}' is not a node id")

    if errors:
        raise FlowValidationError(errors)
    return model


def has_reachable_member(cfg: Dict[str, Any]) -> bool:
    """Can a member be reached from the entry over route edges?

    A half-built flow may be saved, but a group can only USE the flow strategy
    once it leads somewhere.
    """
    nodes = {n["id"]: n for n in cfg.get("nodes", [])}
    entry = next((n["id"] for n in cfg.get("nodes", []) if n.get("type") == "entry"), None)
    if entry is None:
        return False
    following: Dict[str, List[str]] = {}
    for edge in cfg.get("edges", []):
        if edge.get("kind") == "route":
            following.setdefault(edge["from"], []).append(edge["to"])
    stack, seen = [entry], set()
    while stack:
        node_id = stack.pop()
        if node_id in seen:
            continue
        seen.add(node_id)
        if nodes.get(node_id, {}).get("type") == "member":
            return True
        stack.extend(following.get(node_id, []))
    return False


def scrub_member_from_flow(cfg: Dict[str, Any], member_id: int) -> Dict[str, Any]:
    """The flow without a deleted member: its node, every edge touching it, and a default that pointed at it."""
    nodes = cfg.get("nodes", [])
    dead = {n["id"] for n in nodes if n.get("type") == "member" and n.get("member_id") == member_id}
    if not dead:
        return cfg
    out = dict(cfg)
    out["nodes"] = [n for n in nodes if n["id"] not in dead]
    out["edges"] = [e for e in cfg.get("edges", []) if e.get("from") not in dead and e.get("to") not in dead]
    if out.get("default_target") in dead:
        out["default_target"] = None
    return out

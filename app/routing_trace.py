"""A record of how a group request was routed: the path a flow took and why.

One trace per request, held in a ContextVar like the attempt trail. Routing
adds a step for every decision (the first pick, each retry, cooldown and
hand-over, giving up); when the request ends the trace is written to
``routing_traces`` in the background. A request that no flow touched leaves
no trace.

Nothing here may fail a request: recording is skipped outside a request, a
trace stops growing at ``MAX_STEPS``, and storing never raises.
"""

import asyncio
import logging
from contextvars import ContextVar
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

MAX_STEPS = 100

# Step types that mean "a member was tried".
_ATTEMPT_STEPS = ("pick", "retry", "goto", "default")

# Old traces are pruned once in this many inserts, not on every one.
_PRUNE_EVERY = 100
_inserts = 0

_current: ContextVar[Optional[Dict[str, Any]]] = ContextVar("maestro_routing_trace", default=None)


def start() -> None:
    """Open an empty trace at the start of a request."""
    _current.set({"begun": False, "finished": False, "steps": []})


def begin(group: str, strategy: str, username: Optional[str], context: Dict[str, Any]) -> None:
    """Say which group is routing this request. The outermost group that says so owns the trace."""
    trace = _current.get()
    if trace is None or trace["begun"] or trace["finished"]:
        return
    trace.update(begun=True, group_name=group, strategy=strategy, username=username, context=context)


def add(kind: str, /, **fields: Any) -> None:
    """Record one routing decision. ``kind`` is positional-only so that a step may carry a field of that name."""
    trace = _current.get()
    if trace is None or not trace["begun"] or trace["finished"] or len(trace["steps"]) >= MAX_STEPS:
        return
    trace["steps"].append({"type": kind, **fields})


def steps() -> list:
    """The decisions recorded so far for the current request."""
    trace = _current.get()
    return list(trace["steps"]) if trace else []


def context() -> Optional[Dict[str, Any]]:
    """What the routing group saw of the current request, once a group has begun the trace."""
    trace = _current.get()
    return trace.get("context") if trace and trace["begun"] else None


def finish(status_code: Optional[int], duration_ms: Optional[int] = None) -> None:
    """Close the request's trace and store it. Only the first call has an effect."""
    trace = _current.get()
    if trace is None or not trace["begun"] or trace["finished"]:
        return
    trace["finished"] = True
    recorded = trace["steps"]
    row = {
        "group_name": trace["group_name"],
        "strategy": trace["strategy"],
        "username": trace["username"],
        "status_code": status_code,
        "outcome": "ok" if status_code is not None and status_code < 400 else "error",
        "selected_model": next((s["model"] for s in reversed(recorded) if s.get("model")), None),
        "attempts": sum(1 for s in recorded if s.get("type") in _ATTEMPT_STEPS),
        "duration_ms": duration_ms,
        "context": trace["context"],
        "path": recorded,
    }
    try:
        asyncio.get_running_loop().create_task(_store(row))
    except RuntimeError:  # no running loop: nothing to store with
        pass


async def _store(row: Dict[str, Any]) -> None:
    try:
        await _persist(row)
    except Exception as exc:  # noqa: BLE001 — a trace is a convenience
        logger.debug(f"[RoutingTrace] could not be stored: {exc}")


async def _persist(row: Dict[str, Any]) -> None:
    """Write one trace; now and then also drop the ones past their retention."""
    global _inserts
    from app.config import get_settings
    from app.database import async_session_maker
    from app.repositories.routing_trace_repository import RoutingTraceRepository

    async with async_session_maker() as session:
        repo = RoutingTraceRepository(session)
        await repo.insert(row)
        _inserts += 1
        if _inserts % _PRUNE_EVERY == 0:
            days = int(getattr(get_settings(), "routing_trace_retention_days", 14) or 14)
            await repo.delete_older_than(days)

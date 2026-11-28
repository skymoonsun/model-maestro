"""What a routing decision can look at: the request, and how the nodes are doing.

Pure: no I/O. The caller gathers node loads and health and passes them in.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Optional


@dataclass(frozen=True)
class NodeSignals:
    """A node's state at the moment the request arrived."""

    health_status: str
    active_requests: int
    avg_response_time_ms: int
    error_rate: float


@dataclass
class RoutingContext:
    """The request as flow rules see it, plus a snapshot of the nodes."""

    input_chars: int
    message_count: int
    has_vision: bool
    has_tools: bool
    stream: bool
    model_requested: str
    username: Optional[str]
    node_snapshot: Dict[int, NodeSignals] = field(default_factory=dict)
    started_at: Optional[datetime] = None

    def snapshot(self) -> Dict[str, Any]:
        """Plain data, safe to store as JSON."""
        return {
            "input_chars": self.input_chars,
            "message_count": self.message_count,
            "has_vision": self.has_vision,
            "has_tools": self.has_tools,
            "stream": self.stream,
            "model_requested": self.model_requested,
            "username": self.username,
            "node_snapshot": {
                str(node_id): {
                    "health_status": s.health_status,
                    "active_requests": s.active_requests,
                    "avg_response_time_ms": s.avg_response_time_ms,
                    "error_rate": s.error_rate,
                }
                for node_id, s in self.node_snapshot.items()
            },
            "started_at": self.started_at.isoformat() if self.started_at else None,
        }

    @classmethod
    def from_snapshot(cls, data: Dict[str, Any]) -> "RoutingContext":
        """The context a ``snapshot()`` was taken from."""
        return cls(
            input_chars=data.get("input_chars", 0),
            message_count=data.get("message_count", 0),
            has_vision=data.get("has_vision", False),
            has_tools=data.get("has_tools", False),
            stream=data.get("stream", False),
            model_requested=data.get("model_requested", ""),
            username=data.get("username"),
            node_snapshot={
                int(node_id): NodeSignals(
                    value.get("health_status", "unknown"),
                    value.get("active_requests", 0),
                    value.get("avg_response_time_ms", 0),
                    value.get("error_rate", 0.0),
                )
                for node_id, value in (data.get("node_snapshot") or {}).items()
            },
            started_at=datetime.fromisoformat(data["started_at"]) if data.get("started_at") else None,
        )


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            part.get("text", "") for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


def build_routing_context(
    *,
    request_data: Dict[str, Any],
    model_requested: str,
    username: Optional[str],
    has_vision: bool,
    node_loads: Dict[int, Dict[str, Any]],
    node_health: Dict[int, str],
    started_at: Optional[datetime] = None,
) -> RoutingContext:
    """Read the signals out of a request body and the current node state."""
    messages = request_data.get("messages") or []
    snapshot: Dict[int, NodeSignals] = {}
    for node_id, load in (node_loads or {}).items():
        snapshot[int(node_id)] = NodeSignals(
            health_status=(node_health or {}).get(int(node_id), "unknown"),
            active_requests=load.get("active_requests", 0) or 0,
            avg_response_time_ms=load.get("avg_response_time_ms", 0) or 0,
            error_rate=load.get("error_rate", 0.0) or 0.0,
        )
    return RoutingContext(
        input_chars=sum(len(_text_of(m.get("content"))) for m in messages if isinstance(m, dict)),
        message_count=len(messages),
        has_vision=has_vision,
        has_tools=bool(request_data.get("tools") or request_data.get("tool_choice")),
        stream=bool(request_data.get("stream", False)),
        model_requested=model_requested,
        username=username,
        node_snapshot=snapshot,
        started_at=started_at or datetime.now(timezone.utc),
    )

"""What the gateway learns about a request while serving it, for the request's log row.

The row is written at the very end, far from where these facts turn up: the
group the request was addressed to is known when it is resolved, the node
that served it when an attempt succeeds, the provider's cached-token count
when the usage block is read. Each place notes its fact here; the logger
reads them back.

Per request, like the attempt trail: ``proxy_request`` opens it. The facts
live in one dict that every context copy shares, so a streamed response —
produced after ``proxy_request`` returned — still sees them.
"""

from contextvars import ContextVar
from typing import Any, Dict, Optional

_current: ContextVar[Optional[Dict[str, Any]]] = ContextVar("maestro_request_facts", default=None)


def start() -> None:
    """Forget the previous request's facts."""
    _current.set({})


def note(**facts: Any) -> None:
    """Remember facts about the current request; a None value is ignored."""
    current = _current.get()
    if current is None:
        return
    current.update({name: value for name, value in facts.items() if value is not None})


def get(name: str, default: Any = None) -> Any:
    """A fact noted earlier for the current request."""
    current = _current.get()
    return current.get(name, default) if current else default


def note_usage(usage: Any) -> None:
    """Remember what a provider's ``usage`` block says beyond the token totals."""
    from app.pricing import cached_tokens_from_usage

    cached = cached_tokens_from_usage(usage)
    if cached is not None:
        note(cached_tokens=cached)

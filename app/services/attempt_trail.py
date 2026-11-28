"""The path a request tried: which model failed on which node, and why.

When a request falls through several nodes and group members, the client used
to see only the error of the LAST attempt — the original cause (say, a 429 on
the first node) was lost, and the final message could name a model the caller
never asked for.

Every failed attempt leaves an entry here. When the final error covers more
than one attempt, a short summary is appended to its message. Type, code and
status are untouched, so client-side error parsing keeps working.

The trail is a per-request list held in a ContextVar. Each HTTP request runs
in its own task, so the list is never shared between requests. Outside a
request (``start()`` not called) nothing is recorded.
"""

from contextvars import ContextVar
from typing import Any, Dict, List, Optional

from app.upstream_urls import norm_base_for_match

_MAX_ENTRIES = 16
_MAX_SUMMARY = 700

_trail_ctx: ContextVar[Optional[List[Dict[str, Any]]]] = ContextVar("maestro_attempt_trail", default=None)
# base_url (host part) -> node name, learned as nodes are selected. An upstream
# error only knows the address; the summary should show the node's NAME.
_names_ctx: ContextVar[Optional[Dict[str, str]]] = ContextVar("maestro_attempt_node_names", default=None)


def _host(url: Optional[str]) -> str:
    return (url or "?").split("://", 1)[-1].rstrip("/")


def _name_key(url: Optional[str]) -> str:
    # The failing attempt knows an address recovered from the request URL,
    # which may lack the version segment of the node's stored base_url.
    return _host(norm_base_for_match(url))


def start() -> None:
    """Open a new, empty trail at the start of a request."""
    _trail_ctx.set([])
    _names_ctx.set({})


def entries() -> List[Dict[str, Any]]:
    """The attempts recorded so far for the current request."""
    return list(_trail_ctx.get() or [])


def _add(entry: Dict[str, Any]) -> None:
    trail = _trail_ctx.get()
    if trail is None or len(trail) >= _MAX_ENTRIES:
        return
    trail.append(entry)


def note_node(base_url: Optional[str], name: Optional[str]) -> None:
    """Remember a node's name for the address it was selected at."""
    names = _names_ctx.get()
    if names is not None and base_url and name:
        names[_name_key(base_url)] = name


# Provider errors that mean "this account has no credit / quota / billing".
# Most arrive as 400/401/403 (Anthropic answers 400 invalid_request_error when
# credit runs out), so failover logic that only looks at the status code takes
# them for a broken request and never moves on. The failure belongs to the
# ACCOUNT: the same request works on another node or model.
_ACCOUNT_LEVEL_MARKERS = (
    "credit balance is too low",     # Anthropic
    "insufficient_quota",            # OpenAI
    "exceeded your current quota",   # OpenAI
    "insufficient credits",          # OpenRouter and similar
    "requires more credits",         # OpenRouter
    "payment required",
    "plans & billing",
    "billing details",
    "billing_not_active",
)


def is_account_level_failure(status: Optional[int], detail: Optional[str]) -> bool:
    """Does the error belong to the account (credit/quota/billing), not the request? 402 always does."""
    if status == 402:
        return True
    if status not in (400, 401, 403) or not detail:
        return False
    text = str(detail).lower()
    return any(marker in text for marker in _ACCOUNT_LEVEL_MARKERS)


def record_upstream(model: Optional[str], host: Optional[str], status: Optional[int], reason: Optional[str]) -> None:
    """Record one failed upstream attempt."""
    where = (_names_ctx.get() or {}).get(_name_key(host), _host(host))
    _add({
        "kind": "upstream",
        "model": model,
        "where": where,
        "status": status,
        "reason": " ".join((reason or "").split())[:120],
        "account_level": is_account_level_failure(status, reason),
    })


def last_failure_is_account_level() -> bool:
    """Is the LAST attempt on the trail an account-level upstream failure?

    The failover decision is taken right after that attempt.
    """
    trail = _trail_ctx.get() or []
    return bool(trail) and trail[-1].get("kind") == "upstream" and bool(trail[-1].get("account_level"))


def _fmt(entry: Dict[str, Any]) -> str:
    head = f"{entry['model']} @ {entry['where']}" if entry.get("model") else str(entry.get("where"))
    reason = f" ({entry['reason']})" if entry.get("reason") else ""
    return f"{head} → {entry.get('status')}{reason}"


def summary(trail: Optional[List[Dict[str, Any]]] = None) -> Optional[str]:
    """One-line summary when there was more than one attempt, else ``None``.

    Identical attempts (same model + place + outcome, as happens when a group
    chain goes around a second time) are written once, in first-seen order,
    with a "×N" count.
    """
    trail = entries() if trail is None else trail
    if len(trail) < 2:
        return None
    counts: Dict[str, int] = {}
    for entry in trail:
        text = _fmt(entry)
        counts[text] = counts.get(text, 0) + 1
    parts = [text + (f" ×{n}" if n > 1 else "") for text, n in counts.items()]
    out = "Tried: " + "; ".join(parts)
    return out if len(out) <= _MAX_SUMMARY else out[: _MAX_SUMMARY - 1] + "…"


def with_summary(message: str, trail: Optional[List[Dict[str, Any]]] = None) -> str:
    """``message`` with the summary appended, unless there is none or it is already there."""
    s = summary(trail)
    if not s or s in (message or ""):
        return message
    return f"{message} {s}" if message else s


def annotate_error_body(body: Dict[str, Any]) -> Dict[str, Any]:
    """Add the summary to an ``{"error": {"message": ...}}`` body (a copy, not in place)."""
    err = body.get("error") if isinstance(body, dict) else None
    if not isinstance(err, dict) or err.get("attempts") is not None:
        return body
    trail = entries()
    s = summary(trail)
    if not s:
        return body
    return {
        **body,
        "error": {**err, "message": with_summary(str(err.get("message") or ""), trail), "attempts": trail},
    }

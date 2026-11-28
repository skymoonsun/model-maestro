"""Keeps node credentials out of admin API responses and audit logs.

A node stores an API key, AWS credentials, OAuth tokens and free-form headers
that often carry auth material. None of that may leave the gateway through
the admin API or be copied into ``audit_logs``.

Responses carry ``MASKED_VALUE`` where a secret is stored, plus ``*_set``
flags. The mask is accepted back on update and means "unchanged", so an edit
form that was saved without touching a secret field keeps the stored secret.
"""

from typing import Any, Dict, Mapping, Optional

MASKED_VALUE = "••••••••"

NODE_SECRET_FIELDS = ("api_key", "aws_secret_key", "aws_session_token", "oauth_tokens")

# Keys inside the oauth_tokens dict that are credentials; the rest
# (expires_in, token_type, scope, obtained_at) is metadata the UI displays.
_OAUTH_SECRET_KEYS = ("access_token", "refresh_token", "id_token")

_SENSITIVE_HEADER_NAMES = frozenset({
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "xi-api-key",
    "api-key",
    "x-goog-api-key",
})

_SENSITIVE_HEADER_MARKERS = (
    "token", "secret", "password", "apikey", "api-key", "api_key", "auth", "session", "cookie",
)


def is_sensitive_header(name: str) -> bool:
    """True when a header name looks like it carries a credential."""
    lowered = str(name).strip().lower()
    return lowered in _SENSITIVE_HEADER_NAMES or any(marker in lowered for marker in _SENSITIVE_HEADER_MARKERS)


def mask_secret(value: Any) -> Optional[str]:
    """The mask when a secret is stored, ``None`` when it is not."""
    return MASKED_VALUE if value else None


def unmask_secret(value: Optional[str]) -> Optional[str]:
    """Incoming secret from a client: the mask means "not provided"."""
    return None if value == MASKED_VALUE else value


def mask_headers(headers: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """Copy of ``headers`` with the values of credential-bearing headers masked."""
    if headers is None:
        return None
    return {
        key: (MASKED_VALUE if value and is_sensitive_header(key) else value)
        for key, value in headers.items()
    }


def restore_masked_headers(
    incoming: Optional[Mapping[str, Any]],
    existing: Optional[Mapping[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Resolve masked values in client-supplied headers against the stored ones.

    A masked value is replaced by the stored value of the same header
    (case-insensitive); a masked header that is not stored is dropped.
    """
    if incoming is None:
        return None
    previous = {str(key).lower(): value for key, value in (existing or {}).items()}
    restored: Dict[str, Any] = {}
    for key, value in incoming.items():
        if value == MASKED_VALUE:
            kept = previous.get(str(key).lower())
            if kept is not None:
                restored[key] = kept
            continue
        restored[key] = value
    return restored


def mask_oauth_tokens(tokens: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """Copy of an OAuth token dict with the tokens themselves masked."""
    if not tokens:
        return None
    return {
        key: (MASKED_VALUE if value and key in _OAUTH_SECRET_KEYS else value)
        for key, value in tokens.items()
    }


def restore_masked_oauth_tokens(
    incoming: Optional[Mapping[str, Any]],
    existing: Optional[Mapping[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Resolve masked tokens in a client-supplied OAuth dict against the stored one."""
    if incoming is None:
        return None
    previous = existing or {}
    restored: Dict[str, Any] = {}
    for key, value in incoming.items():
        if value == MASKED_VALUE:
            if previous.get(key) is not None:
                restored[key] = previous[key]
            continue
        restored[key] = value
    return restored


def redact_node_changes(changes: Mapping[str, Any]) -> Dict[str, Any]:
    """Copy of a node change-set that is safe to store in the audit log."""
    redacted = dict(changes)
    for field in NODE_SECRET_FIELDS:
        if redacted.get(field) is not None:
            redacted[field] = MASKED_VALUE
    if isinstance(redacted.get("headers"), Mapping):
        redacted["headers"] = mask_headers(redacted["headers"])
    return redacted


def redact_node_payload(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """Copy of a node dict with secrets masked and ``*_set`` flags added."""
    public = dict(payload)
    for field in ("api_key", "aws_secret_key", "aws_session_token"):
        public[f"{field}_set"] = bool(payload.get(field))
        public[field] = mask_secret(payload.get(field))
    public["oauth_tokens_set"] = bool(payload.get("oauth_tokens"))
    public["oauth_tokens"] = mask_oauth_tokens(payload.get("oauth_tokens"))
    public["headers"] = mask_headers(payload.get("headers"))
    return public


def _iso(value: Any) -> Optional[str]:
    return value.isoformat() if value else None


def stored_node_fields(node: Any) -> Dict[str, Any]:
    """A node row as a dict of its STORED columns, secrets included.

    Not safe to return from the API: pass it through ``redact_node_payload``
    (or use ``public_node_fields``). For a node that uses a vault credential
    the secret columns are empty; ``credential_id`` says where its key lives.
    """
    scoped_models = getattr(node, "scoped_models", None)
    auto_cookie_refresh = getattr(node, "auto_cookie_refresh", None)
    return {
        "id": node.id,
        "name": node.name,
        "base_url": node.base_url,
        "api_key": getattr(node, "api_key", None),
        "priority": node.priority,
        "weight": node.weight,
        "is_active": node.is_active,
        "node_type": node.node_type,
        "warmup_enabled": node.warmup_enabled,
        "auto_sync_enabled": node.auto_sync_enabled,
        "code": getattr(node, "code", None),
        "health_status": node.health_status,
        "last_health_check": _iso(getattr(node, "last_health_check", None)),
        "created_at": _iso(getattr(node, "created_at", None)),
        "updated_at": _iso(getattr(node, "updated_at", None)),
        "headers": getattr(node, "headers", None),
        "oauth_tokens": getattr(node, "oauth_tokens", None),
        "project_id": getattr(node, "project_id", None),
        "aws_secret_key": getattr(node, "aws_secret_key", None),
        "aws_region": getattr(node, "aws_region", None),
        "aws_session_token": getattr(node, "aws_session_token", None),
        "bedrock_auth_mode": getattr(node, "bedrock_auth_mode", None),
        "scoped_models": scoped_models if scoped_models is not None else False,
        "auto_cookie_refresh": auto_cookie_refresh if auto_cookie_refresh is not None else False,
        "service_key": getattr(node, "service_key", None),
        "credential_id": getattr(node, "credential_id", None),
    }


def public_node_fields(node: Any) -> Dict[str, Any]:
    """Response fields for a node row, with every credential masked."""
    return redact_node_payload(stored_node_fields(node))

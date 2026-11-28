"""Where a node's secrets come from: its vault credential, or its own row.

``resolve_node_secrets`` is the single place that answers "which key, which
AWS credentials, which OAuth tokens does this node use". A node that points
at a credential (``credential_id``) takes them from the decrypted credential;
a node without one keeps using the columns on its own row, exactly as before
the vault existed.

Everything that talks to a node — routing, health checks, model discovery,
warm-up, the provider-specific proxies — goes through here, so a credential
can be replaced in one place and every node using it follows.
"""

import json
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional

from app.ai_services import get_service
from app.crypto import SecretDecryptionError, decrypt_secret, encrypt_secret

_ANTHROPIC_VERSION = "2023-06-01"


class CredentialUnavailable(Exception):
    """A node's credential cannot be used: it is disabled or its secret cannot be read."""


@dataclass
class ResolvedSecrets:
    """The concrete secrets and address to use for one node."""

    api_key: Optional[str] = None
    aws_secret_access_key: Optional[str] = None
    aws_region: Optional[str] = None
    aws_session_token: Optional[str] = None
    base_url: Optional[str] = None
    oauth_tokens: Optional[Dict[str, Any]] = None
    project_id: Optional[str] = None
    # Google account recorded by the OAuth flow (display only, not a secret).
    oauth_email: Optional[str] = None
    # Ready-made auth headers for services that do not use a bearer token
    # (Anthropic: x-api-key + anthropic-version). When set, the key must NOT
    # also be sent as ``Authorization: Bearer``.
    auth_headers: Optional[Dict[str, str]] = None

    @property
    def bearer_key(self) -> Optional[str]:
        """The key to send as a bearer token; ``None`` when the service uses its own headers."""
        return None if self.auth_headers else self.api_key

    def headers_for(self, node_headers: Optional[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
        """The node's custom headers with the service's auth headers laid over them."""
        if not self.auth_headers:
            return node_headers
        return {**(node_headers or {}), **self.auth_headers}


def _auth_headers_for(service_key: Any, api_key: Optional[str]) -> Optional[Dict[str, str]]:
    if not api_key:
        return None
    service = get_service(service_key)
    if service is not None and service.auth_style == "x-api-key":
        return {"x-api-key": api_key, "anthropic-version": _ANTHROPIC_VERSION}
    return None


def _catalog_base_url(node: Any) -> Optional[str]:
    service = get_service(getattr(node, "service_key", None))
    return service.default_base_url if service else None


def _credential_of(node: Any, credential: Any) -> Any:
    credential_id = getattr(node, "credential_id", None)
    # A mock node answers every attribute; only a real id counts.
    if not isinstance(credential_id, int) or isinstance(credential_id, bool):
        return None
    return credential if credential is not None else getattr(node, "credential", None)


def resolve_node_secrets(node: Any, credential: Any = None) -> ResolvedSecrets:
    """Resolve the secrets and base URL to use for ``node``.

    Args:
        node: an ``OllamaNode`` row (its ``credential`` is always loaded).
        credential: the node's credential, when the caller holds it separately.

    Raises:
        CredentialUnavailable: the node's credential is disabled or its secret
            cannot be decrypted. The node must not be used; falling back to
            the columns on its row would silently send a stale key.
    """
    base_url = getattr(node, "base_url", None) or _catalog_base_url(node)
    credential = _credential_of(node, credential)

    if credential is None:
        own_key = getattr(node, "api_key", None)
        return ResolvedSecrets(
            api_key=own_key,
            auth_headers=_auth_headers_for(getattr(node, "service_key", None), own_key),
            aws_secret_access_key=getattr(node, "aws_secret_key", None),
            aws_region=getattr(node, "aws_region", None),
            aws_session_token=getattr(node, "aws_session_token", None),
            oauth_tokens=getattr(node, "oauth_tokens", None),
            project_id=getattr(node, "project_id", None),
            base_url=base_url,
        )

    label = getattr(credential, "slug", None) or getattr(credential, "id", "?")
    if getattr(credential, "is_active", True) is False:
        raise CredentialUnavailable(f"credential '{label}' is disabled")
    try:
        secret = decrypt_secret(credential.secret_encrypted)
    except SecretDecryptionError as exc:
        raise CredentialUnavailable(f"credential '{label}' could not be decrypted") from exc

    service_key = credential.service_key
    if service_key == "antigravity":
        return ResolvedSecrets(
            oauth_tokens=secret.get("oauth_tokens"),
            project_id=secret.get("project_id") or getattr(node, "project_id", None),
            oauth_email=secret.get("email"),
            base_url=base_url,
        )
    if service_key == "bedrock":
        # The api_key slot holds the Bedrock API key in API-key mode and the
        # AWS access key id in IAM mode; the proxy tells them apart by whether
        # a secret access key is present.
        return ResolvedSecrets(
            api_key=secret.get("api_key") or secret.get("access_key_id"),
            aws_secret_access_key=secret.get("secret_access_key"),
            aws_region=secret.get("region") or getattr(node, "aws_region", None),
            aws_session_token=secret.get("session_token"),
            base_url=base_url,
        )
    key = secret.get("api_key")
    return ResolvedSecrets(
        api_key=key,
        auth_headers=_auth_headers_for(service_key, key),
        base_url=base_url,
    )


def routing_node_dict(node: Any, credential: Any = None) -> Dict[str, Any]:
    """The node as the load balancer and the proxy see it, secrets resolved.

    Raises:
        CredentialUnavailable: see ``resolve_node_secrets``. Callers building a
            list of candidates skip that node instead of failing the request.
    """
    resolved = resolve_node_secrets(node, credential)
    return {
        "node_id": node.id,
        "node_name": node.name,
        "base_url": resolved.base_url or node.base_url,
        "api_key": resolved.bearer_key,
        "node_type": getattr(node, "node_type", "ollama"),
        "priority": node.priority,
        "weight": node.weight,
        "health_status": node.health_status,
        "headers": resolved.headers_for(node.headers),
        "oauth_tokens": resolved.oauth_tokens,
        "project_id": resolved.project_id,
        "scoped_models": node.scoped_models,
    }


def upstream_auth_headers(
    bearer_key: Optional[str], headers: Optional[Mapping[str, Any]]
) -> Dict[str, Any]:
    """Request headers that authenticate against a node.

    For the callers that build their own request instead of going through the
    proxy (model metadata sync, warm-up, model pull): the node's headers —
    already carrying any service-specific auth headers — plus the bearer key.
    """
    out: Dict[str, Any] = dict(headers or {})
    if bearer_key:
        out["Authorization"] = f"Bearer {bearer_key}"
    return out


def headers_to_persist(
    updated: Optional[Mapping[str, Any]],
    node_headers: Optional[Mapping[str, Any]],
    auth_headers: Optional[Mapping[str, Any]],
) -> Optional[Dict[str, Any]]:
    """What to store on the node after a call handed back refreshed headers.

    The call was made with the credential's auth headers laid over the node's
    own; those must not be copied into ``nodes.headers``, where they would sit
    in plaintext and outlive the credential. A header the node already had
    under the same name keeps its stored value.
    """
    if not updated:
        return None
    if not auth_headers:
        return dict(updated)
    injected = {str(key).lower() for key in auth_headers}
    original = {str(key).lower(): (key, value) for key, value in (node_headers or {}).items()}
    persisted: Dict[str, Any] = {}
    for key, value in updated.items():
        lowered = str(key).lower()
        if lowered in injected:
            if lowered in original:
                original_key, original_value = original[lowered]
                persisted[original_key] = original_value
            continue
        persisted[key] = value
    return persisted


# --- shared cache -----------------------------------------------------------
# Routing node dicts are cached in Redis. They carry resolved secrets, so the
# secret-bearing fields are encrypted before they leave the process.

_SEALED_KEY = "_sealed"
_SEALED_FIELDS = ("api_key", "headers", "oauth_tokens")


def seal_routing_nodes(nodes: List[Dict[str, Any]]) -> str:
    """Serialise routing node dicts for the shared cache with their secrets encrypted."""
    out: List[Dict[str, Any]] = []
    for node in nodes:
        secrets = {name: node[name] for name in _SEALED_FIELDS if node.get(name)}
        if not secrets:
            out.append(node)
            continue
        sealed = {key: (None if key in _SEALED_FIELDS else value) for key, value in node.items()}
        sealed[_SEALED_KEY] = encrypt_secret(secrets)
        out.append(sealed)
    return json.dumps(out)


def unseal_routing_nodes(cached: Any) -> Optional[List[Dict[str, Any]]]:
    """Read back what ``seal_routing_nodes`` wrote.

    Returns ``None`` when the entry cannot be read (for instance it was sealed
    with different key material); the caller treats that as a cache miss.
    """
    try:
        nodes = json.loads(cached)
        out: List[Dict[str, Any]] = []
        for node in nodes:
            token = node.get(_SEALED_KEY) if isinstance(node, dict) else None
            if not token:
                out.append(node)
                continue
            restored = {key: value for key, value in node.items() if key != _SEALED_KEY}
            restored.update(decrypt_secret(token))
            out.append(restored)
        return out
    except (SecretDecryptionError, ValueError, TypeError, AttributeError):
        return None


async def persist_oauth_tokens(
    session: Any,
    node: Any,
    tokens: Dict[str, Any],
    project_id: Optional[str] = None,
    email: Optional[str] = None,
) -> None:
    """Write Google OAuth tokens to wherever this node keeps them.

    A node that points at a credential stores them in the credential's
    encrypted secret; any other node stores them on its own row. Exactly one
    place is written, so the two can never disagree.
    """
    credential = _credential_of(node, None)
    if credential is not None:
        from app.repositories.credential_repository import CredentialRepository

        try:
            secret = decrypt_secret(credential.secret_encrypted)
        except SecretDecryptionError:
            secret = {}
        secret["oauth_tokens"] = tokens
        if project_id:
            secret["project_id"] = project_id
        if email:
            secret["email"] = email
        await CredentialRepository(session).update(
            credential, secret_encrypted=encrypt_secret(secret)
        )
        return

    from app.repositories.node_repository import NodeRepository

    update_data: Dict[str, Any] = {"oauth_tokens": tokens}
    if project_id:
        update_data["project_id"] = project_id
    await NodeRepository(session).update(node.id, **update_data)

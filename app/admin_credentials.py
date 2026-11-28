"""Admin API for the credential vault.

A credential is a provider secret stored once, encrypted (app/crypto.py), and
pointed at by any number of nodes. Secrets are write-only: no endpoint returns
a stored value. Responses say which fields are set (``has_secret_fields``)
and nothing more.
"""

import logging
import re
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from app.ai_services import get_service, list_services, service_to_dict, validate_secret
from app.auth import verify_admin
from app.crypto import SecretDecryptionError, decrypt_secret, encrypt_secret
from app.database import async_session_maker
from app.load_balancer import load_balancer
from app.models import (
    CredentialCreate,
    CredentialNodeHealth,
    CredentialResponse,
    CredentialUpdate,
)
from app.node_manager import node_manager
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.credential_repository import CredentialRepository

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/credentials", tags=["Admin - Credentials"])

_SLUG_RE = re.compile(r"^[a-z0-9-]{1,60}$")


def _without_empty(secret: Dict[str, Any]) -> Dict[str, Any]:
    """A secret with its empty fields dropped: an empty value means "not set"."""
    return {name: value for name, value in secret.items() if value}


def _validated(service_key: str, secret: Dict[str, Any]) -> Dict[str, Any]:
    """The secret, cleaned and checked against the service's schema (400 on mismatch)."""
    cleaned = _without_empty(secret)
    try:
        validate_secret(service_key, cleaned)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return cleaned


async def _to_response(row: Any, repo: CredentialRepository) -> CredentialResponse:
    """Build the secret-free view of a credential.

    The secret is decrypted only to report which fields hold a value.
    """
    readable = True
    try:
        secret = decrypt_secret(row.secret_encrypted)
    except SecretDecryptionError:
        logger.warning("Credential %s cannot be decrypted with the current key", row.id)
        secret, readable = {}, False

    service = get_service(row.service_key)
    # A service without typed fields (Antigravity: filled in by the OAuth
    # sign-in) reports whatever the sign-in stored.
    field_names = (
        [f.name for f in service.credential_fields]
        if service and service.credential_fields
        else list(secret.keys())
    )
    return CredentialResponse(
        id=row.id,
        name=row.name,
        slug=row.slug,
        description=row.description,
        service_key=row.service_key,
        has_secret_fields={name: bool(secret.get(name)) for name in field_names},
        readable=readable,
        is_active=row.is_active,
        node_count=await repo.count_nodes(row.id),
        created_at=row.created_at.isoformat() if row.created_at else None,
        updated_at=row.updated_at.isoformat() if row.updated_at else None,
    )


async def _check_node_health(node_id: int, admin: str) -> Dict[str, Any]:
    """Run the node health-check endpoint for one node."""
    from app.admin_nodes import check_node_health

    return await check_node_health(node_id, admin=admin)


async def _recheck_nodes(node_ids: List[int], admin: str) -> List[CredentialNodeHealth]:
    """Health-check the nodes that just received a new secret, so the caller sees whether it works."""
    results: List[CredentialNodeHealth] = []
    for node_id in node_ids:
        try:
            checked = await _check_node_health(node_id, admin)
            results.append(CredentialNodeHealth(
                node_id=node_id,
                node_name=checked["node_name"],
                health_status=checked["health_status"],
                error=checked.get("error"),
            ))
        except Exception as exc:  # noqa: BLE001 — a failed check must not fail the update
            logger.warning("Health check after credential update failed for node %s: %s", node_id, exc)
            results.append(CredentialNodeHealth(
                node_id=node_id, node_name=f"#{node_id}", health_status="unknown", error=str(exc),
            ))
    return results


async def _invalidate_routing_caches() -> None:
    """Drop cached node lists: they carry the secret a node resolved to."""
    await node_manager.invalidate_cache()
    await load_balancer.invalidate_cache()


@router.get("/services")
async def list_ai_services(admin: str = Depends(verify_admin)) -> List[Dict[str, Any]]:
    """The AI-service catalog: what a node or credential can belong to, and which fields its secret has."""
    return [service_to_dict(service) for service in list_services()]


@router.post("", response_model=CredentialResponse)
async def create_credential(
    payload: CredentialCreate,
    admin: str = Depends(verify_admin),
) -> CredentialResponse:
    """Store a new credential. The secret is validated against the service and encrypted."""
    if not _SLUG_RE.match(payload.slug):
        raise HTTPException(status_code=400, detail="slug must match ^[a-z0-9-]{1,60}$")
    if get_service(payload.service_key) is None:
        raise HTTPException(status_code=400, detail=f"Unknown AI service: {payload.service_key}")
    secret = _validated(payload.service_key, payload.secret)

    async with async_session_maker() as session:
        repo = CredentialRepository(session)
        if await repo.get_by_slug(payload.slug) is not None:
            raise HTTPException(status_code=409, detail=f"slug already exists: {payload.slug}")
        row = await repo.create(
            name=payload.name,
            slug=payload.slug,
            description=payload.description,
            service_key=payload.service_key,
            secret_encrypted=encrypt_secret(secret),
        )
        await AuditLogRepository(session).create(
            action="create_credential",
            entity_type="credential",
            entity_id=str(row.id),
            details={
                "name": row.name, "slug": row.slug, "service_key": row.service_key,
                "secret_fields": sorted(secret),
            },
        )
        return await _to_response(row, repo)


@router.get("", response_model=List[CredentialResponse])
async def list_credentials(
    service_key: Optional[str] = Query(None, description="Only credentials of this AI service"),
    admin: str = Depends(verify_admin),
) -> List[CredentialResponse]:
    """List credentials, without their secrets."""
    async with async_session_maker() as session:
        repo = CredentialRepository(session)
        rows = await repo.list_by_service(service_key) if service_key else await repo.list_all()
        return [await _to_response(row, repo) for row in rows]


@router.get("/{credential_id}", response_model=CredentialResponse)
async def get_credential(
    credential_id: int,
    admin: str = Depends(verify_admin),
) -> CredentialResponse:
    """One credential, without its secret."""
    async with async_session_maker() as session:
        repo = CredentialRepository(session)
        row = await repo.get_by_id(credential_id)
        if row is None:
            raise HTTPException(status_code=404, detail="credential not found")
        return await _to_response(row, repo)


@router.patch("/{credential_id}", response_model=CredentialResponse)
async def update_credential(
    credential_id: int,
    payload: CredentialUpdate,
    admin: str = Depends(verify_admin),
) -> CredentialResponse:
    """Update a credential.

    ``secret`` is a partial patch: fields that are not sent keep their stored
    value and a field sent empty is removed. When the secret changes, the
    routing caches are dropped and every active node using the credential is
    health-checked; the result is returned as ``node_health``.
    """
    async with async_session_maker() as session:
        repo = CredentialRepository(session)
        row = await repo.get_by_id(credential_id)
        if row is None:
            raise HTTPException(status_code=404, detail="credential not found")

        fields: Dict[str, Any] = {}
        audit: Dict[str, Any] = {}
        if payload.name is not None:
            fields["name"] = audit["name"] = payload.name
        if payload.description is not None:
            fields["description"] = audit["description"] = payload.description
        if payload.is_active is not None and payload.is_active != row.is_active:
            fields["is_active"] = audit["is_active"] = payload.is_active
        if payload.secret is not None:
            try:
                current = decrypt_secret(row.secret_encrypted)
            except SecretDecryptionError:
                # Written with other key material: nothing to merge into, the
                # secret has to be entered again in full.
                current = {}
            current.update(payload.secret)
            fields["secret_encrypted"] = encrypt_secret(_validated(row.service_key, current))
            audit["secret_fields_changed"] = sorted(payload.secret)

        secret_changed = "secret_encrypted" in fields
        if fields:
            row = await repo.update(row, **fields)
            await AuditLogRepository(session).create(
                action="update_credential",
                entity_type="credential",
                entity_id=str(row.id),
                details=audit,
            )
        response = await _to_response(row, repo)
        node_ids = await repo.list_active_node_ids(credential_id) if secret_changed else []

    if secret_changed or "is_active" in fields:
        await _invalidate_routing_caches()
    if secret_changed:
        response.node_health = await _recheck_nodes(node_ids, admin)
    return response


@router.delete("/{credential_id}")
async def delete_credential(
    credential_id: int,
    admin: str = Depends(verify_admin),
) -> Dict[str, Any]:
    """Delete a credential that no node uses any more."""
    async with async_session_maker() as session:
        repo = CredentialRepository(session)
        row = await repo.get_by_id(credential_id)
        if row is None:
            raise HTTPException(status_code=404, detail="credential not found")
        count = await repo.count_nodes(credential_id)
        if count > 0:
            raise HTTPException(
                status_code=409,
                detail=f"credential is in use by {count} node(s); detach them first",
            )
        details = {"name": row.name, "slug": row.slug, "service_key": row.service_key}
        await repo.delete(row)
        await AuditLogRepository(session).create(
            action="delete_credential",
            entity_type="credential",
            entity_id=str(credential_id),
            details=details,
        )
        return {"status": "deleted", "id": credential_id}

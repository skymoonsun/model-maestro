"""Admin API for the web search provider pool.

Providers are asked in priority order (see ``app.services.search_service``).
A provider's API key is stored encrypted and is write-only: responses only
say whether one is set (``has_key``).
"""

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.auth import verify_admin
from app.crypto import encrypt_secret
from app.database import async_session_maker
from app.models_db import SearchProvider
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.search_provider_repository import SearchProviderRepository
from app.search_providers import DEFAULT_BASE_URLS, SUPPORTED_KINDS
from app.services import search_service

router = APIRouter(prefix="/admin/search", tags=["Admin - Web Search"])


class ProviderCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    kind: str
    base_url: Optional[str] = Field(default=None, max_length=500)
    api_key: Optional[str] = None
    priority: int = 0
    is_active: bool = True
    daily_cap: Optional[int] = Field(default=None, ge=1)
    monthly_cap: Optional[int] = Field(default=None, ge=1)


class ProviderUpdate(BaseModel):
    """Partial update. A field left out is unchanged; ``api_key: ""`` removes the key, a cap of null removes the cap."""

    name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    base_url: Optional[str] = Field(default=None, max_length=500)
    api_key: Optional[str] = None
    priority: Optional[int] = None
    is_active: Optional[bool] = None
    daily_cap: Optional[int] = Field(default=None, ge=1)
    monthly_cap: Optional[int] = Field(default=None, ge=1)


class ReorderRequest(BaseModel):
    ids: List[int]


class TestRequest(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    count: int = Field(default=5, ge=1, le=20)


def _response(row: SearchProvider) -> Dict[str, Any]:
    return {
        "id": row.id, "name": row.name, "kind": row.kind,
        "base_url": row.base_url, "default_base_url": DEFAULT_BASE_URLS.get(row.kind),
        "has_key": bool(row.api_key_encrypted),
        "priority": row.priority, "is_active": bool(row.is_active),
        "daily_cap": row.daily_cap, "monthly_cap": row.monthly_cap,
        "usage_day": row.usage_day, "usage_day_count": row.usage_day_count or 0,
        "usage_month": row.usage_month, "usage_month_count": row.usage_month_count or 0,
        "health_status": row.health_status, "last_error": row.last_error,
        "last_used_at": row.last_used_at.isoformat() if hasattr(row.last_used_at, "isoformat") else None,
    }


def _check_kind(kind: str) -> None:
    if kind not in SUPPORTED_KINDS:
        raise HTTPException(status_code=422, detail=f"kind must be one of: {', '.join(SUPPORTED_KINDS)}")


def _check_url(base_url: Optional[str]) -> Optional[str]:
    cleaned = (base_url or "").strip() or None
    if cleaned and not cleaned.lower().startswith(("http://", "https://")):
        raise HTTPException(status_code=422, detail="base_url must start with http:// or https://")
    return cleaned


@router.get("/providers")
async def list_providers(admin: str = Depends(verify_admin)) -> Dict[str, Any]:
    """The pool, in the order providers are asked, and the kinds that can be added."""
    async with async_session_maker() as session:
        rows = await SearchProviderRepository(session).list_all()
        return {"providers": [_response(row) for row in rows], "kinds": list(SUPPORTED_KINDS)}


@router.post("/providers", status_code=201)
async def create_provider(payload: ProviderCreate, admin: str = Depends(verify_admin)) -> Dict[str, Any]:
    """Add a provider to the pool."""
    _check_kind(payload.kind)
    name = payload.name.strip()
    base_url = _check_url(payload.base_url)
    if payload.kind == "searxng" and not base_url:
        raise HTTPException(status_code=422, detail="a searxng provider needs its instance address (base_url)")
    async with async_session_maker() as session:
        repo = SearchProviderRepository(session)
        if await repo.get_by_name(name) is not None:
            raise HTTPException(status_code=409, detail=f"A provider named '{name}' already exists")
        row = await repo.create(
            name=name, kind=payload.kind, base_url=base_url,
            api_key_encrypted=encrypt_secret({"api_key": payload.api_key}) if payload.api_key else None,
            priority=payload.priority, is_active=payload.is_active,
            daily_cap=payload.daily_cap, monthly_cap=payload.monthly_cap,
        )
        await AuditLogRepository(session).create(
            action="create_search_provider", entity_type="search_provider", entity_id=str(row.id),
            details={"name": name, "kind": payload.kind, "has_key": bool(payload.api_key)},
        )
        response = _response(row)
        await session.commit()
        return response


@router.put("/providers/reorder")
async def reorder_providers(payload: ReorderRequest, admin: str = Depends(verify_admin)) -> Dict[str, Any]:
    """Set the order providers are asked in: the first id gets the highest priority."""
    async with async_session_maker() as session:
        repo = SearchProviderRepository(session)
        known = {row.id for row in await repo.list_all()}
        if len(set(payload.ids)) != len(payload.ids) or set(payload.ids) != known:
            raise HTTPException(status_code=422, detail="ids must name every provider exactly once")
        await repo.reorder(payload.ids)
        await session.commit()
        return {"providers": [_response(row) for row in await repo.list_all()]}


@router.put("/providers/{provider_id}")
async def update_provider(
    provider_id: int, payload: ProviderUpdate, admin: str = Depends(verify_admin)
) -> Dict[str, Any]:
    """Change a provider. The key is replaced only when one is sent; an empty string removes it."""
    sent = payload.model_fields_set
    fields: Dict[str, Any] = {}
    async with async_session_maker() as session:
        repo = SearchProviderRepository(session)
        row = await repo.get(provider_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Search provider not found")
        if "name" in sent and payload.name is not None:
            name = payload.name.strip()
            other = await repo.get_by_name(name)
            if other is not None and other.id != provider_id:
                raise HTTPException(status_code=409, detail=f"A provider named '{name}' already exists")
            fields["name"] = name
        if "base_url" in sent:
            fields["base_url"] = _check_url(payload.base_url)
            if row.kind == "searxng" and not fields["base_url"]:
                raise HTTPException(status_code=422, detail="a searxng provider needs its instance address")
        if "api_key" in sent and payload.api_key is not None:
            fields["api_key_encrypted"] = encrypt_secret({"api_key": payload.api_key}) if payload.api_key else None
        for name in ("priority", "is_active"):
            if name in sent and getattr(payload, name) is not None:
                fields[name] = getattr(payload, name)
        for name in ("daily_cap", "monthly_cap"):
            if name in sent:
                fields[name] = getattr(payload, name)
        row = await repo.update(provider_id, fields)
        await AuditLogRepository(session).create(
            action="update_search_provider", entity_type="search_provider", entity_id=str(provider_id),
            details={"fields": sorted(name if name != "api_key_encrypted" else "api_key" for name in fields)},
        )
        response = _response(row)
        await session.commit()
        return response


@router.delete("/providers/{provider_id}", status_code=204)
async def delete_provider(provider_id: int, admin: str = Depends(verify_admin)) -> None:
    """Remove a provider from the pool."""
    async with async_session_maker() as session:
        if not await SearchProviderRepository(session).delete(provider_id):
            raise HTTPException(status_code=404, detail="Search provider not found")
        await AuditLogRepository(session).create(
            action="delete_search_provider", entity_type="search_provider", entity_id=str(provider_id))
        await session.commit()


@router.post("/test")
async def test_search(payload: TestRequest, admin: str = Depends(verify_admin)) -> Dict[str, Any]:
    """Run a real search through the pool (not from the cache) and say which provider answered.

    It counts against the answering provider's quota like any other search.
    """
    outcome = await search_service.search(payload.query, payload.count, use_cache=False)
    return {
        "provider": outcome.provider, "error": outcome.error, "tried": outcome.tried,
        "results": [{"title": r.title, "url": r.url, "snippet": r.snippet} for r in outcome.results],
    }

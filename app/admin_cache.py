"""Admin API for the response cache: what is in it, and emptying it.

The cache is switched on in the system settings (``cache.*``) and per model
group (``cache_enabled``, ``cache_scope``); see ``app.response_cache``. An
entry normally just expires; purging is for when stored answers are known to
be stale — after changing a system prompt, say.
"""

from typing import Any, Dict

from fastapi import APIRouter, Depends

from app import response_cache
from app.auth import verify_admin
from app.database import async_session_maker
from app.repositories.audit_log_repository import AuditLogRepository

router = APIRouter(prefix="/admin/cache", tags=["Admin - Response Cache"])


@router.get("")
async def cache_status(admin: str = Depends(verify_admin)) -> Dict[str, Any]:
    """The cache's settings and how many answers it holds."""
    settings = response_cache._settings()
    return {
        "enabled": settings["enabled"],
        "ttl_sec": settings["ttl"],
        "allow_nonzero_temperature": settings["allow_nonzero_temperature"],
        "ungrouped_enabled": settings["ungrouped_enabled"],
        "entries": await response_cache.count(),
    }


@router.delete("")
async def purge_cache(admin: str = Depends(verify_admin)) -> Dict[str, int]:
    """Delete every stored answer."""
    deleted = await response_cache.purge()
    try:
        async with async_session_maker() as session:
            await AuditLogRepository(session).create(
                action="purge_response_cache", entity_type="response_cache", details={"deleted": deleted})
            await session.commit()
    except Exception:  # noqa: BLE001 — the purge happened; an unwritten audit row must not hide that
        pass
    return {"deleted": deleted}

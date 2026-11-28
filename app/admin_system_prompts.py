"""
Admin endpoints for system prompt management.

CRUD over admin-defined system prompts that are transparently injected into
matching text-generation requests (see app/services/system_prompt_service.py).
Requires admin authentication. Every mutation invalidates the Redis cache and
writes an audit log entry.
"""

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError

from app.auth import verify_admin
from app.database import async_session_maker
from app.repositories.system_prompt_repository import (
    SystemPromptRepository,
    VALID_SCOPE_TYPES,
)
from app.repositories.system_prompt_version_repository import (
    CONTENT_FIELDS,
    SystemPromptVersionRepository,
    content_changed,
)
from app.repositories.audit_log_repository import AuditLogRepository
from app.services import prompt_conditions
from app.services.system_prompt_service import system_prompt_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/system-prompts", tags=["Admin - System Prompts"])


# ============================================================================
# Schemas
# ============================================================================

class SystemPromptCreate(BaseModel):
    scope_type: str = Field(..., description="user | model | mapping | node | group")
    scope_value: str = Field(..., min_length=1, max_length=255)
    prompt: str = Field(..., min_length=1)
    priority: int = 0
    is_active: bool = True
    description: Optional[str] = None
    conditions: Optional[Dict[str, Any]] = Field(
        None, description="Second filter on top of the scope; see app/services/prompt_conditions.py",
    )


class SystemPromptUpdate(BaseModel):
    scope_type: Optional[str] = None
    scope_value: Optional[str] = Field(None, min_length=1, max_length=255)
    prompt: Optional[str] = Field(None, min_length=1)
    priority: Optional[int] = None
    is_active: Optional[bool] = None
    description: Optional[str] = None
    # Left out = unchanged; an explicit null removes the conditions.
    conditions: Optional[Dict[str, Any]] = None


class SystemPromptReorder(BaseModel):
    ids: List[int] = Field(..., min_length=1, description="Prompt ids in desired order, first = highest priority")


class SystemPromptResponse(BaseModel):
    id: int
    scope_type: str
    scope_value: str
    prompt: str
    priority: int
    is_active: bool
    description: Optional[str] = None
    conditions: Optional[Dict[str, Any]] = None
    conditions_summary: str = ""  # the conditions in words, "" when there are none
    version: int = 1
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class SystemPromptVersionResponse(BaseModel):
    """One snapshot from a prompt's history."""
    id: int
    prompt_id: int
    version: int
    scope_type: str
    scope_value: str
    prompt: str
    priority: int
    is_active: bool
    description: Optional[str] = None
    conditions: Optional[Dict[str, Any]] = None
    conditions_summary: str = ""
    change_note: Optional[str] = None
    created_by: Optional[str] = None
    created_at: Optional[datetime] = None


def _to_response(row) -> SystemPromptResponse:
    return SystemPromptResponse(
        id=row.id,
        scope_type=row.scope_type,
        scope_value=row.scope_value,
        prompt=row.prompt,
        priority=row.priority,
        is_active=row.is_active,
        description=row.description,
        conditions=row.conditions,
        conditions_summary=prompt_conditions.describe(row.conditions),
        version=row.version or 1,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _to_version_response(row) -> SystemPromptVersionResponse:
    return SystemPromptVersionResponse(
        id=row.id,
        prompt_id=row.prompt_id,
        version=row.version,
        scope_type=row.scope_type,
        scope_value=row.scope_value,
        prompt=row.prompt,
        priority=row.priority or 0,
        is_active=row.is_active,
        description=row.description,
        conditions=row.conditions,
        conditions_summary=prompt_conditions.describe(row.conditions),
        change_note=row.change_note,
        created_by=row.created_by,
        created_at=row.created_at,
    )


def _validated_conditions(raw: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The conditions as they will be stored; 400 with the reasons when they are malformed."""
    errors = prompt_conditions.validate(raw)
    if errors:
        raise HTTPException(status_code=400, detail={"conditions": errors})
    return prompt_conditions.normalize(raw)


_CONCURRENT_EDIT = HTTPException(
    status_code=409,
    detail="The prompt was changed by someone else at the same time; reload it and try again.",
)


def _validate_scope_type(scope_type: str) -> None:
    if scope_type not in VALID_SCOPE_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid scope_type '{scope_type}'. Must be one of: {', '.join(VALID_SCOPE_TYPES)}",
        )


async def _audit(session, action: str, entity_id, details: dict, request: Request) -> None:
    audit_repo = AuditLogRepository(session)
    admin_ip = request.client.host if request and request.client else None
    await audit_repo.create(
        action=action,
        entity_type="system_prompt",
        entity_id=str(entity_id) if entity_id is not None else None,
        details=details,
        admin_ip=admin_ip,
    )


# ============================================================================
# Endpoints
# ============================================================================

@router.get("", response_model=List[SystemPromptResponse])
async def list_system_prompts(admin: str = Depends(verify_admin)):
    """List all system prompts (active and inactive)."""
    async with async_session_maker() as session:
        repo = SystemPromptRepository(session)
        rows = await repo.list_all()
        return [_to_response(r) for r in rows]


@router.put("/reorder", response_model=List[SystemPromptResponse])
async def reorder_system_prompts(
    body: SystemPromptReorder,
    request: Request,
    admin: str = Depends(verify_admin),
):
    """
    Reorder prompts by drag-and-drop: ``ids`` in desired order (first = highest).

    Reuses the group's existing priority values (sorted desc) when they are
    distinct, so cross-scope priority relationships are preserved; otherwise
    assigns a fresh descending sequence (len-1 .. 0).
    """
    async with async_session_maker() as session:
        repo = SystemPromptRepository(session)
        rows = await repo.get_by_ids(body.ids)
        if len(rows) != len(set(body.ids)):
            raise HTTPException(status_code=404, detail="One or more prompts not found")

        current = sorted((r.priority or 0 for r in rows), reverse=True)
        if len(set(current)) == len(current):
            new_priorities = current  # keep the same value set, permuted
        else:
            new_priorities = list(range(len(rows) - 1, -1, -1))

        mapping = {pid: new_priorities[i] for i, pid in enumerate(body.ids)}
        await repo.set_priorities(mapping)
        await _audit(session, "reorder_system_prompts", None, {"order": body.ids}, request)
        await session.commit()

        reordered = await repo.get_by_ids(body.ids)

    await system_prompt_service.invalidate_cache()
    reordered.sort(key=lambda r: body.ids.index(r.id))
    return [_to_response(r) for r in reordered]


@router.post("", response_model=SystemPromptResponse, status_code=201)
async def create_system_prompt(
    body: SystemPromptCreate,
    request: Request,
    admin: str = Depends(verify_admin),
):
    """Create a system prompt for a (scope_type, scope_value) target.

    Multiple prompts may target the same scope; they stack in priority order.
    ``conditions`` narrow it further to requests that satisfy them. The prompt
    starts at version 1, recorded as the first entry of its history.
    """
    _validate_scope_type(body.scope_type)
    conditions = _validated_conditions(body.conditions)
    async with async_session_maker() as session:
        repo = SystemPromptRepository(session)
        row = await repo.create(
            scope_type=body.scope_type,
            scope_value=body.scope_value,
            prompt=body.prompt,
            priority=body.priority,
            is_active=body.is_active,
            description=body.description,
            conditions=conditions,
        )
        await SystemPromptVersionRepository(session).snapshot(row, change_note="created", created_by=admin)
        await _audit(
            session, "create_system_prompt", row.id,
            {"scope_type": row.scope_type, "scope_value": row.scope_value}, request,
        )
        await session.commit()
        await session.refresh(row)

    await system_prompt_service.invalidate_cache()
    return _to_response(row)


@router.patch("/{prompt_id}", response_model=SystemPromptResponse)
async def update_system_prompt(
    prompt_id: int,
    body: SystemPromptUpdate,
    request: Request,
    admin: str = Depends(verify_admin),
):
    """Update fields of an existing system prompt.

    A change to the text, the target, the description or the conditions is
    recorded as a new version. Switching the prompt on or off, or changing its
    priority, is not. ``"conditions": null`` removes the conditions; leaving
    the field out keeps them.
    """
    if body.scope_type is not None:
        _validate_scope_type(body.scope_type)
    conditions_sent = "conditions" in body.model_fields_set
    conditions = _validated_conditions(body.conditions) if conditions_sent else None
    async with async_session_maker() as session:
        repo = SystemPromptRepository(session)
        versions = SystemPromptVersionRepository(session)
        row = await repo.get_by_id(prompt_id)
        if not row:
            raise HTTPException(status_code=404, detail="System prompt not found")

        content = {
            "prompt": body.prompt, "scope_type": body.scope_type,
            "scope_value": body.scope_value, "description": body.description,
        }
        new_version = content_changed(row, content) or (conditions_sent and conditions != row.conditions)
        try:
            row = await repo.update(row, priority=body.priority, is_active=body.is_active, **content)
            if conditions_sent:
                row.conditions = conditions
            if new_version:
                row.version = (row.version or 1) + 1
                await versions.snapshot(row, created_by=admin)
                await versions.prune(row.id)
            await _audit(
                session, "update_system_prompt", row.id,
                {"scope_type": row.scope_type, "scope_value": row.scope_value, "version": row.version or 1},
                request,
            )
            await session.commit()
        except IntegrityError:
            await session.rollback()
            raise _CONCURRENT_EDIT
        await session.refresh(row)

    await system_prompt_service.invalidate_cache()
    return _to_response(row)


@router.get("/{prompt_id}/versions", response_model=List[SystemPromptVersionResponse])
async def list_system_prompt_versions(prompt_id: int, admin: str = Depends(verify_admin)):
    """A prompt's history, newest first. The first entry is its live content."""
    async with async_session_maker() as session:
        if not await SystemPromptRepository(session).get_by_id(prompt_id):
            raise HTTPException(status_code=404, detail="System prompt not found")
        rows = await SystemPromptVersionRepository(session).list_for_prompt(prompt_id)
        return [_to_version_response(r) for r in rows]


@router.get("/{prompt_id}/versions/{version}", response_model=SystemPromptVersionResponse)
async def get_system_prompt_version(prompt_id: int, version: int, admin: str = Depends(verify_admin)):
    """One version from a prompt's history."""
    async with async_session_maker() as session:
        row = await SystemPromptVersionRepository(session).get(prompt_id, version)
        if not row:
            raise HTTPException(status_code=404, detail="System prompt version not found")
        return _to_version_response(row)


@router.post("/{prompt_id}/versions/{version}/restore", response_model=SystemPromptResponse)
async def restore_system_prompt_version(
    prompt_id: int,
    version: int,
    request: Request,
    admin: str = Depends(verify_admin),
):
    """Bring an earlier version's content back.

    The text, target, description and conditions of that version are copied
    onto the prompt and recorded as a NEW version, so the history only grows.
    Whether the prompt is active and its priority are not content: they stay
    as they are now.
    """
    async with async_session_maker() as session:
        repo = SystemPromptRepository(session)
        versions = SystemPromptVersionRepository(session)
        row = await repo.get_by_id(prompt_id)
        earlier = await versions.get(prompt_id, version) if row else None
        if not row or not earlier:
            raise HTTPException(status_code=404, detail="System prompt version not found")

        try:
            for field in CONTENT_FIELDS:
                setattr(row, field, getattr(earlier, field))
            row.version = (row.version or 1) + 1
            await session.flush()
            await versions.snapshot(row, change_note=f"restored from v{version}", created_by=admin)
            await versions.prune(row.id)
            await _audit(
                session, "restore_system_prompt_version", row.id,
                {"scope_type": row.scope_type, "scope_value": row.scope_value,
                 "restored_from": version, "version": row.version},
                request,
            )
            await session.commit()
        except IntegrityError:
            await session.rollback()
            raise _CONCURRENT_EDIT
        await session.refresh(row)

    await system_prompt_service.invalidate_cache()
    return _to_response(row)


@router.delete("/{prompt_id}", status_code=204)
async def delete_system_prompt(
    prompt_id: int,
    request: Request,
    admin: str = Depends(verify_admin),
):
    """Delete a system prompt."""
    async with async_session_maker() as session:
        repo = SystemPromptRepository(session)
        row = await repo.get_by_id(prompt_id)
        if not row:
            raise HTTPException(status_code=404, detail="System prompt not found")
        scope = {"scope_type": row.scope_type, "scope_value": row.scope_value}
        await repo.delete(row)
        await _audit(session, "delete_system_prompt", prompt_id, scope, request)
        await session.commit()

    await system_prompt_service.invalidate_cache()
    return None

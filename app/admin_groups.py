"""
Admin endpoints for model group management.
Requires admin token for authentication.
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from typing import Any, Dict, List, Optional
from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    ModelGroupCreateRequest,
    ModelGroupUpdateRequest,
    ModelGroupMemberRequest,
    ModelGroupResponse,
    ModelGroupDetailResponse,
    ModelGroupMemberResponse,
    ModelGroupListResponse,
    MemberReorderRequest,
    GroupReorderRequest,
)
from app.auth import verify_admin
from app import routing_trace
from app.auto_model import validate_auto_rules
from app.content_routing import category_names, validate_categories
from app.config import model_group_manager
from app.repositories.routing_trace_repository import RoutingTraceRepository
from app.flow_schema import (
    FlowValidationError,
    has_reachable_member,
    scrub_member_from_flow,
    validate_flow_config,
)
from app.repositories.model_group_repository import ModelGroupRepository
from app.database import async_session_maker
from app.models_db import ModelGroup, ModelGroupMember, model_group_member_nodes

router = APIRouter(prefix="/admin/model-groups", tags=["Admin - Model Groups"])


def _invalidate_public_models_cache() -> None:
    """Refresh /api/tags and /v1/models after catalog visibility changes."""
    try:
        from app.admin_models import _invalidate_models_cache

        _invalidate_models_cache()
    except Exception:
        pass



# ============================================================================
# Group Reorder
# ============================================================================

@router.put("/reorder", response_model=ModelGroupListResponse)
async def reorder_model_groups(
    request: GroupReorderRequest,
    admin: str = Depends(verify_admin)
):
    """
    Reorder model groups by updating their priorities.

    Request body:
    {
        "groups": [
            {"name": "group-a", "priority": 0},
            {"name": "group-b", "priority": 1}
        ]
    }
    """
    async with async_session_maker() as session:
        repo = ModelGroupRepository(session)
        group_priorities = [
            {"name": g.name, "priority": g.priority}
            for g in request.groups
        ]
        groups = await repo.reorder_groups(group_priorities)
        await session.commit()

        await model_group_manager.reload()

        return ModelGroupListResponse(
            groups=[
                ModelGroupResponse(
                    id=group.id,
                    name=group.name,
                    description=group.description,
                    strategy=group.strategy,
                    is_active=group.is_active,
                    list_in_catalog=group.list_in_catalog,
                    priority=group.priority,
                    max_failover_retries=group.max_failover_retries,
                    fail_cache_enabled=bool(getattr(group, "fail_cache_enabled", False)),
                    fail_cache_ttl=getattr(group, "fail_cache_ttl", None) or 600,
                    created_at=group.created_at.isoformat() if group.created_at else None,
                    updated_at=group.updated_at.isoformat() if group.updated_at else None,
                )
                for group in groups
            ],
            total=len(groups),
        )

# ============================================================================
# Model Group CRUD Endpoints
# ============================================================================

@router.post("", response_model=ModelGroupDetailResponse, status_code=201)
async def create_model_group(
    request: ModelGroupCreateRequest,
    admin: str = Depends(verify_admin)
):
    """
    Create a new model group with optional members.

    Request body:
    {
        "name": "smart-models",
        "description": "Smart models with fallback",
        "strategy": "round_robin",  // round_robin, weighted, priority
        "is_active": true,
        "members": [
            {
                "model_display_name": "glm-5:cloud",
                "capability_tags": ["vision", "code"],
                "weight": 1,
                "priority": 0,
                "is_fallback": false,
                "is_active": true
            }
        ]
    }
    """
    async with async_session_maker() as session:
        repo = ModelGroupRepository(session)

        # Check if group already exists
        if await repo.group_exists(request.name):
            raise HTTPException(
                status_code=400,
                detail=f"Model group '{request.name}' already exists"
            )

        # A group cannot contain itself (it does not exist yet, so no other
        # cycle is possible at this point).
        for member_req in request.members or []:
            if member_req.model_display_name == request.name:
                raise HTTPException(
                    status_code=400,
                    detail=f"Group '{request.name}' cannot be a member of itself."
                )

        # Create group
        group = await repo.create_group(
            name=request.name,
            description=request.description,
            strategy=request.strategy,
            is_active=request.is_active,
            list_in_catalog=request.list_in_catalog,
            priority=request.priority,
            max_failover_retries=request.max_failover_retries,
            fail_cache_enabled=request.fail_cache_enabled,
            fail_cache_ttl=request.fail_cache_ttl,
        )

        # Add members if provided
        members: List[ModelGroupMember] = []
        if request.members:
            for member_req in request.members:
                member = await repo.add_member(
                    group_name=request.name,
                    model_display_name=member_req.model_display_name,
                    capability_tags=member_req.capability_tags,
                    weight=member_req.weight,
                    priority=member_req.priority,
                    is_fallback=member_req.is_fallback,
                    is_fallback_413=member_req.is_fallback_413,
                    is_metadata_source=member_req.is_metadata_source,
                    is_vision_source=bool(member_req.is_vision_source),
                    is_active=member_req.is_active,
                    preferred_node_ids=member_req.preferred_node_ids,
                )
                if member:
                    members.append(member)

        response = await _build_group_detail_response(session, group, members)
        await session.commit()

        await model_group_manager.reload()
        _invalidate_public_models_cache()

        return response


@router.get("", response_model=ModelGroupListResponse)
async def list_model_groups(admin: str = Depends(verify_admin)):
    """
    List all model groups.

    Returns all groups (active and inactive).
    """
    async with async_session_maker() as session:
        repo = ModelGroupRepository(session)
        groups = await repo.get_all_groups(active_only=False)

        return ModelGroupListResponse(
            groups=[
                ModelGroupResponse(
                    id=group.id,
                    name=group.name,
                    description=group.description,
                    strategy=group.strategy,
                    is_active=group.is_active,
                    list_in_catalog=group.list_in_catalog,
                    priority=group.priority,
                    max_failover_retries=group.max_failover_retries,
                    fail_cache_enabled=bool(getattr(group, "fail_cache_enabled", False)),
                    fail_cache_ttl=getattr(group, "fail_cache_ttl", None) or 600,
                    created_at=group.created_at.isoformat() if group.created_at else None,
                    updated_at=group.updated_at.isoformat() if group.updated_at else None,
                )
                for group in groups
            ],
            total=len(groups),
        )


@router.get("/{name}", response_model=ModelGroupDetailResponse)
async def get_model_group(
    name: str,
    admin: str = Depends(verify_admin)
):
    """
    Get model group details with members.

    Returns the group and all its members.
    """
    async with async_session_maker() as session:
        repo = ModelGroupRepository(session)
        result = await repo.get_group_with_members(name)

        if not result:
            raise HTTPException(
                status_code=404,
                detail=f"Model group '{name}' not found"
            )

        group, members = result

        return await _build_group_detail_response(session, group, members)


@router.put("/{name}", response_model=ModelGroupDetailResponse)
async def update_model_group(
    name: str,
    request: ModelGroupUpdateRequest,
    admin: str = Depends(verify_admin)
):
    """
    Update model group properties.

    Request body (partial update):
    {
        "name": "new-group-name",
        "description": "Updated description",
        "strategy": "priority",
        "is_active": false
    }
    """
    async with async_session_maker() as session:
        repo = ModelGroupRepository(session)

        # Validate target group exists
        current_group = await repo.get_group_by_name(name)
        if not current_group:
            raise HTTPException(
                status_code=404,
                detail=f"Model group '{name}' not found"
            )

        # The flow, when one is sent, is checked before anything is changed.
        # An unfinished flow may be stored while the group uses another
        # strategy; USING the flow strategy needs one that leads to a member.
        flow_sent = "flow_config" in request.model_fields_set
        flow_after = request.flow_config if flow_sent else getattr(current_group, "flow_config", None)
        # What the flow's content / semantic routers work with. The flow is
        # checked against the categories and classifier the group will have
        # AFTER this update, whichever of the three the update changes: a
        # category an edge uses cannot be removed from under it.
        categories_sent = "content_categories" in request.model_fields_set
        categories_after, category_errors = validate_categories(
            request.content_categories if categories_sent else getattr(current_group, "content_categories", None))
        if categories_sent and category_errors:
            raise HTTPException(status_code=422, detail={"content_categories": category_errors})
        router_model_sent = "router_model" in request.model_fields_set
        router_model_after = request.router_model if router_model_sent else getattr(current_group, "router_model", None)
        router_model_after = (router_model_after.strip() or None) if isinstance(router_model_after, str) else None
        if isinstance(flow_after, dict) and (flow_sent or categories_sent or router_model_sent):
            member_ids = {m.id for m in await repo.get_members_by_group_name(name)}
            try:
                validate_flow_config(
                    flow_after, member_ids,
                    category_names=category_names(categories_after),
                    has_router_model=router_model_after is not None,
                )
            except FlowValidationError as exc:
                raise HTTPException(status_code=422, detail={"flow_config": exc.errors})
        auto_rules_sent = "auto_rules" in request.model_fields_set
        auto_rules: Optional[List[Dict[str, Any]]] = None
        if auto_rules_sent and request.auto_rules is not None:
            auto_rules, rule_errors = validate_auto_rules(request.auto_rules)
            if rule_errors:
                raise HTTPException(status_code=422, detail={"auto_rules": rule_errors})
        strategy_after = request.strategy if request.strategy is not None else current_group.strategy
        if strategy_after == "flow" and (flow_sent or request.strategy is not None):
            if not isinstance(flow_after, dict) or not has_reachable_member(flow_after):
                raise HTTPException(status_code=422, detail={"flow_config": [
                    "the flow strategy needs a flow in which a member can be reached from the entry",
                ]})

        # Handle name change
        if request.name is not None and request.name != name:
            # Check uniqueness for new name
            existing = await repo.get_group_by_name(request.name)
            if existing:
                raise HTTPException(
                    status_code=400,
                    detail=f"A model group with the name '{request.name}' already exists"
                )
            # Update the name field directly on the entity
            current_group.name = request.name

        # Build update dict for other fields
        update_data = {}
        if request.description is not None:
            update_data["description"] = request.description
        if request.strategy is not None:
            update_data["strategy"] = request.strategy
        if request.is_active is not None:
            update_data["is_active"] = request.is_active
        if request.list_in_catalog is not None:
            update_data["list_in_catalog"] = request.list_in_catalog
        if request.priority is not None:
            update_data["priority"] = request.priority
        if request.max_failover_retries is not None:
            update_data["max_failover_retries"] = request.max_failover_retries
        if request.fail_cache_enabled is not None:
            update_data["fail_cache_enabled"] = request.fail_cache_enabled
        if request.fail_cache_ttl is not None:
            update_data["fail_cache_ttl"] = request.fail_cache_ttl
        if flow_sent:
            current_group.flow_config = request.flow_config
        if auto_rules_sent:
            current_group.auto_rules = auto_rules or None
        for limit in ("auto_max_input_tokens", "auto_daily_request_cap"):
            if limit in request.model_fields_set:
                setattr(current_group, limit, getattr(request, limit))
        if request.cache_enabled is not None:
            current_group.cache_enabled = request.cache_enabled
        if request.cache_scope is not None:
            current_group.cache_scope = request.cache_scope
        if categories_sent:
            current_group.content_categories = categories_after or None
        if router_model_sent:
            current_group.router_model = router_model_after

        # Apply any remaining updates
        if update_data:
            for key, value in update_data.items():
                if hasattr(current_group, key):
                    setattr(current_group, key, value)
            await session.flush()

        # Determine which name to use for member lookup (may have changed)
        effective_name = request.name if request.name is not None else name
        members = await repo.get_members_by_group_name(effective_name)
        await session.refresh(current_group)

        response = await _build_group_detail_response(session, current_group, members)
        await session.commit()

        await model_group_manager.reload()
        _invalidate_public_models_cache()

        return response


@router.delete("/{name}", status_code=204)
async def delete_model_group(
    name: str,
    admin: str = Depends(verify_admin)
):
    """
    Delete a model group permanently (DB row and members removed).
    """
    async with async_session_maker() as session:
        repo = ModelGroupRepository(session)

        group = await repo.get_group_by_name(name)
        if not group:
            raise HTTPException(
                status_code=404,
                detail=f"Model group '{name}' not found"
            )

        await repo.delete_group(name)
        await session.commit()

    await model_group_manager.reload()
    _invalidate_public_models_cache()

    return None


# ============================================================================
# Member Reorder
# ============================================================================

@router.put("/{name}/members/reorder", response_model=ModelGroupDetailResponse)
async def reorder_group_members(
    name: str,
    request: MemberReorderRequest,
    admin: str = Depends(verify_admin)
):
    """
    Reorder group members by updating their priorities.

    Request body:
    {
        "members": [
            {"id": 1, "priority": 0},
            {"id": 2, "priority": 1},
            {"id": 3, "priority": 2}
        ]
    }
    """
    async with async_session_maker() as session:
        repo = ModelGroupRepository(session)

        group = await repo.get_group_by_name(name)
        if not group:
            raise HTTPException(
                status_code=404,
                detail=f"Model group '{name}' not found"
            )

        member_priorities = [
            {"id": m.id, "priority": m.priority}
            for m in request.members
        ]

        members = await repo.reorder_members(name, member_priorities)
        await session.refresh(group)

        response = await _build_group_detail_response(session, group, members)
        await session.commit()

        await model_group_manager.reload()

        return response


# ============================================================================
# Member Management Endpoints
# ============================================================================

@router.post("/{name}/members", response_model=ModelGroupMemberResponse, status_code=201)
async def add_group_member(
    name: str,
    request: ModelGroupMemberRequest,
    admin: str = Depends(verify_admin)
):
    """
    Add a member to a model group.

    Request body:
    {
        "model_display_name": "glm-5:cloud",
        "capability_tags": ["vision", "code"],
        "weight": 1,
        "priority": 0,
        "is_fallback": false,
        "is_active": true
    }
    """
    async with async_session_maker() as session:
        repo = ModelGroupRepository(session)

        # Check if group exists
        group = await repo.get_group_by_name(name)
        if not group:
            raise HTTPException(
                status_code=404,
                detail=f"Model group '{name}' not found"
            )

        # Check if member already exists in group
        members = await repo.get_members_by_group_name(name)
        existing_names = {m.model_display_name for m in members}
        if request.model_display_name in existing_names:
            raise HTTPException(
                status_code=400,
                detail=f"Member '{request.model_display_name}' already exists in group '{name}'"
            )

        # A member may itself be a group; reject self-containment and cycles.
        if await model_group_manager.would_create_cycle(name, request.model_display_name):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"'{request.model_display_name}' cannot be added to '{name}' — "
                    "it would create a group cycle."
                ),
            )

        member = await repo.add_member(
            group_name=name,
            model_display_name=request.model_display_name,
            capability_tags=request.capability_tags,
            weight=request.weight,
            priority=request.priority,
            is_fallback=request.is_fallback,
            is_fallback_413=request.is_fallback_413,
            is_metadata_source=request.is_metadata_source,
            is_vision_source=bool(request.is_vision_source),
            cost_per_1m=request.cost_per_1m,
            is_active=request.is_active,
            preferred_node_ids=request.preferred_node_ids,
        )

        if not member:
            raise HTTPException(
                status_code=500,
                detail="Failed to add member to group"
            )

        response = await _member_to_response(session, member)
        await session.commit()

        await model_group_manager.reload()

        return response


@router.put("/{name}/members/{member_id}", response_model=ModelGroupMemberResponse)
async def update_group_member(
    name: str,
    member_id: int,
    request: ModelGroupMemberRequest,
    admin: str = Depends(verify_admin)
):
    """
    Update an existing group member.

    Supports partial or full field updates (e.g. is_fallback_413, priority, etc.).
    """
    async with async_session_maker() as session:
        repo = ModelGroupRepository(session)

        group = await repo.get_group_by_name(name)
        if not group:
            raise HTTPException(
                status_code=404,
                detail=f"Model group '{name}' not found"
            )

        members = await repo.get_members_by_group_name(name)
        member = next((m for m in members if m.id == member_id), None)
        if not member:
            raise HTTPException(
                status_code=404,
                detail=f"Member with id {member_id} not found in group '{name}'"
            )

        # Apply updates
        if request.model_display_name is not None:
            # Pointing the member at a group must not create a cycle.
            if (
                request.model_display_name != member.model_display_name
                and await model_group_manager.would_create_cycle(name, request.model_display_name)
            ):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"'{request.model_display_name}' cannot be a member of '{name}' — "
                        "it would create a group cycle."
                    ),
                )
            member.model_display_name = request.model_display_name
        if request.capability_tags is not None:
            member.capability_tags = request.capability_tags
        if request.weight is not None:
            member.weight = request.weight
        if request.priority is not None:
            member.priority = request.priority
        if request.is_fallback is not None:
            member.is_fallback = request.is_fallback
        if request.is_fallback_413 is not None:
            member.is_fallback_413 = request.is_fallback_413
        if request.is_metadata_source is not None:
            member.is_metadata_source = request.is_metadata_source
        if request.is_vision_source is not None:
            member.is_vision_source = request.is_vision_source
        if request.cost_per_1m is not None:
            member.cost_per_1m = request.cost_per_1m
        if request.is_active is not None:
            member.is_active = request.is_active
        if request.preferred_node_ids is not None:
            await repo._sync_preferred_nodes(member, request.preferred_node_ids)

        await session.commit()
        await model_group_manager.reload()

        # Refresh member to get latest state
        updated_members = await repo.get_members_by_group_name(name)
        updated_member = next((m for m in updated_members if m.id == member_id), member)
        return await _member_to_response(session, updated_member)


@router.delete("/{name}/members/{member_id}", status_code=204)
async def remove_group_member(
    name: str,
    member_id: int,
    admin: str = Depends(verify_admin)
):
    """
    Remove a member from a model group.

    Permanently deletes the member from the group.
    """
    async with async_session_maker() as session:
        repo = ModelGroupRepository(session)

        # Check if group exists
        group = await repo.get_group_by_name(name)
        if not group:
            raise HTTPException(
                status_code=404,
                detail=f"Model group '{name}' not found"
            )

        # Find member by id and group
        members = await repo.get_members_by_group_name(name)
        member = next((m for m in members if m.id == member_id), None)

        if not member:
            raise HTTPException(
                status_code=404,
                detail=f"Member with id {member_id} not found in group '{name}'"
            )

        # Remove member, and take it out of the group's flow: a node or an
        # edge that points at a member that no longer exists must not stay.
        deleted_member_id = member.id
        await repo.remove_member(name, member.model_display_name)
        if isinstance(getattr(group, "flow_config", None), dict):
            group.flow_config = scrub_member_from_flow(group.flow_config, deleted_member_id)
        await session.commit()

        await model_group_manager.reload()

        return None


# ============================================================================
# Seeing what routing does
# ============================================================================

class RoutingTraceResponse(BaseModel):
    """How one request to the group was routed."""
    id: int
    group_name: str
    strategy: str
    username: Optional[str] = None
    status_code: Optional[int] = None
    outcome: str
    selected_model: Optional[str] = None
    attempts: int = 0
    duration_ms: Optional[int] = None
    context: Optional[Dict[str, Any]] = None
    path: List[Dict[str, Any]] = []
    created_at: Optional[str] = None


class SimulateRequest(BaseModel):
    """A request to route without sending it: a prompt or chat messages, and what a rule may look at."""
    prompt: Optional[str] = None
    messages: Optional[List[Dict[str, Any]]] = None
    username: Optional[str] = None
    stream: bool = False
    tools: Optional[List[Dict[str, Any]]] = None


class SimulateResponse(BaseModel):
    """Where the request would go."""
    resolved_model: str
    preferred_node_ids: List[int] = []
    steps: List[Dict[str, Any]] = []  # the flow's decisions; empty for a group without a flow
    context: Optional[Dict[str, Any]] = None  # what the flow's rules saw


@router.get("/{name}/routing-traces", response_model=List[RoutingTraceResponse])
async def list_routing_traces(
    name: str,
    limit: int = Query(50, ge=1, le=200),
    before_id: Optional[int] = Query(None, description="Continue after the last id of the previous page"),
    admin: str = Depends(verify_admin),
):
    """Recent requests the group routed through its flow, newest first."""
    async with async_session_maker() as session:
        if not await ModelGroupRepository(session).get_group_by_name(name):
            raise HTTPException(status_code=404, detail=f"Model group '{name}' not found")
        rows = await RoutingTraceRepository(session).list_for_group(name, limit=min(limit, 200), before_id=before_id)
        return [
            RoutingTraceResponse(
                id=row.id, group_name=row.group_name, strategy=row.strategy, username=row.username,
                status_code=row.status_code, outcome=row.outcome, selected_model=row.selected_model,
                attempts=row.attempts or 0, duration_ms=row.duration_ms, context=row.context,
                path=row.path or [], created_at=row.created_at.isoformat() if row.created_at else None,
            )
            for row in rows
        ]


@router.post("/{name}/simulate", response_model=SimulateResponse)
async def simulate_model_group(
    name: str,
    request: SimulateRequest,
    admin: str = Depends(verify_admin),
):
    """Route a request through the group without sending it anywhere.

    Shows which member the group would pick and, for a flow, the path it
    took. Nothing is sent to a node and no trace is stored.
    """
    await model_group_manager.ensure_loaded()
    if not model_group_manager.is_group(name):
        raise HTTPException(status_code=404, detail=f"Model group '{name}' not found or inactive")

    messages = request.messages
    if messages is None:
        messages = [{"role": "user", "content": request.prompt or ""}]
    body: Dict[str, Any] = {
        "model": name, "messages": messages, "stream": request.stream,
        "_auth": {"username": request.username},
    }
    if request.tools:
        body["tools"] = request.tools

    routing_trace.start()  # a trace of this simulation only; it is never finished, so never stored
    resolved, preferred, _ = await model_group_manager.resolve_model_with_metadata(name, body)
    return SimulateResponse(
        resolved_model=resolved,
        preferred_node_ids=list(preferred or []),
        steps=routing_trace.steps(),
        context=routing_trace.context(),
    )


# ============================================================================
# Helper Functions
# ============================================================================

async def _build_group_detail_response(
    session: AsyncSession,
    group: ModelGroup,
    members: List[ModelGroupMember],
) -> ModelGroupDetailResponse:
    """Build detail response before commit to avoid async lazy-load after expire."""
    created_at = group.created_at
    updated_at = group.updated_at
    return ModelGroupDetailResponse(
        id=group.id,
        name=group.name,
        description=group.description,
        strategy=group.strategy,
        is_active=group.is_active,
        list_in_catalog=group.list_in_catalog,
        priority=group.priority,
        max_failover_retries=group.max_failover_retries,
        fail_cache_enabled=bool(getattr(group, "fail_cache_enabled", False)),
        fail_cache_ttl=getattr(group, "fail_cache_ttl", None) or 600,
        flow_config=_dict_or_none(getattr(group, "flow_config", None)),
        auto_rules=_list_or_none(getattr(group, "auto_rules", None)),
        auto_max_input_tokens=_int_or_none(getattr(group, "auto_max_input_tokens", None)),
        auto_daily_request_cap=_int_or_none(getattr(group, "auto_daily_request_cap", None)),
        content_categories=_list_or_none(getattr(group, "content_categories", None)),
        router_model=_str_or_none(getattr(group, "router_model", None)),
        cache_enabled=getattr(group, "cache_enabled", None) is True,
        cache_scope="global" if getattr(group, "cache_scope", None) == "global" else "isolated",
        created_at=created_at.isoformat() if created_at else None,
        updated_at=updated_at.isoformat() if updated_at else None,
        members=await _members_to_response(session, members),
    )


def _dict_or_none(value: Any) -> Optional[Dict[str, Any]]:
    return value if isinstance(value, dict) else None


def _list_or_none(value: Any) -> Optional[List[Any]]:
    return value if isinstance(value, list) and value else None


def _int_or_none(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _str_or_none(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value else None


def _number_or_none(value: Any) -> Optional[float]:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


async def _members_to_response(
    session: AsyncSession, members: List[ModelGroupMember]
) -> List[ModelGroupMemberResponse]:
    """Build member responses without lazy-loading preferred_nodes (async-safe)."""
    if not members:
        return []
    ids = [m.id for m in members]
    r = await session.execute(
        select(
            model_group_member_nodes.c.member_id,
            model_group_member_nodes.c.node_id,
        )
        .where(model_group_member_nodes.c.member_id.in_(ids))
        # Highest per-member priority first so the UI shows nodes in routing order.
        .order_by(model_group_member_nodes.c.priority.desc())
    )
    by_mid: dict[int, List[int]] = defaultdict(list)
    for mid, nid in r.all():
        by_mid[mid].append(nid)
    return [
        ModelGroupMemberResponse(
            id=m.id,
            model_display_name=m.model_display_name,
            capability_tags=m.capability_tags,
            weight=m.weight,
            priority=m.priority,
            is_fallback=m.is_fallback,
            is_fallback_413=m.is_fallback_413,
            is_metadata_source=m.is_metadata_source,
            is_vision_source=bool(getattr(m, "is_vision_source", False)),
            cost_per_1m=_number_or_none(getattr(m, "cost_per_1m", None)),
            is_active=m.is_active,
            preferred_node_ids=by_mid.get(m.id, []),
        )
        for m in members
    ]


async def _member_to_response(
    session: AsyncSession, member: ModelGroupMember
) -> ModelGroupMemberResponse:
    rows = await _members_to_response(session, [member])
    return rows[0]
"""
Admin endpoints for user and model management.
Requires admin token for authentication.
"""

import logging

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from typing import List, Optional
from app.models import (
    CreateUserRequest,
    AssignModelsRequest,
    CreateMappingRequest,
    UserResponse,
    UserWithModelsResponse,
    UserModelsResponse,
    ModelMappingResponse,
    SetUserLimitRequest,
    UserLimitResponse,
    AssignNodeRequest,
    AssignNodeModelRequest,
    UserNodesResponse,
    UserNodeModelsResponse,
    UserUpdateRequest,
    SetPasswordRequest,
)
from app.auth import verify_admin
from app.user_manager import user_manager
from app.config import model_mapper, parse_context_length, format_context_length

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin")


async def _model_mapping_dict_to_response(mapping: dict) -> ModelMappingResponse:
    """Build API response; resolves node labels for node_ids."""
    nids = list(mapping.get("node_ids") or [])
    names: List[str] = []
    types: List[Optional[str]] = []
    if nids:
        from app.repositories.node_repository import NodeRepository
        from app.database import async_session_maker
        async with async_session_maker() as session:
            node_repo = NodeRepository(session)
            for nid in nids:
                node = await node_repo.get_by_id(nid)
                names.append(node.name if node else f"#{nid}")
                types.append(node.node_type if node else None)
    ctx_display = format_context_length(mapping.get("context_length")) if mapping.get("context_length") else None
    return ModelMappingResponse(
        display_name=mapping["display_name"],
        real_name=mapping["real_name"],
        node_ids=nids,
        node_names=names or None,
        node_types=types or None,
        node_id=nids[0] if nids else None,
        node_name=names[0] if names else None,
        node_type=types[0] if types else None,
        context_length=mapping.get("context_length"),
        context_length_display=ctx_display,
        capabilities=mapping.get("capabilities"),
        created_at=mapping.get("created_at"),
    )


# ============================================================================
# User Management Endpoints
# ============================================================================

@router.post("/users", response_model=UserResponse, status_code=201, tags=["Admin - User Management"])
async def create_user_admin(
    request: CreateUserRequest,
    admin: str = Depends(verify_admin)
):
    """
    Create a new user (Admin only).
    
    Returns user info with generated JWT token.
    """
    try:
        user_data = await user_manager.create_user(request.username)
        return UserResponse(
            username=user_data["username"],
            token=user_data["token"],
            created_at=user_data.get("created_at"),
            updated_at=user_data.get("updated_at"),
            is_active=user_data.get("is_active", True),
            role=user_data.get("role", "user"),
            has_password=user_data.get("has_password", False),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/users/{username}", status_code=204, tags=["Admin - User Management"])
async def delete_user_admin(
    username: str,
    admin: str = Depends(verify_admin)
):
    """
    Delete a user (soft delete: is_active=False).
    
    Admin only.
    """
    try:
        await user_manager.delete_user(username)
        return None
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.put("/users/{username}/token", response_model=UserResponse, tags=["Admin - User Management"])
async def refresh_user_token_admin(
    username: str,
    admin: str = Depends(verify_admin)
):
    """
    Refresh user's JWT token (Admin only).
    
    Generates a new token and invalidates the old one.
    """
    try:
        user_data = await user_manager.refresh_token(username)
        return UserResponse(
            username=user_data["username"],
            token=user_data["token"],
            created_at=user_data.get("created_at"),
            updated_at=user_data.get("updated_at"),
            is_active=user_data.get("is_active", True),
            role=user_data.get("role", "user"),
            has_password=user_data.get("has_password", False),
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.patch("/users/{username}", response_model=UserResponse, tags=["Admin - User Management"])
async def update_user_admin(
    username: str,
    is_active: Optional[bool] = Query(None, description="Older clients send the flag here; prefer the body"),
    payload: Optional[UserUpdateRequest] = Body(None),
    admin: str = Depends(verify_admin)
):
    """
    Change a user's role and/or active flag (Admin only).

    Either change ends the user's sign-in sessions. The last active admin can
    be neither demoted nor deactivated (409).
    """
    from app.services import account_service

    role = payload.role if payload else None
    active = payload.is_active if payload and payload.is_active is not None else is_active
    if role is None and active is None:
        raise HTTPException(status_code=422, detail="Nothing to change: send role and/or is_active")
    try:
        if role is not None or active is False:
            # The guard must see the change before anything is written.
            account = await account_service.update_account(username, role=role, is_active=active)
            if account is None:
                raise HTTPException(status_code=404, detail=f"User not found: {username}")
        if active is not None:
            # Also drops the cached API-key and access entries.
            if not await user_manager.set_user_active(username, active):
                raise HTTPException(status_code=404, detail=f"User not found: {username}")
    except account_service.LastAdminError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    await _audit_user_change(
        "update_user", username, admin, {k: v for k, v in (("role", role), ("is_active", active)) if v is not None})
    user_data = await user_manager.get_user_any(username)
    return UserResponse(
        username=user_data["username"],
        token=user_data["token"],
        created_at=user_data.get("created_at"),
        updated_at=user_data.get("updated_at"),
        is_active=user_data.get("is_active", True),
        role=user_data.get("role", "user"),
        has_password=user_data.get("has_password", False),
    )


@router.put("/users/{username}/password", status_code=204, tags=["Admin - User Management"])
async def set_user_password_admin(
    username: str,
    payload: SetPasswordRequest,
    admin: str = Depends(verify_admin)
):
    """
    Set a user's sign-in password (Admin only). Ends the user's sign-in sessions.

    This is also how a forgotten admin password is recovered: call it with ADMIN_TOKEN.
    """
    from app.services import account_service

    try:
        account = await account_service.set_password(username, payload.password)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if account is None:
        raise HTTPException(status_code=404, detail=f"User not found: {username}")
    await _audit_user_change("set_user_password", username, admin, {})


async def _audit_user_change(action: str, username: str, admin: str, details: dict) -> None:
    """Record who changed an account. Never the reason a change fails."""
    try:
        from app.database import async_session_maker
        from app.repositories.audit_log_repository import AuditLogRepository

        async with async_session_maker() as session:
            await AuditLogRepository(session).create(
                action=action, entity_type="user", entity_id=username, details={**details, "by": admin})
            await session.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Audit log for {action} on {username} not written: {e}")


@router.get("/users/{username}", response_model=UserWithModelsResponse, tags=["Admin - User Management"])
async def get_user_admin(
    username: str,
    admin: str = Depends(verify_admin)
):
    """
    Get user details including assigned models (Admin only).
    """
    try:
        user_data = await user_manager.get_user_any(username)
        user_models = await user_manager.get_user_models(username)
        
        return UserWithModelsResponse(
            username=user_data["username"],
            token=user_data["token"],
            created_at=user_data.get("created_at"),
            updated_at=user_data.get("updated_at"),
            is_active=user_data.get("is_active", True),
            role=user_data.get("role", "user"),
            has_password=user_data.get("has_password", False),
            has_all_models=user_models["has_all_models"],
            models=user_models["models"]
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.get("/users", response_model=List[UserWithModelsResponse], tags=["Admin - User Management"])
async def list_users_admin(admin: str = Depends(verify_admin)):
    """
    List all users with their assigned models (Admin only).
    """
    users = await user_manager.list_users(include_inactive=True)
    
    result = []
    for user in users:
        user_models = await user_manager.get_user_models(user["username"])
        result.append(UserWithModelsResponse(
            username=user["username"],
            token=user["token"],
            created_at=user.get("created_at"),
            updated_at=user.get("updated_at"),
            is_active=user.get("is_active", True),
            role=user.get("role", "user"),
            has_password=user.get("has_password", False),
            has_all_models=user_models["has_all_models"],
            models=user_models["models"]
        ))
    
    return result


# ============================================================================
# Model Assignment Endpoints
# ============================================================================

@router.post("/users/{username}/models", response_model=UserModelsResponse, tags=["Admin - Model Assignment"])
async def assign_models(
    username: str,
    request: AssignModelsRequest,
    admin: str = Depends(verify_admin)
):
    """
    Assign specific models to a user (Admin only).
    
    Request body:
    {
        "models": ["gpt-oss:120b", "deepseek-v3.1:671b"]
    }
    
    This replaces existing model assignments (except has_all_models).
    """
    try:
        await user_manager.assign_models_to_user(username, request.models)
        
        # Invalidate model access cache
        from app.redis import redis_manager, CACHE_KEYS
        await redis_manager.delete(CACHE_KEYS["USER_ACCESS"].format(username=username))
        
        user_models = await user_manager.get_user_models(username)
        
        return UserModelsResponse(
            username=username,
            has_all_models=user_models["has_all_models"],
            models=user_models["models"]
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/users/{username}/models/all", response_model=UserModelsResponse, tags=["Admin - Model Assignment"])
async def grant_all_models(
    username: str,
    admin: str = Depends(verify_admin)
):
    """
    Grant user access to all models (Admin only).
    
    Sets has_all_models=True and removes specific model assignments.
    """
    try:
        await user_manager.grant_all_models(username)
        
        # Invalidate model access cache
        from app.redis import redis_manager, CACHE_KEYS
        await redis_manager.delete(CACHE_KEYS["USER_ACCESS"].format(username=username))
        
        user_models = await user_manager.get_user_models(username)
        
        return UserModelsResponse(
            username=username,
            has_all_models=user_models["has_all_models"],
            models=user_models["models"]
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.get("/users/{username}/models", response_model=UserModelsResponse, tags=["Admin - Model Assignment"])
async def get_user_models_admin(
    username: str,
    admin: str = Depends(verify_admin)
):
    """
    Get user's assigned models (Admin only).
    """
    try:
        user_models = await user_manager.get_user_models(username)
        
        return UserModelsResponse(
            username=username,
            has_all_models=user_models["has_all_models"],
            models=user_models["models"]
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.delete("/users/{username}/models/{model_name}", status_code=204, tags=["Admin - Model Assignment"])
async def revoke_model(
    username: str,
    model_name: str,
    admin: str = Depends(verify_admin)
):
    """
    Revoke model access from user (Admin only).
    
    - If model_name is "all": Revokes ALL model access (including has_all_models)
    - Otherwise: Revokes specific model access
    
    Examples:
    - DELETE /admin/users/john/models/all → Removes all model access
    - DELETE /admin/users/john/models/gpt-oss:120b → Removes only gpt-oss:120b
    """
    try:
        if model_name.lower() == "all":
            # Revoke all model access
            await user_manager.revoke_all_models(username)
        else:
            # Revoke specific model
            await user_manager.revoke_model(username, model_name)
        return None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ============================================================================
# Model Mapping Management Endpoints
# ============================================================================

@router.post("/model-mappings", response_model=ModelMappingResponse, tags=["Admin - Model Mapping"])
async def create_or_update_model_mapping(
    request: CreateMappingRequest,
    admin: str = Depends(verify_admin)
):
    """
    Create or update a model mapping (Admin only).

    Bir mapping display_name + real_name çiftiyle tanınır: aynı çift varsa
    güncellenir; display_name aynı, real_name farklıysa o display_name'e İKİNCİ
    bir mapping eklenir (aynı model farklı node'larda farklı adla). Bir
    display_name'in tüm node'lara uygulanan tek bir mapping'i olabilir ve bir
    node yalnız bir mapping'inde yer alabilir; aksi 400 döner.

    Request body:
    {
        "display_name": "glm-5:cloud",
        "real_name": "glm-5:cloud",
        "node_ids": [1],          // Opsiyonel: boş = global (tüm node'lar)
        "context_length": "198K"  // Opsiyonel: "128K", "256K", "1M", "32768"
    }

    Cache is automatically reloaded after creation/update.
    """
    try:
        # Parse context_length if provided
        ctx_length_tokens = None
        if request.context_length and request.context_length.strip():
            try:
                ctx_length_tokens = parse_context_length(request.context_length)
            except (ValueError, TypeError) as e:
                raise HTTPException(
                    status_code=400,
                    detail=f"Geçersiz context_length formatı: '{request.context_length}'. "
                           f"Desteklenen formatlar: '198K', '128K', '1M', '32768'. Hata: {str(e)}"
                )

        mapping = await model_mapper.create_or_update_mapping(
            request.display_name,
            request.real_name,
            ctx_length_tokens,
            request.capabilities,
            request.node_ids,
        )

        return await _model_mapping_dict_to_response(mapping)
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/model-mappings", response_model=List[ModelMappingResponse], tags=["Admin - Model Mapping"])
async def list_model_mappings(admin: str = Depends(verify_admin)):
    """
    List all model mappings (Admin only).
    """
    mappings = await model_mapper.list_mappings()
    return [await _model_mapping_dict_to_response(m) for m in mappings]


@router.put("/model-mappings/{old_display_name}", response_model=ModelMappingResponse, tags=["Admin - Model Mapping"])
async def update_model_mapping(
    old_display_name: str,
    request: CreateMappingRequest,
    admin: str = Depends(verify_admin)
):
    """
    Update an existing model mapping including its display name (Admin only).

    A display name can have several mappings; ``old_real_name`` says which one
    is meant. It may be left out when the display name has a single mapping.

    Request body:
    {
        "display_name": "yeni-isim:latest",
        "real_name": "yeni-isim:cloud",
        "old_real_name": "eski-isim:cloud",
        "node_ids": [1],
        "context_length": "198K"
    }
    """
    try:
        ctx_length_tokens = None
        if request.context_length and request.context_length.strip():
            try:
                ctx_length_tokens = parse_context_length(request.context_length)
            except (ValueError, TypeError) as e:
                raise HTTPException(
                    status_code=400,
                    detail=f"Geçersiz context_length formatı: '{request.context_length}'. "
                           f"Desteklenen formatlar: '198K', '128K', '1M', '32768'. Hata: {str(e)}"
                )

        mapping = await model_mapper.update_mapping(
            old_display_name,
            request.display_name,
            request.real_name,
            ctx_length_tokens,
            request.capabilities,
            request.node_ids,
            old_real_name=request.old_real_name,
        )

        return await _model_mapping_dict_to_response(mapping)
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/model-mappings/{display_name}", status_code=204, tags=["Admin - Model Mapping"])
async def delete_model_mapping(
    display_name: str,
    real_name: Optional[str] = None,
    admin: str = Depends(verify_admin)
):
    """
    Delete a model mapping (Admin only).

    A display name can have several mappings. ``?real_name=`` deletes that
    one; without it every mapping of the display name is deleted.

    Note: This does not affect user model assignments.
    Cache is automatically reloaded after deletion.
    """
    try:
        await model_mapper.delete_mapping(display_name, real_name)
        # Cache is automatically updated in delete_mapping
        return None
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

@router.post("/model-mappings/invalidate-cache", status_code=200, tags=["Admin - Model Mapping"])
async def invalidate_model_mapping_cache(
    admin: str = Depends(verify_admin)
):
    """
    Invalidate model mapping cache (Admin only).
    Forces reload from database on next request.
    """
    try:
        await model_mapper.invalidate_cache()
        return {"message": "Cache invalidated successfully"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to invalidate cache: {str(e)}")


# ============================================================================
# User Limit Management Endpoints
# ============================================================================

@router.post("/users/{username}/limits", response_model=UserLimitResponse, tags=["Admin - User Limits"])
async def set_user_limit(
    username: str,
    request: SetUserLimitRequest,
    admin: str = Depends(verify_admin)
):
    """
    Set user request and token limits (Admin only).
    
    Request body:
    {
        "request_limit": 1000,  # None for unlimited
        "token_limit": 1000000  # None for unlimited
    }
    
    To set unlimited access, send null values:
    {
        "request_limit": null,
        "token_limit": null
    }
    """
    try:
        limit_data = await user_manager.set_user_limit(
            username,
            request.request_limit,
            request.token_limit
        )
        
        if not limit_data:
            raise HTTPException(status_code=404, detail="User not found")
        
        # Invalidate limit cache
        from app.redis import redis_manager, CACHE_KEYS
        await redis_manager.delete(CACHE_KEYS["USER_LIMIT"].format(username=username))
        
        return UserLimitResponse(**limit_data)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/users/{username}/limits", response_model=UserLimitResponse, tags=["Admin - User Limits"])
async def get_user_limit(
    username: str,
    admin: str = Depends(verify_admin)
):
    """
    Get user request and token limits (Admin only).
    """
    try:
        limit_data = await user_manager.get_user_limit(username)
        
        if not limit_data:
            raise HTTPException(status_code=404, detail="User not found")
        
        return UserLimitResponse(**limit_data)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/users/{username}/limits", status_code=204, tags=["Admin - User Limits"])
async def remove_user_limit(
    username: str,
    admin: str = Depends(verify_admin)
):
    """
    Remove user limits (Admin only).
    This will remove all limits for the user, making them unlimited.
    """
    try:
        result = await user_manager.remove_user_limit(username)
        
        if not result:
            raise HTTPException(status_code=404, detail="User not found or no limits to remove")
        
        # Invalidate limit cache
        from app.redis import redis_manager, CACHE_KEYS
        await redis_manager.delete(CACHE_KEYS["USER_LIMIT"].format(username=username))
        
        return None
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================================
# User Activity Log Endpoints
# ============================================================================

@router.get("/users/{username}/activity", tags=["Admin - Activity Logs"])
async def get_user_activity(
    username: str,
    limit: int = 100,
    offset: int = 0,
    admin: str = Depends(verify_admin)
):
    """
    Get user activity logs (Admin only).
    
    Query parameters:
    - limit: Number of logs to return (default: 100)
    - offset: Number of logs to skip (default: 0)
    """
    try:
        activities = await user_manager.get_user_activity(username, limit, offset)
        
        if activities is None:
            raise HTTPException(status_code=404, detail="User not found")
        
        return {
            "username": username,
            "activities": activities,
            "total_returned": len(activities),
            "limit": limit,
            "offset": offset
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/users/{username}/token-usage", tags=["Admin - Activity Logs"])
async def get_user_token_usage(
    username: str,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    admin: str = Depends(verify_admin)
):
    """
    Get user token usage statistics (Admin only).
    
    Query parameters:
    - start_date: Start date in ISO format (e.g., "2024-01-01")
    - end_date: End date in ISO format (e.g., "2024-01-31")
    """
    try:
        from datetime import datetime
        
        start_dt = None
        end_dt = None
        
        if start_date:
            start_dt = datetime.fromisoformat(start_date.replace('Z', '+00:00'))
        if end_date:
            end_dt = datetime.fromisoformat(end_date.replace('Z', '+00:00'))
        
        usage = await user_manager.get_user_token_usage(username, start_dt, end_dt)
        
        if usage is None:
            raise HTTPException(status_code=404, detail="User not found")
        
        return {
            "username": username,
            "usage": usage,
            "period": {
                "start_date": start_date,
                "end_date": end_date
            }
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"Invalid date format: {str(e)}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/users/{username}/model-usage", tags=["Admin - Activity Logs"])
async def get_user_model_usage(
    username: str,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    admin: str = Depends(verify_admin)
):
    """
    Get user model usage statistics (Admin only).
    
    Query parameters:
    - start_date: Start date in ISO format (e.g., "2024-01-01")
    - end_date: End date in ISO format (e.g., "2024-01-31")
    """
    try:
        from datetime import datetime
        
        start_dt = None
        end_dt = None
        
        if start_date:
            start_dt = datetime.fromisoformat(start_date.replace('Z', '+00:00'))
        if end_date:
            end_dt = datetime.fromisoformat(end_date.replace('Z', '+00:00'))
        
        model_usage = await user_manager.get_user_model_usage(username, start_dt, end_dt)
        
        if model_usage is None:
            raise HTTPException(status_code=404, detail="User not found")
        
        return {
            "username": username,
            "model_usage": model_usage,
            "period": {
                "start_date": start_date,
                "end_date": end_date
            }
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"Invalid date format: {str(e)}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================================
# Node Access Control Endpoints
# ============================================================================

@router.post("/users/{username}/nodes", response_model=UserNodesResponse, tags=["Admin - Node Access"])
async def grant_node_access(
    username: str,
    request: AssignNodeRequest,
    admin: str = Depends(verify_admin)
):
    """
    Grant user access to a specific node (Admin only).
    """
    try:
        await user_manager.grant_node(username, request.node_id)

        # Invalidate caches
        from app.redis import redis_manager
        await redis_manager.delete(f"user_node_access:{username}")
        await redis_manager.delete(f"user_node_model_access:{username}")

        return await user_manager.get_user_nodes(username)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.delete("/users/{username}/nodes/{node_id}", status_code=204, tags=["Admin - Node Access"])
async def revoke_node_access(
    username: str,
    node_id: int,
    admin: str = Depends(verify_admin)
):
    """
    Revoke user access to a specific node (Admin only).
    """
    try:
        await user_manager.revoke_node(username, node_id)

        # Invalidate caches
        from app.redis import redis_manager
        await redis_manager.delete(f"user_node_access:{username}")
        await redis_manager.delete(f"user_node_model_access:{username}")

        return None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/users/{username}/nodes", response_model=UserNodesResponse, tags=["Admin - Node Access"])
async def get_user_nodes_admin(
    username: str,
    admin: str = Depends(verify_admin)
):
    """
    Get user's allowed nodes (Admin only).
    """
    result = await user_manager.get_user_nodes(username)
    if not result:
        raise HTTPException(status_code=404, detail="User not found")
    return result


@router.post("/users/{username}/nodes/all", response_model=UserNodesResponse, tags=["Admin - Node Access"])
async def grant_all_nodes(
    username: str,
    admin: str = Depends(verify_admin)
):
    """
    Grant user access to all nodes by clearing restrictions (Admin only).
    """
    try:
        await user_manager.grant_all_nodes(username)

        # Invalidate caches
        from app.redis import redis_manager
        await redis_manager.delete(f"user_node_access:{username}")
        await redis_manager.delete(f"user_node_model_access:{username}")

        return await user_manager.get_user_nodes(username)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


# ============================================================================
# Node-Model Access Control Endpoints
# ============================================================================

@router.post("/users/{username}/node-models", response_model=UserNodeModelsResponse, tags=["Admin - Node-Model Access"])
async def grant_node_model_access(
    username: str,
    request: AssignNodeModelRequest,
    admin: str = Depends(verify_admin)
):
    """
    Grant user access to a specific node+model combination (Admin only).
    """
    try:
        await user_manager.grant_node_model(username, request.node_id, request.model_name)

        # Invalidate caches
        from app.redis import redis_manager
        await redis_manager.delete(f"user_node_access:{username}")
        await redis_manager.delete(f"user_node_model_access:{username}")

        return await user_manager.get_user_node_models(username)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.delete("/users/{username}/node-models", status_code=204, tags=["Admin - Node-Model Access"])
async def revoke_node_model_access(
    username: str,
    request: AssignNodeModelRequest,
    admin: str = Depends(verify_admin)
):
    """
    Revoke user access to a specific node+model combination (Admin only).
    """
    try:
        await user_manager.revoke_node_model(username, request.node_id, request.model_name)

        # Invalidate caches
        from app.redis import redis_manager
        await redis_manager.delete(f"user_node_access:{username}")
        await redis_manager.delete(f"user_node_model_access:{username}")

        return None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/users/{username}/node-models", response_model=UserNodeModelsResponse, tags=["Admin - Node-Model Access"])
async def get_user_node_models_admin(
    username: str,
    admin: str = Depends(verify_admin)
):
    """
    Get user's allowed node-model combinations (Admin only).
    """
    result = await user_manager.get_user_node_models(username)
    if not result:
        raise HTTPException(status_code=404, detail="User not found")
    return result


@router.post("/users/{username}/node-models/all", response_model=UserNodeModelsResponse, tags=["Admin - Node-Model Access"])
async def grant_all_node_models(
    username: str,
    admin: str = Depends(verify_admin)
):
    """
    Grant user access to all node-model combinations by clearing restrictions (Admin only).
    """
    try:
        await user_manager.grant_all_node_models(username)

        # Invalidate caches
        from app.redis import redis_manager
        await redis_manager.delete(f"user_node_access:{username}")
        await redis_manager.delete(f"user_node_model_access:{username}")

        return await user_manager.get_user_node_models(username)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.delete("/users/{username}/node-models/all", status_code=204, tags=["Admin - Node-Model Access"])
async def revoke_all_node_models_admin(
    username: str,
    admin: str = Depends(verify_admin)
):
    """
    Revoke all node-model restrictions for user (Admin only).
    """
    try:
        await user_manager.revoke_all_node_models(username)

        # Invalidate caches
        from app.redis import redis_manager
        await redis_manager.delete(f"user_node_access:{username}")
        await redis_manager.delete(f"user_node_model_access:{username}")
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

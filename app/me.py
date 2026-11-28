"""The signed-in user's own pages: who they are, their API key, what they may use, what they used.

Everything here needs a sign-in session (``POST /auth/login``) and only ever
shows or changes the caller's own account.
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.auth import SessionUser, get_session_user
from app.services import account_service
from app.services.account_service import LoginRefused
from app.user_manager import user_manager

router = APIRouter(prefix="/me", tags=["Me"])


class ChangePasswordRequest(BaseModel):
    current_password: Optional[str] = Field(default=None, max_length=256)
    new_password: str = Field(min_length=8, max_length=256)


@router.get("")
async def me(user: SessionUser = Depends(get_session_user)) -> Dict[str, Any]:
    """The account: name, role, API key, limits, and how much it may use."""
    record = await user_manager.get_user_any(user.username) or {}
    limits = await user_manager.get_user_limit(user.username) or {}
    access = await user_manager.get_user_model_access(user.username)
    return {
        "username": user.username,
        "role": user.role,
        "created_at": user.created_at,
        "has_password": user.has_password,
        "token": record.get("token"),  # the API key for the model endpoints
        "limits": {"request_limit": limits.get("request_limit"), "token_limit": limits.get("token_limit")},
        "access": {"has_all_models": bool(access.get("has_all")), "model_count": len(access.get("models") or [])},
    }


@router.post("/token/refresh")
async def refresh_api_key(user: SessionUser = Depends(get_session_user)) -> Dict[str, str]:
    """Replace the API key. The old one stops working at once; the sign-in session stays."""
    refreshed = await user_manager.refresh_token(user.username)
    if not refreshed:
        raise HTTPException(status_code=404, detail="Account not found")
    return {"token": refreshed["token"]}


@router.post("/password")
async def change_password(
    payload: ChangePasswordRequest, user: SessionUser = Depends(get_session_user)
) -> Dict[str, Any]:
    """Change the sign-in password (or set the first one).

    Every other session of the account ends; the answer carries a fresh
    session token for this one.
    """
    try:
        account = await account_service.change_own_password(
            user.username, payload.current_password, payload.new_password)
    except LoginRefused as refused:
        raise HTTPException(status_code=refused.status, detail=refused.detail)
    except ValueError as problem:
        raise HTTPException(status_code=422, detail=str(problem))
    return {"token": account_service.issue_session(account), "has_password": True}


@router.get("/models")
async def my_models(user: SessionUser = Depends(get_session_user)) -> Dict[str, Any]:
    """The models and groups this account may call."""
    access = await user_manager.get_user_model_access(user.username)
    return {"has_all_models": bool(access.get("has_all")), "models": sorted(access.get("models") or [])}


@router.get("/usage")
async def my_usage(
    days: int = Query(30, ge=1, le=90), user: SessionUser = Depends(get_session_user)
) -> Dict[str, Any]:
    """Requests, tokens and cost of the last ``days`` days: in total, per model and per day."""
    from app import database
    from app.repositories.cost_report_repository import CostReportRepository, CostWindow

    account = await account_service.get_account(user.username)
    if account is None:
        raise HTTPException(status_code=404, detail="Account not found")
    now = datetime.now(timezone.utc)
    window = CostWindow(start=now - timedelta(days=days), end=now + timedelta(seconds=1), user_id=account.id)
    async with database.async_session_maker() as session:
        repo = CostReportRepository(session)
        totals = await repo.totals(window)
        totals.pop("by_billing_mode", None)
        return {
            "days": days,
            "totals": totals,
            "by_model": await repo.grouped(window, "model"),
            "daily": await repo.daily(window),
        }

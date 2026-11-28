"""Signing in and out.

``POST /auth/login`` turns a username and password — or, for a user account,
an API key — into a session token (app/sessions.py). The token goes in the
``Authorization: Bearer`` header of ``/admin/*`` and ``/me`` requests.
"""

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.auth import SessionUser, get_session_user
from app.config import get_settings
from app.services import account_service
from app.services.account_service import LoginRefused

router = APIRouter(prefix="/auth", tags=["Auth"])


class LoginRequest(BaseModel):
    """Either ``username`` + ``password``, or ``token`` (a user's API key)."""

    username: Optional[str] = Field(default=None, max_length=255)
    password: Optional[str] = Field(default=None, max_length=256)
    token: Optional[str] = Field(default=None, max_length=4096)


class LoginResponse(BaseModel):
    token: str  # the session token
    username: str
    role: str
    has_password: bool
    expires_in: int  # seconds


def client_address(request: Optional[Request]) -> Optional[str]:
    """The address a request came from, for throttling failed sign-ins."""
    client = getattr(request, "client", None)
    return getattr(client, "host", None)


async def login_response(payload: LoginRequest, request: Optional[Request]) -> LoginResponse:
    """Sign in and build the answer; shared with the admin panel's login endpoint."""
    try:
        if payload.token:
            account = await account_service.sign_in_with_api_key(payload.token, client_address(request))
        else:
            account = await account_service.sign_in(
                payload.username or "", payload.password or "", client_address(request))
    except LoginRefused as refused:
        raise HTTPException(status_code=refused.status, detail=refused.detail)
    return LoginResponse(
        token=account_service.issue_session(account), username=account.username, role=account.role,
        has_password=account.has_password, expires_in=int(get_settings().session_ttl_hours * 3600),
    )


@router.post("/login", response_model=LoginResponse)
async def login(payload: LoginRequest, request: Request) -> LoginResponse:
    """Sign in. 401 for wrong credentials, 429 after repeated failures."""
    return await login_response(payload, request)


@router.get("/session")
async def session(user: SessionUser = Depends(get_session_user)) -> Dict[str, Any]:
    """Who is signed in."""
    return {"authenticated": True, "username": user.username, "role": user.role, "has_password": user.has_password}


@router.post("/logout", status_code=204)
async def logout(user: SessionUser = Depends(get_session_user)) -> None:
    """Sign out everywhere: every session of this account ends."""
    await account_service.end_sessions(user.username)

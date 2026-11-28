"""Admin panel sign-in.

``POST /admin/auth/login`` signs an ADMIN account in and answers with a
session token (app/sessions.py). It used to compare the credentials with the
environment and hand back ``ADMIN_TOKEN`` itself; the static token is no
longer given to a browser.
"""

from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.auth import verify_admin
from app.auth_public import LoginRequest as _SignIn
from app.auth_public import login_response

router = APIRouter(prefix="/admin", tags=["Admin - Auth"])


class LoginRequest(BaseModel):
    username: str = Field(max_length=255)
    password: str = Field(max_length=256)


class LoginResponse(BaseModel):
    token: str
    username: str = "admin"
    role: str = "admin"
    expires_in: int = 0


@router.post("/auth/login", response_model=LoginResponse)
async def admin_login(request: LoginRequest, http_request: Request = None) -> LoginResponse:
    """Sign an admin in with username and password; answers with a session token.

    403 for an account that exists but is not an admin.
    """
    signed_in = await login_response(_SignIn(username=request.username, password=request.password), http_request)
    if signed_in.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    return LoginResponse(
        token=signed_in.token, username=signed_in.username, role=signed_in.role, expires_in=signed_in.expires_in)


@router.get("/session")
async def admin_session(admin: str = Depends(verify_admin)) -> Dict[str, Any]:
    """Is the caller an admin, and who. ``username`` is "admin" for the static token."""
    return {"authenticated": True, "role": "admin", "username": admin}

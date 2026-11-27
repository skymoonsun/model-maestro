"""
Admin login endpoint - no auth required.
Validates username/password against env, returns admin token on success.
"""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.auth import constant_time_equals
from app.config import get_settings

router = APIRouter(prefix="/admin/auth", tags=["Admin - Auth"])


class LoginRequest(BaseModel):
    username: str
    password: str


class LoginResponse(BaseModel):
    token: str


@router.post("/login", response_model=LoginResponse)
async def admin_login(request: LoginRequest):
    """
    Admin login - validates credentials against ADMIN_USERNAME and ADMIN_PASSWORD.
    Returns admin token on success. Token is used for subsequent API calls.
    """
    settings = get_settings()
    # Both comparisons always run, so a wrong username and a wrong password
    # take the same time.
    username_ok = constant_time_equals(request.username, settings.admin_username)
    password_ok = constant_time_equals(request.password, settings.admin_password)
    if not (username_ok and password_ok):
        raise HTTPException(status_code=401, detail="Invalid username or password")
    return LoginResponse(token=settings.admin_token)

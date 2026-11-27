"""Admin secrets are compared in constant time.

Bug: the admin token (``verify_admin``) and the admin login credentials were
compared with ``!=`` / ``==``, which returns as soon as the first differing
character is found and so leaks how much of a guess was correct through
response timing.
"""

import pytest
from fastapi import HTTPException

from app import admin_auth, auth
from app.config import get_settings


def test_constant_time_equals_matches_plain_equality():
    assert auth.constant_time_equals("s3cret-token", "s3cret-token") is True
    assert auth.constant_time_equals("s3cret-token", "s3cret-tokeN") is False
    assert auth.constant_time_equals("short", "a-much-longer-value") is False
    assert auth.constant_time_equals("", "") is True


def test_constant_time_equals_accepts_non_ascii_input():
    # hmac.compare_digest rejects non-ASCII str; a stray character in a
    # guessed token must be a clean mismatch, not a 500.
    assert auth.constant_time_equals("şifre", "şifre") is True
    assert auth.constant_time_equals("şifre", "sifre") is False


def _spy(monkeypatch, module):
    seen = []

    def constant_time_equals(a, b):
        seen.append((a, b))
        return a == b

    monkeypatch.setattr(module, "constant_time_equals", constant_time_equals, raising=False)
    return seen


@pytest.mark.asyncio
async def test_verify_admin_uses_the_constant_time_comparison(monkeypatch):
    seen = _spy(monkeypatch, auth)
    token = get_settings().admin_token

    assert await auth.verify_admin(authorization=f"Bearer {token}") == "admin"
    with pytest.raises(HTTPException) as exc:
        await auth.verify_admin(authorization="Bearer wrong-token")

    assert exc.value.status_code == 403
    assert seen == [(token, token), ("wrong-token", token)]


@pytest.mark.asyncio
async def test_admin_login_uses_the_constant_time_comparison(monkeypatch):
    seen = _spy(monkeypatch, admin_auth)
    settings = get_settings()

    ok = await admin_auth.admin_login(
        admin_auth.LoginRequest(username=settings.admin_username, password=settings.admin_password)
    )
    with pytest.raises(HTTPException) as exc:
        await admin_auth.admin_login(
            admin_auth.LoginRequest(username=settings.admin_username, password="nope")
        )

    assert ok.token == settings.admin_token
    assert exc.value.status_code == 401
    assert (settings.admin_password, settings.admin_password) in seen
    assert ("nope", settings.admin_password) in seen


@pytest.mark.asyncio
async def test_admin_login_rejects_a_wrong_username_with_the_right_password():
    settings = get_settings()

    with pytest.raises(HTTPException) as exc:
        await admin_auth.admin_login(
            admin_auth.LoginRequest(username="not-admin", password=settings.admin_password)
        )

    assert exc.value.status_code == 401

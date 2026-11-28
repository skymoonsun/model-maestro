"""Sign-in sessions: short-lived tokens for the admin panel and the user's own pages.

A session token is NOT an API key. An API key is permanent and opens the
model endpoints; a session token expires, opens ``/admin/*`` (for admins) and
``/me`` (for everyone), and is rejected by the model endpoints. Neither can
be used in place of the other.

A session token carries the user's ``session_version``. Changing the
password, the role or the active flag raises that number, which ends every
session issued before — a stolen session does not outlive a password change.
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import jwt

from app.config import get_settings

AUDIENCE = "maestro-session"
ISSUER = "model-maestro"


def create_session_token(username: str, role: str, version: int, ttl_hours: Optional[float] = None) -> str:
    """A signed session token for a user."""
    settings = get_settings()
    now = datetime.now(timezone.utc)
    hours = float(ttl_hours if ttl_hours is not None else settings.session_ttl_hours)
    payload = {
        "sub": username, "role": role, "sv": int(version), "typ": "session",
        "iat": int(now.timestamp()), "exp": int((now + timedelta(hours=hours)).timestamp()),
        "iss": ISSUER, "aud": AUDIENCE,
    }
    return jwt.encode(payload, settings.jwt_secret_key, algorithm="HS256")


def decode_session_token(token: str) -> Optional[Dict[str, Any]]:
    """The claims of a valid, unexpired session token; None for anything else (an API key included)."""
    try:
        claims = jwt.decode(
            token, get_settings().jwt_secret_key, algorithms=["HS256"],
            audience=AUDIENCE, issuer=ISSUER, options={"require": ["exp", "sub", "aud", "iss"]},
        )
    except jwt.InvalidTokenError:
        return None
    if claims.get("typ") != "session" or not isinstance(claims.get("sub"), str):
        return None
    return claims


def is_session_token(token: str) -> bool:
    """Is this one of our session tokens, even an expired one?

    Lets a caller tell "your session ran out, sign in again" from "this is
    not a credential at all".
    """
    try:
        claims = jwt.decode(
            token, get_settings().jwt_secret_key, algorithms=["HS256"],
            audience=AUDIENCE, issuer=ISSUER, options={"verify_exp": False},
        )
    except jwt.InvalidTokenError:
        return False
    return claims.get("typ") == "session"

"""Hashing and checking login passwords.

scrypt from the standard library — no extra dependency, and memory-hard. A
stored hash names its own parameters, so they can be raised later without
invalidating existing passwords:

    scrypt$<n>$<r>$<p>$<salt, base64>$<hash, base64>

Hashing takes tens of milliseconds on purpose. The ``*_async`` forms run it
in a worker thread so that it does not stall the event loop.
"""

import asyncio
import base64
import hashlib
import hmac
import secrets
from typing import Optional

MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 256

_N, _R, _P = 2 ** 15, 8, 1
_KEY_LENGTH = 32
_MAX_MEMORY = 128 * 1024 * 1024  # scrypt needs about 128 * n * r bytes


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=_KEY_LENGTH, maxmem=_MAX_MEMORY)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def password_problem(password: object) -> Optional[str]:
    """Why a new password is not acceptable, or None when it is."""
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
        return f"The password must have at least {MIN_PASSWORD_LENGTH} characters"
    if len(password) > MAX_PASSWORD_LENGTH:
        return f"The password must have at most {MAX_PASSWORD_LENGTH} characters"
    return None


def hash_password(password: str) -> str:
    """A salted hash of a password, for storing."""
    salt = secrets.token_bytes(16)
    return f"scrypt${_N}${_R}${_P}${_b64(salt)}${_b64(_scrypt(password, salt, _N, _R, _P))}"


def verify_password(password: str, stored: Optional[str]) -> bool:
    """Does a password match a stored hash? False for anything that is not a hash of ours."""
    try:
        scheme, n, r, p, salt, expected = (stored or "").split("$")
        if scheme != "scrypt" or not isinstance(password, str) or len(password) > MAX_PASSWORD_LENGTH:
            return False
        n, r, p = int(n), int(r), int(p)
        # A stored value is trusted to be ours, but not to make us allocate without bound.
        if not (2 <= n <= 2 ** 20 and 1 <= r <= 32 and 1 <= p <= 16):
            return False
        actual = _scrypt(password, base64.b64decode(salt), n, r, p)
        return hmac.compare_digest(actual, base64.b64decode(expected))
    except (ValueError, TypeError):
        return False


# Checked when there is no real hash to check, so that a login for an unknown
# user takes as long as one for a known user with a wrong password.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


def verify_against_nothing(password: str) -> bool:
    """Spend the time a real check would take; always False."""
    verify_password(password if isinstance(password, str) else "", _DUMMY_HASH)
    return False


async def hash_password_async(password: str) -> str:
    """``hash_password`` off the event loop."""
    return await asyncio.to_thread(hash_password, password)


async def verify_password_async(password: str, stored: Optional[str]) -> bool:
    """``verify_password`` off the event loop; without a stored hash the time is spent anyway."""
    if not stored:
        return await asyncio.to_thread(verify_against_nothing, password)
    return await asyncio.to_thread(verify_password, password, stored)

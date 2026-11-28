"""Sign-in accounts: passwords, roles, sessions, and the first admin.

A user row is two things at once. Its API key opens the model endpoints and
never expires. Its account — a password, a role, sign-in sessions — is what
this module is about: who may enter the admin panel and the user's own pages.

Rules kept here, in one place:

- A wrong password and an unknown user look the same and take the same time.
- Repeated failures from one address for one name are refused for a while.
- An API key signs a ``user`` in, never an ``admin``: a leaked key must not
  open the admin panel.
- Changing a password, a role or the active flag ends the sessions issued
  before.
- The last active admin can be neither demoted nor deactivated.
"""

import hashlib
import logging
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from sqlalchemy import func, select

from app import passwords, sessions
from app.models_db import User

logger = logging.getLogger(__name__)

ROLES = ("user", "admin")
MAX_FAILURES = 5
FAILURE_WINDOW_SEC = 15 * 60
_FAIL_PREFIX = "maestro:login:fail:"

# Without Redis: key -> (failures, window end).
_local_failures: Dict[str, Tuple[int, float]] = {}


class LoginRefused(Exception):
    """A sign-in that is not let through. ``status``: 401 (wrong) or 429 (too many attempts)."""

    def __init__(self, status: int, detail: str):
        self.status, self.detail = status, detail
        super().__init__(detail)


class LastAdminError(Exception):
    """The change would leave the gateway without an active admin."""


@dataclass(frozen=True)
class Account:
    id: int
    username: str
    role: str
    is_active: bool
    has_password: bool
    session_version: int
    created_at: Optional[str]


def _account(user: User) -> Account:
    created = user.created_at
    return Account(
        id=user.id, username=user.username, role=user.role or "user", is_active=bool(user.is_active),
        has_password=bool(user.hashed_password), session_version=int(user.session_version or 0),
        created_at=created.isoformat() if hasattr(created, "isoformat") else (str(created) if created else None),
    )


def _session():
    from app import database

    return database.async_session_maker()


async def _find(session: Any, username: str) -> Optional[User]:
    return (await session.execute(select(User).where(User.username == username).limit(1))).scalar_one_or_none()


async def get_account(username: str) -> Optional[Account]:
    """The account behind a username, active or not; None when there is no such user."""
    async with _session() as session:
        user = await _find(session, username)
        return _account(user) if user is not None else None


def issue_session(account: Account) -> str:
    """A session token for an account."""
    return sessions.create_session_token(account.username, account.role, account.session_version)


# --- throttling -------------------------------------------------------------------

def _redis() -> Optional[Any]:
    from app import redis as redis_module

    manager = getattr(redis_module, "redis_manager", None)
    if manager is None or not getattr(manager, "_connected", False):
        return None
    return getattr(manager, "redis_client", None)


def _throttle_key(name: str, client: Optional[str]) -> str:
    digest = hashlib.sha256(f"{name.strip().lower()}|{client or ''}".encode("utf-8")).hexdigest()[:32]
    return _FAIL_PREFIX + digest


async def _too_many_failures(key: str) -> bool:
    client = _redis()
    if client is not None:
        try:
            return int(await client.get(key) or 0) >= MAX_FAILURES
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[Auth] failure count unreadable: {exc}")
    count, until = _local_failures.get(key, (0, 0.0))
    return count >= MAX_FAILURES and until > time.time()


async def _note_failure(key: str) -> None:
    client = _redis()
    if client is not None:
        try:
            if await client.incr(key) == 1:
                await client.expire(key, FAILURE_WINDOW_SEC)
            return
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[Auth] failure not counted in Redis: {exc}")
    now = time.time()
    count, until = _local_failures.get(key, (0, 0.0))
    _local_failures[key] = (count + 1, until) if until > now else (1, now + FAILURE_WINDOW_SEC)
    if len(_local_failures) > 10_000:  # a bounded memory of failures, oldest windows first
        for stale in [k for k, (_, end) in _local_failures.items() if end <= now]:
            _local_failures.pop(stale, None)


async def _clear_failures(key: str) -> None:
    _local_failures.pop(key, None)
    client = _redis()
    if client is not None:
        try:
            await client.delete(key)
        except Exception:  # noqa: BLE001
            pass


# --- signing in -------------------------------------------------------------------

async def sign_in(username: str, password: str, client: Optional[str] = None) -> Account:
    """Check a username and password.

    Raises:
        LoginRefused: 401 for a wrong name or password (indistinguishable),
            429 after too many failures for this name from this address.
    """
    key = _throttle_key(username or "", client)
    if await _too_many_failures(key):
        raise LoginRefused(429, "Too many failed sign-in attempts. Try again later.")
    async with _session() as session:
        user = await _find(session, username) if isinstance(username, str) and username else None
        stored = user.hashed_password if user is not None and user.is_active else None
        account = _account(user) if user is not None else None
    # The hash is checked whether or not there is one to check: an unknown
    # user must not answer faster than a wrong password.
    if not await passwords.verify_password_async(password, stored) or account is None:
        await _note_failure(key)
        raise LoginRefused(401, "Invalid username or password")
    await _clear_failures(key)
    return account


async def sign_in_with_api_key(token: str, client: Optional[str] = None) -> Account:
    """Sign a user in with their API key. An admin account cannot be entered this way.

    Raises:
        LoginRefused: 401 for a key that is not an active user's (or an
            admin's), 429 after too many failures from this address.
    """
    key = _throttle_key("api-key", client)
    if await _too_many_failures(key):
        raise LoginRefused(429, "Too many failed sign-in attempts. Try again later.")
    account: Optional[Account] = None
    if isinstance(token, str) and token:
        from app.user_manager import user_manager

        username = await user_manager.verify_token(token)
        account = await get_account(username) if username else None
    if account is None or not account.is_active or account.role == "admin":
        await _note_failure(key)
        raise LoginRefused(401, "Invalid API key, or an account that must sign in with its password")
    await _clear_failures(key)
    return account


# --- changing an account ------------------------------------------------------------

async def set_password(username: str, new_password: str) -> Optional[Account]:
    """Give an account a new password and end its sessions. None when there is no such user.

    Raises:
        ValueError: the password is not acceptable (too short, too long).
    """
    problem = passwords.password_problem(new_password)
    if problem:
        raise ValueError(problem)
    hashed = await passwords.hash_password_async(new_password)
    async with _session() as session:
        user = await _find(session, username)
        if user is None:
            return None
        user.hashed_password = hashed
        user.session_version = int(user.session_version or 0) + 1
        await session.commit()
        return _account(user)


async def change_own_password(username: str, current_password: Optional[str], new_password: str) -> Account:
    """A signed-in user changes their password.

    The current password is required when the account has one; an account
    that signed in with its API key and has none may set its first.

    Raises:
        LoginRefused: 401 when the current password is wrong.
        ValueError: the new password is not acceptable.
    """
    async with _session() as session:
        user = await _find(session, username)
        stored = user.hashed_password if user is not None else None
    if stored and not await passwords.verify_password_async(current_password or "", stored):
        raise LoginRefused(401, "The current password is wrong")
    account = await set_password(username, new_password)
    if account is None:
        raise LoginRefused(401, "Unknown account")
    return account


async def end_sessions(username: str) -> None:
    """End every sign-in session of an account."""
    async with _session() as session:
        user = await _find(session, username)
        if user is not None:
            user.session_version = int(user.session_version or 0) + 1
            await session.commit()


async def update_account(
    username: str, role: Optional[str] = None, is_active: Optional[bool] = None
) -> Optional[Account]:
    """Change an account's role and/or active flag; its sessions end when either changes.

    Raises:
        ValueError: an unknown role.
        LastAdminError: the change would leave no active admin.
    """
    if role is not None and role not in ROLES:
        raise ValueError(f"role must be one of: {', '.join(ROLES)}")
    async with _session() as session:
        user = await _find(session, username)
        if user is None:
            return None
        was_admin = (user.role or "user") == "admin" and bool(user.is_active)
        new_role = role if role is not None else (user.role or "user")
        new_active = is_active if is_active is not None else bool(user.is_active)
        if was_admin and not (new_role == "admin" and new_active):
            others = (await session.execute(
                select(func.count(User.id)).where(
                    User.role == "admin", User.is_active.is_(True), User.id != user.id)
            )).scalar() or 0
            if others == 0:
                raise LastAdminError("This is the only active admin; make another account an admin first")
        changed = new_role != (user.role or "user") or new_active != bool(user.is_active)
        user.role, user.is_active = new_role, new_active
        if changed:
            user.session_version = int(user.session_version or 0) + 1
        await session.commit()
        return _account(user)


# --- the first admin ----------------------------------------------------------------

_WEAK_FIRST_PASSWORDS = ("admin", "password", "changeme", "12345678")


async def seed_admin_user() -> str:
    """Create the first admin account from ``ADMIN_USERNAME`` / ``ADMIN_PASSWORD`` when there is no admin yet.

    Returns what happened: ``exists`` (an admin is already there — nothing is
    touched, not even its password), ``created``, ``promoted`` (a user of that
    name existed without being an admin) or ``skipped`` (no usable password
    configured; the panel is then entered with ADMIN_TOKEN).
    """
    from app.config import get_settings

    settings = get_settings()
    username = (settings.admin_username or "").strip()
    password = settings.admin_password or ""
    async with _session() as session:
        admins = (await session.execute(
            select(func.count(User.id)).where(User.role == "admin", User.is_active.is_(True)))).scalar() or 0
        if admins:
            return "exists"
        if not username or passwords.password_problem(password) or password.lower() in _WEAK_FIRST_PASSWORDS:
            logger.warning(
                "[Auth] no admin account exists and ADMIN_PASSWORD is unset or too weak to use "
                "(at least 8 characters, not a well-known default): no account was created. "
                "Sign in to the panel with ADMIN_TOKEN, or set ADMIN_PASSWORD and restart."
            )
            return "skipped"
        hashed = await passwords.hash_password_async(password)
        user = await _find(session, username)
        if user is None:
            from app.user_manager import user_manager

            session.add(User(
                username=username, token=user_manager._generate_token(username), is_active=True,
                role="admin", hashed_password=hashed,
            ))
            outcome = "created"
        else:
            user.role, user.is_active = "admin", True
            if not user.hashed_password:
                user.hashed_password = hashed
            outcome = "promoted"
        await session.commit()
    logger.info(f"[Auth] admin account '{username}' {outcome}")
    return outcome

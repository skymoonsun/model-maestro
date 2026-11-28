"""Sign-in accounts: passwords, roles, sessions, the admin panel's way in, and the user's own pages."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app import admin, admin_auth, auth, auth_public, me, sessions
from app.config import get_settings
from app.models import SetPasswordRequest, UserUpdateRequest
from app.models_db import (
    AuditLog,
    Credential,
    OllamaNode,
    User,
    UserActivityLog,
    UserLimit,
    UserModel,
)
from app.services import account_service
from app.user_manager import user_manager
from tests._sqlite_session import open_sqlite_session, session_maker_for

PASSWORD = "a long enough password"


class _Redis:
    """The few commands the token cache and the login throttle use."""

    def __init__(self):
        self.store = {}

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value, expire=None):
        self.store[key] = value
        return True

    async def delete(self, key):
        return self.store.pop(key, None) is not None

    async def incr(self, key):
        self.store[key] = int(self.store.get(key, 0)) + 1
        return self.store[key]

    async def expire(self, key, seconds):
        return True


@pytest.fixture
def db(monkeypatch):
    import app.database as database
    import app.redis as redis_module
    import app.user_manager as user_manager_module

    adapter = open_sqlite_session([
        Credential.__table__, OllamaNode.__table__, User.__table__, UserModel.__table__, UserLimit.__table__,
        UserActivityLog.__table__, AuditLog.__table__,
    ])
    maker = session_maker_for(adapter)
    redis = _Redis()
    manager = SimpleNamespace(redis_client=redis, _connected=True, get=redis.get, set=redis.set, delete=redis.delete)
    monkeypatch.setattr(database, "async_session_maker", maker)
    monkeypatch.setattr(user_manager_module, "async_session_maker", maker)
    monkeypatch.setattr(redis_module, "redis_manager", manager)
    account_service._local_failures.clear()
    return SimpleNamespace(session=adapter, redis=redis)


async def _user(db, name="alice", role="user", password=PASSWORD, active=True):
    created = await user_manager.create_user(name)
    row = (await db.session.execute(select(User).where(User.username == name))).scalar_one()
    row.role, row.is_active = role, active
    await db.session.commit()
    if password:
        await account_service.set_password(name, password)
    return created["token"]


def _bearer(token):
    return f"Bearer {token}"


async def _login(**fields):
    return await auth_public.login_response(auth_public.LoginRequest(**fields), None)


async def _status(awaitable):
    with pytest.raises(HTTPException) as exc:
        await awaitable
    return exc.value.status_code


# --- signing in -------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_password_sign_in_gives_a_session_that_is_not_the_api_key(db):
    api_key = await _user(db, "root", role="admin")

    signed_in = await _login(username="root", password=PASSWORD)

    assert (signed_in.username, signed_in.role, signed_in.has_password) == ("root", "admin", True)
    assert signed_in.token != api_key and signed_in.expires_in == int(get_settings().session_ttl_hours * 3600)
    assert await auth.verify_admin(authorization=_bearer(signed_in.token)) == "root"
    assert (await auth.get_session_user(authorization=_bearer(signed_in.token))).role == "admin"


@pytest.mark.asyncio
async def test_wrong_password_unknown_user_and_inactive_account_all_look_the_same(db):
    await _user(db)
    await _user(db, "gone", active=False)

    outcomes = set()
    for fields in ({"username": "alice", "password": "wrong password"},
                   {"username": "nobody", "password": PASSWORD},
                   {"username": "gone", "password": PASSWORD},
                   {"username": "", "password": ""}):
        with pytest.raises(HTTPException) as exc:
            await _login(**fields)
        outcomes.add((exc.value.status_code, exc.value.detail))

    assert outcomes == {(401, "Invalid username or password")}


@pytest.mark.asyncio
async def test_repeated_failures_are_refused_for_a_while_even_with_the_right_password(db):
    await _user(db)

    for _ in range(account_service.MAX_FAILURES):
        assert await _status(_login(username="alice", password="guess")) == 401
    locked = await _status(_login(username="alice", password=PASSWORD))
    someone_else = await _user(db, "bob")

    assert locked == 429
    assert (await _login(username="bob", password=PASSWORD)).username == "bob" and someone_else


@pytest.mark.asyncio
async def test_a_good_sign_in_forgets_earlier_failures(db):
    await _user(db)

    for _ in range(account_service.MAX_FAILURES - 1):
        await _status(_login(username="alice", password="guess"))
    await _login(username="alice", password=PASSWORD)
    for _ in range(account_service.MAX_FAILURES - 1):
        await _status(_login(username="alice", password="guess"))

    assert (await _login(username="alice", password=PASSWORD)).username == "alice"


@pytest.mark.asyncio
async def test_the_throttle_works_without_redis_too(db, monkeypatch):
    import app.redis as redis_module

    await _user(db)
    monkeypatch.setattr(redis_module, "redis_manager", None)

    for _ in range(account_service.MAX_FAILURES):
        with pytest.raises(account_service.LoginRefused):
            await account_service.sign_in("alice", "guess", "10.0.0.1")
    with pytest.raises(account_service.LoginRefused) as locked:
        await account_service.sign_in("alice", PASSWORD, "10.0.0.1")
    from_elsewhere = await account_service.sign_in("alice", PASSWORD, "10.0.0.2")

    assert locked.value.status == 429 and from_elsewhere.username == "alice"


@pytest.mark.asyncio
async def test_an_api_key_signs_a_user_in_but_never_an_admin(db):
    user_key = await _user(db, "alice", password=None)
    admin_key = await _user(db, "root", role="admin")

    signed_in = await _login(token=user_key)

    assert (signed_in.username, signed_in.role, signed_in.has_password) == ("alice", "user", False)
    assert await _status(_login(token=admin_key)) == 401
    assert await _status(_login(token="not-a-key")) == 401


# --- what opens what ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_what_opens_the_admin_api(db):
    user_key = await _user(db, "alice")
    admin_key = await _user(db, "root", role="admin")
    user_session = (await _login(username="alice", password=PASSWORD)).token
    expired = sessions.create_session_token("root", "admin", 1, ttl_hours=-1)

    assert await auth.verify_admin(authorization=_bearer(get_settings().admin_token)) == "admin"
    assert await _status(auth.verify_admin(authorization=_bearer(user_session))) == 403
    assert await _status(auth.verify_admin(authorization=_bearer(admin_key))) == 403   # an API key is not a sign-in
    assert await _status(auth.verify_admin(authorization=_bearer(user_key))) == 403
    assert await _status(auth.verify_admin(authorization=_bearer(expired))) == 401     # "sign in again"
    assert await _status(auth.verify_admin(authorization=None)) == 401


@pytest.mark.asyncio
async def test_a_session_is_not_an_api_key_and_the_static_token_is_not_a_person(db):
    await _user(db)
    session_token = (await _login(username="alice", password=PASSWORD)).token

    assert await _status(auth.get_current_user(authorization=_bearer(session_token))) == 401
    assert await _status(auth.get_session_user(authorization=_bearer(get_settings().admin_token))) == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["password", "role", "deactivated", "logout"])
async def test_a_session_ends_when_the_account_changes(db, change):
    await _user(db, "root", role="admin")
    await _user(db, "second", role="admin")
    token = (await _login(username="root", password=PASSWORD)).token
    assert await auth.verify_admin(authorization=_bearer(token)) == "root"

    if change == "password":
        await account_service.set_password("root", "another long password")
    elif change == "role":
        await account_service.update_account("root", role="user")
    elif change == "deactivated":
        await account_service.update_account("root", is_active=False)
    else:
        await auth_public.logout(user=await auth.get_session_user(authorization=_bearer(token)))

    assert await _status(auth.verify_admin(authorization=_bearer(token))) == 401


# --- the admin panel's own endpoints ---------------------------------------------------

@pytest.mark.asyncio
async def test_admin_login_takes_admins_only_and_no_longer_hands_out_the_static_token(db):
    await _user(db, "alice")
    await _user(db, "root", role="admin")

    signed_in = await admin_auth.admin_login(admin_auth.LoginRequest(username="root", password=PASSWORD))
    who = await admin_auth.admin_session(admin=await auth.verify_admin(authorization=_bearer(signed_in.token)))

    assert signed_in.token != get_settings().admin_token and who == {
        "authenticated": True, "role": "admin", "username": "root"}
    assert await _status(admin_auth.admin_login(admin_auth.LoginRequest(username="alice", password=PASSWORD))) == 403
    assert await _status(admin_auth.admin_login(admin_auth.LoginRequest(username="root", password="nope"))) == 401


@pytest.mark.asyncio
async def test_an_admin_sets_passwords_and_roles_and_it_is_recorded(db):
    await _user(db, "alice", password=None)

    await admin.set_user_password_admin("alice", SetPasswordRequest(password=PASSWORD), admin="root")
    promoted = await admin.update_user_admin(
        "alice", is_active=None, payload=UserUpdateRequest(role="admin"), admin="root")
    listed = await admin.list_users_admin(admin="root")

    audit = (await db.session.execute(select(AuditLog).order_by(AuditLog.id))).scalars().all()
    assert (promoted.role, promoted.has_password) == ("admin", True)
    assert [(u.username, u.role, u.has_password) for u in listed] == [("alice", "admin", True)]
    assert (await _login(username="alice", password=PASSWORD)).role == "admin"
    assert [(a.action, a.entity_id, a.details.get("by")) for a in audit] == [
        ("set_user_password", "alice", "root"), ("update_user", "alice", "root")]
    assert PASSWORD not in str([a.details for a in audit])


@pytest.mark.asyncio
async def test_the_last_admin_cannot_be_demoted_or_deactivated(db):
    await _user(db, "root", role="admin")
    await _user(db, "alice")

    demote = await _status(admin.update_user_admin(
        "root", is_active=None, payload=UserUpdateRequest(role="user"), admin="root"))
    deactivate = await _status(admin.update_user_admin("root", is_active=False, payload=None, admin="root"))
    await admin.update_user_admin("alice", is_active=None, payload=UserUpdateRequest(role="admin"), admin="root")
    now_allowed = await admin.update_user_admin(
        "root", is_active=None, payload=UserUpdateRequest(role="user"), admin="root")

    assert (demote, deactivate, now_allowed.role) == (409, 409, "user")


@pytest.mark.asyncio
async def test_the_old_way_of_toggling_a_user_still_works_and_bad_requests_are_refused(db):
    key = await _user(db, "alice")
    assert await auth.get_current_user(authorization=_bearer(key)) == "alice"

    off = await admin.update_user_admin("alice", is_active=False, payload=None, admin="root")

    assert off.is_active is False
    assert await _status(auth.get_current_user(authorization=_bearer(key))) == 401  # the cached key is dropped
    assert await _status(admin.update_user_admin("alice", is_active=None, payload=None, admin="root")) == 422
    assert await _status(admin.update_user_admin("ghost", is_active=True, payload=None, admin="root")) == 404
    assert await _status(admin.set_user_password_admin(
        "ghost", SetPasswordRequest(password=PASSWORD), admin="root")) == 404


# --- the first admin ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_first_admin_is_created_once_from_the_environment(db, monkeypatch):
    monkeypatch.setattr(get_settings(), "admin_username", "root")
    monkeypatch.setattr(get_settings(), "admin_password", PASSWORD)

    first = await account_service.seed_admin_user()
    monkeypatch.setattr(get_settings(), "admin_password", "a different password")
    second = await account_service.seed_admin_user()

    assert (first, second) == ("created", "exists")
    assert (await _login(username="root", password=PASSWORD)).role == "admin"  # the password was not overwritten


@pytest.mark.asyncio
@pytest.mark.parametrize("password", ["", "admin", "short", "Password"])
async def test_no_admin_is_created_from_a_missing_or_well_known_password(db, monkeypatch, password):
    monkeypatch.setattr(get_settings(), "admin_username", "admin")
    monkeypatch.setattr(get_settings(), "admin_password", password)

    assert await account_service.seed_admin_user() == "skipped"
    assert (await db.session.execute(select(User))).scalars().all() == []


@pytest.mark.asyncio
async def test_an_existing_user_of_that_name_becomes_the_admin_and_keeps_its_password(db, monkeypatch):
    await _user(db, "root", password="the password it already had")
    monkeypatch.setattr(get_settings(), "admin_username", "root")
    monkeypatch.setattr(get_settings(), "admin_password", PASSWORD)

    assert await account_service.seed_admin_user() == "promoted"
    assert (await _login(username="root", password="the password it already had")).role == "admin"


def test_there_is_no_default_admin_password():
    from app.config import Settings

    assert Settings.model_fields["admin_password"].default == ""


# --- the user's own pages -------------------------------------------------------------

async def _signed_in(db, name="alice", **kw):
    key = await _user(db, name, **kw)
    token = (await _login(username=name, password=PASSWORD)).token
    return await auth.get_session_user(authorization=_bearer(token)), key


@pytest.mark.asyncio
async def test_me_shows_the_account_and_its_api_key(db):
    user, key = await _signed_in(db)
    await user_manager.assign_models_to_user("alice", ["big", "small"])
    await user_manager.set_user_limit("alice", request_limit=100, token_limit=None)

    profile = await me.me(user=user)
    models = await me.my_models(user=user)

    assert (profile["username"], profile["role"], profile["has_password"], profile["token"]) == (
        "alice", "user", True, key)
    assert profile["limits"] == {"request_limit": 100, "token_limit": None}
    assert profile["access"] == {"has_all_models": False, "model_count": 2}
    assert models == {"has_all_models": False, "models": ["big", "small"]}


@pytest.mark.asyncio
async def test_a_user_can_replace_their_api_key_without_losing_the_session(db):
    user, old_key = await _signed_in(db)
    token = sessions.create_session_token("alice", "user", (await account_service.get_account("alice")).session_version)

    new_key = (await me.refresh_api_key(user=user))["token"]

    assert new_key != old_key and await auth.get_current_user(authorization=_bearer(new_key)) == "alice"
    assert await _status(auth.get_current_user(authorization=_bearer(old_key))) == 401
    assert (await auth.get_session_user(authorization=_bearer(token))).username == "alice"


@pytest.mark.asyncio
async def test_changing_the_password_needs_the_current_one_and_returns_a_fresh_session(db):
    user, _ = await _signed_in(db)
    old_session = sessions.create_session_token(
        "alice", "user", (await account_service.get_account("alice")).session_version)

    wrong = await _status(me.change_password(
        me.ChangePasswordRequest(current_password="guess", new_password="brand new password"), user=user))
    changed = await me.change_password(
        me.ChangePasswordRequest(current_password=PASSWORD, new_password="brand new password"), user=user)

    assert wrong == 401
    assert await _status(auth.get_session_user(authorization=_bearer(old_session))) == 401
    assert (await auth.get_session_user(authorization=_bearer(changed["token"]))).username == "alice"
    assert (await _login(username="alice", password="brand new password")).username == "alice"


@pytest.mark.asyncio
async def test_an_account_without_a_password_can_set_its_first_one(db):
    key = await _user(db, "alice", password=None)
    user = await auth.get_session_user(authorization=_bearer((await _login(token=key)).token))

    changed = await me.change_password(me.ChangePasswordRequest(new_password=PASSWORD), user=user)

    assert changed["has_password"] is True and (await _login(username="alice", password=PASSWORD)).has_password


@pytest.mark.asyncio
async def test_usage_is_the_callers_own_and_nobody_elses(db):
    user, _ = await _signed_in(db)
    await _user(db, "bob")
    ids = {u.username: u.id for u in (await db.session.execute(select(User))).scalars().all()}
    now = datetime.now(timezone.utc) - timedelta(minutes=5)
    db.session.add_all([
        UserActivityLog(user_id=ids["alice"], model_name="big", request_type="chat", total_tokens=100,
                        prompt_tokens=80, completion_tokens=20, cost_usd=Decimal("0.25"), created_at=now),
        UserActivityLog(user_id=ids["alice"], model_name="big", request_type="chat", total_tokens=50,
                        prompt_tokens=40, completion_tokens=10, cost_usd=Decimal("0.10"),
                        created_at=now - timedelta(days=40)),
        UserActivityLog(user_id=ids["bob"], model_name="secret-project", request_type="chat", total_tokens=999,
                        prompt_tokens=999, completion_tokens=0, cost_usd=Decimal("9"), created_at=now),
    ])
    await db.session.commit()

    usage = await me.my_usage(days=30, user=user)

    assert (usage["totals"]["requests"], usage["totals"]["total_tokens"]) == (1, 100)
    assert usage["totals"]["cost_usd"] == pytest.approx(0.25)
    assert [row["model"] for row in usage["by_model"]] == ["big"] and "secret-project" not in str(usage)
    assert sum(day["requests"] for day in usage["daily"]) == 1

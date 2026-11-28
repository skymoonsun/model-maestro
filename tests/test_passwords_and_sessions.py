"""Login passwords and sign-in session tokens."""

import time

import jwt
import pytest

from app import passwords, sessions
from app.config import get_settings
from app.passwords import hash_password, password_problem, verify_password


def test_a_password_checks_against_its_hash_and_nothing_else():
    stored = hash_password("correct horse battery")

    assert stored.startswith("scrypt$") and "correct horse" not in stored
    assert verify_password("correct horse battery", stored) is True
    assert verify_password("correct horse batterY", stored) is False
    assert hash_password("correct horse battery") != stored  # salted


@pytest.mark.parametrize("stored", [None, "", "plain-text", "scrypt$oops", "bcrypt$1$2$3$4$5",
                                    "scrypt$1073741824$8$1$AAAA$AAAA", "scrypt$32768$8$1$not-base64!$x"])
def test_anything_that_is_not_one_of_our_hashes_matches_no_password(stored):
    assert verify_password("anything", stored) is False


def test_new_passwords_have_a_length_range():
    assert password_problem("short") and password_problem("x" * 257) and password_problem(None)
    assert password_problem("long enough") is None
    assert verify_password("x" * 300, hash_password("x" * 300)) is False  # never even hashed


@pytest.mark.asyncio
async def test_checking_without_a_stored_hash_still_takes_the_time():
    started = time.perf_counter()
    assert await passwords.verify_password_async("guess", None) is False
    without_hash = time.perf_counter() - started
    started = time.perf_counter()
    assert await passwords.verify_password_async("guess", await passwords.hash_password_async("real one")) is False
    with_hash = time.perf_counter() - started

    assert without_hash > with_hash / 4  # the same order of work, not an instant answer


def test_a_session_token_names_the_user_and_expires():
    token = sessions.create_session_token("alice", "admin", 3)
    claims = sessions.decode_session_token(token)

    assert (claims["sub"], claims["role"], claims["sv"], claims["typ"]) == ("alice", "admin", 3, "session")
    assert 11.9 * 3600 < claims["exp"] - claims["iat"] <= 12 * 3600
    assert sessions.decode_session_token(sessions.create_session_token("alice", "user", 0, ttl_hours=-1)) is None


def test_only_a_session_token_is_a_session_token():
    secret = get_settings().jwt_secret_key
    api_key = jwt.encode({"username": "alice", "sub": "alice", "iss": "model-maestro", "aud": "llm-api"},
                         secret, algorithm="HS256")
    forged = jwt.encode({"sub": "alice", "role": "admin", "typ": "session", "exp": int(time.time()) + 600,
                         "iss": "model-maestro", "aud": "maestro-session"}, "another-secret", algorithm="HS256")
    no_expiry = jwt.encode({"sub": "alice", "typ": "session", "iss": "model-maestro", "aud": "maestro-session"},
                           secret, algorithm="HS256")
    wrong_kind = jwt.encode({"sub": "alice", "typ": "api", "exp": int(time.time()) + 600,
                             "iss": "model-maestro", "aud": "maestro-session"}, secret, algorithm="HS256")

    for token in (api_key, forged, no_expiry, wrong_kind, "not-a-token", ""):
        assert sessions.decode_session_token(token) is None

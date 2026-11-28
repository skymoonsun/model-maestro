"""Credential secrets are encrypted before they reach the database."""

from types import SimpleNamespace

import pytest

from app import crypto
from app.crypto import decrypt_secret, encrypt_secret


def test_secret_round_trips_and_is_not_stored_in_plaintext():
    data = {"api_key": "sk-abc123", "region": "us-east-1"}

    token = encrypt_secret(data)

    assert isinstance(token, str)
    assert "sk-abc123" not in token
    assert decrypt_secret(token) == data


def test_empty_secret_round_trips():
    assert decrypt_secret(encrypt_secret({})) == {}


def test_dedicated_key_takes_precedence_over_the_jwt_secret(monkeypatch):
    jwt_only = SimpleNamespace(credential_encryption_key=None, jwt_secret_key="jwt-secret")
    dedicated = SimpleNamespace(credential_encryption_key="vault-key", jwt_secret_key="jwt-secret")

    monkeypatch.setattr(crypto, "get_settings", lambda: jwt_only)
    token_under_jwt_secret = encrypt_secret({"api_key": "k"})

    monkeypatch.setattr(crypto, "get_settings", lambda: dedicated)
    assert decrypt_secret(encrypt_secret({"api_key": "k"})) == {"api_key": "k"}
    with pytest.raises(crypto.SecretDecryptionError):
        decrypt_secret(token_under_jwt_secret)


def test_dedicated_key_survives_a_jwt_secret_rotation(monkeypatch):
    before = SimpleNamespace(credential_encryption_key="vault-key", jwt_secret_key="jwt-old")
    after = SimpleNamespace(credential_encryption_key="vault-key", jwt_secret_key="jwt-new")

    monkeypatch.setattr(crypto, "get_settings", lambda: before)
    token = encrypt_secret({"api_key": "k"})

    monkeypatch.setattr(crypto, "get_settings", lambda: after)
    assert decrypt_secret(token) == {"api_key": "k"}


def test_garbage_is_reported_as_a_decryption_error():
    with pytest.raises(crypto.SecretDecryptionError):
        decrypt_secret("not-a-fernet-token")

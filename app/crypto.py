"""Symmetric encryption for credential secrets stored in the database.

Fernet (AES-128-CBC + HMAC-SHA256). The key is derived from
``CREDENTIAL_ENCRYPTION_KEY`` when it is set, otherwise from the
``JWT_SECRET_KEY`` the gateway already requires — so the vault works without
any new configuration.

Whoever changes the key material loses every stored secret: the ciphertext
can no longer be read and the credentials have to be entered again. Set a
dedicated ``CREDENTIAL_ENCRYPTION_KEY`` if the JWT secret is ever going to be
rotated.
"""

import base64
import hashlib
import json
from functools import lru_cache
from typing import Any, Dict

from cryptography.fernet import Fernet, InvalidToken

from app.config import get_settings


class SecretDecryptionError(Exception):
    """A stored secret could not be read (wrong key material or corrupted data)."""


def _key_material() -> str:
    settings = get_settings()
    material = getattr(settings, "credential_encryption_key", None) or settings.jwt_secret_key
    if not material:
        raise RuntimeError(
            "Neither CREDENTIAL_ENCRYPTION_KEY nor JWT_SECRET_KEY is set; "
            "cannot derive the credential encryption key."
        )
    return material


@lru_cache(maxsize=4)
def _fernet_for(material: str) -> Fernet:
    digest = hashlib.sha256(material.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(data: Dict[str, Any]) -> str:
    """Encrypt a JSON-serialisable secret dict into a URL-safe token."""
    raw = json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _fernet_for(_key_material()).encrypt(raw).decode("utf-8")


def decrypt_secret(token: str) -> Dict[str, Any]:
    """Decrypt a token produced by ``encrypt_secret``.

    Raises:
        SecretDecryptionError: the token was not written with the current key
            material, or is not a token at all.
    """
    try:
        raw = _fernet_for(_key_material()).decrypt(str(token).encode("utf-8"))
        return json.loads(raw.decode("utf-8"))
    except (InvalidToken, ValueError, TypeError) as exc:
        raise SecretDecryptionError("stored secret could not be decrypted") from exc

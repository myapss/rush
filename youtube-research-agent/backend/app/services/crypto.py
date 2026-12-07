"""Encryption at rest for the YouTube refresh token (Fernet, AES-128-CBC + HMAC)."""

from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken


class SecretBoxError(Exception):
    pass


class SecretBox:
    def __init__(self, key: str | None) -> None:
        if not key:
            raise SecretBoxError("TOKEN_ENCRYPTION_KEY is not configured")
        # Accept any sufficiently long passphrase; derive a Fernet key from it.
        if len(key) < 32:
            raise SecretBoxError("TOKEN_ENCRYPTION_KEY must be at least 32 characters")
        self._f = Fernet(base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest()))

    def encrypt(self, value: str) -> str:
        return self._f.encrypt(value.encode()).decode()

    def decrypt(self, token: str) -> str:
        try:
            return self._f.decrypt(token.encode()).decode()
        except InvalidToken as exc:
            raise SecretBoxError("Stored token cannot be decrypted (TOKEN_ENCRYPTION_KEY changed?)") from exc

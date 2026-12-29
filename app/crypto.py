"""Encryption of webhook secrets at rest.

API keys are stored as hashes, because we only ever compare them. A webhook secret is different: to compute
an HMAC we need the original value. So it is encrypted (Fernet: AES-128-CBC + HMAC-SHA256) with a key that
lives in the environment, not in the database. A stolen database dump alone does not reveal the secrets."""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken, MultiFernet


class SecretBox:
    def __init__(self, keys: str) -> None:
        parts = [k.strip() for k in keys.split(",") if k.strip()]
        if not parts:
            raise RuntimeError("HOOKDRILL_ENCRYPTION_KEY is not set (run `make setup`, it writes one to .env)")
        try:
            self._f = MultiFernet([Fernet(k) for k in parts])
        except ValueError as e:
            raise RuntimeError("HOOKDRILL_ENCRYPTION_KEY must be 32 random bytes in url-safe base64") from e

    def encrypt(self, plain: str) -> str:
        return self._f.encrypt(plain.encode()).decode()

    def decrypt(self, token: str) -> str:
        try:
            return self._f.decrypt(token.encode()).decode()
        except InvalidToken as e:
            raise RuntimeError("cannot decrypt a stored secret: HOOKDRILL_ENCRYPTION_KEY does not match") from e

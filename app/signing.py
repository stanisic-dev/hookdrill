"""Webhook signature verification (Stripe-style): X-Timestamp + X-Signature: sha256=<hex HMAC of "ts.body">."""

from __future__ import annotations

import hashlib
import hmac
import time


class SignatureError(Exception):
    """Raised when a webhook signature is missing, malformed, stale or wrong."""


def sign(secret: str, timestamp: int, body: bytes) -> str:
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


def verify(
    secret: str,
    timestamp_header: str | None,
    signature_header: str | None,
    body: bytes,
    tolerance_s: int,
    now: float | None = None,
) -> None:
    if not timestamp_header or not signature_header:
        raise SignatureError("missing signature headers")
    try:
        ts = int(timestamp_header)
    except ValueError as e:
        raise SignatureError("bad timestamp") from e
    now = time.time() if now is None else now
    # Replay window: an old (or far-future) signed request is rejected even if the MAC is valid.
    if abs(now - ts) > tolerance_s:
        raise SignatureError("timestamp outside tolerance")
    expected = sign(secret, ts, body)
    if not hmac.compare_digest(expected, signature_header.strip()):
        raise SignatureError("signature mismatch")

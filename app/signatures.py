"""Signature checks for incoming webhooks, and the signature on outgoing ones.

Every provider does the same thing with small differences: HMAC-SHA256 with a shared secret over the raw
request body. What differs is the header, the encoding, and whether a timestamp is part of the signed text.

  kind      signed text             header                              event id
  github    body                    X-Hub-Signature-256: sha256=<hex>   X-GitHub-Delivery header (NOT signed)
  stripe    "<t>.<body>"            Stripe-Signature: t=..,v1=<hex>     "id" in the body
  shopify   body                    X-Shopify-Hmac-SHA256: <base64>     X-Shopify-Webhook-Id header (NOT signed)
  standard  "<id>.<t>.<body>"       webhook-signature: v1,<base64>      webhook-id header (signed)
  generic   "<t>.<body>"            X-Signature: sha256=<hex>           "id" in the body

Sources: docs.github.com/webhooks/using-webhooks/validating-webhook-deliveries, docs.stripe.com/webhooks/signature,
shopify.dev/docs/apps/build/webhooks/verify-deliveries, github.com/standard-webhooks/standard-webhooks.
The test vectors published there are in tests/unit/test_signatures.py.

GitHub and Shopify sign no timestamp, so a captured request stays valid forever; the only protection is that
its event id was seen before. That is a limit of their schemes, not something a receiver can fix.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum


class SourceKind(StrEnum):
    generic = "generic"
    standard = "standard"
    github = "github"
    stripe = "stripe"
    shopify = "shopify"


class SignatureError(Exception):
    """Missing, malformed, stale or wrong signature -> 401."""


class PayloadError(Exception):
    """The signature is fine, but the event has no usable id -> 422."""


@dataclass(frozen=True)
class Verified:
    external_id: str
    type: str


def _mac(key: bytes, msg: bytes) -> bytes:
    return hmac.new(key, msg, hashlib.sha256).digest()


def storable(text: str) -> str:
    """JSON can carry two things that Postgres cannot store as text: the character NUL and half of a surrogate pair."""
    return text.replace("\x00", "").encode("utf-8", "replace").decode()


def _need(headers: Mapping[str, str], name: str) -> str:
    value = headers.get(name, "").strip()
    if not value:
        raise SignatureError(f"missing header {name}")
    return value


def _same(expected: str, given: str) -> bool:
    # compare_digest takes the same time wherever the first difference is, so an attacker cannot
    # guess a signature byte by byte. Encoded first: comparing non-ASCII str would raise.
    return hmac.compare_digest(expected.encode(), given.encode())


def _check_age(raw: str, tolerance_s: int, now: float) -> int:
    if not (raw.isascii() and raw.isdigit() and len(raw) <= 12):
        raise SignatureError("bad timestamp")
    ts = int(raw)
    if abs(now - ts) > tolerance_s:
        raise SignatureError("timestamp outside tolerance")
    return ts


def standard_key(secret: str) -> bytes:
    """Standard Webhooks secrets are 'whsec_' + base64; the HMAC key is the decoded part."""
    try:
        return base64.b64decode(secret.removeprefix("whsec_"), validate=True)
    except (binascii.Error, ValueError) as e:
        raise ValueError("secret must be 'whsec_' followed by base64") from e


def sign_standard(secret: str, msg_id: str, timestamp: int, body: bytes) -> str:
    mac = _mac(standard_key(secret), f"{msg_id}.{timestamp}.".encode() + body)
    return "v1," + base64.b64encode(mac).decode()


def sign_generic(secret: str, timestamp: int, body: bytes) -> str:
    return "sha256=" + _mac(secret.encode(), f"{timestamp}.".encode() + body).hex()


def _check(kind: SourceKind, secret: str, h: Mapping[str, str], body: bytes, tolerance_s: int, now: float) -> bool:
    key = secret.encode()
    if kind is SourceKind.github:
        return _same("sha256=" + _mac(key, body).hex(), _need(h, "x-hub-signature-256"))

    if kind is SourceKind.shopify:
        return _same(base64.b64encode(_mac(key, body)).decode(), _need(h, "x-shopify-hmac-sha256"))

    if kind is SourceKind.stripe:
        # t=1492774577,v1=<hex>,v1=<hex>,v0=<hex>: several v1 during a secret rotation; other schemes are ignored.
        pairs = [p.strip().partition("=") for p in _need(h, "stripe-signature").split(",")]
        stamps = [v for k, _, v in pairs if k == "t"]
        if len(stamps) != 1:
            raise SignatureError("Stripe-Signature needs exactly one t=")
        ts = _check_age(stamps[0], tolerance_s, now)
        expected = _mac(key, f"{ts}.".encode() + body).hex()
        return any([_same(expected, v) for k, _, v in pairs if k == "v1"])

    if kind is SourceKind.standard:
        ts = _check_age(_need(h, "webhook-timestamp"), tolerance_s, now)
        expected = sign_standard(secret, _need(h, "webhook-id"), ts, body)
        return any([_same(expected, s) for s in _need(h, "webhook-signature").split()])

    ts = _check_age(_need(h, "x-timestamp"), tolerance_s, now)
    return _same(sign_generic(secret, ts, body), _need(h, "x-signature"))


def _identify(kind: SourceKind, h: Mapping[str, str], body: bytes) -> Verified:
    if kind is SourceKind.github:
        ext, type_ = h.get("x-github-delivery", ""), h.get("x-github-event", "unknown")
    elif kind is SourceKind.shopify:
        ext, type_ = h.get("x-shopify-webhook-id", ""), h.get("x-shopify-topic", "unknown")
    else:
        try:
            data = json.loads(body)
        except (ValueError, RecursionError) as e:
            raise PayloadError("body is not valid JSON") from e
        data = data if isinstance(data, dict) else {}
        ext = h.get("webhook-id", "") if kind is SourceKind.standard else data.get("id", "")
        type_ = data.get("type", "unknown")
    if not isinstance(ext, str) or not 1 <= len(ext) <= 200 or ext != storable(ext):
        where = {
            SourceKind.github: "header X-GitHub-Delivery",
            SourceKind.shopify: "header X-Shopify-Webhook-Id",
            SourceKind.standard: "header webhook-id",
        }.get(kind, 'a string "id" in the JSON body')
        raise PayloadError(f"no usable event id: expected {where} (1-200 characters)")
    return Verified(ext, storable(type_[:100]) if isinstance(type_, str) and type_ else "unknown")


def verify(
    kind: SourceKind,
    secrets: Sequence[str],
    headers: Mapping[str, str],
    body: bytes,
    tolerance_s: int = 300,
    now: float | None = None,
) -> Verified:
    """`headers` must have lower-case names. Accepts any of `secrets` (current, and old during a rotation)."""
    now = time.time() if now is None else now
    if not any([_check(kind, s, headers, body, tolerance_s, now) for s in secrets]):
        raise SignatureError("signature mismatch")
    return _identify(kind, headers, body)

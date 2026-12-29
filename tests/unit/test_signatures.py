"""Vectors published by the providers, plus a cross-check against their official Python libraries."""

import base64
import hashlib
import hmac
import json
import time
from datetime import UTC, datetime

import pytest
import standardwebhooks
import stripe

from app.signatures import (
    PayloadError,
    SignatureError,
    SourceKind,
    sign_generic,
    sign_standard,
    standard_key,
    verify,
)

NOW = 1_700_000_000


# ---------------------------------------------------------------- GitHub
# docs.github.com/webhooks/using-webhooks/validating-webhook-deliveries, "Testing the webhook payload validation"
GH_SECRET, GH_BODY = "It's a Secret to Everybody", b"Hello, World!"
GH_SIG = "sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17"


def test_github_official_vector():
    h = {"x-hub-signature-256": GH_SIG, "x-github-delivery": "72d3162e-cc78", "x-github-event": "push"}
    seen = verify(SourceKind.github, [GH_SECRET], h, GH_BODY)
    assert (seen.external_id, seen.type) == ("72d3162e-cc78", "push")
    with pytest.raises(SignatureError, match="mismatch"):
        verify(SourceKind.github, [GH_SECRET], h, GH_BODY + b" ")
    with pytest.raises(PayloadError, match="X-GitHub-Delivery"):
        verify(SourceKind.github, [GH_SECRET], {"x-hub-signature-256": GH_SIG}, GH_BODY)


# ---------------------------------------------------------------- Stripe
ST_BODY = '{"id":"evt_1MqqbKLt4dXK03v5qaIbiNCC","object":"event","type":"charge.succeeded","note":"čšž"}'


def stripe_v1(secret: str, ts: int, body: str = ST_BODY) -> str:
    return hmac.new(secret.encode(), f"{ts}.{body}".encode(), hashlib.sha256).hexdigest()


def test_stripe_agrees_with_the_official_library():
    ts = int(time.time())
    header = f"t={ts},v1={stripe_v1('whsec_test', ts)}"
    assert stripe.WebhookSignature.verify_header(ST_BODY, header, "whsec_test", 300)  # their verdict
    seen = verify(SourceKind.stripe, ["whsec_test"], {"stripe-signature": header}, ST_BODY.encode())  # ours
    assert (seen.external_id, seen.type) == ("evt_1MqqbKLt4dXK03v5qaIbiNCC", "charge.succeeded")


def test_stripe_accepts_any_v1_and_ignores_other_schemes():
    good, bad = stripe_v1("whsec_a", NOW), "0" * 64

    def check(header: str) -> None:
        verify(SourceKind.stripe, ["whsec_a"], {"stripe-signature": header}, ST_BODY.encode(), now=NOW)

    check(f"t={NOW},v1={bad},v1={good},v0={bad}")  # secret rotation: several v1
    check(f"t={NOW},v1={good},secret=whsec_***abcd,destination=we_1,payload=a25aefc6")  # unknown entries
    for header in (f"t={NOW},v0={good}", f"t={NOW}", f"v1={good}", f"t={NOW},t={NOW},v1={good}", "nonsense"):
        with pytest.raises(SignatureError):
            check(header)


def test_stripe_rejects_old_timestamps():
    h = {"stripe-signature": f"t={NOW},v1={stripe_v1('whsec_a', NOW)}"}
    verify(SourceKind.stripe, ["whsec_a"], h, ST_BODY.encode(), now=NOW + 300)
    with pytest.raises(SignatureError, match="tolerance"):
        verify(SourceKind.stripe, ["whsec_a"], h, ST_BODY.encode(), now=NOW + 301)


# ---------------------------------------------------------------- Shopify
# Shopify publishes the algorithm but no vector. This one was made independently of our code:
#   printf '%s' "$BODY" | openssl dgst -sha256 -hmac 'hush-shopify' -binary | base64
SH_BODY = b'{"id":820982911946154508,"email":"jon@example.com"}'
SH_SIG = "MWpyKJYabH72qI/yDN6NYmDSsyVHSs+LeGmsMwtGgRo="


def test_shopify_vector_from_openssl():
    h = {"x-shopify-hmac-sha256": SH_SIG, "x-shopify-webhook-id": "b54557e4", "x-shopify-topic": "orders/create"}
    seen = verify(SourceKind.shopify, ["hush-shopify"], h, SH_BODY)
    assert (seen.external_id, seen.type) == ("b54557e4", "orders/create")
    with pytest.raises(SignatureError):  # hex instead of base64
        hexed = base64.b64decode(SH_SIG).hex()
        verify(SourceKind.shopify, ["hush-shopify"], {**h, "x-shopify-hmac-sha256": hexed}, SH_BODY)


# ---------------------------------------------------------------- Standard Webhooks
STD_SECRET = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"


def test_standard_vector_and_official_library():
    # Vector from the official libraries' "sign function works" test.
    msg_id, ts, body = "msg_p5jXN8AQM9LWM0D4loKWxJek", 1614265330, b'{"test": 2432232314}'
    want = "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="
    assert sign_standard(STD_SECRET, msg_id, ts, body) == want
    lib = standardwebhooks.Webhook(STD_SECRET)
    assert lib.sign(msg_id, datetime.fromtimestamp(ts, UTC), body.decode()) == want

    # A receiver that uses the official library accepts what we send.
    now = int(time.time())
    sent = {
        "webhook-id": "evt_1",
        "webhook-timestamp": str(now),
        "webhook-signature": sign_standard(STD_SECRET, "evt_1", now, body),
    }
    assert lib.verify(body.decode(), sent) == {"test": 2432232314}


def test_standard_signs_the_id_and_accepts_a_list_of_signatures():
    body = b'{"type":"invoice.paid"}'
    sig = sign_standard(STD_SECRET, "msg_1", NOW, body)
    h = {"webhook-id": "msg_1", "webhook-timestamp": str(NOW), "webhook-signature": f"v1,AAAA v2a,BBBB {sig}"}
    seen = verify(SourceKind.standard, [STD_SECRET], h, body, now=NOW)
    assert (seen.external_id, seen.type) == ("msg_1", "invoice.paid")
    with pytest.raises(SignatureError):  # a captured request cannot be re-labelled as a new event
        verify(SourceKind.standard, [STD_SECRET], {**h, "webhook-id": "msg_2"}, body, now=NOW)
    with pytest.raises(ValueError, match="base64"):
        standard_key("whsec_not base64!")


# ---------------------------------------------------------------- generic
BODY = json.dumps({"id": "evt_1", "type": "ticket.created"}).encode()


def generic(secret: str = "s3cret-key", ts: int = NOW, body: bytes = BODY) -> dict[str, str]:
    return {"x-timestamp": str(ts), "x-signature": sign_generic(secret, ts, body)}


def test_generic_roundtrip_and_replay_window():
    assert verify(SourceKind.generic, ["s3cret-key"], generic(), BODY, now=NOW + 100).external_id == "evt_1"
    for bad_now in (NOW + 301, NOW - 301):
        with pytest.raises(SignatureError, match="tolerance"):
            verify(SourceKind.generic, ["s3cret-key"], generic(), BODY, now=bad_now)


@pytest.mark.parametrize(
    "headers,err",
    [
        ({}, "missing header x-timestamp"),
        ({"x-timestamp": str(NOW)}, "missing header x-signature"),
        ({"x-timestamp": "abc", "x-signature": "x"}, "bad timestamp"),
        ({"x-timestamp": "9" * 400, "x-signature": "x"}, "bad timestamp"),
        ({"x-timestamp": "\u00b2", "x-signature": "x"}, "bad timestamp"),
        ({"x-timestamp": str(NOW), "x-signature": "sha256=deadbeef"}, "mismatch"),
        ({"x-timestamp": str(NOW), "x-signature": "sha256=\u00e9"}, "mismatch"),  # non-ASCII must not crash
    ],
)
def test_generic_rejects_bad_headers(headers, err):
    with pytest.raises(SignatureError, match=err):
        verify(SourceKind.generic, ["s3cret-key"], headers, BODY, now=NOW)


def test_rotation_accepts_old_and_new_secret_only():
    for used in ("new-secret", "old-secret"):
        verify(SourceKind.generic, ["new-secret", "old-secret"], generic(used), BODY, now=NOW)
    with pytest.raises(SignatureError):
        verify(SourceKind.generic, ["new-secret", "old-secret"], generic("other-secret"), BODY, now=NOW)


@pytest.mark.parametrize(
    "body",
    [
        *(b"not json", b"[]", b"{}", b'{"id": 5}', b'{"id": ""}', b'{"id": "' + b"x" * 201 + b'"}'),
        *(b'{"id": "\\ud800"}', b"[" * 200_000),
    ],
)
def test_signed_but_no_usable_id_is_a_payload_error(body):
    with pytest.raises(PayloadError):
        verify(SourceKind.generic, ["s3cret-key"], generic(body=body), body, now=NOW)

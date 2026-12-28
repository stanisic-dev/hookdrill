import random
import uuid
from datetime import UTC, datetime

import pytest
from cryptography.fernet import Fernet

from app.config import Settings
from app.consumers import forwardable
from app.crypto import SecretBox
from app.errors import ApiError
from app.retry import backoff_seconds, next_delay
from app.v1 import decode_cursor, encode_cursor


def test_backoff_is_bounded_and_grows():
    rng = random.Random(1)
    for attempt in range(1, 12):
        d = backoff_seconds(attempt, base=0.5, cap=60, rng=rng)
        assert 0 <= d <= min(60, 0.5 * 2 ** (attempt - 1))


def test_backoff_full_jitter_spreads_values():
    rng = random.Random(2)
    vals = {round(backoff_seconds(6, 0.5, 60, rng), 3) for _ in range(50)}
    assert len(vals) > 40


def test_retry_after_is_respected_up_to_the_cap():
    assert next_delay(1, base=1, cap=100, retry_after_s=30) == 30
    assert next_delay(1, base=1, cap=100, retry_after_s=86_400) == 100
    assert next_delay(1, base=1, cap=100, retry_after_s=None) <= 1


def test_secret_box_roundtrip_rotation_and_wrong_key():
    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    token = SecretBox(old).encrypt("whsec_x")
    assert "whsec_x" not in token
    assert SecretBox(f"{new},{old}").decrypt(token) == "whsec_x"
    with pytest.raises(RuntimeError, match="does not match"):
        SecretBox(new).decrypt(token)
    with pytest.raises(RuntimeError, match="not set"):
        SecretBox("")
    with pytest.raises(RuntimeError, match="32 random bytes"):
        SecretBox("short")


def test_short_bootstrap_key_is_refused():
    with pytest.raises(ValueError, match="32 characters"):
        Settings(bootstrap_api_key="admin")


def test_only_useful_headers_are_kept():
    got = forwardable(
        {
            "stripe-signature": "t=1",
            "x-github-event": "push",
            "content-type": "application/json",
            "cookie": "session=1",
            "authorization": "Bearer x",
            "x-forwarded-for": "1.2.3.4",
            "webhook-signature": "v1,ours-is-new",
        }
    )
    assert set(got) == {"stripe-signature", "x-github-event", "content-type"}


def test_cursor_roundtrip_and_garbage():
    at, id_ = datetime(2026, 12, 28, 1, 2, 3, 456789, UTC), uuid.uuid4()
    assert decode_cursor(encode_cursor(at, id_)) == (at, id_)
    for bad in ("x", "%%%", "e30", "WzEsMl0", encode_cursor(datetime(2026, 1, 1), id_)):  # noqa: DTZ001
        with pytest.raises(ApiError):
            decode_cursor(bad)

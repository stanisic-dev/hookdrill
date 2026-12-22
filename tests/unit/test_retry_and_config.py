import random

from app.config import Settings
from app.retry import backoff_seconds


def test_backoff_is_bounded_and_grows():
    rng = random.Random(1)
    for attempt in range(1, 12):
        d = backoff_seconds(attempt, base=0.5, cap=60, rng=rng)
        assert 0 <= d <= min(60, 0.5 * 2 ** (attempt - 1))


def test_backoff_full_jitter_spreads_values():
    rng = random.Random(2)
    vals = {round(backoff_seconds(6, 0.5, 60, rng), 3) for _ in range(50)}
    assert len(vals) > 40


def test_secrets_parsing():
    s = Settings(webhook_secrets="shop:abc, crm:def:with:colons ,broken")
    assert s.secrets_by_source() == {"shop": "abc", "crm": "def:with:colons"}

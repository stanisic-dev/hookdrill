"""Exponential backoff with full jitter (AWS architecture blog): spreads retries so a provider outage
does not turn into a synchronized thundering herd when it recovers."""

from __future__ import annotations

import random


def backoff_seconds(attempt: int, base: float, cap: float, rng: random.Random | None = None) -> float:
    """attempt is 1-based (the attempt that just failed)."""
    r = rng or random
    ceiling = min(cap, base * (2 ** max(0, attempt - 1)))
    return r.uniform(0, ceiling)


def next_delay(attempt: int, base: float, cap: float, retry_after_s: float | None) -> float:
    """The receiver may ask for a longer pause (Retry-After), but never for longer than our cap."""
    return min(cap, max(backoff_seconds(attempt, base, cap), retry_after_s or 0.0))

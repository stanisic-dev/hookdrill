"""Exponential backoff with full jitter (AWS architecture blog): spreads retries so a provider outage
does not turn into a synchronized thundering herd when it recovers."""

from __future__ import annotations

import random


def backoff_seconds(attempt: int, base: float, cap: float, rng: random.Random | None = None) -> float:
    """attempt is 1-based (the attempt that just failed)."""
    r = rng or random
    ceiling = min(cap, base * (2 ** max(0, attempt - 1)))
    return r.uniform(0, ceiling)

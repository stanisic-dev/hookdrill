"""Redis Streams work queue: consumer group = at-least-once delivery, XAUTOCLAIM = recovery from
dead workers, a sorted set = delayed retries, a second stream = dead-letter queue."""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError, ResponseError

from . import metrics
from .config import Settings

# Atomically move due retries back to the work stream (no window where a delivery is in neither).
MOVE_DUE_LUA = """
local due = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[1], 'LIMIT', 0, tonumber(ARGV[2]))
for _, member in ipairs(due) do
  redis.call('ZREM', KEYS[1], member)
  redis.call('XADD', KEYS[2], '*', 'delivery_id', member)
end
return #due
"""


def connect(url: str, timeout_s: float) -> Redis:
    """Always with a timeout: a Redis that is unreachable (instead of refusing) would otherwise block us for minutes.
    No automatic retries: every caller already has a way to continue without Redis."""
    return Redis.from_url(url, socket_connect_timeout=timeout_s, socket_timeout=timeout_s, retry=Retry(NoBackoff(), 0))


async def ensure_group(r: Redis, stream: str, group: str) -> None:
    try:
        await r.xgroup_create(stream, group, id="0", mkstream=True)
    except ResponseError as e:
        if "BUSYGROUP" not in str(e):
            raise


async def enqueue(r: Redis, stream: str, delivery_ids: list[str]) -> None:
    """A message carries only the id. Everything else is read from Postgres when the work starts."""
    async with r.pipeline(transaction=False) as p:
        for d in delivery_ids:
            p.xadd(stream, {"delivery_id": d})
        await p.execute()


async def measure(r: Redis, s: Settings) -> None:
    """Queue depth for Prometheus. API and workers both do this: the number is needed most when no worker is left."""
    try:
        b = await backlog(r, s.stream, s.group, s.retry_zset)
    except (RedisError, OSError):
        metrics.redis_up.set(0)
        raise
    metrics.redis_up.set(1)
    for part in ("lag", "pending", "retry"):
        metrics.queue_depth.labels(part).set(b[part])


async def backlog(r: Redis, stream: str, group: str, retry_zset: str) -> dict[str, int]:
    """lag = delivered to nobody yet, pending = delivered but not acked, retry = waiting for backoff."""
    lag = pending = 0
    try:
        for g in await r.xinfo_groups(stream):
            name = g.get("name")
            name = name.decode() if isinstance(name, bytes) else name
            if name == group:
                lag = int(g.get("lag") or 0)
                pending = int(g.get("pending") or 0)
    except ResponseError:
        pass
    retry = int(await r.zcard(retry_zset))
    return {"lag": lag, "pending": pending, "retry": retry, "total": lag + pending + retry}


async def schedule_retry(r: Redis, retry_zset: str, delivery_id: str, delay_s: float) -> None:
    """One entry per delivery: scheduling it again only moves the time. Postgres (next_attempt_at) has the last word."""
    await r.zadd(retry_zset, {delivery_id: time.time() + delay_s})


async def move_due(r: Redis, retry_zset: str, stream: str, limit: int = 200) -> int:
    n = await r.eval(MOVE_DUE_LUA, 2, retry_zset, stream, str(time.time()), str(limit))
    return int(n)


async def ack(r: Redis, stream: str, group: str, msg_ids: Sequence[str]) -> None:
    await r.xack(stream, group, *msg_ids)


async def dead_letter(r: Redis, dlq: str, delivery_id: str, error: str, attempts: int) -> None:
    fields: Any = {"delivery_id": delivery_id, "error": error[:500], "attempts": str(attempts)}
    await r.xadd(dlq, fields, maxlen=10_000, approximate=True)


def decode(fields: dict[Any, Any]) -> dict[str, str]:
    return {
        (k.decode() if isinstance(k, bytes) else str(k)): (v.decode() if isinstance(v, bytes) else str(v))
        for k, v in fields.items()
    }

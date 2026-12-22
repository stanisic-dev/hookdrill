"""Redis Streams work queue: consumer group = at-least-once delivery, XAUTOCLAIM = recovery from
dead workers, a sorted set = delayed retries, a second stream = dead-letter queue."""

from __future__ import annotations

import time
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import ResponseError

# Atomically move due retries back to the work stream (no window where an event is in neither).
MOVE_DUE_LUA = """
-- A member is "<event_id>" or "<event_id> <traceparent>", so a retried event stays in its trace.
local due = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[1], 'LIMIT', 0, tonumber(ARGV[2]))
for _, member in ipairs(due) do
  redis.call('ZREM', KEYS[1], member)
  local sp = string.find(member, ' ', 1, true)
  if sp then
    redis.call('XADD', KEYS[2], '*', 'event_id', string.sub(member, 1, sp - 1),
               'traceparent', string.sub(member, sp + 1), 'retry', '1')
  else
    redis.call('XADD', KEYS[2], '*', 'event_id', member, 'retry', '1')
  end
end
return #due
"""


async def ensure_group(r: Redis, stream: str, group: str) -> None:
    try:
        await r.xgroup_create(stream, group, id="0", mkstream=True)
    except ResponseError as e:
        if "BUSYGROUP" not in str(e):
            raise


async def enqueue(r: Redis, stream: str, event_id: str, traceparent: str = "") -> str:
    fields: dict[str, str] = {"event_id": event_id}
    if traceparent:
        fields["traceparent"] = traceparent
    msg_id = await r.xadd(stream, fields)  # type: ignore[arg-type]
    return msg_id.decode() if isinstance(msg_id, bytes) else str(msg_id)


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


async def schedule_retry(r: Redis, retry_zset: str, event_id: str, delay_s: float, traceparent: str = "") -> None:
    member = f"{event_id} {traceparent}" if traceparent else event_id
    await r.zadd(retry_zset, {member: time.time() + delay_s})


async def move_due(r: Redis, retry_zset: str, stream: str, limit: int = 200) -> int:
    n = await r.eval(MOVE_DUE_LUA, 2, retry_zset, stream, str(time.time()), str(limit))
    return int(n)


async def dead_letter(r: Redis, dlq: str, event_id: str, error: str, attempts: int) -> None:
    await r.xadd(dlq, {"event_id": event_id, "error": error[:500], "attempts": str(attempts)})


def decode(fields: dict[Any, Any]) -> dict[str, str]:
    return {
        (k.decode() if isinstance(k, bytes) else str(k)): (v.decode() if isinstance(v, bytes) else str(v))
        for k, v in fields.items()
    }

"""The delivery state machine.

    pending -> queued -> delivering -> delivered
                          |    ^
                          v    | next_attempt_at reached
                        retrying              delivering -> dead (no attempts left, or retrying is pointless)
    delivered/dead -> pending again only by a manual replay (round + 1)

Every step is ONE conditional SQL statement ("change it only if it is still in the state I expect"), so
duplicate messages and slow workers cannot move a delivery backwards. The history row in
delivery_attempts is written by the same statement, so state and history cannot disagree.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from psycopg.types.json import Jsonb

from .db import Pool


@dataclass(frozen=True)
class NewEvent:
    source_id: str
    external_id: str
    type: str
    headers: dict[str, str]
    body: bytes
    trace_id: str | None


async def store_event(pool: Pool, ev: NewEvent) -> tuple[str, bool, list[str]]:
    """Stores the event and one delivery per route, all or nothing. Returns (event id, created, delivery ids).
    created=False: this source already sent this event id."""
    async with pool.connection() as c:
        cur = await c.execute(
            """WITH ev AS (
                   INSERT INTO events (id, source_id, external_id, type, headers, body, trace_id)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (source_id, external_id) DO NOTHING
                   RETURNING id, source_id),
               d AS (
                   INSERT INTO deliveries (event_id, destination_id)
                   SELECT ev.id, r.destination_id FROM ev JOIN routes r ON r.source_id = ev.source_id
                   RETURNING id)
               SELECT (SELECT id FROM ev) AS event_id, ARRAY(SELECT id FROM d) AS delivery_ids""",
            (str(uuid.uuid4()), ev.source_id, ev.external_id, ev.type, Jsonb(ev.headers), ev.body, ev.trace_id),
        )
        row = await cur.fetchone()
        if row and row["event_id"]:
            return str(row["event_id"]), True, [str(d) for d in row["delivery_ids"]]
        cur = await c.execute(
            "SELECT id FROM events WHERE source_id=%s AND external_id=%s", (ev.source_id, ev.external_id)
        )
        row = await cur.fetchone()
        assert row is not None
        return str(row["id"]), False, []


async def mark_queued(pool: Pool, ids: list[str]) -> None:
    async with pool.connection() as c:
        await c.execute(
            "UPDATE deliveries SET status='queued', updated_at=now() WHERE id = ANY(%s::uuid[]) AND status='pending'",
            (ids,),
        )


async def claim(pool: Pool, delivery_id: str, lease_s: float, worker: str) -> dict[str, Any] | None:
    """Take ownership of a delivery, or None if that is not allowed right now. Allowed when it is:
    - waiting (pending/queued),
    - 'retrying' and its time has come (a duplicate message cannot skip the backoff),
    - 'delivering' but the lease ran out (the worker died or hangs).
    Also closes the history row of a worker that lost its lease and opens a new one."""
    async with pool.connection() as c:
        cur = await c.execute(
            """WITH c AS (
                   UPDATE deliveries
                   SET status='delivering', attempts=attempts+1, lease=%(lease)s,
                       lease_until=now() + make_interval(secs => %(lease_s)s), next_attempt_at=NULL, updated_at=now()
                   WHERE id=%(id)s AND (status IN ('pending', 'queued')
                                    OR (status='retrying' AND next_attempt_at <= now())
                                    OR (status='delivering' AND lease_until < now()))
                   RETURNING id, event_id, destination_id, round, attempts, lease),
               lost AS (
                   UPDATE delivery_attempts a
                   SET outcome='abandoned', error='the worker stopped or lost its lease; the request may have arrived'
                   FROM c WHERE a.delivery_id=c.id AND a.outcome='started'),
               opened AS (
                   INSERT INTO delivery_attempts (delivery_id, round, attempt, lease, worker)
                   SELECT id, round, attempts, lease, %(worker)s FROM c)
               SELECT c.id, c.event_id, c.round, c.attempts, c.lease,
                      e.external_id, e.type, e.headers, e.body, e.trace_id, e.received_at, s.name AS source,
                      d.name AS destination, d.kind, d.url, d.secret, d.timeout_s, d.max_attempts, d.archived_at
               FROM c JOIN events e ON e.id=c.event_id JOIN sources s ON s.id=e.source_id
                      JOIN destinations d ON d.id=c.destination_id""",
            {"lease": str(uuid.uuid4()), "lease_s": lease_s, "id": delivery_id, "worker": worker},
        )
        return await cur.fetchone()


async def why_not(pool: Pool, delivery_id: str) -> tuple[str | None, float]:
    """After claim() said no: the current status, and for 'retrying' the seconds until it is due."""
    async with pool.connection() as c:
        cur = await c.execute(
            "SELECT status, GREATEST(0, EXTRACT(EPOCH FROM (next_attempt_at - now())))::float AS due_in "
            "FROM deliveries WHERE id=%s",
            (delivery_id,),
        )
        row = await cur.fetchone()
        return (str(row["status"]), float(row["due_in"] or 0)) if row else (None, 0.0)


async def settle(
    pool: Pool,
    delivery_id: str,
    lease: str,
    status: str,
    outcome: str,
    *,
    error: str | None = None,
    status_code: int | None = None,
    response_body: str | None = None,
    duration_ms: int | None = None,
    result: dict[str, Any] | None = None,
    retry_in_s: float | None = None,
) -> float | None:
    """Record how a try ended: status is 'delivered', 'retrying' or 'dead'. Works only with the current lease.

    Returns seconds since the event was received, or None if another worker took over meanwhile. In that
    case the delivery is left alone, but the history row says 'late': the call did happen."""
    async with pool.connection() as c:
        cur = await c.execute(
            """WITH d AS (
                   UPDATE deliveries
                   SET status=%(status)s, last_error=%(error)s, last_status=%(code)s, result=%(result)s,
                       next_attempt_at=now() + make_interval(secs => %(retry)s), lease_until=NULL, updated_at=now(),
                       finished_at=CASE WHEN %(status)s='retrying' THEN NULL ELSE now() END
                   WHERE id=%(id)s AND status='delivering' AND lease=%(lease)s
                   RETURNING event_id),
               a AS (
                   UPDATE delivery_attempts
                   SET outcome=CASE WHEN EXISTS (SELECT 1 FROM d) THEN %(outcome)s ELSE 'late' END,
                       error=%(error)s, status_code=%(code)s, response_body=%(body)s, duration_ms=%(ms)s
                   WHERE delivery_id=%(id)s AND lease=%(lease)s)
               SELECT EXTRACT(EPOCH FROM (now() - e.received_at))::float AS age
               FROM d JOIN events e ON e.id=d.event_id""",
            {
                "id": delivery_id,
                "lease": lease,
                "status": status,
                "outcome": outcome,
                "error": error[:500] if error else None,
                "code": status_code,
                "body": response_body,
                "ms": duration_ms,
                "result": Jsonb(result) if result is not None else None,
                "retry": retry_in_s,
            },
        )
        row = await cur.fetchone()
        return float(row["age"]) if row else None


async def lost_work(pool: Pool, requeue_after_s: float, limit: int = 500) -> list[dict[str, Any]]:
    """Deliveries whose Redis message is missing. Postgres knows they are unfinished, so they are enqueued again:
    - pending for 10 s: Redis was down when the webhook arrived;
    - retrying, 60 s past its time: the retry entry was lost;
    - queued or delivering, untouched for long: the message was lost, or the worker is gone.
    Extra messages are harmless, claim() decides. updated_at is touched so that each one is picked up
    at most once per period."""
    async with pool.connection() as c:
        cur = await c.execute(
            """UPDATE deliveries d SET updated_at=now() FROM events e
               WHERE e.id=d.event_id AND d.id IN (
                   SELECT id FROM deliveries
                   WHERE (status='pending' AND updated_at < now() - interval '10 seconds')
                      OR (status='retrying' AND next_attempt_at < now() - interval '60 seconds'
                          AND updated_at < now() - interval '60 seconds')
                      OR (status='queued' AND updated_at < now() - make_interval(secs => %(s)s))
                      OR (status='delivering' AND lease_until < now() - interval '10 seconds'
                          AND updated_at < now() - make_interval(secs => %(s)s))
                   ORDER BY updated_at LIMIT %(limit)s FOR UPDATE SKIP LOCKED)
               RETURNING d.id, d.status, e.trace_id""",
            {"s": requeue_after_s, "limit": limit},
        )
        return [dict(r) for r in await cur.fetchall()]


async def replay(pool: Pool, where: str, params: dict[str, Any], limit: int) -> list[str]:
    """Start a new round for finished deliveries that match `where` (built by v1.py from fixed SQL pieces).
    Only 'delivered' and 'dead' can be replayed, so two clicks on the same button start one round, not two."""
    async with pool.connection() as c:
        cur = await c.execute(
            f"""UPDATE deliveries SET status='pending', round=round+1, attempts=0, lease=NULL, next_attempt_at=NULL,
                                     last_error=NULL, last_status=NULL, result=NULL, finished_at=NULL, updated_at=now()
                WHERE id IN (
                    SELECT d.id FROM deliveries d JOIN events e ON e.id=d.event_id
                                                  JOIN destinations t ON t.id=d.destination_id
                    WHERE t.archived_at IS NULL AND d.status IN ('delivered', 'dead') AND {where}
                    ORDER BY d.created_at, d.id LIMIT %(limit)s FOR UPDATE OF d SKIP LOCKED)
                RETURNING id""",  # noqa: S608
            {**params, "limit": limit},
        )
        return [str(r["id"]) for r in await cur.fetchall()]


async def purge(pool: Pool, days: int, limit: int = 5000) -> int:
    """Retention: delete old events whose deliveries are all finished (attempts go with them)."""
    async with pool.connection() as c:
        cur = await c.execute(
            """DELETE FROM events WHERE id IN (
                   SELECT e.id FROM events e
                   WHERE e.received_at < now() - make_interval(days => %s) AND NOT EXISTS (
                       SELECT 1 FROM deliveries d WHERE d.event_id=e.id AND d.status NOT IN ('delivered', 'dead'))
                   ORDER BY e.received_at LIMIT %s)""",
            (days, limit),
        )
        return cur.rowcount


async def status_counts(pool: Pool) -> dict[str, int]:
    async with pool.connection() as c:
        cur = await c.execute("SELECT status, count(*) AS n FROM deliveries GROUP BY status")
        return {str(r["status"]): int(r["n"]) for r in await cur.fetchall()}

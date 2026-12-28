"""Postgres access (psycopg 3, async pool). Postgres is the source of truth for event state;
Redis only carries work. Every state change is a single conditional UPDATE, so concurrent or
duplicate deliveries cannot move an event backwards."""

from __future__ import annotations

import json
import uuid
from importlib import resources
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

Pool = AsyncConnectionPool[AsyncConnection[DictRow]]


async def open_pool(dsn: str, min_size: int = 2, max_size: int = 20, acquire_timeout_s: float = 30.0) -> Pool:
    pool: Pool = AsyncConnectionPool(
        dsn,
        min_size=min_size,
        max_size=max_size,
        open=False,
        timeout=acquire_timeout_s,
        connection_class=AsyncConnection[DictRow],
        kwargs={"row_factory": dict_row, "autocommit": True},
    )
    await pool.open(wait=True, timeout=30)
    return pool


async def migrate(pool: Pool) -> None:
    sql = resources.files("app").joinpath("schema.sql").read_text()
    async with pool.connection() as c:
        await c.execute("SELECT pg_advisory_lock(424242)")
        try:
            await c.execute(sql)
        finally:
            await c.execute("SELECT pg_advisory_unlock(424242)")


async def insert_event(
    pool: Pool, source: str, external_id: str, type_: str, payload: dict[str, Any], trace_id: str | None
) -> tuple[str, bool, str]:
    """Returns (id, created, status). created=False means a duplicate delivery."""
    new_id = str(uuid.uuid4())
    async with pool.connection() as c:
        cur = await c.execute(
            """INSERT INTO events (id, source, external_id, type, payload, status, trace_id)
               VALUES (%s, %s, %s, %s, %s, 'received', %s)
               ON CONFLICT (source, external_id) DO NOTHING RETURNING id""",
            (new_id, source, external_id, type_, Jsonb(payload), trace_id),
        )
        row = await cur.fetchone()
        if row:
            return str(row["id"]), True, "received"
        cur = await c.execute("SELECT id, status FROM events WHERE source=%s AND external_id=%s", (source, external_id))
        row = await cur.fetchone()
        assert row is not None
        return str(row["id"]), False, str(row["status"])


async def mark_queued(pool: Pool, event_id: str) -> None:
    async with pool.connection() as c:
        await c.execute(
            "UPDATE events SET status='queued', queued_at=now(), updated_at=now() WHERE id=%s AND status='received'",
            (event_id,),
        )


async def claim(pool: Pool, event_id: str, visibility_s: float) -> dict[str, Any] | None:
    """Take ownership of an event. Succeeds for queued/received, for 'retrying' once its persisted
    deadline (next_attempt_at) has passed, or for 'processing' that has been stuck longer than the visibility timeout (its worker died or is too slow). Every claim
    gets a fresh lease (fencing token); finish/mark_* only succeed with the current lease.
    Returns None if another worker owns it or it is already finished."""
    lease = str(uuid.uuid4())
    async with pool.connection() as c:
        cur = await c.execute(
            """UPDATE events SET status='processing', attempts=attempts+1, started_at=now(), updated_at=now(),
                                 lease=%s
               WHERE id=%s AND (status IN ('received','queued')
                                OR (status='retrying' AND (next_attempt_at IS NULL OR next_attempt_at <= now()))
                                OR (status='processing' AND started_at < now() - make_interval(secs => %s)))
               RETURNING id, attempts, payload, received_at, trace_id, lease""",
            (lease, event_id, visibility_s),
        )
        return await cur.fetchone()


async def status_of(pool: Pool, event_id: str) -> str | None:
    async with pool.connection() as c:
        cur = await c.execute("SELECT status FROM events WHERE id=%s", (event_id,))
        row = await cur.fetchone()
        return str(row["status"]) if row else None


async def finish(pool: Pool, event_id: str, lease: str, result: dict[str, Any]) -> float | None:
    """Mark done; returns end-to-end seconds (received -> done), or None if the lease was lost."""
    async with pool.connection() as c:
        cur = await c.execute(
            """UPDATE events SET status='done', result=%s, last_error=NULL, finished_at=now(), updated_at=now()
               WHERE id=%s AND status='processing' AND lease=%s
               RETURNING EXTRACT(EPOCH FROM (now() - received_at))::float AS e2e""",
            (Jsonb(result), event_id, lease),
        )
        row = await cur.fetchone()
        return float(row["e2e"]) if row else None


async def retry_in(pool: Pool, event_id: str) -> float | None:
    """Seconds until a 'retrying' event is due (None if it is not waiting for a retry)."""
    async with pool.connection() as c:
        cur = await c.execute(
            "SELECT EXTRACT(EPOCH FROM (next_attempt_at - now()))::float AS s FROM events "
            "WHERE id=%s AND status='retrying'",
            (event_id,),
        )
        row = await cur.fetchone()
        return max(0.0, float(row["s"] or 0)) if row else None


async def mark_retrying(pool: Pool, event_id: str, lease: str, error: str, delay_s: float) -> bool:
    async with pool.connection() as c:
        cur = await c.execute(
            "UPDATE events SET status='retrying', last_error=%s, updated_at=now(), "
            "next_attempt_at=now() + make_interval(secs => %s) "
            "WHERE id=%s AND status='processing' AND lease=%s",
            (error[:500], delay_s, event_id, lease),
        )
        return cur.rowcount == 1


async def mark_dead(pool: Pool, event_id: str, lease: str, error: str) -> bool:
    async with pool.connection() as c:
        cur = await c.execute(
            "UPDATE events SET status='dead', last_error=%s, finished_at=now(), updated_at=now() "
            "WHERE id=%s AND status='processing' AND lease=%s",
            (error[:500], event_id, lease),
        )
        return cur.rowcount == 1


async def stuck_received(pool: Pool, older_than_s: float, limit: int = 500) -> list[str]:
    async with pool.connection() as c:
        cur = await c.execute(
            "SELECT id FROM events WHERE status='received' AND received_at < now() - make_interval(secs => %s) "
            "ORDER BY received_at LIMIT %s",
            (older_than_s, limit),
        )
        return [str(r["id"]) for r in await cur.fetchall()]


async def stale_open(pool: Pool, older_than_s: float, limit: int = 500) -> list[dict[str, Any]]:
    """Unfinished events nobody has touched for a long time: their stream message or retry entry
    was lost (e.g. Redis restarted without the last second of its log), or their message was acked
    while they were still processing. Re-enqueueing is safe: claim() decides who may work on them."""
    async with pool.connection() as c:
        # Touch updated_at in the same statement, so each event is re-enqueued at most once per period.
        cur = await c.execute(
            """UPDATE events SET updated_at=now()
               WHERE id IN (SELECT id FROM events
                            WHERE status IN ('queued','retrying','processing')
                              AND updated_at < now() - make_interval(secs => %s)
                            ORDER BY updated_at LIMIT %s FOR UPDATE SKIP LOCKED)
               RETURNING id, trace_id""",
            (older_than_s, limit),
        )
        return [dict(r) for r in await cur.fetchall()]


async def get_event(pool: Pool, event_id: str) -> dict[str, Any] | None:
    try:
        uuid.UUID(event_id)
    except ValueError:
        return None
    async with pool.connection() as c:
        cur = await c.execute(
            "SELECT id, source, external_id, type, status, attempts, last_error, result, received_at, queued_at, "
            "started_at, finished_at FROM events WHERE id=%s",
            (event_id,),
        )
        found = await cur.fetchone()
    if not found:
        return None
    row: dict[str, Any] = dict(found)
    row["id"] = str(row["id"])
    for k in ("received_at", "queued_at", "started_at", "finished_at"):
        if row[k] is not None:
            row[k] = row[k].isoformat()
    if isinstance(row.get("result"), str):
        row["result"] = json.loads(row["result"])
    return row


async def status_counts(pool: Pool) -> dict[str, int]:
    async with pool.connection() as c:
        cur = await c.execute("SELECT status, count(*) AS n FROM events GROUP BY status")
        rows: list[Any] = await cur.fetchall()
        return {str(r["status"]): int(r["n"]) for r in rows}

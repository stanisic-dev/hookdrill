"""The delivery state machine.

    queued (-> pending while Redis is down) -> delivering -> delivered
                          |    ^
                          v    | next_attempt_at reached
                        retrying              delivering -> dead (no attempts left, or retrying is pointless)
    delivered/dead -> pending again only by a manual replay (round + 1)

Every step is ONE conditional SQL statement ("change it only if it is still in the state I expect"), so
duplicate messages and slow workers cannot move a delivery backwards. The history row in
delivery_attempts is written by the same statement, so state and history cannot disagree.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from .db import Pool


@dataclass(frozen=True)
class NewEvent:
    source_id: str
    external_id: str
    type: str
    headers: dict[str, str]
    body: bytes
    trace_id: str | None


@dataclass(frozen=True)
class Stored:
    event_id: str
    created: bool  # False: this source already sent this event id
    delivery_ids: list[str]
    destination_ids: list[str] = field(default_factory=list)  # same order


async def store_events(pool: Pool, events: Sequence[NewEvent]) -> list[Stored]:
    """Stores events and one delivery per route in ONE statement: one round trip, one commit, all or nothing.
    A repeated event is not an error, also when both copies are in the same batch.

    The rows are sorted by their unique key. Two API processes that insert the same events at the same moment then
    wait for each other in the same order; in random order they could block each other forever (deadlock).
    New deliveries start as 'queued', because the caller enqueues them right after this commit. It changes them to
    'pending' if that fails; if it dies in between, lost_work() finds them after requeue_after_s."""
    new = [(str(uuid.uuid4()), ev, i) for i, ev in enumerate(events)]
    new.sort(key=lambda n: (n[1].source_id, n[1].external_id))
    async with pool.connection() as c:
        cur = await c.execute(
            """WITH ev AS (
                   INSERT INTO events (id, source_id, external_id, type, headers, body, trace_id)
                   SELECT id, source_id, external_id, type, headers::jsonb, body, trace_id
                   FROM unnest(%s::uuid[], %s::uuid[], %s::text[], %s::text[], %s::text[], %s::bytea[], %s::text[])
                        WITH ORDINALITY AS n(id, source_id, external_id, type, headers, body, trace_id, pos)
                   ORDER BY pos
                   ON CONFLICT (source_id, external_id) DO NOTHING
                   RETURNING id, source_id),
               d AS (
                   INSERT INTO deliveries (event_id, destination_id, status)
                   SELECT ev.id, r.destination_id, 'queued' FROM ev JOIN routes r ON r.source_id = ev.source_id
                   RETURNING id, event_id, destination_id)
               SELECT ev.id, ARRAY(SELECT d.id FROM d WHERE d.event_id = ev.id ORDER BY d.id) AS delivery_ids,
                      ARRAY(SELECT d.destination_id FROM d WHERE d.event_id = ev.id ORDER BY d.id) AS destination_ids
               FROM ev""",
            (
                [n[0] for n in new],
                [n[1].source_id for n in new],
                [n[1].external_id for n in new],
                [n[1].type for n in new],
                [json.dumps(n[1].headers) for n in new],
                [n[1].body for n in new],
                [n[1].trace_id for n in new],
            ),
        )
        created = {
            str(r["id"]): ([str(d) for d in r["delivery_ids"]], [str(d) for d in r["destination_ids"]])
            for r in await cur.fetchall()
        }
        seen: dict[tuple[str, str], str] = {}
        if repeated := [n[1] for n in new if n[0] not in created]:
            cur = await c.execute(
                "SELECT id, source_id, external_id FROM events WHERE (source_id, external_id) IN "
                "(SELECT * FROM unnest(%s::uuid[], %s::text[]))",
                ([e.source_id for e in repeated], [e.external_id for e in repeated]),
            )
            seen = {(str(r["source_id"]), r["external_id"]): str(r["id"]) for r in await cur.fetchall()}
    answers = {
        i: Stored(id_, True, *created[id_])
        if id_ in created
        else Stored(seen[(ev.source_id, ev.external_id)], False, [])
        for id_, ev, i in new
    }
    return [answers[i] for i in range(len(events))]


async def mark_pending(pool: Pool, ids: list[str]) -> None:
    """Their message could not be sent (Redis is down): the reconciler picks them up after 10 seconds."""
    async with pool.connection() as c:
        await c.execute(
            "UPDATE deliveries SET status='pending', updated_at=now() WHERE id IN "
            "(SELECT id FROM deliveries WHERE id = ANY(%s::uuid[]) AND status='queued' ORDER BY id FOR UPDATE)",
            (ids,),
        )


async def mark_queued(pool: Pool, ids: list[str]) -> None:
    async with pool.connection() as c:
        await c.execute(
            "UPDATE deliveries SET status='queued', updated_at=now() WHERE id IN "
            "(SELECT id FROM deliveries WHERE id = ANY(%s::uuid[]) AND status='pending' ORDER BY id FOR UPDATE)",
            (ids,),
        )


async def claim_many(pool: Pool, ids: Sequence[str], lease_s: float, worker: str) -> dict[str, dict[str, Any]]:
    """Take ownership of deliveries; ids that may not be taken right now are missing in the answer. Allowed when it is:
    - waiting (pending/queued),
    - 'retrying' and its time has come (a duplicate message cannot skip the backoff),
    - 'delivering' but the lease ran out (the worker died or hangs).
    Also closes the history row of a worker that lost its lease and opens a new one.

    Rows are locked in id order, so two workers with overlapping lists cannot deadlock. This is the one commit
    that does not wait for the disk (synchronous_commit=off): if Postgres crashes in the next moment and forgets the
    claim, the delivery is simply waiting again. Nobody was promised anything yet."""
    async with pool.connection() as c:
        cur = await c.execute(
            """WITH fast AS MATERIALIZED (SELECT set_config('synchronous_commit', 'off', true)),
               free AS (
                   SELECT id FROM deliveries
                   WHERE id = ANY(%(ids)s::uuid[]) AND (status IN ('pending', 'queued')
                                    OR (status='retrying' AND next_attempt_at <= now())
                                    OR (status='delivering' AND lease_until < now()))
                   ORDER BY id FOR UPDATE),
               c AS (
                   UPDATE deliveries d
                   SET status='delivering', attempts=attempts+1, lease=gen_random_uuid(),
                       lease_until=now() + make_interval(secs => %(lease_s)s), next_attempt_at=NULL, updated_at=now()
                   FROM free WHERE d.id=free.id
                   RETURNING d.id, d.event_id, d.destination_id, d.round, d.attempts, d.lease),
               lost AS (
                   UPDATE delivery_attempts a
                   SET outcome='abandoned', error='the worker stopped or lost its lease; the request may have arrived'
                   FROM c WHERE a.delivery_id=c.id AND a.round=c.round AND a.attempt=c.attempts-1
                                AND a.outcome='started'),
               opened AS (
                   INSERT INTO delivery_attempts (delivery_id, round, attempt, lease, worker)
                   SELECT id, round, attempts, lease, %(worker)s FROM c)
               SELECT c.id, c.event_id, c.destination_id, c.round, c.attempts, c.lease,
                      EXTRACT(EPOCH FROM (now() - e.received_at))::float AS age,
                      e.external_id, e.type, e.headers, e.body, e.trace_id, e.received_at, s.name AS source,
                      d.name AS destination, d.kind, d.url, d.secret, d.timeout_s, d.max_attempts, d.archived_at
               FROM fast, c JOIN events e ON e.id=c.event_id JOIN sources s ON s.id=e.source_id
                      JOIN destinations d ON d.id=c.destination_id""",
            {"ids": list(ids), "lease_s": lease_s, "worker": worker},
        )
        return {str(r["id"]): r for r in await cur.fetchall()}


async def claim(pool: Pool, delivery_id: str, lease_s: float, worker: str) -> dict[str, Any] | None:
    return (await claim_many(pool, [delivery_id], lease_s, worker)).get(delivery_id)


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


@dataclass(frozen=True)
class Settlement:
    """How one try ended. status: 'delivered', 'retrying' or 'dead'; outcome: the word for the history."""

    delivery_id: str
    lease: str
    status: str
    outcome: str
    error: str | None = None
    status_code: int | None = None
    response_body: str | None = None
    duration_ms: int | None = None
    result: dict[str, Any] | None = None
    retry_in_s: float | None = None
    key: str | None = None  # the conversation; set = also tell the event bus when this ends the delivery


async def settle_many(pool: Pool, items: Sequence[Settlement]) -> list[float | None]:
    """Record how tries ended. Works only with the current lease.

    Returns for each one the seconds since the event was received, or None if another worker took over meanwhile. In
    that case the delivery is left alone, but the history row says 'late': the call did happen.

    The event for the bus goes into the outbox here, in the same statement: a delivery cannot be finished without its
    event, and there is no event for a delivery that is not finished."""
    async with pool.connection() as c:
        cur = await c.execute(
            """WITH n AS MATERIALIZED (
                   SELECT * FROM unnest(%s::uuid[], %s::uuid[], %s::text[], %s::text[], %s::text[], %s::int[],
                                        %s::text[], %s::int[], %s::text[], %s::float8[], %s::text[])
                        AS n(id, lease, status, outcome, error, code, body, ms, result, retry, key)),
               mine AS (
                   SELECT d.id FROM deliveries d JOIN n ON n.id=d.id AND n.lease=d.lease
                   WHERE d.status='delivering' ORDER BY d.id FOR UPDATE OF d),
               d AS (
                   UPDATE deliveries d
                   SET status=n.status, last_error=n.error, last_status=n.code, result=n.result::jsonb,
                       next_attempt_at=now() + make_interval(secs => n.retry), lease_until=NULL, updated_at=now(),
                       finished_at=CASE WHEN n.status='retrying' THEN NULL ELSE now() END
                   FROM n JOIN mine ON mine.id=n.id WHERE d.id=n.id AND d.lease=n.lease
                   RETURNING d.id, d.lease, d.event_id, d.destination_id, d.round, d.attempts, d.finished_at),
               a AS (
                   UPDATE delivery_attempts a
                   SET outcome=CASE WHEN EXISTS (SELECT 1 FROM d WHERE d.lease=n.lease) THEN n.outcome ELSE 'late' END,
                       error=n.error, status_code=n.code, response_body=n.body, duration_ms=n.ms
                   FROM n WHERE a.delivery_id=n.id AND a.lease=n.lease),
               o AS (
                   INSERT INTO outbox (key, payload)
                   SELECT n.key, jsonb_build_object('v', 1, 'delivery_id', d.id, 'source', s.name,
                       'destination', t.name, 'webhook_id', e.external_id, 'webhook_type', e.type,
                       'conversation', n.key, 'status', n.status, 'round', d.round, 'attempts', d.attempts,
                       'last_status', n.code, 'error', n.error, 'received_at', e.received_at,
                       'finished_at', d.finished_at)
                   FROM d JOIN n ON n.lease=d.lease JOIN events e ON e.id=d.event_id JOIN sources s ON s.id=e.source_id
                          JOIN destinations t ON t.id=d.destination_id
                   WHERE n.key IS NOT NULL AND n.status IN ('delivered', 'dead'))
               SELECT d.lease, EXTRACT(EPOCH FROM (now() - e.received_at))::float AS age
               FROM d JOIN events e ON e.id=d.event_id""",
            (
                [x.delivery_id for x in items],
                [x.lease for x in items],
                [x.status for x in items],
                [x.outcome for x in items],
                [x.error.replace("\x00", "")[:500] if x.error else None for x in items],
                [x.status_code for x in items],
                [x.response_body for x in items],
                [x.duration_ms for x in items],
                [json.dumps(x.result) if x.result is not None else None for x in items],
                [x.retry_in_s for x in items],
                [x.key for x in items],
            ),
        )
        ages = {str(r["lease"]): float(r["age"]) for r in await cur.fetchall()}
        return [ages.get(x.lease) for x in items]


async def settle(pool: Pool, delivery_id: str, lease: str, status: str, outcome: str, **more: Any) -> float | None:
    return (await settle_many(pool, [Settlement(delivery_id, lease, status, outcome, **more)]))[0]


async def lost_work(pool: Pool, requeue_after_s: float, limit: int = 500) -> list[dict[str, Any]]:
    """Deliveries whose Redis message is missing. Postgres knows they are unfinished, so they are enqueued again:
    - pending for 10 s: Redis was down when the webhook arrived, or a replay was not enqueued;
    - retrying, 60 s past its time: the retry entry was lost;
    - queued or delivering, untouched for long: the message was lost, or the API or the worker died.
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
    unfinished = "SELECT 1 FROM deliveries d WHERE d.event_id=e.id AND d.status NOT IN ('delivered', 'dead')"
    async with pool.connection() as c, c.transaction():
        cur = await c.execute(
            f"""SELECT e.id FROM events e
                WHERE e.received_at < now() - make_interval(days => %s) AND NOT EXISTS ({unfinished})
                ORDER BY e.received_at LIMIT %s""",  # noqa: S608
            (days, limit),
        )
        ids = [r["id"] for r in await cur.fetchall()]
        # Somebody may be asking for a replay right now. With the rows locked, a replay came either before this (then
        # the second look below sees it and keeps the event) or after it (then there is nothing left to replay).
        await c.execute("SELECT 1 FROM deliveries WHERE event_id = ANY(%s) ORDER BY id FOR UPDATE", (ids,))
        cur = await c.execute(
            f"DELETE FROM events e WHERE e.id = ANY(%s) AND NOT EXISTS ({unfinished})",  # noqa: S608
            (ids,),
        )
        return cur.rowcount


async def status_counts(pool: Pool) -> dict[str, int]:
    async with pool.connection() as c:
        cur = await c.execute("SELECT status, count(*) AS n FROM deliveries GROUP BY status")
        return {str(r["status"]): int(r["n"]) for r in await cur.fetchall()}


async def unfinished_counts(pool: Pool) -> dict[str, int]:
    """Like status_counts, without counting everything that was ever delivered: cheap enough for a live screen."""
    async with pool.connection() as c:
        cur = await c.execute(
            "SELECT status, count(*) AS n FROM deliveries "
            "WHERE status IN ('pending', 'queued', 'delivering', 'retrying', 'dead') GROUP BY status"
        )
        return {str(r["status"]): int(r["n"]) for r in await cur.fetchall()}

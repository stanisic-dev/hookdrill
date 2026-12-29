"""Independent readers of the event bus. Each has its own consumer group, so each gets every event, at its own pace.

    hookdrill-consumer audit                   one row per finished delivery, for "what happened to webhook X?"
    hookdrill-consumer analytics               sums per minute, source and destination
    hookdrill-consumer analytics replay        read the topic again from the beginning (changes nothing: see below)
    hookdrill-consumer analytics replay --rebuild   delete the sums first, for when the counting itself was wrong

    read a group of events -> write the effect to Postgres, commit -> tell the bus how far we are (offset)

In this order a crash repeats events but never skips one. A repeated event has no second effect, because the write
itself notices it. The two consumers show the two usual ways: 'audit' writes a row whose key is the event id;
'analytics' adds numbers up and has to remember which ids it has counted, in the same transaction."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import signal
from collections.abc import Sequence
from typing import Any, ClassVar, Protocol

from aiokafka import AIOKafkaConsumer, TopicPartition
from aiokafka.errors import CommitFailedError, IllegalStateError, KafkaError
from psycopg import DataError
from psycopg import Error as PostgresError
from pydantic import ValidationError

from . import bus, db, metrics
from .config import Settings, get_settings
from .health import Health
from .telemetry import log, setup_logging


class Received(bus.Finished):
    partition: int
    offset: int


class Projection(Protocol):
    name: ClassVar[str]
    tables: ClassVar[str]

    async def apply(self, c: Any, events: Sequence[Received]) -> int:
        """Write the effect of these events and return how many of them were new. Runs in a transaction."""

    async def purge(self, c: Any, s: Settings) -> None: ...


# One JSON parameter instead of a dozen arrays. DISTINCT: the same event can be twice in one group.
ROWS = """WITH n AS (SELECT DISTINCT ON (id) * FROM jsonb_to_recordset(%s::jsonb) AS x(
    id uuid, delivery_id uuid, source text, destination text, webhook_id text, webhook_type text, conversation text,
    status text, round int, attempts int, last_status int, error text, received_at timestamptz, finished_at timestamptz,
    partition int, "offset" bigint) ORDER BY id) """


def as_json(events: Sequence[Received]) -> str:
    return "[" + ",".join(e.model_dump_json() for e in events) + "]"


class Audit:
    name: ClassVar[str] = "audit"
    tables: ClassVar[str] = "audit_log"

    async def apply(self, c: Any, events: Sequence[Received]) -> int:
        cur = await c.execute(
            ROWS
            + """INSERT INTO audit_log (id, finished_at, delivery_id, source, destination, webhook_id, webhook_type,
                          conversation, status, round, attempts, last_status, error, partition, "offset")
                      SELECT id, finished_at, delivery_id, source, destination, webhook_id, webhook_type,
                          conversation, status, round, attempts, last_status, error, partition, "offset" FROM n
                      ON CONFLICT (id) DO NOTHING""",
            (as_json(events),),
        )
        return int(cur.rowcount)

    async def purge(self, c: Any, s: Settings) -> None:
        """An audit log is kept. How long is a legal question, not a technical one."""


class Analytics:
    name: ClassVar[str] = "analytics"
    tables: ClassVar[str] = "analytics_minutes, analytics_seen"

    async def apply(self, c: Any, events: Sequence[Received]) -> int:
        # Sorted, so that two consumers which touch the same rows wait for each other instead of blocking each other.
        cur = await c.execute(
            ROWS
            + """, fresh AS (INSERT INTO analytics_seen (id) SELECT id FROM n ORDER BY id
                                  ON CONFLICT DO NOTHING RETURNING id),
                    sums AS (
                        INSERT INTO analytics_minutes AS a
                        SELECT date_trunc('minute', finished_at, 'UTC'), source, destination,
                               count(*) FILTER (WHERE status='delivered'), count(*) FILTER (WHERE status='dead'),
                               sum(attempts), sum(EXTRACT(EPOCH FROM finished_at - received_at))
                        FROM n JOIN fresh USING (id) GROUP BY 1, 2, 3 ORDER BY 1, 2, 3
                        ON CONFLICT (minute, source, destination) DO UPDATE SET
                            delivered=a.delivered + EXCLUDED.delivered, dead=a.dead + EXCLUDED.dead,
                            attempts=a.attempts + EXCLUDED.attempts, seconds=a.seconds + EXCLUDED.seconds)
                    SELECT count(*) AS n FROM fresh""",
            (as_json(events),),
        )
        return int((await cur.fetchone())["n"])

    async def purge(self, c: Any, s: Settings) -> None:
        """An id can be forgotten once the bus itself has forgotten the event. Twice the time, to be safe."""
        await c.execute(
            "DELETE FROM analytics_seen WHERE seen_at < now() - make_interval(days => %s)", (2 * s.bus_retention_days,)
        )


PROJECTIONS: dict[str, Projection] = {p.name: p for p in (Audit(), Analytics())}


def group_of(s: Settings, p: Projection) -> str:
    return f"{s.bus_topic}.{p.name}"


def client(s: Settings, p: Projection, *topics: str) -> AIOKafkaConsumer:
    return AIOKafkaConsumer(
        *topics,
        bootstrap_servers=s.bus_brokers,
        group_id=group_of(s, p),
        enable_auto_commit=False,  # automatic means "every 5 seconds", also for events we have not written yet
        auto_offset_reset="earliest",  # a new consumer starts with everything the topic still has
        session_timeout_ms=15_000,  # silent for this long = dead, and the others take its partitions
    )


class Reader:
    def __init__(self, s: Settings, pool: db.Pool, projection: Projection) -> None:
        self.s, self.pool, self.p = s, pool, projection
        self.stop = asyncio.Event()

    def parse(self, r: Any) -> Received | None:
        try:
            return Received(
                **bus.Finished.model_validate_json(r.value).model_dump(), partition=r.partition, offset=r.offset
            )
        except (ValidationError, TypeError) as e:
            # Waiting does not make it readable, and stopping would block everything behind it. It stays in the topic.
            metrics.bus_events.labels(self.p.name, "unreadable").inc()
            log.error("consumer.unreadable", partition=r.partition, offset=r.offset, error=str(e)[:300])
            return None

    async def store(self, events: Sequence[Received]) -> None:
        async with self.pool.connection() as c, c.transaction():
            new = await self.p.apply(c, events)
        metrics.bus_events.labels(self.p.name, "new").inc(new)
        metrics.bus_events.labels(self.p.name, "repeated").inc(len(events) - new)

    async def handle(self, events: Sequence[Received]) -> bool:
        """True when everything is written. Postgres is down: wait and try the same events again, never skip them."""
        delay = 0.5
        while events and not self.stop.is_set():
            try:
                await self.store(events)
                return True
            except DataError as e:
                if len(events) == 1:
                    metrics.bus_events.labels(self.p.name, "unreadable").inc()
                    log.error("consumer.refused", event_id=str(events[0].id), error=str(e)[:300])
                    return True
                for one in events:  # find the one that Postgres refuses; the others must not suffer for it
                    if not await self.handle([one]):
                        return False
                return True
            except (PostgresError, OSError, TimeoutError) as e:
                log.error("consumer.postgres", consumer=self.p.name, error=str(e)[:300], again_in_s=delay)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.stop.wait(), delay)
                delay = min(delay * 2, 10)
        return not events

    async def _session(self) -> None:
        await bus.ensure_topic(self.s)
        consumer = client(self.s, self.p, self.s.bus_topic)
        await consumer.start()
        log.info("consumer.start", consumer=self.p.name, group=group_of(self.s, self.p))
        try:
            while not self.stop.is_set():
                got = await consumer.getmany(timeout_ms=500, max_records=self.s.bus_batch)
                records = [r for part in got.values() for r in part]
                if not records:
                    await self.measure(consumer)
                    continue
                if not await self.handle([e for r in records if (e := self.parse(r))]):
                    return
                try:
                    await consumer.commit({tp: part[-1].offset + 1 for tp, part in got.items()})
                except (CommitFailedError, IllegalStateError) as e:
                    # The group was divided anew while we were writing. The new owner reads these events again.
                    log.warning("consumer.lost_partition", consumer=self.p.name, error=str(e)[:200])
                await self.measure(consumer)
        finally:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(5):
                    await consumer.stop()  # says goodbye, so the others take over at once instead of after 15 s

    async def measure(self, consumer: AIOKafkaConsumer) -> None:
        """How many events are waiting for this process."""
        lag = 0
        for tp in consumer.assignment():
            if (end := consumer.highwater(tp)) is not None:  # None: nothing was read from this partition yet
                lag += max(0, end - await consumer.position(tp))
        metrics.bus_lag.labels(self.p.name).set(lag)

    async def _purge(self) -> None:
        while True:
            with contextlib.suppress(Exception):
                async with self.pool.connection() as c:
                    await self.p.purge(c, self.s)
            await asyncio.sleep(3600)

    async def run(self) -> None:
        purge, delay = asyncio.create_task(self._purge()), 1.0
        while not self.stop.is_set():
            try:
                await self._session()
                delay = 1.0
            except (KafkaError, OSError, TimeoutError) as e:
                log.error("consumer.bus", consumer=self.p.name, error=f"{type(e).__name__}: {e}"[:300])
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.stop.wait(), delay)
                delay = min(delay * 2, 10)
        purge.cancel()


async def replay(s: Settings, pool: db.Pool, p: Projection, rebuild: bool) -> int:
    """Moves the group back to the beginning of the topic and returns how many events it will read again. The bus
    refuses this while a consumer of the group is running, so stop it first."""
    consumer = client(s, p)
    await consumer.start()
    try:
        parts = [TopicPartition(s.bus_topic, n) for n in sorted(consumer.partitions_for_topic(s.bus_topic) or ())]
        if not parts:
            parts = [TopicPartition(s.bus_topic, n) for n in range(s.bus_partitions)]
        consumer.assign(parts)
        first, end = await consumer.beginning_offsets(parts), await consumer.end_offsets(parts)
        await consumer.commit(first)
        if rebuild:  # only after the bus agreed: then nobody else is writing to these tables
            async with pool.connection() as c:
                await c.execute(f"TRUNCATE {p.tables}")
        return sum(end[tp] - first[tp] for tp in parts)
    finally:
        await consumer.stop()


async def amain(args: argparse.Namespace) -> None:
    s, p = get_settings(), PROJECTIONS[args.consumer]
    setup_logging(s.log_level)
    if not s.bus_brokers:
        raise SystemExit("HOOKDRILL_BUS_BROKERS is empty: there is no bus to read from")
    pool = await db.open_pool(s.database_url, min_size=1, max_size=2)
    try:
        await db.prepare(pool, s.migrate_on_start)
        if args.command == "replay":
            try:
                n = await replay(s, pool, p, args.rebuild)
            except CommitFailedError as e:
                raise SystemExit(f"stop the running '{p.name}' consumers first") from e
            print(f"{p.name}: starts again from the beginning, {n} events. Now start the consumer.")
            return
        reader, health = Reader(s, pool, p), Health(s.worker_metrics_port)
        for sig in (signal.SIGTERM, signal.SIGINT):
            asyncio.get_running_loop().add_signal_handler(sig, reader.stop.set)
        async with health.serve():
            await reader.run()
    finally:
        await pool.close()


def main() -> None:
    a = argparse.ArgumentParser(prog="hookdrill-consumer", description="Reads finished deliveries from the event bus.")
    a.add_argument("consumer", choices=sorted(PROJECTIONS))
    a.add_argument("command", nargs="?", choices=["run", "replay"], default="run")
    a.add_argument("--rebuild", action="store_true", help="replay only: delete this consumer's tables first")
    asyncio.run(amain(a.parse_args()))

"""Relay: moves finished deliveries from the outbox table to the event bus (Kafka protocol; here Redpanda).

Why not let the worker write to the bus directly? Then two systems would have to change together, "delivered" in
Postgres and the event on the bus, and a crash in between leaves only one of them. The worker writes both into Postgres
in one statement; this process does the second half, as often as it takes.

    take the lock -> read the oldest rows -> send, wait until the bus has them -> delete the rows -> commit

A crash after "send" and before "commit" sends the same rows again. So the bus is at-least-once as well, and
consumers recognise a repeated event by its id.

There is no "remember the last seq" on purpose: numbers are given out before the commit, so row 12 can become visible
before row 11, and a reader that remembers 12 never sees 11. Deleting what was sent has no such gap."""

from __future__ import annotations

import asyncio
import contextlib
import json
import signal
from typing import Any, Protocol

from aiokafka import AIOKafkaProducer
from aiokafka.errors import KafkaError
from psycopg import Error as PostgresError

from . import bus, db, metrics
from .config import Settings, get_settings
from .health import Health
from .telemetry import log, setup_logging

LOCK = 424243  # one relay at a time, otherwise two of them could overtake each other within one conversation
BUSY = -1


class Producer(Protocol):
    async def send(self, topic: str, value: bytes, key: bytes) -> asyncio.Future[Any]: ...


async def relay_once(pool: db.Pool, producer: Producer, topic: str, limit: int, timeout_s: float = 15) -> int:
    """Returns the number of events the bus has confirmed, or BUSY when another relay is working."""
    async with pool.connection() as c, c.transaction():
        # A lock that ends with the transaction: it cannot be left behind, and it works through PgBouncer.
        cur = await c.execute("SELECT pg_try_advisory_xact_lock(%s) AS mine", (LOCK,))
        if not (await cur.fetchone() or {}).get("mine"):
            return BUSY
        cur = await c.execute("SELECT seq, id, key, payload FROM outbox ORDER BY seq LIMIT %s", (limit,))
        rows = await cur.fetchall()
        if not rows:
            return 0
        async with asyncio.timeout(timeout_s):
            sent = [
                await producer.send(
                    topic, json.dumps({"id": str(r["id"]), **r["payload"]}).encode(), key=r["key"].encode()
                )
                for r in rows
            ]
            await asyncio.gather(*sent)  # confirmed by the bus, not only handed to the client library
        await c.execute("DELETE FROM outbox WHERE seq = ANY(%s)", ([r["seq"] for r in rows],))
        return len(rows)


class Relay:
    def __init__(self, s: Settings, pool: db.Pool) -> None:
        self.s, self.pool = s, pool
        self.stop = asyncio.Event()

    async def pause(self, seconds: float) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.stop.wait(), seconds)

    async def _session(self) -> None:
        """Works until the first failure. A new session starts with a new client, so no half-sent batch is left."""
        await bus.ensure_topic(self.s)
        producer = AIOKafkaProducer(
            bootstrap_servers=self.s.bus_brokers,
            acks="all",  # confirmed by every replica that is in sync
            enable_idempotence=True,  # a retry inside the client library neither doubles nor reorders
            linger_ms=5,
            request_timeout_ms=10_000,
        )
        await producer.start()
        metrics.bus_up.set(1)
        log.info("relay.connected", topic=self.s.bus_topic)
        try:
            while not self.stop.is_set():
                n = await relay_once(self.pool, producer, self.s.bus_topic, self.s.bus_batch)
                metrics.relayed.inc(max(n, 0))
                if n < self.s.bus_batch:
                    await self.pause(1.0 if n == BUSY else self.s.bus_poll_s)
        finally:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(5):
                    await producer.stop()

    async def _measure(self) -> None:
        while True:
            with contextlib.suppress(Exception):
                await bus.measure_outbox(self.pool)
            await asyncio.sleep(5)

    async def run(self) -> None:
        gauges, delay = asyncio.create_task(self._measure()), 1.0
        while not self.stop.is_set():
            began = asyncio.get_running_loop().time()
            try:
                await self._session()
            except (KafkaError, PostgresError, OSError, TimeoutError) as e:
                metrics.bus_up.set(0)
                metrics.relay_errors.inc()
                if asyncio.get_running_loop().time() - began > 30:
                    delay = 1.0  # it worked for a while: this is a new problem
                log.error("relay.failed", error=f"{type(e).__name__}: {e}"[:300], again_in_s=delay)
                await self.pause(delay)
                delay = min(delay * 2, 10)  # nothing is lost meanwhile, the rows stay in the outbox
        gauges.cancel()


async def amain() -> None:
    s = get_settings()
    setup_logging(s.log_level)
    if not s.bus_brokers:
        raise SystemExit("HOOKDRILL_BUS_BROKERS is empty: there is no bus to write to")
    pool = await db.open_pool(s.database_url, min_size=1, max_size=2)
    await db.prepare(pool, s.migrate_on_start)
    r, health = Relay(s, pool), Health(s.worker_metrics_port)
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, r.stop.set)
    async with health.serve():
        await r.run()
    await pool.close()


def main() -> None:
    asyncio.run(amain())

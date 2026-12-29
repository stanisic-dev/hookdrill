"""Worker: takes delivery ids from the stream and brings each delivery one step further.

The queue is at-least-once: a message can arrive twice, or arrive while another worker still has the delivery.
deliveries.claim_many() lets one worker at a time through. What it can NOT do is make the outgoing HTTP call
exactly-once: if a worker dies after the receiver answered but before the result is stored, the call is
repeated. That is why every request carries a stable webhook-id the receiver can deduplicate on.

Every delivery is its own small task, but their database writes are collected (app/batcher.py): claims with
claims, results with results. A delivery still moves on only after ITS write is committed.

Background loops in every worker:
  - move_due:  retry ZSET -> stream when the backoff is over (atomic Lua)
  - reclaim:   take over messages of workers that died (XAUTOCLAIM)
  - reconcile: compare with Postgres and enqueue work whose message is missing; delete old events
  - gauges:    queue depth for Prometheus
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import socket
import time
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from psycopg import DataError
from redis.asyncio import Redis

from . import bus, db, deliveries, live, metrics, queue
from .batcher import Batcher
from .config import Settings, get_settings
from .consumers import Consumer, HttpConsumer, Outcome, TriageConsumer
from .crypto import SecretBox
from .egress import Allow, Sender
from .health import Health
from .llm import make_provider
from .retry import next_delay
from .signatures import storable
from .telemetry import context_for, log, setup_logging, setup_tracing, tracer


class Worker:
    def __init__(
        self, s: Settings, pool: db.Pool, redis: Redis, consumers: Mapping[str, Consumer], name: str | None = None
    ) -> None:
        self.s, self.pool, self.r, self.consumers = s, pool, redis, consumers
        self.name = name or f"{socket.gethostname()}-{os.getpid()}"
        self.tasks: set[asyncio.Task[None]] = set()
        self.stop = asyncio.Event()
        self.live = live.Publisher(redis, s)
        self.done = 0
        # Two statements at once: while one waits for the disk, the next one can already be filled and sent.
        self.claims = Batcher(self._claim, s.worker_concurrency, parallel=2)
        self.results = Batcher(self._settle, s.worker_concurrency, parallel=2)
        self.acks = Batcher(self._ack, 500)

    # ---------------------------------------------------------------- grouped writes
    async def _claim(self, ids: Sequence[str]) -> list[dict[str, Any] | None]:
        jobs = await deliveries.claim_many(self.pool, ids, self.s.lease_s, self.name)
        self.live.add([live.change(j, "delivering") for j in list(jobs.values())[: live.MAX_ITEMS]], started=len(jobs))
        # pop: when the same id is twice in one group, only the first message gets the job.
        return [jobs.pop(i, None) for i in ids]

    async def _settle(self, items: Sequence[deliveries.Settlement]) -> list[float | None]:
        metrics.settle_batch.observe(len(items))
        return await deliveries.settle_many(self.pool, items)

    async def _ack(self, msg_ids: Sequence[str]) -> list[None]:
        await queue.ack(self.r, self.s.stream, self.s.group, msg_ids)
        return [None] * len(msg_ids)

    # ---------------------------------------------------------------- one message
    async def handle(self, msg_id: str, fields: dict[str, str]) -> None:
        t0 = time.perf_counter()
        delivery_id, outcome, ack = fields.get("delivery_id", ""), "error", False
        try:
            try:
                delivery_id = str(uuid.UUID(delivery_id))
            except ValueError:
                # Not one of our messages. Leaving it unacknowledged would bring it back forever.
                log.error("message.garbage", msg_id=msg_id, delivery_id=delivery_id[:100])
                outcome = "garbage"
                await self.acks.submit(msg_id)
                return
            job = await self.claims.submit(delivery_id)
            if job:
                metrics.inflight.inc()
                try:
                    with tracer.start_as_current_span(
                        "delivery.attempt",
                        context=context_for(job["trace_id"]),
                        attributes={"delivery.id": delivery_id, "delivery.attempt": job["attempts"]},
                    ):
                        outcome = await self._deliver(job)
                    self.done += 1
                finally:
                    metrics.inflight.dec()
                ack = True
            else:
                outcome, ack = await self._not_claimed(delivery_id)
            # Ack only after the result is in Postgres. If we die before this line, the message stays
            # pending in Redis and another worker takes it over.
            if ack:
                await self.acks.submit(msg_id)
        except Exception as e:  # noqa: BLE001 - not acked, so the message comes back later
            log.error("delivery.crash", delivery_id=delivery_id, error=f"{type(e).__name__}: {e}")
        finally:
            metrics.attempts.labels(outcome).inc()
            metrics.attempt_seconds.labels(outcome).observe(time.perf_counter() - t0)

    async def _not_claimed(self, delivery_id: str) -> tuple[str, bool]:
        """Returns (metric label, ack the message?)."""
        status, due_in = await deliveries.why_not(self.pool, delivery_id)
        if status == "retrying":
            # A duplicate message, too early. Make sure the retry is on the schedule and drop this one.
            await queue.schedule_retry(self.r, self.s.retry_zset, delivery_id, due_in)
            return "early", True
        if status in ("delivering", "pending", "queued"):
            # Another worker has it. Do not ack: if that worker dies, this message brings the delivery back.
            return "busy", False
        return "duplicate", True  # already finished, or deleted

    async def _deliver(self, job: dict[str, Any]) -> str:
        s, did, lease, n = self.s, str(job["id"]), str(job["lease"]), int(job["attempts"])
        t0 = time.perf_counter()
        history = "failed"
        if job["round"] == 1 and n == 1:
            metrics.first_try_seconds.observe(job["age"])
        if job["archived_at"]:
            out, history = Outcome(False, "the destination was deleted", retry=False), "skipped"
        elif n > job["max_attempts"]:
            # Earlier tries never recorded a result (e.g. this delivery kills its worker). Stop here.
            out, history = Outcome(False, "attempts used up without a recorded result", retry=False), "skipped"
        else:
            try:
                out = await self.consumers[job["kind"]].handle(job)
            except Exception as e:  # noqa: BLE001 - an unexpected error is a failed try, never an endless loop
                out = Outcome(False, storable(f"{type(e).__name__}: {e}"))
        took: dict[str, Any] = {
            "error": out.error,
            "status_code": out.status_code,
            "response_body": out.response_body,
            "duration_ms": int((time.perf_counter() - t0) * 1000),
            "key": bus.conversation(job["body"], job["external_id"]) if s.bus_brokers else None,
        }
        shown = {"last_status": out.status_code, "last_error": out.error}
        ctx = {"delivery_id": did, "destination": job["destination"], "attempt": n}

        if out.ok:
            age = await self._record(
                deliveries.Settlement(did, lease, "delivered", "success", result=out.result, **took)
            )
            if age is None:
                return "late"
            self.live.add([live.change(job, "delivered", **shown)], delivered=1)
            if job["round"] == 1:
                metrics.e2e_seconds.observe(age)
            log.debug("delivery.delivered", **ctx, status=out.status_code)
            return "delivered"

        if out.retry and n < job["max_attempts"]:
            delay = next_delay(n, s.backoff_base_s, s.backoff_cap_s, out.retry_after_s)
            # The deadline is stored in Postgres first. If Redis fails now, the reconciler finds it there.
            retry = deliveries.Settlement(did, lease, "retrying", history, retry_in_s=delay, **took)
            if await self._record(retry) is None:
                return "late"
            due = datetime.now(UTC) + timedelta(seconds=delay)
            self.live.add([live.change(job, "retrying", next_attempt_at=due.isoformat(), **shown)], failed=1)
            await queue.schedule_retry(self.r, s.retry_zset, did, delay)
            metrics.retries.inc()
            log.info("delivery.retry", **ctx, delay_s=round(delay, 2), error=out.error)
            return "retry"

        if await self._record(deliveries.Settlement(did, lease, "dead", history, **took)) is None:
            return "late"
        self.live.add([live.change(job, "dead", **shown)], failed=1, dead=1)
        # status='dead' in Postgres IS the dead-letter queue; the stream is a notification for operators.
        await queue.dead_letter(self.r, s.dlq_stream, did, out.error or "", n)
        metrics.dlq.labels("exhausted" if out.retry else "permanent").inc()
        log.warning("delivery.dead", **ctx, error=out.error)
        return "dead"

    async def _record(self, end: deliveries.Settlement) -> float | None:
        """None: another worker took over. An outcome that cannot be stored must not be tried for ever: without a
        recorded result the lease runs out and the request is sent again, so such a delivery ends as dead."""
        try:
            return await self.results.submit(end)
        except (DataError, ValueError) as e:
            log.error("delivery.unstorable", delivery_id=end.delivery_id, error=type(e).__name__)
            why = f"the outcome could not be stored ({type(e).__name__}); the request may have arrived"
            await self.results.submit(
                deliveries.Settlement(
                    end.delivery_id, end.lease, "dead", "failed", why, end.status_code, key=end.key and end.delivery_id
                )
            )
            return None

    # ---------------------------------------------------------------- loops
    def _spawn(self, msg_id: Any, fields: dict[Any, Any]) -> None:
        mid = msg_id.decode() if isinstance(msg_id, bytes) else msg_id
        t = asyncio.create_task(self.handle(mid, queue.decode(fields)))
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)

    async def consume_once(self, block_ms: int = 1000) -> int:
        free = self.s.worker_concurrency - len(self.tasks)
        if free <= 0:  # never take more than we can work on; the rest stays available to other workers
            await asyncio.wait(self.tasks, return_when=asyncio.FIRST_COMPLETED)
            return 0
        resp: Any = await self.r.xreadgroup(self.s.group, self.name, {self.s.stream: ">"}, count=free, block=block_ms)
        n = 0
        for _stream, msgs in resp or []:
            for mid, fields in msgs:
                self._spawn(mid, fields)
                n += 1
        return n

    async def reclaim_once(self) -> int:
        free = self.s.worker_concurrency - len(self.tasks)
        if free <= 0:
            return 0
        res: Any = await self.r.xautoclaim(
            self.s.stream, self.s.group, self.name, min_idle_time=int(self.s.lease_s * 1000), count=free
        )
        msgs = [(mid, f) for mid, f in res[1] if f]  # an empty entry was already trimmed from the stream
        for mid, fields in msgs:
            metrics.reclaimed.inc()
            self._spawn(mid, fields)
        return len(msgs)

    async def reconcile_once(self) -> int:
        """One worker at a time (short Redis lock); running twice would be wasteful, not wrong."""
        if not await self.r.set(f"{self.s.stream}:reconcile-lock", self.name, nx=True, ex=10):
            return 0
        total, limit = 0, 1000
        for _ in range(20):  # after an outage there can be many; the next worker continues in 15 s
            rows = await deliveries.lost_work(self.pool, self.s.requeue_after_s, limit)
            if rows:
                await queue.enqueue(self.r, self.s.stream, [str(r["id"]) for r in rows])
                await deliveries.mark_queued(self.pool, [str(r["id"]) for r in rows if r["status"] == "pending"])
                metrics.reconciled.inc(len(rows))
                log.warning("reconcile.enqueued", count=len(rows))
            total += len(rows)
            if len(rows) < limit:
                break
        return total

    async def purge_once(self) -> None:
        if self.s.retention_days > 0:
            metrics.purged.inc(await deliveries.purge(self.pool, self.s.retention_days))

    async def gauges_once(self) -> None:
        await queue.measure(self.r, self.s)
        await live.worker_alive(
            self.r, self.s, self.name, busy=len(self.tasks), limit=self.s.worker_concurrency, done=self.done
        )

    async def _every(self, seconds: float, fn: Any) -> None:
        while not self.stop.is_set():
            try:
                await fn()
            except Exception as e:  # noqa: BLE001
                log.error("loop.error", loop=getattr(fn, "__name__", "?"), error=str(e))
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.stop.wait(), timeout=seconds)

    async def run(self) -> None:
        await queue.ensure_group(self.r, self.s.stream, self.s.group)

        async def trim() -> None:
            await self.r.xtrim(self.s.stream, maxlen=self.s.stream_trim_maxlen, approximate=True)

        async def move_due() -> None:
            await queue.move_due(self.r, self.s.retry_zset, self.s.stream)

        loops = [
            asyncio.create_task(self._every(0.25, move_due)),
            asyncio.create_task(self._every(max(0.2, self.s.lease_s / 3), self.reclaim_once)),
            asyncio.create_task(self._every(15, self.reconcile_once)),
            asyncio.create_task(self._every(2, self.gauges_once)),
            asyncio.create_task(self._every(60, trim)),
            asyncio.create_task(self._every(600, self.purge_once)),
        ]
        if self.s.lab:
            from . import lab  # only here: it brings the whole REST API with it

            loops.append(asyncio.create_task(self._every(0.5, lambda: lab.maybe_crash(self.r, self.s, self.tasks))))
        log.info("worker.start", name=self.name, concurrency=self.s.worker_concurrency)
        while not self.stop.is_set():
            try:
                await self.consume_once()
            except Exception as e:  # noqa: BLE001
                log.error("consume.error", error=str(e))
                # Redis lost its data (e.g. restarted without a volume): the group must be created again.
                with contextlib.suppress(Exception):
                    await queue.ensure_group(self.r, self.s.stream, self.s.group)
                await asyncio.sleep(1)
        # Graceful shutdown: take no new work, let running deliveries finish. Whatever does not make it
        # in time is taken over by another worker after its lease.
        if self.tasks:
            await asyncio.wait(self.tasks, timeout=self.s.lease_s)
        for t in loops:
            t.cancel()
        await self.live.close()
        with contextlib.suppress(Exception):
            await live.worker_gone(self.r, self.s, self.name)
        log.info("worker.stop", name=self.name)


async def amain() -> None:
    s = get_settings()
    box = SecretBox(s.encryption_key)
    setup_logging(s.log_level)
    setup_tracing(s.service_name + "-worker")
    pool = await db.open_pool(s.database_url, max_size=s.db_pool_size)
    await db.prepare(pool, s.migrate_on_start)
    r = queue.connect(s.redis_url, timeout_s=5)  # longer than the 1 s that XREADGROUP waits for new messages
    sender = Sender(Allow(s.egress_allow), max_connections=s.worker_concurrency)
    provider = make_provider(
        s.llm_provider,
        api_key=s.llm_api_key,
        model=s.llm_model,
        timeout_s=30,
        base_url=s.llm_base_url,
        mock_latency_ms=s.mock_latency_ms,
        mock_fail_rate=s.mock_fail_rate,
    )
    w = Worker(s, pool, r, {"http": HttpConsumer(sender, box), "triage": TriageConsumer(provider)})
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, w.stop.set)
    try:
        async with Health(s.worker_metrics_port).serve():
            await w.run()
    finally:
        await sender.aclose()
        await r.aclose()
        await pool.close()


def main() -> None:
    asyncio.run(amain())


if __name__ == "__main__":
    main()

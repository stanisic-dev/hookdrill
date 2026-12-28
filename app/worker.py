"""Worker: consumes the stream with a consumer group and N concurrent tasks.

Delivery is at-least-once; effects are exactly-once because every step is a conditional UPDATE in
Postgres (db.claim/finish). Background loops in each worker:
  - move_due:  retry ZSET -> stream when backoff elapsed (atomic Lua)
  - reclaim:   XAUTOCLAIM messages idle > visibility timeout (their worker died)
  - reconcile: events stored but never enqueued (Redis blip during the webhook) -> enqueue
  - gauges:    queue depth for Prometheus
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import signal
import socket
import time
from typing import Any

from opentelemetry import context as otel_context
from prometheus_client import start_http_server
from redis.asyncio import Redis

from . import db, metrics, queue
from .config import Settings, get_settings
from .llm import PermanentError, Provider, make_provider
from .retry import backoff_seconds
from .telemetry import extract_context, log, setup_logging, setup_tracing, tracer


def traceparent_for(trace_id: str | None) -> str:
    """Continue the event's original trace when the original message is gone."""
    if trace_id and len(trace_id) == 32:
        return f"00-{trace_id}-{secrets.token_hex(8)}-01"
    return ""


class Worker:
    def __init__(self, s: Settings, pool: db.Pool, redis: Redis, provider: Provider, name: str | None = None) -> None:
        self.s, self.pool, self.r, self.provider = s, pool, redis, provider
        self.name = name or f"{socket.gethostname()}-{os.getpid()}"
        self.sem = asyncio.Semaphore(s.worker_concurrency)
        self.tasks: set[asyncio.Task[None]] = set()
        self.stop = asyncio.Event()

    # ---------------------------------------------------------------- one message
    async def handle(self, msg_id: str, fields: dict[str, str]) -> None:
        s = self.s
        event_id = fields.get("event_id", "")
        traceparent = fields.get("traceparent", "")
        ctx = extract_context(traceparent)
        token = otel_context.attach(ctx)  # type: ignore[arg-type]
        t0 = time.perf_counter()
        outcome = "error"
        try:
            with tracer.start_as_current_span("event.process", attributes={"event.id": event_id}):
                row = await db.claim(self.pool, event_id, s.visibility_timeout_s) if event_id else None
                if row is None:
                    status = await db.status_of(self.pool, event_id) if event_id else None
                    if status == "retrying":
                        # A duplicate arrived before the retry is due. Put it back on the schedule
                        # (the deadline comes from Postgres) and drop this message.
                        due = await db.retry_in(self.pool, event_id)
                        if due is not None:
                            await queue.schedule_retry(self.r, s.retry_zset, event_id, due, traceparent)
                            await self.r.xack(s.stream, s.group, msg_id)
                        outcome = "early"
                        return
                    if status in ("processing", "received", "queued"):
                        # Another worker owns it right now. Do NOT ack: if that worker dies, this
                        # pending message is what brings the event back (via XAUTOCLAIM).
                        outcome = "busy"
                        return
                    metrics.duplicates.inc()  # finished already, or unknown id
                    outcome = "duplicate"
                    await self.r.xack(s.stream, s.group, msg_id)
                    return
                attempts, lease = int(row["attempts"]), str(row["lease"])
                metrics.inflight.inc()
                try:
                    outcome = await self._process(event_id, lease, attempts, row["payload"]["data"], traceparent)
                finally:
                    metrics.inflight.dec()
                # Ack only after the outcome is durable in Postgres (and the retry is in the ZSET).
                await self.r.xack(s.stream, s.group, msg_id)
        except Exception as e:  # noqa: BLE001 — leave the message pending; XAUTOCLAIM will retry it
            log.error("event.crash", event_id=event_id, error=f"{type(e).__name__}: {e}")
        finally:
            otel_context.detach(token)
            metrics.processed.labels(outcome).inc()
            metrics.process_seconds.labels(outcome).observe(time.perf_counter() - t0)

    async def _process(self, event_id: str, lease: str, attempts: int, data: dict[str, Any], traceparent: str) -> str:
        s = self.s
        if attempts > s.max_attempts:
            # Earlier attempts crashed before they could record a result (e.g. the worker was killed).
            err = "attempts exhausted without a recorded result"
            return await self._dead(event_id, lease, err, attempts, "exhausted")
        try:
            with tracer.start_as_current_span("llm.triage", attributes={"llm.model": self.provider.model}):
                res = await asyncio.wait_for(
                    self.provider.triage(data.get("subject", ""), data["body"]), timeout=s.llm_timeout_s
                )
        except PermanentError as e:
            return await self._dead(event_id, lease, f"PermanentError: {e}", attempts, "permanent")
        except Exception as e:  # noqa: BLE001 — 429/5xx/timeouts, and anything unexpected, count as an attempt
            err = f"{type(e).__name__}: {e}"
            if attempts >= s.max_attempts:
                return await self._dead(event_id, lease, err, attempts, "exhausted")
            delay = backoff_seconds(attempts, s.backoff_base_s, s.backoff_cap_s)
            if not await db.mark_retrying(self.pool, event_id, lease, err, delay):
                return "fenced"  # lost the claim meanwhile; the new owner decides
            await queue.schedule_retry(self.r, s.retry_zset, event_id, delay, traceparent)
            metrics.retries.inc()
            log.info("event.retry", event_id=event_id, attempt=attempts, delay_s=round(delay, 3), error=err)
            return "retry"
        e2e = await db.finish(self.pool, event_id, lease, res.model_dump(mode="json"))
        if e2e is None:
            return "fenced"
        metrics.e2e_seconds.observe(e2e)
        m = res.model
        metrics.llm_tokens.labels("in", m).inc(res.input_tokens)
        metrics.llm_tokens.labels("out", m).inc(res.output_tokens)
        metrics.llm_cost.labels(m).inc(res.cost_usd)
        metrics.llm_seconds.labels(m).observe(res.latency_ms / 1000)
        log.info(
            "event.done",
            event_id=event_id,
            attempt=attempts,
            category=res.triage.category.value,
            priority=res.triage.priority.value,
        )
        return "done"

    async def _dead(self, event_id: str, lease: str, err: str, attempts: int, reason: str) -> str:
        if not await db.mark_dead(self.pool, event_id, lease, err):
            return "fenced"
        # Postgres (status='dead') is the record; the DLQ stream is the notification for operators.
        await queue.dead_letter(self.r, self.s.dlq_stream, event_id, err, attempts)
        metrics.dlq.labels(reason).inc()
        log.warning("event.dead", event_id=event_id, attempt=attempts, reason=reason, error=err)
        return "dead"

    def _spawn(self, msg_id: str, fields: dict[str, str]) -> None:
        async def run() -> None:
            try:
                await self.handle(msg_id, fields)
            finally:
                self.sem.release()

        t = asyncio.create_task(run())
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)

    # ---------------------------------------------------------------- loops
    async def consume_once(self, block_ms: int = 1000) -> int:
        s = self.s
        free = s.worker_concurrency - len(self.tasks)
        if free <= 0:
            await asyncio.sleep(0.01)
            return 0
        resp: Any = await self.r.xreadgroup(
            s.group, self.name, {s.stream: ">"}, count=min(free, s.worker_batch), block=block_ms
        )
        n = 0
        for _stream, msgs in resp or []:
            for mid, fields in msgs:
                await self.sem.acquire()
                self._spawn(mid.decode() if isinstance(mid, bytes) else mid, queue.decode(fields))
                n += 1
        return n

    async def reclaim_once(self) -> int:
        s = self.s
        res = await self.r.xautoclaim(
            s.stream, s.group, self.name, min_idle_time=int(s.visibility_timeout_s * 1000), start_id="0-0", count=50
        )
        msgs = res[1] if res else []
        for mid, fields in msgs:
            if not fields:  # entry was trimmed; nothing to do
                continue
            metrics.reclaimed.inc()
            await self.sem.acquire()
            self._spawn(mid.decode() if isinstance(mid, bytes) else mid, queue.decode(fields))
        return len(msgs)

    async def reconcile_once(self) -> int:
        """Only one worker at a time (short Redis lock). Two cases:
        - stored but never enqueued (Redis failed during the webhook) -> enqueue
        - unfinished and untouched for a long time (message or retry entry lost) -> enqueue again;
          claim() makes a duplicate harmless."""
        if not await self.r.set("triage:reconcile-lock", self.name, nx=True, ex=25):
            return 0
        ids = await db.stuck_received(self.pool, older_than_s=10)
        for eid in ids:
            await queue.enqueue(self.r, self.s.stream, eid)
            await db.mark_queued(self.pool, eid)
            metrics.reconciled.inc()
        stale_s = 3 * max(self.s.backoff_cap_s, self.s.visibility_timeout_s, self.s.llm_timeout_s)
        stale = await db.stale_open(self.pool, older_than_s=stale_s)
        for row in stale:
            await queue.enqueue(self.r, self.s.stream, str(row["id"]), traceparent_for(row.get("trace_id")))
            metrics.reconciled.inc()
        return len(ids) + len(stale)

    async def gauges_once(self) -> None:
        b = await queue.backlog(self.r, self.s.stream, self.s.group, self.s.retry_zset)
        for part in ("lag", "pending", "retry"):
            metrics.queue_depth.labels(part).set(b[part])
        metrics.queue_depth.labels("dlq").set(await self.r.xlen(self.s.dlq_stream))

    async def _every(self, seconds: float, fn: Any) -> None:
        while not self.stop.is_set():
            try:
                await fn()
            except Exception as e:  # noqa: BLE001
                log.error("loop.error", loop=fn.__name__, error=str(e))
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
            asyncio.create_task(self._every(max(1.0, self.s.visibility_timeout_s / 3), self.reclaim_once)),
            asyncio.create_task(self._every(15, self.reconcile_once)),
            asyncio.create_task(self._every(2, self.gauges_once)),
            asyncio.create_task(self._every(60, trim)),
        ]
        log.info("worker.start", name=self.name, concurrency=self.s.worker_concurrency, provider=self.provider.name)
        while not self.stop.is_set():
            try:
                await self.consume_once()
            except Exception as e:  # noqa: BLE001
                log.error("consume.error", error=str(e))
                await asyncio.sleep(1)
        # Graceful shutdown: stop reading, let in-flight events finish (unfinished ones are reclaimed later).
        if self.tasks:
            await asyncio.wait(self.tasks, timeout=self.s.llm_timeout_s)
        for t in loops:
            t.cancel()
        log.info("worker.stop", name=self.name)


async def amain() -> None:
    s = get_settings()
    setup_logging(s.log_level)
    setup_tracing(s.service_name + "-worker")
    start_http_server(s.worker_metrics_port)
    pool = await db.open_pool(s.database_url, max_size=max(4, s.worker_concurrency + 2))
    await db.migrate(pool)
    r = Redis.from_url(s.redis_url)
    provider = make_provider(
        s.llm_provider,
        api_key=s.llm_api_key,
        model=s.llm_model,
        timeout_s=s.llm_timeout_s,
        base_url=s.llm_base_url,
        mock_latency_ms=s.mock_latency_ms,
        mock_fail_rate=s.mock_fail_rate,
    )
    w = Worker(s, pool, r, provider)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, w.stop.set)
    try:
        await w.run()
    finally:
        await r.aclose()
        await pool.close()


def main() -> None:
    asyncio.run(amain())


if __name__ == "__main__":
    main()

"""HTTP API: signed webhooks in, event status out, Prometheus metrics.

POST /webhooks/{source}   load shedding -> verify signature -> backpressure check -> idempotent insert -> enqueue -> 202
GET  /events/{id}         status + triage result
GET  /healthz /readyz     liveness / readiness (Postgres + Redis)
GET  /metrics             Prometheus
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from psycopg_pool import PoolTimeout
from pydantic import ValidationError
from redis.asyncio import Redis

from . import db, metrics, queue, signing
from .config import Settings, get_settings
from .models import WebhookEvent
from .telemetry import current_trace_id, inject_traceparent, log, setup_logging, setup_tracing, tracer

MAX_BODY = 256 * 1024


async def read_capped(request: Request, limit: int) -> bytes | None:
    """Read the body but stop as soon as it exceeds `limit` (None = too large)."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        return None
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if len(buf) > limit:
            return None
    return bytes(buf)


def busy(retry_after_s: int) -> JSONResponse:
    return JSONResponse({"error": "busy, retry later"}, status_code=503, headers={"Retry-After": str(retry_after_s)})


class InflightLimit:
    """Admission control: at most `limit` webhook requests in flight per process.

    Over the limit the request is refused at once with 503 + Retry-After. A sender that retries
    later is better off than one whose request waits 10 s in a queue and then times out, and the
    requests that are admitted keep a low latency. No await between check and increment, so this is
    race-free on one event loop.
    """

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.n = 0

    def try_enter(self) -> bool:
        if self.n >= self.limit:
            return False
        self.n += 1
        metrics.api_inflight.set(self.n)
        return True

    def leave(self) -> None:
        self.n -= 1
        metrics.api_inflight.set(self.n)


class BacklogCache:
    """Backpressure reads Redis at most every 200 ms instead of on every request."""

    def __init__(self) -> None:
        self.at = 0.0
        self.total = 0

    async def get(self, r: Redis, s: Settings) -> int:
        now = time.monotonic()
        if now - self.at > 0.2:
            b = await queue.backlog(r, s.stream, s.group, s.retry_zset)
            self.total, self.at = b["total"], now
            for part in ("lag", "pending", "retry"):
                metrics.queue_depth.labels(part).set(b[part])
        return self.total


def create_app(settings: Settings | None = None) -> FastAPI:
    s = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        setup_logging(s.log_level)
        setup_tracing(s.service_name + "-api")
        app.state.pool = await db.open_pool(s.database_url, acquire_timeout_s=s.db_acquire_timeout_s)
        await db.migrate(app.state.pool)
        app.state.redis = Redis.from_url(s.redis_url)
        await queue.ensure_group(app.state.redis, s.stream, s.group)
        app.state.backlog = BacklogCache()
        yield
        await app.state.redis.aclose()
        await app.state.pool.close()

    app = FastAPI(title="triage-pipeline", version="0.1.0", lifespan=lifespan)
    secrets = s.secrets_by_source()
    limit = InflightLimit(s.max_inflight)

    @app.post("/webhooks/{source}", status_code=202)
    async def webhook(source: str, request: Request) -> Response:
        label = source if source in secrets else "unknown"  # never a label value from the URL as-is
        if not limit.try_enter():
            metrics.webhooks.labels(source=label, outcome="overloaded").inc()
            return busy(1)
        try:
            return await handle_webhook(source, request)
        except PoolTimeout:
            # Postgres is saturated: shed load instead of failing with 500 after a long wait.
            metrics.webhooks.labels(source=label, outcome="overloaded").inc()
            return busy(2)
        finally:
            limit.leave()

    async def handle_webhook(source: str, request: Request) -> Response:
        t0 = time.perf_counter()
        with tracer.start_as_current_span("webhook.receive", attributes={"webhook.source": source}):
            secret = secrets.get(source)
            if secret is None:
                metrics.webhooks.labels(source="unknown", outcome="unknown_source").inc()
                raise HTTPException(404, "unknown source")
            body = await read_capped(request, MAX_BODY)
            if body is None:
                metrics.webhooks.labels(source, "too_large").inc()
                raise HTTPException(413, "body too large")
            try:
                signing.verify(
                    secret,
                    request.headers.get("x-timestamp"),
                    request.headers.get("x-signature"),
                    body,
                    s.signature_tolerance_s,
                )
            except signing.SignatureError as e:
                metrics.webhooks.labels(source, "bad_signature").inc()
                log.warning("webhook.rejected", source=source, reason=str(e))
                raise HTTPException(401, "invalid signature") from e
            try:
                ev = WebhookEvent.model_validate_json(body)
            except ValidationError as e:
                metrics.webhooks.labels(source, "invalid").inc()
                raise HTTPException(422, "invalid payload") from e

            r: Redis = request.app.state.redis
            if await request.app.state.backlog.get(r, s) >= s.max_backlog:
                metrics.webhooks.labels(source, "backpressure").inc()
                return busy(5)

            pool = request.app.state.pool
            event_id, created, status = await db.insert_event(
                pool, source, ev.id, ev.type, json.loads(ev.model_dump_json()), current_trace_id()
            )
            if not created:
                metrics.webhooks.labels(source, "duplicate").inc()
                return JSONResponse({"id": event_id, "status": status, "duplicate": True}, status_code=200)
            try:
                await queue.enqueue(r, s.stream, event_id, inject_traceparent())
                await db.mark_queued(pool, event_id)
                status = "queued"
            except Exception as e:  # noqa: BLE001 — the row is safe in Postgres; the reconciler re-enqueues it
                log.error("enqueue.failed", event_id=event_id, error=str(e))
            metrics.webhooks.labels(source, "accepted").inc()
            metrics.ingest_seconds.observe(time.perf_counter() - t0)
            log.info("webhook.accepted", source=source, event_id=event_id, external_id=ev.id)
            return JSONResponse({"id": event_id, "status": status}, status_code=202)

    @app.get("/events/{event_id}")
    async def get_event(event_id: str, request: Request) -> dict[str, Any]:
        row = await db.get_event(request.app.state.pool, event_id)
        if not row:
            raise HTTPException(404, "not found")
        return row

    @app.get("/stats")
    async def stats(request: Request) -> dict[str, Any]:
        b = await queue.backlog(request.app.state.redis, s.stream, s.group, s.retry_zset)
        return {"events": await db.status_counts(request.app.state.pool), "queue": b}

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz(request: Request) -> dict[str, str]:
        try:
            await request.app.state.redis.ping()
            async with request.app.state.pool.connection() as c:
                await c.execute("SELECT 1")
        except Exception as e:  # noqa: BLE001
            raise HTTPException(503, "not ready") from e
        return {"status": "ready"}

    @app.get("/metrics")
    async def prom() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return app


app = create_app()

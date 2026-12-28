"""POST /webhooks/{source}: check the signature, store, enqueue, answer. No slow work happens here.

load shedding -> known source? -> body size -> signature -> backpressure -> store (Postgres) -> enqueue (Redis)
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout
from redis.asyncio import Redis
from redis.exceptions import RedisError

from . import deliveries, metrics, queue, signatures
from .config import Settings
from .consumers import forwardable
from .crypto import SecretBox
from .db import Pool
from .errors import problem
from .telemetry import current_trace_id, log, tracer

MAX_BODY = 1024 * 1024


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
    return problem(503, "busy", "not stored, send it again later", {"Retry-After": str(retry_after_s)})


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
            self.at = now
            try:
                self.total = (await queue.backlog(r, s.stream, s.group, s.retry_zset))["total"]
            except (RedisError, OSError) as e:
                # Redis is down: keep accepting. Events are safe in Postgres and are enqueued later.
                log.error("backlog.unavailable", error=str(e))
                self.total = 0
        return self.total


@dataclass(frozen=True)
class Source:
    id: str
    kind: signatures.SourceKind
    secrets: list[str]


class SourceCache:
    """Saves one query and one decryption per webhook. A changed secret is noticed after at most TTL seconds."""

    TTL = 3.0

    def __init__(self, box: SecretBox) -> None:
        self.box = box
        self.items: dict[str, tuple[float, Source]] = {}

    async def get(self, pool: Pool, name: str) -> Source | None:
        hit = self.items.get(name)
        if hit and time.monotonic() - hit[0] < self.TTL:
            return hit[1]
        self.items.pop(name, None)
        async with pool.connection() as c:
            cur = await c.execute(
                "SELECT id, kind, secret, secret_old FROM sources WHERE name=%s AND archived_at IS NULL", (name,)
            )
            row = await cur.fetchone()
        if not row:
            return None
        secrets = [self.box.decrypt(x) for x in (row["secret"], row["secret_old"]) if x]
        src = Source(str(row["id"]), signatures.SourceKind(row["kind"]), secrets)
        self.items[name] = (time.monotonic(), src)
        return src


def make_router(s: Settings) -> APIRouter:
    router = APIRouter(tags=["webhooks"])
    limit = InflightLimit(s.max_inflight)

    @router.post(
        "/webhooks/{source}",
        status_code=202,
        summary="Receive a webhook",
        responses={
            200: {"description": "This event was already received (same id, same source)"},
            401: {"description": "Signature missing, wrong or too old"},
            404: {"description": "Unknown source"},
            413: {"description": "Body larger than 1 MiB"},
            422: {"description": "No usable event id"},
            503: {"description": "Refused on purpose, nothing was stored; send again after Retry-After"},
        },
    )
    async def webhook(source: str, request: Request) -> Response:
        if not limit.try_enter():
            metrics.webhooks.labels("-", "overloaded").inc()
            return busy(1)
        try:
            with tracer.start_as_current_span("webhook.receive"):
                return await receive(source, request)
        except PoolTimeout:
            # Postgres is saturated: refuse quickly instead of failing with 500 after a long wait.
            metrics.webhooks.labels("-", "overloaded").inc()
            return busy(2)
        finally:
            limit.leave()

    async def receive(name: str, request: Request) -> Response:
        t0 = time.perf_counter()
        st = request.app.state
        src = await st.sources.get(st.pool, name)
        if src is None:
            metrics.webhooks.labels("-", "unknown_source").inc()  # a name from the URL never becomes a label
            return problem(404, "unknown_source", "no source with this name")
        body = await read_capped(request, MAX_BODY)
        if body is None:
            metrics.webhooks.labels(name, "too_large").inc()
            return problem(413, "too_large", f"the body is larger than {MAX_BODY} bytes")
        headers = dict(request.headers)
        try:
            seen = signatures.verify(src.kind, src.secrets, headers, body, s.signature_tolerance_s)
        except signatures.SignatureError as e:
            metrics.webhooks.labels(name, "bad_signature").inc()
            log.warning("webhook.rejected", source=name, reason=str(e))
            return problem(401, "bad_signature", str(e))
        except signatures.PayloadError as e:
            metrics.webhooks.labels(name, "invalid").inc()
            return problem(422, "no_event_id", str(e))

        if await st.backlog.get(st.redis, s) >= s.max_backlog:
            metrics.webhooks.labels(name, "backpressure").inc()
            return busy(5)

        event_id, created, ids = await deliveries.store_event(
            st.pool,
            deliveries.NewEvent(src.id, seen.external_id, seen.type, forwardable(headers), body, current_trace_id()),
        )
        # From here on the event is safe, so the answer is a success whatever happens to Redis.
        if not created:
            metrics.webhooks.labels(name, "duplicate").inc()
            return JSONResponse({"id": event_id, "duplicate": True}, 200)
        if ids:
            try:
                await queue.enqueue(st.redis, s.stream, ids)
                await deliveries.mark_queued(st.pool, ids)
            except Exception as e:  # noqa: BLE001 - the reconciler enqueues it later
                log.error("enqueue.failed", event_id=event_id, error=str(e))
        metrics.webhooks.labels(name, "accepted").inc()
        metrics.ingest_seconds.observe(time.perf_counter() - t0)
        log.info("webhook.accepted", source=name, event_id=event_id, type=seen.type, deliveries=len(ids))
        return JSONResponse({"id": event_id, "duplicate": False, "deliveries": len(ids)}, 202)

    return router

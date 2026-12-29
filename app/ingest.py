"""POST /webhooks/{source}: check the signature, store, enqueue, answer. No slow work happens here.

load shedding -> known source? -> body size -> signature -> backpressure -> store (Postgres) -> answer
                                                                                          -> enqueue (Redis)
"""

from __future__ import annotations

import asyncio
import functools
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from psycopg import OperationalError
from psycopg_pool import PoolTimeout
from redis.asyncio import Redis
from redis.exceptions import RedisError
from starlette.types import ASGIApp, Receive, Scope, Send

from . import deliveries, live, metrics, queue, signatures
from .batcher import Batcher, Busy
from .config import Settings
from .consumers import forwardable
from .crypto import SecretBox
from .db import Pool
from .errors import problem
from .telemetry import current_trace_id, log, tracer

MAX_BODY = 1024 * 1024
BODY_S = 10.0  # a sender has this long for its body; providers need milliseconds
LOOKUP_S = 5.0  # Postgres has this long to say whether a source exists
SOURCE_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")  # as in app/v1.py; anything else cannot exist


class Full(Exception):
    """No room for more webhooks at the moment."""


async def read_capped(request: Request, limit: int, inflight: InflightLimit) -> bytes | None:
    """Read the body but stop as soon as it exceeds `limit` (None = too large). Memory is counted when it arrives, not
    when it is announced: otherwise 64 idle connections that announce 1 MiB each would stop everybody else. The caller
    gives the memory back, also when this raises."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        return None
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if len(buf) > limit:
            return None
        if not inflight.reserve(len(chunk)):
            raise Full
        request.state.reserved += len(chunk)
    return bytes(buf)


@functools.lru_cache
def busy(retry_after_s: int) -> JSONResponse:
    """Built once and reused: refusing has to be cheap, because it happens when there is no CPU to spare."""
    return problem(503, "busy", "not accepted, send it again later", {"Retry-After": str(retry_after_s)})


class InflightLimit:
    """Admission control: at most `limit` webhooks in work per process, and at most `max_bytes` of bodies in memory.
    A request whose body has not arrived yet is not in work: nobody else has to wait for a slow sender.

    Over the limit the request is refused at once with 503 + Retry-After. A sender that retries
    later is better off than one whose request waits 10 s in a queue and then times out, and the
    requests that are admitted keep a low latency. No await between check and increment, so this is
    race-free on one event loop.
    """

    def __init__(self, limit: int, max_bytes: int = 64 * MAX_BODY) -> None:
        self.limit, self.max_bytes = limit, max_bytes
        self.n = self.bytes = 0

    def try_enter(self) -> bool:
        if self.n >= self.limit:
            return False
        self.n += 1
        metrics.api_inflight.set(self.n)
        return True

    def leave(self) -> None:
        self.n -= 1
        metrics.api_inflight.set(self.n)

    def reserve(self, size: int) -> bool:
        if self.bytes + size > self.max_bytes:
            return False
        self.bytes += size
        return True

    def release(self, size: int) -> None:
        self.bytes -= size


class BacklogCache:
    """Backpressure needs the queue length, but no webhook waits for it: the last known value is used while one
    background task asks Redis again, at most every 200 ms."""

    def __init__(self) -> None:
        self.at = 0.0
        self.total = 0
        self.task: asyncio.Task[None] | None = None

    def get(self, r: Redis, s: Settings) -> int:
        if time.monotonic() - self.at > 0.2 and (self.task is None or self.task.done()):
            self.task = asyncio.create_task(self.refresh(r, s))
        return self.total

    async def refresh(self, r: Redis, s: Settings) -> None:
        try:
            self.total = (await queue.backlog(r, s.stream, s.group, s.retry_zset))["total"]
        except (RedisError, OSError) as e:
            log.warning("backlog.unavailable", error=str(e))
            self.total = 0
        self.at = time.monotonic()


class Store:
    """Webhook -> Postgres -> Redis, both in groups. The caller waits for Postgres only: from that moment the event is
    safe, and the answer does not depend on Redis."""

    def __init__(self, s: Settings, pool: Pool, redis: Redis, publisher: live.Publisher) -> None:
        self.s, self.pool, self.redis, self.live = s, pool, redis, publisher
        self.writes = Batcher(self._write, s.store_batch, s.store_parallel, max_weight=8 * MAX_BODY)
        self.messages = Batcher(self._enqueue, 1000)
        self.sending: set[asyncio.Task[None]] = set()

    async def put(self, ev: deliveries.NewEvent) -> deliveries.Stored:
        return await self.writes.submit(ev, weight=len(ev.body), max_wait_s=self.s.store_wait_s)

    async def _write(self, events: Sequence[deliveries.NewEvent]) -> list[deliveries.Stored]:
        metrics.store_batch.observe(len(events))
        # Postgres that does not answer: give up, so the sender gets a 503 and tries again. If the statement was
        # committed after all, that second try is recognised as a duplicate.
        async with asyncio.timeout(10):
            stored = await deliveries.store_events(self.pool, events)
        if ids := [d for x in stored for d in x.delivery_ids]:
            t = asyncio.create_task(self.messages.submit(ids))
            self.sending.add(t)
            t.add_done_callback(self.sending.discard)
        self._show(events, stored)
        return stored

    def _show(self, events: Sequence[deliveries.NewEvent], stored: Sequence[deliveries.Stored]) -> None:
        new = sum(x.created for x in stored)
        lines = [
            live.change({"id": d, "event_id": x.event_id, "event_type": ev.type, "destination_id": to}, "queued")
            | {"source_id": ev.source_id, "round": 1, "attempts": 0}
            for ev, x in zip(events[: live.MAX_ITEMS], stored, strict=False)
            for d, to in zip(x.delivery_ids, x.destination_ids, strict=True)
        ]
        self.live.add(lines, received=new, duplicate=len(stored) - new)

    async def _enqueue(self, groups: Sequence[list[str]]) -> list[None]:
        ids = [d for g in groups for d in g]
        try:
            await queue.enqueue(self.redis, self.s.stream, ids)
        except (RedisError, OSError) as e:
            log.error("enqueue.failed", count=len(ids), error=str(e))
            try:
                await deliveries.mark_pending(self.pool, ids)
            except Exception as e2:  # noqa: BLE001 - lost_work() finds them later, still 'queued'
                log.error("mark_pending.failed", count=len(ids), error=str(e2))
        return [None] * len(groups)

    async def close(self) -> None:
        await self.writes.close()
        if self.sending:
            await asyncio.wait(self.sending)
        await self.live.close()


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

    def forget(self, name: str) -> None:
        """After a change in this process. Other processes notice it when their copy is too old."""
        self.items.pop(name, None)


class WebhookPath:
    """Answers POST /webhooks/{source} in front of FastAPI. Routing, dependency handling and exception wrappers cost
    more CPU than our own work on a webhook. The route in `make_router` keeps the endpoint in the OpenAPI document and
    runs the same code."""

    def __init__(self, app: ASGIApp, handle: Callable[[str, Request], Awaitable[Response]]) -> None:
        self.app, self.handle = app, handle

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] == "POST" and scope["path"].startswith("/webhooks/"):
            name = scope["path"][len("/webhooks/") :]
            if name and "/" not in name:
                await (await self.handle(name, Request(scope, receive)))(scope, receive, send)
                return
        await self.app(scope, receive, send)


def make_router(handle: Callable[[str, Request], Awaitable[Response]]) -> APIRouter:
    router = APIRouter(tags=["webhooks"])

    @router.post(
        "/webhooks/{source}",
        status_code=202,
        summary="Receive a webhook",
        responses={
            200: {"description": "This event was already received (same id, same source)"},
            401: {"description": "Signature missing, wrong or too old"},
            404: {"description": "Unknown source"},
            408: {"description": "The body did not arrive within 10 seconds"},
            413: {"description": "Body larger than 1 MiB"},
            422: {"description": "No usable event id"},
            503: {"description": "Not accepted; send the same event again after Retry-After"},
        },
    )
    async def webhook(source: str, request: Request) -> Response:
        return await handle(source, request)

    return router


def make_handler(s: Settings) -> Callable[[str, Request], Awaitable[Response]]:
    limit = InflightLimit(s.max_inflight, s.max_inflight_mb * MAX_BODY)

    async def webhook(source: str, request: Request) -> Response:
        if limit.n >= limit.limit:  # refused before its body is read: refusing has to be cheap
            metrics.webhooks.labels("-", "overloaded").inc()
            return busy(1)
        request.state.reserved = 0
        try:
            with tracer.start_as_current_span("webhook.receive"):
                return await receive(source, request)
        except Full:
            metrics.webhooks.labels("-", "overloaded").inc()
            return busy(1)
        except (Busy, PoolTimeout, TimeoutError, OperationalError) as e:
            # Postgres is saturated, slow or gone: refuse quickly instead of failing with 500 after a long wait.
            if not isinstance(e, Busy):
                log.error("store.failed", error=f"{type(e).__name__}: {e}")
            metrics.webhooks.labels("-", "overloaded").inc()
            return busy(2)
        except Exception:
            metrics.webhooks.labels("-", "error").inc()  # our fault, and counted as such in the SLO
            raise
        finally:
            limit.release(request.state.reserved)

    async def receive(name: str, request: Request) -> Response:
        t0 = time.perf_counter()
        st = request.app.state
        async with asyncio.timeout(LOOKUP_S):
            src = await st.sources.get(st.pool, name) if SOURCE_NAME.fullmatch(name) else None
        if src is None:
            metrics.webhooks.labels("-", "unknown_source").inc()  # a name from the URL never becomes a label
            return problem(404, "unknown_source", "no source with this name")
        try:
            async with asyncio.timeout(BODY_S):
                body = await read_capped(request, MAX_BODY, limit)
        except TimeoutError:
            metrics.webhooks.labels(name, "too_slow").inc()
            return problem(408, "too_slow", f"the body did not arrive within {BODY_S:.0f} s", {"Connection": "close"})
        if body is None:
            metrics.webhooks.labels(name, "too_large").inc()
            return problem(413, "too_large", f"the body is larger than {MAX_BODY} bytes")
        if not limit.try_enter():
            raise Full
        try:
            return await accept(src, name, request, body, t0)
        finally:
            limit.leave()

    async def accept(src: Source, name: str, request: Request, body: bytes, t0: float) -> Response:
        st = request.app.state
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

        if st.backlog.get(st.redis, s) >= s.max_backlog:
            metrics.webhooks.labels(name, "backpressure").inc()
            return busy(5)

        ev = deliveries.NewEvent(src.id, seen.external_id, seen.type, forwardable(headers), body, current_trace_id())
        stored = await st.store.put(ev)
        if not stored.created:
            metrics.webhooks.labels(name, "duplicate").inc()
            return JSONResponse({"id": stored.event_id, "duplicate": True}, 200)
        metrics.webhooks.labels(name, "accepted").inc()
        metrics.ingest_seconds.observe(time.perf_counter() - t0)
        log.debug("webhook.accepted", source=name, event_id=stored.event_id, type=seen.type)
        return JSONResponse({"id": stored.event_id, "duplicate": False, "deliveries": len(stored.delivery_ids)}, 202)

    return webhook

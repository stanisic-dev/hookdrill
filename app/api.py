"""The HTTP application: webhooks in (ingest.py), REST API (v1.py), health and metrics."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from redis.asyncio import Redis

from . import auth, db, errors, ingest, queue, v1
from .config import Settings, get_settings
from .crypto import SecretBox
from .egress import Allow
from .telemetry import log, setup_logging, setup_tracing

VERSION = "0.2.0"
DESCRIPTION = """Self-hosted webhook gateway: receives signed webhooks, stores them, forwards them with retries,
and shows and replays every delivery.

**Errors** are `application/problem+json` with a stable `code`. **Lists** return `items` and `next_cursor`; pass it
back as `cursor`. **Rate limit**: per API key; a `429` has `Retry-After`. Delivery is **at-least-once**: a
destination can receive the same `webhook-id` more than once and must ignore repeats."""


def init_state(app: FastAPI, s: Settings, pool: db.Pool, redis: Redis) -> None:
    box = SecretBox(s.encryption_key)
    app.state.settings, app.state.pool, app.state.redis, app.state.box = s, pool, redis, box
    app.state.backlog, app.state.sources = ingest.BacklogCache(), ingest.SourceCache(box)
    app.state.allow = Allow(s.egress_allow)


def create_app(settings: Settings | None = None) -> FastAPI:
    s = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        setup_logging(s.log_level)
        setup_tracing(s.service_name + "-api")
        pool = await db.open_pool(s.database_url, acquire_timeout_s=s.db_acquire_timeout_s)
        redis = Redis.from_url(s.redis_url)
        init_state(app, s, pool, redis)
        await db.migrate(pool)
        await auth.ensure_bootstrap_key(pool, s.bootstrap_api_key)
        await queue.ensure_group(redis, s.stream, s.group)
        yield
        await redis.aclose()
        await pool.close()

    app = FastAPI(title="Surge", version=VERSION, description=DESCRIPTION, lifespan=lifespan)
    errors.install(app)
    app.include_router(ingest.make_router(s))
    app.include_router(v1.router)

    @app.get("/healthz", tags=["health"], summary="The process is alive")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", tags=["health"], summary="Ready for traffic (Postgres answers)")
    async def readyz(request: Request, response: Response) -> dict[str, str]:
        # Only Postgres decides: without it nothing can be stored. Without Redis webhooks are still accepted
        # and enqueued later, so taking the API out of rotation would turn a delay into an outage.
        out = {"status": "ready", "redis": "ok"}
        try:
            async with request.app.state.pool.connection() as c:
                await c.execute("SELECT 1")
        except Exception as e:  # noqa: BLE001
            log.error("readyz.postgres", error=str(e))
            response.status_code = 503
            out["status"] = "not ready"
        try:
            await request.app.state.redis.ping()
        except Exception:  # noqa: BLE001
            out["redis"] = "down, deliveries are delayed"
        return out

    @app.get("/metrics", include_in_schema=False)
    async def prom() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return app

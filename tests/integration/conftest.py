"""Real Postgres + Redis. Uses TEST_DATABASE_URL / TEST_REDIS_URL when set (CI service containers),
otherwise starts throwaway containers with testcontainers. Every test gets empty tables."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import Any

import httpx
import pytest
import pytest_asyncio
import uvicorn
from cryptography.fernet import Fernet
from redis.asyncio import Redis

from app import api, auth, db, deliveries, queue, signatures
from app.config import Settings
from app.consumers import HttpConsumer, Outcome
from app.crypto import SecretBox
from app.egress import Allow, Sender
from app.receiver import create_receiver
from app.worker import Worker

ADMIN = "hkd_integration-test-admin-key-0123456789"
GENERIC_SECRET = "generic-secret"  # noqa: S105


@pytest.fixture(scope="session")
def urls() -> Iterator[tuple[str, str]]:
    pg, rd = os.environ.get("TEST_DATABASE_URL"), os.environ.get("TEST_REDIS_URL")
    if pg and rd:
        yield pg, rd
        return
    from testcontainers.postgres import PostgresContainer
    from testcontainers.redis import RedisContainer

    # No Docker = an error, not a skip: a skipped suite looks green and proves nothing.
    with PostgresContainer("postgres:16-alpine", driver=None) as p, RedisContainer("redis:7-alpine") as r:
        yield p.get_connection_url(), f"redis://{r.get_container_host_ip()}:{r.get_exposed_port(6379)}/0"


@pytest.fixture
def settings(urls: tuple[str, str]) -> Settings:
    ns = uuid.uuid4().hex[:8]
    return Settings(
        _env_file=None,
        database_url=urls[0],
        redis_url=urls[1],
        encryption_key=Fernet.generate_key().decode(),
        bootstrap_api_key=ADMIN,
        egress_allow="localhost",
        stream=f"t:{ns}:work",
        group=f"t:{ns}:g",
        dlq_stream=f"t:{ns}:dlq",
        live_prefix=f"t:{ns}:",
        retry_zset=f"t:{ns}:retry",
        rate_limit_per_s=1000,
        rate_limit_burst=1000,
        worker_concurrency=8,
        backoff_base_s=0.05,
        backoff_cap_s=0.2,
        lease_s=0.6,
    )


@pytest_asyncio.fixture
async def pool(settings: Settings) -> AsyncIterator[db.Pool]:
    p = await db.open_pool(settings.database_url, min_size=1, max_size=10)
    await db.migrate(p)
    async with p.connection() as c:
        await c.execute(
            "TRUNCATE sources, destinations, routes, events, deliveries, delivery_attempts, api_keys, simulations, "
            "outbox, audit_log, analytics_minutes, analytics_seen"
        )
    yield p
    await p.close()


@pytest_asyncio.fixture
async def redis(settings: Settings) -> AsyncIterator[Redis]:
    r = Redis.from_url(settings.redis_url)
    await queue.ensure_group(r, settings.stream, settings.group)
    yield r
    await r.delete(settings.stream, settings.dlq_stream, settings.retry_zset)
    await r.aclose()


class Script:
    """A consumer that follows a script: returns or raises the given steps in order, then succeeds."""

    def __init__(self, *steps: Outcome | Exception | float) -> None:
        self.steps = list(steps)
        self.jobs: list[dict[str, Any]] = []

    async def handle(self, job: dict[str, Any]) -> Outcome:
        self.jobs.append(job)
        step = self.steps.pop(0) if self.steps else Outcome(True, status_code=200)
        if isinstance(step, float):  # a slow answer
            await asyncio.sleep(step)
            return Outcome(True, status_code=200)
        if isinstance(step, Exception):
            raise step
        return step


class Env:
    """The whole system in one process: API, database, queue, and workers with any consumer."""

    def __init__(self, s: Settings, pool: db.Pool, redis: Redis) -> None:
        self.s, self.pool, self.redis = s, pool, redis
        self.app = api.create_app(s)
        api.init_state(self.app, s, pool, redis)
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://hookdrill",
            headers={"authorization": f"Bearer {ADMIN}"},
        )

    async def call(self, method: str, path: str, want: int, **kw: Any) -> Any:
        r = await self.http.request(method, "/v1" + path, **kw)
        assert r.status_code == want, f"{method} {path}: {r.status_code} {r.text}"
        return r.json() if r.content else None

    async def setup(self, url: str = "https://example.com/hook", source: str = "shop", **dest: Any) -> dict[str, Any]:
        """One generic source with one http destination."""
        d = await self.call("POST", "/destinations", 201, json={"name": f"{source}-app", "url": url, **dest})
        body = {"name": source, "kind": "generic", "secret": GENERIC_SECRET, "destination_ids": [d["id"]]}
        return {"destination": d, "source": await self.call("POST", "/sources", 201, json=body)}

    async def send(
        self, ext_id: str, source: str = "shop", secret: str = GENERIC_SECRET, **data: Any
    ) -> httpx.Response:
        body = json.dumps({"id": ext_id, "type": "order.created", "data": data}).encode()
        ts = int(time.time())
        sig = signatures.sign_generic(secret, ts, body)
        return await self.http.post(
            f"/webhooks/{source}", content=body, headers={"x-timestamp": str(ts), "x-signature": sig}
        )

    async def stored(self, ext_id: str, source: str = "shop") -> str:
        """Send one webhook and return its delivery id."""
        r = await self.send(ext_id, source)
        assert r.status_code == 202, r.text
        return str((await self.call("GET", f"/events/{r.json()['id']}", 200))["deliveries"][0]["id"])

    async def delivery(self, delivery_id: str) -> dict[str, Any]:
        d: dict[str, Any] = await self.call("GET", f"/deliveries/{delivery_id}", 200)
        return d

    async def until(self, delivery_id: str, *status: str, wait_s: float = 10) -> dict[str, Any]:
        end = time.monotonic() + wait_s
        while time.monotonic() < end:
            d = await self.delivery(delivery_id)
            if d["status"] in status:
                return d
            await asyncio.sleep(0.03)
        raise AssertionError(f"never reached {status}: {d}")

    def worker(self, consumer: Any, name: str = "w1") -> Worker:
        return Worker(self.s, self.pool, self.redis, {"http": consumer, "triage": consumer}, name=name)

    def http_consumer(self) -> HttpConsumer:
        return HttpConsumer(Sender(Allow(self.s.egress_allow)), SecretBox(self.s.encryption_key))


@pytest_asyncio.fixture
async def env(settings: Settings, pool: db.Pool, redis: Redis) -> AsyncIterator[Env]:
    await auth.ensure_bootstrap_key(pool, ADMIN)
    e = Env(settings, pool, redis)
    yield e
    await e.http.aclose()


@pytest_asyncio.fixture
async def running() -> AsyncIterator[Callable[[Worker], None]]:
    """Runs workers in the background and stops them at the end of the test."""
    started: list[tuple[Worker, asyncio.Task[None]]] = []

    def go(w: Worker) -> None:
        started.append((w, asyncio.create_task(w.run())))

    yield go
    for w, _ in started:
        w.stop.set()
    await asyncio.gather(*(t for _, t in started))


@pytest_asyncio.fixture
async def receiver() -> AsyncIterator[Callable[[str], Awaitable[str]]]:
    """Starts the real test receiver on a real port; returns its base URL."""
    servers: list[tuple[uvicorn.Server, asyncio.Task[None]]] = []

    async def go(secret: str) -> str:
        sock = socket.create_server(("127.0.0.1", 0))
        srv = uvicorn.Server(uvicorn.Config(create_receiver(secret), log_level="error", lifespan="off"))
        servers.append((srv, asyncio.create_task(srv.serve(sockets=[sock]))))
        while not srv.started:  # noqa: ASYNC110 - uvicorn offers no event
            await asyncio.sleep(0.01)
        return f"http://localhost:{sock.getsockname()[1]}"

    yield go
    for srv, task in servers:
        srv.should_exit = True
        await task


async def execute(pool: db.Pool, sql: str, *params: Any) -> None:
    async with pool.connection() as c:
        await c.execute(sql, params)


__all__ = ["ADMIN", "Env", "Script", "deliveries", "execute"]

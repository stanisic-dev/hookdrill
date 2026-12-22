"""Real Postgres + Redis. Uses TEST_DATABASE_URL / TEST_REDIS_URL when set (CI service containers),
otherwise starts throwaway containers with testcontainers. Skips if neither is possible."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Iterator

import pytest
import pytest_asyncio
from redis.asyncio import Redis

from app import db
from app.config import Settings


@pytest.fixture(scope="session")
def urls() -> Iterator[tuple[str, str]]:
    pg, rd = os.environ.get("TEST_DATABASE_URL"), os.environ.get("TEST_REDIS_URL")
    if pg and rd:
        yield pg, rd
        return
    try:
        from testcontainers.postgres import PostgresContainer
        from testcontainers.redis import RedisContainer
    except ImportError:
        pytest.skip("testcontainers not installed")
    try:
        pgc = PostgresContainer("postgres:16-alpine", driver=None)
        rdc = RedisContainer("redis:7-alpine")
        pgc.start()
        rdc.start()
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"docker not available: {e}")
    try:
        rurl = f"redis://{rdc.get_container_host_ip()}:{rdc.get_exposed_port(6379)}/0"
        yield pgc.get_connection_url(), rurl
    finally:
        rdc.stop()
        pgc.stop()


@pytest.fixture
def settings(urls: tuple[str, str]) -> Settings:
    ns = uuid.uuid4().hex[:8]
    return Settings(
        database_url=urls[0],
        redis_url=urls[1],
        webhook_secrets="shop:test-secret",
        stream=f"t:{ns}:events",
        group=f"t:{ns}:g",
        dlq_stream=f"t:{ns}:dlq",
        retry_zset=f"t:{ns}:retry",
        worker_concurrency=8,
        max_attempts=4,
        backoff_base_s=0.05,
        backoff_cap_s=0.2,
        visibility_timeout_s=0.5,
        llm_timeout_s=2,
        mock_latency_ms=5,
    )


@pytest_asyncio.fixture
async def pool(settings: Settings) -> AsyncIterator[db.Pool]:
    p = await db.open_pool(settings.database_url, min_size=1, max_size=10)
    await db.migrate(p)
    async with p.connection() as c:
        await c.execute("TRUNCATE events")
    yield p
    await p.close()


@pytest_asyncio.fixture
async def redis(settings: Settings) -> AsyncIterator[Redis]:
    r = Redis.from_url(settings.redis_url)
    yield r
    await r.delete(settings.stream, settings.dlq_stream, settings.retry_zset)
    await r.aclose()

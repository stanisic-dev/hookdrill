"""Postgres: connection pool and migrations. Postgres is the source of truth; Redis only carries work."""

from __future__ import annotations

import asyncio
import hashlib
from importlib import resources
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool

from .config import get_settings
from .telemetry import log, setup_logging

Pool = AsyncConnectionPool[AsyncConnection[DictRow]]


async def open_pool(dsn: str, min_size: int = 2, max_size: int = 20, acquire_timeout_s: float = 30.0) -> Pool:
    pool: Pool = AsyncConnectionPool(
        dsn,
        min_size=min_size,
        max_size=max_size,
        open=False,
        timeout=acquire_timeout_s,
        connection_class=AsyncConnection[DictRow],
        kwargs={"row_factory": dict_row, "autocommit": True},
    )
    await pool.open(wait=True, timeout=30)
    return pool


def _files() -> list[Any]:
    found = resources.files("app").joinpath("migrations").iterdir()
    return sorted((f for f in found if f.name.endswith(".sql")), key=lambda f: f.name)


async def migrate(pool: Pool) -> list[str]:
    """Applies app/migrations/NNNN_*.sql in order, each exactly once, and returns the names it applied.

    Everything runs in one transaction: a broken migration changes nothing. The advisory lock makes
    replicas that start together wait for each other. An already applied file must never be edited
    (its checksum is stored); add a new file instead."""
    applied = []
    async with pool.connection() as c, c.transaction():
        await c.execute("SELECT pg_advisory_xact_lock(424242)")
        await c.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name text PRIMARY KEY, sha256 text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        cur = await c.execute("SELECT name, sha256 FROM schema_migrations")
        done = {r["name"]: r["sha256"] for r in await cur.fetchall()}
        for f in _files():
            sql = f.read_bytes()
            digest = hashlib.sha256(sql).hexdigest()
            if f.name in done:
                if done[f.name] != digest:
                    raise RuntimeError(f"migration {f.name} was edited after it was applied")
                continue
            await c.execute(sql)
            await c.execute("INSERT INTO schema_migrations (name, sha256) VALUES (%s, %s)", (f.name, digest))
            applied.append(f.name)
    return applied


async def prepare(pool: Pool, migrate_now: bool) -> None:
    """At the start of every process. Without `migrate_now` it only checks, and stops with a clear message instead of
    failing later with "column does not exist". Newer migrations than ours are fine: during a rolling update the old
    version runs on the new schema for a while, so a migration may add things but not remove what the old one uses."""
    if migrate_now:
        await migrate(pool)
        return
    async with pool.connection() as c:
        row = await (await c.execute("SELECT to_regclass('schema_migrations') IS NOT NULL AS there")).fetchone()
        done = set()
        if row and row["there"]:
            done = {r["name"] for r in await (await c.execute("SELECT name FROM schema_migrations")).fetchall()}
    if missing := [f.name for f in _files() if f.name not in done]:
        raise RuntimeError(
            f"the database schema is too old, run hookdrill-migrate first. Missing: {', '.join(missing)}"
        )


async def _migrate() -> None:
    s = get_settings()
    setup_logging(s.log_level)
    pool = await open_pool(s.database_url, min_size=1, max_size=1)
    try:
        log.info("migrate.done", applied=await migrate(pool))
    finally:
        await pool.close()


def main() -> None:
    asyncio.run(_migrate())

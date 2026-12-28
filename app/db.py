"""Postgres: connection pool and migrations. Postgres is the source of truth; Redis only carries work."""

from __future__ import annotations

import hashlib
from importlib import resources

from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool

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


async def migrate(pool: Pool) -> list[str]:
    """Applies app/migrations/NNNN_*.sql in order, each exactly once, and returns the names it applied.

    Everything runs in one transaction: a broken migration changes nothing. The advisory lock makes
    replicas that start together wait for each other. An already applied file must never be edited
    (its checksum is stored); add a new file instead."""
    files = sorted(
        (f for f in resources.files("app").joinpath("migrations").iterdir() if f.name.endswith(".sql")),
        key=lambda f: f.name,
    )
    applied = []
    async with pool.connection() as c, c.transaction():
        await c.execute("SELECT pg_advisory_xact_lock(424242)")
        await c.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name text PRIMARY KEY, sha256 text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        cur = await c.execute("SELECT name, sha256 FROM schema_migrations")
        done = {r["name"]: r["sha256"] for r in await cur.fetchall()}
        for f in files:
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

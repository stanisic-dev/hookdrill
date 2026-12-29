"""Real Postgres with pgvector: TEST_SUPPORT_DATABASE_URL (CI), or a throwaway container. The embedding model is
replaced by a small fake, so these tests need no download; how good the real one is, is measured in support/evals."""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import pytest
import pytest_asyncio
from psycopg import AsyncConnection

from app.db import Pool, open_pool
from app.llm import Reply
from support import kb


class FakeEmbedder(kb.Embedder):
    """Every word switches on one of 384 numbers. Texts that share words are close to each other."""

    def __init__(self) -> None:
        super().__init__("fake")
        self.embedded = 0

    def vector(self, text: str) -> list[float]:
        v = [0.0] * 384
        for word in re.findall(r"\w{4,}", text.lower()):
            v[int(hashlib.md5(word.encode()).hexdigest(), 16) % 384] = 1.0  # noqa: S324
        return v if any(v) else [1.0] * 384

    async def articles(self, texts: list[str]) -> list[list[float]]:
        self.embedded += len(texts)
        return [self.vector(t) for t in texts]

    async def question(self, text: str) -> list[float]:
        return self.vector(text)


class Script:
    """A model that says exactly what a test tells it. That is how a model is tested that was talked into something."""

    name = model = "script"

    def __init__(self, *steps: dict[str, Any] | str | Exception, usd: float = 0.0) -> None:
        self.steps, self.usd, self.prompts = list(steps), usd, list[str]()

    async def complete(self, system: str, user: str) -> Reply:
        self.prompts.append(user)
        step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]  # the last one is repeated
        if isinstance(step, Exception):
            raise step
        return Reply(step if isinstance(step, str) else json.dumps(step), "script", 100, 20, self.usd, 1.0)


@pytest.fixture(scope="session")
def server() -> Iterator[str]:
    if url := os.environ.get("TEST_SUPPORT_DATABASE_URL"):
        yield url
        return
    from testcontainers.postgres import PostgresContainer

    with PostgresContainer("pgvector/pgvector:pg16", driver=None) as p:
        yield p.get_connection_url()


@pytest_asyncio.fixture
async def dsn(server: str) -> AsyncIterator[str]:
    """An empty database for each test."""
    name = f"t_{uuid.uuid4().hex[:12]}"
    async with await AsyncConnection.connect(server, autocommit=True) as c:
        await c.execute(f"CREATE DATABASE {name}")  # type: ignore[arg-type]
        yield re.sub(r"/[^/]*$", f"/{name}", server)
        await c.execute(f"DROP DATABASE {name} WITH (FORCE)")  # type: ignore[arg-type]


@pytest_asyncio.fixture
async def pool(dsn: str) -> AsyncIterator[Pool]:
    p = await open_pool(dsn, 1, 5)
    yield p
    await p.close()


@pytest.fixture
def embedder() -> FakeEmbedder:
    return FakeEmbedder()


@pytest.fixture
def script() -> Callable[..., Script]:
    return Script

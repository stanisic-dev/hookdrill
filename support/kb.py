"""The knowledge base: help articles in Postgres, searched by meaning (pgvector). Search by words and a mix of both
exist for comparison: support/evals/retrieval.py measures all three, and the simplest one that was good enough won.

One article is one unit of search. They have 40 to 100 words; long documents would have to be cut into pieces, because
one vector for ten topics is close to none of them."""

from __future__ import annotations

import asyncio
import hashlib
import pathlib
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Literal

from app.db import Pool

HERE = pathlib.Path(__file__).parent
# Knows about 50 languages. An English-only model of the same size found nothing for German and Serbian questions.
EMBEDDING_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
TOP_K = 6  # articles given to the language model
Method = Literal["words", "meaning", "both"]


@dataclass(frozen=True)
class Article:
    id: str
    title: str
    body: str

    @property
    def sha256(self) -> str:
        return hashlib.sha256(f"{self.title}\n{self.body}".encode()).hexdigest()


def read_articles(path: pathlib.Path = HERE / "articles.md") -> list[Article]:
    found = re.findall(r"^## (\S+) (.+)\n((?:(?!## ).*\n?)*)", path.read_text(), re.M)
    return [Article(id_, title.strip(), body.strip()) for id_, title, body in found]


class Embedder:
    """Turns text into 384 numbers so that texts with a similar meaning are close to each other. The model runs here,
    on the CPU, without an account and without sending the text anywhere."""

    def __init__(self, model: str = EMBEDDING_MODEL) -> None:
        self.model = model

    @lru_cache(maxsize=1)  # noqa: B019 - one instance per process; loading takes about a second
    def _load(self) -> Any:
        from fastembed import TextEmbedding

        return TextEmbedding(self.model, threads=2)

    async def articles(self, texts: list[str]) -> list[list[float]]:
        return await asyncio.to_thread(lambda: [v.tolist() for v in self._load().embed(texts)])

    async def question(self, text: str) -> list[float]:
        vectors: list[list[float]] = await asyncio.to_thread(
            lambda: [v.tolist() for v in self._load().query_embed(text)]
        )
        return vectors[0]


def as_vector(v: list[float]) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"


async def sync(pool: Pool, embedder: Embedder, articles: list[Article]) -> dict[str, int]:
    """Makes the table equal to the given articles. Unchanged ones are not embedded again."""
    async with pool.connection() as c, c.transaction():
        await c.execute((HERE / "schema.sql").read_text())
        await c.execute("LOCK TABLE articles IN SHARE ROW EXCLUSIVE MODE")
        cur = await c.execute("SELECT id, sha256 FROM articles WHERE model=%s", (embedder.model,))
        have = {r["id"]: r["sha256"] for r in await cur.fetchall()}
        new = [a for a in articles if have.get(a.id) != a.sha256]
        vectors = await embedder.articles([f"{a.title}\n{a.body}" for a in new]) if new else []
        for a, v in zip(new, vectors, strict=True):
            await c.execute(
                """INSERT INTO articles (id, title, body, sha256, model, embedding) VALUES (%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (id) DO UPDATE SET title=EXCLUDED.title, body=EXCLUDED.body, sha256=EXCLUDED.sha256,
                       model=EXCLUDED.model, embedding=EXCLUDED.embedding""",
                (a.id, a.title, a.body, a.sha256, embedder.model, as_vector(v)),
            )
        gone = await c.execute("DELETE FROM articles WHERE id <> ALL(%s)", ([a.id for a in articles],))
    return {"embedded": len(new), "unchanged": len(articles) - len(new), "deleted": gone.rowcount}


async def version(pool: Pool) -> str:
    """Changes whenever an article is added, changed or deleted. Part of the cache key, so old answers are not found."""
    async with pool.connection() as c:
        cur = await c.execute("SELECT md5(string_agg(id || sha256 || model, ',' ORDER BY id)) AS v FROM articles")
        row = await cur.fetchone()
    return str(row["v"]) if row else ""


# Any of the words may match; articles with more and rarer places of them rank higher. (The usual plainto_tsquery
# demands every word, and a whole sentence then finds almost nothing.)
WORDS_SQL = """SELECT id, title, body, ts_rank_cd(words, q, 1) AS score
    FROM articles, (SELECT NULLIF(replace(plainto_tsquery('english', %(text)s)::text, '&', '|'), '')::tsquery AS q) _
    WHERE words @@ q ORDER BY score DESC, id LIMIT %(k)s"""
MEANING_SQL = """SELECT id, title, body, 1 - (embedding <=> %(vector)s::vector) AS score
    FROM articles WHERE model=%(model)s ORDER BY embedding <=> %(vector)s::vector, id LIMIT %(k)s"""


@dataclass(frozen=True)
class Hit:
    article: Article
    score: float


async def search(pool: Pool, embedder: Embedder, text: str, k: int = TOP_K, method: Method = "meaning") -> list[Hit]:
    async def run(sql: str, **params: Any) -> list[Hit]:
        async with pool.connection() as c:
            cur = await c.execute(sql, params)
            return [Hit(Article(r["id"], r["title"], r["body"]), float(r["score"])) for r in await cur.fetchall()]

    async def by_words(n: int) -> list[Hit]:
        return await run(WORDS_SQL, text=text, k=n)

    async def by_meaning(n: int) -> list[Hit]:
        vector = as_vector(await embedder.question(text))
        return await run(MEANING_SQL, vector=vector, model=embedder.model, k=n)

    if method == "words":
        return await by_words(k)
    if method == "meaning":
        return await by_meaning(k)
    return fuse(list(await asyncio.gather(by_words(20), by_meaning(20))), k)


def fuse(lists: list[list[Hit]], k: int) -> list[Hit]:
    """Reciprocal rank fusion. The scores of the two searches have different units and cannot be added, the places in
    the two lists can: an article gets 1/(60+place) from each."""
    points: dict[str, float] = {}
    articles: dict[str, Article] = {}
    for hits in lists:
        for place, h in enumerate(hits, 1):
            points[h.article.id] = points.get(h.article.id, 0) + 1 / (60 + place)
            articles[h.article.id] = h.article
    best = sorted(points, key=lambda i: (-points[i], i))[:k]
    return [Hit(articles[i], points[i]) for i in best]

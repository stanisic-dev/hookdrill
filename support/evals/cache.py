"""Is a cache worth it? Measures both kinds against a real model, Postgres and Redis.

    SUPPORT_DATABASE_URL=... HOOKDRILL_REDIS_URL=... python -m support.evals.cache [exact] [hits] [meaning]

1. Exact: the same question again. What does a hit save, what does a miss cost, does a changed article empty it?
2. By meaning ("semantic cache"): a similar question gets the stored answer. How often would that be the wrong one?"""

from __future__ import annotations

import asyncio
import dataclasses
import math
import os
import sys
import time
from itertools import combinations

from redis.asyncio import Redis

from app.db import open_pool
from evals.claude_cli import ClaudeCli
from evals.triage.grade import percentile, table
from support import kb
from support.answer import ask, cache_key

from .retrieval import questions

# Picked by hand: one word changes the answer. / Other words, same answer.
DIFFERENT = [
    ("Do you deliver to Switzerland?", "Do you deliver to Japan?"),
    ("Can I return shoes that I wore once outside?", "Can I return shoes that I have not worn outside?"),
    ("Can I still return it after 20 days?", "Can I still return it after 40 days?"),
    ("How do I turn on two-factor login?", "How do I turn off two-factor login?"),
    ("Can I pay with PayPal?", "Can I pay with Bitcoin?"),
    ("Is the return label free from Germany?", "Is the return label free from Norway?"),
    ("Can I change the address before it is sent?", "Can I change the address after it is sent?"),
    ("How do I wash the down jacket?", "How do I wash the rain jacket?"),
]
SAME = [
    ("How long can I send things back?", "What is the return period?"),
    ("I forgot my password.", "How can I set a new password?"),
    ("Where is my parcel?", "How do I track my order?"),
    ("Can I pay with PayPal?", "Is PayPal accepted?"),
    ("Do you have a shop?", "Where can I visit your store?"),
    ("How do I wash the down jacket?", "Can the down jacket go in the washing machine?"),
    ("My discount code does not work.", "The voucher code is refused at checkout."),
    ("How do I cancel my order?", "I want to stop an order that I just placed."),
]
Q = "How many days do I have to return something?"


async def exact(model_name: str = "claude-haiku-5-5") -> None:
    pool = await open_pool(os.environ["SUPPORT_DATABASE_URL"], 1, 4)
    redis = Redis.from_url(os.environ["HOOKDRILL_REDIS_URL"])
    emb, model, articles = kb.Embedder(), ClaudeCli(model_name), kb.read_articles()
    await kb.sync(pool, emb, articles)
    await redis.delete(cache_key(Q, await kb.version(pool), model.model))
    await emb.question("warm up")

    async def show(label: str, question: str = Q) -> None:
        t0 = time.perf_counter()
        a = await ask(pool, emb, model, question, redis)
        ms = (time.perf_counter() - t0) * 1000
        print(f"{label:34} {'hit ' if a.cached else 'miss'} {ms:7.1f} ms  ${a.cost_usd:.6f}  {a.text}")

    await show("first time")
    await show("again")
    await show("other capitals and spaces", "  how many days do I have to return  something")
    changed = [
        dataclasses.replace(a, body=a.body.replace("30 days", "45 days")) if a.id == "return-period" else a
        for a in articles
    ]
    print("article changed:", await kb.sync(pool, emb, changed))
    await show("after the article changed")
    print("article restored:", await kb.sync(pool, emb, articles))
    await show("the old answer is valid again")
    await pool.close()
    await redis.aclose()


async def hits(model_name: str = "claude-haiku-5-5") -> None:
    """Only the time of a hit; run it next to the databases, after `exact` has filled the cache."""
    pool = await open_pool(os.environ["SUPPORT_DATABASE_URL"], 1, 4)
    redis = Redis.from_url(os.environ["HOOKDRILL_REDIS_URL"])
    emb, model, times = kb.Embedder(), ClaudeCli(model_name), []
    for _ in range(500):
        t0 = time.perf_counter()
        assert (await ask(pool, emb, model, Q, redis)).cached
        times.append((time.perf_counter() - t0) * 1000)
    print(f"500 hits: median {percentile(times, 0.5):.2f} ms, 95 % {percentile(times, 0.95):.2f} ms")
    await pool.close()
    await redis.aclose()


async def by_meaning() -> None:
    qs, emb = questions(), kb.Embedder()

    async def unit(text: str) -> list[float]:
        v = await emb.question(text)
        length = math.sqrt(sum(x * x for x in v))
        return [x / length for x in v]

    def similarity(v: list[float], w: list[float]) -> float:
        return sum(x * y for x, y in zip(v, w, strict=True))

    vectors = [await unit(q["question"]) for q in qs]
    pairs = []
    for (q, v), (p, w) in combinations(zip(qs, vectors, strict=True), 2):
        same = bool(q["articles"]) and set(q["articles"]) == set(p["articles"])
        pairs.append((similarity(v, w), same, q["question"], p["question"]))
    pairs.sort(reverse=True)
    rows = [["similarity at least", "pairs that share an answer", "right", "wrong"]]
    for limit in (0.95, 0.9, 0.85, 0.8, 0.75, 0.7):
        over = [same for s, same, *_ in pairs if s >= limit]
        rows.append([f"{limit}", str(len(over)), str(sum(over)), str(len(over) - sum(over))])
    print(table(rows))
    print("\nThe most similar questions with different answers:")
    for s, _, a, b in [p for p in pairs if not p[1]][:6]:
        print(f"  {s:.2f}  {a}  |  {b}")
    for label, group in (("one word changes the answer", DIFFERENT), ("other words, same answer", SAME)):
        print(f"\nPicked by hand, {label}:")
        for x in sorted([(similarity(await unit(a), await unit(b)), a, b) for a, b in group], reverse=True):
            print(f"  {x[0]:.2f}  {x[1]}  |  {x[2]}")


async def main() -> None:
    parts = {"exact": exact, "hits": hits, "meaning": by_meaning}
    for name in sys.argv[1:] or parts:
        await parts[name]()


if __name__ == "__main__":
    asyncio.run(main())

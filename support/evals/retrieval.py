"""Does the search find the right article? Real Postgres, real embedding model, no language model.

    SUPPORT_DATABASE_URL=postgresql://... python -m support.evals.retrieval [--split dev] [--models a,b] [--check]

hit@k: in how many questions is a right article among the first k. MRR: average of 1/place of the first right one."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import sys
import time
from typing import Any

from app.db import open_pool
from support import kb

HERE = pathlib.Path(__file__).parent
# --check: the build fails below these values (test questions, all languages).
FLOOR = {"hit@6": 0.90, "mrr": 0.70}


def questions(split: str | None = None) -> list[dict[str, Any]]:
    rows = [json.loads(line) for line in (HERE / "questions.jsonl").read_text().splitlines()]
    return [r for r in rows if split in (None, r["split"])]


def scores(places: list[int | None]) -> dict[str, float]:
    n = len(places)
    out = {f"hit@{k}": sum(p is not None and p <= k for p in places) / n for k in (1, 3, 6)}
    return {**out, "mrr": sum(1 / p for p in places if p) / n}


async def places(pool: Any, emb: kb.Embedder, qs: list[dict[str, Any]], method: kb.Method) -> list[int | None]:
    out: list[int | None] = []
    for q in qs:
        ids = [h.article.id for h in await kb.search(pool, emb, q["question"], 20, method)]
        out.append(next((i for i, id_ in enumerate(ids, 1) if id_ in q["articles"]), None))
    return out


async def run(a: argparse.Namespace) -> None:
    pool = await open_pool(os.environ["SUPPORT_DATABASE_URL"], 1, 4)
    qs = [q for q in questions(a.split) if q["articles"]]
    foreign = [q["trait"] in ("german", "serbian") for q in qs]
    print(f"{len(qs)} questions ({a.split}), {len(kb.read_articles())} articles\n")
    print("| search | hit@1 | hit@3 | hit@6 | MRR | hit@6 English | hit@6 German, Serbian | time per search |")
    print("|---|---:|---:|---:|---:|---:|---:|---:|")
    results = {}
    try:
        for i, model in enumerate(a.models.split(",")):
            emb = kb.Embedder(model)
            await kb.sync(pool, emb, kb.read_articles())
            await emb.question("warm up")
            methods: tuple[kb.Method, ...] = ("words", "meaning", "both") if i == 0 else ("meaning", "both")
            for m in methods:
                t0 = time.perf_counter()
                ps = await places(pool, emb, qs, m)
                ms = (time.perf_counter() - t0) * 1000 / len(qs)
                s = results[model, m] = scores(ps)
                en = scores([p for p, f in zip(ps, foreign, strict=True) if not f])["hit@6"]
                other = scores([p for p, f in zip(ps, foreign, strict=True) if f])["hit@6"] if any(foreign) else 0
                name = m if m == "words" else f"{m} ({model.split('/')[-1]})"
                print(
                    f"| {name} | {s['hit@1']:.0%} | {s['hit@3']:.0%} | {s['hit@6']:.0%} | {s['mrr']:.2f} | {en:.0%} "
                    f"| {other:.0%} | {ms:.0f} ms |"
                )
                if a.misses:
                    for q, p in zip(qs, ps, strict=True):
                        if p is None or p > 6:
                            print(f"    {q['id']} {q['trait']}: {q['question']} (place {p})", file=sys.stderr)
    finally:
        await pool.close()
    if a.check:
        s = results[a.models.split(",")[0], "meaning"]
        if low := [f"{k} is {s[k]:.2f}, needs {v}" for k, v in FLOOR.items() if s[k] < v]:
            sys.exit("search got worse: " + "; ".join(low))


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--split", default="test", choices=["dev", "test"])
    p.add_argument("--models", default=kb.EMBEDDING_MODEL)
    p.add_argument("--misses", action="store_true")
    p.add_argument("--check", action="store_true")
    asyncio.run(run(p.parse_args()))


if __name__ == "__main__":
    main()

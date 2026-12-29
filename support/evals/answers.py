"""Are the answers right, with a real source, and does it say "I don't know" when it should?

SUPPORT_DATABASE_URL=... python -m support.evals.answers record     ask a real model, keep the raw answers
python -m support.evals.answers [--errors]                          grade them; no model, no database"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import os
from collections import Counter
from typing import Any

from app.db import open_pool
from app.llm import PermanentError, cost
from evals.claude_cli import ClaudeCli, patient
from evals.triage.grade import fingerprint, interval, percentile, table
from support import kb
from support.answer import PROMPT, Answer, check, user_prompt

from .retrieval import HERE, questions

PATH = HERE / "recordings/answers.jsonl"


async def record(model_name: str) -> None:
    pool = await open_pool(os.environ["SUPPORT_DATABASE_URL"], 1, 4)
    emb, model = kb.Embedder(), ClaudeCli(model_name)
    await kb.sync(pool, emb, kb.read_articles())

    async def one(q: dict[str, Any]) -> str:
        articles = [h.article for h in await kb.search(pool, emb, q["question"])]
        user = user_prompt(q["question"], articles)
        r = await patient(model, PROMPT, user)
        row = {"id": q["id"], "given": [a.id for a in articles], "request": fingerprint(PROMPT, user), "answer": r.text}
        return json.dumps(
            {**row, "in": r.input_tokens, "out": r.output_tokens, "ms": round(r.latency_ms)}, ensure_ascii=False
        )

    rows = await asyncio.gather(*(one(q) for q in questions()))
    await pool.close()
    head = {"model": model_name, "date": datetime.date.today().isoformat(), "route": "claude command line tool"}
    PATH.write_text("\n".join([json.dumps(head), *rows]) + "\n")
    print(f"{len(rows)} answers -> {PATH}")


def judge(q: dict[str, Any], a: Answer, given: list[str]) -> str:
    """The facts are short texts that a right answer has to contain. Crude, but it cannot be talked into anything."""
    if not q["articles"]:
        return "right" if a.text is None else "made up"
    if a.text is None:
        return "gave up" if set(q["articles"]) & set(given) else "gave up, article not found"
    if not set(q["articles"]) & set(a.articles):
        return "wrong source"
    return "right" if any(f in a.text.lower() for f in q["facts"]) else "fact missing"


def load() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    head, *rows = (json.loads(line) for line in PATH.read_text().splitlines())
    return head, rows


def graded() -> list[tuple[dict[str, Any], dict[str, Any], str]]:
    by_id = {q["id"]: q for q in questions()}
    out = []
    for r in load()[1]:
        q = by_id[r["id"]]
        try:
            verdict = judge(q, check(r["answer"], r["given"]), r["given"])
        except PermanentError:
            verdict = "schema"
        out.append((q, r, verdict))
    return out


def stale() -> list[str]:
    """Answers to questions that would be asked differently today."""
    articles = {a.id: a for a in kb.read_articles()}
    old = []
    for q, r, _ in graded():
        given = [articles[i] for i in r["given"] if i in articles]
        if fingerprint(PROMPT, user_prompt(q["question"], given)) != r["request"]:
            old.append(q["id"])
    return old + sorted({q["id"] for q in questions()} - {r["id"] for r in load()[1]})


def report() -> str:
    head, _ = load()
    rows = [["", "questions", "right", "95 % interval", "what went wrong"]]
    for name, split, known in (
        ("has an answer (test)", "test", True),
        ("has no answer (test)", "test", False),
        ("has an answer (dev)", "dev", True),
        ("has no answer (dev)", "dev", False),
    ):
        g = [v for q, _, v in graded() if q["split"] == split and bool(q["articles"]) == known]
        n = g.count("right")
        wrong = ", ".join(f"{k}: {c}" for k, c in Counter(v for v in g if v != "right").most_common()) or "-"
        rows.append([name, str(len(g)), f"{n / len(g):.0%} ({n})", interval(n, len(g)), wrong])
    used = [r for _, r, _ in graded()]
    usd = 1000 * sum(cost(head["model"], r["in"], r["out"]) for r in used) / len(used)
    ms = [r["ms"] for r in used]
    return (
        f"{table(rows)}\n\nCost ${usd:.2f} per 1,000 questions, answer time median {percentile(ms, 0.5) / 1000:.1f} s, "
        f"95 % {percentile(ms, 0.95) / 1000:.1f} s. Model {head['model']}, {head['date']}."
    )


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("action", nargs="?", choices=["record", "grade"], default="grade")
    p.add_argument("--model", default="claude-haiku-5-5")
    p.add_argument("--errors", action="store_true")
    p.add_argument("--split", choices=["dev", "test"], default="dev", help="whose errors to show")
    a = p.parse_args()
    if a.action == "record":
        asyncio.run(record(a.model))
    print(report())
    if a.errors:
        for q, r, v in graded():
            if v != "right" and q["split"] == a.split:
                print(f"\n{q['id']} [{v}] {q['question']}\n  expects {q['articles']} {q['facts']}, got {r['answer']}")


if __name__ == "__main__":
    main()

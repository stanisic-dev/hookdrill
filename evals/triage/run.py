"""Asks a real model about every ticket and records the raw answers.

    python -m evals.triage.run --out current            the prompt of the product, all tickets
    python -m evals.triage.run --out v1 --prompt evals/triage/prompts/v1.txt --split dev

Grading is a separate step (grade.py): recorded answers can be graded again and again, without a model, in CI."""

from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import pathlib

from app.llm import SYSTEM_PROMPT, user_prompt
from evals.claude_cli import ClaudeCli, patient

from .grade import HERE, Ticket, fingerprint, tickets


async def record(model: ClaudeCli, system: str, items: list[Ticket]) -> list[str]:
    async def one(t: Ticket) -> str:
        user = user_prompt(t["subject"], t["body"])
        r = await patient(model, system, user)
        row = {"id": t["id"], "request": fingerprint(system, user), "answer": r.text}
        return json.dumps(
            {**row, "in": r.input_tokens, "out": r.output_tokens, "ms": round(r.latency_ms)}, ensure_ascii=False
        )

    return await asyncio.gather(*(one(t) for t in items))


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--out", required=True)
    p.add_argument("--model", default="claude-haiku-5-5")
    p.add_argument("--prompt", help="a file; default: the prompt of the product")
    p.add_argument("--split", choices=["dev", "test"])
    p.add_argument("--parallel", type=int, default=6)
    a = p.parse_args()
    system = pathlib.Path(a.prompt).read_text().strip() if a.prompt else SYSTEM_PROMPT
    items = [t for t in tickets() if not a.split or t["split"] == a.split]
    rows = asyncio.run(record(ClaudeCli(a.model, a.parallel), system, items))
    head = {"model": a.model, "date": datetime.date.today().isoformat(), "route": "claude command line tool"}
    path = HERE / "recordings" / f"{a.out}.jsonl"
    path.write_text("\n".join([json.dumps(head), *rows]) + "\n")
    print(f"{len(rows)} answers -> {path}")


if __name__ == "__main__":
    main()

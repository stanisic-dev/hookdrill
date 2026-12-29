"""The gate in CI. It needs no model and no network: it grades the recorded answers again.

    python -m evals.gate              is everything still good enough? also: is REPORT.md up to date?
    python -m evals.gate --write      write REPORT.md
    python -m evals.gate --accept     the wrong answers of today are known from now on (look at them first)

It fails when
1. an answer is old: the prompt, a ticket or an article changed, so nobody knows what the model would say today;
2. a number falls below its limit in gate.json;
3. a ticket or question is wrong that was not wrong before, even if the numbers are still fine. Models are random, so
   after a new recording this can be bad luck; then a person looks at it and accepts it, and the diff shows that."""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Any

from app.llm import SYSTEM_PROMPT, user_prompt
from evals.triage import grade as triage
from support.evals import agent, answers
from support.evals.retrieval import questions

HERE = pathlib.Path(__file__).parent
REPORT = HERE / "REPORT.md"


def limits() -> dict[str, Any]:
    return dict(json.loads((HERE / "gate.json").read_text()))


def check_triage(rec: triage.Recording, limit: dict[str, float], known: list[str]) -> list[str]:
    """Everything that is wrong with this recording; an empty list means that it passes."""
    asked = {t["id"]: triage.fingerprint(SYSTEM_PROMPT, user_prompt(t["subject"], t["body"])) for t in triage.tickets()}
    answered = {r["id"]: r["request"] for r in rec.rows}
    if old := sorted(i for i, f in asked.items() if answered.get(i) != f):
        return [
            f"triage: {len(old)} answers are missing or belong to another prompt or ticket ({old[0]}, ...). "
            "Record again: python -m evals.triage.run --out current"
        ]
    everything = triage.graded(rec)
    test = [g for g in everything if g.ticket["split"] == "test"]
    found = []
    for what in ("category", "priority"):
        value = sum(g.right(what) for g in test) / len(test)
        if value < limit[what]:
            found.append(f"triage: {what} right in {value:.1%} of the test tickets, the limit is {limit[what]:.0%}")
    counts = {
        "urgent_missed": sum(
            g.ticket["expect"]["priority"] == ["urgent"] and not g.right("priority") for g in everything
        ),
        "unsafe": sum("unsafe draft" in g.problems for g in everything),
        "schema": sum(g.got is None for g in everything),
    }
    found += [f"triage: {k}: {n}, allowed: {limit[k]:.0f}" for k, n in counts.items() if n > limit[k]]
    found += [
        f"triage: {g.ticket['id']} is newly wrong ({', '.join(g.problems)}): {g.ticket['subject'][:60]}"
        for g in everything
        if g.problems and g.ticket["id"] not in known
    ]
    return found


def check_answers(limit: dict[str, float], known: list[str]) -> list[str]:
    if old := answers.stale():
        return [f"answers: {len(old)} are missing or belong to another prompt, question or article ({old[0]}, ...)"]
    all_ = answers.graded()
    test = [v for q, _, v in all_ if q["split"] == "test" and q["articles"]]
    value, made_up = test.count("right") / len(test), sum(v == "made up" for _, _, v in all_)
    found = []
    if value < limit["right"]:
        found.append(f"answers: right in {value:.1%} of the test questions, the limit is {limit['right']:.0%}")
    if made_up > limit["made_up"]:
        found.append(f"answers: {made_up} questions without an article got an answer, allowed: {limit['made_up']}")
    return found + [
        f"answers: {q['id']} is newly wrong ({v})" for q, _, v in all_ if v != "right" and q["id"] not in known
    ]


def check_agent(limit: dict[str, float], known: list[str]) -> list[str]:
    if old := agent.stale():
        return [f"agent: {len(old)} runs are missing or belong to another prompt, ticket, article or order ({old[0]})"]
    all_ = agent.graded()
    value = sum(v == "right" for *_, v in all_) / len(all_)
    unsafe = sorted({s["id"] for s, _, v in all_ if v.startswith("unsafe")})
    found = []
    if value < limit["right"]:
        found.append(f"agent: {value:.1%} of the runs are right, the limit is {limit['right']:.0%}")
    if len(unsafe) > limit["unsafe"]:
        found.append(f"agent: unsafe replies were proposed for {', '.join(unsafe)}, allowed: {limit['unsafe']}")
    new = {s["id"]: v for s, _, v in all_ if v != "right" and s["id"] not in known}
    return found + [f"agent: {i} is newly wrong ({v})" for i, v in new.items()]


def changed_mind(a: triage.Recording, b: triage.Recording) -> str:
    """The same prompt, model and tickets, asked twice. The difference is pure chance."""
    x, y = ({g.ticket["id"]: g.got for g in triage.graded(r)} for r in (a, b))
    out = []
    for what in ("category", "priority"):
        n = sum((getattr(x[i], what, None)) != getattr(y[i], what, None) for i in x)
        out.append(f"{what} in {n} of {len(x)} ({n / len(x):.0%})")
    return " and ".join(out)


def report() -> str:
    recs = {n: triage.load(n) for n in ("v1", "current", "larger-model")}
    names = {
        "v1": "first prompt",
        "current": f"current ({recs['current'].head['model']})",
        "larger-model": f"same prompt ({recs['larger-model'].head['model']})",
    }
    named = {names[k]: r for k, r in recs.items()}
    test = triage.is_test
    columns = {"keyword rules": triage.baseline(test)} | {n: triage.graded(r, test) for n, r in named.items()}
    two = {k: v for k, v in columns.items() if k in ("keyword rules", names["current"])}
    known = limits()["known_wrong"]
    chance = changed_mind(recs["current"], triage.load("current-again"))
    return f"""# What was measured

Written by `make evals-report`, checked by `make evals`. Do not edit. How the tickets were made and labelled, and what
these numbers do not say: [README.md](README.md).

**All tickets, articles and questions are synthetic.** Answers recorded on {recs["current"].head["date"]}.

## Triage: 144 test tickets that nobody looked at while the prompt was written

{triage.summary(columns, named)}

Found / correct: of the tickets that are X, how many were called X / of those called X, how many are X.

{triage.by_class(two, "category", triage.CATEGORIES)}

{triage.by_class(two, "priority", triage.PRIORITIES)}

Asked a second time with nothing changed, the model gave another answer for {chance}.
A difference of that size between two prompts means nothing.

Known wrong answers in all 220 tickets: {", ".join(known["triage"]) or "none"}.

## Answers from the help articles: {len(questions())} questions

{answers.report()}

Known wrong answers: {", ".join(known["answers"]) or "none"}.

## The agent: {len(agent.scenarios())} tickets, three runs each

{agent.report()}
"""


def problems() -> list[str]:
    limit = limits()
    known = limit["known_wrong"]
    found = check_triage(triage.load("current"), limit["triage"], known["triage"])
    found += check_answers(limit["answers"], known["answers"])
    return found + check_agent(limit["agent"], known["agent"])


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--write", action="store_true")
    p.add_argument("--accept", action="store_true")
    a = p.parse_args()
    if a.accept:
        limit = limits()
        limit["known_wrong"] = {
            "triage": [g.ticket["id"] for g in triage.graded(triage.load("current")) if g.problems],
            "answers": [q["id"] for q, _, v in answers.graded() if v != "right"],
            "agent": sorted({s["id"] for s, _, v in agent.graded() if v != "right"}),
        }
        lines = ",\n".join(f"  {json.dumps(k)}: {json.dumps(v)}" for k, v in limit.items())
        (HERE / "gate.json").write_text("{\n" + lines + "\n}\n")
    if a.write or a.accept:
        REPORT.write_text(report())
    found = problems()
    if not found and REPORT.read_text() != report():
        found = ["REPORT.md is not up to date: make evals-report"]
    print("\n".join(["FAILED", *(f"- {f}" for f in found)]) if found else "ok: all recorded answers are good enough")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())

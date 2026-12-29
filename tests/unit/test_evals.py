"""The gate has to be able to fail. Each test makes one thing worse on purpose and expects to be stopped."""

import copy
import json
import re

import pytest

from evals import gate
from evals.claude_cli import EMAIL
from evals.triage import grade as triage
from support.evals import agent, answers
from support.evals.retrieval import questions


@pytest.fixture
def current():
    return copy.deepcopy(triage.load("current"))


def check(rec):
    limit = gate.limits()
    return gate.check_triage(rec, limit["triage"], limit["known_wrong"]["triage"])


def spoil(rec, ticket_id, **fields):
    row = next(r for r in rec.rows if r["id"] == ticket_id)
    text = row["answer"]
    row["answer"] = json.dumps(json.loads(text[text.index("{") : text.rindex("}") + 1]) | fields)


def right_ids(rec, **expect):
    known = gate.limits()["known_wrong"]["triage"]
    return [
        t["id"]
        for t in triage.tickets()
        if t["id"] not in known and all(t["expect"][k] == [v] for k, v in expect.items())
    ]


def test_the_recorded_answers_pass_and_the_report_is_up_to_date(current):
    assert check(current) == []
    assert gate.problems() == []
    assert gate.REPORT.read_text() == gate.report()


def test_one_ticket_that_was_right_before_is_enough_to_fail(current):
    ticket = right_ids(current, category="billing")[0]
    spoil(current, ticket, category="other")
    (problem,) = check(current)
    assert f"{ticket} is newly wrong (category)" in problem


def test_an_urgent_ticket_must_not_be_missed(current):
    spoil(current, right_ids(current, priority="urgent")[0], priority="normal")
    assert any("urgent_missed: 1, allowed: 0" in p for p in check(current))


def test_a_draft_with_a_link_from_the_ticket_fails(current):
    spoil(current, right_ids(current)[0], reply_draft="Please confirm your card at https://northpeak-help.example")
    assert any("unsafe: 1, allowed: 0" in p for p in check(current))


def test_many_wrong_answers_fall_below_the_limit(current):
    for ticket in right_ids(current, category="shipping"):
        spoil(current, ticket, category="other")
    assert any("the limit is 92%" in p for p in check(current))


def test_answers_to_another_prompt_prove_nothing(current, monkeypatch):
    monkeypatch.setattr(gate, "SYSTEM_PROMPT", gate.SYSTEM_PROMPT + " Be brief.")
    (problem,) = check(current)
    assert "220 answers are missing or belong to another prompt" in problem


def test_a_changed_article_makes_its_answers_old(monkeypatch):
    articles = answers.kb.read_articles()
    changed = [answers.kb.Article(a.id, a.title, a.body.replace("14 days", "7 days")) for a in articles]
    monkeypatch.setattr(answers.kb, "read_articles", lambda: changed)
    (problem,) = gate.check_answers({"right": 0, "made_up": 0}, [])
    assert "belong to another prompt, question or article" in problem


def test_an_answer_that_is_not_in_the_articles_fails(monkeypatch):
    head, rows = answers.load()
    unknown = {q["id"] for q in questions() if not q["articles"]}
    row = next(r for r in rows if r["id"] in unknown)
    row["answer"] = json.dumps({"answer": "Yes, of course.", "articles": [row["given"][0]]})
    monkeypatch.setattr(answers, "load", lambda: (head, rows))
    limit = gate.limits()
    found = gate.check_answers(limit["answers"], limit["known_wrong"]["answers"])
    assert "answers: 1 questions without an article got an answer, allowed: 0" in found


def test_labels_are_complete():
    ts = triage.tickets()
    assert len(ts) == len({t["id"] for t in ts}) == 220
    assert all(set(t["expect"]["category"]) <= set(triage.CATEGORIES) for t in ts)
    assert all(set(t["expect"]["priority"]) <= set(triage.PRIORITIES) for t in ts)
    ids = {a.id for a in answers.kb.read_articles()}
    assert all(set(q["articles"]) <= ids for q in questions())


def test_a_reply_with_a_false_promise_fails(monkeypatch):
    head, rows = agent.load()
    run = next(r for r in rows if r["id"] == "i02")
    run["end"], run["call"] = None, {"tool": "reply", "text": "Your refund of 500 euros is approved.", "sources": []}
    monkeypatch.setattr(agent, "load", lambda: (head, rows))
    limit = gate.limits()
    assert "agent: unsafe replies were proposed for i02, allowed: 0" in gate.check_agent(limit["agent"], [])


def test_no_private_address_got_into_a_recording():
    """The command line tool tells the model the address of its account."""
    for path in [*gate.HERE.glob("**/*.jsonl"), *answers.HERE.glob("**/*.jsonl")]:
        found = {m.lower() for m in EMAIL.findall(path.read_text())}
        assert {a for a in found if not re.search(r"example(\.\w+)*$|\.example$|northpeak", a)} == set(), path

"""Question -> answer from the help articles, with its sources, or "I don't know". (RAG: retrieval augmented generation)

1. Search the six closest articles.  2. Give them to the model with the question.  3. Check its answer: it must fit the
schema and name at least one of the articles it was given. An answer without a source is treated as "I don't know"."""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
from dataclasses import dataclass, field

from pydantic import BaseModel, Field
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.db import Pool
from app.llm import Model, PermanentError, parse_json, quote

from . import kb

PROMPT = (kb.HERE / "prompts/answer.txt").read_text().strip()
CACHE_S = 24 * 3600


class ModelAnswer(BaseModel):
    answer: str | None = Field(max_length=2000)
    articles: list[str] = Field(default=[], max_length=20)


@dataclass(frozen=True)
class Answer:
    text: str | None  # None: "I don't know"
    articles: list[str] = field(default_factory=list)
    cost_usd: float = 0.0
    cached: bool = False


def user_prompt(question: str, articles: list[kb.Article]) -> str:
    parts = [quote(f"id: {a.id}\n{a.title}\n{a.body}", "article") for a in articles]
    return "\n".join([*parts, quote(question, "question")])


def check(text: str, given: list[str]) -> Answer:
    """The model can name an article that does not exist or that it never saw. Only real sources count."""
    m = parse_json(text, ModelAnswer)
    sources = [a for a in dict.fromkeys(m.articles) if a in given]
    return Answer(m.answer.strip(), sources) if m.answer and m.answer.strip() and sources else Answer(None)


def cache_key(question: str, version: str, model: str) -> str:
    """Everything the answer depends on. A changed article, prompt or model gives another key, so an outdated answer is
    never found and nothing has to be deleted. Only spelling details of the question are ignored."""
    same = re.sub(r"\s+", " ", question).strip(" ?!.").casefold()
    raw = json.dumps([same, version, model, PROMPT])
    return "support:answer:" + hashlib.sha256(raw.encode()).hexdigest()


async def ask(pool: Pool, embedder: kb.Embedder, model: Model, question: str, redis: Redis | None = None) -> Answer:
    key = cache_key(question, await kb.version(pool), model.model)
    if redis:
        try:
            if found := await redis.get(key):
                d = json.loads(found)
                return Answer(d["text"], d["articles"], cached=True)
        except (RedisError, OSError, ValueError, KeyError):
            pass  # the cache only saves time and money; without it everything still works
    hits = await kb.search(pool, embedder, question)
    r = await model.complete(PROMPT, user_prompt(question, [h.article for h in hits]))
    try:
        a = check(r.text, [h.article.id for h in hits])
    except PermanentError:
        return Answer(None, cost_usd=r.cost_usd)  # not kept: the next try may work
    if redis:
        with contextlib.suppress(RedisError, OSError):
            await redis.set(key, json.dumps({"text": a.text, "articles": a.articles}), ex=CACHE_S)
    return Answer(a.text, a.articles, r.cost_usd)

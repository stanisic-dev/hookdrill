"""Articles in the database, search, answers with sources, and the cache."""

import dataclasses
import os

import pytest
import pytest_asyncio
from redis.asyncio import Redis

from support import kb
from support.answer import ask, check

RETURNS = "return-period"


@pytest_asyncio.fixture
async def redis():
    url = os.environ.get("TEST_REDIS_URL")
    if url:
        r = Redis.from_url(url)
        yield r
        await r.aclose()
        return
    from testcontainers.redis import RedisContainer

    with RedisContainer("redis:7-alpine") as c:
        r = Redis.from_url(f"redis://{c.get_container_host_ip()}:{c.get_exposed_port(6379)}/0")
        yield r
        await r.aclose()


def edited(articles, id_, old, new):
    assert any(a.id == id_ and old in a.body for a in articles)
    return [dataclasses.replace(a, body=a.body.replace(old, new)) if a.id == id_ else a for a in articles]


async def test_only_changed_articles_are_embedded_again(pool, embedder):
    articles = kb.read_articles()
    assert await kb.sync(pool, embedder, articles) == {"embedded": 51, "unchanged": 0, "deleted": 0}
    first = await kb.version(pool)
    assert await kb.sync(pool, embedder, articles) == {"embedded": 0, "unchanged": 51, "deleted": 0}
    assert await kb.version(pool) == first
    changed = edited(articles, RETURNS, "30 days", "45 days")
    assert await kb.sync(pool, embedder, changed[:-1]) == {"embedded": 1, "unchanged": 49, "deleted": 1}
    assert await kb.version(pool) != first


@pytest.mark.parametrize("method", ["words", "meaning", "both"])
async def test_every_search_finds_the_article(pool, embedder, method):
    await kb.sync(pool, embedder, kb.read_articles())
    hits = await kb.search(pool, embedder, "wash waterproof jacket detergent softener", method=method)
    assert hits[0].article.id == "jacket-wash" and len(hits) <= kb.TOP_K


async def test_a_question_of_only_common_words_is_not_an_error(pool, embedder):
    await kb.sync(pool, embedder, kb.read_articles())
    assert await kb.search(pool, embedder, "is it the", method="words") == []


def test_both_lists_count_in_the_fused_order():
    a, b, c = (kb.Hit(kb.Article(x, x, x), 0.5) for x in "abc")
    assert [h.article.id for h in kb.fuse([[a, b], [b, c]], 3)] == ["b", "a", "c"]


def test_an_answer_needs_a_source_that_was_given():
    given = ["return-period", "return-how"]
    assert check('{"answer": "30 days", "articles": ["return-period", "made-up"]}', given).articles == ["return-period"]
    assert check('{"answer": "30 days", "articles": ["made-up"]}', given).text is None
    assert check('{"answer": "30 days", "articles": []}', given).text is None
    assert check('{"answer": null, "articles": []}', given).text is None


async def test_cache_hit_and_what_makes_it_a_miss(pool, embedder, redis, script):
    await redis.flushdb()
    articles = kb.read_articles()
    await kb.sync(pool, embedder, articles)
    model = script({"answer": "Within 30 days.", "articles": [RETURNS]}, usd=0.001)
    q = "How long can I return something after delivery?"

    async def cached(question=q):
        return (await ask(pool, embedder, model, question, redis)).cached

    assert not await cached()
    assert await cached() and await cached(q.upper().replace(" ", "  "))
    assert not await cached("How long can I return something after delivery in Norway?")
    await kb.sync(pool, embedder, edited(articles, RETURNS, "30 days", "45 days"))
    assert not await cached()  # the article changed
    model.model = "another"
    assert not await cached()


async def test_without_redis_there_is_still_an_answer(pool, embedder, script):
    await kb.sync(pool, embedder, kb.read_articles())
    model = script({"answer": "Within 30 days.", "articles": [RETURNS]})
    dead = Redis.from_url("redis://127.0.0.1:1", socket_connect_timeout=0.2)
    a = await ask(pool, embedder, model, "How long can I return something after delivery?", dead)
    assert a.text == "Within 30 days." and not a.cached


async def test_an_answer_that_is_not_json_is_not_kept(pool, embedder, redis, script):
    await redis.flushdb()
    await kb.sync(pool, embedder, kb.read_articles())
    model = script("sorry", {"answer": "Within 30 days.", "articles": [RETURNS]})
    q = "How long can I return something after delivery?"
    assert (await ask(pool, embedder, model, q, redis)).text is None
    assert (await ask(pool, embedder, model, q, redis)).text == "Within 30 days."

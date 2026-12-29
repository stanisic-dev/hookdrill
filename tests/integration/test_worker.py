"""The delivery state machine: retries, crashes, duplicate messages, lost messages."""

from __future__ import annotations

import asyncio

import pytest

from app import deliveries, queue
from app.consumers import Outcome

from .conftest import Env, Script, execute

pytestmark = pytest.mark.integration
BOOM = Outcome(False, "HTTP 500", status_code=500, response_body="oops")


async def test_retries_until_success_and_every_try_is_in_the_history(env: Env, running):
    await env.setup()
    did = await env.stored("e1")
    c = Script(BOOM, RuntimeError("bug in our code"))
    running(env.worker(c))
    d = await env.until(did, "delivered")
    assert d["attempts"] == 3 and len(c.jobs) == 3
    assert [(h["attempt"], h["outcome"], h["status_code"]) for h in d["history"]] == [
        (1, "failed", 500),
        (2, "failed", None),
        (3, "success", 200),
    ]
    assert d["history"][0]["response_body"] == "oops"
    assert d["history"][1]["error"] == "RuntimeError: bug in our code"
    assert all(h["duration_ms"] is not None and h["worker"] == "w1" for h in d["history"])
    assert d["last_error"] is None


async def test_an_outcome_that_cannot_be_stored_ends_dead_instead_of_going_round_forever(env: Env, running):
    await env.setup()
    did = await env.stored("e1")
    c = Script(Outcome(True, status_code=200, result={"text": "\x00"}))  # Postgres refuses NUL in JSON
    running(env.worker(c))
    d = await env.until(did, "dead")
    assert len(c.jobs) == 1 and "could not be stored" in d["last_error"] and "may have arrived" in d["last_error"]


async def test_attempts_used_up_ends_dead(env: Env, running):
    await env.setup(max_attempts=3)
    did = await env.stored("e1")
    running(env.worker(Script(*[BOOM] * 9)))
    d = await env.until(did, "dead")
    assert d["attempts"] == 3 and d["last_error"] == "HTTP 500" and d["last_status"] == 500
    entry = (await env.redis.xrange(env.s.dlq_stream))[0][1]
    assert queue.decode(entry)["delivery_id"] == did


async def test_pointless_retries_are_skipped(env: Env, running):
    await env.setup()
    did = await env.stored("e1")
    running(env.worker(Script(Outcome(False, "HTTP 410", retry=False, status_code=410))))
    assert (await env.until(did, "dead"))["attempts"] == 1


async def test_retry_after_moves_the_deadline(env: Env):
    await env.setup()
    s = env.s = env.s.model_copy(update={"backoff_cap_s": 60})
    did = await env.stored("e1")
    w = env.worker(Script(Outcome(False, "HTTP 503", retry_after_s=40, status_code=503)))
    await w.consume_once()
    await asyncio.gather(*w.tasks)
    status, due_in = await deliveries.why_not(env.pool, did)
    assert status == "retrying" and 35 < due_in <= 40
    assert await env.redis.zcard(s.retry_zset) == 1


async def test_duplicate_message_does_not_bypass_backoff(env: Env, running):
    """Regression: claim() used to accept any 'retrying' row, so a duplicate message started the retry at once."""
    await env.setup()
    did = await env.stored("e1")
    job = await deliveries.claim(env.pool, did, 30, "w0")
    assert job
    age = await deliveries.settle(env.pool, did, str(job["lease"]), "retrying", "failed", error="x", retry_in_s=30)
    assert age is not None
    assert await deliveries.claim(env.pool, did, 30, "w0") is None, "claimed 30 s before the retry was due"

    c = Script()
    running(env.worker(c))  # reads the original message, which is now an early duplicate
    await asyncio.sleep(0.4)
    assert c.jobs == []
    assert await env.redis.zcard(env.s.retry_zset) == 1  # put back on the schedule
    assert (await env.redis.xpending(env.s.stream, env.s.group))["pending"] == 0  # and the message is gone

    await execute(env.pool, "UPDATE deliveries SET next_attempt_at=now() WHERE id=%s", did)
    await queue.schedule_retry(env.redis, env.s.retry_zset, did, 0)
    assert (await env.until(did, "delivered"))["attempts"] == 2


async def test_same_message_three_times_is_one_call(env: Env, running):
    await env.setup()
    did = await env.stored("e1")
    await queue.enqueue(env.redis, env.s.stream, [did, did])
    c = Script()
    running(env.worker(c))
    await env.until(did, "delivered")
    await asyncio.sleep(0.3)
    assert len(c.jobs) == 1


async def test_garbage_message_is_dropped_and_does_not_hurt_its_neighbours(env: Env, running):
    """Regression: an id that is not a UUID made the query fail, so the message came back forever."""
    await env.setup()
    await env.redis.xadd(env.s.stream, {"delivery_id": "'; not a uuid"})
    await env.redis.xadd(env.s.stream, {"something": "else"})
    did = await env.stored("e1")
    running(env.worker(Script()))
    await env.until(did, "delivered")
    await asyncio.sleep(0.2)
    assert (await env.redis.xpending(env.s.stream, env.s.group))["pending"] == 0


async def test_overlapping_groups_of_claims_have_one_winner_each(env: Env):
    await env.setup()
    ids = await asyncio.gather(*(env.stored(f"e{i}") for i in range(40)))
    got = await asyncio.gather(
        *(deliveries.claim_many(env.pool, ids[i:] if i % 2 else ids[::-1], 30, f"w{i}") for i in range(8))
    )
    taken = [d for g in got for d in g]
    assert sorted(taken) == sorted(ids)


async def test_two_claims_at_the_same_moment_have_one_winner(env: Env):
    await env.setup()
    did = await env.stored("e1")
    got = await asyncio.gather(*(deliveries.claim(env.pool, did, 30, f"w{i}") for i in range(8)))
    assert sum(g is not None for g in got) == 1


async def test_worker_that_died_is_replaced_and_history_says_so(env: Env, running):
    await env.setup()
    did = await env.stored("e1")
    # "ghost" takes the message, claims the delivery, and disappears (kill -9).
    await env.redis.xreadgroup(env.s.group, "ghost", {env.s.stream: ">"}, count=1)
    assert await deliveries.claim(env.pool, did, env.s.lease_s, "ghost")
    assert await deliveries.claim(env.pool, did, env.s.lease_s, "w1") is None  # its lease still runs
    running(env.worker(Script()))
    d = await env.until(did, "delivered")
    assert [(h["worker"], h["outcome"]) for h in d["history"]] == [("ghost", "abandoned"), ("w1", "success")]
    assert "may have arrived" in d["history"][0]["error"]


async def test_slow_worker_cannot_overwrite_the_new_owner(env: Env):
    await env.setup()
    did = await env.stored("e1")
    a = await deliveries.claim(env.pool, did, 0.1, "slow")
    await asyncio.sleep(0.2)
    b = await deliveries.claim(env.pool, did, 30, "new")
    assert a and b
    for status, outcome in (("dead", "failed"), ("retrying", "failed"), ("delivered", "success")):
        late = await deliveries.settle(
            env.pool, did, str(a["lease"]), status, outcome, status_code=200, retry_in_s=1, duration_ms=200
        )
        assert late is None
    assert (await env.delivery(did))["status"] == "delivering"
    assert await deliveries.settle(env.pool, did, str(b["lease"]), "delivered", "success", status_code=201) is not None
    d = await env.delivery(did)
    # Both calls really happened, and the history shows it: this is what at-least-once looks like.
    assert [(h["worker"], h["outcome"], h["status_code"]) for h in d["history"]] == [
        ("slow", "late", 200),
        ("new", "success", 201),
    ]


async def test_message_of_a_busy_delivery_stays_pending(env: Env):
    await env.setup()
    did = await env.stored("e1")
    assert await deliveries.claim(env.pool, did, 30, "other")
    w = env.worker(Script())
    await w.consume_once()
    await asyncio.gather(*w.tasks)
    assert (await env.redis.xpending(env.s.stream, env.s.group))["pending"] == 1


async def test_delivery_that_keeps_killing_workers_ends_dead(env: Env, running):
    await env.setup(max_attempts=2)
    did = await env.stored("e1")
    for i in range(2):
        assert await deliveries.claim(env.pool, did, 0.0, f"victim-{i}")
        await asyncio.sleep(0.01)
    c = Script()
    running(env.worker(c))
    d = await env.until(did, "dead")
    assert c.jobs == [] and "without a recorded result" in d["last_error"]
    assert [h["outcome"] for h in d["history"]] == ["abandoned", "abandoned", "skipped"]


@pytest.mark.parametrize(
    "state",
    [
        "status='pending', updated_at=now() - interval '11 seconds'",
        "status='queued', updated_at=now() - interval '1 hour'",
        "status='retrying', next_attempt_at=now() - interval '2 minutes', updated_at=now() - interval '2 minutes'",
        "status='delivering', lease_until=now() - interval '1 hour', updated_at=now() - interval '1 hour'",
    ],
)
async def test_reconciler_finds_work_whose_message_is_gone(env: Env, running, state):
    await env.setup()
    did = await env.stored("e1")
    await env.redis.delete(env.s.stream, env.s.retry_zset)  # Redis lost everything
    await queue.ensure_group(env.redis, env.s.stream, env.s.group)
    await execute(env.pool, f"UPDATE deliveries SET {state} WHERE id=%s", did)
    w = env.worker(Script())
    assert await w.reconcile_once() == 1
    await env.redis.delete(f"{env.s.stream}:reconcile-lock")
    assert await w.reconcile_once() == 0  # not again right away
    running(w)
    await env.until(did, "delivered")


async def test_reconciler_leaves_healthy_work_alone(env: Env):
    await env.setup()
    did = await env.stored("e1")
    assert await env.worker(Script()).reconcile_once() == 0
    job = await deliveries.claim(env.pool, did, 30, "w")
    assert job
    await deliveries.settle(env.pool, did, str(job["lease"]), "retrying", "failed", retry_in_s=3600)
    await execute(env.pool, "UPDATE deliveries SET updated_at=now() - interval '50 minutes'")
    await env.redis.delete(f"{env.s.stream}:reconcile-lock")
    assert await env.worker(Script()).reconcile_once() == 0  # a long backoff is not lost work


async def test_worker_survives_redis_losing_its_data(env: Env, running):
    await env.setup()
    running(env.worker(Script()))
    await asyncio.sleep(0.2)
    await env.redis.delete(env.s.stream)  # stream and consumer group are gone
    did = await env.stored("e1")
    await env.until(did, "delivered")


async def test_shutdown_lets_running_deliveries_finish(env: Env):
    await env.setup()
    did = await env.stored("e1")
    w = env.worker(Script(0.3))
    task = asyncio.create_task(w.run())
    await env.until(did, "delivering")
    w.stop.set()
    await task
    assert (await env.delivery(did))["status"] == "delivered"


async def test_sixty_events_two_workers_random_failures(env: Env, running):
    await env.setup()
    ids = await asyncio.gather(*(env.stored(f"e{i}") for i in range(60)))
    a, b = Script(*[BOOM] * 10), Script(*[BOOM] * 10)
    running(env.worker(a, "a"))
    running(env.worker(b, "b"))
    for did in ids:
        await env.until(did, "delivered")
    assert await deliveries.status_counts(env.pool) == {"delivered": 60}
    assert len(a.jobs) + len(b.jobs) == 60 + (10 - len([s for s in a.steps])) + (10 - len(b.steps))


async def test_retention_keeps_an_event_that_is_being_replayed(env: Env):
    """The replay is accepted, but not committed yet, when the clean-up looks for old events."""
    await env.setup()
    old = await env.stored("old")
    await execute(env.pool, "UPDATE deliveries SET status='delivered' WHERE id=%s", [old])
    await execute(env.pool, "UPDATE events SET received_at=now() - interval '31 days'")
    async with env.pool.connection() as c, c.transaction():
        await c.execute("UPDATE deliveries SET status='pending', round=round+1 WHERE id=%s", [old])
        cleaning = asyncio.create_task(deliveries.purge(env.pool, 30))
        await asyncio.sleep(0.5)
        assert not cleaning.done()  # it waits for the replay
    assert await cleaning == 0
    assert (await deliveries.status_counts(env.pool)) == {"pending": 1}


async def test_retention_deletes_only_old_finished_events(env: Env):
    await env.setup()
    done, open_, fresh = [await env.stored(x) for x in ("done", "open", "fresh")]
    await execute(env.pool, "UPDATE deliveries SET status='delivered' WHERE id = ANY(%s::uuid[])", [done, fresh])
    await execute(
        env.pool,
        "UPDATE events SET received_at=now() - interval '31 days' FROM deliveries d "
        "WHERE d.event_id=events.id AND d.id = ANY(%s::uuid[])",
        [done, open_],
    )
    assert await deliveries.purge(env.pool, 30) == 1
    left = {d["id"] for d in (await env.call("GET", "/deliveries", 200))["items"]}
    assert left == {open_, fresh}

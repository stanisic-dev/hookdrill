from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import httpx
import pytest

from app import api, db, queue, signing
from app.api import BacklogCache
from app.llm import MockProvider, PermanentError, RetryableError
from app.models import Triage, TriageResult
from app.worker import Worker

pytestmark = pytest.mark.integration


def body(ext_id: str, text: str = "My package never arrived, tracking says delivered.") -> bytes:
    return json.dumps(
        {"id": ext_id, "type": "ticket.created", "data": {"subject": "Where is my order", "body": text}}
    ).encode()


def headers(b: bytes, secret: str = "test-secret") -> dict[str, str]:
    ts = int(time.time())
    return {"x-timestamp": str(ts), "x-signature": signing.sign(secret, ts, b), "content-type": "application/json"}


async def client(settings, pool, redis) -> httpx.AsyncClient:
    app = api.create_app(settings)
    app.state.pool, app.state.redis, app.state.backlog = pool, redis, BacklogCache()
    await queue.ensure_group(redis, settings.stream, settings.group)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def wait_status(pool, event_id: str, want: set[str], wait_s: float = 10) -> dict[str, Any]:
    end = time.monotonic() + wait_s
    while time.monotonic() < end:
        row = await db.get_event(pool, event_id)
        if row and row["status"] in want:
            return row
        await asyncio.sleep(0.05)
    raise AssertionError(f"event {event_id} never reached {want}: {await db.get_event(pool, event_id)}")


class Flaky:
    """Fails the first n calls with a retryable error, then succeeds."""

    name, model = "flaky", "mock"

    def __init__(self, n: int, exc: type[Exception] = RetryableError) -> None:
        self.n, self.calls, self.exc = n, 0, exc
        self.ok = MockProvider(latency_ms=0)

    async def triage(self, subject: str, body: str) -> TriageResult:
        self.calls += 1
        if self.calls <= self.n:
            raise self.exc("boom")
        return await self.ok.triage(subject, body)


async def run_worker(settings, pool, redis, provider) -> tuple[Worker, asyncio.Task[None]]:
    w = Worker(settings, pool, redis, provider, name="w1")
    return w, asyncio.create_task(w.run())


async def stop(w: Worker, t: asyncio.Task[None]) -> None:
    w.stop.set()
    await asyncio.wait_for(t, 10)


async def test_happy_path_and_idempotency(settings, pool, redis):
    async with await client(settings, pool, redis) as c:
        b = body("evt-1")
        r = await c.post("/webhooks/shop", content=b, headers=headers(b))
        assert r.status_code == 202, r.text
        eid = r.json()["id"]
        r2 = await c.post("/webhooks/shop", content=b, headers=headers(b))
        assert r2.status_code == 200 and r2.json()["duplicate"] is True and r2.json()["id"] == eid
        w, t = await run_worker(settings, pool, redis, MockProvider(latency_ms=0))
        row = await wait_status(pool, eid, {"done"})
        await stop(w, t)
        assert row["attempts"] == 1
        assert Triage.model_validate(row["result"]["triage"]).category.value == "shipping"
        got = (await c.get(f"/events/{eid}")).json()
        assert got["status"] == "done"
        assert (await db.status_counts(pool)) == {"done": 1}


async def test_rejections(settings, pool, redis):
    async with await client(settings, pool, redis) as c:
        b = body("evt-x")
        assert (await c.post("/webhooks/shop", content=b, headers=headers(b, "wrong"))).status_code == 401
        assert (await c.post("/webhooks/nope", content=b, headers=headers(b))).status_code == 404
        bad = b'{"id": "1"}'
        assert (await c.post("/webhooks/shop", content=bad, headers=headers(bad))).status_code == 422
        assert (await c.get("/events/not-a-uuid")).status_code == 404
    assert await db.status_counts(pool) == {}


async def test_transient_failures_retry_with_backoff(settings, pool, redis):
    async with await client(settings, pool, redis) as c:
        b = body("evt-retry")
        eid = (await c.post("/webhooks/shop", content=b, headers=headers(b))).json()["id"]
    prov = Flaky(2)
    w, t = await run_worker(settings, pool, redis, prov)
    row = await wait_status(pool, eid, {"done"})
    await stop(w, t)
    assert row["attempts"] == 3 and prov.calls == 3


async def test_permanent_error_goes_to_dlq(settings, pool, redis):
    async with await client(settings, pool, redis) as c:
        b = body("evt-perm")
        eid = (await c.post("/webhooks/shop", content=b, headers=headers(b))).json()["id"]
    w, t = await run_worker(settings, pool, redis, Flaky(99, PermanentError))
    row = await wait_status(pool, eid, {"dead"})
    await stop(w, t)
    assert row["attempts"] == 1 and "PermanentError" in row["last_error"]
    dl = await redis.xrange(settings.dlq_stream)
    assert queue.decode(dl[0][1])["event_id"] == eid


async def test_retries_exhausted_go_to_dlq(settings, pool, redis):
    async with await client(settings, pool, redis) as c:
        b = body("evt-exh")
        eid = (await c.post("/webhooks/shop", content=b, headers=headers(b))).json()["id"]
    w, t = await run_worker(settings, pool, redis, Flaky(99))
    row = await wait_status(pool, eid, {"dead"})
    await stop(w, t)
    assert row["attempts"] == settings.max_attempts
    assert await redis.xlen(settings.dlq_stream) == 1


async def test_backpressure_503(settings, pool, redis):
    s = settings.model_copy(update={"max_backlog": 2})
    async with await client(s, pool, redis) as c:
        codes = []
        for i in range(3):
            b = body(f"evt-bp-{i}")
            codes.append((await c.post("/webhooks/shop", content=b, headers=headers(b))).status_code)
            await asyncio.sleep(0.25)  # let the 200 ms backlog cache refresh
    assert codes == [202, 202, 503]


async def test_dead_consumer_message_is_reclaimed(settings, pool, redis):
    async with await client(settings, pool, redis) as c:
        b = body("evt-ghost")
        eid = (await c.post("/webhooks/shop", content=b, headers=headers(b))).json()["id"]
    # A consumer takes the message and dies without acking.
    got = await redis.xreadgroup(settings.group, "ghost", {settings.stream: ">"}, count=1)
    assert got
    await asyncio.sleep(settings.visibility_timeout_s + 0.1)
    w, t = await run_worker(settings, pool, redis, MockProvider(latency_ms=0))
    row = await wait_status(pool, eid, {"done"})
    await stop(w, t)
    assert row["attempts"] == 1


async def test_crash_mid_processing_is_recovered(settings, pool, redis):
    async with await client(settings, pool, redis) as c:
        b = body("evt-crash")
        eid = (await c.post("/webhooks/shop", content=b, headers=headers(b))).json()["id"]
    await redis.xreadgroup(settings.group, "ghost", {settings.stream: ">"}, count=1)
    assert await db.claim(pool, eid, settings.visibility_timeout_s)  # ghost owned it, then crashed
    assert await db.claim(pool, eid, settings.visibility_timeout_s) is None  # nobody else may take it yet
    await asyncio.sleep(settings.visibility_timeout_s + 0.1)
    w, t = await run_worker(settings, pool, redis, MockProvider(latency_ms=0))
    row = await wait_status(pool, eid, {"done"})
    await stop(w, t)
    assert row["attempts"] == 2


async def test_duplicate_stream_delivery_processed_once(settings, pool, redis):
    eid, created, _ = await db.insert_event(
        pool, "shop", "evt-dup", "ticket.created", json.loads(body("evt-dup")), None
    )
    assert created
    for _ in range(3):
        await queue.enqueue(redis, settings.stream, eid)
    prov = Flaky(0)
    w, t = await run_worker(settings, pool, redis, prov)
    await wait_status(pool, eid, {"done"})
    await asyncio.sleep(0.3)
    await stop(w, t)
    assert prov.calls == 1


async def test_reconciler_enqueues_stored_but_unqueued_events(settings, pool, redis):
    await queue.ensure_group(redis, settings.stream, settings.group)
    eid, _, _ = await db.insert_event(
        pool, "shop", "evt-orphan", "ticket.created", json.loads(body("evt-orphan")), None
    )
    async with pool.connection() as c:
        await c.execute("UPDATE events SET received_at = now() - interval '1 minute' WHERE id=%s", (eid,))
    await redis.delete("triage:reconcile-lock")
    w = Worker(settings, pool, redis, MockProvider(latency_ms=0), name="w1")
    assert await w.reconcile_once() == 1
    t = asyncio.create_task(w.run())
    await wait_status(pool, eid, {"done"})
    await stop(w, t)


async def test_many_events_concurrently(settings, pool, redis):
    async with await client(settings, pool, redis) as c:
        ids = []
        for i in range(60):
            b = body(f"evt-many-{i}")
            ids.append((await c.post("/webhooks/shop", content=b, headers=headers(b))).json()["id"])
    w1 = Worker(settings, pool, redis, MockProvider(latency_ms=5, fail_rate=0.2, seed=3), name="a")
    w2 = Worker(settings, pool, redis, MockProvider(latency_ms=5, fail_rate=0.2, seed=4), name="b")
    t1, t2 = asyncio.create_task(w1.run()), asyncio.create_task(w2.run())
    for eid in ids:
        await wait_status(pool, eid, {"done", "dead"}, wait_s=20)
    await stop(w1, t1)
    await stop(w2, t2)
    counts = await db.status_counts(pool)
    assert sum(counts.values()) == 60 and counts.get("done", 0) >= 55


async def _stored(pool, redis, settings, ext_id: str) -> str:
    await queue.ensure_group(redis, settings.stream, settings.group)
    eid, created, _ = await db.insert_event(pool, "shop", ext_id, "ticket.created", json.loads(body(ext_id)), None)
    assert created
    return eid


async def test_lost_claim_cannot_overwrite_new_owner(settings, pool, redis):
    # Worker A claims, stalls past the visibility timeout, B takes over. A's late writes must fail.
    eid = await _stored(pool, redis, settings, "evt-fence")
    a = await db.claim(pool, eid, settings.visibility_timeout_s)
    await asyncio.sleep(settings.visibility_timeout_s + 0.1)
    b = await db.claim(pool, eid, settings.visibility_timeout_s)
    assert a and b and a["lease"] != b["lease"]
    assert await db.mark_dead(pool, eid, str(a["lease"]), "late") is False
    assert await db.mark_retrying(pool, eid, str(a["lease"]), "late", 1.0) is False
    assert await db.finish(pool, eid, str(a["lease"]), {"x": 1}) is None
    assert await db.finish(pool, eid, str(b["lease"]), {"x": 2}) is not None
    assert (await db.get_event(pool, eid))["result"] == {"x": 2}


async def test_message_of_event_owned_by_other_worker_stays_pending(settings, pool, redis):
    # A second delivery while the owner is still working must not be acked: if the owner dies,
    # that pending message is what brings the event back.
    eid = await _stored(pool, redis, settings, "evt-busy")
    await queue.enqueue(redis, settings.stream, eid)
    resp = await redis.xreadgroup(settings.group, "other", {settings.stream: ">"}, count=1)
    msg_id = resp[0][1][0][0].decode()
    assert await db.claim(pool, eid, 30)  # owned by someone else, fresh
    w = Worker(settings, pool, redis, MockProvider(latency_ms=0), name="w1")
    await w.handle(msg_id, {"event_id": eid})
    pending = await redis.xpending(settings.stream, settings.group)
    assert pending["pending"] == 1


async def test_unexpected_error_counts_as_attempt_and_ends_in_dlq(settings, pool, redis):
    eid = await _stored(pool, redis, settings, "evt-poison")
    await queue.enqueue(redis, settings.stream, eid)
    prov = Flaky(100, exc=ValueError)  # not a RetryableError: an unexpected bug in the provider
    w, t = await run_worker(settings, pool, redis, prov)
    row = await wait_status(pool, eid, {"dead"})
    await stop(w, t)
    assert row["attempts"] == settings.max_attempts
    assert prov.calls == settings.max_attempts
    assert await redis.xlen(settings.dlq_stream) == 1


async def test_reconciler_recovers_queued_event_whose_message_was_lost(settings, pool, redis):
    eid = await _stored(pool, redis, settings, "evt-lost")
    await db.mark_queued(pool, eid)  # but the stream entry is gone (e.g. Redis lost its last second)
    async with pool.connection() as c:
        await c.execute("UPDATE events SET updated_at = now() - interval '1 hour' WHERE id=%s", (eid,))
    await redis.delete("triage:reconcile-lock")
    w = Worker(settings, pool, redis, MockProvider(latency_ms=0), name="w1")
    assert await w.reconcile_once() == 1
    await redis.delete("triage:reconcile-lock")
    assert await w.reconcile_once() == 0  # touched: not re-enqueued again right away
    t = asyncio.create_task(w.run())
    await wait_status(pool, eid, {"done"})
    await stop(w, t)


async def test_retry_keeps_trace_context(settings, pool, redis):
    tp = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"
    await queue.schedule_retry(redis, settings.retry_zset, "e1", 0, tp)
    assert await queue.move_due(redis, settings.retry_zset, settings.stream) == 1
    entries = await redis.xrange(settings.stream)
    fields = queue.decode(entries[-1][1])
    assert fields["event_id"] == "e1" and fields["traceparent"] == tp


async def test_duplicate_message_does_not_bypass_backoff(settings, pool, redis):
    """Regression: claim() used to accept any 'retrying' event, so a duplicate message made the retry
    start at once instead of at its scheduled time (backoff skipped, attempts burned)."""
    s = settings.model_copy(update={"backoff_base_s": 30.0, "backoff_cap_s": 30.0})
    eid = await _stored(pool, redis, s, "evt-early")
    claimed = await db.claim(pool, eid, s.visibility_timeout_s)
    assert claimed
    assert await db.mark_retrying(pool, eid, str(claimed["lease"]), "429", 30.0)
    assert await db.claim(pool, eid, s.visibility_timeout_s) is None, "claimed 30 s before the retry was due"

    # The worker drops the early duplicate and makes sure the retry is still scheduled.
    await queue.enqueue(redis, s.stream, eid)
    prov = Flaky(0)
    w, t = await run_worker(s, pool, redis, prov)
    await asyncio.sleep(0.5)
    await stop(w, t)
    assert prov.calls == 0
    assert await redis.zcard(s.retry_zset) == 1
    assert (await redis.xpending(s.stream, s.group))["pending"] == 0

    # Once the persisted deadline has passed, the same event is claimable.
    async with pool.connection() as c:
        await c.execute("UPDATE events SET next_attempt_at = now() - interval '1 second' WHERE id=%s", (eid,))
    assert await db.claim(pool, eid, s.visibility_timeout_s)

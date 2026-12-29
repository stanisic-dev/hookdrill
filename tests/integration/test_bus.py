"""Outbox, relay and consumers. Most tests use a stand-in for the bus, to place a crash exactly where it hurts; the last
ones use a real Redpanda (TEST_KAFKA, or a container)."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from app import bus, db, relay
from app.bus_consumers import PROJECTIONS, Reader, Received, replay
from app.config import Settings
from app.consumers import Outcome

from .conftest import Env, Script, execute


class FakeBus:
    """Keeps what was sent. `fail` = the bus takes the message, but the confirmation never arrives."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.fail = False

    async def send(self, topic: str, value: bytes, key: bytes) -> asyncio.Future[Any]:
        self.sent.append((key.decode(), json.loads(value)))
        f: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        f.set_exception(ConnectionError("no answer")) if self.fail else f.set_result(None)
        return f


async def rows(pool: db.Pool, sql: str) -> list[dict[str, Any]]:
    async with pool.connection() as c:
        return list(await (await c.execute(sql)).fetchall())


async def finish(env: Env, n: int = 1, *steps: Any, **data: Any) -> list[str]:
    """n webhooks, all delivered (or whatever the script says), with the bus switched on."""
    env.s.bus_brokers = "somewhere:9092"
    ids = [await env.stored(f"w{uuid.uuid4().hex[:8]}") for _ in range(n)]
    w = env.worker(Script(*steps))
    while len(await rows(env.pool, "SELECT 1 FROM deliveries WHERE status IN ('delivered', 'dead')")) < n:
        await w.consume_once(block_ms=20)
        await asyncio.sleep(0.01)
    if w.tasks:
        await asyncio.wait(w.tasks)
    return ids


def received(sent: list[tuple[str, dict[str, Any]]]) -> list[Received]:
    return [
        Received(**bus.Finished.model_validate(v).model_dump(), partition=0, offset=i) for i, (_, v) in enumerate(sent)
    ]


async def test_a_finished_delivery_and_its_event_are_written_together(env: Env) -> None:
    await env.setup()
    ids = await finish(env, 1)
    (event,) = await rows(env.pool, "SELECT * FROM outbox")
    p = event["payload"]
    assert (p["delivery_id"], p["status"], p["source"], p["destination"]) == (ids[0], "delivered", "shop", "shop-app")
    assert bus.Finished.model_validate({"id": event["id"], **p}).finished_at.tzinfo


async def test_nothing_is_written_while_the_bus_is_off_or_the_delivery_goes_on(env: Env) -> None:
    await env.setup()
    did = await env.stored("off")
    await env.worker(Script()).consume_once()
    await env.until(did, "delivered")
    env.s.bus_brokers = "somewhere:9092"
    did = await env.stored("retry")
    await env.worker(Script(Outcome(False, "HTTP 500", status_code=500))).consume_once()
    await env.until(did, "retrying")
    assert await rows(env.pool, "SELECT 1 FROM outbox") == []


async def test_a_worker_that_lost_its_lease_writes_no_event(env: Env) -> None:
    await env.setup()
    env.s.bus_brokers = "somewhere:9092"
    did = await env.stored("late")
    slow = env.worker(Script(1.0), "slow")
    await slow.consume_once()
    await asyncio.sleep(0.7)  # the lease (0.6 s) is over
    fast = env.worker(Script(), "fast")
    assert await fast.reclaim_once() == 1
    await env.until(did, "delivered")
    await asyncio.wait(slow.tasks)
    assert len(await rows(env.pool, "SELECT 1 FROM outbox")) == 1


async def test_relay_sends_in_order_and_empties_the_outbox(env: Env) -> None:
    await env.setup()
    await finish(env, 5)
    wrote = [r["payload"]["webhook_id"] for r in await rows(env.pool, "SELECT payload FROM outbox ORDER BY seq")]
    b = FakeBus()
    assert [await relay.relay_once(env.pool, b, "t", 3) for _ in range(3)] == [3, 2, 0]
    assert [v["webhook_id"] for _, v in b.sent] == wrote
    assert all(k == v["conversation"] for k, v in b.sent)


async def test_without_a_confirmation_the_event_stays_and_consumers_ignore_the_copy(env: Env) -> None:
    await env.setup()
    await finish(env, 2)
    b = FakeBus()
    b.fail = True
    with pytest.raises(ConnectionError):
        await relay.relay_once(env.pool, b, "t", 10)
    assert len(await rows(env.pool, "SELECT 1 FROM outbox")) == 2
    b.fail = False
    assert await relay.relay_once(env.pool, b, "t", 10) == 2
    assert len(b.sent) == 4  # both are on the bus twice
    for p in PROJECTIONS.values():
        await Reader(env.s, env.pool, p).store(received(b.sent))  # the copies in one group
        await Reader(env.s, env.pool, p).store(received(b.sent))  # and again
    assert len(await rows(env.pool, "SELECT 1 FROM audit_log")) == 2
    (sums,) = await rows(
        env.pool, "SELECT sum(delivered)::int AS ok, sum(attempts)::int AS tries FROM analytics_minutes"
    )
    assert sums == {"ok": 2, "tries": 2}


async def test_a_second_relay_waits(env: Env) -> None:
    async with env.pool.connection() as c, c.transaction():
        await c.execute("SELECT pg_advisory_xact_lock(%s)", (relay.LOCK,))
        assert await relay.relay_once(env.pool, FakeBus(), "t", 10) == relay.BUSY
    assert await relay.relay_once(env.pool, FakeBus(), "t", 10) == 0


async def test_a_consumer_waits_for_postgres_instead_of_skipping(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    await env.setup()
    await finish(env, 1)
    b = FakeBus()
    await relay.relay_once(env.pool, b, "t", 10)
    reader, real, calls = Reader(env.s, env.pool, PROJECTIONS["audit"]), Reader.store, []

    async def flaky(self: Reader, events: Any) -> None:
        calls.append(1)
        if len(calls) < 3:
            raise ConnectionError("Postgres is away")
        await real(self, events)

    monkeypatch.setattr(Reader, "store", flaky)
    assert await reader.handle(received(b.sent))
    assert len(calls) == 3
    assert len(await rows(env.pool, "SELECT 1 FROM audit_log")) == 1


async def test_reports(env: Env) -> None:
    await env.setup()
    ids = await finish(env, 3, Outcome(False, "gone", status_code=410, retry=False))
    b = FakeBus()
    await relay.relay_once(env.pool, b, "t", 10)
    for p in PROJECTIONS.values():
        await Reader(env.s, env.pool, p).store(received(b.sent))
    report = await env.call("GET", "/analytics", 200)
    assert (
        report["bus"]
        and sum(i["delivered"] for i in report["items"]) == 2
        and sum(i["dead"] for i in report["items"]) == 1
    )
    page = await env.call("GET", "/audit?limit=2", 200)
    rest = await env.call("GET", f"/audit?limit=2&cursor={page['next_cursor']}", 200)
    assert {i["delivery_id"] for i in page["items"] + rest["items"]} == set(ids) and rest["next_cursor"] is None
    (one,) = (await env.call("GET", f"/audit?delivery_id={ids[0]}", 200))["items"]
    assert (await env.call("GET", f"/audit?webhook_id={one['webhook_id']}", 200))["items"] == [one]


async def test_a_process_that_may_not_migrate_stops_when_the_schema_is_old(pool: db.Pool) -> None:
    await db.prepare(pool, False)  # up to date
    (last,) = await rows(pool, "SELECT * FROM schema_migrations ORDER BY name DESC LIMIT 1")
    await execute(pool, "DELETE FROM schema_migrations WHERE name=%s", last["name"])
    try:
        with pytest.raises(RuntimeError, match=f"hookdrill-migrate first. Missing: {last['name']}"):
            await db.prepare(pool, False)
    finally:
        await execute(
            pool, "INSERT INTO schema_migrations (name, sha256) VALUES (%s, %s)", last["name"], last["sha256"]
        )


# ------------------------------------------------------------------ with a real bus
@pytest.fixture(scope="session")
def brokers() -> Iterator[str]:
    if found := os.environ.get("TEST_KAFKA"):
        yield found
        return
    from testcontainers.kafka import RedpandaContainer

    with RedpandaContainer("redpandadata/redpanda:v26.2.2") as r:
        yield r.get_bootstrap_server()


@pytest.fixture
def real(env: Env, brokers: str) -> Settings:
    env.s.bus_brokers, env.s.bus_topic, env.s.bus_partitions = brokers, f"t-{uuid.uuid4().hex[:8]}", 3
    return env.s


async def wait_for(pool: db.Pool, sql: str, n: int, wait_s: float = 40) -> None:
    async with asyncio.timeout(wait_s):
        while (await rows(pool, sql))[0]["n"] != n:  # noqa: ASYNC110 - another process changes it
            await asyncio.sleep(0.1)


async def test_through_a_real_bus_and_again_from_the_beginning(env: Env, real: Settings) -> None:
    await env.setup()
    for i in range(30):
        await execute(
            env.pool,
            "INSERT INTO outbox (key, payload) VALUES (%s, %s)",
            f"c{i % 5}",
            json.dumps({k: v for k, v in EVENT.items() if k != "id"} | {"conversation": f"c{i % 5}", "attempts": i}),
        )
    r = relay.Relay(real, env.pool)
    sending = asyncio.create_task(r.run())
    audit = "SELECT count(*)::int AS n FROM audit_log"
    counted = "SELECT COALESCE(sum(delivered), 0)::int AS n FROM analytics_minutes"

    async def read_until(check: Any) -> None:
        readers = [Reader(real, env.pool, p) for p in PROJECTIONS.values()]
        tasks = [asyncio.create_task(x.run()) for x in readers]
        try:
            await check()
        finally:
            for x in readers:
                x.stop.set()
            await asyncio.gather(*tasks)

    async def everything() -> None:
        await wait_for(env.pool, audit, 30)
        await wait_for(env.pool, counted, 30)
        with pytest.raises(Exception, match=r"(?i)commit|member"):  # not while the group is at work
            await replay(real, env.pool, PROJECTIONS["audit"], rebuild=False)

    await read_until(everything)
    # Within one conversation the order on the bus is the order of writing.
    order = await rows(env.pool, 'SELECT conversation, attempts, partition FROM audit_log ORDER BY partition, "offset"')
    for c in {o["conversation"] for o in order}:
        mine = [o for o in order if o["conversation"] == c]
        assert len({o["partition"] for o in mine}) == 1
        assert [o["attempts"] for o in mine] == sorted(o["attempts"] for o in mine)

    for p in PROJECTIONS.values():
        assert await replay(real, env.pool, p, rebuild=p.name == "analytics") == 30
    assert (await rows(env.pool, counted))[0]["n"] == 0
    await read_until(lambda: wait_for(env.pool, counted, 30))
    assert (await rows(env.pool, audit))[0]["n"] == 30
    r.stop.set()
    await sending


EVENT = {
    "v": 1,
    "id": "",
    "delivery_id": "0a1c0e0e-3f7b-4a53-9a50-1d2f3a4b5c6d",
    "source": "shop",
    "destination": "app",
    "webhook_id": "w1",
    "webhook_type": "ticket.reply",
    "status": "delivered",
    "round": 1,
    "attempts": 1,
    "received_at": "2026-12-29T10:00:00+00:00",
    "finished_at": "2026-12-29T10:00:01+00:00",
}

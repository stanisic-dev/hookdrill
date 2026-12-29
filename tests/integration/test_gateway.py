"""End to end over real sockets: a signed webhook comes in, a real HTTP receiver gets it."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time

import httpx
import pytest
from redis.asyncio import Redis

from app import deliveries, ingest, signatures
from app.consumers import TriageConsumer
from app.llm import MockProvider
from app.models import Triage
from app.receiver import create_receiver

from .conftest import GENERIC_SECRET, Env, Script

pytestmark = pytest.mark.integration


async def test_webhook_reaches_the_receiver_after_retries_and_replay_is_recognised(env: Env, running, receiver):
    created = await env.setup(url="http://localhost:1/hook")
    secret, dest = created["destination"]["secret"], created["destination"]["id"]
    base = await receiver(secret)
    await env.call("PATCH", f"/destinations/{dest}", 200, json={"url": f"{base}/hook"})
    async with httpx.AsyncClient(base_url=base) as rc:
        await rc.post("/fail", params={"times": 2})
        did = await env.stored("order-1")
        running(env.worker(env.http_consumer()))
        d = await env.until(did, "delivered")
        assert [h["status_code"] for h in d["history"]] == [500, 500, 200]
        got = (await rc.get("/received")).json()
        assert got["count"] == 1
        item = got["items"][0]
        assert json.loads(item["body"])["id"] == "order-1" and item["attempt"] == "3"
        assert item["webhook_id"] == "evt_" + d["event_id"].replace("-", "")

        # A replay sends the same webhook-id again; the receiver sees that it already has it.
        await env.call("POST", f"/deliveries/{did}/replay", 202)
        d = await env.until(did, "delivered")
        assert d["round"] == 2 and [h["round"] for h in d["history"]] == [1, 1, 1, 2]
        got = (await rc.get("/received")).json()
        assert (got["count"], got["repeated"]) == (1, 1)


async def test_worker_dies_after_the_receiver_did_the_work(env: Env, running, receiver):
    """The reason for "at-least-once": the work was done, but nobody recorded the answer, so it is sent again."""
    created = await env.setup(url="http://localhost:1/hook")
    base = await receiver(created["destination"]["secret"])
    await env.call("PATCH", f"/destinations/{created['destination']['id']}", 200, json={"url": f"{base}/hook"})
    async with httpx.AsyncClient(base_url=base) as rc:
        await rc.post("/fail", params={"delay": 5})
        did = await env.stored("order-1")
        dying = env.worker(env.http_consumer(), "dying")
        await dying.consume_once()
        async with asyncio.timeout(5):
            while (await rc.get("/received")).json()["count"] == 0:  # noqa: ASYNC110 - another process in real life
                await asyncio.sleep(0.02)
        for t in list(dying.tasks):  # like kill -9: no result, no ack
            t.cancel()

        await rc.post("/fail")
        running(env.worker(env.http_consumer(), "next"))
        d = await env.until(did, "delivered")
        assert [(h["worker"], h["outcome"]) for h in d["history"]] == [("dying", "abandoned"), ("next", "success")]
        got = (await rc.get("/received")).json()
        assert (got["count"], got["repeated"]) == (1, 1)  # recognised by its webhook-id


async def test_body_and_provider_headers_arrive_unchanged(env: Env, running):
    """The user's existing GitHub/Stripe/Shopify verification must keep working behind the gateway."""
    d = await env.call("POST", "/destinations", 201, json={"name": "app", "url": "https://example.com/"})
    bodies = {
        "github": b"payload=%7B%22a%22%3A1%7D&x=\xff\xfe",  # form-encoded and not even valid UTF-8
        "shopify": b'{ "id":1,  "note":"spaces  and \xc4\x8d stay" }',
        "stripe": b'{"id":"evt_9","type":"charge.failed"}',
    }
    ts = int(time.time())

    def mac(msg: bytes) -> bytes:
        return hmac.new(b"provider-secret", msg, hashlib.sha256).digest()

    headers = {
        "github": {
            "x-hub-signature-256": "sha256=" + mac(bodies["github"]).hex(),
            "x-github-delivery": "guid-1",
            "x-github-event": "push",
            "content-type": "application/x-www-form-urlencoded",
        },
        "shopify": {
            "x-shopify-hmac-sha256": base64.b64encode(mac(bodies["shopify"])).decode(),
            "x-shopify-webhook-id": "sh-1",
            "x-shopify-topic": "orders/paid",
            "cookie": "never=stored",
        },
        "stripe": {"stripe-signature": f"t={ts},v1={mac(f'{ts}.'.encode() + bodies['stripe']).hex()}"},
    }
    consumer = Script()
    running(env.worker(consumer))
    for kind, body in bodies.items():
        src = {"name": kind, "kind": kind, "secret": "provider-secret", "destination_ids": [d["id"]]}
        await env.call("POST", "/sources", 201, json=src)
        r = await env.http.post(f"/webhooks/{kind}", content=body, headers=headers[kind])
        assert r.status_code == 202, r.text
        ev = await env.call("GET", f"/events/{r.json()['id']}", 200)
        await env.until(ev["deliveries"][0]["id"], "delivered")
        assert ev["body_encoding"] == ("base64" if kind == "github" else "utf-8")
        job = consumer.jobs[-1]
        assert bytes(job["body"]) == body
        for name, value in headers[kind].items():
            assert job["headers"].get(name) == (None if name == "cookie" else value)


async def test_duplicates_and_rejections_store_nothing(env: Env):
    await env.setup()
    first = await env.send("e1")
    again = await env.send("e1")
    assert (first.status_code, again.status_code) == (202, 200)
    assert again.json() == {"id": first.json()["id"], "duplicate": True}
    assert (await env.send("e2", secret="wrong-secret")).json()["code"] == "bad_signature"  # noqa: S106
    assert (await env.send("e2", source="nope")).status_code == 404
    assert (await env.send("")).json()["code"] == "no_event_id"
    huge = await env.http.post("/webhooks/shop", content=b"x" * (1024 * 1024 + 1))
    assert huge.status_code == 413
    assert len((await env.call("GET", "/events", 200))["items"]) == 1


async def test_two_hundred_copies_of_ten_events_at_once_are_stored_once(env: Env):
    """Copies meet inside one statement and in two statements at the same time; neither may fail or deadlock."""
    await env.setup()
    got = await asyncio.gather(*(env.send(f"e{i % 10}") for i in range(200)))
    assert sorted(r.status_code for r in got) == [200] * 190 + [202] * 10
    for i in range(10):
        assert len({r.json()["id"] for r in got[i::10]}) == 1  # every copy gets the id of the stored one
    assert len((await env.call("GET", "/events", 200))["items"]) == 10


async def test_same_batch_from_two_api_processes_does_not_deadlock(env: Env):
    await env.setup()
    source = (await env.call("GET", "/sources", 200))[0]["id"]
    events = [deliveries.NewEvent(source, f"e{i}", "t", {}, b"{}", None) for i in range(200)]
    results = await asyncio.gather(
        *(deliveries.store_events(env.pool, order) for order in (events, events[::-1]) for _ in range(3))
    )
    created = [x for r in results for x in r if x.created]
    assert len(created) == 200 and all(len(x.delivery_ids) == 1 for x in created)


async def test_postgres_that_does_not_answer_means_503_and_not_500(env: Env):
    await env.setup()
    env.app.state.store.s = env.s.model_copy(update={"store_wait_s": 0.2})
    async with env.pool.connection() as c, c.transaction():
        await c.execute("LOCK TABLE events IN ACCESS EXCLUSIVE MODE")
        # 30 webhooks, more than two statements can hold, so the rest waits in the line and is refused quickly
        env.app.state.store.writes.max_items = 5
        waiting = [asyncio.create_task(env.send(f"e{i}")) for i in range(30)]
        await asyncio.sleep(1)
        early = [t.result() for t in waiting if t.done()]
        assert len(early) >= 20 and {(r.status_code, r.headers["retry-after"]) for r in early} == {(503, "2")}
    late = [r for r in await asyncio.gather(*waiting) if r.status_code == 202]
    assert late and len(late) == 30 - len(early)  # what was in the two running statements finished after the lock
    stored = {e["id"] for e in (await env.call("GET", "/events?limit=100", 200))["items"]}
    assert stored == {r.json()["id"] for r in late}  # refused = really not stored


async def test_same_event_id_from_two_sources_is_two_events(env: Env):
    await env.setup(source="shop")
    await env.setup(source="crm")
    a, b = await env.send("42", "shop"), await env.send("42", "crm")
    assert a.status_code == b.status_code == 202 and a.json()["id"] != b.json()["id"]


async def test_fan_out_one_broken_destination_does_not_stop_the_other(env: Env, running, receiver):
    c = await env.setup(url="http://localhost:1/hook", max_attempts=2)
    good = await env.call("POST", "/destinations", 201, json={"name": "good", "url": "http://localhost:1/"})
    base = await receiver(good["secret"])
    await env.call("PATCH", f"/destinations/{good['id']}", 200, json={"url": f"{base}/hook"})
    ids = [c["destination"]["id"], good["id"]]
    await env.call("PATCH", f"/sources/{c['source']['id']}", 200, json={"destination_ids": ids})
    r = await env.send("e1")
    assert r.json()["deliveries"] == 2
    running(env.worker(env.http_consumer()))
    by_name = {d["destination"]: d for d in (await env.call("GET", f"/events/{r.json()['id']}", 200))["deliveries"]}
    await env.until(by_name["good"]["id"], "delivered")
    dead = await env.until(by_name["shop-app"]["id"], "dead")
    assert "no connection" in dead["last_error"]


async def test_destination_that_moved_to_a_private_address_is_blocked_at_send_time(env: Env, running):
    await env.setup(url="http://localhost:1/hook")
    did = await env.stored("e1")
    env.s.egress_allow = ""  # the operator removed the exception after the destination was created
    running(env.worker(env.http_consumer()))
    d = await env.until(did, "dead")
    assert d["attempts"] == 1 and d["last_error"].startswith("blocked:")


async def test_accepts_webhooks_while_redis_is_down(env: Env, running):
    await env.setup()
    st, good = env.app.state, env.redis
    st.redis = st.store.redis = Redis.from_url("redis://127.0.0.1:1/0")
    r = await env.send("e1")
    assert r.status_code == 202
    await st.store.close()  # wait for the background part: enqueue fails, the row becomes 'pending'
    ready = await env.http.get("/readyz")
    assert ready.status_code == 200 and ready.json()["redis"].startswith("down")
    st.redis = st.store.redis = good
    ev = await env.call("GET", f"/events/{r.json()['id']}", 200)
    did = ev["deliveries"][0]["id"]
    assert ev["deliveries"][0]["status"] == "pending"
    async with env.pool.connection() as c:
        await c.execute("UPDATE deliveries SET updated_at=now() - interval '11 seconds'")
    running(env.worker(Script()))  # its reconciler finds the pending delivery
    await env.until(did, "delivered")


async def test_backpressure_refuses_before_storing(env: Env):
    env.s.max_backlog = 2
    await env.setup()
    codes = []
    for i in range(3):
        await env.app.state.store.close()  # the message of the previous webhook is in Redis
        await env.app.state.backlog.refresh(env.redis, env.s)  # do not wait for the 200 ms cache
        codes.append((await env.send(f"e{i}")).status_code)
    assert codes == [202, 202, 503]
    assert len((await env.call("GET", "/events", 200))["items"]) == 2


def signed(body: bytes) -> dict[str, str]:
    ts = int(time.time())
    return {"x-timestamp": str(ts), "x-signature": signatures.sign_generic(GENERIC_SECRET, ts, body)}


async def test_slow_senders_do_not_keep_others_out(env: Env, monkeypatch):
    """They announce much and send nearly nothing. Neither memory nor places are reserved for them."""
    await env.setup()
    monkeypatch.setattr(ingest, "BODY_S", 1.0)
    stop = asyncio.Event()

    async def trickle():
        yield b"x"
        await stop.wait()

    async def slow() -> int:
        big = {"content-length": str(ingest.MAX_BODY)}
        return (await env.http.post("/webhooks/shop", content=trickle(), headers=big)).status_code

    waiting = [asyncio.create_task(slow()) for _ in range(env.s.max_inflight + 50)]
    await asyncio.sleep(0.3)
    assert not any(t.done() for t in waiting)
    assert [(await env.send(f"e{i}")).status_code for i in range(5)] == [202] * 5
    assert set(await asyncio.gather(*waiting)) == {408}


async def test_one_odd_webhook_does_not_hurt_its_neighbours(env: Env):
    await env.setup()
    odd = [b'{"id": "\\ud800"}', b"[" * 200_000, b'{"id": "ok-1", "type": "\\ud800"}']
    posts = [env.http.post("/webhooks/shop", content=b, headers=signed(b)) for b in odd]
    got = await asyncio.gather(*posts, *(env.send(f"e{i}") for i in range(50)))
    assert [r.status_code for r in got] == [422, 422, 202] + [202] * 50


@pytest.mark.parametrize("path", ["%00", "UPPER", "a" * 300, "%ff", "-"])
async def test_an_impossible_source_name_is_404(env: Env, path: str):
    assert (await env.http.post(f"/webhooks/{path}", content=b"{}")).status_code == 404


async def test_source_lookup_does_not_wait_for_ever(env: Env, monkeypatch):
    await env.setup()
    env.app.state.sources.items.clear()
    monkeypatch.setattr(ingest, "LOOKUP_S", 0.2)
    async with env.pool.connection() as c, c.transaction():
        await c.execute("LOCK TABLE sources IN ACCESS EXCLUSIVE MODE")
        assert (await env.send("e1")).status_code == 503
    assert (await env.send("e1")).status_code == 202


async def test_the_same_new_secret_twice_keeps_the_old_one(env: Env):
    path = f"/sources/{(await env.setup())['source']['id']}"
    for _ in range(2):
        await env.call("PATCH", path, 200, json={"secret": "brand-new-secret"})
        assert (await env.send(f"new-{_}", secret="brand-new-secret")).status_code == 202  # at once, no waiting
        assert (await env.send(f"old-{_}")).status_code == 202


async def test_secret_rotation(env: Env):
    c = await env.setup()
    path = f"/sources/{c['source']['id']}"

    async def send(ext_id: str, secret: str) -> int:
        env.app.state.sources.items.clear()  # skip the 3 s cache
        return (await env.send(ext_id, secret=secret)).status_code

    changed = await env.call("PATCH", path, 200, json={"secret": "brand-new-secret"})
    assert changed["rotating_secret"] is True
    assert await send("old", GENERIC_SECRET) == 202
    assert await send("new", "brand-new-secret") == 202
    await env.call("PATCH", path, 200, json={"drop_old_secret": True})
    assert await send("old2", GENERIC_SECRET) == 401
    assert await send("new2", "brand-new-secret") == 202


async def test_triage_example(env: Env, running):
    d = await env.call("POST", "/destinations", 201, json={"name": "ai", "kind": "triage"})
    src = {"name": "desk", "kind": "generic", "secret": GENERIC_SECRET, "destination_ids": [d["id"]]}
    await env.call("POST", "/sources", 201, json=src)
    running(env.worker(TriageConsumer(MockProvider(latency_ms=0))))

    async def outcome(ext_id: str, **data: str) -> dict:
        r = await env.send(ext_id, "desk", **data)
        did = (await env.call("GET", f"/events/{r.json()['id']}", 200))["deliveries"][0]["id"]
        return await env.until(did, "delivered", "dead")

    ok = await outcome("t1", subject="Where is my order", body="My package never arrived")
    assert Triage.model_validate(ok["result"]["triage"]).category.value == "shipping"
    assert "not a support ticket" in (await outcome("t2", unrelated="x"))["last_error"]
    assert "PermanentError" in (await outcome("t3", body="[permanent-fail]"))["last_error"]


async def test_receiver_rejects_unsigned_requests():
    app = create_receiver("whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://r") as c:
        assert (await c.post("/hook", content=b"{}")).status_code == 401

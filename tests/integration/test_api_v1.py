from __future__ import annotations

import asyncio
import hashlib
from importlib import resources

import pytest
from redis.asyncio import Redis

from app import db

from .conftest import ADMIN, Env, execute

pytestmark = pytest.mark.integration


async def test_every_error_is_a_problem_document(env: Env):
    async def code(method: str, path: str, **kw) -> tuple[int, str]:
        r = await env.http.request(method, path, **kw)
        assert r.headers["content-type"] == "application/problem+json", (path, r.text)
        body = r.json()
        assert {"type", "title", "status", "code", "detail"} <= set(body) and body["status"] == r.status_code
        return r.status_code, body["code"]

    missing = "00000000-0000-0000-0000-000000000000"
    assert await code("GET", "/v1/events", headers={"authorization": "Bearer nope"}) == (401, "unauthorized")
    assert await code("GET", f"/v1/events/{missing}") == (404, "not_found")
    assert await code("GET", "/v1/events/not-a-uuid") == (422, "invalid_request")
    assert await code("GET", "/v1/events?limit=101") == (422, "invalid_request")
    assert await code("GET", "/v1/events?cursor=garbage") == (422, "invalid_cursor")
    assert await code("GET", "/v1/nothing-here") == (404, "not_found")
    assert await code("DELETE", "/v1/events") == (405, "method_not_allowed")
    assert await code("POST", "/v1/sources", json={"name": "x", "kind": "generic", "typo": 1}) == (
        422,
        "invalid_request",
    )


async def test_rejected_secret_is_not_echoed(env: Env):
    r = await env.http.post("/v1/sources", json={"name": "BAD NAME", "kind": "generic", "secret": "tops3cret"})
    assert r.status_code == 422 and "tops3cret" not in r.text


async def test_scopes_and_revocation(env: Env):
    created = await env.call("POST", "/keys", 201, json={"name": "viewer", "scopes": ["read"]})
    as_viewer = {"authorization": f"Bearer {created['key']}"}
    assert (await env.http.get("/v1/deliveries", headers=as_viewer)).status_code == 200
    denied = await env.http.post("/v1/deliveries/replay", json={}, headers=as_viewer)
    assert denied.status_code == 403 and denied.json()["code"] == "forbidden"
    assert (await env.http.get("/v1/keys", headers=as_viewer)).status_code == 403
    assert (await env.http.get("/v1/deliveries", headers={"authorization": ""})).status_code == 401

    listed = await env.call("GET", "/keys", 200)
    assert {k["name"] for k in listed} == {"bootstrap", "viewer"} and all("key" not in k for k in listed)
    await env.call("DELETE", f"/keys/{created['id']}", 204)
    assert (await env.http.get("/v1/deliveries", headers=as_viewer)).status_code == 401


async def test_no_plain_secret_in_the_database(env: Env):
    c = await env.setup()
    async with env.pool.connection() as conn:
        key = await (await conn.execute("SELECT key_hash FROM api_keys")).fetchone()
        rows = await (
            await conn.execute("SELECT secret FROM sources UNION ALL SELECT secret FROM destinations")
        ).fetchall()
    assert key["key_hash"] == hashlib.sha256(ADMIN.encode()).digest()
    assert all("whsec_" not in r["secret"] and "generic-secret" not in r["secret"] for r in rows)
    shown = await env.call("GET", "/destinations", 200) + await env.call("GET", "/sources", 200)
    assert all("secret" not in x for x in shown)
    assert c["destination"]["secret"].startswith("whsec_")


async def test_rate_limit_is_per_key_and_refills(env: Env):
    env.s.rate_limit_burst, env.s.rate_limit_per_s = 5, 2
    keys = [(await env.call("POST", "/keys", 201, json={"name": n, "scopes": ["read"]}))["key"] for n in "ab"]
    a, b = ({"authorization": f"Bearer {k}"} for k in keys)
    got = await asyncio.gather(*(env.http.get("/v1/sources", headers=a) for _ in range(20)))
    codes = [r.status_code for r in got]
    assert 5 <= codes.count(200) <= 7 and codes.count(429) == 20 - codes.count(200)
    limited = next(r for r in got if r.status_code == 429)
    assert limited.json()["code"] == "rate_limited" and int(limited.headers["retry-after"]) >= 1
    assert (await env.http.get("/v1/sources", headers=b)).status_code == 200  # another key is not affected
    await asyncio.sleep(1.1)
    assert (await env.http.get("/v1/sources", headers=a)).status_code == 200


async def test_reading_works_while_redis_is_down(env: Env):
    env.app.state.redis = Redis.from_url("redis://127.0.0.1:1/0")
    assert (await env.http.get("/v1/deliveries")).status_code == 200


async def test_pages_are_complete_and_stable_while_new_events_arrive(env: Env):
    await env.setup()
    for i in range(25):
        await env.send(f"e{i}")
    # The hard case for a cursor: many rows with exactly the same time.
    await execute(env.pool, "UPDATE events SET received_at=date_trunc('minute', received_at)")
    seen: list[str] = []
    cursor = None
    for n in range(10):
        page = await env.call("GET", "/events", 200, params={"limit": 7, **({"cursor": cursor} if cursor else {})})
        seen += [e["external_id"] for e in page["items"]]
        await env.send(f"new-{n}")
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert sorted(seen) == sorted(f"e{i}" for i in range(25))  # nothing missing, nothing twice


async def test_filters(env: Env):
    await env.setup(source="shop")
    await env.setup(source="crm")
    await env.send("a", "shop")
    did = await env.stored("b", "crm")
    await execute(env.pool, "UPDATE deliveries SET status='dead' WHERE id=%s", did)
    assert [d["id"] for d in (await env.call("GET", "/deliveries?status=dead", 200))["items"]] == [did]
    assert (await env.call("GET", "/deliveries?status=dead&source=shop", 200))["items"] == []
    assert [e["external_id"] for e in (await env.call("GET", "/events?source=shop", 200))["items"]] == ["a"]
    assert [e["source"] for e in (await env.call("GET", "/events?external_id=b", 200))["items"]] == ["crm"]
    assert (await env.call("GET", "/stats", 200))["deliveries"] == {"dead": 1, "queued": 1}


async def test_replay_one_and_group(env: Env):
    c = await env.setup()
    await env.setup(source="crm")
    dead = [await env.stored(f"d{i}") for i in range(5)] + [await env.stored("other", "crm")]
    waiting = await env.stored("waiting")
    await execute(env.pool, "UPDATE deliveries SET status='dead', attempts=3 WHERE id = ANY(%s::uuid[])", dead)

    one = await env.call("POST", f"/deliveries/{dead[0]}/replay", 202)
    assert (one["status"], one["round"], one["attempts"]) == ("pending", 2, 0)
    # A double click must not start a second round, and running work cannot be replayed.
    for did in (dead[0], waiting):
        assert (await env.call("POST", f"/deliveries/{did}/replay", 409))["code"] == "not_replayable"

    group = {"destination_id": c["destination"]["id"], "limit": 3}
    dry = await env.call("POST", "/deliveries/replay", 202, json={**group, "dry_run": True})
    assert dry == {"matched": 4, "replayed": 0, "delivery_ids": []}
    first = await env.call("POST", "/deliveries/replay", 202, json=group)
    second = await env.call("POST", "/deliveries/replay", 202, json=group)
    third = await env.call("POST", "/deliveries/replay", 202, json=group)
    assert [(x["matched"], x["replayed"]) for x in (first, second, third)] == [(4, 3), (1, 1), (0, 0)]
    assert set(first["delivery_ids"] + second["delivery_ids"]) == set(dead[1:5])
    assert (await env.delivery(dead[5]))["status"] == "dead"  # the other destination was not touched

    everything = {"status": "delivered"}
    assert (await env.call("POST", "/deliveries/replay", 422, json=everything))["code"] == "filter_required"
    by_id = await env.call("POST", "/deliveries/replay", 202, json={"ids": [dead[5]]})
    assert by_id["replayed"] == 1


async def test_two_group_replays_at_once_do_not_overlap(env: Env):
    await env.setup()
    ids = [await env.stored(f"d{i}") for i in range(20)]
    await execute(env.pool, "UPDATE deliveries SET status='dead'")
    got = await asyncio.gather(*(env.call("POST", "/deliveries/replay", 202, json={}) for _ in range(4)))
    flat = [i for g in got for i in g["delivery_ids"]]
    assert sorted(flat) == sorted(ids)


async def test_configuration_rules(env: Env):
    async def code(path: str, status: int, **body) -> str:
        return (await env.call("POST", path, status, json=body))["code"]

    assert await code("/destinations", 422, name="a", url="http://10.0.0.1/") == "url_not_allowed"
    assert await code("/destinations", 422, name="a", url="https://169.254.169.254/") == "url_not_allowed"
    assert await code("/destinations", 422, name="a") == "invalid_request"
    assert (
        await code("/destinations", 422, name="a", url="https://example.com", secret="not-base64!!") == "invalid_secret"
    )
    assert await code("/sources", 422, name="pay", kind="stripe") == "secret_required"
    assert await code("/sources", 422, name="s", kind="standard", secret="whsec_AAAA") == "invalid_secret"
    ghost = "00000000-0000-0000-0000-000000000000"
    assert await code("/sources", 422, name="x", kind="generic", destination_ids=[ghost]) == "unknown_destination"
    assert await env.call("GET", "/sources", 200) == []  # the failed one left nothing behind

    c = await env.setup()
    assert await code("/sources", 409, name="shop", kind="github") == "name_taken"
    assert await code("/destinations", 409, name="shop-app", url="https://example.com") == "name_taken"

    did = await env.stored("e1")
    await env.call("DELETE", f"/destinations/{c['destination']['id']}", 204)
    await env.call("DELETE", f"/sources/{c['source']['id']}", 204)
    env.app.state.sources.items.clear()
    assert (await env.send("e2")).status_code == 404
    assert (await env.delivery(did))["destination"] == "shop-app"  # history survives
    assert (await env.setup())["source"]["name"] == "shop"  # and the names are free again


async def test_deleted_destination_ends_waiting_deliveries(env: Env, running):
    from .conftest import Script

    c = await env.setup()
    did = await env.stored("e1")
    await env.call("DELETE", f"/destinations/{c['destination']['id']}", 204)
    script = Script()
    running(env.worker(script))
    d = await env.until(did, "dead")
    assert script.jobs == [] and d["history"][0]["outcome"] == "skipped"
    assert (await env.call("POST", f"/deliveries/{did}/replay", 409))["code"] == "not_replayable"


async def test_migrations_run_once_even_when_started_together(env: Env):
    async with env.pool.connection() as c:
        await c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    done = await asyncio.gather(*(db.migrate(env.pool) for _ in range(4)))
    all_files = len(list(resources.files("app").joinpath("migrations").glob("*.sql")))
    assert sorted(len(d) for d in done) == [0, 0, 0, all_files]  # one process did all of them, the others none
    await execute(env.pool, "UPDATE schema_migrations SET sha256='edited'")
    with pytest.raises(RuntimeError, match="was edited"):
        await db.migrate(env.pool)
    async with env.pool.connection() as c:
        await c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    await db.migrate(env.pool)

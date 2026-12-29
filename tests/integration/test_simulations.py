"""The simulator through the API: a run against a saved destination, one run at a time, and only allowed targets."""

from __future__ import annotations

import asyncio

from app import simulator

from .conftest import Env

RECEIVER_SECRET = "whsec_c2ltdWxhdG9yLWludGVncmF0aW9uLXRlc3Qh"  # noqa: S105


async def finished(env: Env, id_: str) -> dict:
    for _ in range(300):
        s = await env.call("GET", f"/simulations/{id_}", 200)
        if s["status"] != "running":
            return s
        await asyncio.sleep(0.1)
    raise AssertionError("still running")


async def test_simulate_a_saved_destination(env: Env, receiver):
    base = await receiver(RECEIVER_SECRET)
    body = {"name": "app", "url": f"{base}/hook", "secret": RECEIVER_SECRET}
    dest = await env.call("POST", "/destinations", 201, json=body)
    body = {
        "destination_id": dest["id"],
        "probe_url": f"{base}/effects",
        "scenarios": ["duplicates", "bad_signature"],
    }
    first = await env.call("POST", "/simulations", 202, json=body)
    assert first["status"] == "running" and first["report"] is None
    await env.call("POST", "/simulations", 409, json=body)  # one at a time
    done = await finished(env, first["id"])
    assert done["status"] == "passed", done
    assert [r["scenario"] for r in done["report"]["results"]] == ["valid", "duplicates", "bad_signature"]
    second = await env.call("POST", "/simulations", 202, json=body | {"scenarios": ["valid"]})
    await finished(env, second["id"])
    page = await env.call("GET", "/simulations?limit=1", 200)
    assert page["items"][0]["id"] == second["id"] and page["next_cursor"]
    async with env.pool.connection() as c:
        rows = await (await c.execute("SELECT s::text AS row FROM simulations s")).fetchall()
    assert rows and not any(RECEIVER_SECRET in r["row"] for r in rows)


async def test_targets_are_checked(env: Env, monkeypatch, receiver):
    secret = {"kind": "generic", "secret": "long-enough-secret"}
    for url in ("https://10.0.0.1/x", "http://169.254.169.254/x", "http://example.com/x"):
        r = await env.call("POST", "/simulations", 422, json={"url": url} | secret)
        assert r["code"] == "blocked_url"
    await env.call("POST", "/simulations", 422, json={"url": "https://example.com/x"})  # no secret
    other = {"url": "http://localhost:1/x", "probe_url": "http://localhost:2/x"} | secret
    await env.call("POST", "/simulations", 422, json=other)

    base = await receiver("whatever-secret")
    monkeypatch.setattr(simulator, "is_public", lambda address: True)
    c = await env.call("POST", "/simulations/challenge", 200, json={"url": f"{base}/hook"})
    assert c["serve_at"] == f"{base}/.well-known/hookdrill-challenge"
    s = await env.call("POST", "/simulations", 202, json={"url": f"{base}/hook"} | secret)
    done = await finished(env, s["id"])
    assert done["status"] == "error" and c["content"] in done["error"] and done["report"] is None


async def test_a_run_whose_process_died_does_not_block_the_next_one(env: Env):
    async with env.pool.connection() as c:
        await c.execute(
            "INSERT INTO simulations (url, kind, created_at) VALUES ('http://x', 'generic', now() - interval '1 hour')"
        )
    body = {"url": "http://localhost:1/x", "kind": "generic", "secret": "long-enough-secret"}
    s = await env.call("POST", "/simulations", 202, json=body)
    assert (await finished(env, s["id"]))["status"] == "failed"  # nobody listens on port 1
    old = (await env.call("GET", "/simulations", 200))["items"][-1]
    assert (old["status"], old["error"]) == ("error", "the process was stopped")

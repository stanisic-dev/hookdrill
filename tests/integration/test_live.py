"""The live view over real WebSockets, a real Redis and two API servers."""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import AsyncIterator
from typing import Any

import pytest_asyncio
import uvicorn
import websockets
from redis.asyncio import Redis
from websockets.asyncio.client import ClientConnection

from app import api, lab, live, metrics
from app.config import Settings
from app.consumers import Outcome

from .conftest import ADMIN, Env, Script


class Api:
    """A complete API process: own port, own hub, own pool. Only Postgres and Redis are shared."""

    def __init__(self, s: Settings) -> None:
        self.app = api.create_app(s)
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.url = f"ws://127.0.0.1:{self.sock.getsockname()[1]}/v1/live"
        self.server = uvicorn.Server(uvicorn.Config(self.app, log_level="error"))

    async def start(self) -> None:
        self.task = asyncio.create_task(self.server.serve(sockets=[self.sock]))
        while not (self.server.started and self.app.state.hub.listening):  # noqa: ASYNC110
            await asyncio.sleep(0.01)

    async def stop(self) -> None:
        self.server.should_exit = True
        await self.task

    async def connect(self, last_id: str | None = None, key: str = ADMIN) -> tuple[ClientConnection, dict[str, Any]]:
        ws = await websockets.connect(self.url)
        await ws.send(json.dumps({"key": key, "last_id": last_id}))
        return ws, await receive(ws, "hello")


async def receive(ws: ClientConnection, type_: str, wait_s: float = 5) -> dict[str, Any]:
    """The next message of this type; others are skipped."""
    async with asyncio.timeout(wait_s):
        while True:
            m: dict[str, Any] = json.loads(await ws.recv())
            if m["type"] == type_:
                return m


async def changes(ws: ClientConnection, status: str, n: int = 1) -> list[dict[str, Any]]:
    got: list[dict[str, Any]] = []
    async with asyncio.timeout(10):
        while len(got) < n:
            m = await receive(ws, "changes")
            got += [i | {"message": m["id"]} for i in m["items"] if i["status"] == status]
    return got


async def close_code(ws: ClientConnection) -> int:
    async with asyncio.timeout(5):
        try:
            while True:
                await ws.recv()
        except websockets.ConnectionClosed as e:
            return e.rcvd.code if e.rcvd else 0


@pytest_asyncio.fixture
async def two(settings: Settings, env: Env) -> AsyncIterator[tuple[Api, Api]]:
    a, b = Api(settings), Api(settings)
    await asyncio.gather(a.start(), b.start())
    yield a, b
    await asyncio.gather(a.stop(), b.stop())


async def test_every_step_of_a_delivery_is_seen_on_every_api_process(
    env: Env, two: tuple[Api, Api], running: Any
) -> None:
    await env.setup()
    running(env.worker(Script(Outcome(False, "HTTP 500", status_code=500))))
    (a, _), (b, _) = await two[0].connect(), await two[1].connect()
    did = await env.stored("one")  # arrives at a third API process
    for ws in (a, b):
        seen: list[tuple[str, int]] = []
        while not seen or seen[-1][0] != "delivered":
            seen += [(i["status"], i["attempts"]) for i in (await receive(ws, "changes"))["items"] if i["id"] == did]
        # The API and the worker publish on their own, so only the order of the worker's messages is certain.
        assert [x for x in seen if x[0] != "queued"] == [
            ("delivering", 1),
            ("retrying", 1),
            ("delivering", 2),
            ("delivered", 2),
        ]
        await ws.close()


async def test_reconnect_to_another_process_gets_exactly_what_was_missed(env: Env, two: tuple[Api, Api]) -> None:
    await env.setup()
    ws, _ = await two[0].connect()
    await env.stored("seen")
    last = (await changes(ws, "queued"))[0]["message"]
    await ws.close()

    missed = []
    for i in range(3):
        missed.append(await env.stored(f"missed-{i}"))
        await asyncio.sleep(0.15)  # one message each
    ws, hello = await two[1].connect(last)
    assert (hello["resumed"], hello["missed"]) == (True, 3)
    later = await env.stored("later")
    assert [c["id"] for c in await changes(ws, "queued", 4)] == [*missed, later]
    await ws.close()


async def test_resume_while_messages_arrive_has_no_hole_and_no_repeat(env: Env, two: tuple[Api, Api]) -> None:
    """The dangerous moment: history is read while new messages come in. Every id must arrive once, in order."""
    await env.setup()
    ws, _ = await two[0].connect()
    await env.stored("start")
    last = (await changes(ws, "queued"))[0]["message"]
    await ws.close()
    publisher = live.Publisher(env.redis, env.s)

    async def flood() -> None:
        for i in range(150):
            await env.redis.eval(live.PUBLISH_LUA, 2, publisher.k["stream"], publisher.k["channel"], "2000",
                                 json.dumps({"counts": {}, "items": [{"id": i, "status": "x"}]}))  # fmt: skip

    task = asyncio.create_task(flood())
    await asyncio.sleep(0.02)
    ws, hello = await two[1].connect(last)
    got = [c["id"] for c in await changes(ws, "x", 150)]
    await task
    assert got == list(range(150)), hello
    await ws.close()


async def test_after_too_long_the_client_is_told_to_read_the_state(env: Env, two: tuple[Api, Api]) -> None:
    ws, hello = await two[0].connect("1-1")  # an id that is not in the stream any more
    assert hello["resumed"] is False
    await receive(ws, "gap")
    await env.setup()
    await env.stored("new")  # and it goes on normally
    assert await changes(ws, "queued")
    await ws.close()


async def test_who_may_connect(env: Env, two: tuple[Api, Api]) -> None:
    for first in ('{"key": "srg_wrong"}', "not json", "[]", "{}"):
        ws = await websockets.connect(two[0].url)
        await ws.send(first)
        assert await close_code(ws) == live.UNAUTHORIZED, first
    # 'replay' alone may not read.
    key = (await env.call("POST", "/keys", 201, json={"name": "r", "scopes": ["replay"]}))["key"]
    ws = await websockets.connect(two[0].url)
    await ws.send(json.dumps({"key": key}))
    assert await close_code(ws) == live.FORBIDDEN


async def test_a_revoked_key_ends_the_connection(env: Env, two: tuple[Api, Api], monkeypatch: Any) -> None:
    k = await env.call("POST", "/keys", 201, json={"name": "r", "scopes": ["read"]})
    monkeypatch.setattr(live, "RECHECK_S", 0.1)
    ws, _ = await two[0].connect(key=k["key"])
    await env.call("DELETE", f"/keys/{k['id']}", 204)
    assert await close_code(ws) == live.UNAUTHORIZED


async def test_heartbeat_with_queue_workers_and_open_deliveries(env: Env, two: tuple[Api, Api], running: Any) -> None:
    await env.setup()
    await env.redis.set(live.keys(env.s)["lab"], '{"phase": "sending"}', ex=5)
    ws, _ = await two[0].connect()
    await env.stored("waiting")
    async with asyncio.timeout(8):
        while not ((m := await receive(ws, "stats"))["open"] == {"queued": 1} and m["queue"]["total"] == 1):
            pass
    assert m["lab"] == {"phase": "sending"}
    assert m["workers"] == []
    running(env.worker(Script(), "w1"))
    async with asyncio.timeout(8):
        while not (m := await receive(ws, "stats"))["workers"]:
            pass
    assert (m["workers"][0]["name"], m["workers"][0]["state"]) == ("w1", "alive")
    await ws.close()


async def test_when_the_loudspeaker_breaks_clients_are_told_and_it_comes_back(env: Env, two: tuple[Api, Api]) -> None:
    await env.setup()
    ws, _ = await two[0].connect()
    await env.redis.client_kill_filter(_type="pubsub")
    await receive(ws, "gap")
    await env.stored("after")
    assert await changes(ws, "queued")
    await ws.close()


async def test_test_webhook_goes_through_the_front_door(env: Env, running: Any) -> None:
    for kind, secret in (("generic", None), ("github", None), ("standard", None), ("stripe", "whsec_stripe-secret")):
        d = await env.call("POST", "/destinations", 201, json={"name": f"{kind}-app", "url": "https://example.com/h"})
        body = {"name": kind, "kind": kind, "destination_ids": [d["id"]], "secret": secret}
        src = await env.call("POST", "/sources", 201, json=body)
        r = await env.call("POST", f"/sources/{src['id']}/test", 200, json={"type": "order.paid", "data": {"n": 1}})
        assert (r["status_code"], r["deliveries"], r["detail"]) == (202, 1, None), kind
        ev = await env.call("GET", f"/events/{r['event_id']}", 200)
        assert ev["source"] == kind


async def lab_env(env: Env, receiver: Any, running: Any) -> str:
    secret = "whsec_" + "QUJD" * 8
    env.s.lab, env.s.lab_receiver, env.s.lab_receiver_secret = True, await receiver(secret), secret
    env.s.worker_concurrency = 64
    given = (await env.call("GET", "/lab", 200))["receiver"]
    where = {"url": given["url"], "secret": given["secret"], "timeout_s": 1}
    src = (await env.setup(**where))["source"]
    running(env.worker(env.http_consumer()))
    return str(src["id"])


async def finished(env: Env) -> dict[str, Any]:
    async with asyncio.timeout(40):
        while True:
            run: dict[str, Any] = json.loads(await env.redis.get(live.keys(env.s)["lab"]) or "{}")
            if run.get("phase") in ("finished", "failed"):
                return run
            await asyncio.sleep(0.1)


async def test_scenarios_end_as_promised(env: Env, receiver: Any, running: Any, monkeypatch: Any) -> None:
    source = await lab_env(env, receiver, running)
    real = lab.Run.fault
    monkeypatch.setattr(lab.Run, "fault", lambda self, seconds, **how: real(self, min(seconds, 4), **how))
    want = {
        "duplicates": {"accepted": 1, "duplicate": 29, "delivered": 1, "dead": 0, "tries": 1},
        "rejected": {"accepted": 10, "delivered": 7, "dead": 3, "tries": 10},
        "burst": {"accepted": 400, "delivered": 400, "dead": 0},
    }
    for scenario, numbers in want.items():
        await env.call("POST", "/lab/runs", 202, json={"scenario": scenario, "source_id": source})
        await env.call("POST", "/lab/runs", 409, json={"scenario": scenario, "source_id": source})  # one at a time
        run = await finished(env)
        assert {k: run.get(k) for k in numbers} == numbers, run
        await env.redis.delete(live.keys(env.s)["lab"])
        await asyncio.sleep(0.05)
    # The fault is over, so the dead letters can be sent again.
    assert (await env.call("POST", "/deliveries/replay", 202, json={}))["replayed"] == 3
    async with asyncio.timeout(10):
        while (await env.call("GET", "/stats", 200))["deliveries"] != {"delivered": 411}:  # noqa: ASYNC110
            await asyncio.sleep(0.1)


async def test_receiver_down_recovers(env: Env, receiver: Any, running: Any, monkeypatch: Any) -> None:
    source = await lab_env(env, receiver, running)
    real = lab.Run.fault
    monkeypatch.setattr(lab.Run, "fault", lambda self, seconds, **how: real(self, 1.5, **how))
    monkeypatch.setattr(lab.Run, "stream", lambda self, ev, _: _stream(self, ev, 50))
    await env.call("POST", "/lab/runs", 202, json={"scenario": "receiver_down", "source_id": source})
    run = await finished(env)
    assert (run["phase"], run["accepted"], run["delivered"], run["dead"]) == ("finished", 25, 25, 0), run
    assert run["tries"] > 25, "the fault never hit"


_stream = lab.Run.stream


async def test_scenarios_are_refused_for_anything_but_the_test_receiver(env: Env) -> None:
    src = (await env.setup())["source"]["id"]
    body = {"scenario": "burst", "source_id": src}
    assert (await env.call("POST", "/lab/runs", 409, json=body))["code"] == "lab_off"
    env.s.lab = True
    assert (await env.call("POST", "/lab/runs", 422, json=body))["code"] == "not_the_test_receiver"
    assert (await env.call("POST", "/lab/runs", 422, json=body | {"scenario": "go"}))["code"] == "unknown_scenario"


async def test_crash_order_is_taken_by_one_worker_that_has_work(
    redis: Redis, settings: Settings, monkeypatch: Any
) -> None:
    died: list[int] = []
    monkeypatch.setattr("os._exit", died.append)
    key = live.keys(settings)["lab"] + ":crash"
    await redis.set(key, "1")
    await lab.maybe_crash(redis, settings, [])  # nothing to do: a crash would show nothing
    assert died == []
    await asyncio.gather(*(lab.maybe_crash(redis, settings, ["work"]) for _ in range(3)))
    assert died == [1]


async def test_queue_depth_is_measured_when_no_worker_runs(env: Env, two: tuple[Api, Api]) -> None:
    await env.redis.delete(env.s.stream)
    await env.redis.xgroup_create(env.s.stream, env.s.group, id="0", mkstream=True)
    for _ in range(3):
        await env.redis.xadd(env.s.stream, {"delivery_id": "x"})

    def lag() -> float:
        return metrics.queue_depth.labels("lag")._value.get()  # noqa: SLF001

    async with asyncio.timeout(10):
        while lag() != 3:  # noqa: ASYNC110
            await asyncio.sleep(0.1)

"""Practice faults, started from the screen: break the built-in test receiver or a worker, and watch the recovery.

Only for trying things out, so HOOKDRILL_LAB is off unless you switch it on (docker-compose.yml does). Scenarios send
webhooks only to this Hookdrill, for a source whose destinations are all the built-in test receiver. Every fault ends by
itself, also when the browser or this process is gone: the receiver gets the end time together with the fault.

Also here, and always available: POST /v1/sources/{id}/test sends one correctly signed webhook to a source."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
import time
from collections import Counter
from collections.abc import Sized
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode
from uuid import UUID

from fastapi import APIRouter, FastAPI, Request, Response
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from redis.exceptions import RedisError

from . import live, simulator
from .config import Settings
from .egress import Sender
from .errors import ApiError
from .signatures import SourceKind
from .telemetry import log
from .v1 import CONFLICT, ERRORS, NOT_FOUND, Admin, In, one

router = APIRouter(prefix="/v1", tags=["lab"], responses=ERRORS)


# ------------------------------------------------------------------ sending to ourselves
@dataclass(frozen=True)
class Target:
    name: str
    kind: SourceKind
    secret: str


async def send(app: FastAPI, to: Target, event: simulator.Event) -> Response:
    """The same function as for every webhook from outside, signature check included; only the network is left out."""
    body = event.body()
    headers = simulator.sign(to.kind, to.secret, event.id, event.type, body) | {"content-length": str(len(body))}
    scope = {
        "type": "http",
        "method": "POST",
        "path": f"/webhooks/{to.name}",
        "query_string": b"",
        "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
        "app": app,
    }

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": body, "more_body": False}

    answer: Response = await app.state.webhook(to.name, Request(scope, receive))
    return answer


async def target(request: Request, source_id: UUID) -> Target:
    sql = "SELECT name, kind, secret FROM sources WHERE archived_at IS NULL AND id=%s"
    row = await one(request, sql, source_id)
    return Target(row["name"], SourceKind(row["kind"]), request.app.state.box.decrypt(row["secret"]))


class TestIn(In):
    type: str = Field(default="test.ping", pattern=r"^[A-Za-z0-9._/-]{1,100}$")
    data: dict[str, Any] = Field(default={"message": "Hello from Hookdrill"})


class TestOut(BaseModel):
    status_code: int = Field(description="What a real sender would have got: 202 = accepted")
    event_id: UUID | None
    deliveries: int
    detail: str | None


@router.post("/sources/{source_id}/test", tags=["sources"], dependencies=[Admin], responses=NOT_FOUND)
async def test_source(source_id: UUID, body: TestIn, request: Request) -> TestOut:
    """Sends one correctly signed webhook to this source, as if it came from the provider."""
    event = simulator.Event(f"test-{secrets.token_hex(6)}", body.type, body.data)
    r = await send(request.app, await target(request, source_id), event)
    answer = json.loads(bytes(r.body))
    return TestOut(
        status_code=r.status_code,
        event_id=answer.get("id"),
        deliveries=answer.get("deliveries", 0),
        detail=answer.get("detail"),
    )


# ------------------------------------------------------------------ scenarios
class Scenario(BaseModel):
    id: str
    title: str
    what: str
    watch: str


SCENARIOS = [
    Scenario(
        id="burst",
        title="Traffic burst",
        what="400 webhooks in 4 seconds.",
        watch="The queue grows for a moment and is empty again soon after.",
    ),
    Scenario(
        id="duplicates",
        title="Same webhook 30 times",
        what="One event, sent 30 times at once, as providers do when they are not sure.",
        watch="It is stored and delivered once. The other 29 are answered as duplicates.",
    ),
    Scenario(
        id="receiver_down",
        title="Receiver is down",
        what="25 webhooks while the receiver answers every request with 500 for 15 seconds.",
        watch="Deliveries wait and are tried again, with growing pauses, until all of them arrive.",
    ),
    Scenario(
        id="receiver_slow",
        title="Receiver answers too late",
        what="10 webhooks. The receiver does the work, but its answer comes after the time limit.",
        watch="A second try, which the receiver recognises as a repeat: the work is still done once.",
    ),
    Scenario(
        id="rejected",
        title="Receiver rejects some",
        what="10 webhooks. For 3 of them the receiver answers 410 Gone, which means: stop sending.",
        watch="Three dead letters. Replay them when the run is over and they arrive.",
    ),
    Scenario(
        id="worker_crash",
        title="A worker crashes",
        what="40 webhooks to a slow receiver, then one worker process is killed in the middle of its work.",
        watch="Its deliveries stand still until their lease ends. Then another worker takes them over.",
    ),
]


class Receiver(BaseModel):
    url: str
    secret: str = Field(description="Signing secret of the built-in test receiver, needed to create the destination")


class Lab(BaseModel):
    enabled: bool
    receiver: Receiver | None
    scenarios: list[Scenario]


class RunIn(In):
    scenario: str
    source_id: UUID


@router.get("/lab", dependencies=[Admin])
async def lab(request: Request) -> Lab:
    s: Settings = request.app.state.settings
    if not s.lab:
        return Lab(enabled=False, receiver=None, scenarios=[])
    receiver = Receiver(url=s.lab_receiver + "/hook", secret=s.lab_receiver_secret) if s.lab_receiver_secret else None
    return Lab(enabled=True, receiver=receiver, scenarios=SCENARIOS)


@router.post("/lab/runs", status_code=202, dependencies=[Admin], responses=CONFLICT | NOT_FOUND)
async def start(body: RunIn, request: Request) -> dict[str, Any]:
    """Starts a scenario; its progress is part of the live view. One at a time."""
    st = request.app.state
    s: Settings = st.settings
    if not s.lab:
        raise ApiError(409, "lab_off", "practice faults are switched off, see HOOKDRILL_LAB")
    if body.scenario not in {x.id for x in SCENARIOS}:
        raise ApiError(422, "unknown_scenario", "no such scenario")
    to = await target(request, body.source_id)
    async with st.pool.connection() as c:
        cur = await c.execute(
            "SELECT d.url, d.timeout_s FROM routes r JOIN destinations d ON d.id=r.destination_id "
            "WHERE r.source_id=%s AND d.archived_at IS NULL",
            (body.source_id,),
        )
        dests = await cur.fetchall()
    if not dests or any(not (d["url"] or "").startswith(s.lab_receiver + "/") for d in dests):
        raise ApiError(
            422, "not_the_test_receiver", f"scenarios only run for a source that sends to {s.lab_receiver} alone"
        )
    run = Run(request.app, to, body.scenario, slowest=max(d["timeout_s"] for d in dests))
    try:
        if not await st.redis.set(run.lock, run.state["id"], nx=True, ex=20):
            raise ApiError(409, "already_running", "another scenario is running, wait until it is finished")
        await run.show("sending")
    except (RedisError, OSError) as e:
        raise ApiError(503, "busy", "Redis does not answer", {"Retry-After": "5"}) from e
    task = asyncio.create_task(run.go())
    st.simulations.add(task)
    task.add_done_callback(st.simulations.discard)
    return run.state


class Run:
    def __init__(self, app: FastAPI, to: Target, scenario: str, slowest: float) -> None:
        self.app, self.to, self.slowest = app, to, slowest
        self.s: Settings = app.state.settings
        self.redis: Redis = app.state.redis
        self.key = live.keys(self.s)["lab"]
        self.lock = self.key + ":lock"
        self.answers: Counter[str] = Counter()
        self.events: set[str] = set()
        self.fault_ends = 0.0
        self.state: dict[str, Any] = {
            "id": secrets.token_hex(6),
            "scenario": scenario,
            "source": to.name,
            "started_at": round(time.time(), 1),
        }

    async def show(self, phase: str, **more: Any) -> None:
        self.state |= {"phase": phase, "fault_ends_at": self.fault_ends or None, **self.answers, **more}
        over = phase in ("finished", "failed")
        with contextlib.suppress(RedisError, OSError):
            await self.redis.set(self.key, json.dumps(self.state), ex=3600 if over else 20)
            await self.redis.expire(self.lock, 20)

    async def go(self) -> None:
        try:
            await getattr(self, self.state["scenario"])()
            await self.recover()
        except asyncio.CancelledError:
            await self.show("failed", error="the API process was stopped")
            raise
        except Exception as e:  # noqa: BLE001 - shown to the user
            log.error("lab.failed", error=repr(e))
            await self.show("failed", error=str(e) or type(e).__name__)
        finally:
            with contextlib.suppress(Exception):
                await self.redis.delete(self.lock)

    # -------------------------------------------------------------- tools
    async def fault(self, seconds: float, **how: Any) -> None:
        sender = Sender(self.app.state.allow, max_connections=1, pin=True)
        try:
            query = urlencode(how | {"seconds": seconds})
            r = await sender.request("POST", f"{self.s.lab_receiver}/fail?{query}", {}, None, 5)
        finally:
            await sender.aclose()
        if r.status != 200:
            raise RuntimeError(f"the test receiver answered HTTP {r.status}")
        self.fault_ends = round(time.time() + seconds, 1)
        await self.show("sending")

    def event(self, i: int, type_: str = "order.paid", **data: Any) -> simulator.Event:
        return simulator.Event(f"lab-{self.state['id']}-{i:04d}", type_, {"order": 1000 + i, "total": 42} | data)

    async def post(self, ev: simulator.Event) -> None:
        r = await send(self.app, self.to, ev)
        self.answers[{202: "accepted", 200: "duplicate"}.get(r.status_code, "refused")] += 1
        if r.status_code in (200, 202):
            self.events.add(json.loads(bytes(r.body))["id"])

    async def stream(self, events: list[simulator.Event], per_second: float) -> None:
        """Keeps its pace whatever happens: real senders do not wait for each other."""
        t0, shown = time.monotonic(), 0.0
        async with asyncio.TaskGroup() as g:
            for i, ev in enumerate(events):
                await asyncio.sleep(max(0.0, t0 + i / per_second - time.monotonic()))
                g.create_task(self.post(ev))
                if time.monotonic() - shown > 1:
                    shown = time.monotonic()
                    await self.show("sending")

    async def recover(self, wait_s: float = 300) -> None:
        """Follows the events of this run until every delivery is finished."""
        end = time.monotonic() + wait_s
        while True:
            async with self.app.state.pool.connection() as c:
                cur = await c.execute(
                    """SELECT count(*) FILTER (WHERE d.status='delivered') AS delivered,
                              count(*) FILTER (WHERE d.status='dead') AS dead,
                              count(*) FILTER (WHERE d.status NOT IN ('delivered', 'dead')) AS open,
                              COALESCE(sum(a.tries), 0)::int AS tries,
                              COALESCE(sum(a.taken_over), 0)::int AS taken_over,
                              EXTRACT(EPOCH FROM max(d.finished_at))::float AS last
                       FROM deliveries d, LATERAL (
                           SELECT count(*) AS tries, count(*) FILTER (WHERE outcome='abandoned') AS taken_over
                           FROM delivery_attempts WHERE delivery_id=d.id) a
                       WHERE d.event_id = ANY(%s::uuid[])""",
                    (list(self.events),),
                )
                row = dict(await cur.fetchone() or {})
            last = row.pop("last", None)
            if not row["open"] and time.time() >= self.fault_ends:
                since = self.fault_ends or self.state["started_at"]
                await self.show("finished", **row, took_s=round(max(0.0, (last or since) - since), 1))
                return
            if time.monotonic() > end:
                raise RuntimeError(f"{row['open']} deliveries are still not finished after {wait_s:.0f} s")
            await self.show("recovering", **row)
            await asyncio.sleep(1)

    # -------------------------------------------------------------- the scenarios
    async def burst(self) -> None:
        await self.stream([self.event(i) for i in range(400)], 100)

    async def duplicates(self) -> None:
        await self.stream([self.event(0)] * 30, 1000)

    async def receiver_down(self) -> None:
        await self.fault(15, rate=1)
        await self.stream([self.event(i) for i in range(25)], 2.5)

    async def receiver_slow(self) -> None:
        await self.fault(self.slowest + 2, delay=self.slowest + 1)
        await self.stream([self.event(i) for i in range(10)], 10)

    async def rejected(self) -> None:
        await self.fault(12, only="reject-me", status=410)
        await self.stream([self.event(i, note="reject-me" if i in (2, 5, 8) else "fine") for i in range(10)], 5)

    async def worker_crash(self) -> None:
        await self.fault(12, delay=min(4.0, self.slowest - 0.5))
        await self.stream([self.event(i) for i in range(40)], 20)
        await self.redis.set(self.key + ":crash", "1", ex=10)


async def maybe_crash(r: Redis, s: Settings, tasks: Sized) -> None:
    """Runs in every worker while the lab is on. One worker that has work takes the order and dies like a killed
    process: nothing is finished, nothing is acknowledged, nobody is told."""
    if tasks and await r.delete(live.keys(s)["lab"] + ":crash"):
        log.warning("lab.crash")
        os._exit(1)

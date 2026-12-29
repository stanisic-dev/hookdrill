"""The live view: WS /v1/live tells browsers what happens right now, on any number of API processes.

    API / worker --publish--> Redis:  XADD to a short stream (the memory)  +  PUBLISH (the loudspeaker)
                                                  |                                  |
                                   a client that was away reads                every API process
                                   what it missed (XRANGE)                     hears it once (Hub)
                                                  \\                                  |
                                                   `--> one bounded queue per browser (Client) --> WebSocket

Rules:
- The live view may never slow down or break a delivery. Publishing happens in the background, and a message that
  cannot be sent is dropped. Postgres has the truth; the screen can always read it again through the REST API.
- One Lua script does XADD and PUBLISH, so the order on the loudspeaker is the order in the memory, and every message
  has an id. A browser that reconnects says which id it saw last and gets the rest, also from another API process.
- Nobody can fill our memory: a browser that reads too slowly loses its queue and is told so ("gap").
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import socket
import time
from collections import Counter, deque
from collections.abc import Sequence
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from redis.asyncio import Redis
from redis.exceptions import RedisError

from . import auth, bus, deliveries, metrics, queue
from .config import Settings
from .db import Pool
from .telemetry import log

RECHECK_S = 30.0  # how often an open connection asks whether its key is still valid
STREAM, CHANNEL = "hookdrill:live", "hookdrill:live:now"
WORKERS = "hookdrill:workers"  # hash: worker name -> its last sign of life
LAB_RUN = "hookdrill:lab:run"  # what app/lab.py is doing
MAX_ITEMS = 20  # changes listed in one message; the others are only counted
SECONDS = 120  # length of the throughput chart

PUBLISH_LUA = """
local id = redis.call('XADD', KEYS[1], 'MAXLEN', '~', ARGV[1], '*', 'm', ARGV[2])
redis.call('PUBLISH', KEYS[2], id .. ' ' .. ARGV[2])
return id
"""


def keys(s: Settings) -> dict[str, str]:
    """Tests give every run its own names."""
    ns = s.live_prefix
    return {"stream": ns + STREAM, "channel": ns + CHANNEL, "workers": ns + WORKERS, "lab": ns + LAB_RUN}


class Publisher:
    """Collects changes and sends them at most ten times per second. `add` never waits and never fails."""

    def __init__(self, r: Redis, s: Settings) -> None:
        self.r, self.s, self.k = r, s, keys(s)
        self.items: list[dict[str, Any]] = []
        self.counts: Counter[str] = Counter()
        self.task: asyncio.Task[None] | None = None

    def add(self, items: Sequence[dict[str, Any]] = (), **counts: int) -> None:
        """`counts` are complete; `items` are examples for the list on the screen."""
        if not self.s.live:
            return
        self.items.extend(items[: max(0, MAX_ITEMS - len(self.items))])
        self.counts.update(counts)
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._send())

    async def _send(self) -> None:
        while self.counts or self.items:
            await asyncio.sleep(0.1)
            text = json.dumps({"at": round(time.time(), 3), "counts": self.counts, "items": self.items})
            self.items, self.counts = [], Counter()
            try:
                await self.r.eval(PUBLISH_LUA, 2, self.k["stream"], self.k["channel"], str(self.s.live_history), text)
            except (RedisError, OSError):
                metrics.live_dropped.labels("publish").inc()

    async def close(self) -> None:
        if self.task:
            await asyncio.wait((self.task,), timeout=1)


def change(d: dict[str, Any], status: str, **more: Any) -> dict[str, Any]:
    """One line for the screen. The field names are those of DeliverySummary in the REST API."""
    names = ("event_id", "event_type", "source", "destination_id", "destination", "round", "attempts")
    if "type" in d:  # a row claimed by a worker calls it by its name in the table `events`
        d = d | {"event_type": d["type"]}
    return {"id": str(d["id"]), "status": status, **{n: _plain(d[n]) for n in names if n in d}, **more}


def _plain(v: Any) -> Any:
    return v if isinstance(v, int | str) or v is None else str(v)


# ------------------------------------------------------------------ workers
async def worker_alive(r: Redis, s: Settings, name: str, **info: Any) -> None:
    await r.hset(keys(s)["workers"], name, json.dumps({"at": time.time(), **info}))


async def worker_gone(r: Redis, s: Settings, name: str) -> None:
    await r.hdel(keys(s)["workers"], name)


async def workers(r: Redis, s: Settings) -> list[dict[str, Any]]:
    """A worker that stopped properly removes itself. One that was killed stays visible for a minute, as 'lost'."""
    out, old, now = [], [], time.time()
    seen: dict[bytes, bytes] = await r.hgetall(keys(s)["workers"])  # type: ignore[assignment]
    for name, raw in seen.items():
        w = json.loads(raw)
        age = now - w.pop("at")
        if age > 60:
            old.append(name)
        else:
            out.append({"name": name.decode(), "state": "alive" if age < 6 else "lost", "seen_s_ago": round(age), **w})
    if old:
        await r.hdel(keys(s)["workers"], *old)
    return sorted(out, key=lambda w: str(w["name"]))


# ------------------------------------------------------------------ one browser
class Client:
    """The queue between the hub, which must not wait, and one browser, which may be slow."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.waiting: deque[tuple[str, str]] = deque()  # (message id or "", text)
        self.lost = False
        self.ready = asyncio.Event()

    def put(self, id_: str, text: str) -> None:
        if len(self.waiting) >= self.limit:
            # Too slow. Old news is worth nothing, so throw all of it away and tell the browser to read the
            # current state through the REST API. The alternative, a longer queue, only makes the screen older.
            self.waiting.clear()
            self.gap()
            metrics.live_dropped.labels("slow_client").inc()
        self.waiting.append((id_, text))
        self.ready.set()

    def gap(self) -> None:
        self.lost = True
        self.ready.set()

    async def get(self) -> tuple[str, str]:
        while not self.waiting and not self.lost:
            self.ready.clear()
            await self.ready.wait()
        if self.lost:
            self.lost = False
            return "", json.dumps({"type": "gap", "reason": "live messages were lost"})
        return self.waiting.popleft()


def order(id_: str) -> tuple[int, int]:
    """'1700000000000-5' -> comparable. As text, '…-10' would come before '…-9'."""
    a, _, b = id_.partition("-")
    return int(a), int(b)


# ------------------------------------------------------------------ one per API process
class Hub:
    def __init__(self, s: Settings, pool: Pool, redis: Redis) -> None:
        self.s, self.pool, self.r, self.k = s, pool, redis, keys(s)
        self.name = socket.gethostname()
        self.clients: set[Client] = set()
        self.last_id = ""
        self.listening = False
        self.seconds: deque[dict[str, int]] = deque(maxlen=SECONDS)
        self.now: Counter[str] = Counter()
        self.open_counts: dict[str, int] = {}
        self.tasks: list[asyncio.Task[None]] = []

    def start(self) -> None:
        self.tasks = [asyncio.create_task(self._listen()), asyncio.create_task(self._tick())]
        self.tasks.append(asyncio.create_task(self._measure()))

    async def stop(self) -> None:
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    # -------------------------------------------------------------- Redis -> all clients of this process
    async def _listen(self) -> None:
        while True:
            try:
                async with self.r.pubsub() as p:
                    await p.subscribe(self.k["channel"])
                    newest: Any = await self.r.xrevrange(self.k["stream"], count=1)
                    self.last_id = newest[0][0].decode() if newest else ""
                    # While we were not subscribed, and while Redis was down, messages were lost.
                    for c in self.clients:
                        c.gap()
                    self.listening = True
                    while True:
                        m = await p.get_message(ignore_subscribe_messages=True, timeout=1)
                        if m:
                            id_, _, text = m["data"].decode().partition(" ")
                            self._spread(id_, text)
            except (RedisError, OSError) as e:
                if self.listening:
                    log.warning("live.disconnected", error=str(e))
                self.listening = False
                await asyncio.sleep(1)

    def _spread(self, id_: str, text: str) -> None:
        self.last_id = id_
        self.now.update(json.loads(text)["counts"])
        message = envelope(id_, text)  # built once for all clients
        for c in self.clients:
            c.put(id_, message)

    async def since(self, last_id: str) -> tuple[list[tuple[str, str]], bool]:
        """Messages after `last_id`, and whether some are missing. The last message the client has seen must still be
        in the stream; if it is not, nobody can say what was deleted after it."""
        limit = self.s.live_resume_limit
        rows: Any = await self.r.xrange(self.k["stream"], last_id, "+", count=limit + 2)
        if not rows or rows[0][0].decode() != last_id or len(rows) > limit + 1:
            return [], True
        return [(i.decode(), f[b"m"].decode()) for i, f in rows[1:]], False

    # -------------------------------------------------------------- once per second: numbers and heartbeat
    async def _tick(self) -> None:
        n, due = 0, time.monotonic()
        while True:
            due = max(due + 1, time.monotonic())
            await asyncio.sleep(due - time.monotonic())
            done, self.now = self.now, Counter()
            self.seconds.append({"t": int(time.time()), **{k: done[k] for k in ("received", "delivered", "failed")}})
            if self.clients:
                try:
                    text = json.dumps(await self.snapshot(slow=n % 5 == 0))
                except Exception as e:  # noqa: BLE001 - the heartbeat must not stop
                    log.warning("live.tick", error=str(e))
                    text = json.dumps({"type": "stats", "second": self.seconds[-1], "redis": False})
                for c in self.clients:
                    c.put("", text)
                n += 1
            else:
                n = 0

    async def _measure(self) -> None:
        while True:
            with contextlib.suppress(RedisError, OSError, TimeoutError):  # measure() has written down that it failed
                async with asyncio.timeout(3):
                    await queue.measure(self.r, self.s)
            if self.s.bus_brokers:
                with contextlib.suppress(Exception):
                    await bus.measure_outbox(self.pool)
            await asyncio.sleep(5)

    async def snapshot(self, slow: bool = True) -> dict[str, Any]:
        """The numbers on the screen. Never raises because of Redis: 'Redis is down' is worth showing as well."""
        out: dict[str, Any] = {"type": "stats", "second": self.seconds[-1] if self.seconds else None, "redis": True}
        try:
            async with asyncio.timeout(3):
                out["queue"] = await queue.backlog(self.r, self.s.stream, self.s.group, self.s.retry_zset)
                out["workers"] = await workers(self.r, self.s)
                run = await self.r.get(self.k["lab"])
                out["lab"] = json.loads(run) if run else None
        except (RedisError, OSError, TimeoutError):
            out["redis"] = False
        if slow:
            async with asyncio.timeout(3):
                self.open_counts = await deliveries.unfinished_counts(self.pool)
        out["open"] = self.open_counts
        return out


def envelope(id_: str, text: str) -> str:
    return f'{{"type":"changes","id":"{id_}",{text[1:]}'


# ------------------------------------------------------------------ the WebSocket
router = APIRouter()
UNAUTHORIZED, FORBIDDEN, TRY_LATER = 4401, 4403, 1013


@router.websocket("/v1/live")
async def live(ws: WebSocket) -> None:
    """First message from the client: {"key": "hkd_...", "last_id": "<last id it has seen, or null>"}.

    The key is in a message and not in the URL, because URLs end up in the logs of every proxy, and browsers cannot
    set headers for a WebSocket. There is no cookie, so another website cannot open this connection in your name."""
    st = ws.app.state
    hub: Hub = st.hub
    await ws.accept()
    if len(hub.clients) >= st.settings.live_max_clients:
        await ws.close(TRY_LATER, "too many live connections")
        return
    try:
        async with asyncio.timeout(5):
            first = json.loads(await ws.receive_text())
        key, last_id = str(first["key"]), first.get("last_id")
    except (TimeoutError, ValueError, KeyError, TypeError, AttributeError):
        await ws.close(UNAUTHORIZED, "the first message must contain the API key")
        return
    except WebSocketDisconnect:
        return
    caller = await auth.find_key(st.pool, key)
    if caller is None:
        await ws.close(UNAUTHORIZED, "missing, unknown or revoked API key")
        return
    if not caller.may(auth.Scope.read):
        await ws.close(FORBIDDEN, "this API key does not have the 'read' scope")
        return
    if not (isinstance(last_id, str) and re.fullmatch(r"\d{1,16}-\d{1,16}", last_id)):
        last_id = None

    client = Client(st.settings.live_client_queue)
    hub.clients.add(client)  # from now on nothing is missed; what is also in the history is skipped below
    metrics.live_clients.set(len(hub.clients))
    jobs = [
        asyncio.create_task(_write(ws, hub, client, last_id)),
        asyncio.create_task(_read(ws)),
        asyncio.create_task(_still_allowed(ws, st.pool, key)),
    ]
    try:
        await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
    finally:
        hub.clients.discard(client)
        metrics.live_clients.set(len(hub.clients))
        for j in jobs:
            j.cancel()
        for r in await asyncio.gather(*jobs, return_exceptions=True):
            if isinstance(r, Exception) and not isinstance(r, WebSocketDisconnect | RuntimeError | TimeoutError):
                log.warning("live.client", error=repr(r))
        with contextlib.suppress(RuntimeError, WebSocketDisconnect):  # already closed
            await ws.close(1011)


async def _write(ws: WebSocket, hub: Hub, client: Client, last_id: str | None) -> None:
    missed: list[tuple[str, str]] = []
    gap = False
    if last_id:
        try:
            missed, gap = await hub.since(last_id)
        except (RedisError, OSError):
            gap = True
    sent = missed[-1][0] if missed else last_id if not gap else None
    hello = {"type": "hello", "server": hub.name, "resumed": bool(last_id) and not gap, "missed": len(missed)}
    # Without a last_id the client starts at the newest message; it reads the state itself through the REST API.
    await _send(ws, json.dumps(hello | {"id": sent or hub.last_id or None, "seconds": list(hub.seconds)}))
    if gap:
        await _send(ws, json.dumps({"type": "gap", "reason": "away for too long"}))
    for id_, text in missed:
        await _send(ws, envelope(id_, text))
    await _send(ws, json.dumps(await hub.snapshot()))
    while True:
        id_, text = await client.get()
        if id_ and sent and order(id_) <= order(sent):
            continue  # it was already in the history
        await _send(ws, text)


async def _send(ws: WebSocket, text: str) -> None:
    async with asyncio.timeout(20):  # the network buffer is full and stays full: give up, the browser reconnects
        await ws.send_text(text)


async def _read(ws: WebSocket) -> None:
    """The client has nothing more to say, but only reading notices that it left."""
    while True:
        await ws.receive_text()


async def _still_allowed(ws: WebSocket, pool: Pool, key: str) -> None:
    """A connection can stay open for days. A revoked key must not."""
    while True:
        await asyncio.sleep(RECHECK_S)
        try:
            gone = await auth.find_key(pool, key) is None
        except Exception:  # noqa: BLE001 - Postgres is busy, ask again later
            continue
        if gone:
            await ws.close(UNAUTHORIZED, "the API key was revoked")
            return

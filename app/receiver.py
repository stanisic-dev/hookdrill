"""A small receiver for trying things out: what YOUR application would do with a forwarded webhook.

It checks the signature, ignores repeated webhook-ids and remembers what it got.
    GET  /received          number of different webhooks, and the last 1000
    GET  /effects?prefix=x  how often the work was done for each webhook-id (the probe of app/simulator.py)
    POST /fail?times=3      answer 500 to the next 3 requests, to watch the retries
    POST /fail?rate=0.05    answer 500 to 5 % of the requests
    POST /fail?only=poison  answer 500 to every request whose body contains this text
    POST /fail?delay=12     do the work, but answer 12 seconds later
    POST /fail?drop=2       do the work, then cut the connection instead of answering, for the next 2 requests
    POST /fail?only=x&status=410   the same with another status
    POST /fail?rate=1&seconds=15   every fault can end by itself
    POST /fail              back to normal

/hook is written directly on ASGI (the interface below FastAPI), so that in a load test this tool uses little CPU and
can cut a connection.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import random
import time
from collections import deque
from typing import Any

from fastapi import FastAPI
from starlette.types import Receive, Scope, Send

from .signatures import PayloadError, SignatureError, SourceKind, verify


class TestReceiver:
    __test__ = False  # not a pytest class

    def __init__(self, secret: str, kind: SourceKind = SourceKind.standard) -> None:
        self.secret, self.kind = secret, kind
        self.calls: dict[str, int] = {}  # requests per webhook-id
        # A real application keeps this in its database, in the same transaction as its work.
        self.effects: dict[str, int] = {}
        self.latest: dict[str, int] = {}  # newest version of each object
        self.received: deque[dict[str, Any]] = deque(maxlen=1000)
        self.fail_next, self.rate, self.delay, self.drop, self.only = 0, 0.0, 0.0, 0, ""
        self.status, self.until = 500, 0.0  # until: when the fault ends by itself, 0 = never
        self.api = self._api()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] != "/hook" or scope["method"] != "POST":
            await self.api(scope, receive, send)
            return
        body = b""
        while True:
            m = await receive()
            if m["type"] == "http.disconnect":
                return  # the sender left in the middle of the request: nothing was done
            body += m.get("body", b"")
            if not m.get("more_body"):
                break
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
        status, answer, drop = await self.hook(headers, body)
        if drop:
            # uvicorn has no public way to do this; the connection belongs to the object behind receive().
            receive.__self__.transport.abort()  # type: ignore[attr-defined]
            return
        raw = json.dumps(answer).encode()
        head = [(b"content-type", b"application/json"), (b"content-length", str(len(raw)).encode())]
        await send({"type": "http.response.start", "status": status, "headers": head})
        await send({"type": "http.response.body", "body": raw})

    async def hook(self, headers: dict[str, str], body: bytes) -> tuple[int, dict[str, Any], bool]:
        try:
            msg_id = verify(self.kind, [self.secret], headers, body).external_id
        except SignatureError as e:
            return 401, {"error": str(e)}, False
        except PayloadError as e:
            return 422, {"error": str(e)}, False
        if self.until and time.time() > self.until:
            self.heal()
        if self.fail_next > 0 or random.random() < self.rate or (self.only and self.only.encode() in body):
            self.fail_next = max(0, self.fail_next - 1)
            return self.status, {"error": "failing on purpose"}, False
        self.calls[msg_id] = self.calls.get(msg_id, 0) + 1
        repeated = msg_id in self.effects
        if not repeated:
            self.work(msg_id, headers, body)
        drop = self.drop > 0
        self.drop -= drop
        # The work is done, the sender does not know it yet. If it gives up now, it has to send again.
        await asyncio.sleep(self.delay)
        return 200, {"ok": True, "duplicate": True} if repeated else {"ok": True}, drop

    def heal(self) -> None:
        self.fail_next, self.rate, self.delay, self.drop, self.only = 0, 0.0, 0.0, 0, ""
        self.status, self.until = 500, 0.0

    def work(self, msg_id: str, headers: dict[str, str], body: bytes) -> None:
        self.effects[msg_id] = self.effects.get(msg_id, 0) + 1
        with contextlib.suppress(ValueError, TypeError, KeyError):
            data = json.loads(body)["data"]
            # Events can arrive in the wrong order: an older version never replaces a newer one.
            self.latest[data["object_id"]] = max(self.latest.get(data["object_id"], 0), int(data["version"]))
        self.received.append(
            {
                "webhook_id": msg_id,
                "source": headers.get("hookdrill-source"),
                "attempt": headers.get("hookdrill-attempt"),
                "body": body[:2000].decode("utf-8", "replace"),
                "at": time.time(),
            }
        )

    def _api(self) -> FastAPI:
        app = FastAPI(title="Hookdrill test receiver")

        @app.get("/received")
        async def list_received() -> dict[str, Any]:
            repeated = sum(self.calls.values()) - len(self.calls)
            return {"count": len(self.effects), "repeated": repeated, "items": list(self.received)}

        @app.get("/effects")
        async def list_effects(prefix: str = "") -> dict[str, dict[str, int]]:
            return {
                "effects": {k: v for k, v in self.effects.items() if k.startswith(prefix)},
                "latest": {k: v for k, v in self.latest.items() if k.startswith(prefix)},
            }

        @app.post("/fail")
        async def fail(
            times: int = 0,
            rate: float = 0.0,
            delay: float = 0.0,
            drop: int = 0,
            only: str = "",
            status: int = 500,
            seconds: float = 0.0,
        ) -> dict[str, float | str]:
            self.fail_next, self.rate, self.delay, self.drop, self.only = times, rate, delay, drop, only
            self.status, self.until = status, time.time() + seconds if seconds else 0.0
            return {
                "failing_next": times,
                "failing_rate": rate,
                "answer_delay_s": delay,
                "drop_next": drop,
                "failing_only": only,
                "ends_after_s": seconds,
            }

        return app


def create_receiver(secret: str) -> TestReceiver:
    return TestReceiver(secret)


def from_env() -> TestReceiver:
    return TestReceiver(os.environ["RECEIVER_SECRET"], SourceKind(os.environ.get("RECEIVER_KIND", "standard")))

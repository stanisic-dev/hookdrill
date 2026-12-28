"""A small receiver for trying things out: what YOUR application would do with a forwarded webhook.

It checks the signature, ignores repeated webhook-ids and remembers what it got.
    GET  /received          number of different webhooks, and the last 1000
    POST /fail?times=3      answer 500 to the next 3 requests, to watch the retries
    POST /fail?rate=0.05    answer 500 to 5 % of the requests
    POST /fail?delay=12     do the work, but answer 12 seconds later
    POST /fail              back to normal
"""

from __future__ import annotations

import asyncio
import os
import random
import time
from collections import deque
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .signatures import SignatureError, SourceKind, verify


def create_receiver(secret: str) -> FastAPI:
    app = FastAPI(title="Surge test receiver")
    seen: dict[str, int] = {}  # a real application keeps this in its database, in the same transaction as its work
    received: deque[dict[str, Any]] = deque(maxlen=1000)
    app.state.fail, app.state.rate, app.state.delay = 0, 0.0, 0.0

    @app.post("/hook")
    async def hook(request: Request) -> JSONResponse:
        body = await request.body()
        try:
            verify(SourceKind.standard, [secret], dict(request.headers), body)
        except SignatureError as e:
            return JSONResponse({"error": str(e)}, 401)
        if app.state.fail > 0 or random.random() < app.state.rate:
            app.state.fail = max(0, app.state.fail - 1)
            return JSONResponse({"error": "failing on purpose"}, 500)
        msg_id = request.headers["webhook-id"]
        seen[msg_id] = seen.get(msg_id, 0) + 1
        if seen[msg_id] > 1:
            return JSONResponse({"ok": True, "duplicate": True})
        received.append(
            {
                "webhook_id": msg_id,
                "source": request.headers.get("surge-source"),
                "attempt": request.headers.get("surge-attempt"),
                "body": body.decode("utf-8", "replace"),
                "at": time.time(),
            }
        )
        # The work is done, the sender does not know it yet. If it gives up now, it has to send again.
        await asyncio.sleep(app.state.delay)
        return JSONResponse({"ok": True})

    @app.get("/received")
    async def list_received() -> dict[str, Any]:
        return {"count": len(seen), "repeated": sum(n - 1 for n in seen.values()), "items": list(received)}

    @app.post("/fail")
    async def fail(times: int = 0, rate: float = 0.0, delay: float = 0.0) -> dict[str, float]:
        app.state.fail, app.state.rate, app.state.delay = times, rate, delay
        return {"failing_next": times, "failing_rate": rate, "answer_delay_s": delay}

    return app


def from_env() -> FastAPI:
    return create_receiver(os.environ["RECEIVER_SECRET"])

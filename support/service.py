"""The support service: what the shop runs behind Hookdrill. Hookdrill delivers a ticket as a webhook, the agent
prepares a reply, a person decides.

    POST /hook                      from Hookdrill, signed
    GET  /tickets?status=waiting    everything below needs `Authorization: Bearer SUPPORT_API_KEY`
    GET  /tickets/{id}              the proposal, and what the agent looked up
    POST /tickets/{id}/decision     {"action": "approve" | "reject", "text": "..."}

Runs as ONE process: which ticket is being worked on is only known in memory. What has been done is in Postgres, so a
restart continues where the last process stopped."""

from __future__ import annotations

import asyncio
import hmac
import os
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.types import Command
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, ValidationError

from app.db import Pool, open_pool
from app.llm import Model, make_model
from app.models import TicketEvent
from app.signatures import PayloadError, SignatureError, SourceKind, verify
from app.telemetry import log

from . import kb
from .agent import build, new_state, numbers
from .offline import OfflineModel


class Decision(BaseModel):
    action: Literal["approve", "reject"]
    text: str | None = Field(default=None, max_length=4000)  # approve: a corrected reply; reject: the reason


class Desk:
    """The tickets and the agent that works on them."""

    def __init__(self, pool: Pool, model: Model, embedder: kb.Embedder, parallel: int = 4) -> None:
        self.pool, self.embedder, self.model = pool, embedder, model.name
        self.slots = asyncio.Semaphore(parallel)
        self.running: set[asyncio.Task[None]] = set()
        self.locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)  # one step at a time per ticket
        self.saver = AsyncPostgresSaver(pool)
        self.graph = build(model, self.search, self.send, self.saver)

    async def start(self) -> None:
        async with self.pool.connection() as c:
            await c.execute((kb.HERE / "schema_tickets.sql").read_text())
        await self.saver.setup()
        for t in await self.rows("SELECT id FROM tickets WHERE status='working'"):
            self.work_on(t["id"])

    async def stop(self) -> None:
        for task in self.running:
            task.cancel()
        await asyncio.gather(*self.running, return_exceptions=True)

    async def rows(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        async with self.pool.connection() as c:
            cur = await c.execute(sql, params)
            return list(await cur.fetchall()) if cur.description else []

    async def search(self, query: str) -> list[kb.Hit]:
        return await kb.search(self.pool, self.embedder, query)

    async def send(self, ticket_id: str, text: str) -> None:
        """The ticket id is the primary key: a second call for the same ticket changes nothing."""
        await self.rows("INSERT INTO replies (ticket_id, text) VALUES (%s, %s) ON CONFLICT DO NOTHING", ticket_id, text)

    def work_on(self, ticket_id: str) -> None:
        task = asyncio.create_task(self._work(ticket_id))
        self.running.add(task)
        task.add_done_callback(self.running.discard)

    async def _work(self, ticket_id: str) -> None:
        for pause in (5, 30, 120, None):
            try:
                async with self.locks[ticket_id], self.slots:
                    return await self.advance(ticket_id)
            except Exception as e:  # noqa: BLE001 - the model or the database is down
                log.error("ticket_failed", ticket=ticket_id, error=f"{type(e).__name__}: {e}"[:300], again_in_s=pause)
            if pause is None:
                return  # stays 'working'; the next start of the service tries again
            await asyncio.sleep(pause)

    async def advance(self, ticket_id: str) -> None:
        """Takes the ticket as far as it can go without a person, from wherever it is."""
        (t,) = await self.rows("SELECT * FROM tickets WHERE id=%s", ticket_id)
        config: Any = {"configurable": {"thread_id": ticket_id}}
        state = await self.graph.aget_state(config)
        if not state.values:
            await self.graph.ainvoke(new_state(t["id"], t["email"], t["subject"], t["body"]), config)
        elif state.interrupts and t["decision"]:
            await self.graph.ainvoke(Command(resume=t["decision"]), config)
        elif state.next and not state.interrupts:
            await self.graph.ainvoke(None, config)  # a process died in the middle
        end = (await self.graph.aget_state(config)).values.get("end")
        await self.rows("UPDATE tickets SET status=%s WHERE id=%s", end or "waiting", ticket_id)


def create_app(desk: Desk, secret: str, api_key: str) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await desk.start()
        yield
        await desk.stop()

    app = FastAPI(title="Support example", lifespan=lifespan)

    def person(request: Request) -> None:
        given = request.headers.get("authorization", "")
        if not hmac.compare_digest(given.encode(), f"Bearer {api_key}".encode()):
            raise HTTPException(401, "missing or wrong API key")

    @app.get("/healthz")
    async def healthz() -> dict[str, bool]:
        return {"ok": True}

    @app.post("/hook")
    async def hook(request: Request) -> JSONResponse:
        """Only stores the ticket. The model needs seconds, and Hookdrill should not wait for it."""
        body = await request.body()
        try:
            id_ = verify(SourceKind.standard, [secret], dict(request.headers), body).external_id
            data = TicketEvent.model_validate_json(body).data
        except SignatureError as e:
            raise HTTPException(401, str(e)) from e
        except (PayloadError, ValidationError) as e:
            raise HTTPException(422, "not a ticket") from e
        new = await desk.rows(
            """INSERT INTO tickets (id, email, subject, body) VALUES (%s,%s,%s,%s)
               ON CONFLICT DO NOTHING RETURNING id""",
            *(id_, data.customer_email, data.subject, data.body),
        )
        if new:
            desk.work_on(id_)
        return JSONResponse({"ok": True, "duplicate": not new})

    @app.get("/tickets", dependencies=[Depends(person)])
    async def tickets(status: str = "waiting") -> list[dict[str, Any]]:
        return await desk.rows(
            "SELECT id, email, subject, status, created_at FROM tickets WHERE status=%s ORDER BY created_at LIMIT 100",
            status,
        )

    @app.get("/tickets/{ticket_id}", dependencies=[Depends(person)])
    async def ticket(ticket_id: str) -> dict[str, Any]:
        found = await desk.rows(
            "SELECT t.*, r.text AS sent FROM tickets t LEFT JOIN replies r ON r.ticket_id=t.id WHERE t.id=%s", ticket_id
        )
        if not found:
            raise HTTPException(404, "no such ticket")
        s = await desk.graph.aget_state({"configurable": {"thread_id": ticket_id}})
        note, looked_up = s.values.get("reason"), s.values.get("log", [])
        results = numbers("\n".join(e["result"] for e in looked_up if e["ok"]))
        return {
            **found[0],
            "model": desk.model,
            "proposal": s.interrupts[0].value if s.interrupts else None,
            # The model wrote the note, and it may repeat what the ticket claims. Numbers in it that no lookup returned:
            "note": note,
            "unconfirmed": sorted(numbers(note or "") - results),
            "looked_up": looked_up,
            "steps": s.values.get("steps"),
            "cost_usd": s.values.get("cost_usd"),
        }

    @app.post("/tickets/{ticket_id}/decision", dependencies=[Depends(person)], status_code=202)
    async def decide(ticket_id: str, d: Decision) -> dict[str, bool]:
        """Changing the status and storing the decision is one statement: of two people who decide at the same moment
        only one is successful, and a crash right after it loses nothing."""
        done = await desk.rows(
            "UPDATE tickets SET status='working', decision=%s WHERE id=%s AND status='waiting' RETURNING id",
            *(Jsonb(d.model_dump()), ticket_id),
        )
        if not done:
            raise HTTPException(409, "this ticket is not waiting for a decision")
        desk.work_on(ticket_id)
        return {"ok": True}

    return app


async def main() -> None:
    import uvicorn

    env = os.environ
    pool = await open_pool(env["SUPPORT_DATABASE_URL"], 1, 10)
    embedder = kb.Embedder()
    log.info("articles", **await kb.sync(pool, embedder, kb.read_articles()))
    kind = env.get("HOOKDRILL_LLM_PROVIDER", "mock")
    model: Model = OfflineModel()
    if kind != "mock":
        model = make_model(
            kind,
            api_key=env.get("HOOKDRILL_LLM_API_KEY", ""),
            model=env.get("HOOKDRILL_LLM_MODEL", "claude-haiku-5-5"),
            timeout_s=30,
            base_url=env.get("HOOKDRILL_LLM_BASE_URL", ""),
        )
    app = create_app(Desk(pool, model, embedder), env["RECEIVER_SECRET"], env["SUPPORT_API_KEY"])
    await uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=9200, access_log=False)).serve()  # noqa: S104
    await pool.close()


if __name__ == "__main__":
    asyncio.run(main())

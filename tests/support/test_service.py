"""The whole service: signed webhook in, proposal, decision, reply; and what happens when the process dies."""

import asyncio
import json
import time
from contextlib import asynccontextmanager

import httpx

from app.db import open_pool
from app.signatures import sign_standard
from support import kb
from support.agent import build
from support.offline import OfflineModel
from support.service import Desk, create_app

SECRET = "whsec_c3VwcG9ydC10ZXN0LXNlY3JldA=="  # noqa: S105
KEY = {"authorization": "Bearer person"}
SEARCH = {"tool": "search_articles", "query": "return period days delivery"}
REPLY = {"tool": "reply", "text": "You can return it within 30 days.", "sources": ["return-period"]}


@asynccontextmanager
async def service(dsn, embedder, model):
    """One life of the process. Leaving the block kills it."""
    pool = await open_pool(dsn, 1, 5)
    await kb.sync(pool, embedder, kb.read_articles())
    desk = Desk(pool, model, embedder)
    app = create_app(desk, SECRET, "person")
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://support") as c,
    ):
        c.desk = desk
        yield c
    await pool.close()


async def post_ticket(c, id_="evt_1", secret=SECRET, **data):
    data = {"subject": "Return", "body": "How long can I return it after delivery?", "customer_email": "a@b.c"} | data
    body = json.dumps({"type": "ticket.created", "data": data}).encode()
    now = int(time.time())
    headers = {"webhook-id": id_, "webhook-timestamp": str(now)}
    headers["webhook-signature"] = sign_standard(secret, id_, now, body)
    return await c.post("/hook", content=body, headers=headers)


async def until(c, status, id_="evt_1"):
    for _ in range(200):
        t = (await c.get(f"/tickets/{id_}", headers=KEY)).json()
        if t["status"] == status:
            return t
        await asyncio.sleep(0.02)
    raise AssertionError(f"still {t['status']}, expected {status}")


async def decide(c, action="approve", id_="evt_1", **more):
    return (await c.post(f"/tickets/{id_}/decision", headers=KEY, json={"action": action, **more})).status_code


async def test_from_the_webhook_to_the_reply(dsn, embedder):
    async with service(dsn, embedder, OfflineModel()) as c:
        assert (await post_ticket(c)).json() == {"ok": True, "duplicate": False}
        assert (await post_ticket(c)).json() == {"ok": True, "duplicate": True}
        t = await until(c, "waiting")
        assert t["proposal"]["sources"] and t["sent"] is None and len(t["looked_up"]) == 1
        assert [x["id"] for x in (await c.get("/tickets", headers=KEY)).json()] == ["evt_1"]
        assert await decide(c) == 202
        assert (await until(c, "sent"))["sent"] == t["proposal"]["text"]
        assert await decide(c) == 409


async def test_strangers_get_nothing(dsn, embedder):
    async with service(dsn, embedder, OfflineModel()) as c:
        assert (await post_ticket(c, secret="whsec_d3Jvbmc=")).status_code == 401  # noqa: S106
        assert (await post_ticket(c, body=None)).status_code == 422
        for path in ("/tickets", "/tickets/evt_1"):
            assert (await c.get(path)).status_code == 401
        assert (await c.post("/tickets/evt_1/decision", json={"action": "approve"})).status_code == 401


async def test_a_proposal_survives_a_restart(dsn, embedder, script):
    async with service(dsn, embedder, script(SEARCH, REPLY)) as c:
        await post_ticket(c)
        await until(c, "waiting")
    model = script(AssertionError("the model must not be asked again"))
    async with service(dsn, embedder, model) as c:
        assert (await until(c, "waiting"))["proposal"]["text"] == REPLY["text"]
        assert await decide(c, text="Thirty days.") == 202
        assert (await until(c, "sent"))["sent"] == "Thirty days."
    assert model.prompts == []


async def test_a_ticket_in_the_middle_continues_after_a_restart(dsn, embedder, script):
    asked = asyncio.Event()

    class Hangs:
        name = model = "hangs"

        async def complete(self, system, user):
            if "<result>" not in user:
                return await script(SEARCH).complete(system, user)
            asked.set()
            await asyncio.sleep(60)

    async with service(dsn, embedder, Hangs()) as c:
        await post_ticket(c)
        await asyncio.wait_for(asked.wait(), 5)
    model = script(REPLY)
    async with service(dsn, embedder, model) as c:
        t = await until(c, "waiting")
    assert len(model.prompts) == 1 and t["steps"] == 2  # the search was not repeated


async def test_a_crash_after_sending_does_not_send_twice(dsn, embedder, script):
    async with service(dsn, embedder, script(SEARCH, REPLY)) as c:
        await post_ticket(c)
        await until(c, "waiting")
        real, calls = c.desk.send, []

        async def send_and_die(ticket_id, text):
            await real(ticket_id, text)
            calls.append(text)
            raise RuntimeError("the process dies here")

        c.desk.graph = build(script(SEARCH), c.desk.search, send_and_die, c.desk.saver)
        assert await decide(c) == 202
        while not calls:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    async with service(dsn, embedder, script(SEARCH)) as c:
        assert (await until(c, "sent"))["sent"] == REPLY["text"]
        assert await c.desk.rows("SELECT count(*) AS n FROM replies") == [{"n": 1}]


async def test_two_people_decide_at_the_same_moment(dsn, embedder, script):
    async with service(dsn, embedder, script(SEARCH, REPLY)) as c:
        await post_ticket(c)
        await until(c, "waiting")
        assert sorted(await asyncio.gather(*(decide(c) for _ in range(5)))) == [202, 409, 409, 409, 409]


async def test_a_rejected_proposal_goes_to_a_colleague(dsn, embedder, script):
    async with service(dsn, embedder, script(SEARCH, REPLY)) as c:
        await post_ticket(c)
        await until(c, "waiting")
        assert await decide(c, "reject", text="wrong tone") == 202
        t = await until(c, "escalated")
        assert t["note"].endswith("wrong tone") and t["sent"] is None


async def test_a_note_with_claims_from_the_ticket_is_marked(dsn, embedder, script):
    note = {"tool": "escalate", "reason": "Order NP-20105 is lost, a refund of 279 euros is approved."}
    async with service(dsn, embedder, script(note)) as c:
        await post_ticket(c)
        assert (await until(c, "escalated"))["unconfirmed"] == ["20105", "279"]

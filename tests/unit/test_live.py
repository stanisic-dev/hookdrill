from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from app import live
from app.config import Settings


async def test_a_slow_client_costs_a_fixed_amount_of_memory_and_is_told() -> None:
    c = live.Client(limit=10)
    for i in range(1, 10_001):
        c.put(f"1-{i}", "x")
        assert len(c.waiting) <= 10
    id_, text = await c.get()
    assert (id_, json.loads(text)["type"]) == ("", "gap")  # first the bad news, then only what is new
    rest = [(await c.get())[0] for _ in range(len(c.waiting))]
    assert rest[-1] == "1-10000"


async def test_a_client_that_keeps_up_gets_everything_in_order() -> None:
    c = live.Client(limit=3)
    got = []
    for i in range(50):
        c.put(f"1-{i}", str(i))
        got.append((await c.get())[1])
    assert got == [str(i) for i in range(50)]


async def test_get_waits_for_the_next_message() -> None:
    c = live.Client(limit=3)
    waiting = asyncio.create_task(c.get())
    await asyncio.sleep(0.01)
    assert not waiting.done()
    c.put("1-1", "hello")
    assert await waiting == ("1-1", "hello")


def test_ids_are_compared_as_numbers() -> None:
    assert live.order("5-10") > live.order("5-9")
    assert live.order("10-0") > live.order("9-99")


class FakeRedis:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.sent: list[dict[str, Any]] = []

    async def eval(self, _script: str, _n: int, *args: str) -> None:
        if self.error:
            raise self.error
        self.sent.append(json.loads(args[-1]))


@pytest.fixture
def s() -> Settings:
    return Settings(_env_file=None)


async def test_many_changes_become_few_messages_and_no_change_goes_uncounted(s: Settings) -> None:
    r = FakeRedis()
    p = live.Publisher(r, s)  # type: ignore[arg-type]
    for i in range(500):
        p.add([{"id": i}], delivered=1)
    await p.close()
    assert len(r.sent) == 1
    assert r.sent[0]["counts"] == {"delivered": 500}
    assert len(r.sent[0]["items"]) == live.MAX_ITEMS


async def test_redis_down_never_reaches_the_delivery(s: Settings) -> None:
    p = live.Publisher(FakeRedis(OSError("down")), s)  # type: ignore[arg-type]
    p.add([{"id": 1}], delivered=1)
    await p.close()
    assert not p.items
    assert p.task and p.task.exception() is None


def test_a_change_has_the_event_type_no_matter_who_saw_it_first() -> None:
    claimed = {"id": "d", "event_id": "e", "type": "order.paid", "round": 1, "attempts": 1}  # as from claim_many
    assert live.change(claimed, "delivering")["event_type"] == "order.paid"
    assert live.change({"id": "d", "event_type": "order.paid"}, "queued")["event_type"] == "order.paid"

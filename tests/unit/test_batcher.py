"""Group commit: nothing is lost, mixed up or confirmed too early."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

import pytest
from psycopg import DataError, OperationalError

from app.batcher import Batcher, Busy


class Db:
    def __init__(self, delay: float = 0.01) -> None:
        self.batches: list[list[int]] = []
        self.delay, self.now, self.peak = delay, 0, 0

    async def __call__(self, items: Sequence[int]) -> list[int]:
        self.now += 1
        self.peak = max(self.peak, self.now)
        self.batches.append(list(items))
        await asyncio.sleep(self.delay)
        self.now -= 1
        if -1 in items:
            raise DataError("bad value")
        if -2 in items:
            raise OperationalError("connection lost")
        return [i * 10 for i in items]


async def test_single_item_does_not_wait_and_busy_periods_are_grouped() -> None:
    db = Db()
    b = Batcher(db, max_items=50)
    assert await b.submit(1) == 10
    got = await asyncio.gather(*(b.submit(i) for i in range(120)))
    assert got == [i * 10 for i in range(120)]  # everybody gets their own answer
    assert [len(x) for x in db.batches] == [1, 50, 50, 20] and db.peak == 1


async def test_parallel_and_weight_limits() -> None:
    db = Db()
    b = Batcher(db, max_items=100, parallel=2, max_weight=10)
    await asyncio.gather(*(b.submit(i, weight=4) for i in range(9)), b.submit(9, weight=99))
    assert db.peak == 2 and max(len(x) for x in db.batches) == 2
    assert [9] in db.batches  # larger than the limit: goes alone instead of never


async def test_bad_item_fails_alone_but_a_lost_connection_fails_the_group() -> None:
    b = Batcher(Db(), max_items=10)
    got = await asyncio.gather(b.submit(1), b.submit(-1), b.submit(2), return_exceptions=True)
    assert got[0] == 10 and isinstance(got[1], DataError) and got[2] == 20
    got = await asyncio.gather(b.submit(1), b.submit(-2), return_exceptions=True)
    assert all(isinstance(g, OperationalError) for g in got)
    assert await b.submit(3) == 30  # and the batcher still works


async def test_an_item_that_comes_while_the_writer_is_leaving_is_not_forgotten() -> None:
    async def flush(items):
        return items

    b = Batcher(flush, max_items=10)
    for steps in range(6):  # hand in the second item 0 to 5 steps of the event loop after the first
        first = asyncio.create_task(b.submit(1))
        for _ in range(steps):
            await asyncio.sleep(0)
        async with asyncio.timeout(1):
            assert (await b.submit(2), await first) == (2, 1)


async def test_an_item_the_driver_cannot_encode_fails_alone() -> None:
    async def flush(items):
        return [len(x.encode()) for x in items]

    b = Batcher(flush, max_items=10)
    first = asyncio.create_task(b.submit("x"))
    await asyncio.sleep(0)
    got = await asyncio.gather(b.submit("a"), b.submit("\ud800"), b.submit("bb"), return_exceptions=True)
    assert (await first, got[0], got[2]) == (1, 1, 2) and isinstance(got[1], UnicodeEncodeError)


async def test_waiting_too_long_withdraws_the_item_but_a_running_write_is_awaited() -> None:
    db = Db(delay=0.2)
    b = Batcher(db, max_items=10)
    first = asyncio.create_task(b.submit(1, max_wait_s=0.05))
    await asyncio.sleep(0.01)
    with pytest.raises(Busy):
        await b.submit(2, max_wait_s=0.05)
    assert await first == 10  # took longer than 0.05 s, but it was already being written
    await b.close()
    assert db.batches == [[1]]  # item 2 was never written, so "not accepted" is true

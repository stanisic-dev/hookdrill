"""Group commit: many small writes share one database statement.

A commit is only safe after Postgres has flushed it to disk (fsync), and a disk does a limited number of flushes
per second. One commit per webhook makes that number the limit of the whole system. So callers hand in one
item each and wait, and everything that arrived while the previous statement was running goes into the next one:

    idle:  item -> its own statement, no extra waiting
    busy:  [item, item, item, ...] -> one statement, one fsync

There is no timer: the batch size follows the load by itself. A caller gets its answer only after ITS batch is
committed, so nothing is confirmed earlier than before.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field

from psycopg import DataError, IntegrityError


class Busy(Exception):
    """The item waited too long and was withdrawn before anything was written."""


@dataclass
class _Entry[I, O]:
    item: I
    weight: int
    taken: bool = False
    done: asyncio.Future[O] = field(default_factory=lambda: asyncio.get_running_loop().create_future())


class Batcher[I, O]:
    """`flush` gets a list of items and returns one result per item, in the same order."""

    def __init__(
        self,
        flush: Callable[[Sequence[I]], Awaitable[Sequence[O]]],
        max_items: int,
        parallel: int = 1,
        max_weight: int = 0,
    ) -> None:
        self.flush, self.max_items, self.parallel, self.max_weight = flush, max_items, parallel, max_weight
        self.waiting: deque[_Entry[I, O]] = deque()
        self.running: set[asyncio.Task[None]] = set()

    async def submit(self, item: I, weight: int = 0, max_wait_s: float | None = None) -> O:
        """`max_wait_s` limits only the time in the waiting line. Once the item is part of a statement we have to wait
        for the outcome: answering "not stored" about something that may still be committed would be a lie."""
        e: _Entry[I, O] = _Entry(item, weight)
        self.waiting.append(e)
        if len(self.running) < self.parallel:
            self.running.add(asyncio.create_task(self._drain()))
        try:
            if max_wait_s is not None:
                await asyncio.wait((e.done,), timeout=max_wait_s)
                if not e.done.done() and not e.taken:
                    raise Busy
            return await e.done
        finally:
            if not e.taken:  # timed out or cancelled in the line
                self.waiting.remove(e)

    def _take(self) -> list[_Entry[I, O]]:
        batch: list[_Entry[I, O]] = []
        weight = 0
        while self.waiting and len(batch) < self.max_items:
            weight += self.waiting[0].weight
            if batch and self.max_weight and weight > self.max_weight:
                break
            e = self.waiting.popleft()
            e.taken = True
            batch.append(e)
        return batch

    async def _drain(self) -> None:
        try:
            while batch := self._take():
                await self._run(batch)
        finally:
            # In the same step as the last look at the line. As a done callback it came one step later, and an item that
            # arrived in between saw a writer that had already gone home, and waited until somebody else came.
            if t := asyncio.current_task():
                self.running.discard(t)

    async def _run(self, batch: list[_Entry[I, O]]) -> None:
        try:
            results = await self.flush([e.item for e in batch])
            for e, r in zip(batch, results, strict=True):
                if not e.done.done():
                    e.done.set_result(r)
        except (DataError, IntegrityError, ValueError) as error:
            # One item that Postgres or the driver refuses must not take its neighbours down: try them one by one.
            if len(batch) > 1:
                for e in batch:
                    await self._run([e])
            else:
                self._fail(batch, error)
        except BaseException as error:
            self._fail(batch, error)
            if not isinstance(error, Exception):
                raise

    @staticmethod
    def _fail(batch: list[_Entry[I, O]], error: BaseException) -> None:
        for e in batch:
            if not e.done.done():
                e.done.set_exception(error)

    async def close(self) -> None:
        """Wait until everything handed in so far is written."""
        while self.running:
            await asyncio.wait(self.running)

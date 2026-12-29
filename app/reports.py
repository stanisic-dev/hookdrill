"""What the consumers of the event bus have collected: sums over time, and the audit log. Empty while the bus is off.

Both are a little behind: a delivery is finished first, and appears here a moment later (longer when the bus or the
consumer was down). For "is it delivered NOW?" ask /v1/deliveries."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request
from pydantic import AwareDatetime, BaseModel, Field

from .errors import ApiError
from .v1 import ERRORS, Limit, Read, fetch_page

router = APIRouter(prefix="/v1", tags=["reports"], responses=ERRORS)


class Sums(BaseModel):
    start: datetime
    source: str
    destination: str
    delivered: int
    dead: int
    attempts: int = Field(description="Requests that were needed. More than delivered + dead = there were retries")
    average_seconds: float = Field(description="From the arrival of the webhook until its delivery was finished")


class Report(BaseModel):
    bus: bool = Field(description="false: the event bus is off (HOOKDRILL_BUS_BROKERS), so nothing new is counted")
    items: list[Sums]


@router.get("/analytics", dependencies=[Read])
async def analytics(
    request: Request,
    start: Annotated[AwareDatetime | None, Query(description="Default: 24 hours before `end`")] = None,
    end: Annotated[AwareDatetime | None, Query(description="Default: now")] = None,
    step: Literal["minute", "hour", "day"] = "hour",
) -> Report:
    """Finished deliveries per time step, source and destination, oldest first. Days are UTC days."""
    end = end or datetime.now(UTC)
    start = start or end - timedelta(days=1)
    async with request.app.state.pool.connection() as c:
        cur = await c.execute(
            """SELECT date_trunc(%s, minute, 'UTC') AS start, source, destination, sum(delivered)::bigint AS delivered,
                      sum(dead)::bigint AS dead, sum(attempts)::bigint AS attempts,
                      sum(seconds) / sum(delivered + dead)::float8 AS average_seconds
               FROM analytics_minutes WHERE minute >= %s AND minute < %s
               GROUP BY 1, 2, 3 ORDER BY 1, 2, 3 LIMIT 5001""",
            (step, start, end),
        )
        rows = await cur.fetchall()
    if len(rows) > 5000:
        raise ApiError(422, "too_many_rows", "more than 5000 rows: choose a larger step or a shorter time")
    return Report(bus=bool(request.app.state.settings.bus_brokers), items=[Sums(**r) for r in rows])


class AuditEntry(BaseModel):
    id: UUID = Field(description="Id of the event on the bus")
    finished_at: datetime
    delivery_id: UUID
    source: str
    destination: str
    webhook_id: str = Field(description="The sender's id")
    webhook_type: str
    conversation: str
    status: Literal["delivered", "dead"]
    round: int
    attempts: int
    last_status: int | None
    error: str | None


class AuditPage(BaseModel):
    items: list[AuditEntry]
    next_cursor: str | None


@router.get("/audit", dependencies=[Read])
async def audit(
    request: Request,
    webhook_id: str | None = None,
    delivery_id: UUID | None = None,
    conversation: str | None = None,
    cursor: str | None = None,
    limit: Limit = 50,
) -> AuditPage:
    """One entry per finished delivery round, newest first. Entries stay when old events are deleted."""
    where = {"a.webhook_id=%s": webhook_id, "a.delivery_id=%s": delivery_id, "a.conversation=%s": conversation}
    columns = ", ".join(f"a.{f}" for f in AuditEntry.model_fields)
    rows, nxt = await fetch_page(
        request, f"SELECT {columns} FROM audit_log a", where, "a", "finished_at", cursor, limit
    )
    return AuditPage(items=[AuditEntry(**r) for r in rows], next_cursor=nxt)

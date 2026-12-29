"""REST API v1: configuration (sources, destinations, keys), inspection and replay."""

from __future__ import annotations

import base64
import binascii
import json
import secrets as pysecrets
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from psycopg.errors import UniqueViolation
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from . import auth, deliveries, egress, live, queue
from .auth import Scope, require
from .crypto import SecretBox
from .errors import ApiError, Problem
from .signatures import SourceKind, standard_key
from .telemetry import log

ERRORS: dict[int | str, dict[str, Any]] = {
    c: {"model": Problem, "description": d}
    for c, d in {
        401: "Missing or unknown API key",
        403: "The key lacks the needed scope",
        422: "Invalid request",
        429: "Rate limited, see Retry-After",
    }.items()
}
NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": Problem, "description": "Not found"}}
CONFLICT: dict[int | str, dict[str, Any]] = {409: {"model": Problem, "description": "Conflict"}}
router = APIRouter(prefix="/v1", responses=ERRORS)

Read = Depends(require(Scope.read))
Replay = Depends(require(Scope.replay))
Admin = Depends(require(Scope.admin))

Name = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$", description="Lower-case letters, digits, '-'")]
Secret = Annotated[str, Field(min_length=8, max_length=200)]
DeliveryStatus = Literal["pending", "queued", "delivering", "retrying", "delivered", "dead"]
Limit = Annotated[int, Query(ge=1, le=100)]


class In(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a misspelled field is an error, not silently ignored


# ------------------------------------------------------------------ keyset pagination
def encode_cursor(at: datetime, id_: UUID) -> str:
    return base64.urlsafe_b64encode(json.dumps([at.isoformat(), str(id_)]).encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        at, id_ = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        when = datetime.fromisoformat(at)
        if when.tzinfo is None:
            raise ValueError("no time zone")
        return when, UUID(id_)
    except (binascii.Error, ValueError, TypeError, AttributeError) as e:
        raise ApiError(422, "invalid_cursor", "cursor must be a next_cursor value from a previous answer") from e


async def fetch_page(
    request: Request,
    select: str,
    where: dict[str, Any],
    alias: str,
    column: str,
    cursor: str | None,
    limit: int,
) -> tuple[list[dict[str, Any]], str | None]:
    """Newest first. `where` maps fixed SQL conditions to values; conditions whose value is None are skipped.

    The cursor holds the last row we returned, and the next page asks for the rows after it. OFFSET 100000 would
    make Postgres read and throw away 100,000 rows, and rows arriving meanwhile would shift the pages;
    `(time, id) < (last time, last id)` jumps straight to the right place in the index."""
    active = [(sql, value) for sql, value in where.items() if value is not None]
    conditions, params = [sql for sql, _ in active], [value for _, value in active]
    if cursor:
        conditions.append(f"({alias}.{column}, {alias}.id) < (%s, %s)")
        params.extend(decode_cursor(cursor))
    sql = (
        f"{select} WHERE {' AND '.join(conditions) or 'true'} ORDER BY {alias}.{column} DESC, {alias}.id DESC LIMIT %s"
    )
    async with request.app.state.pool.connection() as c:
        cur = await c.execute(sql, (*params, limit + 1))  # one extra row tells whether there is a next page
        rows = await cur.fetchall()
    more, rows = len(rows) > limit, rows[:limit]
    return rows, encode_cursor(rows[-1][column], rows[-1]["id"]) if more else None


# ------------------------------------------------------------------ sources
class SourceIn(In):
    name: Name
    kind: SourceKind
    secret: Secret | None = Field(
        default=None,
        description="The provider's signing secret. Stripe and Shopify give you one. For the other kinds leave it "
        "out and Hookdrill creates one.",
    )
    destination_ids: list[UUID] = Field(default=[], max_length=20)


class SourcePatch(In):
    secret: Secret | None = Field(default=None, description="New secret; the current one stays valid as well")
    drop_old_secret: bool = Field(default=False, description="End a rotation: only the current secret is valid")
    destination_ids: list[UUID] | None = Field(default=None, max_length=20, description="Replaces the whole list")


class Source(BaseModel):
    id: UUID
    name: str
    kind: SourceKind
    webhook_path: str
    destination_ids: list[UUID]
    rotating_secret: bool = Field(description="True while the previous secret is still accepted")
    created_at: datetime


class SourceCreated(Source):
    secret: str = Field(description="Shown only in this answer")


SOURCE_SQL = """SELECT s.id, s.name, s.kind, '/webhooks/' || s.name AS webhook_path, s.created_at,
    s.secret_old IS NOT NULL AS rotating_secret,
    ARRAY(SELECT destination_id FROM routes r WHERE r.source_id=s.id ORDER BY 1) AS destination_ids FROM sources s"""


def new_secret() -> str:
    return "whsec_" + base64.b64encode(pysecrets.token_bytes(32)).decode()


def checked_standard(secret: str) -> str:
    try:
        ok = len(standard_key(secret)) >= 16
    except ValueError:
        ok = False
    if not ok:
        raise ApiError(422, "invalid_secret", "secret must be 'whsec_' + base64 of at least 16 bytes")
    return secret


async def current_secret(c: Any, box: SecretBox, source_id: UUID) -> str:
    cur = await c.execute("SELECT secret FROM sources WHERE id=%s FOR UPDATE", (source_id,))
    return box.decrypt((await cur.fetchone())["secret"])


async def set_routes(c: Any, source_id: UUID, ids: list[UUID]) -> None:
    unique = list(dict.fromkeys(ids))
    cur = await c.execute(
        "SELECT count(*) AS n FROM destinations WHERE id = ANY(%s) AND archived_at IS NULL", (unique,)
    )
    if (await cur.fetchone())["n"] != len(unique):
        raise ApiError(422, "unknown_destination", "destination_ids contains an unknown destination")
    await c.execute("DELETE FROM routes WHERE source_id=%s", (source_id,))
    await c.execute("INSERT INTO routes (source_id, destination_id) SELECT %s, unnest(%s::uuid[])", (source_id, unique))


async def one(request: Request, sql: str, *args: Any, params: dict[str, Any] | None = None) -> dict[str, Any]:
    async with request.app.state.pool.connection() as c:
        row = await (await c.execute(sql, params or args)).fetchone()
    if not row:
        raise ApiError(404, "not_found", "no such object")
    return dict(row)


@router.post("/sources", status_code=201, tags=["sources"], dependencies=[Admin], responses=CONFLICT)
async def create_source(body: SourceIn, request: Request) -> SourceCreated:
    if body.secret is None and body.kind in (SourceKind.stripe, SourceKind.shopify):
        raise ApiError(422, "secret_required", f"{body.kind} creates the secret; copy it from the {body.kind} settings")
    secret = body.secret or new_secret()
    if body.kind is SourceKind.standard:
        checked_standard(secret)
    st = request.app.state
    try:
        async with st.pool.connection() as c, c.transaction():
            cur = await c.execute(
                "INSERT INTO sources (name, kind, secret) VALUES (%s, %s, %s) RETURNING id",
                (body.name, body.kind, st.box.encrypt(secret)),
            )
            id_ = (await cur.fetchone())["id"]
            await set_routes(c, id_, body.destination_ids)
    except UniqueViolation as e:
        raise ApiError(409, "name_taken", f"a source named '{body.name}' already exists") from e
    return SourceCreated(**await one(request, SOURCE_SQL + " WHERE s.id=%s", id_), secret=secret)


@router.get("/sources", tags=["sources"], dependencies=[Read])
async def list_sources(request: Request) -> list[Source]:
    async with request.app.state.pool.connection() as c:
        cur = await c.execute(SOURCE_SQL + " WHERE s.archived_at IS NULL ORDER BY s.name")
        return [Source(**r) for r in await cur.fetchall()]


@router.get("/sources/{source_id}", tags=["sources"], dependencies=[Read], responses=NOT_FOUND)
async def get_source(source_id: UUID, request: Request) -> Source:
    return Source(**await one(request, SOURCE_SQL + " WHERE s.archived_at IS NULL AND s.id=%s", source_id))


@router.patch("/sources/{source_id}", tags=["sources"], dependencies=[Admin], responses=NOT_FOUND)
async def update_source(source_id: UUID, body: SourcePatch, request: Request) -> Source:
    """Changes are used by all API replicas within 3 seconds. After a new secret the old one stays valid, until you
    drop it or set another new one."""
    current = await get_source(source_id, request)
    if body.secret and body.drop_old_secret:
        raise ApiError(422, "invalid_request", "first set the new secret, then drop the old one in a second request")
    if body.secret and current.kind is SourceKind.standard:
        checked_standard(body.secret)
    st = request.app.state
    async with st.pool.connection() as c, c.transaction():
        if body.secret and body.secret != await current_secret(c, st.box, source_id):  # twice the same: nothing to do
            await c.execute(
                "UPDATE sources SET secret_old=secret, secret=%s WHERE id=%s", (st.box.encrypt(body.secret), source_id)
            )
        if body.drop_old_secret:
            await c.execute("UPDATE sources SET secret_old=NULL WHERE id=%s", (source_id,))
        if body.destination_ids is not None:
            await set_routes(c, source_id, body.destination_ids)
    st.sources.forget(current.name)
    return await get_source(source_id, request)


@router.delete("/sources/{source_id}", status_code=204, tags=["sources"], dependencies=[Admin], responses=NOT_FOUND)
async def delete_source(source_id: UUID, request: Request) -> Response:
    """Stops accepting webhooks. Stored events and deliveries stay visible."""
    await get_source(source_id, request)
    async with request.app.state.pool.connection() as c, c.transaction():
        await c.execute("DELETE FROM routes WHERE source_id=%s", (source_id,))
        await c.execute("UPDATE sources SET archived_at=now() WHERE id=%s", (source_id,))
    return Response(status_code=204)


# ------------------------------------------------------------------ destinations
class DestinationIn(In):
    name: Name
    kind: Literal["http", "triage"] = Field(
        default="http", description="http: POST to `url`. triage: the built-in example, an LLM reads a support ticket."
    )
    url: str | None = Field(default=None, max_length=2000)
    secret: Secret | None = Field(
        default=None, description="Signs outgoing requests ('whsec_' + base64). Created by Hookdrill if left out."
    )
    timeout_s: float = Field(default=15, ge=1, le=30)
    max_attempts: int = Field(default=12, ge=1, le=30)


class DestinationPatch(In):
    url: str | None = Field(default=None, max_length=2000)
    secret: Secret | None = None
    timeout_s: float | None = Field(default=None, ge=1, le=30)
    max_attempts: int | None = Field(default=None, ge=1, le=30)


class Destination(BaseModel):
    id: UUID
    name: str
    kind: str
    url: str | None
    timeout_s: float
    max_attempts: int
    created_at: datetime


class DestinationCreated(Destination):
    secret: str = Field(description="Shown only in this answer. The receiver uses it to check `webhook-signature`.")


DEST_SQL = "SELECT id, name, kind, url, timeout_s, max_attempts, created_at FROM destinations"


def checked_url(request: Request, url: str) -> str:
    try:
        egress.check_url(url, request.app.state.allow)
    except egress.BlockedDestination as e:
        raise ApiError(422, "url_not_allowed", str(e)) from e
    return url


@router.post("/destinations", status_code=201, tags=["destinations"], dependencies=[Admin], responses=CONFLICT)
async def create_destination(body: DestinationIn, request: Request) -> DestinationCreated:
    if (body.kind == "http") != (body.url is not None):
        raise ApiError(422, "invalid_request", "kind 'http' needs a url, other kinds must not have one")
    if body.url:
        checked_url(request, body.url)
    secret = checked_standard(body.secret or new_secret())
    st = request.app.state
    try:
        row = await one(
            request,
            "INSERT INTO destinations (name, kind, url, secret, timeout_s, max_attempts) VALUES (%s,%s,%s,%s,%s,%s) "
            "RETURNING *",
            body.name,
            body.kind,
            body.url,
            st.box.encrypt(secret),
            body.timeout_s,
            body.max_attempts,
        )
    except UniqueViolation as e:
        raise ApiError(409, "name_taken", f"a destination named '{body.name}' already exists") from e
    return DestinationCreated(**{**row, "secret": secret})


@router.get("/destinations", tags=["destinations"], dependencies=[Read])
async def list_destinations(request: Request) -> list[Destination]:
    async with request.app.state.pool.connection() as c:
        cur = await c.execute(DEST_SQL + " WHERE archived_at IS NULL ORDER BY name")
        return [Destination(**r) for r in await cur.fetchall()]


@router.get("/destinations/{destination_id}", tags=["destinations"], dependencies=[Read], responses=NOT_FOUND)
async def get_destination(destination_id: UUID, request: Request) -> Destination:
    return Destination(**await one(request, DEST_SQL + " WHERE archived_at IS NULL AND id=%s", destination_id))


@router.patch("/destinations/{destination_id}", tags=["destinations"], dependencies=[Admin], responses=NOT_FOUND)
async def update_destination(destination_id: UUID, body: DestinationPatch, request: Request) -> Destination:
    """Used from the next try on, also for deliveries that already wait for a retry."""
    current = await get_destination(destination_id, request)
    if body.url and current.kind != "http":
        raise ApiError(422, "invalid_request", "only kind 'http' has a url")
    if body.url:
        checked_url(request, body.url)
    secret = request.app.state.box.encrypt(checked_standard(body.secret)) if body.secret else None
    await one(
        request,
        "UPDATE destinations SET url=COALESCE(%s, url), secret=COALESCE(%s, secret), "
        "timeout_s=COALESCE(%s, timeout_s), max_attempts=COALESCE(%s, max_attempts) WHERE id=%s RETURNING id",
        body.url,
        secret,
        body.timeout_s,
        body.max_attempts,
        destination_id,
    )
    return await get_destination(destination_id, request)


@router.delete(
    "/destinations/{destination_id}", status_code=204, tags=["destinations"], dependencies=[Admin], responses=NOT_FOUND
)
async def delete_destination(destination_id: UUID, request: Request) -> Response:
    """Stops forwarding. Deliveries that still wait end as `dead`; the history stays visible."""
    await get_destination(destination_id, request)
    async with request.app.state.pool.connection() as c, c.transaction():
        await c.execute("DELETE FROM routes WHERE destination_id=%s", (destination_id,))
        await c.execute("UPDATE destinations SET archived_at=now() WHERE id=%s", (destination_id,))
    return Response(status_code=204)


# ------------------------------------------------------------------ events
class EventSummary(BaseModel):
    id: UUID
    source: str
    external_id: str
    type: str
    size_bytes: int
    received_at: datetime


class EventPage(BaseModel):
    items: list[EventSummary]
    next_cursor: str | None


class DeliverySummary(BaseModel):
    id: UUID
    event_id: UUID
    event_type: str
    source: str
    destination_id: UUID
    destination: str
    status: DeliveryStatus
    round: int = Field(description="1, plus 1 for every replay")
    attempts: int = Field(description="Tries in the current round")
    next_attempt_at: datetime | None
    last_status: int | None = Field(description="Last HTTP status from the destination")
    last_error: str | None
    created_at: datetime
    finished_at: datetime | None


class Event(EventSummary):
    headers: dict[str, str]
    body: str
    body_encoding: Literal["utf-8", "base64"]
    deliveries: list[DeliverySummary]


EVENT_SQL = """SELECT e.id, s.name AS source, e.external_id, e.type, octet_length(e.body) AS size_bytes, e.received_at
    FROM events e JOIN sources s ON s.id=e.source_id"""
DELIVERY_SQL = """SELECT d.id, d.event_id, e.type AS event_type, s.name AS source, d.destination_id,
    t.name AS destination, d.status, d.round, d.attempts, d.next_attempt_at, d.last_status, d.last_error,
    d.created_at, d.finished_at, d.result
    FROM deliveries d JOIN events e ON e.id=d.event_id JOIN sources s ON s.id=e.source_id
    JOIN destinations t ON t.id=d.destination_id"""


@router.get("/events", tags=["events"], dependencies=[Read])
async def list_events(
    request: Request,
    source: str | None = None,
    type: str | None = None,  # noqa: A002
    external_id: str | None = None,
    received_after: AwareDatetime | None = None,
    cursor: str | None = None,
    limit: Limit = 50,
) -> EventPage:
    where = {
        "s.name=%s": source,
        "e.type=%s": type,
        "e.external_id=%s": external_id,
        "e.received_at >= %s": received_after,
    }
    rows, nxt = await fetch_page(request, EVENT_SQL, where, "e", "received_at", cursor, limit)
    return EventPage(items=[EventSummary(**r) for r in rows], next_cursor=nxt)


@router.get("/events/{event_id}", tags=["events"], dependencies=[Read], responses=NOT_FOUND)
async def get_event(event_id: UUID, request: Request) -> Event:
    row = await one(request, EVENT_SQL.replace(" FROM", ", e.headers, e.body FROM", 1) + " WHERE e.id=%s", event_id)
    raw = bytes(row.pop("body"))
    try:
        text, encoding = raw.decode(), "utf-8"
    except UnicodeDecodeError:
        text, encoding = base64.b64encode(raw).decode(), "base64"
    async with request.app.state.pool.connection() as c:
        cur = await c.execute(DELIVERY_SQL + " WHERE d.event_id=%s ORDER BY t.name", (event_id,))
        found = [DeliverySummary(**r) for r in await cur.fetchall()]
    return Event.model_validate({**row, "body": text, "body_encoding": encoding, "deliveries": found})


# ------------------------------------------------------------------ deliveries
class DeliveryPage(BaseModel):
    items: list[DeliverySummary]
    next_cursor: str | None


class Attempt(BaseModel):
    round: int
    attempt: int
    outcome: Literal["started", "success", "failed", "abandoned", "late", "skipped"] = Field(
        description="started: running now. abandoned: the worker died, the request may have arrived. late: finished "
        "after another worker had taken over. skipped: nothing was sent."
    )
    worker: str
    status_code: int | None
    error: str | None
    response_body: str | None = Field(description="First 1024 bytes of the answer")
    started_at: datetime
    duration_ms: int | None


class Delivery(DeliverySummary):
    result: dict[str, Any] | None = Field(description="Only for kind 'triage'")
    history: list[Attempt] = Field(description="Every try of every round, oldest first (at most 200)")


@router.get("/deliveries", tags=["deliveries"], dependencies=[Read])
async def list_deliveries(
    request: Request,
    status: DeliveryStatus | None = None,
    source: str | None = None,
    destination_id: UUID | None = None,
    event_id: UUID | None = None,
    cursor: str | None = None,
    limit: Limit = 50,
) -> DeliveryPage:
    """`status=dead` is the dead-letter queue."""
    where = {
        "d.status=%s": status,
        "s.name=%s": source,
        "d.destination_id=%s": destination_id,
        "d.event_id=%s": event_id,
    }
    rows, nxt = await fetch_page(request, DELIVERY_SQL, where, "d", "created_at", cursor, limit)
    return DeliveryPage(items=[DeliverySummary(**r) for r in rows], next_cursor=nxt)


@router.get("/deliveries/{delivery_id}", tags=["deliveries"], dependencies=[Read], responses=NOT_FOUND)
async def get_delivery(delivery_id: UUID, request: Request) -> Delivery:
    row = await one(request, DELIVERY_SQL + " WHERE d.id=%s", delivery_id)
    async with request.app.state.pool.connection() as c:
        cur = await c.execute(
            "SELECT * FROM (SELECT * FROM delivery_attempts WHERE delivery_id=%s ORDER BY round DESC, attempt DESC "
            "LIMIT 200) a ORDER BY round, attempt",
            (delivery_id,),
        )
        history = [Attempt(**r) for r in await cur.fetchall()]
    return Delivery(**row, history=history)


class ReplayIn(In):
    """Which finished deliveries to send again. All given filters must match."""

    status: Literal["dead", "delivered"] = "dead"
    ids: list[UUID] | None = Field(default=None, min_length=1, max_length=1000)
    source: str | None = None
    destination_id: UUID | None = None
    event_type: str | None = None
    received_after: AwareDatetime | None = None
    received_before: AwareDatetime | None = None
    limit: int = Field(default=100, ge=1, le=1000, description="At most this many in one request, oldest first")
    dry_run: bool = Field(default=False, description="Only count, change nothing")


class ReplayOut(BaseModel):
    matched: int = Field(description="How many matched before this request")
    replayed: int
    delivery_ids: list[UUID]


async def start(request: Request, ids: list[str]) -> None:
    """If Redis is down now, the reconciler finds the 'pending' rows and enqueues them."""
    st = request.app.state
    if ids:
        try:
            await queue.enqueue(st.redis, st.settings.stream, ids)
            await deliveries.mark_queued(st.pool, ids)
        except Exception as e:  # noqa: BLE001
            log.error("enqueue.failed", replay=len(ids), error=str(e))


@router.post("/deliveries/replay", status_code=202, tags=["deliveries"], dependencies=[Replay])
async def replay_many(body: ReplayIn, request: Request) -> ReplayOut:
    """Send a group again, e.g. everything that died while a destination was down. Receivers get the same
    `webhook-id` as before, so one that remembers ids ignores events it already processed.
    To replay more than `limit` dead deliveries, repeat the request until `matched` is 0."""
    filters = {
        "d.id = ANY(%(ids)s)": body.ids,
        "e.source_id IN (SELECT id FROM sources WHERE name=%(source)s)": body.source,
        "d.destination_id=%(destination_id)s": body.destination_id,
        "e.type=%(event_type)s": body.event_type,
        "e.received_at >= %(received_after)s": body.received_after,
        "e.received_at < %(received_before)s": body.received_before,
    }
    active = [sql for sql, value in filters.items() if value is not None]
    if body.status == "delivered" and not active:
        raise ApiError(422, "filter_required", "replaying delivered events needs at least one filter")
    where = " AND ".join(["d.status=%(status)s", *active])
    params = body.model_dump(exclude={"limit", "dry_run"})
    row = await one(
        request,
        f"SELECT count(*) AS n FROM deliveries d JOIN events e ON e.id=d.event_id "  # noqa: S608
        f"JOIN destinations t ON t.id=d.destination_id WHERE t.archived_at IS NULL AND {where}",
        params=params,
    )
    ids = [] if body.dry_run else await deliveries.replay(request.app.state.pool, where, params, body.limit)
    await start(request, ids)
    return ReplayOut(matched=row["n"], replayed=len(ids), delivery_ids=[UUID(i) for i in ids])


@router.post(
    "/deliveries/{delivery_id}/replay",
    status_code=202,
    tags=["deliveries"],
    dependencies=[Replay],
    responses={**NOT_FOUND, **CONFLICT},
)
async def replay_one(delivery_id: UUID, request: Request) -> DeliverySummary:
    ids = await deliveries.replay(request.app.state.pool, "d.id=%(id)s", {"id": delivery_id}, 1)
    row = await one(request, DELIVERY_SQL + " WHERE d.id=%s", delivery_id)
    if not ids:
        raise ApiError(409, "not_replayable", f"the delivery is {row['status']}, or its destination was deleted")
    await start(request, ids)
    return DeliverySummary(**row)


# ------------------------------------------------------------------ stats and keys
class Stats(BaseModel):
    deliveries: dict[str, int]
    queue: dict[str, int]
    workers: list[dict[str, Any]] = Field(description="Name, state (alive or lost), deliveries in progress")


@router.get("/stats", tags=["stats"], dependencies=[Read])
async def stats(request: Request) -> Stats:
    st = request.app.state
    s = st.settings
    return Stats(
        deliveries=await deliveries.status_counts(st.pool),
        queue=await queue.backlog(st.redis, s.stream, s.group, s.retry_zset),
        workers=await live.workers(st.redis, s),
    )


class KeyIn(In):
    name: str = Field(min_length=1, max_length=100)
    scopes: list[Scope] = Field(min_length=1)


class Key(BaseModel):
    id: UUID
    name: str
    prefix: str
    scopes: list[Scope]
    created_at: datetime
    last_used_at: datetime | None


class KeyCreated(Key):
    key: str = Field(description="Shown only in this answer; only its hash is stored")


@router.post("/keys", status_code=201, tags=["keys"], dependencies=[Admin])
async def create_key(body: KeyIn, request: Request) -> KeyCreated:
    key = auth.new_key()
    row = await one(
        request,
        "INSERT INTO api_keys (name, prefix, key_hash, scopes) VALUES (%s, %s, %s, %s) RETURNING *",
        body.name,
        key[:8],
        auth.key_hash(key),
        sorted(set(body.scopes)),
    )
    return KeyCreated(**row, key=key)


@router.get("/keys", tags=["keys"], dependencies=[Admin])
async def list_keys(request: Request) -> list[Key]:
    async with request.app.state.pool.connection() as c:
        cur = await c.execute("SELECT * FROM api_keys WHERE revoked_at IS NULL ORDER BY created_at")
        return [Key(**r) for r in await cur.fetchall()]


@router.delete("/keys/{key_id}", status_code=204, tags=["keys"], dependencies=[Admin], responses=NOT_FOUND)
async def revoke_key(key_id: UUID, request: Request) -> Response:
    await one(request, "UPDATE api_keys SET revoked_at=now() WHERE id=%s AND revoked_at IS NULL RETURNING id", key_id)
    return Response(status_code=204)

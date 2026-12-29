"""REST API of the resilience simulator: start a run, read its report. The work is in simulator.py."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request
from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from . import db, egress, simulator
from .errors import ApiError
from .signatures import SourceKind
from .telemetry import log
from .v1 import CONFLICT, ERRORS, NOT_FOUND, Admin, In, Limit, Read, Secret, fetch_page, one

router = APIRouter(prefix="/v1/simulations", tags=["simulations"], responses=ERRORS)
Scenario = Literal[
    "valid",
    "burst",
    "duplicates",
    "out_of_order",
    "impatient",
    "broken_upload",
    "slow_upload",
    "bad_signature",
    "bad_content",
    "mass_replies",
    "calls",
    "receiver_500",
    "receiver_slow",
    "receiver_drops",
]


class SimulationIn(In):
    destination_id: UUID | None = Field(default=None, description="Test a saved destination: its url and its secret")
    url: str | None = Field(default=None, max_length=2000, description="Or any receiver: needs kind and secret too")
    kind: SourceKind = Field(default=SourceKind.standard, description="How the receiver expects requests to be signed")
    secret: Secret | None = Field(default=None, description="Used for this run and not stored")
    probe_url: str | None = Field(default=None, max_length=2000, description="GET: how often the work was done")
    control_url: str | None = Field(default=None, max_length=2000, description="POST: break the receiver on purpose")
    scenarios: list[Scenario] = Field(default=[], description="Empty = all")
    rate: int = Field(default=100, ge=1, le=simulator.LOCAL.rate, description="Events per second in the burst")
    count: int = Field(default=200, ge=1, le=5000, description="Events in the burst")


class Simulation(BaseModel):
    id: UUID
    url: str
    kind: SourceKind
    status: Literal["running", "passed", "unverified", "failed", "error"]
    report: dict[str, Any] | None = Field(description="Per scenario: status, why, and how to fix it")
    error: str | None
    created_at: datetime
    finished_at: datetime | None


class SimulationPage(BaseModel):
    items: list[Simulation]
    next_cursor: str | None


class ChallengeIn(In):
    url: str = Field(max_length=2000)


class Challenge(BaseModel):
    serve_at: str
    content: str


@router.post("/challenge", dependencies=[Admin])
async def challenge(body: ChallengeIn, request: Request) -> Challenge:
    """What a host must serve to prove that you control it. Not needed for hosts in HOOKDRILL_EGRESS_ALLOW."""
    checked(request, body.url)
    key = request.app.state.settings.encryption_key
    return Challenge(
        serve_at=simulator.origin(body.url) + simulator.CHALLENGE_PATH, content=simulator.challenge_token(key, body.url)
    )


def checked(request: Request, url: str) -> None:
    try:
        egress.check_url(url, request.app.state.allow)
    except egress.BlockedDestination as e:
        raise ApiError(422, "blocked_url", str(e)) from e


@router.post("", status_code=202, dependencies=[Admin], responses=CONFLICT | NOT_FOUND)
async def start(body: SimulationIn, request: Request) -> Simulation:
    """Starts a run in the background; read the report from GET /v1/simulations/{id}. One run at a time."""
    st = request.app.state
    if body.destination_id:
        if body.url or body.secret:
            raise ApiError(422, "invalid_request", "use either destination_id, or url and secret")
        sql = "SELECT url, secret FROM destinations WHERE archived_at IS NULL AND kind='http' AND id=%s"
        d = await one(request, sql, body.destination_id)
        url, kind, secret = d["url"], SourceKind.standard, st.box.decrypt(d["secret"])
    elif body.url and body.secret:
        url, kind, secret = body.url, body.kind, body.secret
    else:
        raise ApiError(422, "invalid_request", "destination_id is needed, or url and secret")
    for u in filter(None, (url, body.probe_url, body.control_url)):
        checked(request, u)
        if simulator.origin(u) != simulator.origin(url):
            raise ApiError(422, "invalid_request", "probe_url and control_url must be on the same host as the receiver")
    async with st.pool.connection() as c, c.transaction():
        # A run cannot take longer than MAX_SECONDS; what is older belongs to a process that died.
        await c.execute(
            "UPDATE simulations SET status='error', error='the process was stopped', finished_at=now() "
            "WHERE status='running' AND created_at < now() - make_interval(secs => %s)",
            (simulator.MAX_SECONDS + 60,),
        )
    try:
        row = await one(request, "INSERT INTO simulations (url, kind) VALUES (%s, %s) RETURNING *", url, kind)
    except UniqueViolation as e:
        raise ApiError(409, "already_running", "another simulation is running, try again when it is finished") from e
    options = body.model_dump(include={"probe_url", "control_url", "rate", "count"})
    task = asyncio.create_task(
        run(
            st.pool,
            row["id"],
            simulator.simulate(
                url,
                kind,
                secret,
                allow=st.allow,
                key=st.settings.encryption_key,
                only=body.scenarios,
                **options,
            ),
        )
    )
    st.simulations.add(task)
    task.add_done_callback(st.simulations.discard)
    return Simulation(**row)


async def run(pool: db.Pool, id_: UUID, work: Any) -> None:
    status, report, error = "error", None, None
    try:
        r: simulator.Report = await work
        status, report = r.status, Jsonb(r.as_dict())
    except (simulator.NotAllowed, egress.BlockedDestination, egress.NoConnection, ValueError) as e:
        error = str(e)
    except asyncio.CancelledError:
        error = "the process was stopped"
    except Exception as e:  # noqa: BLE001 - the row must not stay 'running'
        log.error("simulation.failed", id=str(id_), error=repr(e))
        error = f"internal error: {type(e).__name__}"
    async with pool.connection() as c:
        await c.execute(
            "UPDATE simulations SET status=%s, report=%s, error=%s, finished_at=now() WHERE id=%s AND status='running'",
            (status, report, error, id_),
        )


@router.get("", dependencies=[Read])
async def list_simulations(
    request: Request, cursor: Annotated[str | None, Query()] = None, limit: Limit = 20
) -> SimulationPage:
    rows, following = await fetch_page(request, "SELECT * FROM simulations s", {}, "s", "created_at", cursor, limit)
    return SimulationPage(items=[Simulation(**r) for r in rows], next_cursor=following)


@router.get("/{simulation_id}", dependencies=[Read], responses=NOT_FOUND)
async def get_simulation(simulation_id: UUID, request: Request) -> Simulation:
    return Simulation(**await one(request, "SELECT * FROM simulations WHERE id=%s", simulation_id))

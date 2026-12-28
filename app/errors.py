"""Every error has the same shape: RFC 9457 "problem details", content type application/problem+json.

{"type": "about:blank", "title": "Conflict", "status": 409, "code": "delivery_in_progress", "detail": "..."}
`code` is stable and meant for programs, `detail` is meant for people."""

from __future__ import annotations

from http import HTTPStatus
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout
from pydantic import BaseModel
from starlette.exceptions import HTTPException


class Problem(BaseModel):
    type: str = "about:blank"
    title: str
    status: int
    code: str
    detail: str
    errors: list[dict[str, Any]] | None = None


class ApiError(Exception):
    def __init__(self, status: int, code: str, detail: str, headers: dict[str, str] | None = None) -> None:
        super().__init__(detail)
        self.status, self.code, self.detail, self.headers = status, code, detail, headers


def problem(
    status: int,
    code: str,
    detail: str,
    headers: dict[str, str] | None = None,
    errors: list[dict[str, Any]] | None = None,
) -> JSONResponse:
    p = Problem(title=HTTPStatus(status).phrase, status=status, code=code, detail=detail, errors=errors)
    return JSONResponse(p.model_dump(exclude_none=True), status, headers=headers, media_type="application/problem+json")


def install(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def api_error(_: Request, e: ApiError) -> JSONResponse:
        return problem(e.status, e.code, e.detail, e.headers)

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, e: RequestValidationError) -> JSONResponse:
        # The rejected input is not echoed back: it can contain a secret.
        errors = [{"field": ".".join(str(p) for p in x["loc"]), "message": x["msg"]} for x in e.errors()]
        return problem(422, "invalid_request", "one or more fields are not valid", errors=errors)

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, e: HTTPException) -> JSONResponse:
        code = HTTPStatus(e.status_code).phrase.lower().replace(" ", "_")
        return problem(e.status_code, code, str(e.detail), dict(e.headers) if e.headers else None)

    @app.exception_handler(PoolTimeout)
    async def database_busy(_: Request, __: PoolTimeout) -> JSONResponse:
        return problem(503, "busy", "the database is busy, retry later", {"Retry-After": "2"})

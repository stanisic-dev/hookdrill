"""API keys, permissions and the rate limit for the REST API.

A key is "hkd_" + 32 random bytes. Only its SHA-256 is stored. A slow password hash (bcrypt, argon2) would add
nothing: those exist to slow down guessing of short human passwords, and 256 random bits cannot be guessed."""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Any

from fastapi import Depends, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from redis.asyncio import Redis
from redis.exceptions import RedisError

from . import metrics
from .db import Pool
from .errors import ApiError
from .telemetry import log


class Scope(StrEnum):
    read = "read"  # look at events, deliveries, configuration
    replay = "replay"  # send deliveries again
    admin = "admin"  # everything, including configuration and keys


@dataclass(frozen=True)
class Caller:
    key_id: str
    scopes: frozenset[str]

    def may(self, scope: Scope) -> bool:
        return scope in self.scopes or Scope.admin in self.scopes


def new_key() -> str:
    return "hkd_" + secrets.token_urlsafe(32)


def key_hash(key: str) -> bytes:
    return hashlib.sha256(key.encode()).digest()


async def ensure_bootstrap_key(pool: Pool, key: str) -> None:
    """The first admin key comes from the environment, so there is a way in on a fresh database."""
    if not key:
        return
    async with pool.connection() as c:
        await c.execute(
            "INSERT INTO api_keys (name, prefix, key_hash, scopes) VALUES ('bootstrap', %s, %s, '{admin}') "
            "ON CONFLICT (key_hash) DO NOTHING",
            (key[:8], key_hash(key)),
        )


# Token bucket: a bucket holds up to `burst` tokens and refills at `rate` per second; a request takes one.
# As a Lua script it runs atomically in Redis, so all API replicas share one correct count, on Redis's clock.
TOKEN_BUCKET_LUA = """
local rate, burst = tonumber(ARGV[1]), tonumber(ARGV[2])
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1e6
local b = redis.call('HMGET', KEYS[1], 'tokens', 'at')
local tokens = math.min(burst, (tonumber(b[1]) or burst) + (now - (tonumber(b[2]) or now)) * rate)
local ok = tokens >= 1
if ok then tokens = tokens - 1 end
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'at', tostring(now))
redis.call('EXPIRE', KEYS[1], math.ceil(burst / rate) + 1)
return {ok and 1 or 0, math.floor(tokens), ok and 0 or math.ceil((1 - tokens) / rate)}
"""


async def take_token(r: Redis, key: str, rate: float, burst: int) -> tuple[bool, int, int]:
    """Returns (allowed, tokens left, seconds until the next token)."""
    ok, left, wait = await r.eval(TOKEN_BUCKET_LUA, 1, key, repr(rate), str(burst))
    return bool(ok), int(left), int(wait)


async def find_key(pool: Pool, key: str) -> Caller | None:
    async with pool.connection() as c:
        cur = await c.execute(
            """WITH k AS (SELECT id, scopes, last_used_at FROM api_keys
                          WHERE key_hash=%s AND revoked_at IS NULL),
                    u AS (UPDATE api_keys a SET last_used_at=now() FROM k
                          WHERE a.id=k.id
                            AND (k.last_used_at IS NULL OR k.last_used_at < now() - interval '1 minute'))
               SELECT id, scopes FROM k""",
            (key_hash(key),),
        )
        row = await cur.fetchone()
    return Caller(str(row["id"]), frozenset(row["scopes"])) if row else None


bearer = HTTPBearer(auto_error=False, description="API key: `Authorization: Bearer hkd_...`")


def require(scope: Scope) -> Callable[..., Awaitable[Caller]]:
    async def check(
        request: Request, response: Response, cred: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
    ) -> Caller:
        st: Any = request.app.state
        caller = await find_key(st.pool, cred.credentials) if cred else None
        if not caller:
            metrics.api_requests.labels("unauthorized").inc()
            raise ApiError(401, "unauthorized", "missing, unknown or revoked API key", {"WWW-Authenticate": "Bearer"})

        s = st.settings
        try:
            ok, left, wait = await take_token(
                st.redis, f"hookdrill:rl:{caller.key_id}", s.rate_limit_per_s, s.rate_limit_burst
            )
        except (RedisError, OSError) as e:
            # Fail open: while Redis is down, looking at deliveries matters more than an exact limit.
            log.error("ratelimit.unavailable", error=str(e))
        else:
            response.headers["X-RateLimit-Limit"] = str(s.rate_limit_burst)
            response.headers["X-RateLimit-Remaining"] = str(left)
            if not ok:
                metrics.api_requests.labels("rate_limited").inc()
                raise ApiError(
                    429,
                    "rate_limited",
                    f"too many requests, retry in {wait} s",
                    {
                        "Retry-After": str(wait),
                        "X-RateLimit-Limit": str(s.rate_limit_burst),
                        "X-RateLimit-Remaining": "0",
                    },
                )

        if not caller.may(scope):
            metrics.api_requests.labels("forbidden").inc()
            raise ApiError(403, "forbidden", f"this API key does not have the '{scope}' scope")
        metrics.api_requests.labels("ok").inc()
        return caller

    return check

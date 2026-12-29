"""make connect: one command connects a sender with an application, and its advice fits the problem."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from app import connect, ingest

from .conftest import Env

SECRET = "whsec_Y29ubmVjdC1pbnRlZ3JhdGlvbi10ZXN0LXNlY3JldA=="  # noqa: S105


class Client:
    """connect() is an ordinary blocking program; here it runs in a thread and talks to the API in this process."""

    def __init__(self, env: Env) -> None:
        self.env, self.loop = env, asyncio.get_running_loop()

    def request(self, method: str, path: str, **kw: Any) -> httpx.Response:
        return asyncio.run_coroutine_threadsafe(self.env.http.request(method, path, **kw), self.loop).result(20)


async def run(env: Env, *args: Any) -> int:
    return await asyncio.to_thread(connect.connect, Client(env), *args)  # type: ignore[arg-type]


async def test_connects_and_reports_success(env: Env, receiver, running, capsys):
    running(env.worker(env.http_consumer()))
    base = await receiver(SECRET)
    assert await run(env, "github", f"{base}/hook", "github", None, SECRET) == 0
    out = capsys.readouterr().out
    secret = next(line.split()[1] for line in out.splitlines() if line.startswith("  secret  "))
    assert "/webhooks/github" in out and "WORKS" in out and len(secret) >= 32 and SECRET not in out

    # Again, with another address: the sender keeps its URL and secret, only the destination moves.
    before = await env.call("GET", "/sources", 200)
    assert await run(env, "github", f"{base}/nothing-here", "github") == 1
    out = capsys.readouterr().out
    assert "NOT YET" in out and "nothing at this path" in out and "enter it at the sender" not in out
    after = await env.call("GET", "/sources", 200)
    assert [s["id"] for s in before] == [s["id"] for s in after]
    destinations = await env.call("GET", "/destinations", 200)
    assert [d["url"] for d in destinations] == [f"{base}/nothing-here"]


async def test_a_new_secret_that_another_process_has_not_seen_yet(env: Env, receiver, running, capsys, monkeypatch):
    running(env.worker(env.http_consumer()))
    base = await receiver(SECRET)
    assert await run(env, "stripe", f"{base}/hook", "stripe", "whsec_one", SECRET) == 0
    monkeypatch.setattr(ingest.SourceCache, "forget", lambda *_: None)  # as if another process had made the change
    assert await run(env, "stripe", f"{base}/hook", "stripe", "whsec_two", SECRET) == 0
    assert "WORKS" in capsys.readouterr().out


async def test_problems_the_user_can_solve(env: Env, running, capsys):
    running(env.worker(env.http_consumer()))
    cases = [
        (("stripe", "http://localhost:1/x", "s1"), "SECRET="),
        (("gitlab", "http://localhost:1/x", "s2"), "KIND must be one of"),
        (("github", "", "s3"), "URL is missing"),
        (("github", "http://10.1.2.3/x", "s4"), "HOOKDRILL_EGRESS_ALLOW"),
    ]
    for args, expected in cases:
        with pytest.raises(connect.Problem, match=expected):
            await run(env, *args)
    assert await env.call("GET", "/sources", 200) == []  # nothing half finished is left behind

    assert await run(env, "generic", "http://localhost:1/x", "s5") == 1
    assert "Nothing answered in time" in capsys.readouterr().out
    with pytest.raises(connect.Problem, match="choose another NAME"):
        await run(env, "github", "http://localhost:1/x", "s5")


async def test_no_worker(env: Env, monkeypatch):
    monkeypatch.setattr(connect.time, "sleep", lambda s: None)
    with pytest.raises(connect.Problem, match="no worker"):
        await run(env, "generic", "http://localhost:1/x", "alone")


@pytest.mark.parametrize(
    ("url", "status", "error", "advice"),
    [
        ("http://a/x", 301, "HTTP 301", "redirect"),
        ("http://a/x", 401, "HTTP 401", "right secret"),
        ("http://a/x", 405, "HTTP 405", "does not accept POST"),
        ("http://a/x", 500, "HTTP 500", "Look at its log"),
        ("http://my-ap:3000/x", None, "cannot resolve my-ap", "docker network connect"),
        ("http://host.docker.internal:3000/x", None, "no answer within 15 s", "0.0.0.0"),
    ],
)
def test_advice(url, status, error, advice):
    assert advice in connect.explain(url, status, error)

"""The simulator is only useful if a good receiver passes and every kind of mistake is found by the right scenario."""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
import pytest_asyncio
import uvicorn

from app import simulator
from app.egress import Allow, BlockedDestination
from app.receiver import TestReceiver
from app.signatures import PayloadError, SignatureError, SourceKind, verify
from app.simulator import SCENARIOS, Limits, NotAllowed, Report, simulate

SECRET = "simulator-test-secret"  # noqa: S105
KEY = "private-key-behind-the-ownership-token"
Serve = Callable[[Any], Awaitable[str]]


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(simulator, "QUIET_S", 0.4)


@pytest_asyncio.fixture
async def serve() -> AsyncIterator[Serve]:
    running = []

    async def start(app: Any) -> str:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="critical", lifespan="off"))
        running.append((server, asyncio.create_task(server.serve([sock]))))
        while not server.started:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
        return f"http://localhost:{sock.getsockname()[1]}"

    yield start
    for server, task in running:
        server.should_exit = server.force_exit = True
        await task


async def simulate_all(base: str, *only: str, kind: SourceKind = SourceKind.generic, **kw: Any) -> Report:
    kw = {"probe_url": f"{base}/effects", "control_url": f"{base}/fail", "count": 40, "rate": 200} | kw
    return await simulate(f"{base}/hook", kind, SECRET, allow=Allow("localhost"), key=KEY, only=only, **kw)


def by_name(report: Report) -> dict[str, simulator.Result]:
    return {r.scenario: r for r in report.results}


async def test_a_good_receiver_passes_everything(serve):
    report = await simulate_all(await serve(TestReceiver(SECRET, SourceKind.generic)))
    assert [r.scenario for r in report.results] == list(SCENARIOS)
    assert {r.scenario: r.why for r in report.results if r.status != "passed"} == {}
    assert report.status == "passed"


@pytest.mark.parametrize("kind", [SourceKind.github, SourceKind.stripe, SourceKind.shopify])
async def test_requests_are_signed_like_the_provider_does(serve, kind):
    report = await simulate_all(await serve(TestReceiver(SECRET, kind)), "bad_signature", "duplicates", kind=kind)
    assert {r.status for r in report.results} == {"passed"}, report.text()


class Naive:
    """A receiver as people often write it, with the mistakes that are switched on."""

    def __init__(self, *mistakes: str) -> None:
        self.mistakes = set(mistakes)
        self.effects: dict[str, int] = {}
        self.latest: dict[str, int] = {}

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        body = b""
        while (m := await receive())["type"] == "http.request":
            body += m.get("body", b"")
            if not m.get("more_body"):
                break
        else:
            return
        if scope["path"] == "/effects":
            seen = {"effects": self.effects}
            if "says nothing about versions" not in self.mistakes:
                seen["latest"] = self.latest
            answer = json.dumps(seen).encode()
            return await self.answer(send, 200, answer)
        headers = {k.decode(): v.decode() for k, v in scope["headers"]}
        await self.answer(send, *self.hook(headers, body))

    def hook(self, headers: dict[str, str], body: bytes) -> tuple[int, bytes]:
        if "small body limit" in self.mistakes and len(body) > 100_000:
            return 413, b""
        if "no signature check" not in self.mistakes:
            try:
                verify(SourceKind.generic, [SECRET], headers, body)
            except SignatureError:
                return 401, b""
            except PayloadError:
                return 422, b""
        try:
            event = json.loads(body)
            id_, data = event["id"], event["data"]
            data.get("object_id")
        except (ValueError, KeyError, AttributeError):
            return 500 if "exception on odd content" in self.mistakes else 422, b""
        if id_ in self.effects and "no memory" not in self.mistakes:
            return 409 if "duplicate is an error" in self.mistakes else 200, b""
        if "answers before storing" in self.mistakes and id_.endswith("7"):
            return 200, b""  # the process died before the work was done
        self.effects[id_] = self.effects.get(id_, 0) + 1
        if "version" in data:
            v = data["version"]
            newest = v if "last one wins" in self.mistakes else max(v, self.latest.get(data["object_id"], 0))
            self.latest[data["object_id"]] = newest
        return 200, b""

    @staticmethod
    async def answer(send: Any, status: int, body: bytes) -> None:
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": body})


@pytest.mark.parametrize(
    ("mistake", "scenario", "expected"),
    [
        ("no memory", "duplicates", "more than once"),
        ("duplicate is an error", "duplicates", "HTTP 409"),
        ("no signature check", "bad_signature", "ACCEPTED"),
        ("last one wins", "out_of_order", "ended with version 2"),
        ("exception on odd content", "bad_content", "HTTP 500"),
        ("small body limit", "calls", "HTTP 413"),
        ("answers before storing", "burst", "not done"),
    ],
)
async def test_every_mistake_is_found_by_its_scenario(serve, mistake, scenario, expected):
    bases = await serve(Naive()), await serve(Naive(mistake))
    good, bad = map(by_name, await asyncio.gather(*(simulate_all(b, scenario, control_url=None) for b in bases)))
    assert good[scenario].status == "passed", good[scenario]
    assert bad["valid"].status == "passed"
    assert bad[scenario].status == "failed" and expected in bad[scenario].why and bad[scenario].fix, bad[scenario]


async def test_what_cannot_be_seen_is_unverified_and_never_passed(serve):
    base = await serve(Naive("no memory"))
    report = await simulate_all(base, "duplicates", "out_of_order", "receiver_500", probe_url=None, control_url=None)
    status = {r.scenario: r.status for r in report.results}
    assert status == {
        "valid": "passed",
        "duplicates": "unverified",
        "out_of_order": "unverified",
        "receiver_500": "skipped",
    }


class Slow(Naive):
    """Answers at once and works later from a queue, without looking whether it has done the event before."""

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["method"] != "POST":
            return await super().__call__(scope, receive, send)
        body = b""
        while (m := await receive()).get("more_body") or m.get("body"):
            body += m.get("body", b"")
            if not m.get("more_body"):
                break
        id_ = json.loads(body)["id"]
        self.jobs = getattr(self, "jobs", 0) + 1
        asyncio.get_running_loop().call_later(
            0.1 * self.jobs, lambda: self.effects.__setitem__(id_, self.effects.get(id_, 0) + 1)
        )
        await self.answer(send, 200, b"")


async def test_work_that_is_repeated_later_is_found(serve):
    report = await simulate_all(await serve(Slow()), "duplicates", control_url=None)
    assert "more than once" in by_name(report)["duplicates"].why, report.text()


async def test_unverified_is_not_a_pass(serve, monkeypatch, capsys):
    base = await serve(Naive("no memory"))
    report = await simulate_all(base, "duplicates", probe_url=None, control_url=None)
    assert report.status == "unverified" and "not a pass" in report.text()

    async def fake(*_: Any, **__: Any) -> Report:
        return report

    monkeypatch.setattr(simulator, "simulate", fake)
    monkeypatch.setenv("HOOKDRILL_SIM_SECRET", SECRET)
    for extra, code in (([], 3), (["--allow-unverified"], 0)):
        monkeypatch.setattr("sys.argv", ["hookdrill-sim", "--url", base, *extra])
        assert await asyncio.to_thread(simulator.main) == code


async def test_a_probe_without_versions_is_not_a_failure(serve):
    base = await serve(Naive("says nothing about versions"))
    report = await simulate_all(base, "duplicates", "out_of_order", control_url=None)
    assert by_name(report)["duplicates"].status == "passed"
    assert by_name(report)["out_of_order"].status == "unverified", report.text()


async def test_wrong_secret_stops_the_run_after_one_request(serve):
    report = await simulate_all(await serve(TestReceiver("something else", SourceKind.generic)))
    assert report.status == "failed" and report.requests == 1 and "HTTP 401" in report.results[0].why
    assert {r.status for r in report.results[1:]} == {"skipped"}


# ------------------------------------------------------------------ who may be tested
class Host(TestReceiver):
    """A receiver on a "public" host that may serve the ownership token."""

    def __init__(self, token: str = "") -> None:
        super().__init__(SECRET, SourceKind.generic)
        self.token, self.paths = token, list[str]()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        self.paths.append(scope["path"])
        if scope["path"] == simulator.CHALLENGE_PATH:
            return await Naive.answer(send, 200, self.token.encode())
        await super().__call__(scope, receive, send)


async def test_a_burst_that_is_accepted_slowly_says_so(serve, monkeypatch):
    base = await serve(TestReceiver(SECRET, SourceKind.generic))
    assert "SLOW" not in by_name(await simulate_all(base, "burst"))["burst"].why
    monkeypatch.setattr(simulator, "SLOW_MS", 0)
    assert "SLOW: GitHub" in by_name(await simulate_all(base, "burst"))["burst"].why


async def test_a_public_host_must_prove_ownership_before_anything_is_sent(serve, monkeypatch):
    monkeypatch.setattr(simulator, "is_public", lambda address: True)
    monkeypatch.setattr(simulator, "PROVEN", Limits(rate=100, requests=60, parallel=3))
    host = Host("hookdrill-this-is-not-the-token")
    base = await serve(host)
    with pytest.raises(NotAllowed, match="prove that you control localhost") as e:
        await simulate_all(base, "burst")
    assert host.paths == [simulator.CHALLENGE_PATH]  # not a single webhook

    host.token = simulator.challenge_token(KEY, base)
    assert host.token in str(e.value)  # the message says what to do
    host.paths.clear()
    report = await simulate_all(base, "burst", "mass_replies", "calls", "duplicates", count=5000, rate=5000)
    assert report.requests <= 60 and host.paths.count("/hook") <= 60  # the hard limit holds for the whole run
    assert "the limit for this target" in report.text() and report.status == "unverified"


async def test_looking_inside_counts_as_well(serve, monkeypatch):
    """probe_url and control_url are requests to somebody's host like all the others."""
    monkeypatch.setattr(simulator, "is_public", lambda address: True)
    monkeypatch.setattr(simulator, "PROVEN", Limits(rate=100, requests=40, parallel=3))
    monkeypatch.setenv("HOOKDRILL_ENCRYPTION_KEY", KEY)
    host = Host("")
    base = await serve(host)
    host.token = simulator.challenge_token(KEY, base)
    report = await simulate_all(base, "valid", "duplicates", "impatient", "out_of_order", probe_url=base + "/effects")
    asked = [p for p in host.paths if p != simulator.CHALLENGE_PATH]
    assert "/effects" in asked and len(asked) == report.requests <= 40


async def test_without_a_home_directory_only_local_targets_work(serve, monkeypatch, tmp_path):
    """`make simulate` runs in a container whose user has no home directory."""
    monkeypatch.delenv("HOOKDRILL_ENCRYPTION_KEY", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "missing"))
    assert simulator.own_key() == ""
    host = Host()
    base = await serve(host)
    monkeypatch.setattr(simulator, "is_public", lambda address: True)
    with pytest.raises(NotAllowed, match="HOOKDRILL_ENCRYPTION_KEY"):
        await simulate(f"{base}/hook", SourceKind.generic, SECRET, allow=Allow("localhost"), key="", only=["valid"])
    assert host.paths == []


def test_the_token_belongs_to_one_host_and_one_key():
    tokens = {
        simulator.challenge_token(k, u)
        for k in ("a", "b")
        for u in ("https://a.com/x", "https://b.com/x", "http://a.com/x", "https://a.com:444/x")
    }
    assert len(tokens) == 8
    assert simulator.challenge_token("a", "https://A.com/x") == simulator.challenge_token("a", "https://a.com/other")


@pytest.mark.parametrize("url", ["http://127.0.0.1:1/x", "https://10.0.0.1/x", "http://169.254.169.254/x"])
async def test_private_addresses_outside_the_allow_list_are_refused(url):
    with pytest.raises(BlockedDestination):
        await simulate(url, SourceKind.generic, SECRET, allow=Allow("localhost"), key=KEY)


async def test_probe_and_control_cannot_point_to_another_host(serve):
    base = await serve(TestReceiver(SECRET, SourceKind.generic))
    with pytest.raises(NotAllowed, match="same host"):
        await simulate_all(base, probe_url="http://localhost:1/effects")


async def test_the_rate_limit_holds(serve, monkeypatch):
    monkeypatch.setattr(simulator, "LOCAL", Limits(rate=50, requests=1000, parallel=50))
    report = await simulate_all(await serve(TestReceiver(SECRET, SourceKind.generic)), "burst", count=50, rate=5000)
    assert report.seconds >= 0.9  # 51 requests at 50 per second


async def test_command_line(serve, monkeypatch, capsys):
    base = await serve(TestReceiver(SECRET, SourceKind.generic))
    bad = await serve(Naive("no signature check"))

    def cli(*args: str) -> int:
        monkeypatch.setattr("sys.argv", ["hookdrill-sim", *args])
        return simulator.main()

    monkeypatch.setenv("HOOKDRILL_ENCRYPTION_KEY", KEY)
    assert await asyncio.to_thread(cli, "--url", f"{base}/hook") == 2  # no secret in the environment
    monkeypatch.setenv("HOOKDRILL_SIM_SECRET", SECRET)
    assert await asyncio.to_thread(cli, "--url", f"{base}/hook", "--only", "bad_signature") == 0
    assert await asyncio.to_thread(cli, "--url", f"{bad}/hook", "--only", "bad_signature", "--json") == 1
    out = capsys.readouterr().out
    assert json.loads(out[out.index("{") :])["results"][1]["status"] == "failed" and SECRET not in out
    assert await asyncio.to_thread(cli, "--url", "https://10.0.0.1/hook") == 2

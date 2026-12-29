"""Does YOUR webhook receiver survive what really happens? Sends signed webhooks the way providers do on a bad day
and explains what went wrong.

    hookdrill-sim --url http://localhost:3000/webhooks --kind github          (secret in HOOKDRILL_SIM_SECRET)

This is a test tool, not a load cannon:
- an address on this machine or in a network the operator allowed can be tested at once;
- any other host must first prove that you control it: it has to serve a token, checked before every run;
- there are hard limits on rate, number of requests and time, and they are much lower for such hosts;
- other private addresses are refused, and the address is fixed after the check (no DNS tricks).

What a sender can see is only the ANSWER. Whether your application did the work once or three times stays invisible,
so without a `probe_url` those checks end as "unverified", never as "passed". The probe is a small GET endpoint:
    GET <probe_url>?prefix=<text> -> {"effects": {"<event id>": <how often the work was done>},
                                      "latest":  {"<object id>": <version your application has now>}}
`control_url` is for receivers that can break on purpose (like app/receiver.py):
    POST <control_url>?times=2 | delay=2 | drop=2, and without parameters: back to normal
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import os
import pathlib
import secrets
import sys
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from typing import Any
from urllib.parse import quote, urlsplit

from .egress import Allow, BlockedDestination, NoConnection, Sender, check_url, is_public
from .signatures import SourceKind, sign_generic, sign_standard, standard_key

CHALLENGE_PATH = "/.well-known/hookdrill-challenge"
MAX_SECONDS = 300


# ------------------------------------------------------------------ who may be tested, and how hard
@dataclass(frozen=True)
class Limits:
    rate: int  # requests per second
    requests: int  # in the whole run
    parallel: int


LOCAL = Limits(rate=500, requests=20_000, parallel=200)
PROVEN = Limits(rate=20, requests=1_000, parallel=10)


class NotAllowed(Exception):
    """The target may not be tested (yet)."""


def origin(url: str) -> str:
    u = urlsplit(url)
    return f"{u.scheme}://{u.netloc}".lower()


def challenge_token(key: str, url: str) -> str:
    """The token depends on the host and on a private key, so it cannot be guessed and needs no storage."""
    return "hookdrill-" + hmac.new(key.encode(), f"challenge:{origin(url)}".encode(), hashlib.sha256).hexdigest()[:40]


async def permitted(sender: Sender, url: str, key: str) -> Limits:
    """Raises NotAllowed or BlockedDestination. `sender` must be created with pin=True: what is checked here is
    the address that gets the traffic."""
    check_url(url, sender.allow)
    u = urlsplit(url)
    host = u.hostname or ""
    found = await sender.guard.resolve(host, u.port or (443 if u.scheme == "https" else 80))
    # resolve() has already refused private addresses that the operator did not allow.
    if all(not is_public(a["host"]) for a in found):
        return LOCAL
    if not key:
        raise NotAllowed("a public host needs a private key for the proof of ownership: set HOOKDRILL_ENCRYPTION_KEY")
    token, where = challenge_token(key, url), origin(url) + CHALLENGE_PATH
    try:
        res = await sender.request("GET", where, {}, None, 10)
        proven = res.status == 200 and hmac.compare_digest(res.body.strip().encode(), token.encode())
    except (NoConnection, TimeoutError):
        proven = False
    if not proven:
        raise NotAllowed(f"prove that you control {host}: {where} must answer 200 with exactly this text: {token}")
    return PROVEN


# ------------------------------------------------------------------ building webhooks
@dataclass(frozen=True)
class Event:
    id: str
    type: str
    data: dict[str, Any]

    def body(self) -> bytes:
        return json.dumps(
            {"id": self.id, "type": self.type, "created_at": int(time.time()), "data": self.data}
        ).encode()


def sign(kind: SourceKind, secret: str, id_: str, type_: str, body: bytes, at: int | None = None) -> dict[str, str]:
    """The headers a real provider would send."""
    ts, key = int(time.time()) if at is None else at, secret.encode()
    h = {"content-type": "application/json", "user-agent": "hookdrill-simulator"}
    if kind is SourceKind.github:
        mac = hmac.new(key, body, hashlib.sha256).hexdigest()
        return h | {"x-hub-signature-256": f"sha256={mac}", "x-github-delivery": id_, "x-github-event": type_}
    if kind is SourceKind.shopify:
        mac = base64.b64encode(hmac.new(key, body, hashlib.sha256).digest()).decode()
        return h | {"x-shopify-hmac-sha256": mac, "x-shopify-webhook-id": id_, "x-shopify-topic": type_}
    if kind is SourceKind.stripe:
        mac = hmac.new(key, f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
        return h | {"stripe-signature": f"t={ts},v1={mac}"}
    if kind is SourceKind.standard:
        return h | {
            "webhook-id": id_,
            "webhook-timestamp": str(ts),
            "webhook-signature": sign_standard(secret, id_, ts, body),
        }
    return h | {"x-timestamp": str(ts), "x-signature": sign_generic(secret, ts, body)}


SIGNATURE_HEADER = {
    SourceKind.github: "x-hub-signature-256",
    SourceKind.shopify: "x-shopify-hmac-sha256",
    SourceKind.stripe: "stripe-signature",
    SourceKind.standard: "webhook-signature",
    SourceKind.generic: "x-signature",
}
SIGNS_TIME = (SourceKind.stripe, SourceKind.standard, SourceKind.generic)


# ------------------------------------------------------------------ results
@dataclass(frozen=True)
class Result:
    scenario: str
    status: str  # passed | failed | unverified | skipped
    why: str
    fix: str = ""
    numbers: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Report:
    url: str
    kind: str
    status: str  # passed | unverified | failed
    results: list[Result]
    requests: int
    seconds: float

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def text(self) -> str:
        out = [f"Receiver {self.url} ({self.kind}): {self.requests} requests in {self.seconds:.0f} s", ""]
        for r in self.results:
            out.append(f"{r.status.upper():<11}{r.scenario:<16}{r.why}")
            if r.fix and r.status in ("failed", "unverified"):
                out.append(f"{'':27}-> {r.fix}")
        n = Counter(r.status for r in self.results)
        out += ["", f"{self.status.upper()}: " + ", ".join(f"{v} {k}" for k, v in n.items())]
        if self.status == "unverified":
            out.append("Nothing failed, but not everything could be checked, so this is not a pass (exit code 3).")
        return "\n".join(out)


@dataclass(frozen=True)
class Answer:
    status: int | None  # None = no answer
    ms: float
    error: str = ""
    retry_after_s: float | None = None

    @property
    def ok(self) -> bool:
        return self.status is not None and 200 <= self.status < 300

    def __str__(self) -> str:
        return f"HTTP {self.status}" if self.status is not None else self.error


def percentile(values: Sequence[float], p: float) -> int:
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(p * len(ordered)))]) if ordered else 0


def summary(answers: Sequence[Answer]) -> str:
    return ", ".join(f"{n} x {what}" for what, n in Counter(str(a) for a in answers).most_common(4))


class LimitReached(Exception):
    pass


class _Hangup(Exception):
    """Raised inside our own request body to cut the connection in the middle."""


IDEMPOTENT = (
    "Remember the ids of events you have finished, in the same database transaction as the work, "
    "and answer 200 when an id comes again."
)
QUIET_S = 1.5  # counts that did not change for this long are final
SLOW_MS = 5000  # half of the time GitHub waits for an answer
ANSWER_FIRST = "Check the signature, store the event, answer 200, and do the slow work afterwards from a queue."


class Simulation:
    def __init__(
        self,
        sender: Sender,
        limits: Limits,
        url: str,
        kind: SourceKind,
        secret: str,
        probe_url: str | None = None,
        control_url: str | None = None,
        rate: int = 100,
        count: int = 200,
        timeout_s: float = 10.0,
        settle_s: float = 10.0,
    ) -> None:
        self.sender, self.limits, self.url, self.kind, self.secret = sender, limits, url, kind, secret
        for other in (probe_url, control_url):
            if other and origin(other) != origin(url):
                raise NotAllowed("probe_url and control_url must be on the same host as url")
        self.probe_url, self.control_url = probe_url, control_url
        self.rate, self.count, self.timeout_s = min(rate, limits.rate), min(count, limits.requests // 4), timeout_s
        self.settle_s = settle_s
        self.run = f"sim-{secrets.token_hex(4)}"
        self.sent = 0
        self.slots = asyncio.Semaphore(limits.parallel)
        self.next_at = 0.0

    # -------------------------------------------------------------- sending
    def event(self, name: str, type_: str = "order.updated", **data: Any) -> Event:
        return Event(f"{self.run}-{name}", type_, data)

    @asynccontextmanager
    async def turn(self) -> AsyncIterator[None]:
        """Every request of a run waits here, also those to probe_url and control_url, so the limits hold for all."""
        async with self.slots:
            if self.sent >= self.limits.requests:
                raise LimitReached(f"stopped after {self.sent} requests, the limit for this target")
            self.sent += 1
            now = time.monotonic()
            self.next_at = max(self.next_at, now) + 1 / self.limits.rate
            await asyncio.sleep(self.next_at - 1 / self.limits.rate - now)
            yield

    async def raw(
        self, headers: dict[str, str], body: bytes | AsyncIterator[bytes], timeout_s: float | None = None
    ) -> Answer:
        async with self.turn():
            t0 = time.perf_counter()
            try:
                r = await self.sender.request("POST", self.url, headers, body, timeout_s or self.timeout_s)
                return Answer(r.status, (time.perf_counter() - t0) * 1000, retry_after_s=r.retry_after_s)
            except TimeoutError:
                return Answer(None, (time.perf_counter() - t0) * 1000, "no answer in time")
            except (NoConnection, _Hangup):
                return Answer(None, (time.perf_counter() - t0) * 1000, "connection failed")

    async def send(self, ev: Event, timeout_s: float | None = None) -> Answer:
        body = ev.body()
        return await self.raw(sign(self.kind, self.secret, ev.id, ev.type, body), body, timeout_s)

    async def deliver(self, ev: Event, tries: int = 5) -> list[Answer]:
        """Like a provider: try again until there is a 2xx, with growing pauses."""
        answers: list[Answer] = []
        for n in range(tries):
            answers.append(a := await self.send(ev))
            if a.ok or a.status == 410:
                break
            await asyncio.sleep(min(5.0, a.retry_after_s or 0.2 * 2**n))
        return answers

    # -------------------------------------------------------------- looking inside, when the receiver allows it
    async def probe(self, prefix: str) -> dict[str, dict[str, int]]:
        assert self.probe_url
        sep = "&" if "?" in self.probe_url else "?"
        url = f"{self.probe_url}{sep}prefix={quote(f'{self.run}-{prefix}')}"
        async with self.turn():
            r = await self.sender.request("GET", url, {}, None, 10, keep=2_000_000)
        data = json.loads(r.body)
        return {"effects": {}} | {k: dict(data[k]) for k in ("effects", "latest") if k in data}

    async def effects(self, name: str, ok: str, prefix: str, ids: Sequence[str], **numbers: Any) -> Result:
        """All answers were fine. Was the work done exactly once per event? It may happen a little later."""
        if not self.probe_url:
            return Result(
                name,
                "unverified",
                f"{ok}; whether the work was done once is not visible from outside",
                "Add a probe_url to check it.",
                numbers,
            )
        # The work can happen after the answer, and so can the second copy of it. So it is not enough to see everything
        # done once: the numbers must also have stopped changing.
        found: dict[str, int] = {}
        t0 = changed = time.monotonic()
        while time.monotonic() - t0 < self.settle_s:
            now = (await self.probe(prefix))["effects"]
            if now != found:
                found, changed = now, time.monotonic()
            quiet = time.monotonic() - changed >= QUIET_S
            if any(found.get(i, 0) > 1 for i in ids) or (quiet and all(found.get(i, 0) >= 1 for i in ids)):
                break
            await asyncio.sleep(0.5)
        lost = [i for i in ids if found.get(i, 0) == 0]  # ids, not totals: one lost and one doubled look fine in a sum
        twice = [i for i in ids if found.get(i, 0) > 1]
        numbers |= {"events": len(ids), "never_done": len(lost), "done_more_than_once": len(twice)}
        if twice:
            return Result(
                name,
                "failed",
                f"the work was done more than once for {len(twice)} of {len(ids)} events",
                IDEMPOTENT,
                numbers,
            )
        if lost:
            fix = "Answer 2xx only after the event is stored."
            return Result(
                name,
                "failed",
                f"{len(lost)} of {len(ids)} events: answered 2xx, but not done {self.settle_s:.0f} s later",
                fix,
                numbers,
            )
        return Result(name, "passed", f"{ok}, and the work was done exactly once per event", "", numbers)

    async def control(self, query: str) -> None:
        assert self.control_url
        async with self.turn():
            r = await self.sender.request("POST", self.control_url + query, {}, b"", 10)
        if r.status >= 300:
            raise NoConnection(f"control_url answered HTTP {r.status}")

    # -------------------------------------------------------------- scenarios
    async def valid(self) -> Result:
        """One correct webhook."""
        ev = self.event("valid", object_id=f"{self.run}-valid", version=1)
        a = await self.send(ev)
        if not a.ok:
            fix = "Check the URL, the kind and the secret." if a.status else "Is it running, and reachable from here?"
            return Result("valid", "failed", f"a correct, signed webhook got: {a}", fix)
        return Result("valid", "passed", f"answered {a} in {a.ms:.0f} ms")

    async def burst(self) -> Result:
        """Many events in a short time."""
        evs = [self.event(f"burst-{i}", object_id=f"{self.run}-b{i}", version=1) for i in range(self.count)]
        t0 = time.monotonic()

        async def later(i: int, ev: Event) -> list[Answer]:
            await asyncio.sleep(max(0.0, t0 + i / self.rate - time.monotonic()))
            return await self.deliver(ev)

        got = await asyncio.gather(*(later(i, e) for i, e in enumerate(evs)))
        ms = [a.ms for g in got for a in g if a.ok]
        lost = [g[-1] for g in got if not g[-1].ok]
        repeated = sum(len(g) > 1 for g in got)
        numbers = {
            "per_second": self.rate,
            "p50_ms": percentile(ms, 0.5),
            "p95_ms": percentile(ms, 0.95),
            "p99_ms": percentile(ms, 0.99),
            "needed_retries": repeated,
        }
        if lost:
            why = f"{len(lost)} of {len(evs)} events were not accepted after 5 tries: {summary(lost)}"
            return Result("burst", "failed", why, ANSWER_FIRST, numbers)
        ok = f"{len(evs)} events at {self.rate}/s accepted, p95 {numbers['p95_ms']} ms"
        if repeated:
            first = summary([g[0] for g in got if len(g) > 1])
            ok += f" ({repeated} only after a retry: {first})"
        if numbers["p95_ms"] > SLOW_MS:
            ok += ". That is SLOW: GitHub, for example, gives up after 10 seconds"
        return await self.effects("burst", ok, "burst-", [e.id for e in evs], **numbers)

    async def duplicates(self) -> Result:
        """The same event several times, one after another and at the same moment."""
        evs = [self.event(f"dup-{i}", object_id=f"{self.run}-d{i}", version=1) for i in range(5)]
        answers: list[Answer] = []
        for e in evs[:2]:
            answers += [await self.send(e), await self.send(e)]
        answers += await asyncio.gather(*(self.send(e) for e in evs for _ in range(4)))
        bad = [a for a in answers if not a.ok]
        if bad:
            why = f"repeated events got: {summary(bad)}. The sender takes that as a failure and keeps sending"
            return Result("duplicates", "failed", why, IDEMPOTENT)
        return await self.effects(
            "duplicates", f"{len(answers)} copies of 5 events answered 2xx", "dup-", [e.id for e in evs]
        )

    async def out_of_order(self) -> Result:
        """Version 3 of an object arrives before versions 1 and 2."""
        obj = f"{self.run}-order"
        for v in (3, 1, 2):
            a = (await self.deliver(self.event(f"order-v{v}", object_id=obj, version=v)))[-1]
            if not a.ok:
                fix = "An older event is normal, not an error: answer 2xx and ignore it."
                return Result("out_of_order", "failed", f"version {v}, sent after version 3, got: {a}", fix)
        if not self.probe_url:
            return Result(
                "out_of_order",
                "unverified",
                "all versions answered 2xx; which one won is not visible",
                "Add a probe_url to check it.",
            )
        latest: int | None = None
        for _ in range(20):
            seen = await self.probe("order")
            if "latest" not in seen:  # an optional part of the probe: not answering it is not a mistake
                return Result(
                    "out_of_order",
                    "unverified",
                    "all versions answered 2xx; the probe does not say which one won",
                    'Add "latest" to the answer of your probe to check it.',
                )
            latest = seen["latest"].get(obj)
            if latest == 3:
                return Result("out_of_order", "passed", "the newest version stayed, older ones did not overwrite it")
            await asyncio.sleep(0.25)
        fix = "Compare the version or time inside the event with yours, or fetch the current state from the provider."
        return Result(
            "out_of_order", "failed", f"version 3 was sent, but the receiver ended with version {latest}", fix
        )

    async def impatient(self) -> Result:
        """The sender stops waiting for the answer and sends the event again (what happens when a receiver is slow)."""
        evs = [self.event(f"impatient-{i}", object_id=f"{self.run}-i{i}", version=1) for i in range(5)]
        first = await asyncio.gather(*(self.send(e, timeout_s=0.03) for e in evs))
        again = [g[-1] for g in await asyncio.gather(*(self.deliver(e) for e in evs))]
        if bad := [a for a in again if not a.ok]:
            return Result("impatient", "failed", f"the second try got: {summary(bad)}", IDEMPOTENT)
        gave_up = sum(not a.ok for a in first)
        ok = f"5 events sent again after {gave_up} hang-ups"
        if not gave_up:
            ok = "5 events sent twice (the receiver answered within 30 ms, too fast to hang up on it)"
        return await self.effects("impatient", ok, "impatient-", [e.id for e in evs], hung_up=gave_up)

    async def broken_upload(self) -> Result:
        """The connection breaks in the middle of the request, then the event is sent again completely."""
        ev = self.event("broken", object_id=f"{self.run}-broken", version=1, note="x" * 2000)
        body = ev.body()
        headers = sign(self.kind, self.secret, ev.id, ev.type, body) | {"content-length": str(len(body))}

        async def half() -> AsyncIterator[bytes]:
            yield body[: len(body) // 2]
            await asyncio.sleep(0.1)
            raise _Hangup

        await self.raw(headers, half())
        a = (await self.deliver(ev))[-1]
        if not a.ok:
            return Result(
                "broken_upload",
                "failed",
                f"after a broken request the complete one got: {a}",
                "A half request must not leave anything behind.",
            )
        return await self.effects(
            "broken_upload", "the complete event was accepted after a broken one", "broken", [ev.id]
        )

    async def slow_upload(self) -> Result:
        """Ten senders with a very slow connection must not block everybody else."""

        async def one(i: int) -> Answer:
            ev = self.event(f"slow-{i}", object_id=f"{self.run}-s{i}", version=1, note="x" * 3000)
            body = ev.body()

            async def drip() -> AsyncIterator[bytes]:
                for k in range(0, len(body), len(body) // 6 + 1):
                    yield body[k : k + len(body) // 6 + 1]
                    await asyncio.sleep(0.4)

            headers = sign(self.kind, self.secret, ev.id, ev.type, body) | {"content-length": str(len(body))}
            return await self.raw(headers, drip())

        slow = [asyncio.create_task(one(i)) for i in range(min(10, self.limits.parallel - 1))]
        await asyncio.sleep(0.8)
        normal = await self.send(self.event("slow-normal", object_id=f"{self.run}-sn", version=1))
        await asyncio.gather(*slow)
        numbers = {"normal_ms": round(normal.ms)}
        fix = "Read requests asynchronously or put a buffering proxy (nginx does this by default) in front."
        if not normal.ok or normal.ms > 2000:
            return Result(
                "slow_upload",
                "failed",
                f"next to {len(slow)} slow senders a normal webhook got {normal} after {normal.ms:.0f} ms",
                fix,
                numbers,
            )
        return Result(
            "slow_upload",
            "passed",
            f"a normal webhook was answered in {normal.ms:.0f} ms next to {len(slow)} slow senders",
            "",
            numbers,
        )

    async def bad_signature(self) -> Result:
        """Forged requests must be refused."""
        ev = self.event("forged", object_id=f"{self.run}-forged", version=1)
        body, name = ev.body(), SIGNATURE_HEADER[self.kind]
        good = sign(self.kind, self.secret, ev.id, ev.type, body)
        wrong_secret = "whsec_" + base64.b64encode(b"not the right secret....").decode()
        old = sign(self.kind, self.secret, ev.id, ev.type, body, at=int(time.time()) - 86_400)
        attacks = {
            "signed with another secret": (sign(self.kind, wrong_secret, ev.id, ev.type, body), body),
            "no signature": ({k: v for k, v in good.items() if k != name}, body),
            "changed after signing": (good, body.replace(b'"version": 1', b'"version": 9')),
        }
        if self.kind in SIGNS_TIME:
            attacks["a day old (replay)"] = (old, body)
        problems = []
        for what, (headers, b) in attacks.items():
            a = await self.raw(headers, b)
            if a.ok:
                problems.append(f"ACCEPTED: {what}")
            elif a.status is None or a.status >= 500:
                problems.append(f"{what}: {a} instead of 401")
        if problems:
            fix = "Sign the raw body, before parsing JSON; compare in constant time; check the age; answer 401."
            return Result("bad_signature", "failed", "; ".join(problems), fix)
        return Result("bad_signature", "passed", f"refused: {', '.join(attacks)}")

    async def bad_content(self) -> Result:
        """Correctly signed, but not what the code expects. An error 5xx makes providers send it again for days."""
        cases = {
            "unknown event type": json.dumps({"id": f"{self.run}-odd1", "type": "nobody.knows", "data": {}}).encode(),
            "fields missing": json.dumps({"id": f"{self.run}-odd2"}).encode(),
            "null and wrong types": json.dumps(
                {"id": f"{self.run}-odd3", "type": "order.updated", "data": None}
            ).encode(),
            "unusual text": json.dumps(
                {"id": f"{self.run}-odd4", "type": "order.updated", "data": {"note": "🚚 \u202e ' \" \\ <b>"}}
            ).encode(),
            "not JSON": b"\xff\xfe not json",
            "empty": b"",
        }
        bad = []
        for i, (what, body) in enumerate(cases.items()):
            a = await self.raw(sign(self.kind, self.secret, f"{self.run}-odd{i + 1}", "order.updated", body), body)
            if a.status is None or a.status >= 500:
                bad.append(f"{what}: {a}")
        if bad:
            fix = "Unknown types: answer 2xx and ignore. Unusable content: 4xx. No exception may become a 500."
            return Result("bad_content", "failed", "; ".join(bad), fix)
        return Result("bad_content", "passed", f"{len(cases)} odd but signed requests, none answered 5xx")

    async def mass_replies(self) -> Result:
        """Fifty replies in one conversation at the same moment: all of them want the same row."""
        n = min(50, self.count)
        evs = [
            self.event(f"reply-{i}", "ticket.reply", conversation_id=f"{self.run}-c1", text=f"Reply {i}")
            for i in range(n)
        ]
        got = await asyncio.gather(*(self.deliver(e) for e in evs))
        if lost := [g[-1] for g in got if not g[-1].ok]:
            return Result(
                "mass_replies", "failed", f"{len(lost)} of {n} replies not accepted: {summary(lost)}", ANSWER_FIRST
            )
        return await self.effects(
            "mass_replies", f"{n} replies to one conversation accepted", "reply-", [e.id for e in evs]
        )

    async def calls(self) -> Result:
        """Phone calls as events: many small ones, then one large transcript."""
        evs = []
        for c in range(5):
            call = f"{self.run}-call{c}"
            text = " ".join(f"Line {i}: hello, my order has not arrived." for i in range(4500))
            for step in ("started", "answered", "transcript", "ended"):
                extra = {"transcript": text} if step == "transcript" else {}
                evs.append(self.event(f"call-{c}-{step}", f"call.{step}", call_id=call, **extra))
        got = await asyncio.gather(*(self.deliver(e) for e in evs))
        lost = [(e, g[-1]) for e, g in zip(evs, got, strict=True) if not g[-1].ok]
        size = max(len(e.body()) for e in evs) // 1024
        if lost:
            only_large = all(e.type == "call.transcript" for e, _ in lost)
            fix = (
                f"Raise the body limit (nginx: client_max_body_size, express: limit) above {size} KB."
                if only_large
                else ANSWER_FIRST
            )
            return Result(
                "calls",
                "failed",
                f"{len(lost)} of {len(evs)} call events not accepted: {summary([a for _, a in lost])}",
                fix,
            )
        return await self.effects(
            "calls", f"{len(evs)} events of 5 calls accepted, transcripts of {size} KB", "call-", [e.id for e in evs]
        )

    async def _broken_receiver(self, name: str, query: str, what: str) -> Result:
        if not self.control_url:
            return Result(name, "skipped", "needs a control_url: a receiver that can break on purpose")
        ev = self.event(name, object_id=f"{self.run}-{name}", version=1)
        await self.control(query)
        try:
            first = await self.send(ev, timeout_s=1)
            if first.ok:
                return Result(name, "failed", f"control_url did not cause the fault, the answer was {first}")
            if "delay" in query:
                await self.control("")
            got = await self.deliver(ev)
        finally:
            await self.control("")
        if not got[-1].ok:
            return Result(name, "failed", f"{what}, and did not recover: {got[-1]}", ANSWER_FIRST)
        return await self.effects(name, f"{what} ({first}), delivered at try {len(got) + 1}", name, [ev.id])

    async def receiver_500(self) -> Result:
        """The receiver answers 500 twice, then recovers."""
        return await self._broken_receiver("receiver_500", "?times=2", "the receiver answered with an error")

    async def receiver_slow(self) -> Result:
        """The receiver does the work but answers too late."""
        return await self._broken_receiver("receiver_slow", "?delay=2", "the receiver was too slow")

    async def receiver_drops(self) -> Result:
        """The receiver does the work and the connection breaks before the answer."""
        return await self._broken_receiver("receiver_drops", "?drop=1", "the connection broke before the answer")

    async def run_all(self, only: Sequence[str] = ()) -> Report:
        results: list[Result] = []
        stopped = False
        t0 = time.monotonic()
        names = [n for n in SCENARIOS if not only or n in only or n == "valid"]
        try:
            async with asyncio.timeout(MAX_SECONDS):
                for name in names:
                    if results and results[0].status == "failed":
                        results.append(Result(name, "skipped", "pointless while a correct webhook is not accepted"))
                        continue
                    scenario: Callable[[], Awaitable[Result]] = getattr(self, name)
                    try:
                        results.append(await scenario())
                    except (NoConnection, ValueError, KeyError, AttributeError) as e:
                        results.append(Result(name, "failed", f"probe_url or control_url did not work: {e}"))
        except (TimeoutError, LimitReached) as e:
            stopped = True
            why = str(e) or f"stopped after {MAX_SECONDS} s"
            results += [Result(n, "skipped", why) for n in names[len(results) :]]
        seen = {r.status for r in results}
        # Skipped because there is no control_url: fine, everybody can see it. Skipped because time or requests ran out
        # is something else: the check did not do what it was asked to do.
        status = "failed" if "failed" in seen else "unverified" if "unverified" in seen or stopped else "passed"
        return Report(self.url, self.kind.value, status, results, self.sent, round(time.monotonic() - t0, 1))


SCENARIOS = (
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
)


async def simulate(
    url: str, kind: SourceKind, secret: str, *, allow: Allow, key: str, only: Sequence[str] = (), **options: Any
) -> Report:
    if unknown := set(only) - set(SCENARIOS):
        raise NotAllowed(f"unknown scenario: {', '.join(sorted(unknown))}")
    if kind is SourceKind.standard:
        standard_key(secret)
    sender = Sender(allow, max_connections=LOCAL.parallel, pin=True)
    try:
        limits = await permitted(sender, url, key)
        return await Simulation(sender, limits, url, kind, secret, **options).run_all(only)
    finally:
        await sender.aclose()


# ------------------------------------------------------------------ command line
def own_key() -> str:
    """The private key behind the ownership token. Without a Hookdrill installation it is created once per user."""
    if key := os.environ.get("HOOKDRILL_ENCRYPTION_KEY"):
        return key
    path = pathlib.Path.home() / ".hookdrill-simulator-key"
    try:
        if not path.exists():
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(secrets.token_hex(32))
        return path.read_text().strip()
    except OSError:  # e.g. a container user without a home directory
        return ""  # good enough for local targets; permitted() refuses all others


def main() -> int:
    p = argparse.ArgumentParser(
        prog="hookdrill-sim", description="Tests whether a webhook receiver survives a bad day."
    )
    p.add_argument("--url", required=True, help="your webhook endpoint")
    p.add_argument("--kind", choices=[k.value for k in SourceKind], default="generic", help="how requests are signed")
    p.add_argument("--secret-env", default="HOOKDRILL_SIM_SECRET", help="environment variable that holds the secret")
    p.add_argument("--probe", dest="probe_url", help="GET endpoint that tells how often the work was done")
    p.add_argument("--control", dest="control_url", help="POST endpoint that breaks the receiver on purpose")
    p.add_argument("--only", nargs="*", default=[], choices=SCENARIOS, metavar="SCENARIO", help=", ".join(SCENARIOS))
    p.add_argument("--rate", type=int, default=100, help="events per second in the burst (default 100)")
    p.add_argument("--count", type=int, default=200, help="events in the burst (default 200)")
    p.add_argument("--timeout", dest="timeout_s", type=float, default=10, help="seconds to wait for an answer")
    p.add_argument(
        "--settle", dest="settle_s", type=float, default=10, help="seconds the work may take after the answer (10)"
    )
    p.add_argument("--allow-unverified", action="store_true", help="exit code 0 also when something was not checked")
    p.add_argument("--json", action="store_true", help="print the report as JSON")
    a = p.parse_args()
    secret = os.environ.get(a.secret_env)
    if not secret:
        print(f"set the environment variable {a.secret_env} to the webhook secret", file=sys.stderr)
        return 2
    allow = Allow("localhost,127.0.0.0/8,::1/128," + os.environ.get("HOOKDRILL_EGRESS_ALLOW", ""))
    options = {k: getattr(a, k) for k in ("probe_url", "control_url", "rate", "count", "timeout_s", "settle_s")}
    try:
        report = asyncio.run(
            simulate(a.url, SourceKind(a.kind), secret, allow=allow, key=own_key(), only=a.only, **options)
        )
    except (NotAllowed, BlockedDestination, NoConnection, ValueError) as e:
        print(f"not started: {e}", file=sys.stderr)
        return 2
    print(json.dumps(report.as_dict(), indent=1) if a.json else report.text())
    if report.status == "unverified":
        return 0 if a.allow_unverified else 3
    return 0 if report.status == "passed" else 1


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        sys.exit(main())

"""Breaks a running Hookdrill on purpose and checks that no accepted webhook is lost and none is processed twice.

    make drill-all                       everything, from an empty system
    python3 drills/run.py redis_down     one drill

Every drill does the same: send webhooks and write down what the sender was told, break something, repair it, send
again what was not accepted (as every provider does), wait, and compare the IDS on all three sides:
what was sent and accepted  ->  what is in Postgres  ->  what the receiver has done.
Totals are not enough: one lost and one doubled webhook also give the right total.

A drill also has to prove that the fault really hit. A test that passes because nothing was broken proves nothing.
Needs only Python and Docker. Uses its own compose project (hookdrill-drill), ports and data.
"""

from __future__ import annotations

import base64
import bisect
import contextlib
import hashlib
import hmac
import http.client
import json
import os
import pathlib
import secrets
import select
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor

ROOT = pathlib.Path(__file__).resolve().parent.parent
API, RECEIVER = int(os.environ.get("DRILL_API_PORT", 18000)), int(os.environ.get("DRILL_RECEIVER_PORT", 19000))
PROJECT = "hookdrill-drill"
SECRET = "only-used-in-drills"  # noqa: S105
ENV = os.environ | {
    "HOOKDRILL_ENCRYPTION_KEY": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
    "HOOKDRILL_BOOTSTRAP_API_KEY": "hkd_" + secrets.token_hex(20),
    "RECEIVER_SECRET": "whsec_" + base64.b64encode(secrets.token_bytes(24)).decode(),
    "HOOKDRILL_PORT": str(API),
    "RECEIVER_PORT": str(RECEIVER),
    "OTEL_EXPORTER_OTLP_ENDPOINT": "",
}


# ------------------------------------------------------------------ the system under test
def docker(*args: str, check: bool = True, env: dict[str, str] | None = None) -> str:
    r = subprocess.run(["docker", *args], capture_output=True, text=True, env=ENV | (env or {}), cwd=ROOT)  # noqa: S603, S607
    if check and r.returncode:
        raise RuntimeError(f"docker {' '.join(args[:9])}: {r.stderr[-1500:]}")
    return r.stdout.strip()


def compose(*args: str, check: bool = True, env: dict[str, str] | None = None) -> str:
    files = ("-f", "docker-compose.yml", "-f", "drills/compose.yml", "--profile", "bus")
    return docker("compose", "--env-file", "/dev/null", "-p", PROJECT, *files, *args, check=check, env=env)


def container(service: str) -> str:
    return compose("ps", "-a", "-q", service).split()[0]


def worker_log() -> str:
    return compose("logs", "--no-color", "worker")


def sql(query: str) -> list[list[str]]:
    out = compose("exec", "-T", "postgres", "psql", "-XAtq", "-F", "\t", "-U", "hookdrill", "-c", query)
    return [line.split("\t") for line in out.splitlines()]


def call(port: int, method: str, path: str, body: object = None) -> dict:
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    headers = {"content-type": "application/json", "authorization": f"Bearer {ENV['HOOKDRILL_BOOTSTRAP_API_KEY']}"}
    c.request(method, path, json.dumps(body) if body is not None else None, headers)
    r = c.getresponse()
    raw = r.read()
    c.close()
    if r.status >= 300:
        raise RuntimeError(f"{method} {path}: {r.status} {raw[:300]!r}")
    return json.loads(raw) if raw else {}


def until(what: str, condition: Callable[[], bool], wait_s: float = 60) -> float:
    t0 = time.monotonic()
    while time.monotonic() - t0 < wait_s:
        with contextlib.suppress(RuntimeError, OSError, http.client.HTTPException):
            if condition():
                return time.monotonic() - t0
        time.sleep(0.3)
    raise RuntimeError(f"waited {wait_s:.0f} s for: {what}")


def fail(query: str = "") -> None:
    call(RECEIVER, "POST", f"/fail{query}")


# ------------------------------------------------------------------ a sender that keeps a diary
class Sender:
    """Sends like a provider and writes down, per id, every answer it got."""

    def __init__(self, source: str) -> None:
        self.source = source
        self.answers: dict[str, list[str]] = {}  # id -> accepted | refused | unknown | HTTP 4xx/5xx
        self.first_time: Counter[str] = Counter()  # id -> how often the answer was "this one is new" (202)
        self.event_ids: dict[str, set[str]] = {}
        self.ms: list[float] = []
        self.started: list[float] = []
        self.lock = threading.Lock()
        self.local = threading.local()

    def send(self, id_: str, text: str = "Where is my package?") -> str:
        data = {"object_id": id_, "version": 1, "subject": text[:60], "body": text}
        body = json.dumps({"id": id_, "type": "ticket.created", "data": data}).encode()
        ts = int(time.time())
        mac = hmac.new(SECRET.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
        headers = {"content-type": "application/json", "x-timestamp": str(ts), "x-signature": f"sha256={mac}"}
        t0, answer, event_id = time.monotonic(), "unknown", None
        self.started.append(t0)
        c = getattr(self.local, "c", None) or http.client.HTTPConnection("127.0.0.1", API, timeout=15)
        self.local.c = c
        # The server closes idle connections when it stops. Usual clients look before they use one again, so do we;
        # "unknown" then really means that a request was on its way.
        if c.sock and select.select([c.sock], [], [], 0)[0]:
            c.close()
        try:
            c.request("POST", f"/webhooks/{self.source}", body, headers)
            r = c.getresponse()
            raw = r.read()
            if r.status in (200, 202):
                answer, event_id = "accepted", json.loads(raw)["id"]
            else:
                answer = "refused" if r.status == 503 and r.getheader("retry-after") else f"HTTP {r.status}"
        except (OSError, http.client.HTTPException):
            c.close()  # no answer: the sender cannot know whether the webhook was stored
        with self.lock:
            self.answers.setdefault(id_, []).append(answer)
            if event_id:
                self.event_ids.setdefault(id_, set()).add(event_id)
                self.first_time[id_] += r.status == 202
                self.ms.append((time.monotonic() - t0) * 1000)
        return answer

    def stream(self, ids: Iterable[str], per_second: float, threads: int = 64) -> None:
        """Open loop: the pace does not drop when the system gets slow. Real senders do not wait for each other.
        That needs enough threads: with 200 per second and answers after 2 s, 400 requests are in progress."""
        t0 = time.monotonic()
        with ThreadPoolExecutor(threads) as pool:
            for i, id_ in enumerate(ids):
                time.sleep(max(0.0, t0 + i / per_second - time.monotonic()))
                pool.submit(self.send, id_)

    @contextlib.contextmanager
    def during(self, ids: Iterable[str], per_second: float) -> Iterator[None]:
        """Send for as long as the block runs, and one second more: on a busy machine `docker kill` can take seconds,
        and a fault that comes after the last webhook breaks nothing."""
        done = threading.Event()

        def until_done() -> Iterator[str]:
            for id_ in ids:
                if done.is_set():
                    return
                yield id_

        t = threading.Thread(target=self.stream, args=(until_done(), per_second))
        t.start()
        try:
            yield
            time.sleep(1)
        finally:
            done.set()
            t.join()

    def flood(self, ids: list[str], per_second: float, processes: int = 6) -> None:
        """Like stream(), from several processes: one Python process is too slow to send a real spike."""
        with ProcessPoolExecutor(processes) as pool:
            parts = [
                pool.submit(_flood_part, self.source, ids[k::processes], per_second / processes)
                for k in range(processes)
            ]
            for part in parts:
                answers, first_time, event_ids, ms, started = part.result()
                self.answers |= answers  # the parts have no id in common
                self.first_time += first_time
                self.event_ids |= event_ids
                self.ms += ms
                self.started += started

    def ids(self, answer: str) -> set[str]:
        with self.lock:
            return {i for i, a in self.answers.items() if answer in a}

    @property
    def accepted(self) -> set[str]:
        return self.ids("accepted")

    def resend_the_rest(self, wait_s: float = 60) -> int:
        """A provider sends again until it gets a 2xx."""
        rest = set(self.answers) - self.accepted
        end = time.monotonic() + wait_s
        with ThreadPoolExecutor(8) as pool:
            while (open_ := sorted(set(self.answers) - self.accepted)) and time.monotonic() < end:
                if "accepted" not in list(pool.map(self.send, open_)):
                    time.sleep(1)
        return len(rest)


def _flood_part(source: str, ids: list[str], per_second: float) -> tuple:
    s = Sender(source)
    s.stream(ids, per_second, threads=600)  # 240 per second with answers after 6 s: 1,440 requests in progress
    return s.answers, s.first_time, s.event_ids, s.ms, s.started


# ------------------------------------------------------------------ one drill
class Drill:
    def __init__(self, name: str) -> None:
        self.name, self.tag = name, f"{name.replace('_', '-')}-{secrets.token_hex(3)}"
        self.results: list[tuple[bool, str]] = []
        self.sender = Sender(self.tag)
        self.t0 = time.monotonic()

    def setup(self, kind: str = "http", max_attempts: int = 30) -> None:
        dest = {"name": self.tag, "kind": kind, "timeout_s": 5, "max_attempts": max_attempts}
        if kind == "http":
            dest |= {"url": "http://receiver:9000/hook", "secret": ENV["RECEIVER_SECRET"]}
        d = call(API, "POST", "/v1/destinations", dest)
        src = {"name": self.tag, "kind": "generic", "secret": SECRET, "destination_ids": [d["id"]]}
        call(API, "POST", "/v1/sources", src)

    def make_ids(self, n: int, part: str = "w") -> list[str]:
        return [f"{self.tag}-{part}{i:05d}" for i in range(n)]

    def say(self, text: str) -> None:
        print(f"   {time.monotonic() - self.t0:5.1f}s  {text}", flush=True)

    def check(self, ok: bool, text: str) -> None:
        self.results.append((ok, text))
        print(f"   {'ok  ' if ok else 'FAIL'}   {text}", flush=True)

    def same(self, what: str, left: set[str], right: set[str]) -> None:
        only_l, only_r = sorted(left - right), sorted(right - left)
        detail = f": only left {only_l[:3]}, only right {only_r[:3]}" if only_l or only_r else ""
        self.check(not detail, f"{what} ({len(left)} and {len(right)} ids){detail}")

    def stored(self) -> dict[str, tuple[str, str]]:
        """id -> (status of its delivery, event id), and a check that there is one row per id."""
        rows = sql(
            "SELECT e.external_id, d.status, e.id FROM events e JOIN sources s ON s.id=e.source_id "
            f"JOIN deliveries d ON d.event_id=e.id WHERE s.name='{self.tag}'"
        )
        if len(rows) != len({r[0] for r in rows}):
            self.check(False, "more than one row for the same id")
        return {r[0]: (r[1], r[2]) for r in rows}

    def delivered(self) -> set[str]:
        return {i for i, (status, _) in self.stored().items() if status == "delivered"}

    def attempts(self, outcome: str) -> int:
        return int(
            sql(
                "SELECT count(*) FROM delivery_attempts a JOIN deliveries d ON d.id=a.delivery_id "
                "JOIN events e ON e.id=d.event_id JOIN sources s ON s.id=e.source_id "
                f"WHERE s.name='{self.tag}' AND a.outcome='{outcome}'"
            )[0][0]
        )

    def promises(self) -> None:
        """Right after the fault, before anything is sent again: was the sender told the truth?"""
        stored, s = set(self.stored()), self.sender
        lost, liars = s.accepted - stored, stored - s.accepted - s.ids("unknown")
        examples = f": {sorted(lost)[:3]}" if lost else ""
        self.check(not lost, f"every accepted id is stored ({len(s.accepted)} accepted){examples}")
        examples = f": {sorted(liars)[:3]}" if liars else ""
        self.check(not liars, f"every refused id is really not stored ({len(s.ids('refused'))} refused){examples}")
        strange = Counter(a for answers in s.answers.values() for a in answers if a.startswith("HTTP"))
        self.check(not strange, f"no answer except 2xx and an honest 503 {dict(strange) or ''}".rstrip())

    def finish(self, dead: Iterable[str] = (), wait_s: float = 90, effects: bool = True) -> None:
        """After the repair: everything is accepted in the end, and done exactly once."""
        s, dead = self.sender, set(dead)
        again = s.resend_the_rest()
        self.say(f"sender: {again} ids sent again")
        waited = until("all deliveries finished", lambda: self.open_deliveries() == 0, wait_s)
        self.say(f"all deliveries finished after {waited:.0f} s")
        if waited > 5:
            self.explain()
        stored = self.stored()
        self.same("sent = stored", set(s.answers), set(stored))
        self.same("stored = finished", set(stored) - dead, {i for i, (st, _) in stored.items() if st == "delivered"})
        if dead:
            self.same("dead letters = the poison", dead, {i for i, (st, _) in stored.items() if st == "dead"})
        self.check(max(s.first_time.values(), default=0) <= 1, 'no id was answered "new" (202) twice')
        self.check(all(len(e) == 1 for e in s.event_ids.values()), "every id has one event id, whoever asked")
        if effects:
            done = call(RECEIVER, "GET", "/effects")["effects"]
            mine = {i: done.get(f"evt_{event_id.replace('-', '')}", 0) for i, (_, event_id) in stored.items()}
            self.same("finished = done by the receiver", set(stored) - dead, {i for i, n in mine.items() if n})
            twice = [i for i, n in mine.items() if n > 1]
            self.check(not twice, f"no work was done twice {twice[:3] or ''}".rstrip())
        self.bus()

    def bus(self) -> None:
        """Everything that finished is on the event bus, and both consumers have it exactly once."""
        ended = sql(
            "SELECT d.id, g.n FROM deliveries d JOIN events e ON e.id=d.event_id JOIN sources s ON s.id=e.source_id, "
            f"generate_series(1, d.round) AS g(n) WHERE s.name='{self.tag}'"
        )
        waited = until("the event bus has everything", lambda: self.counted() == [len(ended)] * 2, 90)
        rows = sql(f"SELECT delivery_id, round FROM audit_log WHERE source='{self.tag}'")
        self.same("finished = audit log", {"/".join(r) for r in ended}, {"/".join(r) for r in rows})
        self.check(
            self.counted() == [len(ended)] * 2, f"audit and analytics count {self.counted()} ({waited:.0f} s later)"
        )

    def counted(self) -> list[int]:
        """[rows of the audit log, sum of the analytics]: too few = lost, too many = counted twice"""
        return [
            int(sql(q + f" WHERE source='{self.tag}'")[0][0])
            for q in (
                "SELECT count(*) FROM audit_log",
                "SELECT COALESCE(sum(delivered+dead), 0) FROM analytics_minutes",
            )
        ]

    def explain(self) -> None:
        """Something took long: show the slowest delivery with every try."""
        rows = sql(
            "SELECT round(extract(epoch FROM d.finished_at - d.created_at)), "
            "(SELECT string_agg(a.outcome || ' after ' "
            "|| round(extract(epoch FROM a.started_at - d.created_at)) || ' s', ', ' "
            "ORDER BY a.round, a.attempt) FROM delivery_attempts a WHERE a.delivery_id = d.id) "
            "FROM deliveries d JOIN events e ON e.id=d.event_id JOIN sources s ON s.id=e.source_id "
            f"WHERE s.name='{self.tag}' ORDER BY 1 DESC NULLS LAST LIMIT 1"
        )
        found = worker_log().count("reconcile.enqueued")
        self.say(f"the slowest one took {rows[0][0]} s: {rows[0][1]} (reconciler has helped {found} times so far)")

    def open_deliveries(self) -> int:
        return sum(st not in ("delivered", "dead") for st, _ in self.stored().values())


# ------------------------------------------------------------------ the drills
def worker_killed(d: Drill) -> None:
    """SIGKILL for one of two workers while it is delivering."""
    d.setup()
    fail("?delay=2")  # the receiver needs 2 s, so many deliveries are in progress when the worker dies
    victim = container("worker")
    left = "SELECT count(*) FROM delivery_attempts WHERE outcome = 'started' AND worker LIKE '" + victim[:12] + "%'"
    with d.sender.during(d.make_ids(3000), 60):
        for _ in range(3):  # on a machine that stands still for a moment, the worker may have nothing to lose
            time.sleep(2.5)
            docker("kill", "-s", "KILL", victim)
            if half_done := int(sql(left)[0][0]):
                break
            docker("start", victim)
        d.say(f"killed one worker (SIGKILL), {half_done} deliveries are half done")
    d.promises()
    docker("start", victim)
    d.finish()
    fail()
    abandoned = d.attempts("abandoned")
    repeated = call(RECEIVER, "GET", "/received")["repeated"]
    d.check(abandoned > 0, f"the fault was real: {abandoned} deliveries were taken over from the dead worker")
    d.say(f"the receiver has seen {repeated} requests a second time and ignored them: this is at-least-once")


def api_killed(d: Drill) -> None:
    """SIGKILL for the API while webhooks come in: some are stored, but nobody told the sender or the queue."""
    d.setup()
    api = container("api")
    with d.sender.during(d.make_ids(2000), 100):
        time.sleep(2)
        docker("kill", "-s", "KILL", api)
        d.say("killed the API (SIGKILL)")
        time.sleep(1)
        docker("start", api)
    until("the API is back", lambda: call(API, "GET", "/healthz")["status"] == "ok")
    d.promises()
    silent = d.sender.ids("unknown")
    d.check(bool(silent), f"the fault was real: {len(silent)} ids without any answer")
    d.say(f"{len(silent & set(d.stored()))} of them had been stored: the sender cannot know which")
    d.finish()


def redis_down(d: Drill) -> None:
    """Redis is gone for 30 seconds. Webhooks must still be accepted, and delivered later."""
    d.setup()
    redis = container("redis")
    with d.sender.during(d.make_ids(1500), 20):
        time.sleep(2)
        docker("kill", "-s", "KILL", redis)
        d.say("Redis is down")
        before = len(d.sender.accepted)
        time.sleep(30)
        during = len(d.sender.accepted) - before
        docker("start", redis)
        d.say("Redis is back after 30 s")
    d.promises()
    d.check(during > 500, f"accepted while Redis was down: {during} of about 600")
    d.finish()


def db_slow(d: Drill) -> None:
    """Postgres gets 5 % of a CPU, then does not answer at all for 12 seconds."""
    d.setup()
    pg = container("postgres")
    with d.sender.during(d.make_ids(3000), 50):
        time.sleep(2)
        calm = len(d.sender.ms)
        docker("update", "--cpus", "0.05", pg)
        d.say("Postgres has 5 % of one CPU")
        time.sleep(8)
        docker("update", "--cpus", docker("info", "-f", "{{.NCPU}}"), pg)
        fast, slow = sorted(d.sender.ms[:calm]), d.sender.ms[calm:]
        lock = threading.Thread(
            target=sql, args=("BEGIN; LOCK TABLE events IN ACCESS EXCLUSIVE MODE; SELECT pg_sleep(12); COMMIT",)
        )
        lock.start()
        d.say("table locked for 12 s: Postgres is alive, but gives no answer")
        lock.join()
    d.say("Postgres is fast again")
    d.promises()
    refused, slowest = len(d.sender.ids("refused")), max(d.sender.ms)
    d.check(refused > 0, f"the fault was real: {refused} ids were refused at least once")
    d.say(f"median before {fast[len(fast) // 2]:.0f} ms, slowest with 5 % CPU {max(slow):.0f}, overall {slowest:.0f}")
    d.finish()


def destination_down(d: Drill) -> None:
    """The destination answers 500 to everything for 10 seconds, then recovers."""
    d.setup()
    fail("?rate=1")
    d.sender.stream(d.make_ids(300), 30)
    d.say("the destination has answered 500 for 10 s")
    states = Counter(st for st, _ in d.stored().values())
    d.promises()
    d.check(states["delivered"] == 0 and states["retrying"] > 0, f"the fault was real: {dict(states)}")
    fail()
    d.say("the destination works again")
    d.finish()


def llm_down(d: Drill) -> None:
    """The language model fails on every call, then recovers. (A stand-in model: no API key, no cost.)"""
    d.setup(kind="triage")
    compose("up", "-d", "--no-deps", "--wait", "worker", env={"DRILL_LLM_FAIL_RATE": "1"})
    d.say("the model fails on 100 % of the calls")
    d.sender.stream(d.make_ids(150), 30)
    # The containers run, but on a busy machine Python in them can need many seconds until the first attempt.
    late = until("a first failed call", lambda: any(st == "retrying" for st, _ in d.stored().values()), 60)
    d.say(f"the first failed call was seen {late:.0f} s after the last webhook")
    time.sleep(3)
    states = Counter(st for st, _ in d.stored().values())
    d.promises()
    d.check(states["delivered"] == 0 and states["retrying"] > 0, f"the fault was real: {dict(states)}")
    compose("up", "-d", "--no-deps", "--wait", "worker")
    d.say("the model works again")
    d.finish(effects=False)
    rows = sql(
        "SELECT count(*), count(result) FROM deliveries d JOIN events e ON e.id=d.event_id "
        f"JOIN sources s ON s.id=e.source_id WHERE s.name='{d.tag}'"
    )
    d.check(rows[0][0] == rows[0][1], f"every ticket has one result ({rows[0][1]} of {rows[0][0]})")


def duplicate_storm(d: Drill) -> None:
    """50 webhooks, each sent 40 times, 64 requests at the same moment."""
    d.setup()
    ids = [i for _ in range(40) for i in d.make_ids(50)]
    d.sender.stream(ids, 1000)
    d.promises()
    copies = sum(len(a) for a in d.sender.answers.values())
    d.check(copies == 2000, f"the fault was real: {copies} requests for {len(d.sender.answers)} ids")
    d.finish()


def poison(d: Drill) -> None:
    """One webhook that the destination can never process, and rubbish in the queue. The others must not wait."""
    d.setup(max_attempts=4)
    fail("?only=POISON")
    bad, good = d.make_ids(3, "poison"), d.make_ids(200)
    for i in bad:
        d.sender.send(i, "POISON")
    for rubbish in ("not-an-id", "", "00000000-0000-0000-0000-000000000000"):
        compose("exec", "-T", "redis", "redis-cli", "XADD", "hookdrill:work", "*", "id", rubbish)
        compose("exec", "-T", "redis", "redis-cli", "XADD", "hookdrill:work", "*", "delivery_id", rubbish)
    d.sender.stream(good, 100)
    healthy = until("the others are delivered", lambda: len(set(good) - d.delivered()) == 0, 30)
    d.check(healthy < 15, f"the other 200 were finished {healthy:.0f} s after they were sent")
    d.promises()
    d.finish(dead=bad)
    pending = compose(
        "exec", "-T", "redis", "redis-cli", "XPENDING", "hookdrill:work", "hookdrill-workers"
    ).splitlines()[0]
    d.check(pending == "0", f"the rubbish does not stay in the queue ({pending} messages without confirmation)")
    fail()
    call(API, "POST", "/v1/deliveries/replay", {"source": d.tag, "status": "dead"})
    d.say("the destination was repaired, dead letters are sent again")
    d.finish()


def spike_10x(d: Drill) -> None:
    """20 webhooks per second, then more than 200 for ten seconds, then 20 again."""
    d.setup()
    fail("?delay=0.1")
    d.sender.stream(d.make_ids(100, "calm"), 20)
    calm, rate = sorted(d.sender.ms), 0.0
    for n in range(3):  # on a busy machine the sender itself can stand still; a spike that was none proves nothing
        d.sender.started.clear()
        d.sender.flood(d.make_ids(2400, f"spike{n}-"), 240)
        starts = sorted(d.sender.started)
        rate = max(bisect.bisect_right(starts, t + 5) - i for i, t in enumerate(starts)) / 5
        if rate >= 200:
            break
        d.say(f"only {rate:.0f} per second in the best 5 s, once more")
    peak = sorted(d.sender.ms[len(calm) :])
    d.sender.stream(d.make_ids(100, "after"), 20)
    d.promises()
    d.check(rate >= 200, f"the fault was real: {rate:.0f} per second for 5 s, before it 20")
    p95 = [round(x[int(len(x) * 0.95)]) for x in (calm, peak) if x]
    d.say(f"p95 of accepted requests: {p95[0]} ms before, {p95[-1]} ms in the spike")
    d.finish()
    fail()


def bus_down(d: Drill) -> None:
    """The event bus is gone for 20 seconds. Deliveries must not notice; the outbox catches up later."""
    d.setup()
    bus = container("redpanda")
    with d.sender.during(d.make_ids(2000), 40):
        time.sleep(2)
        docker("kill", "-s", "KILL", bus)
        d.say("the event bus is down")
        before = len(d.delivered())
        time.sleep(20)
        during, waiting = len(d.delivered()) - before, int(sql("SELECT count(*) FROM outbox")[0][0])
        docker("start", bus)
        d.say("the event bus is back after 20 s")
    d.promises()
    d.check(during > 400, f"delivered while the bus was down: {during} of about 800")
    d.check(waiting > 400, f"the fault was real: {waiting} events were waiting in the outbox")
    empty = until("the outbox is empty", lambda: sql("SELECT count(*) FROM outbox") == [["0"]], 90)
    d.say(f"the outbox has caught up {empty:.0f} s later")
    d.finish()


def bus_replay(d: Drill) -> None:
    """Kill a consumer in the middle, then make both read everything again. The numbers must not change."""
    d.setup()
    victim = container("analytics")
    with d.sender.during(d.make_ids(2000), 60):
        time.sleep(3)
        docker("kill", "-s", "KILL", victim)
        d.say("killed the analytics consumer (SIGKILL)")
        time.sleep(3)
        docker("start", victim)
    d.finish()
    before = d.counted()

    def replay(consumer: str, *more: str) -> str:
        return compose("run", "--rm", "--no-deps", "-T", consumer, "hookdrill-consumer", consumer, "replay", *more)

    def repeated(consumer: str) -> int:
        """From the metrics of the consumer: how many events it has seen before."""
        read = "import urllib.request as u; print(u.urlopen('http://localhost:9100/metrics').read().decode())"
        page = compose("exec", "-T", consumer, "python", "-c", read)
        found = [
            line for line in page.splitlines() if line.startswith("hookdrill_bus_events_total") and '"repeated"' in line
        ]
        return int(float(found[0].split()[-1])) if found else 0

    refused = False
    try:
        replay("audit")
    except RuntimeError as e:
        refused = "stop the running" in str(e)
    d.check(refused, "a replay is refused while the consumer is running")
    compose("stop", "audit", "analytics")
    d.say(replay("audit").splitlines()[-1])
    d.say(replay("analytics").splitlines()[-1])
    compose("up", "-d", "--no-deps", "audit", "analytics")
    for c in ("audit", "analytics"):
        waited = until(f"{c} has read everything again", lambda c=c: repeated(c) >= before[0], 60)
        d.say(f"{c} recognised {repeated(c)} events as already done ({waited:.0f} s)")
    d.check(d.counted() == before, f"reading everything twice changes nothing: {before} -> {d.counted()}")
    compose("stop", "analytics")
    replay("analytics", "--rebuild")
    d.say(f"analytics deleted its sums: {before} -> {d.counted()}")
    compose("up", "-d", "--no-deps", "analytics")
    until("analytics has counted again", lambda: d.counted() == before, 60)
    d.check(d.counted() == before, f"counted again from the bus: {d.counted()}")


DRILLS = {
    f.__name__: f
    for f in (
        worker_killed,
        api_killed,
        redis_down,
        db_slow,
        destination_down,
        llm_down,
        duplicate_storm,
        poison,
        spike_10x,
        bus_down,
        bus_replay,
    )
}


@contextlib.contextmanager
def system() -> Iterator[None]:
    """An empty system, and nothing left behind."""
    compose("down", "-v", "--remove-orphans", check=False)
    try:
        print("Starting an empty Hookdrill ...", flush=True)
        compose("up", "-d", "--build", "--wait")
        # For Docker a worker is "up" as soon as its process exists. On a busy machine it needs seconds more until it
        # takes work, and killing a worker that has none proves nothing.
        until("both workers take work", lambda: compose("logs", "worker").count("worker.start") >= 2)
        yield
    finally:
        if os.environ.get("DRILL_KEEP") != "1":
            compose("down", "-v", "--remove-orphans", check=False)


def run_all(names: list[str], drills: dict, system: Callable, more: Callable[[], str]) -> int:
    if unknown := set(names) - set(drills):
        print(f"unknown drill {', '.join(unknown)}; there are: {', '.join(drills)}")
        return 2
    summary = []
    with system():
        for name in names:
            d = Drill(name)
            print(f"\n== {name}: {(drills[name].__doc__ or '').splitlines()[0]}", flush=True)
            try:
                drills[name](d)
            except Exception as e:  # noqa: BLE001 - one broken drill must not hide the others
                d.check(False, f"the drill stopped: {type(e).__name__}: {e}")
                with contextlib.suppress(Exception):
                    fail()
            ok = bool(d.results) and all(r for r, _ in d.results)
            summary.append((name, ok, len(d.results), time.monotonic() - d.t0))
            print(f"{'PASS' if ok else 'FAIL'} {name}", flush=True)
            if not ok:
                print(more()[-6000:])
    print("\n" + "\n".join(f"{'PASS' if ok else 'FAIL'}  {n:<21}{c:3} checks {s:6.0f} s" for n, ok, c, s in summary))
    return 0 if all(ok for _, ok, _, _ in summary) else 1


def main() -> int:
    names = sys.argv[1:] or list(DRILLS)
    return run_all(
        names, DRILLS, system, lambda: compose("logs", "--no-color", "--tail", "30", "api", "worker", check=False)
    )


if __name__ == "__main__":
    sys.exit(main())

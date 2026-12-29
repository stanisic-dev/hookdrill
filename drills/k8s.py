"""The same kind of drills, in a Kubernetes cluster on this machine: scaling, updates, lost pods.

    python3 drills/k8s.py                 new cluster, all drills, cluster deleted; one that is there is used and kept
    python3 drills/k8s.py smoke           only: install the chart and follow 30 webhooks to the end (CI does this)
    python3 drills/k8s.py up | down       a cluster to play with

Needs Docker, kubectl, helm, and k3d or kind (CLUSTER_TOOL=kind). The cluster is called "hookdrill", listens on
127.0.0.1 only, and its access file is .kube/hookdrill.yaml: your own kubectl configuration is not touched.

Requests go in through the Service like in a real cluster, and the ids are compared exactly as in run.py."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import threading
import time
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterator

os.environ.setdefault("DRILL_API_PORT", "18100")
os.environ.setdefault("DRILL_RECEIVER_PORT", "19100")
import run as base  # noqa: E402 - it reads the ports when it is imported
from run import ROOT, Drill, call, fail, until  # noqa: E402

TOOL = os.environ.get("CLUSTER_TOOL", "k3d")
NAME = NS = "hookdrill"
KUBE = ROOT / ".kube" / "hookdrill.yaml"
KEDA = (
    "https://github.com/kedacore/keda/releases/download/v2.21.2/keda-2.21.2-core.yaml",
    "b012c7786cf7800800de03aacd4b76615ca8c3bd08e12ba7d0f52040982ae57c",
)
ENV = os.environ | {"KUBECONFIG": str(KUBE)}


def sh(*args: str, stdin: str | None = None, check: bool = True, quiet: bool = True) -> str:
    r = subprocess.run(args, input=stdin, capture_output=True, text=True, env=ENV, cwd=ROOT)  # noqa: S603
    if check and r.returncode:
        raise RuntimeError(f"{' '.join(args[:8])}: {(r.stderr or r.stdout)[-1500:]}")
    if not quiet:
        print(r.stdout.strip(), flush=True)
    return r.stdout.strip()


def kubectl(*args: str, **kw: object) -> str:
    return sh("kubectl", "-n", NS, *args, **kw)  # type: ignore[arg-type]


def helm(*values: str, wait_s: int = 240) -> None:
    sets = [x for v in values for x in ("--set", v)]
    sh("helm", "upgrade", "--install", NAME, "deploy/helm/hookdrill", "-n", NS, "-f", "deploy/k8s/values-local.yaml",
       *sets, "--wait", "--timeout", f"{wait_s}s")  # fmt: skip


def sql(query: str) -> list[list[str]]:
    out = kubectl("exec", "postgres-0", "--", "psql", "-XAtq", "-F", "\t", "-U", "hookdrill", "-c", query)
    return [line.split("\t") for line in out.splitlines()]


base.sql = sql
base.worker_log = lambda: kubectl("logs", "-l", "app.kubernetes.io/component=worker", "--tail=-1", "--prefix")


def pods(component: str) -> dict[str, dict]:
    """Running pods that are not on their way out."""
    found = json.loads(kubectl("get", "pods", "-l", f"app.kubernetes.io/component={component}", "-o", "json"))["items"]
    return {p["metadata"]["name"]: p for p in found if not p["metadata"].get("deletionTimestamp")}


def ready(component: str) -> int:
    return sum(
        any(c["type"] == "Ready" and c["status"] == "True" for c in p["status"].get("conditions", []))
        for p in pods(component).values()
    )


# ------------------------------------------------------------------ the cluster
def cluster_exists() -> bool:
    if TOOL == "kind":
        return NAME in sh("kind", "get", "clusters", check=False).split()
    return any(c["name"] == NAME for c in json.loads(sh("k3d", "cluster", "list", "-o", "json")))


def load_images() -> None:
    images = ("hookdrill:k8s-1", "hookdrill:k8s-2")
    if TOOL == "kind":
        sh("kind", "load", "docker-image", "--name", NAME, *images)
    else:
        sh("k3d", "image", "import", "-c", NAME, *images)


def create_cluster() -> None:
    if TOOL == "kind":
        sh("kind", "create", "cluster", "--name", NAME, "--config", "deploy/k8s/kind.yaml", "--wait", "180s")
    else:
        # fmt: off
        sh("k3d", "cluster", "create", NAME, "--no-lb", "--wait", "--timeout", "240s",
           "--api-port", f"127.0.0.1:{os.environ.get('CLUSTER_PORT', '16443')}",
           "-p", "127.0.0.1:18100:30080@server:0:direct", "-p", "127.0.0.1:19100:30090@server:0:direct",
           "--k3s-arg", "--disable=traefik@server:0", "--kubeconfig-update-default=false")
        # fmt: on


def save_access() -> None:
    KUBE.parent.mkdir(exist_ok=True)
    KUBE.touch(0o600)
    KUBE.write_text(
        sh(*(("kind", "get", "kubeconfig", "--name") if TOOL == "kind" else ("k3d", "kubeconfig", "get")), NAME)
    )


def install_keda() -> None:
    url, digest = KEDA
    text = urllib.request.urlopen(url, timeout=60).read()  # noqa: S310
    if hashlib.sha256(text).hexdigest() != digest:
        raise RuntimeError(f"{url} is not the file we have checked")
    sh("kubectl", "apply", "--server-side", "-f", "-", stdin=text.decode())
    sh("kubectl", "-n", "keda", "rollout", "status", "deploy", "--timeout=240s")


def keys() -> dict[str, str]:
    """The secrets of the installation: from the cluster if they are there, otherwise new random ones."""
    names = {"encryption-key": "HOOKDRILL_ENCRYPTION_KEY", "bootstrap-api-key": "HOOKDRILL_BOOTSTRAP_API_KEY",
             "receiver-secret": "RECEIVER_SECRET"}  # fmt: skip
    template = "{{range $k, $v := .data}}{{$k}}={{$v | base64decode}}\n{{end}}"
    there = kubectl("get", "secret", "hookdrill", "-o", f"go-template={template}", check=False)
    if there:
        found = dict(line.split("=", 1) for line in there.splitlines() if "=" in line)
        base.ENV.update({env: found[k] for k, env in names.items()})
        return {}
    password = base.secrets.token_hex(16)
    return {k: base.ENV[env] for k, env in names.items()} | {
        "postgres-password": password,
        "database-url": f"postgresql://hookdrill:{password}@postgres:5432/hookdrill",
        "redis-url": "redis://redis:6379/0",
    }


def up() -> None:
    t0 = time.monotonic()

    def say(text: str) -> None:
        print(f"   {time.monotonic() - t0:5.0f}s  {text}", flush=True)

    if not os.environ.get("HOOKDRILL_IMAGE_READY"):
        base.docker("build", "-q", "-t", "hookdrill:k8s-1", ".")
    base.docker("tag", "hookdrill:k8s-1", "hookdrill:k8s-2")  # "the next version": the same program under another name
    say("image built")
    if not cluster_exists():
        create_cluster()
        say(f"{TOOL} cluster created")
    save_access()
    until("Kubernetes answers", lambda: "Ready" in sh("kubectl", "get", "nodes", check=False).split(), 120)
    load_images()
    say(f"Kubernetes {server_version()} has the image")
    sh("kubectl", "create", "namespace", NS, check=False)
    install_keda()
    say("KEDA runs")
    if new := keys():
        # Through stdin, so that no secret is visible in the process list.
        secret = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "hookdrill"}, "stringData": new}
        kubectl("apply", "-f", "-", stdin=json.dumps(secret))
    kubectl("apply", "-f", "deploy/k8s/local.yaml")
    for part in ("statefulset/postgres", "statefulset/redis", "statefulset/redpanda", "deploy/receiver"):
        kubectl("rollout", "status", part, "--timeout=300s")
    say("Postgres, Redis, Redpanda and the receiver run")
    helm()
    # `helm --wait` does not look at this one: with a wrong address everything runs, and nothing ever scales.
    kubectl("wait", "--for=condition=Ready", "scaledobject/hookdrill-worker", "--timeout=120s")
    say("chart installed")
    until("the API answers", lambda: call(base.API, "GET", "/healthz")["status"] == "ok")


def server_version() -> str:
    return str(json.loads(sh("kubectl", "version", "-o", "json"))["serverVersion"]["gitVersion"])


def down() -> None:
    if TOOL == "kind":
        sh("kind", "delete", "cluster", "--name", NAME, check=False)
    else:
        sh("k3d", "cluster", "delete", NAME, check=False)
    base.docker("rmi", "hookdrill:k8s-1", "hookdrill:k8s-2", check=False)
    KUBE.unlink(missing_ok=True)


# ------------------------------------------------------------------ watching
class Watch:
    """Writes down every two seconds how many workers there are, what is waiting, and how many connections are open."""

    def __init__(self, d: Drill) -> None:
        self.d, self.rows, self.end = d, [], threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self.end.is_set():
            with contextlib.suppress(RuntimeError, ValueError, IndexError):
                self.rows.append(self.look())
            self.end.wait(2)

    def look(self) -> dict[str, float]:
        info = kubectl("exec", "redis-0", "--", "redis-cli", "XINFO", "GROUPS", "hookdrill:work").splitlines()
        group = dict(zip(info[::2], info[1::2], strict=False))
        wanted = kubectl("get", "deploy", "hookdrill-worker", "-o", "jsonpath={.spec.replicas} {.status.readyReplicas}")
        want, _, have = wanted.partition(" ")
        connections = sql("SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend'")
        return {
            "t": round(time.monotonic() - self.d.t0, 1),
            "wanted": int(want or 0),
            "ready": int(have or 0),
            "waiting": int(group.get("lag") or 0),
            "in_progress": int(group.get("pending") or 0),
            "connections": int(connections[0][0]) - 1,  # without our own
        }

    def __enter__(self) -> Watch:
        self.thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.end.set()
        self.thread.join()

    def max(self, what: str) -> int:
        return int(max((r[what] for r in self.rows), default=0))

    def show(self) -> None:
        print("          time   workers wanted   ready   waiting   in progress   connections")
        last, shown = None, 0.0
        for r in self.rows:
            now = (r["wanted"], r["ready"])
            if now != last or r["t"] - shown >= 10:
                print(f"        {r['t']:5.0f}s {r['wanted']:12.0f} {r['ready']:10.0f} {r['waiting']:9.0f} "
                      f"{r['in_progress']:10.0f} {r['connections']:12.0f}", flush=True)  # fmt: skip
                last, shown = now, r["t"]
        if out := os.environ.get("DRILL_OUT"):
            pathlib.Path(out, f"{self.d.name}.json").write_text(json.dumps(self.rows))


# ------------------------------------------------------------------ the drills
def smoke(d: Drill) -> None:
    """The chart works: 30 webhooks are received, delivered, and arrive in both consumers of the event bus."""
    d.setup()
    d.sender.stream(d.make_ids(30), 10)
    d.promises()
    d.finish()
    applied = [r[0] for r in sql("SELECT name FROM schema_migrations ORDER BY 1")]
    files = sorted(p.name for p in (ROOT / "app/migrations").glob("*.sql"))
    d.check(applied == files, f"the migration job has applied {len(applied)} of {len(files)} migrations")


def spike(d: Drill) -> None:
    """More work than one worker can do. KEDA adds workers, the queue empties, and the workers go away again."""
    d.setup()
    until("one worker", lambda: len(pods("worker")) == 1, 180)
    fail("?delay=1")  # 20 deliveries at a time, 1 s each: one worker manages 20 per second
    with Watch(d) as w:
        d.sender.stream(d.make_ids(3000), 80)
        d.say("sent 3000 webhooks, 80 per second; one worker manages 20")
        until("all delivered", lambda: d.open_deliveries() == 0, 240)
        d.say("the queue is empty")
        fail()
        until("only one worker is left", lambda: len(pods("worker")) == 1, 240)
        d.say("back to one worker")
    w.show()
    d.promises()
    d.check(w.max("waiting") > 100, f"the fault was real: up to {w.max('waiting')} deliveries were waiting")
    d.check(w.max("ready") >= 4, f"the number of workers went from 1 to {w.max('ready')} (limit 6) and back to 1")
    d.check(w.max("connections") <= 50, f"at most {w.max('connections')} database connections, 50 are allowed")
    d.finish()


def rolling_update(d: Drill) -> None:
    """A new version while webhooks come in: every pod is replaced, no webhook is lost, no request is refused."""
    d.setup()
    fail("?delay=0.5")
    old = {name for part in ("api", "worker") for name in pods(part)}
    tag = "k8s-2" if image_of("api").endswith("k8s-1") else "k8s-1"
    with Watch(d) as w, d.sender.during(d.make_ids(20_000), 40):
        time.sleep(3)
        t0 = time.monotonic()
        helm(f"image.tag={tag}")
        d.say(f"update to {tag} finished after {time.monotonic() - t0:.0f} s")
        until("the old pods are gone", lambda: not old & all_pods(), 90)
        time.sleep(2)
    d.promises()
    left = old & {name for part in ("api", "worker") for name in pods(part)}
    d.check(not left and image_of("api").endswith(tag), f"the fault was real: all {len(old)} pods were replaced")
    first = Counter(a[0] for a in d.sender.answers.values())
    bad = sum(first.values()) - first["accepted"]
    d.say(f"first answer to {len(d.sender.answers)} webhooks: {dict(first)}")
    d.check(first["refused"] == 0, "no webhook was refused during the update")
    d.check(bad <= len(d.sender.answers) * 0.01, f"at most 1 % had to be sent again because a connection broke ({bad})")
    d.say(f"at most {w.max('connections')} database connections while old and new pods ran together")
    d.finish()
    gone = d.attempts("abandoned")
    d.check(gone == 0, f"the old workers finished what they had begun ({gone} deliveries taken over)")
    fail()


def bad_update(d: Drill) -> None:
    """A version that cannot start. The update must stop by itself, while the old version keeps working."""
    d.setup()
    old = set(pods("api"))
    with d.sender.during(d.make_ids(20_000), 20):
        try:
            helm("config.HOOKDRILL_DB_ACQUIRE_TIMEOUT_S=soon", wait_s=45)  # not a number: the program ends at once
            stopped = False
        except RuntimeError:
            stopped = True
        d.say("the update has given up after 45 s")
        broken = set(pods("api")) - old
        d.check(stopped and bool(broken), f"the fault was real: {len(broken)} new API pod that never became ready")
        d.check(old <= set(pods("api")), f"all {len(old)} old API pods are still there")
        sh("helm", "rollback", NAME, "-n", NS, "--wait", "--timeout", "180s")
        d.say("rolled back")
    d.promises()
    first = Counter(a[0] for a in d.sender.answers.values())
    d.check(set(first) == {"accepted"}, f"the senders have noticed nothing: {dict(first)}")
    d.finish()


def pod_killed(d: Drill) -> None:
    """Delete a worker and an API pod without any warning, while they are working."""
    d.setup()
    pause_scaling(2)
    until("two workers", lambda: ready("worker") == 2, 120)
    fail("?delay=4")  # longer than Kubernetes waits after a forced deletion
    with d.sender.during(d.make_ids(20_000), 8):
        time.sleep(4)
        victims = [next(iter(pods("worker"))), next(iter(pods("api")))]
        kill_now(victims[0])
        kill_now(victims[1])
        d.say(f"killed {victims[0]} and {victims[1]} (deleted by force)")
        until("replacements are ready", lambda: ready("worker") == 2 and ready("api") == 2, 120)
        d.say("Kubernetes has started replacements")
    d.promises()
    d.check(not set(victims) & all_pods(), "both pods are gone, new ones have other names")
    fail()
    d.finish()
    gone = d.attempts("abandoned")
    d.check(gone > 0, f"the fault was real: {gone} deliveries were taken over from the dead worker")
    pause_scaling(None)


def node_drain(d: Drill) -> None:
    """Somebody empties a node for maintenance and asks for both API pods at once. Only one may go at a time."""
    d.setup()
    names = list(pods("api"))
    with d.sender.during(d.make_ids(20_000), 20):
        time.sleep(1)
        answers = [evict(n) for n in names]
        d.check(
            answers[0] == "ok" and "disruption budget" in answers[1], "the second eviction is refused by the budget"
        )
        until("the second one may go later", lambda: evict(names[1]) == "ok", 120)
        until("two new pods", lambda: ready("api") == 2 and not set(names) & all_pods(), 120)
        d.say("both pods were moved, one after the other")
    d.promises()
    first = Counter(a[0] for a in d.sender.answers.values())
    d.check(first["refused"] == 0, f"no webhook was refused: {dict(first)}")
    d.finish()


def too_many_connections(d: Drill) -> None:
    """Why scaling has a limit: more workers than Postgres has connections make everything worse, not faster."""
    d.setup()
    bigger = ("worker.autoscaling.max=20", "database.poolSize=5")
    try:
        helm(*bigger)
        said = ""
    except RuntimeError as e:
        said = str(e)
    m = re.search(r"can open (\d+) database connections, but only (\d+)", said)
    d.check(bool(m), f"the chart refuses to install this: {m.group(0) if m else said[:200]}")
    d.say("now with a lie about the database (maxConnections=500), to see what the check protects from")
    helm(*bigger, "database.maxConnections=500", "worker.autoscaling.min=20")
    d.say(f"installed, {ready('worker')} workers are ready, and nothing looks wrong: without work each opens only 2")
    fail("?delay=0.1")
    d.sender.flood(d.make_ids(4800), 240)
    refused = kubectl("logs", "postgres-0", "--since=40s").count("too many clients already")
    d.check(refused > 0, f"the fault was real: Postgres (60) refused {refused} connections during the wave")
    first = Counter(a[0] for a in d.sender.answers.values())
    d.say(f"first answer to the senders: {dict(first)}")
    fail()
    # The repair is not `helm upgrade`: its migration job needs a connection too. First fewer workers.
    pause_scaling(2)
    until("only two workers", lambda: len(pods("worker")) == 2, 120)
    d.say("autoscaling paused at 2 workers, now the right values can be installed")
    helm()
    pause_scaling(None)
    until("back to normal", lambda: ready("worker") <= 6 and ready("api") == 2, 180)
    d.promises()
    d.finish()


def all_pods() -> set[str]:
    return set(kubectl("get", "pods", "-o", "jsonpath={.items[*].metadata.name}").split())


def image_of(part: str) -> str:
    return kubectl("get", "deploy", f"hookdrill-{part}", "-o", "jsonpath={.spec.template.spec.containers[0].image}")


def pause_scaling(workers: int | None) -> None:
    how = "-" if workers is None else f"={workers}"
    kubectl("annotate", "scaledobject", "hookdrill-worker", f"autoscaling.keda.sh/paused-replicas{how}", "--overwrite")


def kill_now(pod: str) -> None:
    """Without a grace period. Kubernetes may still give the process a moment; deliveries here take longer than that."""
    kubectl("delete", "pod", pod, "--grace-period=0", "--force")


def evict(pod: str) -> str:
    body = {"apiVersion": "policy/v1", "kind": "Eviction", "metadata": {"name": pod, "namespace": NS}}
    try:
        kubectl("create", "--raw", f"/api/v1/namespaces/{NS}/pods/{pod}/eviction", "-f", "-", stdin=json.dumps(body))
        return "ok"
    except RuntimeError as e:
        return str(e)


DRILLS: dict[str, Callable[[Drill], None]] = {
    f.__name__: f for f in (smoke, spike, rolling_update, bad_update, pod_killed, node_drain, too_many_connections)
}


@contextlib.contextmanager
def system() -> Iterator[None]:
    existed = cluster_exists()
    try:
        if existed:
            print(f"Using the {TOOL} cluster that is there. To load changed code into it: k8s.py up", flush=True)
            save_access()
            keys()
        else:
            print(f"Starting Hookdrill in a {TOOL} cluster ...", flush=True)
            up()
        yield
    finally:
        if not existed and os.environ.get("DRILL_KEEP") != "1":
            down()


def main() -> int:
    names = sys.argv[1:] or list(DRILLS)
    if names == ["down"]:
        down()
        return 0
    if names == ["up"]:
        up()
        print(
            f"\nexport KUBECONFIG={KUBE}\nkubectl -n {NS} get pods\nScreen: http://localhost:{base.API}   Key:\n"
            f"kubectl -n {NS} get secret hookdrill -o "
            "go-template='{{index .data \"bootstrap-api-key\" | base64decode}}'"
        )
        return 0
    return base.run_all(
        names,
        DRILLS,
        system,
        lambda: kubectl("get", "pods,events", "--sort-by=.metadata.creationTimestamp", check=False),
    )


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env bash
# Before and after on the same CPU budget: loadtest/compare.sh OLD_COMMIT NEW_COMMIT [RATE] [ROUNDS]
# Runs old, new, and new with PgBouncer in turn (30 s each), so other work on a shared machine disturbs all of them alike.
# PGBOUNCER=0 leaves the third one out. CPU per webhook says more than speed when other work runs on the machine.
# Each run starts with an empty database. Output: one JSON line per run, then the medians. About 90 seconds per run.
set -euo pipefail
cd "$(dirname "$0")/.."
OLD=$1 NEW=$2 RATE=${3:-1000} ROUNDS=${4:-3}
P=hookdrillcompare
W=$(mktemp -d); mkdir "$W/out"; chmod 755 "$W"; chmod 777 "$W/out"
rand() { head -c 32 /dev/urandom | base64 | tr -d '\n'; }
HOOKDRILL_ENCRYPTION_KEY=$(rand | tr '+/' '-_')
RECEIVER_SECRET=whsec_$(rand)
HOOKDRILL_BOOTSTRAP_API_KEY=hkd_$(rand | tr '+/' '-_' | tr -d '=')
export HOOKDRILL_ENCRYPTION_KEY RECEIVER_SECRET HOOKDRILL_BOOTSTRAP_API_KEY
export HOOKDRILL_MAX_BACKLOG=2000 HOOKDRILL_BACKOFF_BASE_S=0.5 HOOKDRILL_BACKOFF_CAP_S=10
stop() { docker compose -p "$P" down -v --remove-orphans >/dev/null 2>&1 || true; }
trap 'stop; rm -rf "$W"' EXIT

for commit in "$OLD" "$NEW"; do
  mkdir -p "$W/$commit"; git archive "$commit" | tar -x -C "$W/$commit"
  # The same load generator and the same load balancer for both: the old nginx.conf ran out of file descriptors.
  cp loadtest/k6.js loadtest/nginx.conf "$W/$commit/loadtest/"
done

run() {  # name commit [extra compose file]
  local dc=(docker compose --env-file /dev/null -p "$P" -f docker-compose.yml -f loadtest/compose.bench.yml) services=(postgres redis api worker receiver lb)
  if [ -n "${3:-}" ]; then dc+=(-f "$3"); services+=(pgbouncer); fi
  stop
  ( cd "$W/$2"; "${dc[@]}" up -d --build --wait "${services[@]}" >"$W/up.log" 2>&1 ) || { tail -20 "$W/up.log" >&2; exit 1; }
  docker run --rm --network "${P}_default" curlimages/curl:8.10.1 -fsS -X POST "http://receiver:9000/fail?rate=0.05" >/dev/null
  local before; before=$(cpu)
  docker run --rm --network "${P}_default" -v "$PWD/loadtest:/lt:ro" -v "$W/out:/out" -e BASE=http://lb:8080 \
    -e API_KEY="$HOOKDRILL_BOOTSTRAP_API_KEY" -e RECEIVER_SECRET="$RECEIVER_SECRET" -e RUN="c$(date +%s)" -e RATE="$RATE" \
    -e DURATION=30s -e MAX_REFUSED=1 -e P95_MS=60000 \
    grafana/k6:0.54.0 run --quiet --summary-export /out/k6.json /lt/k6.js >"$W/k6.log" 2>&1 \
    || [ $? = 99 ] || { tail -20 "$W/k6.log" >&2; exit 1; }   # 99 = a limit was crossed, the numbers are still good
  python3 - "$1" "$2" "$W/out/k6.json" "$before" "$(cpu)" "$(head -1 /proc/pressure/cpu)" <<'PY' | tee -a "$W/runs"
import json, sys
name, commit, path, before, after, pressure = sys.argv[1:]
m = json.load(open(path))["metrics"]
n = lambda k: int(m.get(k, {}).get("count", 0))
seconds = m["iterations"]["count"] / m["iterations"]["rate"]
print(json.dumps({
    "run": name, "commit": commit, "accepted_per_s": round(n("accepted_202") / seconds), "p50_ms": round(m["accepted_ms"]["med"]),
    "p95_ms": round(m["accepted_ms"]["p(95)"]), "refused": n("refused_503"), "errors": n("unexpected_errors"),
    "not_sent": n("dropped_iterations"), **{f"{k}_cpu_ms_per_webhook": round((v - json.loads(before)[k]) / 1000 / n("accepted_202"), 2) for k, v in json.loads(after).items()},
    "host_cpu_pressure": pressure.split("avg60=")[1].split()[0]}))
PY
}
cpu() {  # microseconds used so far, all containers of a service together
  local s c n out=""
  for s in postgres redis api worker; do
    n=0
    for c in $(docker ps -q --filter "label=com.docker.compose.project=$P" --filter "label=com.docker.compose.service=$s"); do
      n=$((n + $(docker exec "$c" awk '/^usage_usec/{print $2}' /sys/fs/cgroup/cpu.stat)))
    done
    out="$out, \"$s\": $n"
  done
  echo "{${out#, }}"
}

for _ in $(seq "$ROUNDS"); do
  run old "$OLD"
  run new "$NEW"
  [ "${PGBOUNCER:-1}" = 0 ] || run new+pgbouncer "$NEW" loadtest/compose.pgbouncer.yml
done
python3 - "$W/runs" <<'PY'
import json, statistics, sys
runs = [json.loads(line) for line in open(sys.argv[1])]
for name in dict.fromkeys(r["run"] for r in runs):
    mine = [r for r in runs if r["run"] == name]
    print(f"median {name}: " + ", ".join(f"{k} {statistics.median(r[k] for r in mine):g}" for k in ("accepted_per_s", "p50_ms", "p95_ms", *(k for k in mine[0] if "_cpu_ms_" in k))))
PY

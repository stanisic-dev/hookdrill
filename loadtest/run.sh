#!/usr/bin/env bash
# Full benchmark (about 7 minutes): starts the stack with a fixed CPU budget, runs k6 inside the compose
# network, reads the results from Prometheus and the API. Output: loadtest/results/
# Exit code: 0 = every threshold held and nothing is missing, 1 = not, anything else = the test itself broke.
# SHORT=1 runs every scenario for 10 s: it checks the script, the numbers are not useful.
set -euo pipefail
cd "$(dirname "$0")/.."
. loadtest/lib.sh
P=hookdrillbench
OUT=$PWD/loadtest/results; mkdir -p "$OUT"
find "$OUT" -maxdepth 1 -type f -delete   # old files must never be mistaken for new results
chmod 777 "$OUT"   # k6 writes its summary as a non-root user
# Throw-away secrets for a throw-away stack; .env is not used.
rand() { head -c 32 /dev/urandom | base64 | tr -d '\n'; }
HOOKDRILL_ENCRYPTION_KEY=$(rand | tr '+/' '-_')
RECEIVER_SECRET=whsec_$(rand)
HOOKDRILL_BOOTSTRAP_API_KEY=hkd_$(rand | tr '+/' '-_' | tr -d '=')
export HOOKDRILL_ENCRYPTION_KEY RECEIVER_SECRET HOOKDRILL_BOOTSTRAP_API_KEY
export PROMETHEUS_PORT=${PROMETHEUS_PORT:-19090}
export HOOKDRILL_MAX_BACKLOG=2000 HOOKDRILL_BACKOFF_BASE_S=0.5 HOOKDRILL_BACKOFF_CAP_S=10
DC=(docker compose --env-file /dev/null -p "$P" -f docker-compose.yml -f loadtest/compose.bench.yml --profile monitoring)
NET="${P}_default"
cleanup() { "${DC[@]}" down -v --remove-orphans >/dev/null 2>&1 || true; }
trap cleanup EXIT

call() { docker run --rm --network "$NET" curlimages/curl:8.10.1 -fsS -H "authorization: Bearer $HOOKDRILL_BOOTSTRAP_API_KEY" "$@"; }
stats() { call http://api:8000/v1/stats; }
open_deliveries() {  # not finished yet
  stats | python3 -c "import json,sys; d=json.load(sys.stdin)['deliveries']; print(sum(v for k,v in d.items() if k not in ('delivered','dead')))"
}
k6run() {  # name rate duration max_refused_rate p95_ms
  local code=0 duration=$3
  if [ -n "${SHORT:-}" ]; then duration=10s; fi
  START=$(date +%s)
  docker run --rm --network "$NET" -v "$PWD/loadtest:/lt:ro" -v "$OUT:/out" -e BASE=http://lb:8080 \
    -e API_KEY="$HOOKDRILL_BOOTSTRAP_API_KEY" -e RECEIVER_SECRET="$RECEIVER_SECRET" \
    -e RUN="$1-$(date +%s)" -e RATE="$2" -e DURATION="$duration" -e MAX_REFUSED="$4" -e P95_MS="$5" -e LOG_IDS=1 \
    grafana/k6:0.54.0 run --quiet --console-output "/out/$1-ids.log" --log-format raw --summary-export "/out/$1-k6.json" /lt/k6.js > "$OUT/$1-k6.txt" 2>&1 || code=$?
  END=$(date +%s)
  check_k6 "$1" "$code" "$OUT/$1-k6.txt"
}
measure() {  # name
  sleep 12   # let the workers drain and Prometheus scrape (every 5 s)
  python3 loadtest/measure.py "http://127.0.0.1:$PROMETHEUS_PORT" "$START" "$END" > "$OUT/$1-prom.json"
  echo "== $1"; cat "$OUT/$1-prom.json"
}

cleanup
"${DC[@]}" up -d --build --wait postgres redis api worker receiver lb prometheus
{
  echo "code: ${CODE_SHA:-$(git rev-parse --short HEAD 2>/dev/null || echo unknown)}"
  nproc; lscpu | grep -E "Model name"
  echo "cpu pressure at start: $(head -1 /proc/pressure/cpu)"
  docker ps --filter "name=${P}-" --format "{{.Names}}" | sort | xargs docker inspect --format "{{.Name}} NanoCpus={{.HostConfig.NanoCpus}}"
} > "$OUT/host.txt"
# 5 % of the deliveries get a 500 from the receiver, so retries are always in play.
call -X POST "http://receiver:9000/fail?rate=0.05" >/dev/null

# 1) 2) 3) steady load: no refusals expected, and a latency limit for accepted webhooks
for rate in 100 200 400; do
  k6run "steady$rate" $rate 1m 0.01 500; measure "steady$rate"
done
# 4) overload: more than this budget can take. Refusing is fine; errors and slow accepts are not.
k6run overload1000 1000 1m 1 2000; measure overload1000
# 5) backpressure: workers stopped, the backlog reaches its limit (2000) and the API must refuse
"${DC[@]}" stop worker
k6run backpressure 400 30s 1 2000; measure backpressure
# 6) recovery: workers back; how long until nothing is waiting. The times come from Postgres: asking from outside
# takes seconds on a busy machine and would be counted as slowness of Hookdrill.
BACKLOG=$(open_deliveries); T0=$(date +%s)
"${DC[@]}" start worker
for _ in $(seq 1 300); do [ "$(open_deliveries)" = "0" ] && break; sleep 0.5; done
"${DC[@]}" exec -T postgres psql -XAtq -U hookdrill -c "
  SELECT json_build_object('backlog', $BACKLOG, 'seconds_until_first_try', round(first - $T0, 1), 'seconds_from_first_try_to_last_delivery', round(last - first, 1),
    'per_s', round($BACKLOG / (last - first), 1))
  FROM (SELECT extract(epoch FROM min(started_at)) AS first FROM delivery_attempts WHERE started_at > to_timestamp($T0)) a,
       (SELECT extract(epoch FROM max(finished_at)) AS last FROM deliveries) d" | tee "$OUT/recovery.json"
# 7) every accepted webhook must have arrived: compare the ids on all three sides
"${DC[@]}" exec -T postgres psql -XAtq -F ' ' -U hookdrill \
  -c "SELECT e.external_id, replace(e.id::text, '-', ''), d.status FROM events e JOIN deliveries d ON d.event_id=e.id" > "$OUT/postgres-ids.log"
call "http://receiver:9000/effects" > "$OUT/receiver-ids.log"
call http://receiver:9000/received | python3 -c "import json,sys; d=json.load(sys.stdin); print(json.dumps({k: d[k] for k in ('count','repeated')}))" > "$OUT/final-receiver.json"
python3 loadtest/reconcile.py "$OUT" | tee "$OUT/reconcile.json" || FAILED_SCENARIOS+=("reconcile")
finish

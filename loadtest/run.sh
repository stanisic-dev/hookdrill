#!/usr/bin/env bash
# Full benchmark: build, start the stack with a fixed CPU budget, run k6 inside the compose network,
# read the results from Prometheus and /stats. Output: loadtest/results/*.json
# Exit code: 0 = every threshold held, 1 = a threshold was crossed or an event is missing, other = k6 broke.
set -euo pipefail
cd "$(dirname "$0")/.."
P=triagebench
OUT=loadtest/results; mkdir -p "$OUT"; chmod 777 "$OUT"   # k6 container writes its summary as a non-root user
DC=(docker compose -p "$P" -f docker-compose.yml -f loadtest/compose.bench.yml)
NET="${P}_default"
. loadtest/lib.sh
cleanup() { "${DC[@]}" down -v --remove-orphans >/dev/null 2>&1 || true; }
trap cleanup EXIT

k6run() {  # name rate duration max_refused_rate p95_ms
  local code=0
  START=$(date +%s)
  docker run --rm --network "$NET" -v "$PWD/loadtest:/lt" -e BASE=http://lb:8080 -e SECRET=dev-secret-change-me \
    -e RUN="$1-$(date +%s)" -e RATE="$2" -e DURATION="$3" -e MAX_REFUSED="$4" -e P95_MS="$5" \
    grafana/k6:0.54.0 run --quiet \
    --summary-export "/lt/results/$1-k6.json" /lt/k6.js > "$OUT/$1-k6.txt" 2>&1 || code=$?
  END=$(date +%s)
  check_k6 "$1" "$code" "$OUT/$1-k6.txt"
}
stats() { docker run --rm --network "$NET" curlimages/curl:8.10.1 -s http://api:8000/stats; }
measure() {  # name
  sleep 15   # let the workers drain and Prometheus scrape (scrape interval 5 s)
  python3 loadtest/measure.py http://127.0.0.1:9090 "$START" "$END" > "$OUT/$1-prom.json"
  stats > "$OUT/$1-stats.json"
  echo "== $1"; cat "$OUT/$1-prom.json"; cat "$OUT/$1-stats.json"; echo
}
open_events() {  # events not yet done/dead, from /stats
  stats | python3 -c "import json,sys; e=json.load(sys.stdin)['events']; print(sum(v for k,v in e.items() if k not in ('done','dead')))"
}

cleanup
# Backlog limit 2000 for the whole run: the normal scenarios stay far below it, and the backpressure
# scenario does not need an API restart (which would itself cause errors at the load balancer).
WORKERS=${WORKERS:-2} TRIAGE_MAX_BACKLOG=2000 TRIAGE_MOCK_FAIL_RATE=0.05 TRIAGE_MOCK_LATENCY_MS=40 "${DC[@]}" up -d --build --wait
nproc > "$OUT/host.txt"; lscpu | grep -E "Model name|^CPU\(s\)" >> "$OUT/host.txt"
head -1 /proc/pressure/cpu | sed "s/^/cpu pressure at start: /" >> "$OUT/host.txt"
python3 -c "import time;t=time.perf_counter();s=sum(i*i for i in range(5_000_000));print('python 5M-loop seconds (host speed check):',round(time.perf_counter()-t,2))" >> "$OUT/host.txt"
docker ps --filter "name=${P}-" --format "{{.Names}}" | xargs docker inspect --format "{{.Name}} NanoCpus={{.HostConfig.NanoCpus}}" >> "$OUT/host.txt"

# 1) light load: 50 events/s for 2 minutes (latency when the system is not saturated)
k6run steady50 50 2m 0.01 500; measure steady50
# 2) medium load: 100 events/s for 2 minutes
k6run steady100 100 2m 0.01 500; measure steady100
# 3) overload: 300 events/s for 1 minute (finds the saturation point; k6 drops what it cannot send)
k6run overload300 300 1m 1 2000; measure overload300
# 4) backpressure: workers stopped -> backlog reaches the limit -> API must answer 503 instead of growing without bound
"${DC[@]}" stop worker
k6run backpressure 300 30s 1 2000; measure backpressure
# 5) recovery: workers back; time until every open event is done (polled every second)
BACKLOG=$(open_events); T0=$(date +%s.%N)
"${DC[@]}" start worker
for _ in $(seq 1 600); do [ "$(open_events)" = "0" ] && break; sleep 1; done
T1=$(date +%s.%N)
python3 -c "b=$BACKLOG; s=$T1-$T0; print('{\"backlog\": %d, \"seconds\": %.1f, \"events_per_s\": %.1f}' % (b, s, b/s))" > "$OUT/recovery.json"
stats > "$OUT/recovery-stats.json"
echo "== recovery"; cat "$OUT/recovery.json" "$OUT/recovery-stats.json"; echo
# 6) every accepted webhook must have ended as a finished event
python3 loadtest/reconcile.py "$OUT" || FAILED_SCENARIOS+=("accepted-vs-finished")
finish

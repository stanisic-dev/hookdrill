#!/usr/bin/env bash
# A million webhooks, and what comes before it. Needs only Docker and Python; every run starts with an empty database.
#
#   loadtest/million.sh find 400 600 800        60 s at each rate: which one can be sustained?
#   loadtest/million.sh run NAME RATE COUNT     COUNT different webhooks at RATE per second, everything working together
#   loadtest/million.sh split NAME RATE COUNT   first only receiving (workers stopped), then only forwarding
#
# CPU budget: APIS, WORKERS (1 CPU each), PG_CPUS; the rest is in compose.bench.yml. Output: loadtest/results/million/NAME.json,
# one line per run. A run is good (exit code 0) when all ids agree: promised to the sender = stored = delivered = done by the receiver.
set -euo pipefail
cd "$(dirname "$0")/.."
export APIS=${APIS:-4} WORKERS=${WORKERS:-4} PG_CPUS=${PG_CPUS:-4.0} PG_MEMORY=${PG_MEMORY:-2G} RECEIVER_MEMORY=3G
export HOOKDRILL_BACKOFF_BASE_S=0.5 HOOKDRILL_BACKOFF_CAP_S=10
P=hookdrillmillion
RES=$PWD/loadtest/results/million; mkdir -p "$RES"
W=$(mktemp -d); chmod 755 "$W"
rand() { head -c 32 /dev/urandom | base64 | tr -d '\n'; }
HOOKDRILL_ENCRYPTION_KEY=$(rand | tr '+/' '-_')
RECEIVER_SECRET=whsec_$(rand)
HOOKDRILL_BOOTSTRAP_API_KEY=hkd_$(rand | tr '+/' '-_' | tr -d '=')
export HOOKDRILL_ENCRYPTION_KEY RECEIVER_SECRET HOOKDRILL_BOOTSTRAP_API_KEY
DC=(docker compose --env-file /dev/null -p "$P" -f docker-compose.yml -f loadtest/compose.bench.yml)
stop() { "${DC[@]}" down -v --remove-orphans >/dev/null 2>&1 || true; }
trap 'stop; rm -rf "$W"' EXIT
sql() { "${DC[@]}" exec -T postgres psql -XAtq -F ' ' -U hookdrill -c "$1"; }
call() { docker run --rm --network "${P}_default" curlimages/curl:8.10.1 -fsS "$@"; }
open_deliveries() { sql "SELECT count(*) FROM deliveries WHERE status IN ('pending','queued','delivering','retrying')"; }
pressure() { sed -n 's/^some.*total=//p' /proc/pressure/cpu; }  # microseconds in which something waited for a CPU
cpu() {  # microseconds used so far, all containers of a service together
  local s c n out=""
  for s in postgres redis api worker receiver lb; do
    n=0
    for c in $(docker ps -q --filter "label=com.docker.compose.project=$P" --filter "label=com.docker.compose.service=$s"); do
      n=$((n + $(docker exec "$c" awk '/^usage_usec/{print $2}' /sys/fs/cgroup/cpu.stat)))
    done
    out="$out, \"$s\": $n"
  done
  echo "{${out#, }}"
}
drain() { while [ "$(open_deliveries)" != 0 ]; do sleep 1; [ "$SECONDS" -lt "$1" ] || { echo "still not finished" >&2; return 1; }; done; }

one() {  # mode name rate count
  local mode=$1 name=$2 rate=$3 count=$4 out=$W/$2 seconds backlog=10000 before press start code=0
  # 2 % of the requests are repeated ids on purpose, a few may be refused, and on a busy machine k6 cannot send all of them:
  # send EXTRA % more, so that COUNT different ones get in.
  seconds=$(((count * (100 + ${EXTRA:-4}) / 100 + rate - 1) / rate))
  [ "$mode" = split ] && backlog=100000000
  rm -rf "$out"; mkdir "$out"; chmod 777 "$out"
  [ "$(df --output=avail -BG / | tail -1 | tr -dc 0-9)" -ge $((15 + count / 50000)) ] || { echo "not enough free disk" >&2; exit 2; }
  stop
  HOOKDRILL_MAX_BACKLOG=$backlog "${DC[@]}" up -d --build --wait postgres redis api worker receiver lb >"$W/up.log" 2>&1 || { tail -20 "$W/up.log" >&2; exit 2; }
  call -X POST "http://receiver:9000/fail?rate=0.05" >/dev/null   # 5 % of the deliveries fail, so there are always retries
  [ "$mode" = split ] && "${DC[@]}" stop worker >/dev/null 2>&1
  before=$(cpu) press=$(pressure) start=$(date +%s%N)
  docker run --rm --network "${P}_default" -v "$PWD/loadtest:/lt:ro" -v "$out:/out" -e BASE=http://lb:8080 \
    -e API_KEY="$HOOKDRILL_BOOTSTRAP_API_KEY" -e RECEIVER_SECRET="$RECEIVER_SECRET" -e RUN="m$(date +%s)" -e RATE="$rate" -e DURATION="${seconds}s" \
    -e MAX_REFUSED=0.01 -e P95_MS=2000 -e VUS=600 -e MAXVUS=2000 -e LOG_IDS=1 \
    grafana/k6:0.54.0 run --quiet --console-output /out/run-ids.log --log-format raw --summary-export /out/k6.json /lt/k6.js >"$W/k6.log" 2>&1 || code=$?
  [ $code = 0 ] || [ $code = 99 ] || { tail -20 "$W/k6.log" >&2; exit 2; }   # 99 = a limit was crossed, the numbers are still good
  local waiting; waiting=$(open_deliveries)
  [ "$mode" = split ] && "${DC[@]}" start worker >/dev/null 2>&1
  drain $((SECONDS + 600 + seconds)) || true
  local after; after=$(cpu)
  python3 - "$press" "$(pressure)" "$start" "$(date +%s%N)" "$before" "$after" "$waiting" > "$out/meta.json" <<'PY'
import json, sys
p0, p1, t0, t1, before, after, waiting = sys.argv[1:]
before, after = json.loads(before), json.loads(after)
# A container that was stopped and started again counts from zero.
print(json.dumps({"waiting_when_sending_ended": int(waiting), "host_waited_for_cpu_percent": round((int(p1) - int(p0)) / ((int(t1) - int(t0)) / 1e5), 1),
                  "cpu_s": {k: round((v - before[k] if v >= before[k] else v) / 1e6, 1) for k, v in after.items()}}))
PY
  sql "SELECT e.external_id, replace(e.id::text, '-', ''), d.status FROM events e JOIN deliveries d ON d.event_id=e.id" > "$out/postgres-ids.log"
  call http://receiver:9000/effects > "$out/receiver-ids.log"
  call http://receiver:9000/received | python3 -c "import json,sys; d=json.load(sys.stdin); print(json.dumps({k: d[k] for k in ('count','repeated')}))" > "$out/final-receiver.json"
  # Both sides separately, minute by minute: does it stay as fast when the tables grow?
  sql "SELECT 'in', floor(extract(epoch FROM received_at - min(received_at) OVER ()) / 60)::int FROM events" | sort | uniq -c > "$out/minutes.txt"
  sql "SELECT 'out', floor(extract(epoch FROM finished_at - (SELECT min(started_at) FROM delivery_attempts)) / 60)::int FROM deliveries WHERE finished_at IS NOT NULL" | sort | uniq -c >> "$out/minutes.txt"
  sql "SELECT json_build_object('receiving_s', (SELECT extract(epoch FROM max(received_at) - min(received_at)) FROM events),
      'forwarding_s', (SELECT extract(epoch FROM max(finished_at)) FROM deliveries) - (SELECT extract(epoch FROM min(started_at)) FROM delivery_attempts),
      'attempts', (SELECT count(*) FROM delivery_attempts), 'database_bytes', pg_database_size('hookdrill'),
      'end_to_end_s', (SELECT json_build_object('p50', percentile_cont(0.5) WITHIN GROUP (ORDER BY s), 'p95', percentile_cont(0.95) WITHIN GROUP (ORDER BY s), 'max', max(s))
                       FROM (SELECT extract(epoch FROM finished_at - created_at) AS s FROM deliveries) x))" > "$out/db.json"
  python3 loadtest/reconcile.py "$out" > "$out/reconcile.json" || true
  python3 - "$mode" "$name" "$rate" "$count" "$out" "$RES/$name.json" "${CODE_SHA:-$(git rev-parse --short HEAD 2>/dev/null || echo unknown)}" <<'PY'
import datetime, hashlib, json, os, pathlib, sys
mode, name, rate, count, out, result, sha = sys.argv[1:]
out = pathlib.Path(out)
k6, db, meta, ids = (json.loads((out / f).read_text()) for f in ("k6.json", "db.json", "meta.json", "reconcile.json"))
m = k6["metrics"]
n = lambda k: int(m.get(k, {}).get("count", 0))
seconds = m["iterations"]["count"] / m["iterations"]["rate"]
minutes = {"in": {}, "out": {}}
for line in (out / "minutes.txt").open():
    c, side, minute = line.split()
    minutes[side][int(minute)] = int(c)
full = lambda side: [round(minutes[side][i] / 60) for i in sorted(minutes[side])][:-1]  # the last minute is not a whole one
r = {
    "name": name, "mode": mode, "commit": sha, "ended": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
    "cpu_budget": {k: os.environ[k] for k in ("APIS", "WORKERS", "PG_CPUS")},
    "offered_per_s": int(rate), "wanted": int(count), "accepted": n("accepted_202"),
    "receiving": {"seconds": round(seconds, 1), "per_s": round(n("accepted_202") / seconds, 1), "answer_ms": {k: round(m["accepted_ms"][k]) for k in ("med", "p(95)", "p(99)", "max")},
                  "refused_503": n("refused_503"), "errors": n("unexpected_errors"), "not_sent_by_k6": n("dropped_iterations"), "duplicates_recognised": n("duplicate_200"), "per_s_each_minute": full("in")},
    "forwarding": {"seconds": round(db["forwarding_s"], 1), "per_s": round(ids["delivered"] / db["forwarding_s"], 1), "attempts": db["attempts"],
                   "end_to_end_s": {k: round(v, 2) for k, v in db["end_to_end_s"].items()}, "per_s_each_minute": full("out")},
    **meta, "cpu_ms_per_webhook": {k: round(v * 1000 / n("accepted_202"), 2) for k, v in meta["cpu_s"].items()},
    "database_mb": round(db["database_bytes"] / 1e6), "ids": ids,
}
r["all_wanted_accepted"] = r["accepted"] >= int(count)
# A fingerprint of the ids that were answered 202. Comparing the three sides is done in reconcile.py, not with this.
promised = sorted(l.strip() for l in (out / "run-ids.log").open() if l.strip() and not l.startswith("?"))
r["sha256_of_promised_ids"] = hashlib.sha256("\n".join(promised).encode()).hexdigest()
pathlib.Path(result).write_text(json.dumps(r, indent=1) + "\n")
print(json.dumps({k: r[k] for k in ("name", "offered_per_s", "accepted", "receiving", "forwarding", "waiting_when_sending_ended", "host_waited_for_cpu_percent", "cpu_ms_per_webhook")} | {"ids_ok": ids["ok"]}), flush=True)
sys.exit(0 if ids["ok"] else 1)
PY
}

mode=$1; shift
case "$mode" in
  find) for rate in "$@"; do one run "find-$rate" "$rate" $((rate * 60)); done ;;
  run | split) one "$mode" "$@" ;;
  *) echo "unknown: $mode" >&2; exit 2 ;;
esac

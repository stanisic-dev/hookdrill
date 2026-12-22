"""Reads Prometheus after a k6 run and prints the numbers used in the README (no numbers are typed by hand)."""

import json
import sys
import urllib.parse
import urllib.request

PROM = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:9090"
WIN = sys.argv[2] if len(sys.argv) > 2 else "2m"
OFF = sys.argv[3] if len(sys.argv) > 3 else "0s"  # ingest window ends when k6 ends (we wait for drain first)


def secs(x: str) -> int:
    return int(x[:-1]) * (60 if x.endswith("m") else 1)


# Processing side includes the drain after k6 stops, so slow (queued) events are not cut off.
FULL = f"{secs(WIN) + secs(OFF)}s"

DEPTH = 'max(triage_queue_depth{part="lag"}) + max(triage_queue_depth{part="pending"})'

Q = {
    "accepted_per_s": f'sum(rate(triage_webhooks_total{{outcome="accepted"}}[{WIN}] offset {OFF}))',
    "duplicates_per_s": f'sum(rate(triage_webhooks_total{{outcome="duplicate"}}[{WIN}] offset {OFF}))',
    "backpressure_per_s": f'sum(rate(triage_webhooks_total{{outcome="backpressure"}}[{WIN}] offset {OFF}))',
    "overloaded_per_s": f'sum(rate(triage_webhooks_total{{outcome="overloaded"}}[{WIN}] offset {OFF}))',
    "done_per_s": f'sum(rate(triage_events_processed_total{{outcome="done"}}[{FULL}]))',
    "retries_per_s": f"sum(rate(triage_retries_total[{FULL}]))",
    "ingest_p95_s": f"histogram_quantile(0.95, sum by (le) (rate(triage_ingest_seconds_bucket[{WIN}] offset {OFF})))",
    "e2e_p50_s": f"histogram_quantile(0.50, sum by (le) (rate(triage_end_to_end_seconds_bucket[{FULL}])))",
    "e2e_p95_s": f"histogram_quantile(0.95, sum by (le) (rate(triage_end_to_end_seconds_bucket[{FULL}])))",
    "e2e_p99_s": f"histogram_quantile(0.99, sum by (le) (rate(triage_end_to_end_seconds_bucket[{FULL}])))",
    "max_queue_depth": f"max_over_time(({DEPTH})[{FULL}:5s])",
    "dlq_total": 'max(triage_queue_depth{part="dlq"})',
}


def q(expr: str) -> float | None:
    url = PROM + "/api/v1/query?" + urllib.parse.urlencode({"query": expr})
    data = json.load(urllib.request.urlopen(url, timeout=20))
    res = data["data"]["result"]
    return round(float(res[0]["value"][1]), 4) if res else None


print(json.dumps({k: q(v) for k, v in Q.items()}, indent=1))

"""Reads Prometheus after a k6 run and prints the numbers used in the README (no numbers are typed by hand).

usage: measure.py PROM_URL START_EPOCH END_EPOCH
  START..END is exactly the k6 run. Ingest numbers use that window; processing numbers use START..now,
  so events still being processed after k6 stopped (the drain) are included.
"""

import json
import sys
import time
import urllib.parse
import urllib.request

PROM, START, END = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
NOW = int(time.time())
LOAD = f"{END - START}s] @ {END}"
FULL = f"{NOW - START}s] @ {NOW}"

DEPTH = (
    'max(triage_queue_depth{part="lag"}) + max(triage_queue_depth{part="pending"})'
    ' + max(triage_queue_depth{part="retry"})'
)

Q = {
    "load_seconds": str(END - START),
    "accepted_per_s": f'sum(rate(triage_webhooks_total{{outcome="accepted"}}[{LOAD}))',
    "duplicates_per_s": f'sum(rate(triage_webhooks_total{{outcome="duplicate"}}[{LOAD}))',
    "backpressure_per_s": f'sum(rate(triage_webhooks_total{{outcome="backpressure"}}[{LOAD}))',
    "overloaded_per_s": f'sum(rate(triage_webhooks_total{{outcome="overloaded"}}[{LOAD}))',
    "ingest_p95_s": f"histogram_quantile(0.95, sum by (le) (rate(triage_ingest_seconds_bucket[{LOAD})))",
    "done_total": f'sum(increase(triage_events_processed_total{{outcome="done"}}[{FULL}))',
    "retries_total": f"sum(increase(triage_retries_total[{FULL}))",
    "dlq_total": f"sum(increase(triage_dlq_total[{FULL}))",
    "e2e_p50_s": f"histogram_quantile(0.50, sum by (le) (rate(triage_end_to_end_seconds_bucket[{FULL})))",
    "e2e_p95_s": f"histogram_quantile(0.95, sum by (le) (rate(triage_end_to_end_seconds_bucket[{FULL})))",
    "e2e_p99_s": f"histogram_quantile(0.99, sum by (le) (rate(triage_end_to_end_seconds_bucket[{FULL})))",
    "max_queue_depth": f"max_over_time(({DEPTH})[{NOW - START}s:5s] @ {NOW})",
}


def q(expr: str) -> float | None:
    if expr.isdigit():
        return float(expr)
    url = PROM + "/api/v1/query?" + urllib.parse.urlencode({"query": expr})
    data = json.load(urllib.request.urlopen(url, timeout=20))
    res = data["data"]["result"]
    return round(float(res[0]["value"][1]), 4) if res else None


print(json.dumps({k: q(v) for k, v in Q.items()}, indent=1))

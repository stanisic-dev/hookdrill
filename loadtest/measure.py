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

DEPTH = " + ".join(f'max(hookdrill_queue_depth{{part="{part}"}})' for part in ("lag", "pending", "retry"))

Q = {
    "load_seconds": str(END - START),
    "accepted_per_s": f'sum(rate(hookdrill_webhooks_total{{outcome="accepted"}}[{LOAD}))',
    "duplicates_per_s": f'sum(rate(hookdrill_webhooks_total{{outcome="duplicate"}}[{LOAD}))',
    "backpressure_per_s": f'sum(rate(hookdrill_webhooks_total{{outcome="backpressure"}}[{LOAD}))',
    "overloaded_per_s": f'sum(rate(hookdrill_webhooks_total{{outcome="overloaded"}}[{LOAD}))',
    "ingest_p95_s": f"histogram_quantile(0.95, sum by (le) (rate(hookdrill_ingest_seconds_bucket[{LOAD})))",
    "delivered_total": f'sum(increase(hookdrill_delivery_attempts_total{{outcome="delivered"}}[{FULL}))',
    "retries_total": f"sum(increase(hookdrill_retries_total[{FULL}))",
    "dead_total": f"sum(increase(hookdrill_dead_total[{FULL}))",
    "e2e_p50_s": f"histogram_quantile(0.50, sum by (le) (rate(hookdrill_end_to_end_seconds_bucket[{FULL})))",
    "e2e_p95_s": f"histogram_quantile(0.95, sum by (le) (rate(hookdrill_end_to_end_seconds_bucket[{FULL})))",
    "e2e_p99_s": f"histogram_quantile(0.99, sum by (le) (rate(hookdrill_end_to_end_seconds_bucket[{FULL})))",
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

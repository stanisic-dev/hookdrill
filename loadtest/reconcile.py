"""Compares three independent counts: accepted by the API (k6 saw 202), delivered according to Postgres, and
different webhooks that arrived at the receiver. Exit code 1 when they differ.

These are totals: one lost and one wrongly counted webhook would cancel out. Comparing the sets of ids is a
separate, stronger check and is not done here."""

import json
import pathlib
import sys

out = pathlib.Path(sys.argv[1])


def read(name: str) -> dict:
    return json.loads((out / name).read_text())


accepted = sum(
    int(read(f"{name}-k6.json")["metrics"]["accepted_202"]["count"])
    for name in ("steady50", "steady100", "overload300", "backpressure")
)
db = read("final-stats.json")["deliveries"]
receiver = read("final-receiver.json")
result = {
    "accepted_by_api": accepted,
    "delivered_in_postgres": db.get("delivered", 0),
    "not_delivered_in_postgres": sum(db.values()) - db.get("delivered", 0),
    "different_webhooks_at_receiver": receiver["count"],
    "repeated_at_receiver": receiver["repeated"],
}
result["ok"] = (
    accepted == result["delivered_in_postgres"] == receiver["count"] and result["not_delivered_in_postgres"] == 0
)
print(json.dumps(result, indent=1))
sys.exit(0 if result["ok"] else 1)

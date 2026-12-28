"""Compares what k6 saw accepted (202) with what Postgres finished. Exit 1 when they differ.

This compares totals only: a lost event and a double-counted one could cancel out. Comparing the sets of ids
is a separate, stronger check."""

import json
import pathlib
import sys

out = pathlib.Path(sys.argv[1])
accepted = 0
for name in ("steady50", "steady100", "overload300", "backpressure"):
    metrics = json.loads((out / f"{name}-k6.json").read_text())["metrics"]
    accepted += int(metrics["accepted_202"]["count"])
events = json.loads((out / "recovery-stats.json").read_text())["events"]
finished, open_ = events.get("done", 0) + events.get("dead", 0), sum(events.values())
print(f"accepted by the API: {accepted}, finished in Postgres: {finished}, all in Postgres: {open_}")
sys.exit(0 if accepted == finished == open_ else 1)

"""Prints the README table from loadtest/results/, so that no number is typed by hand.

usage: python3 loadtest/table.py"""

import json
import pathlib

R = pathlib.Path(__file__).parent / "results"
SCENARIOS = (("steady100", 100), ("steady200", 200), ("steady400", 400), ("overload1000", 1000), ("backpressure", 400))
HEAD = [
    "scenario",
    "offered/s",
    "accepted/s",
    "refused on purpose",
    "errors",
    "not sent by k6",
    "answer p50",
    "answer p95",
    "end to end p50",
    "end to end p95",
]


def ms(v: float) -> str:
    return f"{v:,.0f} ms"


def sec(v: float | None) -> str:
    return "-" if v is None or v != v else f"{v:.2f} s"


print("| " + " | ".join(HEAD) + " |")
print("|---" + "|---:" * (len(HEAD) - 1) + "|")
for name, rate in SCENARIOS:
    k6 = json.loads((R / f"{name}-k6.json").read_text())["metrics"]
    prom = json.loads((R / f"{name}-prom.json").read_text())
    # How long k6 was sending. The Prometheus window is longer: it contains the start and the end of the container.
    seconds = k6["iterations"]["count"] / k6["iterations"]["rate"]
    counters = ("refused_503", "unexpected_errors", "dropped_iterations")
    missed = any(v for m in k6.values() for v in m.get("thresholds", {}).values())  # k6 exports true = crossed
    cells = [
        name + (" (**limit missed**)" if missed else ""),
        str(rate),
        f"{k6['accepted_202']['count'] / seconds:.0f}",
        *(f"{int(k6.get(c, {}).get('count', 0)):,}" for c in counters),
        ms(k6["accepted_ms"]["med"]),
        ms(k6["accepted_ms"]["p(95)"]),
        sec(prom["e2e_p50_s"]),
        sec(prom["e2e_p95_s"]),
    ]
    print("| " + " | ".join(cells) + " |")
for f in ("recovery.json", "reconcile.json", "host.txt"):
    print("\n" + (R / f).read_text().strip())

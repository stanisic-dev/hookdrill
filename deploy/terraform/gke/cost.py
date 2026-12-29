"""Calculates the table in COST.md: python3 deploy/terraform/gke/cost.py. Prices: see COST.md, read on 2026-12-29."""

FEE, CPU, GIB, RULE, ADDRESS, NAT_NODE, DISK = 0.10, 0.0445, 0.0049225, 0.025, 0.005, 0.0014, 0.000136986
FREE_PER_MONTH = 74.40  # pays the cluster fee only

# name: (vCPU, GiB of memory) that all pods request together
SETUPS = {
    # local.yaml + values-local.yaml + KEDA, workers at their maximum of 6: 1.95 vCPU and 3 GiB, rounded up
    "try it": (3.0, 6.0),
    # chart defaults: 2 API and 3 workers on average, relay, 2 consumers, KEDA; Postgres, Redis and the bus are elsewhere
    "leave it on": (1.75, 2.5),
}

for name, (cpu, gib) in SETUPS.items():
    parts = {
        "cluster fee": FEE,
        "pods": cpu * CPU + gib * GIB,
        "load balancer": RULE,
        "NAT (3 machines, 1 address)": 3 * NAT_NODE + ADDRESS,
        "disks 5 GiB": 5 * DISK,
    }
    hour = sum(parts.values())
    print(f"{name}: {cpu} vCPU, {gib} GiB")
    for part, price in parts.items():
        print(f"  {part:<28} ${price:.4f} per hour")
    month = hour * 730
    print(f"  {'together':<28} ${hour:.2f} per hour, ${hour * 4:.2f} for 4 hours, ${month:.0f} per month")
    print(f"  {'after the free monthly credit':<28} ${month - min(FREE_PER_MONTH, FEE * 730):.0f} per month\n")

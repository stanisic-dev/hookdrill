# Failure drills

```bash
make drill-all         # about 12 minutes, an own empty system, nothing left behind
make drill-redis_down  # one of them
```

```
PASS  worker_killed         12 checks     27 s
PASS  api_killed            12 checks     50 s
PASS  redis_down            12 checks     73 s
PASS  db_slow               12 checks     46 s
PASS  destination_down      12 checks     24 s
PASS  llm_down              11 checks     79 s
PASS  duplicate_storm       12 checks     18 s
PASS  poison                22 checks     44 s
PASS  spike_10x             12 checks     41 s
PASS  bus_down              13 checks     56 s
PASS  bus_replay            11 checks    120 s
```

(2026-12-29, commit `b39310e`, a fresh clone on a machine under heavy load. The full text is in [drills/example-output.txt](../drills/example-output.txt).) The two full runs before this one each had one failure: `bus_down` found that the bus lost confirmed events (fixed, [ADR 21](adr/0021-outbox.md)), and `llm_down` measured before the workers had started (fixed in the drill). Earlier versions of the drills sometimes failed on this busy machine, although no webhook was lost:
the fault came after the last webhook, or hit a worker that had nothing to do. A drill that hits nothing has to fail. Now they send until the fault is over, and try a kill or a spike up to three times until it hits.

Every drill sends webhooks, breaks something, repairs it, sends again what was not accepted (as providers do) and then compares **ids, not totals**: accepted by the API → stored in Postgres → done by the receiver. It also has
to show that the fault really hit; a test that passes because nothing broke proves nothing.

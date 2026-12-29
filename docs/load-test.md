# Load test

`loadtest/run.sh` (about 10 minutes, only Docker and Python) starts its own stack with a fixed CPU budget, sends signed webhooks with k6 and
reads the results from Prometheus and the API. Budget: 2 API and 2 worker processes with 1 CPU each, Postgres 2 CPU, Redis, nginx and the receiver 1 CPU each. The receiver
answers 5 % of the requests with an error, so retries are part of every run.

Measured on 2026-12-29 at commit `0f9faf8`; raw output in [loadtest/results](../loadtest/results), table by `loadtest/table.py`:

| scenario | offered/s | accepted/s | refused on purpose | errors | not sent by k6 | answer p50 | answer p95 | end to end p50 | end to end p95 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| steady100 (**limit missed**) | 100 | 98 | 0 | 0 | 0 | 135 ms | 727 ms | 0.21 s | 0.98 s |
| steady200 (**limit missed**) | 200 | 192 | 0 | 0 | 154 | 254 ms | 1,105 ms | 0.43 s | 1.84 s |
| steady400 (**limit missed**) | 400 | 369 | 0 | 0 | 1,152 | 355 ms | 1,037 ms | 0.58 s | 2.02 s |
| overload1000 (**limit missed**) | 1000 | 379 | 12,532 | 0 | 23,930 | 1,050 ms | 2,697 ms | 2.74 s | 9.00 s |
| backpressure | 400 | 69 | 9,609 | 0 | 283 | 243 ms | 873 ms | - | - |

**Nothing was lost, and this time every id was compared.** 65,028 webhooks were accepted; the same 65,028 ids are in Postgres, delivered, and done once by the receiver
([reconcile.json](../loadtest/results/reconcile.json)). There were no errors and no unanswered requests.

**The speed limits were missed, so the benchmark as a whole failed.** The limits: p95 under 500 ms and at most 1 % refused at 100, 200 and 400 per second, p95 under 2 s under overload. Nothing was refused at 100 to 400 per second,
but the slowest 5 % waited longer than allowed. **The goal of 1,000 accepted per second was not reached.**

How much depends on the neighbours on this machine shows [the run before](../loadtest/earlier-run.md), 40 minutes earlier with the same application code: p95 at 100 per second was 251 ms instead of 727 ms, and under overload it accepted 523 per second instead of 379. There, two of the four limits were missed.

* Refusals are `503` with `Retry-After`, on purpose, with nothing stored. They are still 5xx answers for the sender, therefore they have their own column.
* *not sent by k6*: k6 holds at most 600 open requests. When answers are slow, it cannot send everything, so the real offer was lower than the column says.
* *backpressure*: the workers are stopped, the queue grows to its limit (2,000) and the API refuses everything after that. After the workers were started again, 2,067 waiting deliveries were
  done in 5.1 s, about 400 per second. Before that, 9 s went by until the first worker was running.
* The machine is a shared virtual one (18 vCPU, AMD EPYC 2.0 GHz), busy with other work: before the test, some process was waiting for a CPU 37 to 47 % of the time.

## Before and after

`loadtest/compare.sh ccd4a1e 6be3880` runs the previous version, this one, and this one with PgBouncer in turn, on the same budget, with 1,000 per second offered. Three rounds ([raw output](../loadtest/before-after.txt)):

| version | accepted/s (three rounds) | median | answer p50 | answer p95 | Postgres CPU per webhook |
|---|---:|---:|---:|---:|---:|
| before (`ccd4a1e`) | 78, 61, 95 | 78 | 1,469 ms | 3,588 ms | 12.5 ms |
| **now** (`6be3880`) | 618, 459, 598 | 598 | 579 ms | 1,516 ms | 1.7 ms |
| now, with PgBouncer | 429, 625, 547 | 547 | 662 ms | 1,714 ms | 1.6 ms |

In all nine runs some process on the machine was waiting for a CPU 54 to 67 % of the time. No request failed.

What was slow, in the order in which it was found:

1. **Waiting for the disk.** 331 of about 416 samples of active Postgres connections were waiting for `WALWrite`. The disk manages about 226 synchronous writes per second, and one webhook needed four or five commits. Now many webhooks share one commit ([ADR 12](adr/0012-group-commit.md)).
2. **The HTTP client** took 70 % of the CPU time of a worker. Replaced ([ADR 14](adr/0014-aiohttp.md)).
3. **The web framework** took more than half of the CPU time of the API. `POST /webhooks/…` is now answered in front of it.
4. **Outside the code:** nginx ran out of file descriptors at 1,000 per second.

What limits it now: Postgres needs about 1.7 ms of CPU per webhook for the inserts and their indexes. With 2 CPUs that is a little over 1,000 per second at best, on a machine that has nothing else to do.
PgBouncer did not make it faster, because the number of connections (29) is not the limit ([ADR 13](adr/0013-pgbouncer.md)).

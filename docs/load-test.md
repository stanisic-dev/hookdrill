# Load test

The project was called Surge when these runs were made, so the raw output still has that name in it.

Two tests: **a million webhooks** at about the rate this machine can take, and a shorter benchmark with more load than it can take.

## A million webhooks

```bash
loadtest/million.sh find 600 800 1000 1200      # which rate can be sustained?
loadtest/million.sh run short-1 500 60000       # three times
loadtest/million.sh split split-1 1500 60000    # three times: first only receiving, then only forwarding
EXTRA=20 loadtest/million.sh run million 500 1000000   # about 40 minutes and 1.7 GB of database
```

Measured on 2026-12-29, the million at commit `5c5a209`, the short runs at `480a26b`; between them only the simulator, the demo and documentation changed. Budget: 4 API and 4 worker processes with 1 CPU each, Postgres 4 CPU. 5 % of the deliveries get an error on purpose, and 2 % of the webhooks are sent twice. Every run starts with an empty database. Raw output: [loadtest/results/million](../loadtest/results/million).

| run | offered/s | accepted | accepted/s | refused on purpose | errors | not sent by k6 | answer p95 | delivered/s | same ids on all sides |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| short 1 | 500 | 60,283 | 480 | 25 | 0 | 963 | 1,623 ms | 478 | yes |
| short 2 | 500 | 55,457 | 435 | 2,152 | 0 | 3,790 | 2,924 ms | 429 | yes |
| short 3 | 500 | 60,819 | 482 | 0 | 0 | 441 | 1,159 ms | 478 | yes |
| split 1 | 1,500 | 40,208 | 927 | 4,784 | 0 | 16,996 | 2,074 ms | 675 | yes |
| split 2 | 1,500 | 37,937 | 869 | 4,537 | 0 | 19,772 | 2,159 ms | 734 | yes |
| split 3 | 1,500 | 33,530 | 742 | 3,846 | 0 | 21,729 | 3,363 ms | 712 | yes |
| **million** | 500 | 1,091,705 | 454 | 75,410 | 0 | 10,822 | 3,312 ms | 453 | yes |

* **1,091,705 webhooks were accepted, and none was lost.** Not the totals were compared, but the ids: those k6 got a `202` for, those in Postgres, those marked as delivered, and those the receiver has done. SHA-256 of the sorted ids: `8bb35a9fc257efd6…`. The lists themselves are not in the repository, only the result of the comparison and this hash; to repeat the comparison, repeat the run.
* The receiver did not get any of them again after it had accepted it (`repeated_at_receiver`: 0). At-least-once delivery allows that; it did not happen in this run. The 1,150,432 attempts include the retries after the errors on purpose.
* **6 % of the requests were refused**: 75,410 answers with `503`, nothing stored. 500 per second was a little more than this machine could take while its other work went on. A sender that repeats loses nothing. GitHub does not repeat by itself.
* **454 per second, not 1,000.** The sending took 40.1 minutes. The worst of the three short runs accepted 435 per second; that is the number to expect here, not the best one.
* It did not matter much how full the tables were: 451 per second in the first quarter, 435 in the last one (whole minutes).
* From arrival to delivery: 2.14 s for half of them, 6.93 s for 95 %, 39 s for the slowest. 0 were still waiting when the sending ended.
* Separately (*split*, worst of three): receiving 742 per second with the workers stopped and 1,500 offered (about one in ten was refused), forwarding 675 per second with nothing arriving.
* CPU per webhook: 10.3 ms in total, of it Postgres 2.41, API 3.52, workers 2.56.

**After the independent review** the intake, the group commit and the worker were repaired ([review](review.md)), so the short run was made three more times, at commit `2a2fd1d`: 477, 479 and 424 accepted per second, answer p95 1,683, 1,399 and 3,753 ms, 0, 0 and 2,468 refused, the same ids on all sides each time (`after-1` to `after-3` in the raw output). Before the repairs: 480, 435 and 482. The difference is smaller than the difference between two runs, so nothing says that the repairs cost speed. The million itself was not repeated.

**A first attempt was stopped.** After 15 minutes it had accepted 408,793 webhooks, 453 per second. With what was refused and what k6 could not send, it would have ended below a million. The run above was started again from zero with more time (`EXTRA=20`). The stopped one was not compared.

**How the rate was chosen.** One minute each at 600, 800, 1,000 and 1,200 offered per second gave 552, 615, 712 and 606 accepted, with 0, 2,545, 4,776 and 13,635 refusals ([raw output](../loadtest/results/million/find.txt)). More offers brought mostly more refusals, so the long run was made with 500.

**The machine.** A shared virtual one (18 vCPU, AMD EPYC 2.0 GHz) that was busy with other work all the time: during the million, some process was waiting for a CPU 74 % of the time. The load generator and the receiver ran on the same machine. What the same code does on a machine of its own is not measured.

## The benchmark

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

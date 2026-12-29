The run before the one in results/: the same application code, 40 minutes earlier (2026-12-29, commit 6be3880). recovery.json was still measured with the time of the tools in it.

| scenario | offered/s | accepted/s | refused on purpose | errors | not sent by k6 | answer p50 | answer p95 | end to end p50 | end to end p95 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| steady100 | 100 | 97 | 0 | 0 | 0 | 46 ms | 251 ms | 0.08 s | 0.47 s |
| steady200 (**limit missed**) | 200 | 186 | 0 | 0 | 492 | 411 ms | 1,732 ms | 0.58 s | 2.38 s |
| steady400 (**limit missed**) | 400 | 348 | 0 | 0 | 1,935 | 550 ms | 1,604 ms | 0.81 s | 2.29 s |
| overload1000 | 1000 | 523 | 17,097 | 0 | 10,322 | 678 ms | 1,534 ms | 2.91 s | 5.66 s |
| backpressure | 400 | 72 | 9,436 | 0 | 341 | 189 ms | 738 ms | - | - |

{"backlog": 2181, "seconds": 33.5, "per_s": 65.1}

{
 "promised": 72924,
 "stored": 72924,
 "delivered": 72924,
 "done_by_receiver": 72924,
 "repeated_at_receiver": 0,
 "promised_twice": 0,
 "promised_but_not_stored": 0,
 "stored_but_refused": 0,
 "stored_twice": 0,
 "stored_but_not_delivered": 0,
 "delivered_but_not_done": 0,
 "done_but_not_delivered": 0,
 "done_twice": 0,
 "ok": true
}

code: 6be3880
18
Model name:                              AMD EPYC Processor (with IBPB)
BIOS Model name:                         pc-i440fx-9.0  CPU @ 2.0GHz
cpu pressure at start: some avg10=17.32 avg60=33.05 avg300=44.54 total=11106071596
/hookdrillbench-api-1 NanoCpus=1000000000
/hookdrillbench-api-2 NanoCpus=1000000000
/hookdrillbench-lb-1 NanoCpus=1000000000
/hookdrillbench-postgres-1 NanoCpus=2000000000
/hookdrillbench-prometheus-1 NanoCpus=0
/hookdrillbench-receiver-1 NanoCpus=1000000000
/hookdrillbench-redis-1 NanoCpus=1000000000
/hookdrillbench-worker-1 NanoCpus=1000000000
/hookdrillbench-worker-2 NanoCpus=1000000000

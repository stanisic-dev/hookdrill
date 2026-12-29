# 23. Workers scale by what is waiting, and the database sets the limit

**Problem.** Traffic comes in waves. Enough workers for the peak are a waste for the rest of the day. The usual automatic scaling looks at CPU, but a worker mostly waits for other people's servers: with 256 open requests it is full, and its CPU is idle.

**Choice.** [KEDA](https://keda.sh) reads two numbers from the Redis stream: deliveries nobody has taken, and deliveries in progress. Kubernetes then aims for at most 100 and 200 of them per worker (both can be changed).

* The first number alone is not enough. Workers take work quickly and then wait, so the queue looks empty while all of them are full. That is also why the target must be lower than the concurrency of a worker; the chart checks it.
* Adding is fast, removing waits a minute. Starting a worker costs little, removing one too early costs a second wave.
* Never zero workers. A worker also starts due retries and finds lost work.

**The limit.** Every pod opens its own database connections, and Postgres refuses them at a fixed number (often 100). If that happens, it does not only hit the new workers: the API gets no connection either and refuses webhooks. So scaling that was meant to help takes the entrance down. It is also a trap that a test without load does not show: an idle worker opens only 2 connections, so 20 workers start and look healthy, and the refusals begin with the first wave. And the repair needs a connection as well: in our cluster `helm upgrade` could not get one for its migration job, so workers had to go first ([runbook](../runbook.md)). The chart adds up what all pods can open at the worst moment, during an update at full scale, and does not install if that is more than Postgres allows. The [drill](../../drills/k8s.py) `too_many_connections` shows both: the refusal, and what happens without it.

**Rejected.** *HPA by CPU*: see above. *HPA with Prometheus Adapter*: the same result, but scaling would then depend on Prometheus running. *A fixed number of workers*: honest and simple, and still the default of the chart, because KEDA must be installed first. *More connections in Postgres*: each one costs memory, and beyond a small multiple of the CPU cores more connections do not mean more work done.

**Cost.** KEDA is one more thing in the cluster (two pods). It asks every 5 seconds, so the first new worker is ready some seconds after a wave begins; the queue holds the work until then.

**When I would choose otherwise.** Steady traffic: a fixed number. More workers than the connections allow: PgBouncer in between ([0013](0013-pgbouncer.md)). If the destination is the bottleneck, more workers make it worse, and only the limit per destination helps.

# 18. Two promises, and alerts on how fast they are being broken

**Problem.** "CPU above 80 %" wakes people up although no user notices anything, and stays silent while every tenth webhook is refused.

**Choice.** Two service level objectives, chosen because they describe what a sender and a receiver notice, and because Hookdrill can keep them by itself:

1. **99.9 % of webhooks are stored** (30 days; that allows 43 minutes of total failure). Wrong signatures do not count: they are the sender's mistake.
2. **For 99 % of deliveries the first try starts within 5 seconds.** Not "is delivered": how long the receiver takes, or whether it is down, is not ours to promise.

Alerts look at the *burn rate*: how many times faster than planned the allowed failures are used up. Fast (14.4 times over one hour, or 6 times over six) wakes somebody. Slow (more than planned over three days) is a ticket. Each uses a long and a short window, so it fires only for something that matters *and* is still going on. A minimum number of failures keeps quiet systems quiet.

Ratios say nothing when nothing is measured. So there are also alerts for the parts: no API, no worker, no Redis, a queue that does not move.

Every alert has a page in the [runbook](../runbook.md) and a test (`make alerts`) with a situation in which it must fire and one that looks similar and must stay quiet.

**What only a real failure showed.** All tests of the rules passed. Then we stopped all workers of the running system, and three things were wrong: "Redis is down" fired as well, because the API exported the same metric and never set it; "workers crash" added up all workers, so an ordinary update would have triggered it; and the queue depth stood still at 3 while 373 deliveries waited, because only workers measured it. A test with invented numbers checks the formula, not whether the numbers exist. Later we broke each threshold on purpose. The tests stayed green: the two halves of a fast alert are joined by "or", and the slow half covered for the other. Now each half has a case that only it can catch, and all eight changed thresholds fail the test.

**What the metrics cannot see.** In a second run all workers were gone for 110 seconds. Postgres says that 444 of 1,047 deliveries (42 %) started late. The metric said 6 %. The counter of a worker stood at 201 before it was killed. After the restart it began at zero and reached 215 before Prometheus read it again, so Prometheus saw 14 more, not 215. The alert fired anyway. For the report after an incident, count in Postgres ([query](../runbook.md#afterwards-how-many-were-late)).

**Rejected.** *Alerts on causes* (CPU, memory, single errors): useful on a dashboard, noise in the night. *One alert per threshold without windows*: fires for a blip and again when it is long over.

**Cost.** The measurement happens inside the API. If the network in front of it is broken, everything looks fine from the inside. A real installation needs a probe from outside. Alertmanager (who is called, and how) is not part of this repository.

**When I would choose otherwise.** With very little traffic (a few webhooks per day), ratios are useless: alert on every failed one.

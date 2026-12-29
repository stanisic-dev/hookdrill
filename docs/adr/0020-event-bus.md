# 20. Finished deliveries go to a Kafka topic; the work itself stays in Redis

**Problem.** Other systems want to know what Hookdrill has done: an audit log, statistics, later a search or a data warehouse. Each reads at its own speed, may be down for a day, and a new one wants the history too. The work queue cannot do this. Its messages are for one worker, once, and are then deleted.

**Choice.** Two systems, because these are two different jobs.

| | Work queue: Redis Streams | Event bus: Kafka protocol (Redpanda, one node) |
|---|---|---|
| A message is | a task: "deliver this" | a fact: "this was delivered" |
| Who gets it | one free worker | every kind of consumer, each its own copy |
| Done means | confirmed one by one, in any order | everything up to an offset, in order |
| Slow message | only that one waits | the rest of its partition waits behind it |
| Afterwards | confirmed, never handed out again; only ids, the oldest are trimmed | kept for 7 days, can be read again |

The last lines but one decide it. A webhook to a slow destination takes seconds and must not hold up the others, so work needs a confirmation per message. Consumers of facts need the opposite: order and history.

The key of an event is its conversation (or issue, order, whatever the payload names), so everything about one conversation is in one partition and in order. Consumers must survive reading an event twice: the audit log has a unique key per delivery and round, the analytics remember which events they have counted, in the same statement as the count. That is what makes a replay harmless ([drill](../../drills/run.py) `bus_replay`).

The bus is optional and off by default. Hookdrill delivers webhooks without it.

**Rejected.** *Only Redis Streams*, with a second stream and one group per consumer: works, and is the better choice for most installations of this size. But Redis keeps everything in memory, so a week of history is expensive, and other tools (connectors, warehouses) speak Kafka, not Redis. *Only Kafka*: one slow destination would block its partition, delayed retries need extra topics, and more workers than partitions do nothing. *Consumers read Postgres*: simplest of all, and right for one consumer; with several, each new report is load on the database that takes the webhooks.

**Cost.** One more system to run, about 0.5 to 1 GB of memory for it, two more kinds of process, and events that arrive in the audit log a moment later than in Postgres. One node means no replicas: if its disk is lost, the history on the bus is lost, but Postgres still has every delivery.

**When one would be enough.** One consumer, or no need for history: only Redis. If tasks are all fast and never delayed: only Kafka. I would start with one, and add the second when a second team asks for the events.

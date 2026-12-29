# 21. Events reach the bus through an outbox table

**Problem.** When a delivery ends, two systems must hear of it: Postgres (the truth) and the bus. No transaction covers both. If the worker writes to Postgres and then dies, the event is missing for ever. The other way round, the bus reports something that never happened.

**Choice.** The worker writes the event into a table `outbox`, in the same statement that marks the delivery as finished. Either both are there or neither. A separate process, the relay, sends the rows to the bus and deletes them after the bus has confirmed them on disk.

* *The bus is down:* deliveries go on, the outbox grows, an alert fires after a few minutes. Afterwards the relay catches up.
* *The relay dies between "sent" and "deleted":* it sends those rows again. Consumers recognise them ([0020](0020-event-bus.md)).
* *Two relays:* only the one with the Postgres advisory lock works, the other one waits. Two at once could swap the order of two events of one conversation.
* *No "last id I have sent".* The obvious design is wrong: id 7 can become visible after id 8, because its transaction took longer, and would then be skipped. Deleting what was sent has no such gap.

**"Confirmed" must mean "on disk".** An outbox is only as good as the confirmation it waits for. Redpanda's development mode confirms events that are still in memory, and our first setup used it. The drill `bus_down` passed once and failed the next time: one event had been skipped by both consumers. A test that kills the bus while writing ([bus_crash.py](../../drills/bus_crash.py), [output](../../drills/example-output-bus-crash.txt)) lost 840 of 36,700 confirmed events with the development settings, and none of 8,740 after we switched them off. Compose file and Kubernetes example now do that. Check the same for a bus that somebody else runs: number of replicas, `min.insync.replicas`, write caching.

**Rejected.** *Write to both* ("dual write"): loses events, silently. *Change data capture* (Debezium reads the Postgres log): no relay code and no extra table, but it is a Java service of its own, it needs a replication slot, and a forgotten slot fills the disk of the database. *Kafka transactions*: they cover Kafka to Kafka, not Postgres.

**Cost.** One more row written and deleted per delivery, and about 150 lines. The outbox is part of the main database, so if the bus stays away for days, its rows need disk space there.

**When I would choose otherwise.** With many tables and services that need the same, Debezium: one mechanism for all.

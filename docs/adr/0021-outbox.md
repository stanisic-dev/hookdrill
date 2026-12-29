# 21. Events reach the bus through an outbox table

**Problem.** When a delivery ends, two systems must hear of it: Postgres (the truth) and the bus. No transaction covers both. If the worker writes to Postgres and then dies, the event is missing for ever. The other way round, the bus reports something that never happened.

**Choice.** The worker writes the event into a table `outbox`, in the same statement that marks the delivery as finished. Either both are there or neither. A separate process, the relay, sends the rows to the bus and deletes them after the bus has confirmed them on disk.

* *The bus is down:* deliveries go on, the outbox grows, an alert fires after a few minutes. Afterwards the relay catches up.
* *The relay dies between "sent" and "deleted":* it sends those rows again. Consumers recognise them ([0020](0020-event-bus.md)).
* *Two relays:* only the one with the Postgres advisory lock works, the other one waits. Two at once could swap the order of two events of one conversation.
* *No "last id I have sent".* The obvious design is wrong: id 7 can become visible after id 8, because its transaction took longer, and would then be skipped. Deleting what was sent has no such gap.

**Rejected.** *Write to both* ("dual write"): loses events, silently. *Change data capture* (Debezium reads the Postgres log): no relay code and no extra table, but it is a Java service of its own, it needs a replication slot, and a forgotten slot fills the disk of the database. *Kafka transactions*: they cover Kafka to Kafka, not Postgres.

**Cost.** One more row written and deleted per delivery, and about 150 lines. The outbox is part of the main database, so if the bus stays away for days, its rows need disk space there.

**When I would choose otherwise.** With many tables and services that need the same, Debezium: one mechanism for all.

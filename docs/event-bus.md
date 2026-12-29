# Event bus

`make bus` adds [Redpanda](https://www.redpanda.com), which speaks the Kafka protocol. Every finished delivery then becomes an event on the topic `hookdrill.deliveries.v1`, and any number of programs can read it, each at its own speed. Two are included: an audit log (`GET /v1/audit`) and statistics per minute (`GET /v1/analytics`).

* The event is written in the same database statement as the result of the delivery (*outbox*), so none is missing and none is invented. If the bus is down, deliveries go on and the events wait.
* `make bus` writes the setting into `.env`, so later commands like `docker compose up -d worker` keep it. Before, such a command turned the bus off without a word, and events that finish while it is off never reach it.
* `make bus` runs Redpanda with settings that write to disk before they confirm. Its usual development mode does not, and lost confirmed events in our crash test ([ADR 21](adr/0021-outbox.md)).
* Events of one conversation stay in order. An event can arrive twice; both consumers notice it.
* A consumer can start again from the beginning: `hookdrill-consumer analytics replay --rebuild` deletes its sums and counts the last 7 days again.

Why the work queue stays in Redis, and when one of the two systems would be enough: [ADR 20](adr/0020-event-bus.md).

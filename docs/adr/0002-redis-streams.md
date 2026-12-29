# 2. Redis Streams with a consumer group; a sorted set for delayed retries

**Problem.** Several workers share the work; when one dies, its work must not be lost. Retries have to wait for hours.

**Choice.** A stream with a consumer group: a message stays "pending" until it is acknowledged, and `XAUTOCLAIM` takes it over after the lease (45 s). Streams have no delay, so
a retry is an entry in a sorted set with its due time as the score. A Lua script moves due entries to the stream in one step, so an entry is never in neither place.

**Rejected.** *Redis list* (`BLPOP`): the message is gone the moment a worker takes it. *Kafka*: built for much more traffic, no delayed messages, heavy for something one person runs. *RabbitMQ*: fits well,
but is one more system to operate next to Redis. *Celery*: hides exactly the parts that matter here (when to acknowledge, who owns the work). *SQS*: not self-hosted.

**Cost.** Some code of our own (take over, move due retries, trim). A sorted set in memory limits the number of waiting retries; the backlog limit keeps it bounded.

**When I would choose otherwise.** Inside AWS: SQS. If several independent systems must read the same history: Kafka. That is now a second, optional system next to this one, see [0020](0020-event-bus.md).

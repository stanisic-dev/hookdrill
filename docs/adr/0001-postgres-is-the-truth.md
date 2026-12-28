# 1. Postgres is the truth, Redis only carries ids

**Problem.** A webhook must survive a crash of any part. State in two systems will at some point disagree.

**Choice.** The event, the state of each delivery and every try are in Postgres. Redis messages carry only a delivery id. The API answers `202`
after the Postgres commit; writing to Redis afterwards may fail. Every 15 s one worker looks for unfinished deliveries nobody has touched and puts them back in the queue (`lost_work`).

**Rejected.** *Redis as the only store*: with `appendfsync everysec` a crash can lose the last second. *Transactional outbox with its own process*: the
`deliveries` table already is the outbox; the reconciler is that process, inside the worker. *Postgres as the queue too* (`FOR UPDATE SKIP LOCKED`): one system less, and a good choice at this
size. Redis was kept for cheap blocking reads and because it is already needed for the rate limit.

**Cost.** Two writes per webhook, and a lost message is found only after up to 5 minutes (10 s if Redis was down when the webhook arrived).

**When I would choose otherwise.** With a few webhooks per second and no need for a shared rate limit: only Postgres.

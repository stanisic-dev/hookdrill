# 3. At-least-once delivery with a stable id, not "exactly once"

**Problem.** The receiver did the work, but its answer never reached us. Send again or not?

**Choice.** Send again. Every request for one event carries the same `webhook-id` and the documentation says that the receiver must ignore ids it has finished. Our own state
is protected by a lease (fencing token): a result is accepted only from the worker that currently owns the delivery. The history shows `abandoned` or `late` when a repeated request was possible.

**Rejected.** *At-most-once* (record first, never repeat): loses webhooks. *Claiming "exactly once"*: impossible across two systems without a shared transaction; the honest name is at-least-once delivery plus an idempotent receiver.

**Cost.** Work for the receiver: one table with ids.

**When I would choose otherwise.** For data where a repeat is worse than a loss, such as an SMS alert: at-most-once, per destination.

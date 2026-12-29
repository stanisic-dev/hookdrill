# 12. Store webhooks in groups, one commit for many

**Problem.** Hookdrill accepted about 90 webhooks per second and then stopped getting faster, although Postgres had CPU left. Three quarters of the samples of its active connections were waiting in
`WALWrite`: every commit waits until the disk has really written it (`fdatasync`), and this disk manages about 226 of those per second. One webhook needed four to five commits.

**Choice.** `app/batcher.py`: webhooks that arrive while a write is running form the next group and are stored with one statement and one commit. Nobody waits for a timer, so a single webhook is as fast as before. The workers do the
same with claims and results. The `202` is still sent only after the commit.

**Rejected.** *`synchronous_commit=off` for everything*: as fast, but a power cut could lose webhooks that were already answered with `202`. It is used only for the claim, where a lost row costs nothing but a repeated delivery.
*Answering after Redis instead of Postgres*: moves the promise to a store that may lose the last second. *`COPY`*: cannot say which rows were duplicates. *A timer that collects for 10 ms*: adds latency when there is no load.

**Cost.** More code at the most sensitive place. One bad row must not take its neighbours down (the group is repeated one by one), locks must be taken in the same order everywhere, or two groups block each other forever, and one slow
statement delays up to 200 senders at once.

**When I would choose otherwise.** Below about 50 webhooks per second one commit per webhook is simpler and fast enough.

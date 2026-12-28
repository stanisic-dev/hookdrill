# 13. PgBouncer is supported, but not part of the default setup

**Problem.** Every Postgres connection is a process on the server. With many API and worker processes their pools add up, and Postgres gets slower from the connections alone, or refuses new ones.

**Choice.** First make the need smaller: with group commit (ADR 12) 10 connections per process are enough, and the benchmark stack went from 104 open connections to 29. For larger installations `loadtest/compose.pgbouncer.yml` puts PgBouncer in between, in *transaction*
mode: a server connection is lent out only for the length of one transaction. All statements are written for that: no session state, `set_config(…, true)` is valid only inside its transaction, and PgBouncer 1.21+ handles the prepared statements of the driver.

**Rejected.** *PgBouncer always*: at two API and two worker processes it did not make anything faster (see the README), and it is one more part that can fail. *Larger pools*: moves the waiting line from our process, where we can refuse politely, into Postgres.

**Cost.** Whoever adds a statement must not rely on session state (`LISTEN`, session advisory locks, `SET` without `LOCAL`), although the default setup would not notice.

**When I would choose otherwise.** From roughly ten processes on, or when Postgres is a managed service with a low connection limit.

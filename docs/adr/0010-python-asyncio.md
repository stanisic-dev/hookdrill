# 10. Python with asyncio and plain SQL

**Problem.** The work is mostly waiting: for Postgres, Redis and other people's servers.

**Choice.** Python 3.12, FastAPI, asyncio: one process handles many waiting requests. SQL is written by hand (psycopg), because the state machine *is* the SQL: conditional `UPDATE`s with the history row in the same statement. Migrations are numbered `.sql` files,
applied at start under a lock, and a changed old file is refused.

`POST /webhooks/…` is answered by a small ASGI function in front of FastAPI, because the framework took more than half of the CPU time of the API there. The REST API keeps FastAPI: it needs validation and OpenAPI, not speed.

**Rejected.** *Go*: faster and a smaller image; Python is what the author can maintain. *SQLAlchemy*: would hide the statements that matter most. *Alembic*: useful with an ORM, more than needed for a few files.

**Cost.** One process uses one CPU core; signing and JSON count against it. No automatic downgrade of migrations.

**When I would choose otherwise.** If the load test showed the CPU of the API as the limit at the needed traffic: Go for `ingest`.

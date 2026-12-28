# triage-pipeline

A small but real **event-driven AI service**: signed webhooks come in, go through a durable queue,
are processed by horizontally scaled workers with retries, backoff and a dead-letter queue, get an
LLM triage step (category, priority, sentiment, summary, draft reply), and land in Postgres.
Everything is observable: Prometheus metrics, a Grafana dashboard, structured JSON logs and
OpenTelemetry traces that follow one event across the queue and its retries.

The domain is customer-support triage, but the shape is the general one: *receive fast, process
asynchronously, never lose or double-apply an event, and degrade gracefully when the model
provider is slow or down.*

```
docker compose up --build        # API :8000 · Grafana :3000 · Prometheus :9090 · Jaeger :16686
```

The LLM step runs without any API key (a deterministic mock with configurable latency and failure
rate). Set `TRIAGE_LLM_PROVIDER=anthropic` (or `openai`) and `TRIAGE_LLM_API_KEY` to use a real model.

## Architecture

```mermaid
flowchart LR
    S[Sender<br/>helpdesk / shop] -- "POST /webhooks/{source}<br/>HMAC signature" --> A[API<br/>FastAPI, N replicas]
    A -- "1. INSERT ... ON CONFLICT DO NOTHING<br/>(idempotency key)" --> P[(Postgres<br/>source of truth)]
    A -- "2. XADD" --> Q[[Redis Stream<br/>consumer group]]
    Q -- XREADGROUP --> W[Workers<br/>M replicas x C tasks]
    W -- "claim / finish<br/>conditional UPDATE" --> P
    W -- "triage(subject, body)" --> L{{LLM provider<br/>mock · Anthropic · OpenAI}}
    W -- "transient error:<br/>ZADD due time" --> R[(Retry ZSET)]
    R -- "due: Lua move" --> Q
    W -- "permanent / exhausted" --> D[[DLQ stream]]
    A & W -. "/metrics" .-> M[Prometheus] --> G[Grafana]
    A & W -. "OTLP traces" .-> J[Jaeger]
```

Event lifecycle in Postgres: `received → queued → processing → done`, or
`processing → retrying → processing …`, or `processing → dead`.

## Design decisions

**Why a queue at all.** A webhook sender wants a fast `2xx`; an LLM call takes hundreds of
milliseconds to many seconds and sometimes fails. The API only does cheap work (verify, store,
enqueue), and the slow, failure-prone part happens in workers that can be scaled and
restarted independently. A provider outage turns into a growing backlog and retries, not into
failed webhooks.

**Why Redis Streams (and not a plain list).** Consumer groups give at-least-once delivery with
per-message acknowledgement; messages that a crashed worker took but never acked stay *pending* and
are taken over with `XAUTOCLAIM` after a visibility timeout. Lag and pending counts are cheap to
read, which is what backpressure and the queue-depth metric need. Kafka or SQS would fit the same
design; Redis keeps the demo to one extra container.

**Postgres is the source of truth, Redis only carries work.** Every state change is a single
conditional `UPDATE` (`WHERE status IN (...)`), so a duplicate delivery or a reclaimed message can
never move an event backwards. A worker acks a message only after its outcome is durable (done in
Postgres, or the retry is in the ZSET, or the event is dead).

**Fencing tokens.** Each `claim()` writes a fresh `lease` (UUID); `finish`, `mark_retrying` and
`mark_dead` only succeed with the current lease. If worker A stalls past the visibility timeout and
worker B takes the event over, A's late result, retry or dead-letter is rejected instead of
overwriting B's. A stalled worker can still make one extra LLM call (that is the price of
at-least-once with timeouts), but it can never change the outcome.

**Idempotency, two layers.**
1. *Ingress*: the sender's event id is a unique key per source (`ON CONFLICT DO NOTHING`). A
   re-delivered webhook returns `200 {"duplicate": true}` with the original id.
2. *Processing*: delivery is at-least-once; `claim()` lets exactly one worker own an event, a
   second delivery of an event that is already finished is acked and counted as
   `triage_duplicate_deliveries_total`. A second delivery of an event that another worker is still
   working on is *not* acked: if that worker dies, this pending message is what brings the event back.
   Result: each event's outcome is recorded exactly once even though messages are at-least-once.

**Webhook security.** HMAC-SHA256 over `timestamp.body`, constant-time comparison, and a 5-minute
replay window (an old but validly signed request is rejected). One secret per source. Body size is
capped while reading (a larger body is refused before it is buffered or parsed), and a metric label
never takes an unknown source name from the URL.

**Retries and the DLQ.** Transient errors (HTTP 429/5xx, timeouts, transport errors) are retried
with exponential backoff and *full jitter*, capped, up to `TRIAGE_MAX_ATTEMPTS`. The delay lives in a
Redis sorted set; a Lua script moves due items back to the stream atomically, so an event is never
in neither place. Permanent errors (other 4xx, model output that fails schema validation) go
straight to the DLQ: retrying them only burns tokens.

**Backpressure.** The API reads `lag + pending + scheduled retries` (cached for 200 ms) and answers
`503 Retry-After: 5` above `TRIAGE_MAX_BACKLOG`, *before* writing anything. Senders retry later,
memory stays bounded, and the system recovers on its own when workers catch up. Acked stream
entries are trimmed approximately (`XTRIM ~`), well above the backlog limit.

**Load shedding in the API.** Backpressure protects the queue; the API also has to protect itself.
Each API process admits at most `TRIAGE_MAX_INFLIGHT` webhook requests at once and waits at most
`TRIAGE_DB_ACQUIRE_TIMEOUT_S` for a Postgres connection. Over either limit it answers
`503 Retry-After: 1-2` immediately (`outcome="overloaded"`). The first load test without this
showed why it matters: under overload, requests queued for 10-30 s inside the API and then failed
with 500 (pool timeout) or 502 (the load balancer reusing a keep-alive connection the API had just
closed, fixed by making nginx's keep-alive shorter than uvicorn's). A fast 503 is something a
webhook sender can retry; a 30-second 500 is not.

**Failure between "stored" and "enqueued", and lost queue entries.** If Redis is unavailable right
after the insert, the event stays `received` in Postgres. A reconciler (one worker at a time via a
short Redis lock) re-enqueues such events; this is a light version of the transactional-outbox
pattern. The same reconciler also re-enqueues events that are `queued`, `retrying` or `processing`
but untouched for 3x the longest timeout: their stream message or retry entry was lost (Redis
fsyncs its log once per second) or their worker vanished. A duplicate message is harmless because of
`claim()` and the lease, and each event is re-enqueued at most once per period.

**Unknown errors are attempts too.** Any exception from the LLM step (not only 429/5xx/timeouts)
counts as an attempt with backoff, so a bug or a malformed provider response ends in the DLQ after
`TRIAGE_MAX_ATTEMPTS` instead of looping forever. Postgres (`status='dead'`) is the record of a dead
event; the DLQ stream is the notification for operators.

**The LLM is treated as untrusted and unreliable.** Ticket text is customer input, wrapped in tags
and declared as data in the system prompt; the model has no tools, and its output must validate
against a strict schema (enums for category/priority/sentiment, length limits) or the event goes
to the DLQ. Tokens, cost (USD per model from one price table) and latency are metered per call.

**How it scales.** API replicas are stateless. Workers scale by replicas (`deploy.replicas`) and by
in-process concurrency (`TRIAGE_WORKER_CONCURRENCY`); the consumer group spreads messages. The
practical limits are Postgres write throughput (three small updates per event) and the LLM
provider's rate limit; the latter is exactly what the retry path and backpressure absorb.

## Observability

| metric | what |
|---|---|
| `triage_webhooks_total{source,outcome}` | accepted, duplicate, bad_signature, invalid, backpressure, overloaded |
| `triage_ingest_seconds` | webhook handling time |
| `triage_end_to_end_seconds` | received → done |
| `triage_events_processed_total{outcome}` / `triage_process_seconds` | per attempt: done, retry, dead, duplicate, busy (owned by another worker), fenced (lost the claim) |
| `triage_queue_depth{part}` | lag, pending, retry, dlq |
| `triage_retries_total`, `triage_dlq_total{reason}`, `triage_reclaimed_total`, `triage_reconciled_total` | failure paths |
| `triage_llm_tokens_total`, `triage_llm_cost_usd_total`, `triage_llm_seconds` | model usage and cost |

Grafana loads `deploy/grafana/dashboards/triage.json` automatically. Logs are JSON lines with
`event_id`, `trace_id` and `span_id`. Traces: the API injects the W3C `traceparent` into the stream
message and the worker continues the same trace, so Jaeger shows `webhook.receive → event.process →
llm.triage` as one trace.

## Tests

```
pip install -e '.[dev]'
ruff check . && ruff format --check . && mypy
pytest tests/unit                 # no services needed
pytest tests/integration          # real Postgres + Redis (testcontainers, or TEST_DATABASE_URL / TEST_REDIS_URL)
```

Integration tests cover: happy path, duplicate webhook, bad signature / unknown source / invalid
payload, transient failures then success, permanent failure → DLQ, retries exhausted → DLQ,
backpressure 503, a consumer that died holding a message (reclaimed), a worker that crashed
mid-processing (recovered after the visibility timeout), the same message delivered three times
(processed once), the stored-but-not-enqueued reconciler, a worker whose claim was taken over
(its late writes are rejected), a second delivery while another worker owns the event (stays
pending), an unexpected exception (ends in the DLQ after max attempts), a queued event whose message
was lost (re-enqueued by the reconciler), retries keeping their trace context, and 60 events across
two workers with a 20 % transient failure rate. CI (GitHub Actions) runs lint, format, types, unit and integration tests
against service containers, then builds the image.

## Load test

`loadtest/run.sh` builds the stack with a fixed CPU budget (`loadtest/compose.bench.yml`), runs k6
inside the compose network (constant arrival rate, signed webhooks), and reads the results from
Prometheus and `/stats`. Raw output is in `loadtest/results/`.

**Budget:** nginx load balancer 1 CPU, 2 API replicas x 1 CPU, 2 workers x 1 CPU (32 concurrent tasks
each), Postgres 2 CPU, Redis 1 CPU. Mock LLM with 40 ms latency and a 5 % transient failure rate (so
the retry path is exercised all the time). About 2 % of webhooks are deliberate re-deliveries of the
same event id.

**Host, honestly:** a shared 18-vCPU VM (AMD EPYC, 2.0 GHz) that was busy with other jobs during
the run (Linux CPU pressure 55.60 % at the start). Treat the absolute throughput as a floor, not as
the ceiling of the design; `loadtest/run.sh` reproduces everything on your own machine.

| scenario | offered/s | sent/s | accepted (202)/s | refused on purpose (503) | other 5xx | HTTP p50 | HTTP p95 | end-to-end p50 | end-to-end p95 | max queue |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| steady50 | 50 | 50 | 49 | 0 | 0 | 117 ms | 668 ms | 0.19 s | 0.87 s | 39 |
| steady100 | 100 | 100 | 94 | 510 | 0 | 233 ms | 1,532 ms | 0.24 s | 1.24 s | 122 |
| overload300 | 300 | 289 | 168 | 7,165 | 0 | 308 ms | 1,460 ms | 0.24 s | 0.95 s | 105 |
| backpressure | 300 | 288 | 67 | 6,743 | 0 | 113 ms | 1,038 ms | — | — | 2,072 |

How to read it:
* **Nothing was lost or applied twice.** Over all scenarios the API accepted 29,406 events (`202`)
  and Postgres ended with exactly 29,406 events `done`, 0 in the DLQ, and an empty queue. The
  578 re-deliveries were answered `200 duplicate` and not processed again.
* **Overload turns into fast `503`s, not slow failures.** At 300/s offered (well above what this
  budget can take on this host) the API kept accepting about 168/s and refused the rest with
  `503 Retry-After`; end-to-end p95 of accepted events stayed at or below 1.24 s in every
  load scenario. A `503` is still a 5xx on the wire: 14,418 requests were refused this way. There were no
  *other* 5xx responses (500, 502, 504) and no requests without a response.
* **The latency target was missed.** k6 had a threshold of p95 < 250 ms and all four scenarios crossed it (see
  `thresholds` in the raw files); the script hid that behind `|| true`. It no longer does: a crossed threshold
  now fails the benchmark, and a broken k6 run stops it.
* **Backpressure bounds the queue.** With the workers stopped, the backlog grew to the limit (2,000)
  and stopped just above it (2,072: requests already admitted when the limit was reached); after
  that the API answered `503` instead of growing without bound. When the workers came back, all
  2,072 waiting events were done after 37.6 s (including worker start-up), with no loss.
* The first version of this test (before load shedding) is described under *Load shedding in the
  API* above: the same overload produced 10-30 s waits and `500`/`502` errors.

## Configuration

All settings are environment variables with the `TRIAGE_` prefix (see `app/config.py` and
`.env.example`): secrets per source, backlog limit, worker concurrency, max attempts, backoff base
and cap, visibility timeout, LLM provider/model/key, mock latency and failure rate.

## Licence

MIT

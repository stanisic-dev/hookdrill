"""Prometheus metrics. API and worker each expose /metrics; Prometheus scrapes both."""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

LAT_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300)

webhooks = Counter("hookdrill_webhooks_total", "Webhook requests by outcome", ["source", "outcome"])
# From the start at 0: Prometheus cannot see the step from "no such series" to 1, so the first error would be lost.
for _outcome in ("error", "overloaded"):
    webhooks.labels("-", _outcome)
ingest_seconds = Histogram(
    "hookdrill_ingest_seconds", "Webhook handling time (verify + store + enqueue)", buckets=LAT_BUCKETS
)
store_batch = Histogram(
    "hookdrill_store_batch_size", "Webhooks stored with one statement", buckets=(1, 2, 5, 10, 20, 50, 100, 200)
)
settle_batch = Histogram(
    "hookdrill_settle_batch_size", "Results stored with one statement", buckets=(1, 2, 5, 10, 20, 50, 100, 200)
)
api_requests = Counter("hookdrill_api_requests_total", "REST API requests", ["outcome"])
attempts = Counter("hookdrill_delivery_attempts_total", "Queue messages handled by a worker", ["outcome"])
attempt_seconds = Histogram("hookdrill_attempt_seconds", "Worker time per message", ["outcome"], buckets=LAT_BUCKETS)
e2e_seconds = Histogram(
    "hookdrill_end_to_end_seconds", "Webhook received -> delivered (first round only)", buckets=LAT_BUCKETS
)
first_try_seconds = Histogram(
    "hookdrill_first_try_seconds",
    "Webhook received -> first request to the destination starts (what Hookdrill itself is responsible for)",
    buckets=LAT_BUCKETS,
)
retries = Counter("hookdrill_retries_total", "Retries scheduled")
dlq = Counter("hookdrill_dead_total", "Deliveries given up (dead-letter queue)", ["reason"])
reclaimed = Counter("hookdrill_reclaimed_total", "Messages taken over from dead workers (XAUTOCLAIM)")
reconciled = Counter("hookdrill_reconciled_total", "Deliveries enqueued again because their message was missing")
purged = Counter("hookdrill_purged_total", "Events deleted by retention")
queue_depth = Gauge("hookdrill_queue_depth", "Work waiting", ["part"])
redis_up = Gauge(
    "hookdrill_redis_up", "1 when this process reaches Redis. While it is 0, hookdrill_queue_depth stands still"
)
inflight = Gauge("hookdrill_inflight", "Deliveries being handled by this worker")
api_inflight = Gauge("hookdrill_api_inflight", "Webhook requests being handled by this API process")
live_clients = Gauge("hookdrill_live_clients", "Open live connections (WebSocket) of this API process")
live_dropped = Counter(
    "hookdrill_live_dropped_total", "Live messages thrown away; deliveries are not affected", ["why"]
)
llm_tokens = Counter("hookdrill_llm_tokens_total", "LLM tokens (triage example)", ["direction", "model"])
llm_cost = Counter("hookdrill_llm_cost_usd_total", "LLM cost in USD (triage example)", ["model"])
llm_seconds = Histogram("hookdrill_llm_seconds", "LLM call latency (triage example)", ["model"], buckets=LAT_BUCKETS)
outbox_waiting = Gauge("hookdrill_outbox_waiting", "Finished deliveries the event bus does not have yet")
outbox_age = Gauge("hookdrill_outbox_oldest_seconds", "Age of the oldest event that is waiting for the bus")
bus_up = Gauge("hookdrill_bus_up", "1 when the relay is connected to the event bus")
relayed = Counter("hookdrill_relayed_total", "Events the bus has confirmed")
relay_errors = Counter("hookdrill_relay_errors_total", "Sessions of the relay that ended with an error")
bus_events = Counter(
    "hookdrill_bus_events_total", "Events read from the bus: new, repeated, unreadable", ["consumer", "outcome"]
)
bus_lag = Gauge("hookdrill_bus_lag", "Events in the topic that this consumer has not handled yet", ["consumer"])

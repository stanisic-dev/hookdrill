"""Prometheus metrics. API and worker each expose /metrics; Prometheus scrapes both."""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

LAT_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300)

webhooks = Counter("triage_webhooks_total", "Webhook requests by outcome", ["source", "outcome"])
ingest_seconds = Histogram(
    "triage_ingest_seconds", "Webhook handling time (verify + store + enqueue)", buckets=LAT_BUCKETS
)
processed = Counter("triage_events_processed_total", "Events finished by worker", ["outcome"])
process_seconds = Histogram("triage_process_seconds", "Worker time per attempt", ["outcome"], buckets=LAT_BUCKETS)
e2e_seconds = Histogram("triage_end_to_end_seconds", "Received -> done", buckets=LAT_BUCKETS)
retries = Counter("triage_retries_total", "Retries scheduled")
dlq = Counter("triage_dlq_total", "Events moved to the dead-letter queue", ["reason"])
duplicates = Counter("triage_duplicate_deliveries_total", "Stream messages skipped: event already owned or done")
reclaimed = Counter("triage_reclaimed_total", "Messages reclaimed from dead consumers (XAUTOCLAIM)")
reconciled = Counter("triage_reconciled_total", "Events re-enqueued after a failed enqueue")
queue_depth = Gauge("triage_queue_depth", "Work waiting", ["part"])
inflight = Gauge("triage_inflight", "Events being processed by this worker")
api_inflight = Gauge("triage_api_inflight", "Webhook requests being handled by this API process")
llm_tokens = Counter("triage_llm_tokens_total", "LLM tokens", ["direction", "model"])
llm_cost = Counter("triage_llm_cost_usd_total", "LLM cost in USD", ["model"])
llm_seconds = Histogram("triage_llm_seconds", "LLM call latency", ["model"], buckets=LAT_BUCKETS)

"""All settings come from the environment (12-factor), prefix HOOKDRILL_. See .env.example."""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="HOOKDRILL_", env_file=".env", extra="ignore")

    database_url: str = "postgresql://hookdrill:hookdrill@localhost:5432/hookdrill"
    redis_url: str = "redis://localhost:6379/0"

    # Required, no default: encrypts webhook secrets in Postgres. Comma-separated; the first key encrypts,
    # all of them can decrypt (that is how a key is rotated).
    encryption_key: str = ""
    # Optional: an admin API key that exists from the first start (at least 32 characters).
    bootstrap_api_key: str = ""

    signature_tolerance_s: int = 300
    # Destinations on private networks are blocked (SSRF) unless their host name or network is listed here.
    egress_allow: str = ""

    stream: str = "hookdrill:work"
    group: str = "hookdrill-workers"
    dlq_stream: str = "hookdrill:dlq"
    retry_zset: str = "hookdrill:retry"

    # Backpressure: refuse new events (503 + Retry-After) when this many deliveries are waiting.
    max_backlog: int = 10_000
    # Load shedding per API process: answer 503 at once instead of queueing requests for seconds.
    max_inflight: int = 256
    max_inflight_mb: int = 64
    # Group commit (app/batcher.py): at most this many webhooks in one statement, and this many statements at once.
    store_batch: int = 200
    store_parallel: int = 2
    # A webhook that waits longer than this for its turn to be stored is refused with 503.
    store_wait_s: float = 2.0
    db_pool_size: int = 10
    db_acquire_timeout_s: float = 2.0
    # Every process brings the schema up to date when it starts. On Kubernetes one Job does it (hookdrill-migrate), and
    # the others only check.
    migrate_on_start: bool = True
    stream_trim_maxlen: int = 200_000

    # REST API rate limit per key (token bucket): steady rate and burst.
    rate_limit_per_s: float = 10.0
    rate_limit_burst: int = 50

    # Deliveries in progress per worker process. Most of the time they wait for the destination, so many fit in one.
    worker_concurrency: int = 256
    backoff_base_s: float = 5.0
    backoff_cap_s: float = 3600.0
    # How long a worker owns a delivery. Must be longer than the longest possible call.
    lease_s: float = 45.0
    # A queued delivery nobody touched for this long lost its Redis message: enqueue it again.
    requeue_after_s: float = 300.0
    # Finished events older than this are deleted. 0 = keep forever.
    retention_days: int = 30

    # Event bus (Kafka protocol), optional: finished deliveries for other systems. Empty = off, nothing is written.
    bus_brokers: str = ""
    bus_topic: str = "hookdrill.deliveries.v1"
    bus_partitions: int = 6
    bus_replicas: int = 1
    bus_retention_days: int = 7
    bus_batch: int = 500
    bus_poll_s: float = 0.2

    llm_provider: str = Field(default="mock", description="mock | anthropic | openai")
    llm_model: str = "claude-haiku-5-5"
    llm_api_key: str = ""
    llm_base_url: str = ""
    mock_latency_ms: int = 40
    mock_fail_rate: float = 0.0

    # Live view (app/live.py): messages kept for clients that reconnect, and limits per client and per process.
    live: bool = True
    live_history: int = 2000
    live_resume_limit: int = 500
    live_client_queue: int = 100
    live_max_clients: int = 200
    live_prefix: str = ""

    # Practice faults from the screen (app/lab.py). Off by default: one of them kills a worker.
    lab: bool = False
    lab_receiver: str = "http://receiver:9000"
    lab_receiver_secret: str = ""
    ui_dir: str = "ui/dist"

    worker_metrics_port: int = 9100  # also relay and consumers; with /healthz and /readyz (app/health.py)
    log_level: str = "INFO"
    service_name: str = "hookdrill"

    @model_validator(mode="after")
    def _check(self) -> Settings:
        if self.bootstrap_api_key and len(self.bootstrap_api_key) < 32:
            raise ValueError("HOOKDRILL_BOOTSTRAP_API_KEY must be at least 32 characters")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()

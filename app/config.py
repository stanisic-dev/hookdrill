"""All settings come from the environment (12-factor). Defaults are safe for local development only."""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="TRIAGE_", env_file=".env", extra="ignore")

    database_url: str = "postgresql://triage:triage@localhost:5432/triage"
    redis_url: str = "redis://localhost:6379/0"

    # Webhook signing: HMAC-SHA256 over "<timestamp>.<raw body>". One secret per source, "source:secret,..."
    webhook_secrets: str = "demo:dev-secret-change-me"
    signature_tolerance_s: int = 300

    stream: str = "triage:events"
    group: str = "triage-workers"
    dlq_stream: str = "triage:dlq"
    retry_zset: str = "triage:retry"

    # Backpressure: refuse new events (503 + Retry-After) when this many are waiting.
    max_backlog: int = 10_000
    # Load shedding per API process: answer 503 at once instead of queueing requests for seconds.
    max_inflight: int = 64
    db_acquire_timeout_s: float = 2.0
    stream_trim_maxlen: int = 200_000

    worker_concurrency: int = 16
    worker_batch: int = 32
    max_attempts: int = 5
    backoff_base_s: float = 0.5
    backoff_cap_s: float = 60.0
    visibility_timeout_s: float = 30.0
    llm_timeout_s: float = 20.0

    llm_provider: str = Field(default="mock", description="mock | anthropic | openai")
    llm_model: str = "claude-haiku-4-5"
    llm_api_key: str = ""
    llm_base_url: str = ""
    mock_latency_ms: int = 40
    mock_fail_rate: float = 0.0

    worker_metrics_port: int = 9100
    log_level: str = "INFO"
    service_name: str = "triage"

    def secrets_by_source(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for part in self.webhook_secrets.split(","):
            if ":" in part:
                src, secret = part.split(":", 1)
                if src.strip() and secret.strip():
                    out[src.strip()] = secret.strip()
        return out


@lru_cache
def get_settings() -> Settings:
    return Settings()

from fastapi.testclient import TestClient

from app.api import InflightLimit, create_app
from app.config import Settings


def test_inflight_limit_counts_and_refuses() -> None:
    lim = InflightLimit(2)
    assert lim.try_enter() and lim.try_enter()
    assert not lim.try_enter()
    lim.leave()
    assert lim.try_enter()


def test_webhook_sheds_load_with_503_before_touching_storage() -> None:
    # max_inflight=0: every request is over the limit. No lifespan runs here, so Postgres/Redis are
    # never opened; a 503 proves the request was refused before any storage call.
    app = create_app(Settings(max_inflight=0))
    r = TestClient(app).post("/webhooks/demo", content=b"{}")
    assert r.status_code == 503
    assert r.headers["retry-after"] == "1"


def test_oversized_body_is_refused_before_parsing() -> None:
    app = create_app(Settings())
    r = TestClient(app).post("/webhooks/demo", content=b"x" * (300 * 1024))
    assert r.status_code == 413


def test_unknown_source_never_becomes_a_metric_label() -> None:
    from prometheus_client import REGISTRY

    app = create_app(Settings(max_inflight=0))
    TestClient(app).post("/webhooks/random-attacker-path-123", content=b"{}")
    labels = {s.labels.get("source") for m in REGISTRY.collect() for s in m.samples if m.name == "triage_webhooks"}
    assert "random-attacker-path-123" not in labels
    assert "unknown" in labels

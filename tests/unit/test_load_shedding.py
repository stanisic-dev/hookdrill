from fastapi.testclient import TestClient

from app.api import create_app
from app.config import Settings
from app.ingest import InflightLimit


def test_inflight_limit_counts_and_refuses() -> None:
    lim = InflightLimit(2)
    assert lim.try_enter() and lim.try_enter()
    assert not lim.try_enter()
    lim.leave()
    assert lim.try_enter()


def test_webhook_sheds_load_with_503_before_touching_storage() -> None:
    # max_inflight=0: every request is over the limit. No lifespan runs here, so Postgres/Redis are
    # never opened; a 503 proves the request was refused before any storage call.
    r = TestClient(create_app(Settings(max_inflight=0))).post("/webhooks/random-attacker-path", content=b"{}")
    assert r.status_code == 503
    assert r.headers["retry-after"] == "1"
    assert r.headers["content-type"] == "application/problem+json"


def test_url_names_never_become_metric_labels() -> None:
    from prometheus_client import REGISTRY

    TestClient(create_app(Settings(max_inflight=0))).post("/webhooks/random-attacker-path", content=b"{}")
    labels = {s.labels.get("source") for m in REGISTRY.collect() for s in m.samples if m.name == "surge_webhooks"}
    assert "random-attacker-path" not in labels


def test_inflight_limit_counts_bytes_too() -> None:
    lim = InflightLimit(10, max_bytes=100)
    assert lim.try_enter(60)
    assert not lim.try_enter(60)
    lim.leave(60)
    assert lim.try_enter(60)

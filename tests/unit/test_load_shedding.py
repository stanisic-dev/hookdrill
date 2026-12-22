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

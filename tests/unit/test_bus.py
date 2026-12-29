import asyncio
import time
import urllib.error
import urllib.request

import pytest
from pydantic import ValidationError

from app import bus
from app.health import Health

EVENT = {
    "v": 1,
    "id": "7b1c0e0e-3f7b-4a53-9a50-1d2f3a4b5c6d",
    "delivery_id": "0a1c0e0e-3f7b-4a53-9a50-1d2f3a4b5c6d",
    "source": "shop",
    "destination": "app",
    "webhook_id": "w1",
    "webhook_type": "ticket.reply",
    "conversation": "c1",
    "status": "delivered",
    "round": 1,
    "attempts": 1,
    "received_at": "2026-12-29T10:00:00.123456+00:00",
    "finished_at": "2026-12-29T10:00:01+00:00",
}


@pytest.mark.parametrize(
    ("body", "key"),
    [
        (b'{"conversation_id": "c1"}', "c1"),
        (b'{"data": {"conversation_id": 42}}', "42"),
        (b'{"conversation_id": {"x": 1}, "data": {"conversation_id": "inner"}}', "inner"),
        (b'{"data": [1]}', "webhook-7"),
        (b"[]", "webhook-7"),
        (b"not json", "webhook-7"),
        (b"\xff\xfe", "webhook-7"),
        (b'{"conversation_id": ""}', "webhook-7"),
        (b'{"conversation_id": "\\ud800"}', "?"),  # nor half of a surrogate pair
        (b"[" * 200_000, "webhook-7"),
        (b'{"conversation_id": "a\\u0000b"}', "ab"),  # Postgres cannot store NUL
    ],
)
def test_the_key_is_the_conversation(body: bytes, key: str) -> None:
    assert bus.conversation(body, "webhook-7") == key


def test_consumers_accept_new_fields_but_not_another_version() -> None:
    assert bus.Finished.model_validate(EVENT | {"added_later": 1}).last_status is None
    with pytest.raises(ValidationError):
        bus.Finished.model_validate(EVENT | {"v": 2})


def _get(port: int, path: str) -> int:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as r:  # noqa: S310
            return int(r.status)
    except urllib.error.HTTPError as e:
        return e.code


async def test_health_notices_an_event_loop_that_hangs() -> None:
    h = Health(0, hung_after_s=0.3, host="127.0.0.1")
    async with h.serve(ready=False):
        assert await asyncio.to_thread(_get, h.port, "/healthz") == 200
        assert await asyncio.to_thread(_get, h.port, "/readyz") == 503
        h.ready = True
        assert await asyncio.to_thread(_get, h.port, "/readyz") == 200
        assert await asyncio.to_thread(_get, h.port, "/metrics") == 200
        time.sleep(0.5)  # noqa: ASYNC251 - on purpose: this is what a hanging loop looks like
        assert _get(h.port, "/healthz") == 503  # answered by the thread, while the loop stands still

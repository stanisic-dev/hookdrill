"""make demo: sends signed webhooks through the running system and follows them. Exit code 1 if anything is off."""

from __future__ import annotations

import json
import os
import secrets
import sys
import time
from typing import Any

import httpx

from .signatures import sign_generic

API = os.environ.get("DEMO_API", "http://api:8000")
RECEIVER = os.environ.get("DEMO_RECEIVER", "http://receiver:9000")


def main() -> int:
    key = os.environ["HOOKDRILL_BOOTSTRAP_API_KEY"]
    c = httpx.Client(base_url=API, headers={"authorization": f"Bearer {key}"}, timeout=10)
    receiver = httpx.Client(base_url=RECEIVER, timeout=10)

    def call(method: str, path: str, **kw: Any) -> Any:
        r = c.request(method, "/v1" + path, **kw)
        r.raise_for_status()
        return r.json() if r.content else None

    def named(path: str, name: str) -> Any:
        return next((x for x in call("GET", path) if x["name"] == name), None)

    print("1. Destination: where Hookdrill forwards to (the test receiver in this compose file)")
    dest = named("/destinations", "demo-receiver") or call(
        "POST",
        "/destinations",
        json={"name": "demo-receiver", "url": "http://receiver:9000/hook", "secret": os.environ["RECEIVER_SECRET"]},
    )
    print(f"   {dest['name']} -> {dest['url']}")

    print("2. Source: who may send webhooks, and with which secret")
    source = f"demo-{secrets.token_hex(3)}"
    src = call("POST", "/sources", json={"name": source, "kind": "generic", "destination_ids": [dest["id"]]})
    print(f"   POST {src['webhook_path']}")

    def send(event_id: str) -> httpx.Response:
        body = json.dumps({"id": event_id, "type": "order.paid", "data": {"total": 42}}).encode()
        ts = int(time.time())
        headers = {"x-timestamp": str(ts), "x-signature": sign_generic(src["secret"], ts, body)}
        return httpx.post(f"{API}{src['webhook_path']}", content=body, headers=headers, timeout=10)

    def follow(event_id: str) -> Any:
        did = call("GET", f"/events/{event_id}")["deliveries"][0]["id"]
        shown = 0
        for _ in range(600):
            d = call("GET", f"/deliveries/{did}")
            finished = [h for h in d["history"] if h["outcome"] != "started"]
            for h in finished[shown:]:
                print(f"   try {h['attempt']}: {h['outcome']}, HTTP {h['status_code']}, {h['duration_ms']} ms")
            shown = len(finished)
            if d["status"] in ("delivered", "dead"):
                print(f"   -> {d['status']}")
                return d
            time.sleep(0.2)
        raise RuntimeError("the delivery did not finish within 2 minutes")

    print("3. A signed webhook")
    first = send("order-1")
    print(f"   HTTP {first.status_code} {first.text}")
    one = follow(first.json()["id"])

    print("4. The same webhook again (senders do this when they are not sure it arrived)")
    again = send("order-1")
    print(f"   HTTP {again.status_code} {again.text}")

    print("5. The receiver breaks for two requests, so Hookdrill retries with growing pauses")
    receiver.post("/fail", params={"times": 2})
    two = follow(send("order-2").json()["id"])

    arrived = {i["webhook_id"] for i in receiver.get("/received").json()["items"]}
    checks = {
        "webhook accepted": first.status_code == 202,
        "duplicate recognised": again.status_code == 200 and again.json()["duplicate"] is True,
        "second webhook needed 3 tries": two["status"] == "delivered" and two["attempts"] == 3,
        "both are at the receiver": {f"evt_{d['event_id'].replace('-', '')}" for d in (one, two)} <= arrived,
    }
    print("6. Checks")
    for name, ok in checks.items():
        print(f"   {'PASS' if ok else 'FAIL'}  {name}")
    call("DELETE", f"/sources/{src['id']}")
    port = os.environ.get("HOOKDRILL_PORT") or "8000"
    print(f"\nNow open the screen: http://localhost:{port} (the key is HOOKDRILL_BOOTSTRAP_API_KEY in .env).")
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())

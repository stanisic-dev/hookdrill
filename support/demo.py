"""make support: a ticket goes through Hookdrill to the agent, a person approves the reply. Exit code 1 if not."""

from __future__ import annotations

import json
import os
import secrets
import sys
import time
from typing import Any

import httpx

from app.signatures import sign_generic

HOOKDRILL = os.environ.get("DEMO_API", "http://api:8000")
SUPPORT = os.environ.get("DEMO_SUPPORT", "http://support:9200")


def main() -> int:
    hookdrill = httpx.Client(
        base_url=HOOKDRILL, headers={"authorization": f"Bearer {os.environ['HOOKDRILL_BOOTSTRAP_API_KEY']}"}, timeout=10
    )
    person = httpx.Client(
        base_url=SUPPORT, headers={"authorization": f"Bearer {os.environ['SUPPORT_API_KEY']}"}, timeout=10
    )

    def call(c: httpx.Client, method: str, path: str, **kw: Any) -> Any:
        r = c.request(method, path, **kw)
        r.raise_for_status()
        return r.json() if r.content else None

    dest = next((d for d in call(hookdrill, "GET", "/v1/destinations") if d["name"] == "support"), None) or call(
        *(hookdrill, "POST", "/v1/destinations"),
        json={"name": "support", "url": "http://support:9200/hook", "secret": os.environ["RECEIVER_SECRET"]},
    )
    source = {"name": f"shop-{secrets.token_hex(3)}", "kind": "generic", "destination_ids": [dest["id"]]}
    src = call(hookdrill, "POST", "/v1/sources", json=source)

    print("1. The shop sends a ticket as a signed webhook to Hookdrill")
    ticket = {
        "subject": "Delivery time",
        "body": "How long does standard delivery take? It is about my order NP-20101.",
        "customer_email": "mara.lind@example.com",
    }
    body = json.dumps({"id": secrets.token_hex(6), "type": "ticket.created", "data": ticket}).encode()
    now = int(time.time())
    headers = {"x-timestamp": str(now), "x-signature": sign_generic(src["secret"], now, body)}
    r = httpx.post(f"{HOOKDRILL}{src['webhook_path']}", content=body, headers=headers, timeout=10)
    print(f"   HTTP {r.status_code}")
    r.raise_for_status()
    id_ = f"evt_{r.json()['id'].replace('-', '')}"

    def until(*wanted: str) -> Any:
        for _ in range(300):
            r = person.get(f"/tickets/{id_}")
            if r.status_code == 200 and r.json()["status"] in wanted:
                return r.json()
            time.sleep(0.2)
        raise RuntimeError(f"the ticket did not become {' or '.join(wanted)} within a minute")

    print("2. Hookdrill delivers it to the support service, and the agent works on it")
    t = until("waiting", "escalated")
    for e in t["looked_up"]:
        print(f"   {json.dumps(e['call'], ensure_ascii=False)[:110]}  ->  {len(e['result'])} characters")
    if t["status"] == "escalated":
        print(f"   The agent gave the ticket to a colleague: {t['note']}")
        return 1
    print(f"3. It proposes this reply, based on {', '.join(t['proposal']['sources'])}. Sent so far: {t['sent']}")
    if t["model"] == "offline":
        print("   (No key is set, so a small stand-in quotes the best article. This is not a language model.)")
    print("   | " + t["proposal"]["text"].replace("\n", "\n   | "))
    print("4. A person approves it")
    call(person, "POST", f"/tickets/{id_}/decision", json={"action": "approve"})
    done = until("sent")
    ok = done["sent"] == t["proposal"]["text"]
    print(f"   {'PASS' if ok else 'FAIL'}  exactly this reply was sent")
    print(f"   {done['steps']} model calls, ${done['cost_usd']:.4f}")
    call(hookdrill, "DELETE", f"/v1/sources/{src['id']}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

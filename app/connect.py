"""make connect: connects one sender with your application, sends a signed test webhook, and says what happened.

    make connect KIND=github URL=http://host.docker.internal:3000/webhooks
    make connect KIND=stripe URL=https://example.com/webhooks SECRET=whsec_...

It uses only the public REST API, so it is also an example of how to use that. Run it again with the same NAME after you
changed something: it then keeps the source, its secret and its webhook URL, and only changes where webhooks go to.
"""

from __future__ import annotations

import os
import sys
import time
from typing import Any

import httpx

KINDS = ("github", "stripe", "shopify", "standard", "generic")
WHERE = {
    "github": "GitHub: repository -> Settings -> Webhooks -> Add webhook. Content type: application/json.",
    "stripe": "Stripe: the endpoint you created there must point to this path.",
    "shopify": "Shopify: the webhook subscription of your app must point to this path.",
    "standard": "Give the path and the secret to the sender.",
    "generic": "Give the path and the secret to the sender. How to sign: docs/connect.md",
}


class Problem(Exception):
    """Something the user has to change; the message says what."""


def explain(url: str, status: int | None, error: str | None) -> str:
    """What to look at when the first try did not work."""
    text = error or ""
    if status is not None:
        if status in (301, 302, 303, 307, 308):
            return "Your application answered with a redirect, and Hookdrill does not follow those. Use the final URL."
        if status in (401, 403):
            return "Your application was reached but refused the request. Does it check with the right secret?"
        if status == 404:
            return "Your application was reached, but it has nothing at this path. Is the path in URL right?"
        if status == 405:
            return "Your application was reached, but this path does not accept POST."
        return f"Your application was reached and answered {status}. Look at its log; Hookdrill needs any 2xx."
    if "HOOKDRILL_EGRESS_ALLOW" in text:
        return (
            "Is this your own application? In Docker, give it the name my-app, which is allowed: "
            "docker network connect --alias my-app hookdrill_default <your container>. "
            "Or add its host name to HOOKDRILL_EGRESS_ALLOW in .env, then `make up`."
        )
    if "resolve" in text:
        return (
            "This name does not exist inside Docker's network. For an application in another container: "
            "docker network connect <network of Hookdrill> <your container>"
        )
    if "host.docker.internal" in url:
        return (
            "Nothing answered on this machine. Two usual reasons: your application listens only on 127.0.0.1 (start it "
            "on 0.0.0.0), or a firewall such as ufw blocks Docker (docs/connect.md has the command)."
        )
    return "Nothing answered in time. Is your application running, and is the port right?"


def connect(
    api: httpx.Client, kind: str, url: str, name: str, secret: str | None = None, dest_secret: str | None = None
) -> int:
    def call(method: str, path: str, **kw: Any) -> Any:
        r = api.request(method, "/v1" + path, **kw)
        if r.status_code >= 400:
            answer = r.json()
            detail = answer.get("detail") or answer.get("title")
            if answer.get("code") == "url_not_allowed" and "HOOKDRILL_EGRESS_ALLOW" in str(detail):
                detail = f"{detail}\n{explain(url, None, str(detail))}"
            raise Problem(str(detail))
        return r.json() if r.content else None

    def named(path: str) -> Any:
        return next((x for x in call("GET", path) if x["name"] == name), None)

    if kind not in KINDS:
        raise Problem(f"KIND must be one of: {', '.join(KINDS)}")
    if not url:
        raise Problem(
            "URL is missing: the address of your application, for example http://host.docker.internal:3000/webhooks"
        )
    source = named("/sources")
    if source and source["kind"] != kind:
        raise Problem(f"there is already a source '{name}' of kind {source['kind']}; choose another NAME")
    if not source and not secret and kind in ("stripe", "shopify"):
        found = "docs/stripe.md" if kind == "stripe" else "the client secret of your app in Shopify"
        raise Problem(f"{kind} creates the secret, so Hookdrill needs it: SECRET=... (where to find it: {found})")

    to: dict[str, Any] = {"url": url} | ({"secret": dest_secret} if dest_secret else {})
    dest = named("/destinations")
    if dest:
        call("PATCH", f"/destinations/{dest['id']}", json=to)
    else:
        dest = call("POST", "/destinations", json={"name": name, **to})
    body: dict[str, Any] = {"destination_ids": [dest["id"]]} | ({"secret": secret} if secret else {})
    if source:
        call("PATCH", f"/sources/{source['id']}", json=body)
    else:
        source = call("POST", "/sources", json={"name": name, "kind": kind, **body})

    print(f"{name}: {kind} -> Hookdrill -> {url}\n")
    print(f"  webhook path        {source['webhook_path']}   (after the address under which Hookdrill is reachable)")
    if "secret" in source and not secret:
        print(f"  secret              {source['secret']}   enter it at the sender")
    if "secret" in dest and not dest_secret:
        print(f"  secret to check     {dest['secret']}   for your application, if it checks the signature of Hookdrill")
    if ("secret" in source and not secret) or ("secret" in dest and not dest_secret):
        print("                      Secrets are shown only now.")
    print(f"  {WHERE[kind]}\n")

    for _ in range(12):  # a new secret of an existing source is used by all API processes after 3 seconds at most
        test = call("POST", f"/sources/{source['id']}/test", json={})
        if test["status_code"] != 401:
            break
        time.sleep(0.5)
    if test["status_code"] != 202:
        raise Problem(f"the test webhook was not accepted: HTTP {test['status_code']} {test['detail'] or ''}")
    print("A signed test webhook (type test.ping) went in. Waiting for your application ...")
    delivery = call("GET", f"/events/{test['event_id']}")["deliveries"][0]["id"]
    for _ in range(100):
        d = call("GET", f"/deliveries/{delivery}")
        tried = [h for h in d["history"] if h["outcome"] != "started"]
        if tried:
            break
        time.sleep(0.3)
    else:
        raise Problem("no worker has tried it within 30 seconds: docker compose logs worker")
    first = tried[0]
    if first["outcome"] == "success":
        print(f"\nWORKS: your application answered HTTP {first['status_code']} in {first['duration_ms']} ms.")
        return 0
    print(f"\nNOT YET: {first['error']}\n{explain(url, first['status_code'], first['error'])}")
    print("Hookdrill keeps trying this test webhook. Repair the problem, then run the same command again.")
    return 1


def main() -> int:
    env = os.environ
    kind, url = env.get("KIND", "").strip().lower(), env.get("URL", "").strip()
    headers = {"authorization": f"Bearer {env['HOOKDRILL_BOOTSTRAP_API_KEY']}"}
    with httpx.Client(base_url=env.get("HOOKDRILL_API", "http://localhost:8000"), headers=headers, timeout=40) as api:
        try:
            secret, dest_secret = env.get("SECRET", "").strip(), env.get("DESTINATION_SECRET", "").strip()
            return connect(api, kind, url, env.get("NAME", "").strip() or kind, secret or None, dest_secret or None)
        except Problem as e:
            print(f"Cannot connect: {e}", file=sys.stderr)
            return 2


if __name__ == "__main__":
    sys.exit(main())

# Connect a sender with your application

```
GitHub, Stripe, Shopify, your own code  ->  Hookdrill  ->  your application
```

One command does it and tells you what is wrong if it does not work yet:

```bash
make connect KIND=github URL=http://my-app:3000/webhooks
```

* `KIND` is who sends: `github`, `stripe`, `shopify`, `standard` ([Standard Webhooks](https://www.standardwebhooks.com)) or `generic` (your own code, see below).
* `URL` is where your application listens, **as seen from Hookdrill** (next section).
* `NAME` is optional and becomes part of the webhook path, `/webhooks/<name>`. Without it: the same as `KIND`.
* `SECRET` is needed when the sender creates the secret, as Stripe and Shopify do.

It creates a source (who may send, and with which secret) and a destination (where to forward), sends one correctly signed test webhook of the type `test.ping`, and prints the answer of your application:

```
github: github -> Hookdrill -> http://my-app:3000/webhooks

  webhook path        /webhooks/github   (after the address under which Hookdrill is reachable)
  secret              k3v…   enter it at the sender
  secret to check     whsec_…   for your application, if it checks the signature of Hookdrill
                      Secrets are shown only now.

WORKS: your application answered HTTP 200 in 12 ms.
```

Run it again with another `URL` and only the destination changes; the sender keeps its path and secret. Step by step: [GitHub](github.md), [Stripe](stripe.md).

## Where is your application?

Hookdrill runs in Docker, so `localhost` would be Hookdrill itself.

**In a container (works everywhere).** Bring it into the network of Hookdrill under the name `my-app`:

```bash
docker network connect --alias my-app hookdrill_default <your container>
make connect KIND=github URL=http://my-app:3000/webhooks
```

`my-app` is already allowed. For another name, add it to `.env` and restart: `HOOKDRILL_EGRESS_ALLOW=receiver,support,hookdrill-example,my-app,host.docker.internal,the-name` (your line replaces the built-in list, so keep the names you use), then `make up`. Everything private that is not in this list is refused; that is the [protection against SSRF](adr/0006-ssrf.md).

**Directly on this machine.** `URL=http://host.docker.internal:3000/webhooks`. Two things usually stand in the way:

* Your application listens only on `127.0.0.1`. Start it on `0.0.0.0`, or on Linux on the address of the Docker bridge.
* On Linux, a firewall blocks containers. With `ufw`, this opens one port for Docker's networks only:
  `sudo ufw allow from 172.16.0.0/12 to any port 3000 proto tcp`

**On the internet.** The `https://` URL. Nothing else to do; plain `http` is refused.

## Let the sender reach Hookdrill

Hookdrill listens on `127.0.0.1:8000` and does no TLS. Put your reverse proxy in front and **pass on only `/webhooks/`**: the screen and the REST API do not belong on the internet. With Caddy, which gets the certificate by itself:

```
hooks.example.com {
    handle /webhooks/* {
        reverse_proxy 127.0.0.1:8000
    }
    handle {
        respond 404
    }
}
```

Keep a limit for slow senders in the proxy too, because a stranger needs no signature to open a connection: in Caddy the global option `servers { timeouts { read_body 10s } }`, in nginx `client_body_timeout 10s` and `limit_conn`. Hookdrill itself gives up on a body after 10 seconds (`408`) and counts only bytes that have really arrived, but it does not limit connections per address.

The URL for the sender is then `https://hooks.example.com/webhooks/github`. While you develop you need none of this: GitHub and Stripe have command line tools that forward to your machine, see their pages.

**Before real webhooks arrive, set `HOOKDRILL_LAB=false` in `.env`** and run `make up`. It removes the practice faults from the screen; one of them kills a worker.

## Send from your own code

`KIND=generic`: HMAC-SHA256 over `<unix time>.<body>`, and an `id` in the body that is the same when you send the same event again.

```bash
BODY='{"id": "order-1", "type": "order.paid", "data": {"total": 42}}'; TS=$(date +%s)
SIG=$(printf '%s.%s' "$TS" "$BODY" | openssl dgst -sha256 -hmac "$SOURCE_SECRET" | sed 's/.*= //')
curl -s localhost:8000/webhooks/generic -H "x-timestamp: $TS" -H "x-signature: sha256=$SIG" -d "$BODY"
# {"id":"…","duplicate":false,"deliveries":1}
```

Anything but `200` or `202` means: not stored, send it again later.

## What your application receives

The original body, byte for byte, the original headers of the provider, and a signature by Hookdrill in the Standard Webhooks format. One existing library therefore verifies all senders:

```python
from standardwebhooks import Webhook


def handle(request):
    event = Webhook(DESTINATION_SECRET).verify(request.body, request.headers)  # raises if it is not from Hookdrill
    if already_done(request.headers["webhook-id"]):  # the same event can arrive more than once
        return 200
    ...
```

`hookdrill-source` says which source it came from, `hookdrill-attempt` which try it is. Code that already checks the signature of GitHub or Shopify keeps working. For Stripe it works for the first tries only, because Stripe's signature is valid for 5 minutes; check the one by Hookdrill instead.

Answer with any 2xx within 15 seconds. Everything else is tried again, except `410 Gone`, which means: stop.

[examples/receiver.py](../examples/receiver.py) is a complete application that does all of this in one file, without a framework. `make example` starts it next to Hookdrill. Is yours safe too? [Test it](test-your-receiver.md).

## The same with the REST API

```bash
KEY=$(grep HOOKDRILL_BOOTSTRAP_API_KEY .env | cut -d= -f2-)
curl -s localhost:8000/v1/destinations -H "authorization: Bearer $KEY" -H 'content-type: application/json' \
  -d '{"name": "my-app", "url": "http://my-app:3000/webhooks"}'
# {"id": "<destination id>", "secret": "whsec_…", …}      the secret is shown only this once
curl -s localhost:8000/v1/sources -H "authorization: Bearer $KEY" -H 'content-type: application/json' \
  -d '{"name": "github", "kind": "github", "destination_ids": ["<destination id>"]}'
# {"webhook_path": "/webhooks/github", "secret": "…", …}
```

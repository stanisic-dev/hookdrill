# Surge

A self-hosted **webhook gateway**. It stands between the services that send you webhooks (GitHub, Stripe,
Shopify, your own systems) and your application:

* it checks the signature, stores the webhook and answers, so the sender never waits for your code;
* it forwards the webhook to your application and **keeps trying** when your application is down or answers with an error;
* it keeps the history of every try, and you can send one webhook or a whole group again;
* it tells you what happened, through a REST API and metrics.

Without something like this, a webhook that arrives during your deploy is often simply gone.

```
git clone <this repository> && cd triage-pipeline
make demo
```

You need Docker with Compose, `make`, and nothing else. The command creates random secrets in `.env`, starts everything,
sends a really signed webhook, breaks the receiver on purpose and shows how the retry gets through:

```
3. A signed webhook
   HTTP 202 {"id":"9314a339-…","duplicate":false,"deliveries":1}
   try 1: success, HTTP 200, 107 ms
   -> delivered
4. The same webhook again (senders do this when they are not sure it arrived)
   HTTP 200 {"id":"9314a339-…","duplicate":true}
5. The receiver breaks for two requests, so Surge retries with growing pauses
   try 1: failed, HTTP 500, 6 ms
   try 2: failed, HTTP 500, 63 ms
   try 3: success, HTTP 200, 5 ms
   -> delivered
```

Then: API on http://localhost:8000 (interactive documentation at `/docs`), test receiver on http://localhost:9000.
Ports taken? `SURGE_PORT=8100 RECEIVER_PORT=9100 make demo`. Stop with `make down`; `make clean` also deletes the data.

**Status.** This is a portfolio project. It has not run in production for anyone, and there is no web interface yet.
AI coding agents wrote the code. The author set the requirements, made the architecture decisions
([docs/adr](docs/adr/README.md)), and is responsible for how it is verified and operated.

## Use it for your own webhooks

The admin key is in `.env`. Two calls are enough: *where to forward*, and *who is sending*.

```bash
KEY=$(grep SURGE_BOOTSTRAP_API_KEY .env | cut -d= -f2-)

# 1. Your application. One that runs on this machine is reachable as host.docker.internal.
curl -s localhost:8000/v1/destinations -H "authorization: Bearer $KEY" -H 'content-type: application/json' \
  -d '{"name": "my-app", "url": "http://host.docker.internal:3000/webhooks"}'
# -> {"id": "<destination id>", "secret": "whsec_...", ...}   the secret is shown only this once

# 2. The sender. kind: github | stripe | shopify | standard | generic
curl -s localhost:8000/v1/sources -H "authorization: Bearer $KEY" -H 'content-type: application/json' \
  -d '{"name": "github", "kind": "github", "destination_ids": ["<destination id>"]}'
# -> {"webhook_path": "/webhooks/github", "secret": "...", ...}
```

How Surge reaches your application:

* **It runs in Docker** (works everywhere): `docker network connect triage-pipeline_default my-app`, use `http://my-app:3000/…` as the URL, and add the
  name to `.env`: `SURGE_EGRESS_ALLOW=receiver,host.docker.internal,my-app`, then `make up`.
* **It runs directly on this machine:** `host.docker.internal`, as above. It must listen on `0.0.0.0` (or the Docker bridge), not only on `127.0.0.1`. On Linux a firewall such as
  `ufw` usually blocks containers from reaching the host; the deliveries then show a timeout until you allow the port for Docker's networks.
* **It has a public address:** the `https://` URL, nothing else to do.

| sender | what to enter there |
|---|---|
| **GitHub** | repository → Settings → Webhooks: URL `https://<your host>/webhooks/github`, content type `application/json`, the `secret` from the answer above |
| **Stripe** | Stripe creates the secret (`whsec_…`): add the endpoint there first, then create the source with `"kind": "stripe", "secret": "whsec_…"` |
| **Shopify** | the secret is your app's client secret: `"kind": "shopify", "secret": "…"` |
| **anything else** | `"kind": "generic"`: HMAC-SHA256 over `<unix time>.<body>`, see below |

GitHub and Stripe can only reach a public HTTPS address. Surge listens on `127.0.0.1` and does no TLS: put your
reverse proxy (Caddy, nginx) or a tunnel in front, and expose only `/webhooks/`.

Sending from your own code, or from a shell:

```bash
BODY='{"id": "order-1", "type": "order.paid", "data": {"total": 42}}'; TS=$(date +%s)
SIG=$(printf '%s.%s' "$TS" "$BODY" | openssl dgst -sha256 -hmac "$SOURCE_SECRET" | sed 's/.*= //')
curl -s localhost:8000/webhooks/<source> -H "x-timestamp: $TS" -H "x-signature: sha256=$SIG" -d "$BODY"
```

### What your application receives

The original body, byte for byte, the original provider headers, and a signature by Surge in the
[Standard Webhooks](https://www.standardwebhooks.com) format, so one existing library verifies all sources:

```python
from standardwebhooks import Webhook


def handle(request):
    event = Webhook(DESTINATION_SECRET).verify(request.body, request.headers)  # raises if it is not from Surge
    if already_done(request.headers["webhook-id"]):  # see the next section
        return 200
    ...
```

Answer with any 2xx within the timeout (15 s by default). Everything else is tried again, except `410 Gone`.

## What it guarantees, and what it does not

**Delivery is at-least-once.** After Surge has answered `202`, the webhook is stored in Postgres and is forwarded until your
application answers 2xx or the tries are used up (12 by default, together about 70 minutes on average; up to 30 with `max_attempts`). **Your application can receive the same webhook more than
once.** That cannot be avoided: if a worker dies after your application did its work but before the answer was
recorded, nobody can know whether it arrived, so it is sent again. Every copy has the same `webhook-id`; remember the ids you
have finished, in the same database transaction as the work itself.

| situation | what happens |
|---|---|
| your application is down | retries with growing, random pauses; then `dead` until you replay it |
| the sender sends the same event twice | stored once, answered `200 {"duplicate": true}` |
| a worker dies in the middle of a request | another worker takes over after 45 s; the history shows `abandoned`; **a repeated request is possible** |
| Redis loses its data | Postgres knows what is unfinished; the work is put back in the queue |
| Postgres is down | webhooks are refused with a 5xx; the sender has to retry (GitHub does not do it by itself) |
| too much traffic | `503` with `Retry-After`, nothing stored: a refusal on purpose, not a crash |

Known limits:

* No ordering: a retried webhook arrives after newer ones.
* One slow destination can occupy the workers and delay the others; there is no limit per destination yet.
* GitHub and Shopify sign neither a time nor the event id. A stolen request stays valid; only the id check stops a copy, and the id header can be changed.
* On a late retry or replay the *original* Stripe signature is older than Stripe's 5 minutes. Verify the signature by Surge instead.
* GitHub's "Redeliver" button reuses the id, so Surge answers "duplicate". Use the Surge replay.
* Bodies up to 1 MiB. Events are deleted 30 days after arrival, unless still unfinished. A source without a destination stores events but never forwards them later.
* While Redis is down the REST API rate limit is off.

### Protection against misuse

A gateway that sends requests to any URL is a tool for reaching internal networks (SSRF). Surge resolves the host itself,
refuses every address that is not public, and connects to exactly the address it checked; redirects are not followed, and plain
`http` is refused. Exceptions are listed by the operator in `SURGE_EGRESS_ALLOW`; link-local addresses (cloud metadata) are never allowed.

## REST API

`Authorization: Bearer srg_…`. The full description is in [openapi.json](openapi.json) and at `/docs`.

| | |
|---|---|
| `GET /v1/deliveries?status=dead&destination_id=…` | what was (not) delivered |
| `GET /v1/deliveries/{id}` | one delivery with every try: time, HTTP status, answer, error, duration |
| `POST /v1/deliveries/{id}/replay` | send it again |
| `POST /v1/deliveries/replay` | send a group again: by destination, status and time |
| `GET /v1/events`, `GET /v1/events/{id}` | received webhooks |
| `/v1/sources`, `/v1/destinations` | configuration; secrets are replaced with `PATCH` |
| `/v1/keys` | API keys with the permission `read`, `replay` or `admin` |

Keys are stored as SHA-256 hashes. Each key may make 10 requests per second (bursts up to 50); above that the answer is `429` with `Retry-After`.
Lists use cursors (`next_cursor`), errors are [problem+json](https://www.rfc-editor.org/rfc/rfc9457) with a fixed `code`.

## How it works

```mermaid
flowchart LR
    S[Sender] -- "signed webhook" --> A[API]
    A -- "1. store" --> P[(Postgres<br/>the truth)]
    A -- "2. delivery id" --> Q[[Redis Stream]]
    A -. "3. 202" .-> S
    Q --> W[Workers]
    W -- "claim, record result" --> P
    W -- "signed request" --> D[Your application]
    W -- "failed: due time" --> R[(Redis sorted set)]
    R -- "time is up" --> Q
    W -- "is anything missing?" --> P
```

* **Postgres is the truth, Redis only carries ids.** A lost Redis message costs time, never a webhook.
* **One SQL statement per state change**, valid only from the expected state. A worker proves its ownership with a *lease*, so one that was
  too slow cannot overwrite the result of the worker that took over.
* **A stopped worker loses nothing**: its messages stay unacknowledged and are taken over.

| file | |
|---|---|
| `app/ingest.py` | receives webhooks |
| `app/signatures.py` | the five signature formats |
| `app/deliveries.py` | the state machine in SQL |
| `app/worker.py`, `app/retry.py` | forwarding, retries, recovery |
| `app/egress.py` | the only place that sends requests; SSRF protection |
| `app/v1.py`, `app/auth.py` | REST API, keys, rate limit |
| `app/migrations/` | database schema |

A destination can also have `"kind": "triage"`: a built-in example of an application behind the gateway, in which a language model
sorts support tickets. It uses a mock by default and never calls a real model without your key.

`make monitoring` adds Grafana (:3000), Prometheus (:9090) and Jaeger (:16686). Settings: [.env.example](.env.example) and `app/config.py`.

## Tests

```bash
python3 -m venv .venv && . .venv/bin/activate && make dev
make ci          # or one of: make lint, unit, integration, audit, image
```

Integration tests use a real Postgres and Redis (started by Docker) and a real HTTP receiver. They cover, among other things: a worker that
dies after the receiver did the work but before the answer was recorded, a worker that comes back too late, lost Redis data, a duplicate message during a backoff, DNS rebinding, concurrent
replays, and pagination while new rows arrive. Signature checks are compared with the test vector GitHub publishes and with
the official Stripe and Standard Webhooks libraries.

GitHub Actions ([ci.yml](.github/workflows/ci.yml)) runs the same `make` targets plus `make demo`. **It has never run yet**: it runs for the first time
when this version is pushed. Until then, the only evidence is that every step passes locally.

## Load test

`loadtest/run.sh` (about 10 minutes, only Docker and Python) starts its own stack with a fixed CPU budget, sends signed webhooks with k6 and
reads the results from Prometheus and the API. Budget: 2 API and 2 worker processes with 1 CPU each, Postgres 2 CPU, Redis, nginx and the receiver 1 CPU each. The receiver
answers 5 % of the requests with an error, so retries are part of every run.

Measured on 2026-12-28 at commit `5a252e0`; raw output in [loadtest/results](loadtest/results), table by `loadtest/table.py`:

| scenario | offered/s | accepted/s | refused on purpose | errors | not sent by k6 | answer p50 | answer p95 | end to end p50 | end to end p95 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| steady50 (**limit missed**) | 50 | 47 | 0 | 0 | 0 | 103 ms | 656 ms | 0.20 s | 1.09 s |
| steady100 (**limit missed**) | 100 | 92 | 410 | 0 | 0 | 117 ms | 1,062 ms | 0.40 s | 2.27 s |
| overload300 (**limit missed**) | 300 | 91 | 10,518 | 0 | 637 | 1,077 ms | 2,343 ms | 12.45 s | 28.53 s |
| backpressure | 300 | 49 | 6,683 | 0 | 225 | 571 ms | 1,535 ms | - | - |

**Nothing was lost.** The API accepted 26,045 webhooks. Postgres had 26,045 delivered, and 26,045 different ones had arrived at the receiver. (These are totals; the ids were not compared one by one.)
There were no errors and no unanswered requests.

**The speed limits were missed, so the benchmark as a whole failed.** The limits: p95 under 500 ms and at most 1 % refused at 50 and 100 webhooks per second, p95 under 2 s under overload.
The machine is a shared virtual one (18 vCPU, AMD EPYC 2.0 GHz) that was busy with other work: before the test, some process was waiting for a CPU 57 % of the time. How
much of the latency comes from that was not measured. The honest summary: on this machine and budget Surge keeps up with 50 webhooks per second without refusing any, starts to refuse at 100, and takes
about 90 per second at most.

* Refusals are `503` with `Retry-After`, on purpose, with nothing stored. They are still 5xx answers for the sender, therefore they have their own column.
* *overload300*: 300 per second are more than this budget can take. What was accepted waited up to half a minute in the queue.
* *backpressure*: the workers are stopped, the queue grows to its limit (2,000, here 2,070 because of requests already on their way) and the API refuses everything after that. After the workers started again, the
  queue was empty in 45.2 s.

An earlier version, before it was a gateway, accepted 168 per second under the same overload. It is not the same work: that version called a built-in mock, this one signs and sends a real HTTP request and
writes a history row for every try.

## Licence

MIT

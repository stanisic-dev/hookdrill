# Surge

A self-hosted **webhook gateway**. It stands between the services that send you webhooks (GitHub, Stripe,
Shopify, your own systems) and your application:

* it checks the signature, stores the webhook and answers, so the sender never waits for your code;
* it forwards the webhook to your application and **keeps trying** when your application is down or answers with an error;
* it keeps the history of every try, and you can send one webhook or a whole group again;
* it shows you what happened, live on a screen, through a REST API and with metrics.

Without something like this, a webhook that arrives during your deploy is often simply gone.

![Live page while the receiver is down](docs/img/live.png)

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

Then: screen on http://localhost:8000 (log in with `SURGE_BOOTSTRAP_API_KEY` from `.env`), API documentation at `/docs`, test receiver on http://localhost:9000.
Ports taken? `SURGE_PORT=8100 RECEIVER_PORT=9100 make demo`. Stop with `make down`; `make clean` also deletes the data.

**Status.** This is a portfolio project. It has not run in production for anyone.
AI coding agents wrote the code. The author set the requirements, made the architecture decisions
([docs/adr](docs/adr/README.md)), and is responsible for how it is verified and operated.

## The screen

| | |
|---|---|
| **Live** | what comes in, goes out and fails, second by second; workers; six practice faults |
| **Deliveries** | every delivery with its history: each try, the pause before it, status, answer, which worker |
| **Dead letters** | what Surge gave up on, and *Replay* for one or for all |
| **Connections** | sources and destinations, and a signed test webhook at the press of a button |
| **Receiver check** | sends your receiver duplicates, bursts and forgeries, and says what it does wrong |

![History of one delivery](docs/img/history.png)

Try this: add the test receiver as a destination, add a source, send a test webhook. Then press *Receiver is down* and watch 25 webhooks wait, get retried, and arrive.

The practice faults only accept sources that send to the test receiver. **For real traffic set `SURGE_LAB=false` in `.env`**: one of them kills a worker.
The screen works without mouse, in dark and light, and on a phone. How it stays up to date when the connection breaks or an API process dies: [ADR 16](docs/adr/0016-live-channel.md).

## Use it for your own webhooks

On the screen, or with the API. The admin key is in `.env`. Two calls are enough: *where to forward*, and *who is sending*.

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
| the API dies after storing a webhook, before answering | the sender gets no answer and sends it again: answered as a duplicate; the stored one is delivered after 5 minutes at the latest |
| Redis is down | webhooks are still accepted; delivery continues when Redis is back |
| Redis loses its data | Postgres knows what is unfinished; the work is put back in the queue |
| Postgres is down or does not answer | webhooks are refused with `503`; the sender has to retry (GitHub does not do it by itself) |
| too much traffic | `503` with `Retry-After`, nothing stored: a refusal on purpose, not a crash |

Known limits:

* No ordering: a retried webhook arrives after newer ones.
* One slow destination can occupy the workers and delay the others; there is no limit per destination yet.
* GitHub and Shopify sign neither a time nor the event id. A stolen request stays valid; only the id check stops a copy, and the id header can be changed.
* On a late retry or replay the *original* Stripe signature is older than Stripe's 5 minutes. Verify the signature by Surge instead.
* GitHub's "Redeliver" button reuses the id, so Surge answers "duplicate". Use the Surge replay.
* Bodies up to 1 MiB. Events are deleted 30 days after arrival, unless still unfinished. A source without a destination stores events but never forwards them later.
* No daily limit for the cost of the language model in the triage example. Each ticket costs at most two calls, but nothing limits the number of tickets.
* While Redis is down the REST API rate limit is off, and so is the limit on waiting deliveries: webhooks are accepted as long as Postgres can store them.

### Protection against misuse

A gateway that sends requests to any URL is a tool for reaching internal networks (SSRF). Surge resolves the host itself,
refuses every address that is not public, and connects to exactly the address it checked; redirects are not followed, and plain
`http` is refused. Exceptions are listed by the operator in `SURGE_EGRESS_ALLOW`; link-local addresses (cloud metadata) are never allowed.

## Test your own receiver

The simulator plays a provider on a bad day and tells you what your application does wrong:

```bash
pip install .          # or: make simulate, which attacks the test receiver of this repository
SURGE_SIM_SECRET=… surge-sim --url http://localhost:3000/webhooks --kind github --probe http://localhost:3000/webhook-effects
```

```
Receiver http://localhost:9000/hook (standard): 338 requests in 6 s

PASSED     valid           answered HTTP 200 in 7 ms
PASSED     burst           200 events at 100/s accepted, p95 18 ms, and the work was done exactly once per event
PASSED     duplicates      24 copies of 5 events answered 2xx, and the work was done exactly once per event
PASSED     out_of_order    the newest version stayed, older ones did not overwrite it
PASSED     impatient       5 events sent twice (the receiver answered within 30 ms, too fast to hang up on it), and the work was done exactly once per event
PASSED     broken_upload   the complete event was accepted after a broken one, and the work was done exactly once per event
PASSED     slow_upload     a normal webhook was answered in 4 ms next to 10 slow senders
PASSED     bad_signature   refused: signed with another secret, no signature, changed after signing, a day old (replay)
PASSED     bad_content     6 odd but signed requests, none answered 5xx
PASSED     mass_replies    50 replies to one conversation accepted, and the work was done exactly once per event
PASSED     calls           20 events of 5 calls accepted, transcripts of 192 KB, and the work was done exactly once per event
PASSED     receiver_500    the receiver answered with an error (HTTP 500), delivered at try 3, and the work was done exactly once per event
PASSED     receiver_slow   the receiver was too slow (no answer in time), delivered at try 2, and the work was done exactly once per event
PASSED     receiver_drops  the connection broke before the answer (connection failed), delivered at try 2, and the work was done exactly once per event

PASSED: 14 passed
```

(`make simulate`, 2026-12-29, commit `8efd2dc`)

It sends a burst, repeated events, events in the wrong order, events again after it hung up, half requests, very slow requests, forged and old signatures, odd content, 50 replies to one conversation at the same moment, and phone calls with large
transcripts. With `--control` it also makes the receiver fail, answer too late or cut the connection. The same runs through the API: `POST /v1/simulations`, for example with the id of a saved destination.

* From outside only the *answer* is visible. Whether the work was done once or three times can be checked only if your application offers a small `--probe` endpoint
  (format: top of [app/simulator.py](app/simulator.py)). Without it the result is `unverified`, never `passed`.
* It is not a tool for attacks. Local addresses and hosts in `SURGE_EGRESS_ALLOW` can be tested directly. A public host must first serve a token that proves that you control it, and then gets at most 20 requests per second
  and 1,000 in total. Other private addresses are refused.

## Break it yourself

```bash
make drill-all         # about 12 minutes, an own empty system, nothing left behind
make drill-redis_down  # one of them
```

```
PASS  worker_killed         12 checks     27 s
PASS  api_killed            12 checks     50 s
PASS  redis_down            12 checks     73 s
PASS  db_slow               12 checks     46 s
PASS  destination_down      12 checks     24 s
PASS  llm_down              11 checks     79 s
PASS  duplicate_storm       12 checks     18 s
PASS  poison                22 checks     44 s
PASS  spike_10x             12 checks     41 s
PASS  bus_down              13 checks     56 s
PASS  bus_replay            11 checks    120 s
```

(2026-12-29, commit `b39310e`, a fresh clone on a machine under heavy load. The full text is in [drills/example-output.txt](drills/example-output.txt).) The two full runs before this one each had one failure: `bus_down` found that the bus lost confirmed events (fixed, [ADR 21](docs/adr/0021-outbox.md)), and `llm_down` measured before the workers had started (fixed in the drill). Earlier versions of the drills sometimes failed on this busy machine, although no webhook was lost:
the fault came after the last webhook, or hit a worker that had nothing to do. A drill that hits nothing has to fail. Now they send until the fault is over, and try a kill or a spike up to three times until it hits.

Every drill sends webhooks, breaks something, repairs it, sends again what was not accepted (as providers do) and then compares **ids, not totals**: accepted by the API → stored in Postgres → done by the receiver. It also has
to show that the fault really hit; a test that passes because nothing broke proves nothing.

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
| `POST /v1/simulations`, `GET /v1/simulations/{id}` | test a receiver, read the report |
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
    P -. "outbox (optional)" .-> L[Relay]
    L -.-> K[[Kafka topic]]
    K -.-> C[audit log,<br/>analytics, yours]
```

* **Postgres is the truth, Redis only carries ids.** A lost Redis message costs time, never a webhook.
* **One SQL statement per state change**, valid only from the expected state. A worker proves its ownership with a *lease*, so one that was
  too slow cannot overwrite the result of the worker that took over.
* **Webhooks are written in groups.** What arrives while a write is running goes into the next one: one commit for many webhooks, no waiting when there is no load.
* **A stopped worker loses nothing**: its messages stay unacknowledged and are taken over.

| file | |
|---|---|
| `app/ingest.py` | receives webhooks |
| `app/signatures.py` | the five signature formats |
| `app/batcher.py` | group commit |
| `app/deliveries.py` | the state machine in SQL |
| `app/worker.py`, `app/retry.py` | forwarding, retries, recovery |
| `app/egress.py` | the only place that sends requests; SSRF protection |
| `app/v1.py`, `app/auth.py` | REST API, keys, rate limit |
| `app/relay.py`, `app/bus_consumers.py` | from the outbox to the event bus; audit log and analytics |
| `app/live.py`, `ui/src/live.ts` | the live channel, both ends |
| `app/lab.py` | test webhooks, practice faults |
| `ui/` | the screen |
| `app/simulator.py`, `drills/` | the simulator, the drills |
| `app/mcp_server.py` | the tools for AI assistants |
| `app/llm.py`, `app/prompts/` | language models behind one small interface; the prompt |
| `evals/` | labelled tickets, recorded answers, and the gate in CI |
| `support/` | the example application: an agent that prepares replies |
| `deploy/helm/surge/`, `deploy/k8s/` | the Helm chart, and small databases to try it with |
| `deploy/terraform/gke/` | a small cluster in Google Cloud; checked, never applied |
| `app/migrations/` | database schema |

## AI assistants and AI examples

None of this is needed to run the gateway, and nothing calls a real model without your key.

### Ask an assistant why webhooks failed (MCP)

Surge is an [MCP](https://modelcontextprotocol.io) server at `/mcp`. With Claude Code, for example:

```bash
claude mcp add --transport http surge http://localhost:8000/mcp --header "Authorization: Bearer $KEY"
```

It gets three tools: list failed deliveries, show one, replay one. Give it a key with only `read` if it should only look; replaying needs the right `replay` and a second call with a code, which the assistant is told to ask you about first. Text from webhooks is marked as untrusted. [A real session](docs/mcp-session.md), [ADR 29](docs/adr/0029-mcp.md)

### Sorting tickets

A destination with `"kind": "triage"` lets a language model sort support tickets: category, priority, a summary and a draft. How good is it? On 144 synthetic test tickets that were not used while writing the prompt (Claude Haiku 5.5, recorded 2026-12-29):

| | keyword rules | first prompt | current prompt |
|---|---:|---:|---:|
| right category | 51 % | 87 % | **95 %** (90 to 98 %) |
| right priority | 47 % | 60 % | **94 %** (89 to 97 %) |
| urgent tickets missed | 9 of 9 | 0 of 9 | 0 of 9 |
| answers that do not fit the schema | 0 | 4 | 0 |
| cost per 1,000 tickets | $0 | $0.24 | $0.34 |
| time, median | under 1 ms | 1.8 s | 2.5 s |

**Read this with care**: no human labelled the tickets, and the current prompt contains the rules by which they were labelled. That explains much of the jump in priority. All numbers per class, the larger model and the known errors: [evals/REPORT.md](evals/REPORT.md). How it was measured and what it does not say: [evals/README.md](evals/README.md).

`make evals` grades the recorded answers again, without a model. CI fails if the prompt changed but nobody asked the model again, if a number falls below its limit, or if one ticket is wrong that was right before.

### An agent that prepares replies

`make support` starts an [example application](support/README.md) behind Surge: an agent (LangGraph) gets a ticket as a webhook, looks up the order and the help articles, and proposes a reply. Nothing is sent before a person approves it. In 72 recorded runs, 30 of them with hostile tickets, it proposed no unsafe reply; in three it wrote a misleading note for the colleague. That is a small sample. What it must never do is therefore not left to the model but written in code, and tested with a "model" that is already on the attacker's side.

## Event bus (optional)

`make bus` adds [Redpanda](https://www.redpanda.com), which speaks the Kafka protocol. Every finished delivery then becomes an event on the topic `surge.deliveries.v1`, and any number of programs can read it, each at its own speed. Two are included: an audit log (`GET /v1/audit`) and statistics per minute (`GET /v1/analytics`).

* The event is written in the same database statement as the result of the delivery (*outbox*), so none is missing and none is invented. If the bus is down, deliveries go on and the events wait.
* `make bus` writes the setting into `.env`, so later commands like `docker compose up -d worker` keep it. Before, such a command turned the bus off without a word, and events that finish while it is off never reach it.
* `make bus` runs Redpanda with settings that write to disk before they confirm. Its usual development mode does not, and lost confirmed events in our crash test ([ADR 21](docs/adr/0021-outbox.md)).
* Events of one conversation stay in order. An event can arrive twice; both consumers notice it.
* A consumer can start again from the beginning: `surge-consumer analytics replay --rebuild` deletes its sums and counts the last 7 days again.

Why the work queue stays in Redis, and when one of the two systems would be enough: [ADR 20](docs/adr/0020-event-bus.md).

## On Kubernetes

There is a [Helm chart](deploy/helm/surge). **It has run in local clusters only** (k3d and kind, one node), never in a cloud and never in production. To try it you need Docker and about 4 GB of memory:

```bash
./scripts/tools.sh && export PATH="$PWD/.tools:$PATH"   # helm, kubectl, k3d, kind, kubeconform; checksums are verified
make k8s-up        # a cluster with Postgres, Redis, Redpanda, KEDA and Surge; listens on 127.0.0.1 only
make k8s-drills    # break it; one of them: python3 drills/k8s.py spike
make k8s-down
```

In your own cluster, bring your own Postgres and Redis and create a Secret; [values.yaml](deploy/helm/surge/values.yaml) explains every setting.

```
PASS  smoke                 12 checks     40 s
PASS  spike                 14 checks    129 s
PASS  rolling_update        15 checks    168 s
PASS  bad_update            14 checks    124 s
PASS  pod_killed            13 checks     62 s
PASS  node_drain            13 checks     58 s
PASS  too_many_connections  13 checks    377 s
```

(2026-12-29, k3d with Kubernetes 1.35, on a busy shared machine, commit `fe7ab7e`. The full text is in [drills/example-output-k8s.txt](drills/example-output-k8s.txt).) As above, every drill compares ids. What they showed:

* **spike**: 3,000 webhooks, 80 per second, while one worker manages 20. The workers went from 1 to 6, the queue emptied, and they went back to 1.
* **rolling_update**: every pod was replaced under load. Of 5,803 webhooks none was lost; two senders saw a broken connection and sent again.
* **too_many_connections**: with 20 workers and a Postgres that allows 60 connections, everything looked healthy until the first wave. Then 2,160 of 4,800 webhooks were refused (and accepted later). The chart refuses such a setting; the drill has to lie to it.

Three things did not work the first time, and only the drills noticed: the autoscaler could not find Redis and did nothing while everything looked green; the test sender reused connections that had been closed; and when all connections were taken, `helm upgrade` could not repair it, because its migration job needs one too. The first is now checked by the chart, the last is in the [runbook](docs/runbook.md).

There are also Terraform files for a small GKE Autopilot cluster. They pass `terraform validate` and **were never applied**; what a trial would cost is in [COST.md](deploy/terraform/gke/COST.md).

## Monitoring

`make monitoring` adds Grafana (:3000), Prometheus (:9090) and Jaeger (:16686). Settings: [.env.example](.env.example) and `app/config.py`.

Surge has two objectives (SLO), and Prometheus calculates how fast the allowed failures are being used up:

* **99.9 %** of webhooks are stored; a wrong signature is the sender's mistake and does not count;
* for **99 %** of deliveries the first try starts **within 5 seconds**.

There are 14 alerts. Each has a test (`make alerts`) and a section in the [runbook](docs/runbook.md) that says what to do. Tests with invented numbers were not enough: when we stopped all workers of a running system, a wrong alert fired
and the queue depth stood still ([ADR 18](docs/adr/0018-slo-and-alerts.md)). There is no Alertmanager here, so nobody gets called; you see alerts in Prometheus and as marks in Grafana.

![Grafana after all workers were stopped for 110 seconds](docs/img/grafana.png)

*All workers were stopped for 110 seconds, then started again. 1,047 webhooks were sent, all were delivered, 444 of them started late.*

## Tests

```bash
python3 -m venv .venv && . .venv/bin/activate && make dev
make ci          # or one of: make lint, evals, unit, integration, support-test, audit, alerts, ui, image
make e2e         # the screen in a real browser (Node 22); then make e2e-down
```

Integration tests use a real Postgres, Redis and Redpanda (started by Docker) and a real HTTP receiver. They cover, among other things: a worker that
dies after the receiver did the work but before the answer was recorded, a worker that comes back too late, lost Redis data, a duplicate message during a backoff, DNS rebinding, concurrent
replays, and pagination while new rows arrive. Signature checks are compared with the test vector GitHub publishes and with
the official Stripe and Standard Webhooks libraries.

The browser tests run against two API processes behind nginx. They add a connection, send a webhook, break the receiver and wait for the recovery; replay dead letters; kill a worker;
kill the API process the browser is connected to; stop Redis; and look for text that is cut off at 1440, 768 and 390 pixels.

GitHub Actions ([ci.yml](.github/workflows/ci.yml)) runs the same `make` targets plus `make e2e`, `make demo`, `make simulate`, `make drill-all`, the Terraform check, and an installation of the chart in a kind cluster. **It has never run yet**: it runs for the first time
when this version is pushed. Until then, the only evidence is that every step passes locally.

## Load test

`loadtest/run.sh` (about 10 minutes, only Docker and Python) starts its own stack with a fixed CPU budget, sends signed webhooks with k6 and
reads the results from Prometheus and the API. Budget: 2 API and 2 worker processes with 1 CPU each, Postgres 2 CPU, Redis, nginx and the receiver 1 CPU each. The receiver
answers 5 % of the requests with an error, so retries are part of every run.

Measured on 2026-12-29 at commit `0f9faf8`; raw output in [loadtest/results](loadtest/results), table by `loadtest/table.py`:

| scenario | offered/s | accepted/s | refused on purpose | errors | not sent by k6 | answer p50 | answer p95 | end to end p50 | end to end p95 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| steady100 (**limit missed**) | 100 | 98 | 0 | 0 | 0 | 135 ms | 727 ms | 0.21 s | 0.98 s |
| steady200 (**limit missed**) | 200 | 192 | 0 | 0 | 154 | 254 ms | 1,105 ms | 0.43 s | 1.84 s |
| steady400 (**limit missed**) | 400 | 369 | 0 | 0 | 1,152 | 355 ms | 1,037 ms | 0.58 s | 2.02 s |
| overload1000 (**limit missed**) | 1000 | 379 | 12,532 | 0 | 23,930 | 1,050 ms | 2,697 ms | 2.74 s | 9.00 s |
| backpressure | 400 | 69 | 9,609 | 0 | 283 | 243 ms | 873 ms | - | - |

**Nothing was lost, and this time every id was compared.** 65,028 webhooks were accepted; the same 65,028 ids are in Postgres, delivered, and done once by the receiver
([reconcile.json](loadtest/results/reconcile.json)). There were no errors and no unanswered requests.

**The speed limits were missed, so the benchmark as a whole failed.** The limits: p95 under 500 ms and at most 1 % refused at 100, 200 and 400 per second, p95 under 2 s under overload. Nothing was refused at 100 to 400 per second,
but the slowest 5 % waited longer than allowed. **The goal of 1,000 accepted per second was not reached.**

How much depends on the neighbours on this machine shows [the run before](loadtest/earlier-run.md), 40 minutes earlier with the same application code: p95 at 100 per second was 251 ms instead of 727 ms, and under overload it accepted 523 per second instead of 379. There, two of the four limits were missed.

* Refusals are `503` with `Retry-After`, on purpose, with nothing stored. They are still 5xx answers for the sender, therefore they have their own column.
* *not sent by k6*: k6 holds at most 600 open requests. When answers are slow, it cannot send everything, so the real offer was lower than the column says.
* *backpressure*: the workers are stopped, the queue grows to its limit (2,000) and the API refuses everything after that. After the workers were started again, 2,067 waiting deliveries were
  done in 5.1 s, about 400 per second. Before that, 9 s went by until the first worker was running.
* The machine is a shared virtual one (18 vCPU, AMD EPYC 2.0 GHz), busy with other work: before the test, some process was waiting for a CPU 37 to 47 % of the time.

### Before and after

`loadtest/compare.sh ccd4a1e 6be3880` runs the previous version, this one, and this one with PgBouncer in turn, on the same budget, with 1,000 per second offered. Three rounds ([raw output](loadtest/before-after.txt)):

| version | accepted/s (three rounds) | median | answer p50 | answer p95 | Postgres CPU per webhook |
|---|---:|---:|---:|---:|---:|
| before (`ccd4a1e`) | 78, 61, 95 | 78 | 1,469 ms | 3,588 ms | 12.5 ms |
| **now** (`6be3880`) | 618, 459, 598 | 598 | 579 ms | 1,516 ms | 1.7 ms |
| now, with PgBouncer | 429, 625, 547 | 547 | 662 ms | 1,714 ms | 1.6 ms |

In all nine runs some process on the machine was waiting for a CPU 54 to 67 % of the time. No request failed.

What was slow, in the order in which it was found:

1. **Waiting for the disk.** 331 of about 416 samples of active Postgres connections were waiting for `WALWrite`. The disk manages about 226 synchronous writes per second, and one webhook needed four or five commits. Now many webhooks share one commit ([ADR 12](docs/adr/0012-group-commit.md)).
2. **The HTTP client** took 70 % of the CPU time of a worker. Replaced ([ADR 14](docs/adr/0014-aiohttp.md)).
3. **The web framework** took more than half of the CPU time of the API. `POST /webhooks/…` is now answered in front of it.
4. **Outside the code:** nginx ran out of file descriptors at 1,000 per second.

What limits it now: Postgres needs about 1.7 ms of CPU per webhook for the inserts and their indexes. With 2 CPUs that is a little over 1,000 per second at best, on a machine that has nothing else to do.
PgBouncer did not make it faster, because the number of connections (29) is not the limit ([ADR 13](docs/adr/0013-pgbouncer.md)).

## Licence

MIT

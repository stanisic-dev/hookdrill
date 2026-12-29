<p align="center"><img src="ui/public/icon.svg" width="84" height="84" alt=""></p>
<h1 align="center">Hookdrill</h1>
<p align="center"><b>A self-hosted webhook gateway, and a tester for your webhook receiver.</b></p>
<p align="center">
  <a href="https://hookdrill.vendreel.com"><b>Live demo</b></a> · <a href="https://hookdrill.vendreel.com/docs">REST API</a> · <a href="docs/adr/README.md">Decisions</a> · <a href="docs/load-test.md">Load test</a>
</p>
<p align="center">
  <a href="https://github.com/stanisic-dev/hookdrill/actions/workflows/ci.yml"><img src="https://github.com/stanisic-dev/hookdrill/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/licence-MIT-blue" alt="MIT"></a>
</p>

GitHub sends a webhook once. If your application is just being deployed, it is gone. Hookdrill stands in between: it checks the signature, stores the webhook, answers at once, and then forwards it to your application **until it gets through**. You see every try, and you can send one webhook or all of last night again.

![A webhook arrives, the receiver breaks, deliveries wait and get through after the repair](docs/img/tour.gif)

```bash
git clone https://github.com/stanisic-dev/hookdrill.git && cd hookdrill
make demo
```

**Try it without installing:** in the [live demo](https://hookdrill.vendreel.com) press a button under *Break something* (a burst, a dead receiver, a crashed worker) and watch it recover. Everybody shares it, and connections cannot be changed there.

You need Docker with Compose and `make`, nothing else. The first start builds the image, which takes a few minutes. Then the demo sends a really signed webhook, breaks the receiver on purpose and shows how the retry gets through:

```
5. The receiver breaks for two requests, so Hookdrill retries with growing pauses
   try 1: failed, HTTP 500, 6 ms
   try 2: failed, HTTP 500, 63 ms
   try 3: success, HTTP 200, 5 ms
   -> delivered
```

Now open http://localhost:8000. The key to log in: `grep HOOKDRILL_BOOTSTRAP_API_KEY .env`. Ports taken? `HOOKDRILL_PORT=8100 RECEIVER_PORT=9100 make demo`. Stop with `make down`; `make clean` also deletes the data.

> **Status.** A portfolio project. It has not run in production for anyone, and real GitHub, Stripe and Shopify accounts have not been connected yet; the signatures are checked against their published examples and libraries.
> **AI coding agents wrote the code.** The author set the requirements, made the [architecture decisions](docs/adr/README.md), and is responsible for how it is verified and operated. [How that worked](#how-it-was-built)

## Use it for your own webhooks

One command connects a sender with your application, sends a signed test webhook, and tells you what is wrong if it does not arrive:

```bash
docker network connect --alias my-app hookdrill_default <your container>      # so that Hookdrill can reach it
make connect KIND=github URL=http://my-app:3000/webhooks
```

```
  webhook path        /webhooks/github   (after the address under which Hookdrill is reachable)
  secret              k3v…   enter it at the sender
WORKS: your application answered HTTP 200 in 12 ms.
```

| guide | |
|---|---|
| [GitHub](docs/github.md), [Stripe](docs/stripe.md) | step by step, also without a public address |
| [Everything else](docs/connect.md) | Shopify, Standard Webhooks, your own code; applications that do not run in Docker; HTTPS in front; the same with the REST API |
| [Test your own receiver](docs/test-your-receiver.md) | duplicates, bursts, wrong order, forgeries |

No application at hand? `make example` starts [a small one](examples/receiver.py), already connected. It is also the code to copy from: signature, "only once" and wrong order in one file.

## Is your receiver safe?

```bash
SECRET=whsec_... make check-receiver URL=http://my-app:3000/webhooks PROBE=http://my-app:3000/webhook-effects
```

```
PASSED     burst           200 events at 100/s accepted, p95 28 ms, and the work was done exactly once per event
FAILED     duplicates      the work was done more than once for 5 of 5 events
                           -> Remember the ids of events you have finished, in the same database transaction as the work, and answer 200 when an id comes again.
FAILED     bad_signature   ACCEPTED: signed with another secret; ACCEPTED: no signature; ACCEPTED: changed after signing; ACCEPTED: a day old (replay)
                           -> Sign the raw body, before parsing JSON; compare in constant time; check the age; answer 401.
```

That is a part of the output for a receiver that answers 200 to everything. Fourteen checks play a provider on a bad day: bursts, repeated events, events in the wrong order, half and very slow requests, forged and old signatures. It says `unverified`, never `passed`, when it cannot see whether the work was done once. It sends only to your own machine and to hosts you allowed or proved to control. [Guide](docs/test-your-receiver.md)

## What it guarantees, and what it does not

**Delivery is at-least-once.** After Hookdrill has answered `202`, the webhook is stored in Postgres and is forwarded until your application answers 2xx or the tries are used up (12 by default, together about 70 minutes on average). Then it waits as a *dead letter* until you replay it. **Your application can receive the same webhook more than once**: if a worker dies after your application did its work but before the answer was recorded, nobody can know whether it arrived. Every copy has the same `webhook-id`; remember the ids you have finished, in the same transaction as the work.

| situation | what happens |
|---|---|
| your application is down | retries with growing, random pauses; then `dead` until you replay it |
| the sender sends the same event twice | stored once, answered `200 {"duplicate": true}` |
| a worker dies in the middle of a request | another worker takes over after about 45 to 60 s; the history shows `abandoned`; **a repeated request is possible** |
| the API dies after storing a webhook, before answering | the sender gets no answer and sends it again: answered as a duplicate; the stored one is delivered a little more than 5 minutes later at the latest |
| Redis is down | webhooks are still accepted; delivery continues when Redis is back |
| Redis loses its data | Postgres knows what is unfinished; the work is put back in the queue |
| Postgres is down or does not answer | webhooks are refused with `503`; the sender has to retry (GitHub does not do it by itself) |
| too much traffic | `503` with `Retry-After`, nothing stored: a refusal on purpose, not a crash |

Known limits:

* No ordering: a retried webhook arrives after newer ones.
* One slow destination can occupy the workers and delay the others; there is no limit per destination yet.
* GitHub and Shopify sign neither a time nor the event id. A stolen request stays valid; only the id check stops a copy, and the id header can be changed.
* On a late retry or replay the *original* Stripe signature is older than Stripe's 5 minutes. Verify the signature by Hookdrill instead.
* GitHub's "Redeliver" button reuses the id, so Hookdrill answers "duplicate". Use the Hookdrill replay.
* Bodies up to 1 MiB. Events are deleted 30 days after arrival, unless still unfinished. A source without a destination stores events but never forwards them later.
* No limit of connections per address. Slow senders are cut off after 10 seconds; the rest is the job of the [proxy in front](docs/connect.md#let-the-sender-reach-hookdrill).
* No daily limit for the cost of the language model in the triage example. Each ticket costs at most two calls, but nothing limits the number of tickets.
* While Redis is down the REST API rate limit is off, and so is the limit on waiting deliveries: webhooks are accepted as long as Postgres can store them.

**Protection against misuse.** A gateway that sends requests to any URL is a tool for reaching internal networks (SSRF). Hookdrill resolves the host itself,
refuses every address that is not public, and connects to exactly the address it checked; redirects are not followed, and plain
`http` is refused. Exceptions are listed by the operator in `HOOKDRILL_EGRESS_ALLOW`; link-local addresses (cloud metadata) are never allowed.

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
* **One SQL statement per state change**, valid only from the expected state. A worker proves its ownership with a *lease*, so one that was too slow cannot overwrite the result of the worker that took over.
* **Webhooks are written in groups.** What arrives while a write is running goes into the next one: one commit for many webhooks, no waiting when there is no load.
* **A stopped worker loses nothing**: its messages stay unacknowledged and are taken over.

Every technology here has a page that says which problem it solves, what was rejected and what it costs: [29 decisions](docs/adr/README.md).

## Measured

The numbers in this section have a command, a commit and raw output in this repository. (Some explanations in the other pages quote a number that was read while looking for a cause, for example from a profiler. For those there is no stored output.) The machine is shared and was busy with other work, so read the speeds as "at least this".

**A million, compared id by id.** 1,091,705 different webhooks were accepted in 40 minutes. The same 1,091,705 ids are in Postgres, marked as delivered, and at the receiver, which got none of them again after it had accepted it. 5 % of the deliveries failed on purpose.

| | worst of three short runs | the million |
|---|---:|---:|
| accepted per second, while forwarding too | 435 | 454 |
| 95 % answered within | 2,924 ms | 3,312 ms |
| refused with `503`, nothing stored; the sender has to try again | 2,152 (4 %) | 75,410 (6 %) |
| lost | 0 | 0 |

**The goal of 1,000 per second was not reached.** Four API processes, four workers and four CPUs for Postgres, on a shared machine where something was waiting for a CPU 74 % of the time. Only receiving: 742 per second; only forwarding: 675 (worst of three). [All runs and how to repeat them](docs/load-test.md)

**Broken on purpose.** `make drill-all` kills workers and the API, stops Redis, the database, the destination and the bus, and sends ten times the load. Eleven of eleven drills pass, and each compares ids, not totals. [What they do and what they found](docs/drills.md). One of them found that the event bus lost events it had confirmed: [postmortem](docs/postmortem-bus.md).

| | |
|---|---|
| [Load test](docs/load-test.md) | steady load, overload, refusing, recovery; before and after the optimisation (78 → 598 accepted per second) |
| [Kubernetes](docs/kubernetes.md) | Helm chart, scaling 1 → 6 → 1 workers, updates without a lost webhook. **Local clusters only**, never in a cloud |
| [Monitoring](docs/monitoring.md) | two objectives, 14 tested alerts, a [runbook](docs/runbook.md) for each |

## What else is in it

| | |
|---|---|
| **Screen** | live view, history of every delivery, dead letters, connections, receiver check; without mouse, dark and light, on a phone |
| **REST API** | `/docs` and [openapi.json](openapi.json). Keys with the right `read`, `replay` or `admin`, stored as hashes; 10 requests per second per key; cursors; [problem+json](https://www.rfc-editor.org/rfc/rfc9457) errors |
| **AI assistants** | an MCP server: "why did my webhooks fail?" from Claude Code, replay only with a second confirmation. [Guide](docs/ai-examples.md) |
| **Event bus**, optional | every finished delivery as an event on a Kafka topic, with audit log and statistics. [Guide](docs/event-bus.md) |
| **Example with AI** | support tickets arrive as webhooks, a model sorts them, an agent prepares replies, a person approves. With [evals](evals/README.md) that stop a worse prompt in CI. [Guide](docs/ai-examples.md) |

<details><summary>Where things are</summary>

| file | |
|---|---|
| `app/ingest.py` | receives webhooks |
| `app/signatures.py` | the five signature formats |
| `app/batcher.py` | group commit |
| `app/deliveries.py` | the state machine in SQL |
| `app/connect.py` | `make connect` |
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
| `deploy/helm/hookdrill/`, `deploy/k8s/` | the Helm chart, and small databases to try it with |
| `deploy/terraform/gke/` | a small cluster in Google Cloud; checked, never applied |
| `app/migrations/` | database schema |

</details>

## How it was built

I did not type this code. AI coding agents did, over a few days, from written requirements. My part: what the product must do, what stays out, which trade-offs are right (the decisions), and not believing "it works". The rules the agents worked under:

* The measurements come from commands that anybody can run again. Failures are written down as failures.
* Tests have to be able to fail: bugs were put into the code on purpose to see whether the tests catch them.
* Failure drills compare ids and must prove that the failure really hit.
* At the end, two other agents that had seen neither the plan nor the notes looked for errors, and for claims in this README that the code does not keep. [What they found](docs/review.md)

What this does not show: experience with this system under real customers. It shows how I specify, check and operate.

## Work on it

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

## Licence

MIT

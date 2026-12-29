# How to test your own receiver

Webhook receivers usually work on the first day and fail on a bad one: the same event comes twice, 200 come at once, an old one comes after a new one, somebody sends a forged one. Hookdrill can play all of that against **your** application and say what it does wrong.

## 1. Run it

Hookdrill must be running (`make up`), and it must be able to reach your application ([how](connect.md#where-is-your-application)).

```bash
SECRET=whsec_... make check-receiver URL=http://my-app:3000/webhooks KIND=standard
```

`KIND` and `SECRET` say how the requests are signed, so the check also works for an application that gets webhooks directly and has nothing to do with Hookdrill:

| your application checks | KIND | SECRET |
|---|---|---|
| the signature of Hookdrill | `standard` | the secret of the destination (`make connect` shows it) |
| GitHub's own signature | `github` | the secret from the GitHub settings |
| Stripe's own signature | `stripe` | `whsec_…` of the endpoint |

**Use a test database.** The check sends about 340 invented events, and your application will do its work for them.

The same is on the screen (*Receiver check*) and in the API (`POST /v1/simulations`).

## 2. Let it see whether the work was done once

From outside, only your *answer* is visible: `200`. Whether the order was created once or three times is not. That is why the result then says `unverified` and never `passed`, for the single check and for the whole run. To let it look, add a small endpoint to your test build that counts the work per event id:

```
GET /webhook-effects?prefix=<text>
{"effects": {"<event id>": 1, "<another id>": 1}, "latest": {"<object id>": 7}}
```

`effects` is how often the work was done for each id that starts with the prefix. `latest` is optional: the version your application holds now for each `data.object_id`, to find out whether an old event overwrote a newer one. Then:

```bash
SECRET=whsec_... make check-receiver URL=http://my-app:3000/webhooks PROBE=http://my-app:3000/webhook-effects
```

The code for this endpoint, and for everything the check asks for, is in [examples/receiver.py](../examples/receiver.py). `make example` starts it, so you can see a receiver that passes before you test yours.

## 3. Read the result

The first line and the exit code say how the whole run ended. (`make` reports every error as 2. In CI, call the command that `make check-receiver` runs, then you see these numbers.)

| result | exit code | meaning |
|---|---:|---|
| `passed` | 0 | no mistake found, and nothing had to stay open. The three checks that need an application that can break on purpose are skipped without `--control` |
| `failed` | 1 | at least one check found a mistake |
| not started | 2 | wrong URL, unknown host, or a target that is not allowed |
| `unverified` | 3 | no mistake found, but not everything could be checked: no `PROBE`, or the limit for this target was reached. `python -m app.simulator --allow-unverified` turns this into 0 |

If your application does the work after the answer, the check waits up to 10 seconds for it (`--settle` changes that) and until the counts have stopped changing.


| failed | usual reason | repair |
|---|---|---|
| `duplicates`, `impatient`, `broken_upload` | the work is done again for the same event | save the event id in the same transaction as the work; if the id is already there, answer 200 and do nothing |
| `burst`, `mass_replies` | the work happens before the answer, and there are not enough connections | save the event, answer, do the work afterwards |
| `out_of_order` | the last event wins | compare the version or time in the event before you overwrite |
| `bad_signature` | the signature is not checked, or the time in it is not | use the library of the provider, with the **raw** body, not with the parsed and re-encoded JSON |
| `bad_content` | an unexpected field ends in a 500 | check the content; for events you do not know, answer 200 and ignore them |
| `slow_upload` | a few slow senders occupy all threads | set a timeout for reading requests |
| `calls` | large bodies are refused | raise the limit for the body (transcripts can have 200 KB) |

`receiver_500`, `receiver_slow` and `receiver_drops` run only if your application can break on purpose (`--control`), as the test receiver of this repository does. `make simulate` shows all 14.

## Limits, on purpose

This is a test tool, not a way to attack somebody. It sends to this machine and to the hosts you listed in `HOOKDRILL_EGRESS_ALLOW`. A public host must first serve a token that proves that you control it, and then gets at most 20 requests per second and 1,000 in total. [ADR 15](adr/0015-simulator-targets.md)

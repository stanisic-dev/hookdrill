# GitHub webhooks

**Why at all?** GitHub waits at most 10 seconds for an answer and [does not send a failed webhook again by itself](https://docs.github.com/en/webhooks/using-webhooks/handling-failed-webhook-deliveries). If your application is down for a minute during a deploy, those events are gone until somebody presses *Redeliver*. With Hookdrill in between, they wait.

1. Connect your application ([which URL?](connect.md#where-is-your-application)):

   ```bash
   make connect KIND=github URL=http://my-app:3000/webhooks
   ```

   It prints a path, `/webhooks/github`, and a secret.

2. In the repository: *Settings → Webhooks → Add webhook*.

   | field | value |
   |---|---|
   | Payload URL | `https://<address of Hookdrill>/webhooks/github` ([how Hookdrill gets a public address](connect.md#let-the-sender-reach-hookdrill)) |
   | Content type | `application/json` |
   | Secret | the one from step 1 |

3. GitHub sends a `ping` at once. It has to appear on the *Live* page of Hookdrill, and in GitHub under *Recent Deliveries* with the answer `202`.

**Without a public address**, while you develop: the [GitHub CLI forwards webhooks](https://docs.github.com/en/webhooks/testing-and-troubleshooting-webhooks/using-the-github-cli-to-forward-webhooks-for-testing) of a repository to your machine.

```bash
gh extension install cli/gh-webhook
gh webhook forward --repo=<owner>/<repository> --events=push,issues --url=http://localhost:8000/webhooks/github --secret=<secret from step 1>
```

**Without GitHub**: this is exactly what GitHub would send, signed the way GitHub signs.

```bash
BODY='{"action": "opened", "issue": {"number": 1, "title": "It works"}}'
SIG=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$SOURCE_SECRET" | sed 's/.*= //')
curl -s localhost:8000/webhooks/github -H "x-hub-signature-256: sha256=$SIG" -H "x-github-event: issues" \
  -H "x-github-delivery: $(cat /proc/sys/kernel/random/uuid)" -H 'content-type: application/json' -d "$BODY"
```

## Good to know

* Your application still gets `X-GitHub-Event`, `X-GitHub-Delivery` and `X-Hub-Signature-256`, so existing code keeps working.
* After Hookdrill has accepted an event, use *Replay* in Hookdrill, not *Redeliver* in GitHub: that reuses the id, and Hookdrill answers "duplicate".
* If Hookdrill itself was down or refused with `503`, the event is not stored. Then *Redeliver* in GitHub is right.
* GitHub signs neither the time nor the delivery id. Somebody who has recorded a request could send it again with another id. HTTPS prevents the recording.

*Checked with the test vector GitHub publishes and with requests signed as above. Not yet with a real repository.*

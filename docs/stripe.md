# Stripe webhooks

**Why at all?** Stripe does send failed events again, but with its own schedule, and you can neither see your own history of every try nor send all events of last night again after you have repaired a bug. With Hookdrill you can.

## While you develop, with the Stripe CLI

1. Let the [Stripe CLI](https://docs.stripe.com/stripe-cli) forward events of your test account to Hookdrill. It prints a signing secret, `whsec_…`:

   ```bash
   stripe listen --all-snapshot --forward-to localhost:8000/webhooks/stripe
   ```

   If it says `unknown flag: --all-snapshot`, your version of the CLI is an older one: leave the flag out.

2. In another terminal, connect your application with this secret ([which URL?](connect.md#where-is-your-application)):

   ```bash
   SECRET=whsec_... make connect KIND=stripe URL=http://my-app:3000/webhooks
   ```

3. `stripe trigger payment_intent.succeeded`, and watch the *Live* page.

## With real events

1. In Stripe, create a webhook endpoint with the URL `https://<address of Hookdrill>/webhooks/stripe` ([how Hookdrill gets a public address](connect.md#let-the-sender-reach-hookdrill)) and copy its signing secret.
2. `SECRET=whsec_... make connect KIND=stripe URL=…`. If the source exists already, this changes its secret; the old one stays valid, so nothing is refused in between. When the change is done: `PATCH /v1/sources/{id}` with `{"drop_old_secret": true}`.

## Without Stripe

This is what Stripe would send, signed the way Stripe signs:

```bash
BODY='{"id": "evt_test_1", "object": "event", "type": "payment_intent.succeeded", "data": {"object": {"amount": 4200}}}'
TS=$(date +%s); SIG=$(printf '%s.%s' "$TS" "$BODY" | openssl dgst -sha256 -hmac "$SECRET" | sed 's/.*= //')
curl -s localhost:8000/webhooks/stripe -H "stripe-signature: t=$TS,v1=$SIG" -H 'content-type: application/json' -d "$BODY"
```

## Good to know

* **In your application, check the signature by Hookdrill** (`webhook-signature`, [how](connect.md#what-your-application-receives)). Stripe's own signature is passed on too, but Stripe's libraries refuse it when it is older than 5 minutes, and a late retry or a replay is.
* The event id of Stripe (`evt_…`) is what Hookdrill recognises duplicates by.
* Events do not arrive in the order in which they happened, with or without Hookdrill. Use the state in the event or ask Stripe's API; do not count on the order.

*Checked against Stripe's official Python library and with requests signed as above. Not yet with a real Stripe account.*

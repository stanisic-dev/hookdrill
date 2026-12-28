# 9. Refuse early instead of answering slowly

**Problem.** In the first load test, too many requests waited 10-30 s and then failed with 500 and 502. The senders had given up long before.

**Choice.** Two limits, both answered with `503` + `Retry-After` and nothing stored: at most 256 webhooks at once per API process (64 before the group commit, ADR 12), and at most 10,000 waiting deliveries. A webhook that has waited 2 s for its turn to be stored is refused as well. The load test counts these refusals apart from errors.

**Rejected.** *A longer queue in front of the API*: hides the problem and turns it into timeouts. *Scaling automatically*: helps, but takes minutes and has an end too.

**Cost.** The refused webhook depends on the sender trying again. Stripe and Shopify do, GitHub does not. The limits are fixed numbers and have to fit the machine. While Redis is down the number of waiting deliveries is unknown, and only the first limit works.

**When I would choose otherwise.** If most senders do not retry: store first (accept everything Postgres can take) and limit only the forwarding.

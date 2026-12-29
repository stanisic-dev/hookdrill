# 4. Retry almost everything, with random growing pauses; the DLQ is a status

**Problem.** Applications fail for seconds (deploy) or hours (broken release). A thousand waiting webhooks must not hit the application at the same moment when it returns.

**Choice.** The pause before try *n+1* is a random time between 0 and `5 s * 2^(n-1)`, at most 1 hour ("full jitter"); `Retry-After` from the receiver is respected up to that limit. 12 tries by default.
All answers except 2xx are retried, 4xx too, because a wrong path or an expired token is usually fixed by the next deploy; `410` stops at once. After the last try the delivery is `dead`: a status in Postgres,
which the API lists and replays. The due time is in Postgres, so a duplicate message cannot start a retry early.

**Rejected.** *Fixed pauses*: everything returns at the same time. *A separate DLQ store*: a second truth. (There is a Redis stream `hookdrill:dlq`, only as a notification.) *Giving up on 4xx*: most systems do; for webhooks the lost event is worse than some useless requests.

**Cost.** The pause can be close to 0. Useless requests to a receiver that will never accept the event.

**When I would choose otherwise.** Many destinations with very different behaviour: a circuit breaker per destination.

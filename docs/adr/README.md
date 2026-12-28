# Architecture decisions

One page per decision: the problem, what was chosen, what was rejected, what it costs, and when another choice would be better.

* [0001](0001-postgres-is-the-truth.md) Postgres is the truth, Redis only carries ids
* [0002](0002-redis-streams.md) Redis Streams with a consumer group; a sorted set for delayed retries
* [0003](0003-at-least-once.md) At-least-once delivery with a stable id, not "exactly once"
* [0004](0004-retries.md) Retry almost everything, with random growing pauses; the DLQ is a status
* [0005](0005-signatures.md) Own code for incoming signatures, Standard Webhooks for outgoing ones
* [0006](0006-ssrf.md) SSRF protection at the connection, not at the URL
* [0007](0007-secrets.md) API keys are hashed, webhook secrets are encrypted
* [0008](0008-rest-api.md) REST with OpenAPI, cursors, problem+json, and a rate limit that fails open
* [0009](0009-load-shedding.md) Refuse early instead of answering slowly
* [0010](0010-python-asyncio.md) Python with asyncio and plain SQL
* [0011](0011-triage-example.md) The AI step is an example behind the gateway

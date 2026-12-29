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
* [0012](0012-group-commit.md) Store webhooks in groups, one commit for many
* [0013](0013-pgbouncer.md) PgBouncer is supported, but not part of the default setup
* [0014](0014-aiohttp.md) aiohttp for outgoing requests
* [0015](0015-simulator-targets.md) The simulator may only test what you control
* [0016](0016-live-channel.md) The live view uses a WebSocket, fed by a Redis stream
* [0017](0017-screen.md) A small React screen, served by the API, with the key in the tab
* [0018](0018-slo-and-alerts.md) Two promises, and alerts on how fast they are being broken
* [0019](0019-practice-faults.md) Practice faults have buttons, but only for the test receiver
* [0020](0020-event-bus.md) Finished deliveries go to a Kafka topic; the work itself stays in Redis
* [0021](0021-outbox.md) Events reach the bus through an outbox table
* [0022](0022-kubernetes.md) A Helm chart for Kubernetes; Docker Compose stays the default
* [0023](0023-scaling.md) Workers scale by what is waiting, and the database sets the limit
* [0024](0024-terraform.md) Terraform for a small GKE cluster, checked but never applied
* [0025](0025-evals.md) AI is tested with recorded answers, and CI grades them
* [0026](0026-retrieval.md) Articles are found by meaning, with pgvector in Postgres
* [0027](0027-answer-cache.md) Only the exact same question is answered from the cache
* [0028](0028-langgraph.md) The agent is a LangGraph graph, because a person has to approve in the middle
* [0029](0029-mcp.md) An MCP server for looking at failures and replaying them

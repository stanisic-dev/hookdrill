# 8. REST with OpenAPI, cursors, problem+json, and a rate limit that fails open

**Problem.** People and scripts must be able to find and resend webhooks, on tables that grow all the time.

**Choice.** REST under `/v1`; the OpenAPI file is generated from the code and CI checks that it is up to date. Lists use a cursor (time + id of the last row). Errors follow RFC 9457 with a fixed `code`. The rate limit is a token bucket in Redis (Lua, so all API replicas share one count).
If Redis is down, requests are allowed: during an outage, looking at the deliveries is more important than an exact limit.

**Rejected.** *`OFFSET`*: gets slower with every page, and new rows shift the pages so that entries repeat. *GraphQL*: one kind of client, simple data. *Limit in the memory of each process*: the real limit would depend on the number of replicas.

**Cost.** No jump to "page 7" and no total count.

**When I would choose otherwise.** Fail closed, if the limit protected something expensive or a login.

# 14. aiohttp for outgoing requests

**Problem.** After the group commit, the profiler showed that a worker spent about 70 % of its Python time inside `httpcore`, the library under `httpx`.

**Choice.** `aiohttp`, only in `app/egress.py`. Its two hooks are enough for the SSRF rules (ADR 6): our own name resolver, and a function that is called with the final address before the socket is opened.

**Rejected.** *Staying with `httpcore`*: simpler, but it was the most expensive part of a delivery. *A process in Go for sending*: much faster, a second language and a second place for the state machine.

**Cost.** One more large dependency. The SSRF tests had to be repeated against the new library, because every client has its own ways around a check: a URL with a literal address, for example, never reaches the resolver.

**When I would choose otherwise.** With few deliveries per second the difference does not matter.

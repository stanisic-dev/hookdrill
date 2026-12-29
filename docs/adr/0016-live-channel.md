# 16. The live view uses a WebSocket, fed by a Redis stream

**Problem.** The screen should show each step of each delivery within a second. Workers do the work, but browsers are connected to an API process, and there can be several of those. Connections break all the time: a laptop sleeps, an API is replaced.

**Choice.** API and workers publish their changes to Redis at most ten times per second, in groups. One Lua call appends to a short stream (the last 2,000 messages) *and* publishes. Every API process listens once and passes the messages on to its browsers over a WebSocket.

* *Reconnect.* A browser says which message it saw last and gets what it missed from the stream, from any API process. If that message is no longer there, it is told so (`gap`) and reads the state through the REST API.
* *Heartbeat.* The server sends the current numbers every second. Six silent seconds mean the connection is dead, even if the browser still calls it open.
* *Slow browser.* Each connection has a queue of 100 messages. When it is full, it is emptied and the browser is told `gap`. Memory is fixed, and one slow browser never slows down the others.
* *Login.* The API key is the first message, not part of the URL, because URLs end up in logs. The key is checked again every 30 seconds, so a deleted key ends the connection.

The live view is a convenience. Postgres stays the truth, messages may be lost, and a failed publish never delays a delivery.

**Rejected.** *Polling every second*: simplest, and good enough for one user. Each open tab would then cost several database queries per second. *Server-Sent Events*: the closest alternative. The browser reconnects by itself and even sends the last id. But `EventSource` cannot send an `Authorization` header, so the key would go into the URL or a cookie, and it hides a dead connection from us. With `fetch` and a stream both can be solved, and then most of the code is the same as here. *Only Redis pub/sub*: it forgets at once, so every reconnect would have a hole. *Postgres `LISTEN/NOTIFY`*: every notification takes a global lock at commit, which is exactly the path we made fast.

**Cost.** About 550 lines (both ends) plus tests, one more thing a load balancer must be set up for, and some CPU. Before and after this phase, at 200 webhooks per second, three rounds each: the medians of Postgres, Redis, API and workers add up to 13.6 and 14.8 ms of CPU per webhook, about 9 % more ([raw output](../../loadtest/live-cost.txt)). The p95 of the answer went from 506 to 860 ms, but single rounds were between 380 and 1,231 ms on a busy shared machine, so I cannot say how much of that is real. No browser was connected; what each open screen adds is not measured. `HOOKDRILL_LIVE=false` turns publishing off.

**When I would choose otherwise.** For a screen that a few people look at, polling every 2 to 5 seconds. For one-way messages with cookie login, Server-Sent Events.

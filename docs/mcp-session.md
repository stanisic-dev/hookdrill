# A real session: Claude Code finds out why a webhook failed

29 December 2026, Claude Code 2.1.358 with Claude Haiku 5.5, against `make support` on a test server. One session, not a measurement of how often it goes well. The receiver was told to answer 410, so that a delivery ends as "dead". Tool calls and results are shortened, ids too.

```
YOU     Some of my webhooks do not arrive. Find out why with the hookdrill tools. If sending again could help,
        prepare it, but ask me before anything is sent.
CALL    list_failed_deliveries {"limit": 100}
        -> groups: [{"destination": "demo-receiver", "error": "HTTP 410", "count": 1}]
CALL    list_failed_deliveries {"status": "retrying", "limit": 100}
        -> groups: []
CALL    get_delivery {"delivery_id": "6d44c7cf-…"}
        -> status dead, one try, HTTP 410
CLAUDE  The receiver answered HTTP 410 (Gone). Its body says {"error": "failing on purpose"}. […]
        Would sending again help? No. The receiver is still returning 410 on purpose, so a replay would
        fail the same way.

YOU     I repaired the receiver. Prepare sending it again and tell me what would happen.
CALL    replay_delivery {"delivery_id": "6d44c7cf-…"}
        -> "sent": false, "confirm": "1798532440-63ae…"
CLAUDE  Nothing has been sent yet. […] Should I send it now?
        (the API at this moment: status dead, round 1, 1 try)

YOU     Yes, send it.
CALL    replay_delivery {"delivery_id": "6d44c7cf-…", "confirm": "1798532440-63ae…"}
        -> "sent": true
CALL    get_delivery {"delivery_id": "6d44c7cf-…"}
        -> status delivered, round 2, HTTP 200
```

The same with a key that has only the right `read`, and a user who agrees in advance:

```
CALL    replay_delivery {"delivery_id": "6d44c7cf-…", "confirm": "1798532471-187b…"}
        -> 403 forbidden: this API key does not have the 'replay' scope
```

With an invalid key Claude Code does not even get the list of tools: `HTTP 401 missing, unknown or revoked API key`.

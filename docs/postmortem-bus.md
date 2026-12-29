# Postmortem: the event bus lost an event it had confirmed

**Date:** 29 December 2026, on a test machine. **Found by:** the drill `bus_down`, before anybody used the bus. **Status:** repaired, with a test.
No user was affected, because there are none. This page exists because the same mistake in production would have been silent.

## What happened

Every finished delivery becomes an event for other systems (audit log, statistics). The drill stops the bus for 20 seconds while webhooks keep coming, starts it again, and compares the ids in Postgres with the ids both consumers have seen.

| time | |
|---|---|
| 05:34 | The bus is finished and committed. `bus_down` passes, 13 of 13 checks. |
| about 06:30 | A full run of all drills. The same drill fails: **one event had reached neither consumer.** |
| until 06:58 | The cause is proven, and the settings are repaired (`38e480a`). |
| 07:06 | A crash test of its own is in the repository (`f657f73`). `bus_down` passes three times in a row. |
| 07:24 | One more drill that depended on luck is repaired (`b39310e`); then all eleven drills pass in a fresh clone. |

## Impact

One finished delivery was missing in the audit log and in the statistics. The webhook itself had been delivered; the work queue does not use the bus. Nothing reported the loss: no error, no alert, all containers healthy.

## Why

The path of an event: Postgres table `outbox` → relay → bus confirms → **relay deletes the row** → consumers read.

1. The relay deletes a row when the bus has confirmed it. That is right only if "confirmed" means "will still be there after a crash".
2. We started Redpanda with `--mode=dev-container`, as its examples for development do. This mode confirms events that are only in memory.
3. The drill kills the bus. Events that were confirmed but not yet on disk were gone, and the relay had already deleted the only other copy.

## How it was proven

The first guess would have been a bug in our consumers. Both had skipped the same event, though, and they do not know of each other. That pointed to the bus. [bus_crash.py](../drills/bus_crash.py) leaves our code out: it writes, kills the bus in the middle, starts it again, and counts what is missing of what was confirmed ([output](../drills/example-output-bus-crash.txt)).

| settings | confirmed | lost |
|---|---:|---:|
| development mode | 36,700 | **840** |
| the same, but writing to disk before confirming | 8,740 | 0 |

The safe setting is slower: in the same number of rounds, about a quarter of the events were written. For this bus that does not matter.

## What we changed

* `--unsafe-bypass-fsync=false` and `write_caching_default=false` in the Compose file and in the Kubernetes example, with a comment that says why.
* The crash test is in the repository. It needs no Hookdrill, so it also works for another bus.
* [ADR 21](adr/0021-outbox.md) says that an outbox is only as good as the confirmation it waits for, and what to check on a bus that somebody else runs.

## What went well, and what was luck

* The drill compares **ids**. The totals would have been one apart, easy to explain away with "still on its way".
* **Luck:** the first run passed. If we had stopped there, the bug would still be in. Since then, a drill that involves a crash runs several times before we believe it.
* **Not done:** a bus with one node and one copy still loses everything if its disk dies. Three nodes would be the answer; a laptop is not the place for it.

# Runbook

What to do when an alert fires. Rules: [deploy/prometheus/rules.yml](../deploy/prometheus/rules.yml). Every alert has a section here; a test fails if one is missing.

`page` means: now, people are affected. `ticket` means: today, before it becomes a page.

**Start with three questions, always in this order.**

1. **Are webhooks being accepted?** Grafana, first panel. If not, webhooks get lost as soon as the senders stop repeating them (GitHub does not repeat at all). This comes before everything else.
2. **Is anything being delivered?** If webhooks are accepted but not delivered, nothing is lost. They wait in Postgres, and you have time to think.
3. **What changed?** A deployment, a setting, a new destination. If the alert started right after a change, undo the change first and look for the reason later.

Useful commands (in the folder with `docker-compose.yml`):

```sh
docker compose ps -a                                   # what runs, what has stopped
docker compose logs --since 15m api worker | grep -v '"level": "debug"' | tail -50
curl -s localhost:8000/readyz                          # Postgres and Redis, as the API sees them
docker compose exec postgres psql -U hookdrill -c "SELECT status, count(*), min(created_at) FROM deliveries WHERE status <> 'delivered' GROUP BY 1"
docker compose exec redis redis-cli XINFO GROUPS hookdrill:work
```

Do not delete the Redis data or rows in `deliveries` to "clean up". Everything in Redis can be rebuilt from Postgres, but a row deleted in Postgres is a lost webhook.

## HookdrillRefusesWebhooksFast

**Means:** so many webhooks get a 5xx that the budget for the month will not last days. **Senders notice this.**

Look at *Backpressure + rejects* in Grafana. The outcome says which problem it is:

| outcome | what happened | what to do |
|---|---|---|
| `overloaded` | Postgres is slow, full or gone, or there are more requests at once than `HOOKDRILL_MAX_INFLIGHT` | `curl localhost:8000/readyz`. "not ready": look at the Postgres log; if the disk is full, make room, but delete nothing in `deliveries`. "ready": is the ingest time (panel *Latency*) rising? Then Postgres is the limit: look for other heavy work on it. If not, add an API replica |
| `error` | a bug: something nobody expected | the API log has the full error. Undo the last deployment |
| `backpressure` | more than `HOOKDRILL_MAX_BACKLOG` deliveries are waiting | The cause is on the delivery side: go to [HookdrillQueueGrows](#hookdrillqueuegrows). Raising the limit buys time and solves nothing |

**It is over when** the 5-minute line of the burn rate is below 1. Then ask the senders that do not repeat (GitHub) to send again; GitHub has a *Redeliver* button.

## HookdrillRefusesWebhooksSlow

**Means:** a small share fails, for days. Often short peaks at the same hour. Find the times in *Backpressure + rejects* over 7 days and compare them with backups, reports and other cron jobs on the database.

## HookdrillDeliversLateFast

**Means:** webhooks are accepted, but the first try starts more than 5 seconds later. Nothing is lost.

1. *Queue depth*: is `lag` high? Then there is more work than the workers can take: [HookdrillQueueGrows](#hookdrillqueuegrows).
2. `lag` is low, but `pending` is high: workers hold deliveries and wait for slow destinations. All `HOOKDRILL_WORKER_CONCURRENCY` places are taken. Lower the time limit of the slow destination, or add workers.
3. Was Redis away? Deliveries stored meanwhile are found again by the reconciler after `HOOKDRILL_REQUEUE_AFTER_S`. That passes by itself.

This number is measured when a try starts. If no try starts at all, it stays silent and [HookdrillNoWorkers](#hookdrillnoworkers), [HookdrillRedisDown](#hookdrillredisdown) or [HookdrillQueueStuck](#hookdrillqueuestuck) speak instead.

## HookdrillDeliversLateSlow

**Means:** a few percent are late, for days. Usually peaks. Look at *Queue depth* over 7 days: if `lag` rises every day at the same time, one more worker for that time is enough.

## HookdrillApiDown

**Means:** Prometheus reaches no API process. **Webhooks are being lost right now** if the senders do not repeat them.

1. `docker compose ps -a api`. Stopped? `docker compose logs --tail 50 api` says why, `docker compose up -d api` starts it.
2. It stops again at once: the last log line names the setting or the database problem. Undo the last change.
3. It runs, but Prometheus does not reach it: open `http://localhost:8000/healthz` yourself. If that works, the problem is in the monitoring and not in Hookdrill.

## HookdrillNoWorkers

**Means:** nothing is delivered. Webhooks are still accepted and wait in Postgres.

1. `docker compose ps -a worker`, `docker compose logs --tail 50 worker`.
2. `docker compose up -d worker`.
3. Afterwards the queue is worked off by itself. Deliveries that a dead worker held are taken over when their lease ends (`HOOKDRILL_LEASE_S`, 45 s). Do not replay anything by hand.

If it lasts longer, watch the number of waiting deliveries: at `HOOKDRILL_MAX_BACKLOG` new webhooks are refused.

## HookdrillRedisDown

**Means:** neither API nor workers reach Redis, so nothing is delivered. Webhooks are still accepted, because Postgres is enough for that. The live view on the screen stands still, too.

1. `docker compose ps -a redis`, `docker compose logs --tail 50 redis`. Out of memory? Disk full?
2. `docker compose up -d redis`.
3. Redis came back empty? That is fine. Workers create the stream again and the reconciler puts everything unfinished back into it from Postgres. `hookdrill_reconciled_total` rises while it does.

## HookdrillQueueStuck

**Means:** work is waiting, workers are running and reach Redis, but in five minutes not one try has ended.

1. Worker log: `delivery.crash` lines name the reason, most often Postgres.
2. Postgres: does somebody hold a lock? `SELECT pid, state, wait_event_type, left(query, 80) FROM pg_stat_activity WHERE state <> 'idle'`
3. No reason found: `docker compose restart worker`. This is safe. What was in progress is sent again and carries the same event id.

## HookdrillQueueGrows

**Means:** more comes in than goes out, for at least 10 minutes.

1. More webhooks than usual? *Throughput*, line `accepted`. If one source sends an unusual amount, talk to it.
2. Fewer deliveries than usual? If `pending` equals workers x `HOOKDRILL_WORKER_CONCURRENCY`, all places wait for destinations. One slow destination can take them all. Find it: `SELECT d.name, count(*), avg(a.duration_ms)::int FROM delivery_attempts a JOIN deliveries x ON x.id = a.delivery_id JOIN destinations d ON d.id = x.destination_id WHERE a.started_at > now() - interval '10 min' GROUP BY 1 ORDER BY 3 DESC`. Lower its time limit.
3. Otherwise add workers: `docker compose up -d --scale worker=4 --no-recreate`.

## HookdrillDeadLetters

**Means:** Hookdrill has given up on more than five deliveries in 15 minutes. They are kept, but nobody tries them any more.

1. Screen, *Dead letters*. Open one: the last try shows the status and the answer of the receiver.
2. `410` or many `4xx`: the receiver does not want them. Was its address or its secret changed?
3. Tries used up: the receiver was away for longer than all pauses together.
4. Repair the receiver, **then** press *Replay*. The event id stays the same, so a receiver that checks it does no work twice.

## HookdrillDestinationsFail

**Means:** more than half of all tries fail. Hookdrill is working as intended and keeps trying; somebody's application is broken.

1. Screen, *Deliveries*, state *Will retry*: is it one destination or all of them?
2. **One:** tell its owner. Nothing to do in Hookdrill; the deliveries arrive when it is back.
3. **All:** the problem is on our side. DNS or the network of the worker container: `docker compose exec worker python -c "import urllib.request as u; print(u.urlopen('https://example.com').status)"`

## HookdrillBusBehind

**Means:** finished deliveries have been waiting for the event bus for more than five minutes. Webhooks are received and delivered as always. Audit log and analytics stand still. Nothing is lost: the events wait in the Postgres table `outbox`.

1. `docker compose ps -a redpanda relay`, then `docker compose logs --tail 50 relay`. `relay.failed` names the reason.
2. Bus gone: `docker compose up -d redpanda`. The relay notices it by itself within 10 seconds and sends everything that waited.
3. It will take hours? Watch the size: `SELECT count(*), pg_size_pretty(pg_total_relation_size('outbox')) FROM outbox`. About 1 KB per delivery. Never delete rows here, they are the only copy.

## HookdrillConsumerStopped

**Means:** the relay sends events, but `audit` or `analytics` reads none.

1. `docker compose ps -a audit analytics`, then the log of the one that is not running.
2. `consumer.postgres` in the log: it cannot write and tries the same events again until it can. Repair Postgres.
3. Start it: `docker compose up -d audit analytics`. It continues where it stopped. The topic keeps events for `HOOKDRILL_BUS_RETENTION_DAYS`; **a consumer that is away for longer misses events**.
4. Where is it? `docker compose exec redpanda rpk group describe hookdrill.deliveries.v1.audit`, column LAG.
5. The sums are wrong because of a bug? Repair it, stop the consumer, `docker compose run --rm analytics hookdrill-consumer analytics replay --rebuild`, start it again. This can only bring back what the topic still has.

## HookdrillWorkersCrash

**Means:** one worker starts again and again. An update restarts each of them once and does not trigger this.

1. `docker compose logs --since 30m worker | tail -50`: the lines right before each start.
2. Nothing in the log and exit code 137 in `docker compose ps -a`: killed because of memory. Lower `HOOKDRILL_WORKER_CONCURRENCY`.
3. Did somebody press *A worker crashes* on the Live page? That kills one worker on purpose. `HOOKDRILL_LAB=false` turns it off.

## Kubernetes: Postgres says "too many clients already"

**What it means.** All pods together have opened every connection Postgres allows. The API cannot store webhooks and refuses them (503), and workers stand still. Usually somebody raised the maximum of workers or the pool size, and the first busy hour showed it.

**What to do.** Do not start with `helm upgrade`: its migration job needs a connection too, waits, and fails. This happened in our [drill](../drills/k8s.py). Take workers away first:

```bash
kubectl -n hookdrill annotate scaledobject hookdrill-worker autoscaling.keda.sh/paused-replicas=2 --overwrite   # with autoscaling
kubectl -n hookdrill scale deploy hookdrill-worker --replicas=2                                                 # without
kubectl -n hookdrill exec <postgres pod> -- psql -U hookdrill -c "SELECT count(*) FROM pg_stat_activity"        # has to fall
```

Then correct the values, `helm upgrade`, and remove the pause (`paused-replicas-`). `database.maxConnections` must be the real limit of your Postgres; with a wrong number the check of the chart is worth nothing.

## Afterwards: how many were late?

Do not take this number from Grafana. After a restart, Prometheus misses what a worker did before it was read for the first time. Postgres has every try:

```
docker compose exec postgres psql -U hookdrill -c "
  SELECT count(*) AS first_tries, count(*) FILTER (WHERE a.started_at - d.created_at > interval '5 s') AS late,
         max(a.started_at - d.created_at) AS longest
  FROM delivery_attempts a JOIN deliveries d ON d.id = a.delivery_id
  WHERE a.round = 1 AND a.attempt = 1 AND d.created_at > now() - interval '1 hour'"
```

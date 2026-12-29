# Hookdrill on Kubernetes

There is a [Helm chart](../deploy/helm/hookdrill). **It has run in local clusters only** (k3d and kind, one node), never in a cloud and never in production. To try it you need Docker and about 4 GB of memory:

```bash
./scripts/tools.sh && export PATH="$PWD/.tools:$PATH"   # helm, kubectl, k3d, kind, kubeconform; checksums are verified
make k8s-up        # a cluster with Postgres, Redis, Redpanda, KEDA and Hookdrill; listens on 127.0.0.1 only
make k8s-drills    # break it; one of them: python3 drills/k8s.py spike
make k8s-down
```

In your own cluster, bring your own Postgres and Redis and create a Secret; [values.yaml](../deploy/helm/hookdrill/values.yaml) explains every setting.

```
PASS  smoke                 12 checks     40 s
PASS  spike                 14 checks    129 s
PASS  rolling_update        15 checks    168 s
PASS  bad_update            14 checks    124 s
PASS  pod_killed            13 checks     62 s
PASS  node_drain            13 checks     58 s
PASS  too_many_connections  13 checks    377 s
```

(2026-12-29, k3d with Kubernetes 1.35, on a busy shared machine, commit `fe7ab7e`. The full text is in [drills/example-output-k8s.txt](../drills/example-output-k8s.txt).) As above, every drill compares ids. What they showed:

* **spike**: 3,000 webhooks, 80 per second, while one worker manages 20. The workers went from 1 to 6, the queue emptied, and they went back to 1.
* **rolling_update**: every pod was replaced under load. Of 5,803 webhooks none was lost; two senders saw a broken connection and sent again.
* **too_many_connections**: with 20 workers and a Postgres that allows 60 connections, everything looked healthy until the first wave. Then 2,160 of 4,800 webhooks were refused (and accepted later). The chart refuses such a setting; the drill has to lie to it.

Three things did not work the first time, and only the drills noticed: the autoscaler could not find Redis and did nothing while everything looked green; the test sender reused connections that had been closed; and when all connections were taken, `helm upgrade` could not repair it, because its migration job needs one too. The first is now checked by the chart, the last is in the [runbook](runbook.md).

There are also Terraform files for a small GKE Autopilot cluster. They pass `terraform validate` and **were never applied**; what a trial would cost is in [COST.md](../deploy/terraform/gke/COST.md).

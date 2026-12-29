# 22. A Helm chart for Kubernetes; Docker Compose stays the default

**Problem.** Compose runs on one machine. If that machine is gone, so is Hookdrill, and nobody adds workers at night. People who have a cluster want to use it.

**Choice.** A small [chart](../../deploy/helm/hookdrill): API, worker, relay and one Deployment per bus consumer. It has been run in local clusters (k3d and kind) only, never in production.

* *Postgres, Redis and the bus are not in the chart.* `helm uninstall` should not be able to delete data. [local.yaml](../../deploy/k8s/local.yaml) has small ones for trying it out.
* *Secrets are not values.* You create one Secret, the chart only knows its name. Values end up in Git and in `helm get values`.
* *Migrations are a Job before the update.* If it fails, nothing else changes. Old and new version run side by side for a moment, so a migration may only add things; removing a column takes two releases.
* *"Alive" and "ready" are different questions.* Alive: does the process still react? If not, restart it. Ready: may it get requests? "Alive" never asks Postgres. Otherwise a slow database restarts every pod at once, and makes it slower.
* *Stopping takes time on purpose.* An API pod waits 5 seconds before it ends, because the rest of the cluster learns a little later that it is going. A worker takes nothing new and finishes what it has, for at most one lease.
* *Updates add before they remove* (`maxUnavailable: 0`), and a PodDisruptionBudget lets maintenance take only one API pod at a time.
* *Memory has a limit, CPU only a request.* Too much memory on one pod hurts its neighbours. Unused CPU helps nobody.

**Rejected.** *Plain YAML files*: fine for one cluster, but every user would edit them by hand. *Kustomize*: no way to calculate, and the check on database connections ([0023](0023-scaling.md)) needs that. *An operator*: a program of its own for something that has no special steps. *Kubernetes only*: most people who try Hookdrill have one machine.

**Cost.** Templates are hard to read, and there is a second way of running everything to keep working. CI installs the chart in a real cluster for every change.

**When I would choose otherwise.** One machine and no need for a second: Compose, as in the README. No cluster and no wish to run one: a managed container service such as Cloud Run; the worker needs one that also runs without requests.

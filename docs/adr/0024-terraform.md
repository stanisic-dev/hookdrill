# 24. Terraform for a small GKE cluster, checked but never applied

**Problem.** "It runs in Kubernetes" still leaves the question where the cluster comes from. Clicking it together in a web console cannot be repeated, reviewed or deleted completely.

**Choice.** [deploy/terraform/gke](../../deploy/terraform/gke) describes a network, a GKE Autopilot cluster and a place for images. **It has only been formatted and validated. It was never applied**, so no claim that it works in Google Cloud is made here. `validate` finds wrong names and types, not missing permissions, quotas or prices. What a short trial would cost is in [COST.md](../../deploy/terraform/gke/COST.md).

Autopilot, because Google then runs the machines and one pays for what the pods ask for, not for machines that are half empty.

**Rejected.** *GKE Standard*: cheaper when machines are well used, but somebody has to choose, update and fill them. *AWS EKS*: equally possible, more parts to write (roles, node groups, add-ons). *Pulumi, CDK*: real programming languages, useful for large setups; for ten resources a plain description is easier to review. *Managed Postgres and Redis in the same files*: needed for real use, but they are the largest cost, and nothing here has been measured with them.

**Cost.** Terraform remembers what it has created in a state file. That file can contain secrets and must not get lost or into Git; for more than one person it belongs in a storage bucket with locking.

**When I would choose otherwise.** For a single try, `gcloud container clusters create-auto` is one line. For a team that already has a platform: whatever they use.

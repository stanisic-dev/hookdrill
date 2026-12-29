# What a short trial in Google Cloud would cost

**Nothing here has been run.** No account, no cluster, no invoice. These are list prices multiplied by what the pods request. Prices are in US dollars without tax, read on 2026-12-29 for Iowa (`us-central1`); other regions differ. [cost.py](cost.py) does the calculation.

| | Price per hour | Source |
|---|---:|---|
| Cluster, any size | 0.10 | [GKE](https://cloud.google.com/kubernetes-engine/pricing) |
| Autopilot, 1 vCPU | 0.0445 | same page |
| Autopilot, 1 GiB of memory | 0.0049225 | same page |
| Load balancer, first 5 rules together | 0.025 | [Load balancing](https://cloud.google.com/load-balancing/pricing) |
| Cloud NAT, per machine / per address | 0.0014 / 0.005 | [NAT](https://cloud.google.com/nat/pricing) |
| Disk, 1 GiB | 0.000136986 | [Disks](https://cloud.google.com/compute/disks-image-pricing) |

| | For one hour | For 4 hours | For a month |
|---|---:|---:|---:|
| **Try it:** everything in the cluster, 6 workers (3 vCPU, 6 GiB) | 0.30 | **1.19** | 217 |
| **Leave it on:** chart defaults (1.75 vCPU, 2.5 GiB), *without* Postgres, Redis and bus | 0.23 | 0.90 | 164 |

Not included: traffic (0.045 per GiB through NAT, 0.008 through the load balancer, plus traffic to the internet), the stored image (the first 0.5 GiB per month is free), logs, and a managed Postgres, which would be the largest item of a real installation. The number of machines is a guess (3); Autopilot decides it.

Google gives 74.40 per month towards the cluster fee, which pays for one Autopilot cluster. A new customer also gets 300 for 90 days and is [not billed](https://docs.cloud.google.com/free/docs/free-cloud-features) unless they upgrade the account. So a trial should cost nothing with a new account, and about 1 to 2 dollars with an existing one.

## Proposal: one trial, at most 4 hours

1. A new project only for this. Deleting it at the end removes everything, even what Terraform does not know about.
2. A budget of 10 dollars with an e-mail at 50 %. A budget only warns, it does **not** switch anything off.
3. `terraform apply`, push the image, install the chart with the parts from `deploy/k8s/local.yaml`, run the drills from `drills/k8s.py`.
4. `terraform destroy`, then delete the project, and look at the bill two days later.

What it would show that a cluster on one machine cannot: real nodes that come and go, a real load balancer, and how long a new worker takes when a machine has to be started first. What it would not show: high availability of the data, because Postgres would still be a single pod.

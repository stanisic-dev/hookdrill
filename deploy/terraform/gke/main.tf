resource "google_project_service" "needed" {
  for_each           = toset(["container.googleapis.com", "artifactregistry.googleapis.com", "compute.googleapis.com"])
  service            = each.value
  disable_on_destroy = false # something else in the project may use it
}

# A network of its own. The "default" network of a new project is open between everything in it.
resource "google_compute_network" "this" {
  name                    = var.name
  auto_create_subnetworks = false
  depends_on              = [google_project_service.needed]
}

resource "google_compute_subnetwork" "this" {
  name                     = var.name
  network                  = google_compute_network.this.id
  region                   = var.region
  ip_cidr_range            = "10.10.0.0/22"
  private_ip_google_access = true # reach Google services (images) without a public address

  secondary_ip_range {
    range_name    = "pods"
    ip_cidr_range = "10.20.0.0/17"
  }
  secondary_ip_range {
    range_name    = "services"
    ip_cidr_range = "10.30.0.0/22"
  }
}

# The machines have no public address, so they need a way out: webhooks are delivered to servers on the internet.
resource "google_compute_router" "this" {
  name    = var.name
  network = google_compute_network.this.id
  region  = var.region
}

resource "google_compute_router_nat" "this" {
  name                               = var.name
  router                             = google_compute_router.this.name
  region                             = var.region
  nat_ip_allocate_option             = "AUTO_ONLY"
  source_subnetwork_ip_ranges_to_nat = "ALL_SUBNETWORKS_ALL_IP_RANGES"
}

resource "google_container_cluster" "this" {
  name             = var.name
  location         = var.region
  enable_autopilot = true # Google runs the machines; we pay for what the pods request
  network          = google_compute_network.this.id
  subnetwork       = google_compute_subnetwork.this.id

  ip_allocation_policy {
    cluster_secondary_range_name  = "pods"
    services_secondary_range_name = "services"
  }

  private_cluster_config {
    enable_private_nodes    = true
    enable_private_endpoint = false # reachable from outside, but only from admin_cidrs
  }

  master_authorized_networks_config {
    dynamic "cidr_blocks" {
      for_each = var.admin_cidrs
      content { cidr_block = cidr_blocks.value }
    }
  }

  release_channel { channel = "REGULAR" }
  deletion_protection = var.deletion_protection
}

resource "google_artifact_registry_repository" "images" {
  repository_id = var.name
  location      = var.region
  format        = "DOCKER"

  cleanup_policies {
    id     = "old"
    action = "DELETE"
    condition { older_than = "2592000s" } # 30 days
  }
  cleanup_policies {
    id     = "keep-latest"
    action = "KEEP"
    most_recent_versions { keep_count = 5 }
  }
  depends_on = [google_project_service.needed]
}

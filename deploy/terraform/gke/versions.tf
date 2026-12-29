terraform {
  required_version = ">= 1.9"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 7.0"
    }
  }
  # The state stays on this machine. For more than one person: a bucket, which also prevents two runs at once.
  # backend "gcs" { bucket = "...", prefix = "hookdrill" }
}

provider "google" {
  project = var.project_id
  region  = var.region
}

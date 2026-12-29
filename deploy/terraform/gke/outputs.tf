output "kubectl" {
  description = "Run this to get access to the cluster."
  value       = "gcloud container clusters get-credentials ${google_container_cluster.this.name} --region ${var.region} --project ${var.project_id}"
}

output "image_repository" {
  description = "Push the image here and give this to the chart: --set image.repository=.../hookdrill"
  value       = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.images.repository_id}"
}

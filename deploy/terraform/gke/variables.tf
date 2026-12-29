variable "project_id" {
  description = "Google Cloud project. Use one of its own: deleting the project then deletes everything that costs money."
  type        = string
}

variable "region" {
  description = "Prices differ between regions, see COST.md."
  type        = string
  default     = "us-central1"
}

variable "name" {
  description = "Name of the cluster, the network and the image repository."
  type        = string
  default     = "hookdrill"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,20}[a-z0-9]$", var.name))
    error_message = "Lower case letters, digits and dashes, 3 to 22 characters."
  }
}

variable "admin_cidrs" {
  description = "Addresses that may talk to the Kubernetes API, for example [\"203.0.113.7/32\"]. No default on purpose."
  type        = list(string)

  validation {
    condition     = length(var.admin_cidrs) > 0 && !contains(var.admin_cidrs, "0.0.0.0/0")
    error_message = "Name at least one address, and not the whole internet."
  }
}

variable "deletion_protection" {
  description = "true for anything you want to keep: terraform destroy then refuses."
  type        = bool
  default     = false
}

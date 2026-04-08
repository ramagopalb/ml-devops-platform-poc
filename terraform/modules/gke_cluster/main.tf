terraform {
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 5.20"
    }
  }
}

# ─────────────────────────────────────────────────────────────────────
# Variables
# ─────────────────────────────────────────────────────────────────────

variable "project_id"   { type = string }
variable "region"       { type = string; default = "europe-west2" }
variable "cluster_name" { type = string }
variable "environment"  {
  type = string
  validation {
    condition     = contains(["dev", "staging", "prod"], var.environment)
    error_message = "environment must be dev, staging, or prod."
  }
}
variable "network"      { type = string }
variable "subnetwork"   { type = string }

variable "node_pool_machine_type"     { type = string; default = "n2-standard-4" }
variable "gpu_node_machine_type"      { type = string; default = "n1-standard-8" }
variable "gpu_type"                   { type = string; default = "nvidia-tesla-t4" }
variable "gpu_count"                  { type = number; default = 1 }
variable "gpu_node_min_count"         { type = number; default = 0 }
variable "gpu_node_max_count"         { type = number; default = 4 }
variable "standard_node_min_count"    { type = number; default = 1 }
variable "standard_node_max_count"    { type = number; default = 5 }

variable "tags" {
  type    = map(string)
  default = {}
}

# ─────────────────────────────────────────────────────────────────────
# GKE Cluster
# ─────────────────────────────────────────────────────────────────────

resource "google_container_cluster" "this" {
  name     = var.cluster_name
  location = var.region
  project  = var.project_id

  # Remove default node pool — we manage node pools separately
  remove_default_node_pool = true
  initial_node_count       = 1

  network    = var.network
  subnetwork = var.subnetwork

  workload_identity_config {
    workload_pool = "${var.project_id}.svc.id.goog"
  }

  private_cluster_config {
    enable_private_nodes    = true
    enable_private_endpoint = false
    master_ipv4_cidr_block  = "172.16.0.0/28"
  }

  ip_allocation_policy {}  # Enable VPC-native networking

  release_channel {
    channel = "REGULAR"
  }

  addons_config {
    http_load_balancing { disabled = false }
    horizontal_pod_autoscaling { disabled = false }
    gce_persistent_disk_csi_driver_config { enabled = true }
  }

  resource_labels = merge(var.tags, {
    environment = var.environment
    managed_by  = "terraform"
  })
}

# ─────────────────────────────────────────────────────────────────────
# Standard Node Pool (system workloads, CI runners, monitoring)
# ─────────────────────────────────────────────────────────────────────

resource "google_container_node_pool" "standard" {
  name       = "standard-${var.environment}"
  cluster    = google_container_cluster.this.name
  location   = var.region
  project    = var.project_id

  autoscaling {
    min_node_count = var.standard_node_min_count
    max_node_count = var.standard_node_max_count
  }

  management {
    auto_repair  = true
    auto_upgrade = true
  }

  node_config {
    machine_type    = var.node_pool_machine_type
    disk_size_gb    = 50
    disk_type       = "pd-ssd"
    image_type      = "COS_CONTAINERD"
    service_account = google_service_account.node_sa.email

    workload_metadata_config {
      mode = "GKE_METADATA"
    }

    shielded_instance_config {
      enable_secure_boot          = true
      enable_integrity_monitoring = true
    }

    oauth_scopes = [
      "https://www.googleapis.com/auth/cloud-platform",
    ]

    labels = {
      pool        = "standard"
      environment = var.environment
    }
  }
}

# ─────────────────────────────────────────────────────────────────────
# GPU Node Pool (model serving and training)
# ─────────────────────────────────────────────────────────────────────

resource "google_container_node_pool" "gpu" {
  name       = "gpu-${var.environment}"
  cluster    = google_container_cluster.this.name
  location   = var.region
  project    = var.project_id

  autoscaling {
    min_node_count = var.gpu_node_min_count   # Scale to 0 when idle — cost saving
    max_node_count = var.gpu_node_max_count
  }

  management {
    auto_repair  = true
    auto_upgrade = true
  }

  node_config {
    machine_type    = var.gpu_node_machine_type
    disk_size_gb    = 100
    disk_type       = "pd-ssd"
    image_type      = "COS_CONTAINERD"
    service_account = google_service_account.node_sa.email

    guest_accelerator {
      type  = var.gpu_type
      count = var.gpu_count
      gpu_driver_installation_config {
        gpu_driver_version = "LATEST"
      }
    }

    taint {
      key    = "nvidia.com/gpu"
      value  = "present"
      effect = "NO_SCHEDULE"
    }

    workload_metadata_config {
      mode = "GKE_METADATA"
    }

    shielded_instance_config {
      enable_secure_boot          = true
      enable_integrity_monitoring = true
    }

    oauth_scopes = [
      "https://www.googleapis.com/auth/cloud-platform",
    ]

    labels = {
      pool              = "gpu"
      environment       = var.environment
      "nvidia.com/gpu"  = "present"
    }
  }
}

# ─────────────────────────────────────────────────────────────────────
# Node Service Account (least-privilege)
# ─────────────────────────────────────────────────────────────────────

resource "google_service_account" "node_sa" {
  account_id   = "gke-node-${var.environment}"
  display_name = "GKE Node SA (${var.environment})"
  project      = var.project_id
}

resource "google_project_iam_member" "node_sa_log_writer" {
  project = var.project_id
  role    = "roles/logging.logWriter"
  member  = "serviceAccount:${google_service_account.node_sa.email}"
}

resource "google_project_iam_member" "node_sa_metric_writer" {
  project = var.project_id
  role    = "roles/monitoring.metricWriter"
  member  = "serviceAccount:${google_service_account.node_sa.email}"
}

resource "google_project_iam_member" "node_sa_artifact_reader" {
  project = var.project_id
  role    = "roles/artifactregistry.reader"
  member  = "serviceAccount:${google_service_account.node_sa.email}"
}

# ─────────────────────────────────────────────────────────────────────
# Outputs
# ─────────────────────────────────────────────────────────────────────

output "cluster_name"     { value = google_container_cluster.this.name }
output "cluster_endpoint" { value = google_container_cluster.this.endpoint }
output "node_sa_email"    { value = google_service_account.node_sa.email }

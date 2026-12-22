terraform {
  required_version = ">= 1.6.0"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0"
    }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}

locals {
  required_apis = toset([
    "aiplatform.googleapis.com",
    "run.googleapis.com",
    "firestore.googleapis.com",
    "secretmanager.googleapis.com",
    "cloudtrace.googleapis.com",
    "logging.googleapis.com",
    "artifactregistry.googleapis.com",
  ])

  runtime_sa_roles = toset([
    "roles/aiplatform.user",
    "roles/datastore.user",
    "roles/logging.logWriter",
    "roles/cloudtrace.agent",
    "roles/serviceusage.serviceUsageConsumer",
  ])
}

resource "google_project_service" "required" {
  for_each           = local.required_apis
  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

# Dedicated least-privilege runtime service account (no roles/editor, no roles/owner, no JSON keys)
resource "google_service_account" "guardian_runtime" {
  account_id   = "${var.service_name}-sa"
  display_name = "Nimbus Connect Guardian Runtime Service Account"
  project      = var.project_id
}

resource "google_project_iam_member" "guardian_runtime_roles" {
  for_each = local.runtime_sa_roles
  project  = var.project_id
  role     = each.value
  member   = "serviceAccount:${google_service_account.guardian_runtime.email}"

  depends_on = [google_project_service.required]
}

# Firestore Native mode durable customer profile store
resource "google_firestore_database" "guardian_profiles" {
  project     = var.project_id
  name        = var.firestore_database
  location_id = var.firestore_location
  type        = "FIRESTORE_NATIVE"

  depends_on = [google_project_service.required]
}

# Artifact Registry repository for Cloud Run container images
resource "google_artifact_registry_repository" "guardian_images" {
  project       = var.project_id
  location      = var.region
  repository_id = var.service_name
  description   = "Container images for Nimbus Connect Guardian"
  format        = "DOCKER"

  depends_on = [google_project_service.required]
}

# Cloud Run service with authenticated IAM ingress (no public allUsers binding)
resource "google_cloud_run_v2_service" "guardian" {
  name     = var.service_name
  location = var.region
  project  = var.project_id
  ingress  = "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER"

  template {
    service_account = google_service_account.guardian_runtime.email

    scaling {
      min_instance_count = 0
      max_instance_count = 5
    }

    containers {
      image = var.container_image

      env {
        name  = "GOOGLE_CLOUD_PROJECT"
        value = var.project_id
      }
      env {
        name  = "GOOGLE_CLOUD_LOCATION"
        value = var.model_location
      }
      env {
        name  = "GOOGLE_GENAI_USE_ENTERPRISE"
        value = "true"
      }
      env {
        name  = "PROFILE_STORE_BACKEND"
        value = "firestore"
      }
      env {
        name  = "FIRESTORE_DATABASE"
        value = var.firestore_database
      }
      env {
        name  = "USE_SECRET_MANAGER"
        value = "true"
      }
      env {
        name  = "LOG_HASH_SALT_SECRET_NAME"
        value = google_secret_manager_secret.log_hash_salt.secret_id
      }
      env {
        name  = "ENABLE_CLOUD_TRACE"
        value = "true"
      }
      env {
        name  = "ENABLE_DEMO_DEBUG_ROUTES"
        value = "false"
      }
    }
  }

  depends_on = [
    google_project_service.required,
    google_project_iam_member.guardian_runtime_roles,
    google_secret_manager_secret_iam_member.log_hash_salt_accessor,
  ]
}

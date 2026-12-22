output "service_url" {
  description = "Authenticated Cloud Run service URL (behind IAM / IAP)."
  value       = google_cloud_run_v2_service.guardian.uri
}

output "runtime_service_account_email" {
  description = "Dedicated least-privilege runtime service account email."
  value       = google_service_account.guardian_runtime.email
}

output "log_hash_salt_secret_id" {
  description = "Secret Manager secret ID for LOG_HASH_SALT."
  value       = google_secret_manager_secret.log_hash_salt.secret_id
}

output "artifact_registry_repository" {
  description = "Artifact Registry Docker repository ID."
  value       = google_artifact_registry_repository.guardian_images.id
}

# Secret Manager resource for HMAC log-hashing salt (populate secret version out-of-band;
# never place secret material in Terraform files or tfvars).
resource "google_secret_manager_secret" "log_hash_salt" {
  project   = var.project_id
  secret_id = var.log_hash_salt_secret_name

  replication {
    auto {}
  }

  depends_on = [google_project_service.required]
}

resource "google_secret_manager_secret_iam_member" "log_hash_salt_accessor" {
  project   = var.project_id
  secret_id = google_secret_manager_secret.log_hash_salt.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.guardian_runtime.email}"
}

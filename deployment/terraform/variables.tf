variable "project_id" {
  type        = string
  description = "Google Cloud project ID for Nimbus Connect Guardian."
}

variable "region" {
  type        = string
  description = "Google Cloud region for Cloud Run and Artifact Registry."
  default     = "us-east1"
}

variable "model_location" {
  type        = string
  description = "Vertex AI model location (Gemini 3 models require 'global')."
  default     = "global"
}

variable "service_name" {
  type        = string
  description = "Cloud Run service and Artifact Registry repository name."
  default     = "nimbus-guardian"
}

variable "container_image" {
  type        = string
  description = "Container image URI built and pushed to Artifact Registry."
}

variable "firestore_database" {
  type        = string
  description = "Firestore Native database name."
  default     = "(default)"
}

variable "firestore_location" {
  type        = string
  description = "Firestore multi-region or region location ID."
  default     = "nam5"
}

variable "log_hash_salt_secret_name" {
  type        = string
  description = "Secret Manager secret ID storing the HMAC log-hashing salt."
  default     = "guardian-log-hash-salt"
}

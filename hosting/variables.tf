variable "project" {
  description = "Google Cloud project ID. One project per environment."
  type        = string
}

variable "environment" {
  type    = string
  default = "sandbox"
  validation {
    condition     = contains(["sandbox", "production"], var.environment)
    error_message = "Use sandbox or production."
  }
}

variable "region" {
  type    = string
  default = "northamerica-northeast1" # Montréal
}

variable "billing_account" {
  description = "Billing account ID, like 012345-6789AB-CDEF01."
  type        = string
}

variable "monthly_budget" {
  description = "Warning level, in the billing account's currency."
  type        = string
}

variable "alert_email" {
  type = string
}

variable "database_tier" {
  type    = string
  default = "db-g1-small"
}

variable "database_high_availability" {
  description = "Keep a standby database in a second zone. Doubles the database price."
  type        = bool
  default     = false
}

variable "gyg_username" {
  description = "Username GetYourGuide uses to call us. The password is generated."
  type        = string
  default     = "gyg-horizon-sandbox"
}

variable "notify_url" {
  description = "GetYourGuide's address from the Integrator Portal. Empty: send nothing."
  type        = string
  default     = null
}

variable "notify_username" {
  type    = string
  default = null
}

variable "released" {
  description = "Set to true after the first release from GitHub."
  type        = bool
  default     = false
}

variable "github_repository" {
  type    = string
  default = "ivanmueller/horizon-reservations"
}

variable "github_branch" {
  description = "The only branch that may release."
  type        = string
}

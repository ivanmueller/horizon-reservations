output "gyg_base_url" {
  description = "Enter this in the Integrator Portal."
  value       = google_cloud_run_v2_service.api.uri
}

output "github_variables" {
  description = "Save these as repository variables in GitHub. They are not secret."
  value = {
    SANDBOX_PROJECT           = var.project
    SANDBOX_DEPLOYER          = google_service_account.deployer.email
    SANDBOX_IDENTITY_PROVIDER = google_iam_workload_identity_pool_provider.github.name
  }
}

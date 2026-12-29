resource "google_monitoring_notification_channel" "email" {
  display_name = "Horizon alerts"
  type         = "email"
  labels       = { email_address = var.alert_email }
  depends_on   = [google_project_service.enabled]
}

locals {
  checks = {
    api    = { path = "/health", name = "Horizon API is down" }
    worker = { path = "/health/worker", name = "Horizon worker has stopped" }
  }
}

resource "google_monitoring_uptime_check_config" "check" {
  # The sample page has no health checks, so these start with the first release.
  for_each     = var.released ? local.checks : {}
  display_name = each.value.name
  period       = "300s"
  timeout      = "10s"
  http_check {
    path         = each.value.path
    port         = 443
    use_ssl      = true
    validate_ssl = true
  }
  monitored_resource {
    type = "uptime_url"
    labels = {
      project_id = var.project
      host       = trimprefix(google_cloud_run_v2_service.api.uri, "https://")
    }
  }
}

resource "google_monitoring_alert_policy" "check" {
  for_each              = google_monitoring_uptime_check_config.check
  display_name          = each.value.display_name
  combiner              = "OR"
  notification_channels = [google_monitoring_notification_channel.email.id]
  conditions {
    display_name = "Check fails from several places"
    condition_threshold {
      filter          = "resource.type = \"uptime_url\" AND metric.type = \"monitoring.googleapis.com/uptime_check/check_passed\" AND metric.labels.check_id = \"${each.value.uptime_check_id}\""
      comparison      = "COMPARISON_GT"
      threshold_value = 1
      duration        = "300s"
      aggregations {
        alignment_period     = "600s"
        per_series_aligner   = "ALIGN_NEXT_OLDER"
        cross_series_reducer = "REDUCE_COUNT_FALSE"
        group_by_fields      = ["resource.label.*"]
      }
    }
  }
}

resource "google_monitoring_alert_policy" "errors" {
  display_name          = "Horizon logged an error"
  combiner              = "OR"
  notification_channels = [google_monitoring_notification_channel.email.id]
  conditions {
    display_name = "Error in the log"
    condition_matched_log {
      filter = "severity>=ERROR AND resource.type=(\"cloud_run_revision\" OR \"cloud_run_worker_pool\" OR \"cloud_run_job\")"
    }
  }
  alert_strategy {
    notification_rate_limit { period = "3600s" }
    auto_close = "86400s"
  }
}

# Google's budgets warn; they do not stop spending.
resource "google_billing_budget" "monthly" {
  billing_account = var.billing_account
  display_name    = "Horizon ${var.environment}"
  budget_filter { projects = ["projects/${data.google_project.this.number}"] }
  amount {
    specified_amount { units = var.monthly_budget }
  }
  dynamic "threshold_rules" {
    for_each = [0.5, 0.9, 1.0]
    content { threshold_percent = threshold_rules.value }
  }
  all_updates_rule {
    monitoring_notification_channels = [google_monitoring_notification_channel.email.id]
  }
  depends_on = [google_project_service.enabled]
}

data "google_project" "this" {}

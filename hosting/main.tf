# One environment in one Google Cloud project. See docs/hosting.md.
# No password is ever written to Terraform's state: they are "ephemeral" values that go
# straight into Secret Manager.

terraform {
  required_version = ">= 1.14"
  required_providers {
    google = { source = "hashicorp/google", version = "~> 8.0" }
    random = { source = "hashicorp/random", version = "~> 3.7" }
  }
  backend "gcs" { prefix = "horizon" }
}

provider "google" {
  project = var.project
  region  = var.region
  # The budget belongs to the billing account; count its API calls on this project.
  billing_project       = var.project
  user_project_override = true
}

resource "google_project_service" "enabled" {
  for_each = toset([
    "artifactregistry", "billingbudgets", "cloudresourcemanager", "iam", "iamcredentials",
    "logging", "monitoring", "run", "secretmanager", "sqladmin", "sts",
  ])
  service            = "${each.key}.googleapis.com"
  disable_on_destroy = false
}

# --- accounts: each can do only its own job ---

resource "google_service_account" "app" {
  account_id   = "horizon-app"
  display_name = "Horizon API, worker and staff commands"
}

resource "google_service_account" "release" {
  account_id   = "horizon-release"
  display_name = "Horizon database updates"
}

resource "google_service_account" "deployer" {
  account_id   = "horizon-deployer"
  display_name = "GitHub releases"
}

resource "google_project_iam_member" "database_client" {
  for_each = {
    app     = google_service_account.app.member
    release = google_service_account.release.member
  }
  project = var.project
  role    = "roles/cloudsql.client"
  member  = each.value
}

# --- passwords ---

locals {
  generated = toset(["database-admin-password", "database-app-password", "gyg-password"])
  secrets   = setunion(local.generated, ["gyg-notify-password"])
  readers = {
    "database-admin-password" = [google_service_account.release.member]
    "database-app-password" = [
      google_service_account.release.member, google_service_account.app.member,
    ]
    "gyg-password"        = [google_service_account.app.member]
    "gyg-notify-password" = [google_service_account.app.member]
  }
}

resource "google_secret_manager_secret" "secret" {
  for_each  = local.secrets
  secret_id = each.key
  replication {
    user_managed {
      replicas { location = var.region }
    }
  }
  depends_on = [google_project_service.enabled]
}

resource "google_secret_manager_secret_iam_binding" "readers" {
  for_each  = local.secrets
  secret_id = google_secret_manager_secret.secret[each.key].id
  role      = "roles/secretmanager.secretAccessor"
  members   = local.readers[each.key]
}

ephemeral "random_password" "generated" {
  for_each = local.generated
  length   = 40
  special  = false
}

resource "google_secret_manager_secret_version" "generated" {
  for_each               = local.generated
  secret                 = google_secret_manager_secret.secret[each.key].id
  secret_data_wo         = ephemeral.random_password.generated[each.key].result
  secret_data_wo_version = 1
}

# Read back what was stored, so the database and Secret Manager can never disagree.
ephemeral "google_secret_manager_secret_version" "database_admin" {
  secret  = google_secret_manager_secret.secret["database-admin-password"].id
  version = google_secret_manager_secret_version.generated["database-admin-password"].version
}

# --- database ---

resource "google_sql_database_instance" "main" {
  name                = "horizon"
  database_version    = "POSTGRES_16"
  region              = var.region
  deletion_protection = true
  settings {
    edition                     = "ENTERPRISE"
    tier                        = var.database_tier
    availability_type           = var.database_high_availability ? "REGIONAL" : "ZONAL"
    disk_type                   = "PD_SSD"
    disk_size                   = 10
    disk_autoresize             = true
    deletion_protection_enabled = true
    ip_configuration {
      # No network may connect directly. Only accounts with the Cloud SQL client role get
      # in, through Google's encrypted connector.
      ipv4_enabled = true
      ssl_mode     = "ENCRYPTED_ONLY"
    }
    backup_configuration {
      enabled                        = true
      location                       = var.region
      start_time                     = "09:00" # UTC: 3 a.m. in Alberta
      point_in_time_recovery_enabled = true
      transaction_log_retention_days = 7
      backup_retention_settings { retained_backups = 14 }
    }
    maintenance_window {
      day          = 2 # Tuesday
      hour         = 9
      update_track = "stable"
    }
  }
  depends_on = [google_project_service.enabled]
}

resource "google_sql_database" "horizon" {
  name     = "horizon"
  instance = google_sql_database_instance.main.name
}

resource "google_sql_user" "admin" {
  name                = "horizon_admin"
  instance            = google_sql_database_instance.main.name
  password_wo         = ephemeral.google_secret_manager_secret_version.database_admin.secret_data
  password_wo_version = 1
}

# --- application ---

resource "google_artifact_registry_repository" "images" {
  repository_id = "horizon"
  format        = "DOCKER"
  location      = var.region
  cleanup_policies {
    id     = "keep-recent"
    action = "KEEP"
    most_recent_versions { keep_count = 10 }
  }
  cleanup_policies {
    id     = "delete-old"
    action = "DELETE"
    condition { older_than = "30d" }
  }
  depends_on = [google_project_service.enabled]
}

locals {
  # Google's sample page, until the first release from GitHub replaces it.
  first_image = "us-docker.pkg.dev/cloudrun/container/hello"
  database    = google_sql_database_instance.main.connection_name
  # The password arrives separately, in PGPASSWORD.
  database_url = {
    for user in ["horizon_app", "horizon_admin"] :
    user => "postgresql+psycopg://${user}@/horizon?host=/cloudsql/${local.database}"
  }
  app_env = {
    HORIZON_ENVIRONMENT  = var.environment
    HORIZON_DATABASE_URL = local.database_url["horizon_app"]
  }
  worker_env = merge(local.app_env, var.notify_url == null ? {} : {
    HORIZON_GYG_NOTIFY_URL      = var.notify_url
    HORIZON_GYG_NOTIFY_USERNAME = var.notify_username
  })
  worker_secrets = merge(
    { PGPASSWORD = "database-app-password" },
    var.notify_url == null ? {} : { HORIZON_GYG_NOTIFY_PASSWORD = "gyg-notify-password" },
  )
  jobs = {
    horizon-prepare-database = {
      account = google_service_account.release.email
      command = ["horizon", "prepare-database"]
      env = {
        HORIZON_ENVIRONMENT  = var.environment
        HORIZON_DATABASE_URL = local.database_url["horizon_admin"]
      }
      secrets = {
        PGPASSWORD                    = "database-admin-password"
        HORIZON_APP_DATABASE_PASSWORD = "database-app-password"
      }
    }
    horizon-staff = {
      account = google_service_account.app.email
      command = ["horizon"]
      env     = local.app_env
      secrets = { PGPASSWORD = "database-app-password" }
    }
  }
}

resource "google_cloud_run_v2_service" "api" {
  name                 = "horizon-api"
  location             = var.region
  deletion_protection  = false
  invoker_iam_disabled = true # Public: the application checks GetYourGuide's password.
  scaling { min_instance_count = 1 }
  template {
    service_account                  = google_service_account.app.email
    timeout                          = "30s"
    max_instance_request_concurrency = 10
    # Also limits database connections: a small database allows 50.
    scaling { max_instance_count = 2 }
    containers {
      image = local.first_image
      resources {
        limits            = { cpu = "1", memory = "512Mi" }
        cpu_idle          = true
        startup_cpu_boost = true
      }
      dynamic "env" {
        for_each = merge(local.app_env, { HORIZON_GYG_USERNAME = var.gyg_username })
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        for_each = {
          PGPASSWORD           = "database-app-password"
          HORIZON_GYG_PASSWORD = "gyg-password"
        }
        content {
          name = env.key
          value_source {
            secret_key_ref {
              secret  = env.value
              version = "latest"
            }
          }
        }
      }
      volume_mounts {
        name       = "cloudsql"
        mount_path = "/cloudsql"
      }
    }
    volumes {
      name = "cloudsql"
      cloud_sql_instance { instances = [local.database] }
    }
  }
  # Releases from GitHub change the image, not Terraform.
  lifecycle { ignore_changes = [template[0].containers[0].image, client, client_version] }
  depends_on = [
    google_secret_manager_secret_version.generated,
    google_secret_manager_secret_iam_binding.readers,
  ]
}

resource "google_cloud_run_v2_worker_pool" "worker" {
  name                = "horizon-worker"
  location            = var.region
  deletion_protection = false
  scaling { manual_instance_count = 1 }
  template {
    service_account = google_service_account.app.email
    containers {
      image = local.first_image
      resources { limits = { cpu = "1", memory = "512Mi" } }
      dynamic "env" {
        for_each = local.worker_env
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        for_each = local.worker_secrets
        content {
          name = env.key
          value_source {
            secret_key_ref {
              secret  = env.value
              version = "latest"
            }
          }
        }
      }
      volume_mounts {
        name       = "cloudsql"
        mount_path = "/cloudsql"
      }
    }
    volumes {
      name = "cloudsql"
      cloud_sql_instance { instances = [local.database] }
    }
  }
  # The first release also sets the command, which the sample image does not have.
  lifecycle {
    ignore_changes = [
      template[0].containers[0].image, template[0].containers[0].command,
      template[0].containers[0].args, client, client_version,
    ]
  }
  depends_on = [
    google_secret_manager_secret_version.generated,
    google_secret_manager_secret_iam_binding.readers,
  ]
}

resource "google_cloud_run_v2_job" "job" {
  for_each            = local.jobs
  name                = each.key
  location            = var.region
  deletion_protection = false
  template {
    template {
      service_account = each.value.account
      timeout         = "600s"
      max_retries     = 0
      containers {
        image   = local.first_image
        command = each.value.command
        dynamic "env" {
          for_each = each.value.env
          content {
            name  = env.key
            value = env.value
          }
        }
        dynamic "env" {
          for_each = each.value.secrets
          content {
            name = env.key
            value_source {
              secret_key_ref {
                secret  = env.value
                version = "latest"
              }
            }
          }
        }
        volume_mounts {
          name       = "cloudsql"
          mount_path = "/cloudsql"
        }
      }
      volumes {
        name = "cloudsql"
        cloud_sql_instance { instances = [local.database] }
      }
    }
  }
  lifecycle {
    ignore_changes = [template[0].template[0].containers[0].image, client, client_version]
  }
  depends_on = [
    google_secret_manager_secret_version.generated,
    google_secret_manager_secret_iam_binding.readers,
  ]
}

# --- releases from GitHub, without a stored key ---

resource "google_iam_workload_identity_pool" "github" {
  workload_identity_pool_id = "github"
  depends_on                = [google_project_service.enabled]
}

resource "google_iam_workload_identity_pool_provider" "github" {
  workload_identity_pool_id          = google_iam_workload_identity_pool.github.workload_identity_pool_id
  workload_identity_pool_provider_id = "github"
  attribute_mapping = {
    "google.subject"       = "assertion.sub"
    "attribute.repository" = "assertion.repository"
  }
  # Only this repository's release branch. Pull requests and forks are refused.
  attribute_condition = join(" && ", [
    "assertion.repository == '${var.github_repository}'",
    "assertion.ref == 'refs/heads/${var.github_branch}'",
    "assertion.event_name == 'push'",
  ])
  oidc { issuer_uri = "https://token.actions.githubusercontent.com" }
}

resource "google_service_account_iam_member" "github_is_deployer" {
  service_account_id = google_service_account.deployer.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.github.name}/attribute.repository/${var.github_repository}"
}

resource "google_service_account_iam_member" "deployer_uses" {
  for_each = {
    app     = google_service_account.app.name
    release = google_service_account.release.name
  }
  service_account_id = each.value
  role               = "roles/iam.serviceAccountUser"
  member             = google_service_account.deployer.member
}

resource "google_project_iam_member" "deployer_runs" {
  project = var.project
  role    = "roles/run.developer"
  member  = google_service_account.deployer.member
}

resource "google_artifact_registry_repository_iam_member" "deployer_pushes" {
  repository = google_artifact_registry_repository.images.name
  location   = var.region
  role       = "roles/artifactregistry.writer"
  member     = google_service_account.deployer.member
}

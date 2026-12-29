# Hosting: setup and costs

Status: **prepared, nothing created.** Prices are Google's list prices for Montréal, read 2026-12-29, in US dollars before tax, for a 730-hour month.

## Monthly cost

| | Sandbox | Production (phase 6) |
|---|---|---|
| Database | $30: shared processor, 1.7 GB memory | $112: 1 processor, 3.75 GB, with a standby in a second zone |
| API, one copy always running | $14 | $14 |
| Worker, always running | $37 | $37 |
| Own web address (load balancer) | $0: uses Google's free HTTPS address | $18 |
| Traffic, backups, images, secrets, monitoring (allowance) | $3 | $8 |
| **Total** | **about $85** | **about $190** |

Google's free allowances are not deducted, so the bill should come in slightly lower. The last row is an estimate; the others are list prices for fixed sizes.

**Ways to pay less**

- **Pause the sandbox after certification: about $10 a month** instead of $85. Turn it on again to test changes.
- **Production database without a standby: about $56 a month less.** Not recommended: Google's uptime guarantee excludes single-zone databases, and GYG requires 99.8% uptime.
- One-year commitments lower the price. Decide after a few months of real use.

## What gets created

One Google Cloud project per environment, all in Montréal, described in `hosting/`:

- **API**: public HTTPS address. The application checks GYG's username and password.
- **Worker**: exactly one, with no public address.
- **Database**: PostgreSQL 16. No network may connect directly. Daily backups are kept for 14 days, and any moment in the last 7 days can be restored.
- **Two commands** that run on request: one updates the database at each release, one is for staff.
- **Passwords**: generated during setup and kept only in Secret Manager, not in code, logs or Terraform's records.
- **Alerts by email**: API down, worker stopped, any logged error, and spending at 50%, 90% and 100% of the budget. A budget warns; it does not stop spending.

**Limited accounts:** the application's database account cannot change tables or alter the audit history. GitHub signs in with a short-lived token, only from the release branch, and stores no key.

**Releases:** when a push passes all tests, GitHub updates the database, then the worker and the API. If the database step fails, the old version keeps running. Until the variables in step 5 exist, this job is skipped.

## What we need from you

1. A Google Cloud account with billing, owned by the company rather than one person.
2. An email address for alerts.
3. Approval of the monthly cost.
4. For production only: control of the domain, to create `gyg.<your domain>`.

## Setup, about once

Run these in [Cloud Shell](https://shell.cloud.google.com), a terminal in the browser that is already signed in.

**1. Create a project** in the console, for example `horizon-sandbox`, and link billing. Then, with its project ID:

```bash
export PROJECT=your-project-id
```

```bash
gcloud config set project $PROJECT && gcloud services enable serviceusage.googleapis.com cloudresourcemanager.googleapis.com
```

**2. Get the code and Terraform** (GitHub asks you to sign in if the repository is private):

```bash
git clone https://github.com/ivanmueller/horizon-reservations.git && cd horizon-reservations/hosting
```

```bash
mkdir -p ~/bin && cd ~/bin && curl -sSfO https://releases.hashicorp.com/terraform/1.14.3/terraform_1.14.3_linux_amd64.zip && curl -sSf https://releases.hashicorp.com/terraform/1.14.3/terraform_1.14.3_SHA256SUMS | grep linux_amd64 | sha256sum -c && unzip -o terraform_1.14.3_linux_amd64.zip terraform && export PATH=$HOME/bin:$PATH && cd -
```

**3. Create the storage for Terraform's records:**

```bash
gcloud storage buckets create gs://$PROJECT-terraform --location=northamerica-northeast1 --uniform-bucket-level-access --public-access-prevention && gcloud storage buckets update gs://$PROJECT-terraform --versioning
```

**4. Fill in the settings, review, then create:**

```bash
cp sandbox.tfvars.example sandbox.tfvars && nano sandbox.tfvars
```

```bash
terraform init -backend-config=bucket=$PROJECT-terraform && terraform plan -var-file=sandbox.tfvars -out=plan
```

The plan lists everything it would create. **Charges start with the next command:**

```bash
terraform apply plan
```

**5. Connect GitHub.** Save the three printed `github_variables` under *Settings → Secrets and variables → Actions → Variables*. Then re-run the latest CI run; it now also deploys.

**6. Turn on monitoring.** Add `released = true` to `sandbox.tfvars`, then:

```bash
terraform apply -var-file=sandbox.tfvars
```

**7. Load the synthetic products:**

```bash
gcloud run jobs execute horizon-staff --region=northamerica-northeast1 --wait --args=load,setup/synthetic.toml,--by,your-name
```

**8. Integrator Portal.** Enter the printed `gyg_base_url`, the username `gyg-horizon-sandbox`, and the password stored as `gyg-password` in Secret Manager. Never send the password by email or chat.

**9. Notifications.** The portal shows GYG's sandbox address, username and password. Add the password as a new version of `gyg-notify-password` in Secret Manager first. Then set `notify_url` and `notify_username` in `sandbox.tfvars`, apply again, and switch them on:

```bash
gcloud run jobs execute horizon-staff --region=northamerica-northeast1 --wait --args=notifications,getyourguide,on,--by,your-name
```

## Operating it

- **Staff commands** run as in step 7. Their output is in the job's log. **Do not use `booking` this way with real customers**, because it would copy contact details into the log. Production needs a better way for staff to work; to be decided in phase 6.
- **Go back a version:** in the Cloud Run console, send the API's traffic to the previous revision and redeploy the previous image to the worker. Database changes are not undone, so each one must also work with the version before it.
- **Restore the database** into a separate copy, check it, then decide. Rehearse this before go-live:

```bash
gcloud sql instances clone horizon horizon-restore --point-in-time=2027-01-15T12:00:00Z
```

- **Pause the sandbox:** stop the database and set the API's minimum and the worker's count to 0.

## Not tested yet

The setup files pass Terraform's checks, and the container has run locally with the limited database account. Creating the resources, the GitHub sign-in and the alerts can only be tested in a real project.

## Sources

[Cloud Run prices](https://cloud.google.com/run/pricing), [Cloud SQL prices](https://cloud.google.com/sql/pricing), [load balancer prices](https://cloud.google.com/load-balancing/pricing), [Cloud SQL uptime terms](https://cloud.google.com/sql/sla), [worker pools release note](https://docs.cloud.google.com/run/docs/release-notes)

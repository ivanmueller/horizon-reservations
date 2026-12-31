#!/usr/bin/env bash
# Creates or updates the sandbox on Fly.io, then checks that it answers. Run by GitHub.
set -euo pipefail
cd "$(dirname "$0")/.."

for name in FLY_API_TOKEN GYG_PASSWORD; do
  if [[ -z "${!name:-}" ]]; then
    echo "::notice::Sandbox not deployed: the secret for $name is not set. See docs/hosting.md."
    exit 0
  fi
done
if [[ "${DATABASE_URL:-}" == *"["* ]]; then
  echo "::error::SANDBOX_DATABASE_URL still contains [YOUR-PASSWORD]. Put the password in its place."
  exit 1
fi
if (( ${#GYG_PASSWORD} < 24 )); then
  echo "::error::SANDBOX_GYG_PASSWORD needs at least 24 characters."
  exit 1
fi

# GetYourGuide's test address for notifications. Not in its documentation, but it answers.
if [[ -z "${NOTIFY_URL:-}" && -n "${NOTIFY_USERNAME:-}" && -n "${NOTIFY_PASSWORD:-}" ]]; then
  NOTIFY_URL="https://supplier-api.getyourguide.com/sandbox"
fi

if [[ -n "${STAFF_PASSWORD:-}" ]] && (( ${#STAFF_PASSWORD} < 12 )); then
  echo "::error::SANDBOX_STAFF_PASSWORD needs at least 12 characters."
  exit 1
fi

app="${APP_NAME:-horizon-tours-sandbox}"
if ! flyctl status --app "$app" >/dev/null 2>&1; then
  flyctl apps create "$app" --org "${FLY_ORG:-personal}"
  # A shared address is free; a dedicated one is not.
  flyctl ips allocate-v4 --shared --app "$app"
  flyctl ips allocate-v6 --app "$app"
fi

# Without a database of your own, keep one on Fly.io. Nobody needs to know its password: it
# is made here once, and stored only on the two servers.
if [[ -z "${DATABASE_URL:-}" ]]; then
  db="$app-db"
  if ! flyctl status --app "$db" >/dev/null 2>&1; then
    flyctl apps create "$db" --org "${FLY_ORG:-personal}"
  fi
  if [[ "$(flyctl secrets list --app "$db")" != *POSTGRES_PASSWORD* ]]; then
    password=$(openssl rand -hex 24)
    # The application first: if the second step fails, the next run simply starts again.
    # Fly.io's private network is already encrypted, so no certificate is needed.
    printf 'HORIZON_DATABASE_URL="postgresql://horizon:%s@%s.internal:5432/horizon?sslmode=disable"\n' \
      "$password" "$db" | flyctl secrets import --stage --app "$app"
    printf 'POSTGRES_PASSWORD="%s"\n' "$password" | flyctl secrets import --stage --app "$db"
  fi
  if [[ "$(flyctl volumes list --app "$db" --json)" != *'"pgdata"'* ]]; then
    flyctl volumes create pgdata --size 1 --region iad --yes --app "$db"
  fi
  flyctl deploy --config fly.db.toml --ha=false --no-public-ips --yes --app "$db"
fi

{
  if [[ -n "${DATABASE_URL:-}" ]]; then
    printf 'HORIZON_DATABASE_URL="%s"\n' "$DATABASE_URL"
  fi
  printf 'HORIZON_GYG_PASSWORD="%s"\n' "$GYG_PASSWORD"
  if [[ -n "${STAFF_PASSWORD:-}" ]]; then
    printf 'HORIZON_STAFF_PASSWORD="%s"\n' "$STAFF_PASSWORD"
  fi
  if [[ -n "${GYG_PREVIOUS_PASSWORD:-}" ]]; then
    printf 'HORIZON_GYG_PREVIOUS_USERNAME="gyg-horizon-sandbox"\n'
    printf 'HORIZON_GYG_PREVIOUS_PASSWORD="%s"\n' "$GYG_PREVIOUS_PASSWORD"
  fi
  if [[ -n "${NOTIFY_URL:-}" ]]; then
    printf 'HORIZON_GYG_NOTIFY_URL="%s"\n' "$NOTIFY_URL"
    printf 'HORIZON_GYG_NOTIFY_USERNAME="%s"\n' "$NOTIFY_USERNAME"
    printf 'HORIZON_GYG_NOTIFY_PASSWORD="%s"\n' "$NOTIFY_PASSWORD"
  fi
} | flyctl secrets import --stage --app "$app"

# Removing a secret in GitHub must remove it from the server too.
installed=$(flyctl secrets list --app "$app")
remove() {
  local names=()
  for name in "$@"; do
    if [[ "$installed" == *"$name"* ]]; then names+=("$name"); fi
  done
  if (( ${#names[@]} )); then flyctl secrets unset --stage --app "$app" "${names[@]}"; fi
}
if [[ -z "${STAFF_PASSWORD:-}" ]]; then
  remove HORIZON_STAFF_PASSWORD
fi
if [[ -z "${NOTIFY_URL:-}" ]]; then
  remove HORIZON_GYG_NOTIFY_URL HORIZON_GYG_NOTIFY_USERNAME HORIZON_GYG_NOTIFY_PASSWORD
fi
if [[ -z "${GYG_PREVIOUS_PASSWORD:-}" ]]; then
  remove HORIZON_GYG_PREVIOUS_USERNAME HORIZON_GYG_PREVIOUS_PASSWORD
fi

# One server only: no spare, to stay within the free allowance.
flyctl deploy --remote-only --ha=false --yes --app "$app"

url="https://$app.fly.dev"
from=$(date -u -d '+7 days' +%FT00:00:00Z)
to=$(date -u -d '+8 days' +%FT00:00:00Z)
answer=$(curl -sS --fail --retry 10 --retry-delay 3 --retry-all-errors --max-time 10 \
  --user "gyg-horizon-sandbox:$GYG_PASSWORD" --get "$url/1/get-availabilities/" \
  --data-urlencode "productId=HT-TEST-LAKE" \
  --data-urlencode "fromDateTime=$from" --data-urlencode "toDateTime=$to")
if [[ "$answer" != *'"vacancies"'* ]]; then
  echo "::error::The sandbox runs but gave an unexpected answer: ${answer:0:300}"
  exit 1
fi
python3 scripts/sync_check.py "$url"
if [[ -n "${NOTIFY_URL:-}" ]]; then
  echo "What is waiting to be sent to GetYourGuide, or was refused:"
  timeout 60 flyctl ssh console --app "$app" \
    -C "horizon notifications getyourguide status --by release" || echo "Could not look."
fi
echo "::notice::The sandbox works. Address for GetYourGuide: $url"

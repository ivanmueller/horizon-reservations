#!/bin/sh
# Runs on the server before each new sandbox version starts. Safe to repeat.
set -eu
[ "$HORIZON_ENVIRONMENT" = sandbox ] || { echo "Only for the sandbox." >&2; exit 1; }
horizon prepare-database
# Synthetic data only. Also keeps departures a year ahead.
horizon load setup/synthetic.toml --by release
if [ -n "${HORIZON_GYG_NOTIFY_URL:-}" ]; then
  # Only the first time, so that a later "off" by staff is respected.
  horizon notifications getyourguide on --first-time --by release
fi

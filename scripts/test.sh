#!/usr/bin/env bash
# Run every test, one process and one scratch database per test file.
set -euo pipefail
cd "$(dirname "$0")/.."
base=${HORIZON_TEST_DATABASE_URL:-postgresql+psycopg://horizon:horizon@localhost/horizon_test}
server=${base%/*}
admin=${base/+psycopg/}

pids=() logs=$(mktemp -d)
trap 'rm -rf "$logs"' EXIT
for file in tests/test_*.py; do
  name=$(basename "$file" .py)
  psql -qX "$admin" -c "CREATE DATABASE horizon_${name}_test" 2>/dev/null || true
  HORIZON_TEST_DATABASE_URL="$server/horizon_${name}_test" \
    uv run pytest "$file" "$@" >"$logs/$name" 2>&1 &
  pids+=($!)
done
status=0
for pid in "${pids[@]}"; do wait "$pid" || status=1; done
cat "$logs"/*
exit $status

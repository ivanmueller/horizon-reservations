#!/usr/bin/env bash
# Regenerate the read-only GetYourGuide models from the committed specs.
set -euo pipefail
cd "$(dirname "$0")/.."
out=src/horizon/channels/gyg/generated

generate() {
  uv run datamodel-codegen \
    --input "openapi/$1" --input-file-type openapi --output "$out/$2" \
    --output-model-type pydantic_v2.BaseModel --target-python-version 3.13 \
    --use-standard-collections --use-union-operator --snake-case-field \
    --allow-population-by-field-name --enum-field-as-literal all \
    --collapse-root-models --formatters builtin --disable-timestamp
}

generate supplier-api-supplier-endpoints.bundled.yaml supplier_api.py
generate supplier-api-gyg-endpoints.bundled.yaml gyg_api.py

#!/usr/bin/env bash
# Offline tests for the harness: the sweep, teardown, write guard, run isolation and drift
# classification, against a fake API. No network, no keys. Also `mise run conformance-test`.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
exec uv run -q --no-project --python 3.12 \
  --with pytest --with "httpx>=0.27" --with "openapi-schema-validator>=0.6" --with "jsonschema>=4.20" --with "websockets>=13" \
  pytest conformance/tests -q "$@"

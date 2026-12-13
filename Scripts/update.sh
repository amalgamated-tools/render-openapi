#!/bin/bash
# Download Render's current spec and rebuild the patched copy from it.
#
#   upstream.json   Render's spec as published, pretty-printed. Never edited by hand.
#   openapi.json    upstream.json with every patch in Scripts/ applied. What SDKs generate from.
#   openapi-rust.json  openapi.json with the extra edits progenitor (Rust) needs; see Scripts/rust-spec.py.
#
# Both are committed, so an upstream change and its effect on the patched spec are two diffs.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SPEC_URL="https://api-docs.render.com/openapi/render-public-api-1.json"

echo "==> Downloading Render spec"
curl -sSfL "$SPEC_URL" | jq . > "$ROOT/upstream.json"

cp "$ROOT/upstream.json" "$ROOT/openapi.json"
"$ROOT/Scripts/patch.sh" "$ROOT/openapi.json"

echo "==> Deriving the Rust spec"
"$ROOT/Scripts/rust-spec.py" "$ROOT/openapi.json" "$ROOT/openapi-rust.json"
echo "==> Done. Review with: git diff --stat"

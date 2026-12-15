#!/bin/bash
# Download Render's current spec and rebuild the patched copy from it.
#
#   upstream.json   Render's spec as published, pretty-printed. Never edited by hand.
#   openapi.json    upstream.json with every patch in Scripts/ applied. What SDKs generate from.
#   openapi-rust.json  openapi.json with the extra edits progenitor (Rust) needs; see Scripts/rust-spec.py.
#   openapi-ruby.json  openapi.json with the extra edits openapi-generator's Ruby client needs; see Scripts/ruby-spec.py.
#   openapi-kotlin.json  openapi.json with the extra edits openapi-generator's Kotlin client needs; see Scripts/kotlin-spec.py.
#
# All are committed, so an upstream change and its effect on the patched spec are two diffs.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SPEC_URL="https://api-docs.render.com/openapi/render-public-api-1.json"

echo "==> Downloading Render spec"
curl -sSfL "$SPEC_URL" | jq . > "$ROOT/upstream.json"

cp "$ROOT/upstream.json" "$ROOT/openapi.json"
"$ROOT/Scripts/patch.sh" "$ROOT/openapi.json"

echo "==> Deriving the Rust spec"
"$ROOT/Scripts/rust-spec.py" "$ROOT/openapi.json" "$ROOT/openapi-rust.json"
echo "==> Deriving the Ruby spec"
"$ROOT/Scripts/ruby-spec.py" "$ROOT/openapi.json" "$ROOT/openapi-ruby.json"
echo "==> Deriving the Kotlin spec"
"$ROOT/Scripts/kotlin-spec.py" "$ROOT/openapi.json" "$ROOT/openapi-kotlin.json"
echo "==> Done. Review with: git diff --stat"

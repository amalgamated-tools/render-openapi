#!/bin/bash
# Check that openapi.json is exactly what the patches produce from upstream.json, so nobody can edit
# the patched spec by hand or commit it out of step with the scripts. Needs no network.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

cp "$ROOT/upstream.json" "$TMP/openapi.json"
"$ROOT/Scripts/patch.sh" "$TMP/openapi.json" > /dev/null 2>&1

if ! cmp -s "$TMP/openapi.json" "$ROOT/openapi.json"; then
  echo "!!! openapi.json doesn't match what Scripts/patch.sh produces from upstream.json." >&2
  echo "    Run: cp upstream.json openapi.json && Scripts/patch.sh openapi.json" >&2
  diff <(jq -S . "$ROOT/openapi.json") <(jq -S . "$TMP/openapi.json") | head -40 >&2 || true
  exit 1
fi

# Every patch is meant to be idempotent; a second pass must change nothing.
cp "$TMP/openapi.json" "$TMP/twice.json"
"$ROOT/Scripts/patch.sh" "$TMP/twice.json" > /dev/null 2>&1
if ! cmp -s "$TMP/openapi.json" "$TMP/twice.json"; then
  echo "!!! A second run of Scripts/patch.sh changed the spec; some patch isn't idempotent." >&2
  diff <(jq -S . "$TMP/openapi.json") <(jq -S . "$TMP/twice.json") | head -40 >&2 || true
  exit 1
fi

"$ROOT/Scripts/rust-spec.py" "$ROOT/openapi.json" "$TMP/openapi-rust.json" > /dev/null
if ! cmp -s "$TMP/openapi-rust.json" "$ROOT/openapi-rust.json"; then
  echo "!!! openapi-rust.json doesn't match what Scripts/rust-spec.py produces from openapi.json." >&2
  echo "    Run: Scripts/rust-spec.py openapi.json openapi-rust.json" >&2
  diff <(jq -S . "$ROOT/openapi-rust.json") <(jq -S . "$TMP/openapi-rust.json") | head -40 >&2 || true
  exit 1
fi

# Running the Rust step on its own output must change nothing either.
"$ROOT/Scripts/rust-spec.py" "$TMP/openapi-rust.json" "$TMP/rust-twice.json" > /dev/null
if ! cmp -s "$TMP/openapi-rust.json" "$TMP/rust-twice.json"; then
  echo "!!! A second run of Scripts/rust-spec.py changed the spec; it isn't idempotent." >&2
  diff <(jq -S . "$TMP/openapi-rust.json") <(jq -S . "$TMP/rust-twice.json") | head -40 >&2 || true
  exit 1
fi

echo "openapi.json matches upstream.json + Scripts/patch.sh, and the patches are idempotent."
echo "openapi-rust.json matches openapi.json + Scripts/rust-spec.py."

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

# Each language variant must be exactly what its script derives from openapi.json, and running the
# script on its own output must change nothing.
for lang in rust ruby kotlin; do
  "$ROOT/Scripts/$lang-spec.py" "$ROOT/openapi.json" "$TMP/openapi-$lang.json" > /dev/null
  if ! cmp -s "$TMP/openapi-$lang.json" "$ROOT/openapi-$lang.json"; then
    echo "!!! openapi-$lang.json doesn't match what Scripts/$lang-spec.py produces from openapi.json." >&2
    echo "    Run: Scripts/$lang-spec.py openapi.json openapi-$lang.json" >&2
    diff <(jq -S . "$ROOT/openapi-$lang.json") <(jq -S . "$TMP/openapi-$lang.json") | head -40 >&2 || true
    exit 1
  fi
  "$ROOT/Scripts/$lang-spec.py" "$TMP/openapi-$lang.json" "$TMP/$lang-twice.json" > /dev/null
  if ! cmp -s "$TMP/openapi-$lang.json" "$TMP/$lang-twice.json"; then
    echo "!!! A second run of Scripts/$lang-spec.py changed the spec; it isn't idempotent." >&2
    diff <(jq -S . "$TMP/openapi-$lang.json") <(jq -S . "$TMP/$lang-twice.json") | head -40 >&2 || true
    exit 1
  fi
done

# kotlin-spec.py has rules for shapes openapi.json doesn't contain today; test those on small specs.
"$ROOT/Scripts/kotlin-spec-test.py"

echo "openapi.json matches upstream.json + Scripts/patch.sh, and the patches are idempotent."
echo "openapi-rust.json, openapi-ruby.json and openapi-kotlin.json match what Scripts/{rust,ruby,kotlin}-spec.py derive from openapi.json."

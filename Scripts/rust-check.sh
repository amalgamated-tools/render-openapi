#!/usr/bin/env bash
# Generates a Rust client from openapi-rust.json with progenitor and type-checks it, so a spec
# change that progenitor can't generate from (such as a second error type on one operation) fails
# here rather than in a downstream Rust SDK.
#
# Usage: Scripts/rust-check.sh
# Needs cargo and cargo-progenitor; CI pins cargo-progenitor in .github/workflows/ci.yml.
set -euo pipefail

cd "$(dirname "$0")/.."

out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT

# progenitor prints the whole generated client; show its output only when it fails.
if ! cargo progenitor -i openapi-rust.json -o "$out/client" -n render-client -v 0.0.0 >"$out/progenitor.log" 2>&1; then
  tail -n 40 "$out/progenitor.log" >&2
  echo "progenitor couldn't generate a client from openapi-rust.json." >&2
  exit 1
fi
client=$out/client
# Keep the generated crate out of any enclosing workspace.
printf '\n[workspace]\n' >>"$client/Cargo.toml"
cargo check --quiet --manifest-path "$client/Cargo.toml"
echo "openapi-rust.json generates a Rust client that compiles."

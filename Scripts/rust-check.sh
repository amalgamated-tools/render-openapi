#!/usr/bin/env bash
# Generates a Rust client from openapi-rust.json with progenitor and type-checks it, so a spec
# change that progenitor can't generate from (such as a second error type on one operation) fails
# here rather than in a downstream Rust SDK. Then it builds conformance/replay-rust against the
# client and replays recordings through conformance/replay_server.py: every replayable response in
# conformance/replay-testdata/good must decode, and replay-testdata/bad must fail exactly as its
# expected-rust.txt says.
#
# Usage: Scripts/rust-check.sh [recording folder]
# With a folder (a conformance run, conformance/out/<run-id>), it replays that instead of the
# fixtures and writes replay_rust.json into it.
#
# Needs cargo, cargo-progenitor and python3; CI pins cargo-progenitor in .github/workflows/ci.yml.
set -euo pipefail

cd "$(dirname "$0")/.."

work=$(mktemp -d)
pids=()
cleanup() {
  for pid in "${pids[@]}"; do kill "$pid" 2>/dev/null && wait "$pid" 2>/dev/null || true; done
  rm -rf "$work"
}
trap cleanup EXIT

# progenitor prints the whole generated client; show its output only when it fails.
if ! cargo progenitor -i openapi-rust.json -o "$work/client" -n render-client -v 0.0.0 >"$work/progenitor.log" 2>&1; then
  tail -n 40 "$work/progenitor.log" >&2
  echo "progenitor couldn't generate a client from openapi-rust.json." >&2
  exit 1
fi
client=$work/client
# Keep the generated crate out of any enclosing workspace.
printf '\n[workspace]\n' >>"$client/Cargo.toml"
cargo check --quiet --manifest-path "$client/Cargo.toml"

# The driver decodes with each method's own status match, copied into a replay module.
python3 conformance/replay-rust/gen_replay.py "$client/src/lib.rs" openapi.json openapi-rust.json "$client/src/replay.rs" >/dev/null
printf '\npub mod replay;\n' >>"$client/src/lib.rs"
cp -R conformance/replay-rust "$work/driver"
cargo build --quiet --locked --manifest-path "$work/driver/Cargo.toml" --target-dir "$work/target"
driver=$work/target/debug/replay-rust

# Serves a recording on a free port and sets server_url to its base URL. Don't call it in $(...): the
# subshell would keep the server's PID from cleanup.
start_server() {
  local log=$work/server-$RANDOM.log url
  : >"$log"
  python3 conformance/replay_server.py "$1" --port 0 >"$log" 2>&1 &
  pids+=($!)
  for _ in $(seq 50); do
    if url=$(grep -o 'http://[^ ]*/v1' "$log"); then
      server_url=${url%/v1}
      return
    fi
    sleep 0.1
  done
  cat "$log" >&2
  echo "The replay server didn't start for $1." >&2
  return 1
}

if [ $# -gt 0 ]; then
  run=$(cd "$1" && pwd)
  start_server "$run"
  "$driver" --base "$server_url" --out "$run/replay_rust.json"
  exit
fi

# Replays a fixture folder and fails unless the driver exits with the given status and prints exactly
# the folder's expected-rust.txt, so a server or driver failure doesn't pass for a decoding failure.
check_fixture() {
  local dir=conformance/replay-testdata/$1 want=$2 status=0
  start_server "$dir"
  "$driver" --base "$server_url" >"$work/$1.log" 2>&1 || status=$?
  if [ "$status" -ne "$want" ] || ! diff -u "$dir/expected-rust.txt" "$work/$1.log" >&2; then
    echo "replay-rust must exit $want on $dir with the output in its expected-rust.txt; it exited $status." >&2
    exit 1
  fi
}

# Five operations decode, including a 204, a 404, a polled resource and an escaped path. The event
# stream's operation isn't in openapi-rust.json and the WebSocket isn't replayable, so both are skipped.
check_fixture good 0

# A createdAt that isn't a timestamp, a status the spec doesn't declare and an operation the client
# doesn't have must all fail. The JSON body served as text/plain decodes: progenitor's methods don't
# look at the content type.
check_fixture bad 1
echo "openapi-rust.json generates a Rust client that compiles and decodes the replayed fixtures."

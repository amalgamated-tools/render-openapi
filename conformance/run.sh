#!/usr/bin/env bash
# Record and check both workspaces in one go, with keys and IDs from .env:
#
#   RENDER_API_KEY, RENDER_CONFORMANCE_OWNER   the throwaway "conformance" workspace: write
#                                              scenarios, then a crawl, then teardown and sweep
#   RENDER_READ_API_KEY, RENDER_READ_OWNER     optional: a long-lived workspace, crawled read-only
#
#   conformance/run.sh            both (the read crawl is skipped if its variables aren't set)
#   conformance/run.sh writes     just the conformance workspace
#   conformance/run.sh reads      just the read-only workspace
#   conformance/run.sh --paid     also the paid scenarios (starter plan, billed by the minute),
#                                 and a kept Postgres, conformance-kept, billed every month
#                                 until it's deleted in the dashboard
#   conformance/run.sh --paid --failover
#                                 and a high-availability Postgres failover (a pro plan, billed
#                                 by the minute; deleted at the end of the run)
#
# Also available as `mise run conformance [writes|reads] [--paid]`. Each run is replayed through the Python
# SDK at ../../render/sdk (if present) and checked; reports land in conformance/out/<run-id>/.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

which=all
if [[ $# -gt 0 && "$1" != -* ]]; then which="$1"; shift; fi
case "$which" in all|writes|reads) ;; *) echo "usage: $0 [all|writes|reads] [--paid [--failover]]" >&2; exit 2 ;; esac
paid=()
for arg in "$@"; do
  case "$arg" in
    --paid) paid+=(--paid) ;;
    --failover) paid+=(--failover) ;;
    *) echo "usage: $0 [all|writes|reads] [--paid [--failover]]" >&2; exit 2 ;;
  esac
done

SDK="$ROOT/../../render/sdk"
# The random tail keeps two runs started in the same second from sharing an ID (record.py also
# refuses a folder that exists).
stamp="$(date -u +%Y%m%d-%H%M%S)-$(printf %04x $((RANDOM)))"
runs=()
status=0

if [[ "$which" != reads ]]; then
  uv run conformance/record.py --run-id "$stamp" ${paid[@]+"${paid[@]}"} || status=1
  runs+=("$stamp")
fi

if [[ "$which" != writes ]]; then
  if [[ -n "${RENDER_READ_API_KEY:-}" && -n "${RENDER_READ_OWNER:-}" ]]; then
    uv run conformance/record.py --reader --run-id "$stamp-reads" || status=1
    runs+=("$stamp-reads")
  elif [[ "$which" == reads ]]; then
    echo "set RENDER_READ_API_KEY and RENDER_READ_OWNER in .env" >&2
    exit 2
  else
    echo "== RENDER_READ_API_KEY / RENDER_READ_OWNER not set; skipping the read-only crawl"
  fi
fi

for run in "${runs[@]}"; do
  dir="conformance/out/$run"
  [[ -f "$dir/exchanges.jsonl" ]] || continue
  echo "== check $run"
  if [[ -d "$SDK/python" ]]; then
    uv run -q --with "$SDK/python" conformance/replay_python.py --sdk "$SDK" "$dir" || true
  fi
  uv run -q conformance/check.py "$dir" || status=1
done

exit "$status"

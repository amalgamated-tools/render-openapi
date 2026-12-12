#!/bin/bash
# Summarise how the spec changed: operations added and removed, by method and path.
# Usage: Scripts/spec-changes.sh <old openapi.json> <new openapi.json>
set -euo pipefail
ops() { jq -r '.paths | to_entries[] | .key as $p | .value | keys[]
  | select(. == "get" or . == "post" or . == "put" or . == "patch" or . == "delete")
  | "\(ascii_upcase) \($p)"' "$1" | sort; }
added=$(comm -13 <(ops "$1") <(ops "$2"))
removed=$(comm -23 <(ops "$1") <(ops "$2"))
list() { if [ -n "$1" ]; then sed 's/^/- `/; s/$/`/' <<<"$1"; else echo "None."; fi; }
echo "### Operations added"; echo; list "$added"; echo
echo "### Operations removed"; echo; list "$removed"

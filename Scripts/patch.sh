#!/bin/bash
# Apply every spec patch, in order, to an OpenAPI file in place.
#
# Usage: Scripts/patch.sh <openapi.json>
#
# Each step corrects one way Render's published spec differs from what the live API accepts or
# sends; the scripts' docstrings say what each fixes and how it was found.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SPEC="${1:?usage: patch.sh <openapi.json>}"

echo "==> Pretty-printing"
jq . "$SPEC" > "$SPEC.tmp" && mv "$SPEC.tmp" "$SPEC"

echo "==> Flattening intra-path \$ref pointers"
# Most generators only follow refs to a whole component (#/components/<kind>/<name>); the raw spec
# has hundreds into #/paths/... Swift's generator fails outright without this.
python3 "$DIR/flatten-path-refs.py" "$SPEC"

remaining=$(grep -c '#/paths/' "$SPEC" || true)
if [ "$remaining" != "0" ]; then
  echo "!!! $remaining unresolved #/paths/ refs remain — generators will fail" >&2
  exit 1
fi

echo "==> Dropping request bodies that declare no media type"
# POST /services/{serviceId}/cache/purge declares a body with an empty `content`; openapi-generator
# rejects the whole spec over it. The endpoint takes no body. See the script.
python3 "$DIR/empty-request-bodies.py" "$SPEC"

echo "==> Relaxing required for fields the API returns as null"
# The spec marks some fields required + non-nullable that the live API sends as null; without
# this the generated strict decoder rejects real responses. See the script for the field list.
python3 "$DIR/relax-nullable.py" "$SPEC"

echo "==> Widening enums the live API overruns"
# An enum value the spec doesn't list fails the whole response decode, and Render still runs
# resources on plans and versions it no longer documents. See the script for the value list.
python3 "$DIR/widen-enums.py" "$SPEC"

echo "==> Ordering undiscriminated oneOf members"
# service.serviceDetails has no discriminator, so the generated decoder takes the first member that
# decodes — which makes the spec's ordering decide correctness. See the script for the one pair
# (cron job vs background worker) where the spec's order is wrong.
python3 "$DIR/order-oneof.py" "$SPEC"

echo "==> Making event details free-form"
# `details` is an undiscriminated oneOf whose empty members match everything, so the generated
# decoder silently drops every field. A free-form object keeps them. See the script.
python3 "$DIR/freeform-event-details.py" "$SPEC"

echo "==> Making job status free text"
# A job status the spec doesn't list would fail the whole job list, and JobSummary already maps the
# raw string itself, treating unknown values as settled. See the script.
python3 "$DIR/freeform-job-status.py" "$SPEC"

echo "==> Making Postgres recovery status free text"
# Same failure as job status: a value the spec doesn't list would fail the whole response, and
# PostgresRecovery maps the raw string itself, treating unknown values as unavailable. See the script.
python3 "$DIR/freeform-recovery-status.py" "$SPEC"

echo "==> Making webhook responses decode what Render sends"
# A webhook with no filter comes back as `eventFilter: null`, and event types are an open set Render
# adds to. Either would fail the whole webhook list or delivery history. See the script.
python3 "$DIR/webhook-quirks.py" "$SPEC"

echo "==> Making member and audit log enums free text"
# Audit events, member roles and their statuses are lists Render grows; one new value would fail the
# whole audit log or member list. See the script.
python3 "$DIR/workspace-quirks.py" "$SPEC"

echo "==> Making maintenance run states free text"
# A run state the spec doesn't list would fail every run in the workspace. See the script.
python3 "$DIR/maintenance-quirks.py" "$SPEC"

echo "==> Letting an image deploy's commit be null"
# Image-backed services' deploys send "commit": null, which the spec doesn't allow. See the script.
python3 "$DIR/deploy-quirks.py" "$SPEC"

echo "==> Correcting the metrics endpoints the spec misdescribes"
# The filter endpoints reject a parameter the spec declares (and require one it deprecates),
# /metrics/filters/path can answer null, and the task-run metrics need an aggregation method the
# spec doesn't declare. See the script.
python3 "$DIR/metrics-quirks.py" "$SPEC"

echo "==> Letting empty workflow lists and a task run without results decode"
# GET /workflows, /workflowversions and /tasks send `null` instead of `[]` when there are none;
# GET /task-runs/{taskRunId} sends `"results": null` for failed, canceled and unfinished runs; the
# spec says each is an array. See the script.
python3 "$DIR/workflow-quirks.py" "$SPEC"

echo "==> Letting blueprint statuses, sync states and resource types be any string"
# Closed enums in the spec; one value Render adds later would fail a whole blueprint list, sync
# history or blueprint. See the script.
python3 "$DIR/blueprint-quirks.py" "$SPEC"

echo "==> Letting registry credential types and dedicated IP statuses and regions be any string"
# Closed enums in the spec; one value Render adds later would fail the whole list. See the script.
python3 "$DIR/registry-ip-quirks.py" "$SPEC"

echo "==> Letting build source runtimes and regions, and build statuses, be any string"
# Closed enums in the spec; one value Render adds later would fail the whole list. See the script.
python3 "$DIR/build-source-quirks.py" "$SPEC"

echo "==> Letting sandbox, execution, snapshot and build statuses and kinds be any string"
# Closed enums in the spec, on a new API; one value Render adds later would fail the whole list. See
# the script.
python3 "$DIR/sandbox-quirks.py" "$SPEC"

echo "==> Making the log and metrics stream responses decode what Render sends"
# The resource override list answers null rather than [] when empty, and the providers and
# send/drop settings are closed enums. See the script.
python3 "$DIR/stream-quirks.py" "$SPEC"

echo "==> Declaring response bodies the spec leaves out"
# The 404 for a missing metrics stream and the 201 for a new Postgres credential both carry JSON the
# spec doesn't declare, so generated clients don't decode it. See the script.
python3 "$DIR/response-bodies.py" "$SPEC"

echo "==> Fixing numeric query parameter types"
# The spec types every numeric query parameter as `number`, which the generator maps to Double or
# Float — and Render accepts neither serialization: it rejects `resolutionSeconds=60.0` outright, and
# a Float quantile prints as 0.949999988079071 rather than 0.95. See the script.
python3 "$DIR/number-params.py" "$SPEC"


# Conformance findings, 2026-12-13

What the conformance harness (`conformance/`) found when it called Render's live API, and how the
official Python SDK coped with the same responses. The harness and how to rerun it are described in
[`conformance/README.md`](../conformance/README.md). The running list of every known difference
between the API and its spec, with the fix for each, is in
[`api-accommodations.md`](api-accommodations.md). This page is a dated snapshot of one run.

## The runs

Two runs, both on 2026-12-13:

- **A throwaway workspace.** Write scenarios created env groups, webhooks, a project with
  environments, a registry credential, a static site, a Key Value instance and a Postgres database,
  all on free plans. A read crawl ran while they existed, then everything was deleted. The cleanup
  sweep found nothing left over. 133 operations were called.
- **A long-lived personal workspace, read-only.** A crawl with a read-only key, to reach
  older data the throwaway workspace can't have. 87 operations were called.

Each response was validated against Render's published spec (`upstream.json`) and against the
patched spec (`openapi.json`), and replayed through the official Python SDK's generated decoders
(render-oss/sdk at `6f30cb9e`, 2026-12-11).

| | Throwaway workspace | Read-only workspace |
|---|---|---|
| Matches Render's spec | 82 | 40 |
| Needs a patch, and the patch fixes it | 9 | 5 |
| Drift that clients handle in code (documented) | 2 | 0 |
| Patched, but this data didn't show the quirk ("possibly fixed") | 40 | 32 |
| Refused by the read-only key (403) | n/a | 10 |
| **New drift after patching** | **0** | **0** |

## Drift found or confirmed

### New in this run

These weren't known before. Each now has a patch and a row in `api-accommodations.md`.

| Operation | Spec says | Render sends | Patch |
|---|---|---|---|
| `GET /workflows`, `GET /workflowversions`, `GET /tasks` | an array | `null` when the workspace has none | `workflow-quirks.py` |
| `GET /logs/values` | an array | `null` when the window has no values | `stream-quirks.py` |
| `GET /metrics/filters/path` | an array | `null` for a service with no logs yet | `metrics-quirks.py` |

Two request-side mismatches also turned up. Neither has a patch:

- `GET /logs` and `GET /logs/values` declare `resource` optional, but a request with only `ownerId`
  gets `400 must specify at least one resource in filters`. Documented as client code.
- `GET /metrics/http-latency` declares `quantile` optional, but every request without it gets
  `400 required parameter [quantile] not present`, on every service in both workspaces. Documented
  as client code. The harness doesn't send `quantile` yet, so the endpoint's 200 response is still
  unchecked.

### Known, and still happening

These patches are still needed: the live API still sends what they fix.

| Operation | What Render sends | Patch |
|---|---|---|
| `GET /env-groups` | Each item wrapped as `{cursor, envGroup}`, not a bare env group | `envelope-env-groups.py` |
| `GET /metrics/bandwidth-sources` | The usual array of series, not the `{data: [...]}` object the spec describes | `metrics-quirks.py` |
| `GET /logs/streams/resource` | `null` when there are no streams | `stream-quirks.py` |
| `GET /webhooks`, `GET /webhooks/{id}` | `eventFilter: null` for a webhook that gets every event | `webhook-quirks.py` |
| `GET /events/{id}` | Event `details` without fields the spec marks required | `freeform-event-details.py` |
| `DELETE /env-groups/{id}/services/{serviceId}` | `200`, not the declared `204` | Client code |
| `PUT /services/{id}/secret-files/{name}` | `200`, not the declared `201` | Client code |

### A server error

`DELETE /environments/{id}` on a project's last remaining environment returned
`500 internal server error`. Deleting the project right after succeeded, and took the environment
with it. A refusal should be a 4xx. It has been reported to Render. The projects scenario keeps
making this call so the next run shows whether it's still happening.

### "Possibly fixed" doesn't mean fixed

40 and 32 operations passed Render's unpatched spec even though a patch touches them. That only
means these workspaces didn't contain the odd values the patches are for: legacy plans, unusual
enum values, `null`s on rarely-set fields. The throwaway workspace is new by design, and the
read-only one happened to have no env groups. No patch should be removed on this evidence. One is a
candidate only once a workspace that has the legacy data passes without it.

## The official Python SDK

The SDK is generated from Render's unpatched spec, so every drift above that touches a response
shape or status code breaks it. Replaying the recorded responses through its decoders, these
operations failed:

| Operation | Error | When it happens |
|---|---|---|
| `GET /env-groups` | `KeyError: 'id'` | Any workspace with at least one env group |
| `GET /metrics/bandwidth-sources` | `ValueError: dictionary update sequence element #0 has length 3; 2 is required` | Any service with bandwidth data |
| `GET /webhooks`, `GET /webhooks/{id}` | `TypeError: 'NoneType' object is not iterable` | Any webhook with no event filter |
| `GET /workflows`, `GET /workflowversions`, `GET /tasks` | `TypeError: 'NoneType' object is not iterable` | A workspace with no workflows |
| `GET /logs/streams/resource` | `TypeError: 'NoneType' object is not iterable` | No resource log streams configured |
| `DELETE /env-groups/{id}/services/{serviceId}` | `UnexpectedStatus: Unexpected status code: 200` | Every call, with `raise_on_unexpected_status=True` |
| `PUT /services/{id}/secret-files/{name}` | `UnexpectedStatus: Unexpected status code: 200` | Every call, with `raise_on_unexpected_status=True` |

The first five are the serious ones: a common call raises on ordinary data, and the caller can't
work around it short of bypassing the decoder. Listing env groups and listing webhooks fail for most
real workspaces. The two status-code failures only raise when the client is created with
`raise_on_unexpected_status=True`. Otherwise the call returns no parsed body, and the write itself
has succeeded.

`GET /logs/values` and `GET /metrics/filters/path` also return `null`, but the SDK's decoder
happened to accept it there.

The read-only run also had `UnexpectedStatus: 403` on nine Postgres and build-source operations.
That comes from the key's scope, not from drift. Those operations don't declare a 403, which is a
small spec gap.

The fix for all of these is upstream: the patches in `Scripts/` describe what Render actually sends,
and a generator run from `openapi.json` instead of `upstream.json` decodes every response above.

## Not covered by these runs

- Of the static site steps, cancelling a deploy, the deploy list, events, suspend and resume didn't
  run. A harness bug stopped the scenario first. It's fixed, but hasn't run live yet.
- `GET /metrics/http-latency`, for the `quantile` reason above.
- Anything that costs money (paid plans, disks, custom domains, scaling), anything streaming, and
  anything that needs a resource the scenarios don't create: blueprints, workflows and sandboxes
  were only read, in the long-lived workspace.
- The Go and Swift SDKs. Only the Python decoders were replayed.

# Conformance findings, 2026-12-13

What the conformance harness (`conformance/`) found when it called Render's live API, and how the
official Python SDK coped with the same responses. The harness and how to rerun it are described in
[`conformance/README.md`](../conformance/README.md). The running list of every known difference
between the API and its spec, with the fix for each, is in
[`api-accommodations.md`](api-accommodations.md). This page is a dated snapshot. It describes the
latest run (`20261213-024449`), and says where an earlier run the same day differed.

## The runs

- **A throwaway workspace.** Write scenarios created env groups, webhooks, a project with
  environments, a registry credential, a static site, a Key Value instance and a Postgres database,
  all on free plans. A read crawl ran while they existed, then everything was deleted. The cleanup
  sweep found nothing left over. 145 operations were called.
- **A long-lived personal workspace, read-only.** A crawl with a read-only key, to reach
  older data the throwaway workspace can't have. 98 operations were called.

Each response was validated against Render's published spec (`upstream.json`) and against the
patched spec (`openapi.json`), and replayed through the official Python SDK's generated decoders
(render-oss/sdk at `6f30cb9e`, 2026-12-11).

| | Throwaway workspace | Read-only workspace |
|---|---|---|
| Matches Render's spec | 99 | 49 |
| Needs a patch, and the patch fixes it | 9 | 5 |
| Drift that clients handle in code (documented) | 2 | 0 |
| Patched, but this data didn't show the quirk ("possibly fixed") | 35 | 34 |
| Refused by the read-only key (403) | n/a | 10 |
| **New drift after patching** | **0** | **0** |

The earlier run that day called 133 and 87 operations. The latest run reached more because the
crawl now waits for an ID that a later list supplies (the nine Postgres metrics, blueprints and
blueprint syncs), because the static site scenario ran to the end, and because it sends `quantile`
to `GET /metrics/http-latency`.

## Every difference seen

All of these are also in `api-accommodations.md`, with the patch or client code for each.

### Response bodies that are `null` instead of a list

| Operation | Spec says | Render sends | Seen | Patch |
|---|---|---|---|---|
| `GET /workflows`, `GET /workflowversions`, `GET /tasks` | an array | `null` when the workspace has none | Throwaway workspace | `workflow-quirks.py` |
| `GET /logs/values` | an array | `null` when the window has no values | Both | `stream-quirks.py` |
| `GET /logs/streams/resource` | an array | `null` when there are no streams | Both | `stream-quirks.py` |
| `GET /metrics/filters/path` | an array | `null` for a service with no logs yet | Throwaway workspace | `metrics-quirks.py` |
| `GET /webhooks`, `GET /webhooks/{id}` → `eventFilter` | an array | `null` for a webhook that gets every event | Read-only workspace | `webhook-quirks.py` |

`GET /task-runs`, `GET /flows` and `GET /flow-runs` send `[]` on the same empty workspace, so the
`null`s aren't deliberate.

### Wrong response shapes

| Operation | Spec says | Render sends | Seen | Patch |
|---|---|---|---|---|
| `GET /env-groups` | A bare array of env groups | Each item wrapped as `{cursor, envGroup}`, like every other list | Throwaway workspace | `envelope-env-groups.py` |
| `GET /metrics/bandwidth-sources` | `{data: [...]}` | The usual array of series (`[]` when there's no traffic) | Both | `metrics-quirks.py` |
| `GET /events/{id}` | Event `details` matching one of about 70 schemas | `details` without fields some of those schemas require, such as `workflowVersionId` | Throwaway workspace | `freeform-event-details.py` |
| `POST /services/{id}/headers` | `{"headers": header}` | The bare header object | Throwaway workspace | Client code |
| `PATCH /services/{id}/routes/{routeId}` | `{"headers": route}` | The bare route object | Throwaway workspace | Client code |

The checker can't flag the last two: the spec doesn't mark `headers` required, so a bare object
validates as an object with no `headers` key. The recorded bodies show they're still bare. The
Python SDK decodes both "successfully" into an empty result, so the caller silently gets nothing.

### Wrong status codes

| Operation | Spec | Render | Seen |
|---|---|---|---|
| `DELETE /env-groups/{id}/services/{serviceId}` | `204` | `200` | Throwaway workspace |
| `PUT /services/{id}/secret-files/{name}` | `201` | `200` | Throwaway workspace |
| `DELETE /environments/{id}` on a project's last environment | a 4xx, or success | `500 internal server error` | Throwaway workspace, both runs |

Deleting the project right after the `500` succeeded and took the environment with it. A refusal
should be a 4xx. It has been reported to Render.

The secret-file `PUT` used to return an env-var shape (`{key, value}`). It now returns a secret
file (`{name, content}`), so only the status code is still wrong.

### Parameters the spec gets wrong

| Operation | Spec | Render |
|---|---|---|
| `GET /logs`, `GET /logs/values` | `resource` optional | `400 must specify at least one resource in filters` without one |
| `GET /metrics/http-latency` | `quantile` optional | `400 required parameter [quantile] not present` without one |

With `quantile`, `GET /metrics/http-latency` returned `200` and the body matched the spec.

### Errors the spec doesn't declare

The read-only key was refused (`403`) on `GET /build-sources` and on eight Postgres operations
(`connection-info`, `credentials`, `export` and the four `query/*` endpoints). None of them declares
a `403`. That's the key's scope working as intended, but a generated client treats an undeclared
status as unexpected rather than as a permissions error. `GET /services/{id}/env-vars` and
`/secret-files` were refused too, and they do declare `403`.

Both workspaces answered `404` on `GET /logs/streams/owner/{ownerId}` and
`GET /metrics-stream/{ownerId}`. The spec allows this. It means no stream is set up.

## Confirmed working

These were exercised for the first time in the latest run and matched the spec:

- The static site lifecycle: create, trigger a deploy, cancel it (`200`), list deploys and events,
  suspend and resume (`202`), env vars, secret files, headers, routes, linking an env group, delete.
- The nine Postgres metrics (`active-connections`, `postgres-load`, `replication-lag`, the three
  replication-slot metrics, `database-size` and both transaction-ID-exhaustion metrics).
- `GET /blueprints/{id}` and `GET /blueprints/{id}/syncs`.
- `GET /metrics/http-latency`, with `quantile`.

## "Possibly fixed" doesn't mean fixed

35 and 34 operations passed Render's unpatched spec even though a patch touches them. That only
means these workspaces didn't contain the odd values the patches are for: legacy plans, unusual
enum values, `null`s on rarely-set fields. The throwaway workspace is new by design. No patch
should be removed on this evidence. One is a candidate only once a workspace that has the legacy
data passes without it.

## The official Python SDK

The SDK is generated from Render's unpatched spec, so drift that touches a response shape or status
code breaks it. Replaying the recorded responses through its decoders, these operations failed in
the latest run:

| Operation | Error | When it happens |
|---|---|---|
| `GET /env-groups` | `KeyError: 'id'` | Any workspace with at least one env group |
| `GET /metrics/bandwidth-sources` | `ValueError: dictionary update sequence element #0 has length 3; 2 is required` | Any service with bandwidth data |
| `GET /webhooks`, `GET /webhooks/{id}` | `TypeError: 'NoneType' object is not iterable` | Any webhook with no event filter |
| `GET /workflows`, `GET /workflowversions`, `GET /tasks` | `TypeError: 'NoneType' object is not iterable` | A workspace with no workflows |
| `GET /logs/streams/resource` | `TypeError: 'NoneType' object is not iterable` | No resource log streams configured |
| `DELETE /env-groups/{id}/services/{serviceId}` | `UnexpectedStatus: Unexpected status code: 200` | Every call, with `raise_on_unexpected_status=True` |
| `PUT /services/{id}/secret-files/{name}` | `UnexpectedStatus: Unexpected status code: 200` | Every call, with `raise_on_unexpected_status=True` |
| The nine operations refused by the read-only key | `UnexpectedStatus: Unexpected status code: 403` | A key without access, with `raise_on_unexpected_status=True` |

The first five are the serious ones: a common call raises on ordinary data, and the caller can't
work around it short of bypassing the decoder. Listing env groups and listing webhooks fail for most
real workspaces. `GET /metrics/bandwidth-sources` decodes when the list is empty (`[]`, as in the
read-only workspace) and fails once there is traffic.

These don't raise, but return the wrong thing:

- `POST /services/{id}/headers` and `PATCH /services/{id}/routes/{routeId}` decode to an empty
  object, because the SDK looks for a `headers` key that isn't there.
- `GET /logs/values` and `GET /metrics/filters/path` return `null`, which the decoder happens to
  accept.

The status-code failures only raise when the client is created with
`raise_on_unexpected_status=True`. Otherwise the call returns no parsed body. For the two writes,
the write itself has succeeded.

The fix for all of these is upstream: the patches in `Scripts/` describe what Render actually sends,
and a generator run from `openapi.json` instead of `upstream.json` decodes every response above
except the headers and route bodies, which need client code.

## Not covered

- Anything that costs money (paid plans, disks, custom domains, scaling), anything streaming, and
  anything that needs a resource the scenarios don't create: blueprints, workflows and sandboxes
  were only read, in the long-lived workspace.
- Legacy data: the throwaway workspace has none, so "possibly fixed" can't become "fixed" from
  these runs.
- Retries after more than one consecutive `429`. The run saw three single `429`s, each cleared
  after one retry.
- The Go and Swift SDKs. Only the Python decoders were replayed.

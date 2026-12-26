# Conformance findings, 2026-12-13

What the conformance harness (`conformance/`) found when it called Render's live API, and how the
official Python SDK coped with the same responses. The harness and how to rerun it are described in
[`conformance/README.md`](../conformance/README.md). The running list of every known difference
between the API and its spec, with the fix for each, is in
[`api-accommodations.md`](api-accommodations.md). This page is a dated snapshot. It describes the
latest runs (`20261213-193442-417a` for writes, `20261213-193442-417a-reads` for reads), and says
where an earlier run the same day differed.

Since this snapshot, the spec Render published on 2026-12-14 fixed the `GET /env-groups` and
`GET /metrics/bandwidth-sources` shapes, the snapshot list's status and the
`GET /metrics/filters/path` parameters. `envelope-env-groups.py` and `disk-quirks.py`, named
below, have been removed; `api-accommodations.md` has the details.
The spec published on 2026-12-15 fixed the status codes listed under
[Wrong status codes](#wrong-status-codes).

## The runs

- **A throwaway workspace.** Write scenarios created env groups, webhooks, a project with
  environments, a registry credential, a static site with a custom domain, a Node web service, a
  Key Value instance and a Postgres database on free plans, plus (with `--paid`) a starter-plan
  web service from the nginx image and a starter-plan cron job. It also changed the workspace's
  notification settings and put them back. A read crawl ran while they existed, then everything was
  deleted. The cleanup sweep found nothing left over. 203 operations were called.
- **A long-lived personal workspace, read-only.** A crawl with a read-only key, to reach
  older data the throwaway workspace can't have. 98 operations were called.

Each response was validated against Render's published spec (`upstream.json`) and against the
patched spec (`openapi.json`), and replayed through the official Python SDK's generated decoders
(render-oss/sdk at `c01c4f6a`, 2026-12-12).

| | Throwaway workspace | Read-only workspace |
|---|---|---|
| Matches Render's spec | 110 | 26 |
| Needs a patch, and the patch fixes it | 13 | 5 |
| Drift that clients handle in code (documented) | 8 | 0 |
| Patched, but only failures were seen ("success not seen") | 4 | 2 |
| Patched, but this data didn't show the quirk ("possibly fixed") | 68 | 55 |
| Refused by the key (403) | 0 | 10 |
| **New drift after patching** | **0** | **0** |

These counts are from re-checking both runs after a checker fix. The checker hadn't been
attributing patches to a path's shared parameters (`number-params.py` and `metrics-quirks.py`
change them on the `/metrics` paths), so it counted 21 and 23 of these operations as matching
rather than "possibly fixed". Nothing moved in or out of new drift.

Earlier write runs that day called 133, 145 and 175 operations. The 175-operation run added the
`workspace` and `web_service` scenarios and extended the static site, Key Value and Postgres ones;
its one refusal was `POST /build-sources`, because the conformance key didn't have the
`buildsources.read_write` scope yet. The dashboard only offers that scope to workspaces with the
`artifact_reuse` feature flag. A run of just `web_service` (`20261213-191007-6462`), with the scope
added, covered build sources: create, update, env vars, secret files, linking an env group and a
service, and a build. The latest run added the two `--paid` scenarios.

Later single-scenario runs covered sandboxes (`20261213-211920-2874`, which created the kept
sandbox group, and `20261213-212403-7398`) and workflows (`20261213-214753-d1e6` and
`20261213-220256-18be`). None had new drift after patching; the workflow run surfaced
`attempts[].results: null`, now patched.

A run of just `web_service` (`20261213-221719-ws4800`) covered `GET /logs/subscribe`: the
WebSocket opened with a `101` and sent five of the new service's build log lines, each matching
the spec's log entry schema. A paid run of just `workflows` (`20261213-222758-wf23761`) covered
`GET /task-runs/events`: opened after the scenario's two task runs had finished, it answered `200`
with one `task.completed` event per run, carrying its final status (`completed` and `canceled`),
and then closed, as `docs/api-accommodations.md` describes. Neither run had new drift.

A paid run of just `disk_restore` (`20261214-051255-dr17805`) covered
`POST /disks/{id}/snapshots/restore`. The kept disk, created on 2026-12-13 and suspended since,
had one snapshot from 2026-12-14 00:09 UTC, so Render snapshotted it while its service was
suspended. The restore answered `200` with the disk, recorded a `disk_snapshot_restored` event and
brought up a new instance, and the service was suspended again. The run had no new drift. The
listed `snapshotKey` is encrypted afresh on every read, so the same snapshot has a different key
each time it's listed.

A run of just `members` (`20261214-062319-mb15193`) covered `PATCH /owners/{id}/members/{userId}`,
on a second account invited to the workspace by hand. It changed the member's role from
`WORKSPACE_CONTRIBUTOR` to `WORKSPACE_VIEWER`, saw the change in the member list, and put it back.
Both updates answered `200` with the member, and the run had no new drift. A second run with
`--remove-member` (`20261214-183056-mr14424`) did the same role change, then covered
`DELETE /owners/{id}/members/{userId}`: Render answered `204`, and the member was gone from the
list. The API can't invite a member, so the account has to be invited again from the dashboard
before `members` runs again.

Runs of just `workspace` (`20261214-191140-ws8406`, `20261214-191214-ws2099`) covered the
workspace log and metrics streams, sent to receivers that Render can reach instead of placeholder
endpoints. Each stream was set, read, and deleted before the scenario ended, and a read afterwards
got `404`. The runs had no new drift. They showed two things the spec doesn't say: Render refuses to
create a metrics stream without a `token`, which the spec makes optional, and updating the log
stream with only `preview` clears its endpoint.

### Coverage across every run

Of the 275 operations in `openapi.json`, 273 have had at least one successful response in some
run: a `2xx`, or for `GET /logs/subscribe` the WebSocket's `101`. The other 2 are maintenance
update and trigger, which have never been called: they need a maintenance run that only Render can
schedule.

The 3 paid Postgres operations were covered on 2026-12-14 with `--paid --failover`:

- **Export:** `POST /postgres/{id}/export` answers `202` on the kept `basic_256mb` database. In the
  first run (`20261214-200744-pg14395`) the export list stayed empty for the whole 15-minute wait.
  In `20261214-203133-pg32116` a new export was listed within the run.
- **Recovery:** `GET /recovery` only gives the earliest restore point (`startsAt`). Render's latest
  point can lag well behind the present: in `20261214-202646-pg32237`, a restore to 2 minutes ago
  got `400` because the latest point was still 20:19 UTC. Restoring to `startsAt` worked in
  `20261214-203133-pg32116`.
- **Failover:** on a new `pro_4gb` high-availability database, the first failover right after it
  became `available` got `500 internal server error`. In `20261214-202646-pg32237` the retry a
  minute later got `202`, and the database was `available` again afterwards. Nothing in the API
  shows whether the standby is ready.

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
| `POST /blueprints/validate` → `plan.databases`, `keyValue`, `envGroups`, `workflows` | an array | `null` for each kind the Blueprint creates none of | Throwaway workspace | `blueprint-quirks.py` |

`GET /task-runs`, `GET /flows` and `GET /flow-runs` send `[]` on the same empty workspace, so the
`null`s aren't deliberate.

### Wrong response shapes

| Operation | Spec says | Render sends | Seen | Patch |
|---|---|---|---|---|
| `GET /env-groups` | A bare array of env groups | Each item wrapped as `{cursor, envGroup}`, like every other list | Throwaway workspace | `envelope-env-groups.py` |
| `GET /metrics/bandwidth-sources` | `{data: [...]}` | The usual array of series (`[]` when there's no traffic) | Both | `metrics-quirks.py` |
| `GET /services/{id}/events` | Event `type` from a 44-value enum | `edge_cache_purged`, which only `GET /events/{id}`'s 69-value enum lists | Throwaway workspace | `freeform-event-details.py` |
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
| `POST /services/{id}/cache/purge` | `202` | `200`, empty body | Throwaway workspace |
| `POST /postgres/{id}/credentials` | `202` at the time, now `201` | `201`, body `{}` | Throwaway workspace. `response-bodies.py` declares the body |
| `PUT /build-sources/{id}/secret-files/{name}` | `201` | `200` | Throwaway workspace |
| `DELETE /build-sources/{id}` while a service is connected | not declared | `409` | Throwaway workspace |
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
| `PUT /metrics-stream/{ownerId}` | `token` optional | `400 token is required when creating a metric stream` without one |

With `quantile`, `GET /metrics/http-latency` returned `200` and the body matched the spec.

### Errors the spec doesn't declare

The read-only key was refused (`403`) on `GET /build-sources` and on eight Postgres operations
(`connection-info`, `credentials`, `export` and the four `query/*` endpoints). None of them declares
a `403`. That's the key's scope working as intended, but a generated client treats an undeclared
status as unexpected rather than as a permissions error. `GET /services/{id}/env-vars` and
`/secret-files` were refused too, and they do declare `403`.

Both workspaces answered `404` on `GET /logs/streams/owner/{ownerId}` and
`GET /metrics-stream/{ownerId}`. The spec allows this. It means no stream is set up.
The metrics stream's `404` carries an error body the spec doesn't declare; `response-bodies.py` adds it.

`PUT /logs/streams/owner/{ownerId}` replaces the stream rather than updating it: a body with only
`preview` answered `200` with `endpoint: ""`, and a read afterwards still had the endpoint empty.
The spec requires only `preview` and calls the operation an update.

## Confirmed working

These were exercised for the first time in the latest runs and matched the spec:

- Workspace notification settings (read, change, restore) and Blueprint validation, for a valid
  and an invalid Blueprint (apart from the `null` plan lists).
- A free web service: create, a second deploy, rollback, restart, instances.
- Static site custom domains (create, verify, delete), its notification and log stream overrides.
- Key Value suspend and resume, and every deprecated `/redis` alias, including `POST /redis`.
- Postgres database user create, restart, suspend and resume.
- With `--paid`: an image-backed starter service's preview, a deploy canceled in flight, service
  suspend and resume, scaling to 2 instances and back, autoscaling set and removed, a one-off job
  started and canceled. A cron job's run triggered and canceled. Deleting the parent service also
  deletes its preview (the preview's own delete then gets `404`).
- Disks, in a follow-up run of just `paid_service` (`20261213-195649-1b8a`): create (`201`), list,
  retrieve, rename, list snapshots and delete. The first attempt got
  `400 cannot add disk while there are pending deploys`, right after resume and scaling; the
  scenario now waits for in-flight deploys first. The snapshot list still answers `200`, not the
  spec's `201` (`disk-quirks.py`).

- The static site lifecycle: create, trigger a deploy, cancel it (`200`), list deploys and events,
  suspend and resume (`202`), env vars, secret files, headers, routes, linking an env group, delete.
- The nine Postgres metrics (`active-connections`, `postgres-load`, `replication-lag`, the three
  replication-slot metrics, `database-size` and both transaction-ID-exhaustion metrics).
- `GET /blueprints/{id}` and `GET /blueprints/{id}/syncs`.
- Blueprint update and disconnect, in a run of just `blueprints` (`20261213-200952-bp5548`). The
  scenario creates a draft Blueprint through `POST /blueprints`, which Render serves but the spec
  leaves out. Its first sync waits for approval, so nothing deploys. Rename (`PATCH`, `200`) and
  disconnect (`DELETE`, `204`) both matched the spec, and the draft's sync list was empty.
- `GET /metrics/http-latency`, with `quantile`.

## "Possibly fixed" doesn't mean fixed

68 and 55 operations passed Render's unpatched spec even though a patch touches them. That only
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
| `GET /services/{id}/deploys`, `GET /services/{id}/deploys/{deployId}`, `POST /services/{id}/deploys`, `POST /services/{id}/deploys/{deployId}/cancel` | `TypeError: 'NoneType' object is not iterable` | Any deploy of an image-backed service (`commit: null`) |
| `GET /services/{id}/events` | `ValueError: 'edge_cache_purged' is not a valid ServiceEventType` | Any service whose cache was purged in the window (seen in the 175-operation run) |
| `GET /logs/streams/resource` | `TypeError: 'NoneType' object is not iterable` | No resource log streams configured |
| `DELETE /env-groups/{id}/services/{serviceId}` | `UnexpectedStatus: Unexpected status code: 200` | Every call, with `raise_on_unexpected_status=True` |
| `PUT /services/{id}/secret-files/{name}` | `UnexpectedStatus: Unexpected status code: 200` | Every call, with `raise_on_unexpected_status=True` |
| `POST /services/{id}/cache/purge` | `UnexpectedStatus: Unexpected status code: 200` | Every call, with `raise_on_unexpected_status=True` |
| `POST /postgres/{id}/credentials` | `UnexpectedStatus: Unexpected status code: 201` | Every call, with `raise_on_unexpected_status=True` |
| `DELETE /postgres/{id}/credentials/{username}` | `UnexpectedStatus: Unexpected status code: 204` | Every call, with `raise_on_unexpected_status=True` |
| `POST /services/{id}/preview` | `UnexpectedStatus: Unexpected status code: 201` | Every call, with `raise_on_unexpected_status=True` |
| The nine operations refused by the read-only key | `UnexpectedStatus: Unexpected status code: 403` | A key without access, with `raise_on_unexpected_status=True` |

The first seven are the serious ones: a common call raises on ordinary data, and the caller can't
work around it short of bypassing the decoder. Listing env groups and listing webhooks fail for most
real workspaces. `GET /metrics/bandwidth-sources` decodes when the list is empty (`[]`, as in the
read-only workspace) and fails once there is traffic.

These don't raise, but return the wrong thing:

- `POST /services/{id}/headers` and `PATCH /services/{id}/routes/{routeId}` decode to an empty
  object, because the SDK looks for a `headers` key that isn't there.
- `GET /logs/values` and `GET /metrics/filters/path` return `null`, which the decoder happens to
  accept.

The status-code failures only raise when the client is created with
`raise_on_unexpected_status=True`. Otherwise the call returns no parsed body. For the six writes,
the write itself has succeeded.

The fix for all of these is upstream: the patches in `Scripts/` describe what Render actually sends,
and a generator run from `openapi.json` instead of `upstream.json` decodes every response above
except the headers and route bodies, which need client code.

## Not covered

- Paid Key Value, and anything that needs a resource the scenarios don't create: workflows and
  sandboxes were only read, in the long-lived workspace. Free plans refused `scale` and the web
  service's `cache/purge`. Paid Postgres is covered only by `postgres_kept` and
  `postgres_failover`, not by the other Postgres scenarios.
- Legacy data: the throwaway workspace has none, so "possibly fixed" can't become "fixed" from
  these runs.
- Retries after more than one consecutive `429`. The run saw three single `429`s, each cleared
  after one retry.
- The Go and Swift SDKs. Only the Python decoders were replayed.

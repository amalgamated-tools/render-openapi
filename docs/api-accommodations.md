# Where Render's API differs from its spec

> **Unofficial.** This project is not made, endorsed or supported by Render. For Render's official
> SDKs (currently TypeScript and Python), see [render-oss/sdk](https://github.com/render-oss/sdk).

This is a language-neutral list of every known difference between Render's published OpenAPI spec
and what the live API at `https://api.render.com/v1` accepts and returns, and what a client has to
do about each one. It applies to any SDK, whatever the language or generator.

Each entry says what the spec claims, what the API does, and what to do. Where `openapi.json` in this
repo addresses it, the entry names the patch in `Scripts/`. If you generate from `openapi.json`,
those patches are already applied, though some generators still need the extra handling noted
beside an entry. Entries marked **Client code** need handling outside the patched spec,
either because no patch exists yet or because OpenAPI can't fully express the behaviour.

The **Live** date is the most recent check against the real API. Entries dated 2026-08 and 2026-11
were measured against real workspaces; the ones marked 2026-12-12 were re-checked read-only that
day. Entries read from the spec or Render's behaviour without a live test say so. When Render fixes
one, the patch should be deleted rather than left in place, so a later change in the API isn't
hidden.

## Contents

- [General rules for any client](#general-rules-for-any-client)
- [A. Required fields that come back null or missing](#a-required-fields-that-come-back-null-or-missing)
- [B. Enum values the API sends but the spec doesn't list](#b-enum-values-the-api-sends-but-the-spec-doesnt-list)
- [C. Closed enums that should be open](#c-closed-enums-that-should-be-open)
- [D. Wrong response shapes](#d-wrong-response-shapes)
- [E. Wrong status codes](#e-wrong-status-codes)
- [F. Parameters the API rejects or needs](#f-parameters-the-api-rejects-or-needs)
- [G. Unions without a discriminator](#g-unions-without-a-discriminator)
- [H. Spec structure that breaks generators](#h-spec-structure-that-breaks-generators)
- [I. Behaviour the spec doesn't describe](#i-behaviour-the-spec-doesnt-describe)

## General rules for any client

These follow from the entries below. An SDK that does all of them is robust to most of the list,
including problems not found yet.

1. **Decode leniently.** Most generated clients decode a whole response before handing any of it
   back, so one bad item fails a whole list. Treat a required field that's `null` or missing as
   absent, and don't fail on unknown keys.
2. **Treat response enums as open.** Map unknown values to an "unknown, here's the raw string" case
   instead of failing. Keep the closed enum for request bodies, where it helps callers.
3. **Accept any 2xx as success** for writes whose body you don't need. Several operations
   return a different 2xx from the one documented (section E).
4. **Send integers as integers.** Several query parameters typed `number` are parsed as integers,
   so `60.0` is rejected where `60` works.
5. **Parse timestamps with up to 6 fractional digits.** Every `createdAt`/`updatedAt` has microsecond
   precision (`2026-08-11T19:59:22.275356Z`). Many default ISO-8601 parsers accept at most 3 and
   fail on every response.
6. **Pick union members by the parent's `type` field**, not by trying each member in turn
   (section G).

## A. Required fields that come back null or missing

The spec marks these required and non-nullable. A strict decoder fails the whole response on them.

| Schema and field | API sends | Live | Fix |
|---|---|---|---|
| `buildFilter.paths`, `buildFilter.ignoredPaths` | `null` when only one side of the filter is set | 2026-08: `ignoredPaths` was `null` on 66 of 190 services | `relax-nullable.py` |
| `webServiceDetails.openPorts`, `privateServiceDetails.openPorts` | `null` on free-plan services | 2026-08 | `relax-nullable.py` |
| `postgres.ipAllowList`, `postgresDetail.ipAllowList`, `keyValue.ipAllowList`, `keyValueDetail.ipAllowList` | `null` when external access is off | 2026-12-12: now `[]`, so this looks fixed | `relax-nullable.py` |
| `GET /logs` → `logs` | `null` when the window has no entries | 2026-12-12: now `[]`, so this looks fixed | `relax-nullable.py` |
| `GET /task-runs/{id}` → `results` | `null` for any run that returned nothing: failed, canceled, pending or running | 2026-11; Render merged a server fix on 2026-12-14 (`api` PR #41674), not checked live since | `workflow-quirks.py` |
| `POST /task-runs` → `results` | `null` on the new run, which is always pending | 2026-12-13 and 2026-12-14: all 10 successful creates the harness recorded; not checked since #41674 | `workflow-quirks.py` |
| `GET /task-runs/{id}` → `attempts[].results` | `null` on every attempt, even on a completed run whose top-level `results` holds the value | 2026-12-13: a completed `square(7)` run (top-level `[49]`) and a canceled `wait` run | `workflow-quirks.py` |
| Webhook `eventFilter` | `null` when the webhook gets every event | 2026-12-15: no longer `null`, including the 2 older webhooks in the long-lived workspace that used to return it, so this looks fixed | `webhook-quirks.py` |
| `GET /logs/streams/resource` (the whole body) | `null` instead of `[]` when nothing matches | 2026-12-15: now `[]`, so this looks fixed | `stream-quirks.py` |
| `GET /logs/values` (the whole body) | `null` instead of `[]` when the window has no values | 2026-12-15: still `null` | `stream-quirks.py` |
| `GET /metrics/filters/path` (the whole body) | `null` instead of `[]` for a service with no logs yet | 2026-12-15: still `null` | `metrics-quirks.py` |
| `POST /blueprints/validate` → `plan.services`, `plan.databases`, `plan.keyValue`, `plan.envGroups`, `plan.workflows` | `null` instead of `[]` for each kind the Blueprint creates none of | 2026-12-13: a Blueprint with one service got `null` for the other four; 2026-12-15: still `null` | `blueprint-quirks.py` |
| `POST /build-sources/{id}/builds` → `queuedServices` | Missing. The spec added it, as required, on 2026-12-14. | 2026-12-15: missing from a `201` that had `deploys` and `skippedServices` | `build-source-quirks.py` |
| Deploy `commit` (every deploy endpoint) | `null` on an image-backed service's deploys, beside an `image` object. The spec has it optional but not nullable. | 2026-12-13: every deploy of an nginx image service | `deploy-quirks.py` (marks it `nullable`) |
| `GET /workflows`, `GET /workflowversions`, `GET /tasks` (the whole body) | `null` instead of `[]` when the workspace has none | 2026-12-12; 2026-12-13: `null` on an empty workspace (`/task-runs`, `/flows`, `/flow-runs` send `[]`); 2026-12-15: `GET /workflows` now sends `[]`, the other two still `null` | `workflow-quirks.py` |

For object properties, these patches drop the field from `required` without marking it `nullable`,
except task-run `results`, which `workflow-quirks.py` also marks `nullable`. Many generators decode
a missing property and an explicit `null` the same way, and that's all the others need. If your
generator or validator tells them apart, also allow `null` for those properties.

`GET /logs/streams/resource`, `GET /logs/values`, `GET /metrics/filters/path`, `GET /workflows`,
`GET /workflowversions` and `GET /tasks` are different: the whole response body can be JSON `null`,
so `stream-quirks.py`, `metrics-quirks.py` and `workflow-quirks.py` mark the response itself
`nullable`. Treat a `null` body as an empty list.

Since fixed in the spec (checked against `upstream.json` on 2026-12-12): three schemas used to list
a property in `required` without defining it, so generators silently dropped it.

- `postgresDetail.project`. The spec no longer requires it, and the API still doesn't send it. The
  `project` entry in `relax-nullable.py` did nothing after that, so it was removed on 2026-12-14.
- `serviceEventWithCursor.cursor`. It's now defined and required, so generated clients can page
  `GET /services/{id}/events` with cursors like any other list.
- The metrics datapoint's `unit`. Datapoints now require only `timestamp` and `value`; the unit is
  on the series.

## B. Enum values the API sends but the spec doesn't list

The spec's enums list only what Render offers today, but resources created earlier keep their old
values.

| Enum | Missing value | Live | Fix |
|---|---|---|---|
| `postgresPlans` (on `postgres.plan` and `postgresDetail.plan`) | `starter_legacy`, and possibly other legacy plan codes | 2026-08: one database on this plan failed a list of 42 | `widen-enums.py` |
| `postgresVersion` | `"10"` (versions Render no longer offers for new databases) | 2026-08 | `widen-enums.py` |
| Service event `type` on `GET /services/{id}/events` | `edge_cache_purged`, and every other type `GET /events/{eventId}` lists but the list's enum doesn't (44 values against 69) | 2026-12-13: after a cache purge | `freeform-event-details.py` (gives the list the single event's enum) |

In a language whose decoder rejects unknown enum values (Swift, Rust with serde, Python enums
constructed from strings), any one of these fails the whole list.

## C. Closed enums that should be open

These enums haven't been seen to fail yet, but they describe sets Render keeps adding to: statuses,
event types, resource kinds and providers. One new value would fail a whole list in a strict
decoder. In `openapi.json` they are plain strings in responses, and request bodies keep the enum,
with one exception: a cron job's create body reaches `registryCredential.registry` through
`envSpecificDetails` and `dockerDetails`, so that request field is a plain string too. Render still
validates it.

| Area | Fields | Patch |
|---|---|---|
| One-off jobs | `status` | `freeform-job-status.py` |
| Postgres point-in-time recovery | `recoveryStatus` | `freeform-recovery-status.py` |
| Webhooks | `eventFilter[]`, delivery `eventType` | `webhook-quirks.py` |
| Workspace members and audit logs | member `role` and `status`; audit `event`, `status` and actor `type` | `workspace-quirks.py` |
| Maintenance runs | `state` | `maintenance-quirks.py` |
| Blueprints | `status`, sync `state`, resource `type` (`build_source` and `workflow` were added recently) | `blueprint-quirks.py` |
| Registry credentials and dedicated IPs | credential `registry`; IP `status` and `region` | `registry-ip-quirks.py` |
| Build sources and builds | `runtime`, `region`, `status` | `build-source-quirks.py` |
| Sandboxes | sandbox `status`; network policy `type`, `default`, `rules[].protocol`; execution `type` and `operation`; snapshot `kind` and `status`; build `status` | `sandbox-quirks.py` |
| Log and metrics streams | metrics stream provider; log stream `send`/`drop` setting | `stream-quirks.py` |

The general rule (treat response enums as open) covers these and any others.

## D. Wrong response shapes

| Operation | Spec says | API returns | Live | Fix |
|---|---|---|---|---|
| `POST /services/{id}/headers` | `{"headers": header}` | The bare header object | 2026-12-13: still bare. A validator can't catch it, because the spec doesn't require `headers` | **Client code**: read the bare object, or re-read the list |
| `PATCH /services/{id}/routes/{routeId}` | `{"headers": route}` (the key looks copied from the headers endpoint) | The bare route object | 2026-12-13: still bare | **Client code**, as above |
| `PUT /services/{id}/secret-files/{name}` | A secret file | An env-var shape, `{"key", "value"}` | 2026-12-13: now a secret file, `{name, content}`, so this looks fixed | **Client code** until confirmed again: don't rely on the body; use what you sent |
| `GET /task-runs/events` (server-sent events) | A small event object | The whole task run, the same shape as `GET /task-runs/{id}` | 2026-11 | **Client code**: decode only `id` and `status` |
| `POST /postgres/{id}/credentials` | `201` with no body declared (the description mentions an empty object) | `201` with `{}` | 2026-12-17 | `response-bodies.py`. **Client code**: list the credentials to read the new user |
| `GET /metrics-stream/{ownerId}` with no stream set up | `404` with no body declared | `404` with the usual error body, `{"message": "not found"}` | 2026-12-17 | `response-bodies.py` |

Since fixed in the spec (published 2026-12-14, in Render's `api` PR #41674), so their patches were
removed:

- `GET /env-groups` was described as a bare array of `envGroupMeta`. The API sends the usual cursor
  envelope, `[{"cursor", "envGroup": {...}}]`, and the spec now says so (`envGroupWithCursor`).
- `GET /metrics/bandwidth-sources` was described as `{data: [...]}` with a labels object and integer
  timestamps. The spec now gives it the same array of series as every other metrics endpoint.

`deployWithCursor` marks neither `deploy` nor `cursor` as required, though the API always sends
both. That isn't wrong, but it makes generated types needlessly optional. (2026-08)

## E. Wrong status codes

Most generated clients treat an undocumented status as an error. An unexpected 2xx makes a call
that worked look like a failure, even after Render has made the change. An unexpected 4xx skips the
error handling the spec documents for that operation.

| Operation | Spec | API | Live | Fix |
|---|---|---|---|---|
| `PUT /services/{id}/secret-files/{name}` | `201` | `200` | 2026-12-13: still `200` | **Client code**: accept any 2xx |
| `PUT /build-sources/{id}/secret-files/{name}` | `201` | `200`, like the service endpoint | 2026-12-13 | **Client code**: accept any 2xx |
| `DELETE /build-sources/{id}` while a service is connected | not documented (`204`, `400`, `401`, `403`, `404`, `429`, `500`) | `409` "cannot delete build source while 1 service(s) are still connected; disconnect them first" | 2026-12-13 | **Client code**: delete or disconnect the services first, or handle a `409` |
| `DELETE /env-groups/{id}/services/{serviceId}` | `204` | `200` | 2026-12-13: still `200` | **Client code**: accept any 2xx |
| `POST /services/{id}/cache/purge` | `202` | `200`, empty body | 2026-12-13 | **Client code**: accept any 2xx |
| `POST /services/{id}/preview` | `200` | `201`, with the new preview's `deployId` and `service` | 2026-12-13 | **Client code**: accept any 2xx |
| `DELETE /postgres/{id}/credentials/{username}` | `200` | `204`, empty body | 2026-12-13 | **Client code**: accept any 2xx |
| `GET /services/{id}/routes`, `GET /services/{id}/headers` on a service that isn't a static site | `406` | `400` "invalid service type. Only static sites have routes" | 2026-08 | **Client code**: routes and headers exist only on static sites |
| `DELETE /environments/{id}` on a project's last environment | a refusal should be a `4xx` | `500 internal server error`. Deleting the project afterwards works and removes the environment. | 2026-12-13 | **Client code**: delete the project instead of its last environment |
| Most operations, with a key that lacks access | `403` not documented on most operations (e.g. `GET /build-sources`, the Postgres `connection-info`, `credentials`, `export` and `query/*` endpoints) | `403` | 2026-12-13 | **Client code**: treat `403` as a permissions error on any operation |
| `GET /metrics-stream/{ownerId}`, `PUT /metrics-stream/{ownerId}`, `DELETE /metrics-stream/{ownerId}`, `GET /metrics/cpu`, `GET /metrics/cpu-limit`, `GET /metrics/cpu-target`, `GET /metrics/memory`, `GET /metrics/memory-limit`, `GET /metrics/memory-target`, `GET /metrics/http-requests`, `GET /metrics/http-latency`, `GET /metrics/bandwidth`, `GET /metrics/bandwidth-sources`, `GET /metrics/disk-usage`, `GET /metrics/disk-capacity`, `GET /metrics/instance-count`, `GET /metrics/active-connections`, `GET /metrics/postgres-load`, `GET /metrics/replication-lag`, `GET /metrics/postgres-replication-slot-lag`, `GET /metrics/postgres-replication-slot-retained-wal`, `GET /metrics/postgres-replication-slot-active`, `GET /metrics/postgres-database-size`, `GET /metrics/postgres-transaction-id-exhaustion`, `GET /metrics/postgres-transaction-id-exhaustion-limit`, `GET /metrics/filters/application`, `GET /metrics/filters/http`, `GET /metrics/filters/path`, `GET /metrics/task-runs-queued`, `GET /metrics/task-runs-completed` | `429` not documented on these 30 operations, the metrics, metrics filter and metrics stream endpoints; every other operation documents it | `429` when rate-limited | 2026-12-13: `GET /metrics/memory-limit`, once, during a read-only crawl; the retry got `200` | **Client code**: treat `429` as rate limiting on any operation, wait and retry |
| `GET /metrics/filters/path` | `200`, `400`, `404`, `500` | `503` "failed to query loki: log retrieval is currently unavailable" | 2026-12-15: once during a read-only crawl, on one service; the next service got `200` | **Client code**: treat `503` as temporary on any operation, and retry |
| `GET /services/{id}/instances` on a cron job | not documented (`200`, `401`, `404`, `429`, `500`, `503`) | `400` "cannot list instances for cronjobs" | 2026-12-12 | **Client code**: don't list instances for cron jobs, or handle a `400` |

Since fixed in the spec (published 2026-12-14): `GET /disks/{diskId}/snapshots` was documented as
`201`. It's now `200`, which is what the API sends, so `disk-quirks.py` was removed.

Since fixed in the spec: `POST /postgres/{id}/credentials` used to be documented as `202`; the spec now
says `201`, which is what the API sends.

Since fixed in the spec: `POST /environments/{id}/resources` used to be documented as `200` while
the API sent `201`; the spec now says `201`. `POST /services/{id}/deploys` documents both of its
successes, `201` for a new deploy and `202` when there's nothing to build, so handle both.

## F. Parameters the API rejects or needs

| Operation | Problem | Live | Fix |
|---|---|---|---|
| Every metrics endpoint with `resolutionSeconds` | Typed `number`, but parsed as an integer. `resolutionSeconds=60.0` gets `400 could not parse input 60.0`. | 2026-12-12: still rejected | `number-params.py` (retyped `integer`) |
| Metrics `statusCode` filter | Documented as a repeatable string, but parsed as one integer, so repeating it gets a `400` | Read from the API's behaviour, not tested live | **Client code**: send at most one |
| Query parameters with `format: float` (e.g. `quantile`) | Not a Render bug, but some generators send a 32-bit float widened to 64 bits (`0.949999988…`). Render tolerates it. | 2026-11 | `number-params.py` (drops `format`) |
| `GET /metrics/filters/http` | The recommended `resource` parameter gets `400 resource is not a valid field`. Only the deprecated `service` works. | 2026-12-12: still rejected | `metrics-quirks.py` (drops `resource`, un-deprecates `service`) |
| `GET /metrics/task-runs-queued`, `/metrics/task-runs-completed` | Every request gets `400 does not support aggregation method NONE` unless it has `aggregationMethod=SUM`, which the spec doesn't declare | 2026-11 | `metrics-quirks.py` (adds it as required) |
| Same two endpoints | `resource` is documented as a task ID, but a task ID returns zeros. A workflow ID returns counts, which include the workflow's flow runs. | 2026-11 | `metrics-quirks.py` (fixes the description) |
| `GET /metrics/bandwidth` | Declares no `resolutionSeconds`, and sending one is a `400`. Render picks the buckets, so an hour can come back as a single point. | 2026-08 | Spec is right; don't send it |
| `GET /metrics/active-connections` | Takes no `service` parameter. It's a datastore metric. | 2026-08 | Spec is right |
| `GET /logs` | `startTime` more than 30 days ago gets `400` | 2026-12-12 | Not in the spec; clamp the window |
| `GET /logs`, `GET /logs/values` | `resource` is optional in the spec, but a request with only `ownerId` gets `400 must specify at least one resource in filters` | 2026-12-13 | **Client code**: always send at least one `resource` |
| `GET /metrics/http-latency` | `quantile` is optional in the spec, but a request without it gets `400 required parameter [quantile] not present`. With one, the `200` body matches the spec | 2026-12-13 | **Client code**: always send a `quantile` |
| `PUT /metrics-stream/{ownerId}` | `token` is optional in the spec, but creating a stream without one gets `400 token is required when creating a metric stream` | 2026-12-14 | **Client code**: always send a `token` when creating |

Since fixed in the spec (published 2026-12-14): `GET /metrics/filters/path` declared `startTime`,
`endTime` and `resolutionSeconds`, and each got a `400`. The spec no longer declares them, so
`metrics-quirks.py` no longer drops them.

## G. Unions without a discriminator

| Union | Problem | Fix |
|---|---|---|
| `service.serviceDetails` | A `oneOf` of five detail shapes, no discriminator. A cron job response with `numInstances` satisfies `backgroundWorkerDetails`, which is listed first, so a first-match decoder reads every cron job as a background worker. | `order-oneof.py` reorders the members. Better: switch on the service's `type`, which maps one-to-one to the five shapes. |
| Event `details` (`GET /services/{id}/events`, `GET /events/{eventId}`) | A `oneOf` of about 70 shapes, no discriminator, and several members with no required properties. A first-match decoder picks an empty member for almost every event and drops its fields, such as a failed deploy's exit code. | `freeform-event-details.py` makes it a free-form object. Read fields by name, keyed on the event's `type`. |

OpenAPI's `discriminator` has to name a property inside each member, and in both cases the deciding
field (`type`) is on the parent object, so the spec can't express this as it's structured today.

## H. Spec structure that breaks generators

| Problem | Fix |
|---|---|
| About 250 `$ref`s point into `#/paths/...` or inside a component (`#/components/schemas/x/properties/y`). Many generators (including Swift's and several Rust ones) follow only refs to whole components. | `flatten-path-refs.py` inlines them. The result describes the same schema. |
| `anyOf`/`oneOf`/`allOf` with a single member | `flatten-path-refs.py` replaces them with the member |
| `POST /services/{id}/cache/purge` declares a request body with an empty `content`, so no media type. openapi-generator rejects the whole spec over it (2026-12-15). The endpoint takes no body. | `empty-request-bodies.py` drops the request body. Send the request without one. |
| The 14 `/metrics/*` endpoints each define the same series shape inline, so generators emit 14 unrelated types | Not patched. Define one shared series type in client code, or a patch could add a shared component. |
| The OAuth device flow endpoints aren't in the spec, and the token endpoint wants a JSON body sent with an `application/x-www-form-urlencoded` Content-Type | **Client code**. Copy what Render's open-source CLI sends. (2026-08: copied from the CLI and used for every sign-in since; whether the token endpoint would also accept a matching Content-Type wasn't tested) |

## I. Behaviour the spec doesn't describe

- **Config changes made through the API don't deploy.** `PUT /services/{id}/env-vars/{key}` and the
  other config writes apply immediately, but unlike the same edit in the dashboard, no deploy
  starts. Trigger one with `POST /services/{id}/deploys` if you need it. (2026-08)
- **Render doesn't validate edge rules and renumbers priorities itself.** Duplicate routes, duplicate
  headers and `priority: 0` are all accepted with `201`. Deleting a rule renumbered the rest (1, 2,
  9 became 2, 3, 10), keeping their order. (2026-08)
- **Deletes and updates handle a missing resource differently.** `DELETE` on an unknown route or
  header ID answers `204`; `PATCH` on a missing route answers `404`. (2026-08)
- **Webhook event filters aren't validated on update.** `POST /webhooks` checks each event type, but
  `PATCH` stores any string, which is one reason `eventFilter` items have to be read as open strings.
  Sending `eventFilter: []` in a `PATCH` doesn't clear the filter. (2026-11)
- **`GET /logs` pages by time, not cursor.** It returns `{hasMore, nextStartTime, nextEndTime}`, and
  both ends of each window are inclusive, so de-duplicate lines by ID across pages. (2026-08)
- **`/logs/subscribe` replays recent lines on connect**, not in order relative to what you've already
  loaded. (2026-08)
- **Build logs contain ANSI escape codes.** (2026-08)
- **Log filter values differ by runtime.** Use `GET /logs/values` rather than a fixed list. (2026-08)
- **`unitless` is a real `unit` string** on request and instance counts. (2026-08)
- **`GET /task-runs/events` sends only terminal states.** Nothing reports pending → running, so
  poll for that. A run that has already finished gets its event as soon as the stream opens, and the
  stream closes once every requested run has finished. (2026-11)
- **Task-run metrics:** completed counts come in UTC-day buckets that count in full even when the
  window starts mid-day, and hourly buckets over a week answer `500`. (2026-11)
- **A workspace without a log or metrics stream** answers `404` on `GET /logs/streams/owner/{ownerId}`
  and `GET /metrics-stream/{ownerId}`. The spec allows this, but it means "none set", not an error.
  (2026-12)
- **`PUT /logs/streams/owner/{ownerId}` replaces the stream; it doesn't merge.** Only `preview` is
  required, but a `PUT` with just `preview` clears the endpoint (the response and a later read both
  have `endpoint: ""`). Send `endpoint` (and `token`, if the stream has one) with every update.
  (2026-12-14)
- **Render tests a log or metrics stream's endpoint before saving it**, and answers `400` if it
  can't connect. (2026-12-14)

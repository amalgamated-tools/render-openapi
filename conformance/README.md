# Conformance harness

Calls Render's live API, records what it sends, and checks each response against Render's published
spec (`upstream.json`), the patched spec (`openapi.json`), and the official Python SDK's generated
decoders. It answers three questions:

- Is each patch in `Scripts/` still needed, or has Render fixed what it works around?
- Does the API differ from the spec anywhere the accommodations doc doesn't know about yet?
- Which of these break the official SDK (render-oss/sdk)?

Nothing it records is committed. Output goes to `conformance/out/<run-id>/`, which is ignored.

## Running it

Setup, once:

1. Create a workspace with `conformance` in its name. The harness refuses to write anywhere else.
2. Create an API key. Use one scoped to that workspace if you can: a classic key reaches every
   workspace you belong to, so the guards below assume the worst.
3. Put the keys and workspace IDs in `.env` at the repo root (gitignored):

   ```sh
   RENDER_API_KEY=rnd_…              # the conformance workspace's key
   RENDER_CONFORMANCE_OWNER=tea-…    # the conformance workspace
   RENDER_READ_API_KEY=rnd_…         # optional: a read-only key for a long-lived workspace
   RENDER_READ_OWNER=tea-…           # optional: that workspace
   RENDER_CONFORMANCE_MEMBER=usr-…   # optional: a second account invited to the conformance workspace
   RENDER_CONFORMANCE_LOG_ENDPOINT=host:port      # optional: a syslog-over-TLS receiver
   RENDER_CONFORMANCE_METRICS_URL=https://…       # optional: an OpenTelemetry metrics receiver
   RENDER_CONFORMANCE_METRICS_TOKEN=…             # optional: its token (default: a dummy one)
   ```

   The API can't invite anyone, so the `members` scenario needs a member invited by hand: a
   separate Render account, never your own (the run stops if it's the key's own user). Without
   `RENDER_CONFORMANCE_MEMBER` the scenario is skipped.

   Render tests a workspace log or metrics stream's endpoint before saving it. Give it receivers it
   can reach on the public internet to cover those operations; without them, placeholder endpoints
   are sent and refused with a `400`. While a stream is set, the whole workspace's logs or metrics
   go to it, so the `workspace` scenario deletes each one before it ends, not at teardown.

Then one command records, replays through the official Python SDK, and checks:

```sh
mise run conformance           # or conformance/run.sh; add `writes` or `reads` to run only one side
```

The conformance workspace gets the write scenarios, a crawl, then teardown and sweep (~15 min,
mostly Postgres), in `out/<run-id>/`. The read-only workspace, if set, gets a crawl only, in
`out/<run-id>-reads/`. Each folder gets its own `report.md`. The SDK replay is skipped if
`../../render/sdk` isn't checked out.

`run.sh` sources `.env` itself, so it doesn't need mise. Don't override keys inline on the
command line: mise's `.env` loading wins over them.

The steps can also be run by hand:

```sh
uv run conformance/record.py                 # or --reader for the read-only workspace
uv run --with ../../render/sdk/python conformance/replay_python.py
uv run conformance/check.py
```

Useful flags for `record.py`:

- `--reader` crawls the workspace in `RENDER_READ_OWNER` with `RENDER_READ_API_KEY`. It implies `--reads-only`.
- `--reads-only` skips the write scenarios and the sweep. It doesn't need the `conformance` workspace check.
- `--read-owner tea-…` (repeatable) also crawls another workspace, **reads only**. Use it to find
  section-B values such as legacy Postgres plans, which exist only on long-lived resources.
- `--remove-member` lets the `members` scenario remove `RENDER_CONFORMANCE_MEMBER` from the
  workspace. The API can't invite it back, so later runs skip the scenario until someone invites
  it again from the dashboard. Without the flag, the guard refuses the removal.
- `--failover` (with `--paid`) also runs `postgres_failover`, which creates a high-availability
  Postgres on a pro plan. Without the flag, the guard refuses that plan, high availability and any
  failover.
- `--only static_site` runs one scenario. `--no-crawl` skips the crawl. `--samples N` sets the IDs tried per operation (default 3).

After a killed or crashed run, `uv run conformance/sweep.py --run-id <id>` deletes that run's
ledgered resources and anything named exactly as it names things, and leaves other runs alone.
Without `--run-id` it deletes every run's ledgered resources, so run it bare only when no other run
is going. Add `--delete-unledgered` to also delete `conformance-*` resources no ledger lists, again
only when no other run is going.

Findings from the first runs are written up in [`docs/conformance-findings.md`](../docs/conformance-findings.md).

## What it does

1. **Write scenarios** (`scenarios/`): env groups, webhooks, projects and environments, registry
   credentials, workspace settings (notification settings, which it restores; the workspace log
   and metrics streams, set only when none is, and deleted before the scenario ends; and Blueprint
   validation), the hand-invited workspace member (its role changed and put back straight away;
   the guard allows member writes on that account alone, and never the `ADMIN` role), a free static site (env vars, secret files, headers, routes, custom domains,
   deploys, suspend/resume, env group linking, cache purge), a free Node web service (deploys,
   rollback, restart, its log stream over a WebSocket, and a build source built from the same repo), free Key Value (including the
   `/redis` aliases), free Postgres (database users, restart, suspend/resume) and a draft
   Blueprint (create, read, rename, list syncs, disconnect). Each one creates
   `conformance-<run-id>-…` resources, reads them back and updates them. Its deletes are queued,
   not run, so the crawl sees the resources. The Blueprint is the exception: it's disconnected
   inline, since that's the operation under test, with a fallback delete queued for teardown.

   With `--paid` (`mise run conformance -- --paid`), two more run on the `starter` plan, billed by
   the minute while they exist: an nginx image web service (an image preview, a canceled deploy,
   suspend/resume, scaling to 2 and back, autoscaling, a canceled job, and a 1 GB disk with its
   snapshots) and a busybox cron job (a triggered run, then canceled). A run keeps them well under
   an hour.

   `--paid` also runs `disk_restore`, which restores a real snapshot. Render snapshots disks once a
   day and can't take one on demand, so this scenario keeps one starter service with a 1 GB disk,
   both named `conformance-kept`, across runs. The first run creates and suspends it. Later runs
   resume it, restore its newest snapshot and suspend it again; until a snapshot exists they only
   list snapshots. A restore creates no deploy (Render re-applies the live one in place), so a live
   deploy proves nothing about it. The run instead requires the restore's `disk_snapshot_restored`
   event and an instance that wasn't running before the restore, as well as a live deploy and a
   running service. Teardown and the sweep never delete it, and the guard
   allows only suspend, resume and snapshot restore on it. Every run ends by confirming it's
   suspended, and fails if it can't. A run stops without writing if the service or disk list fails,
   or if the service or disk named `conformance-kept` isn't the nginx service and `/var/conformance`
   disk this scenario creates. To remove it, delete `conformance-kept` in the dashboard.

   `--paid` also runs `postgres_kept`. A free database can't export, and point-in-time recovery
   needs backups that a database made during a run doesn't have yet. So this scenario keeps one
   `basic_256mb` Postgres with a 1 GB disk, named `conformance-kept`, across runs. It's billed
   for as long as it exists, not just during runs. Every run starts an export. While the export
   runs, if `GET /recovery` says `AVAILABLE`, it restores the database to its earliest restore point
   (`startsAt`) as a new database named for the run. The response doesn't give the latest point,
   which can lag well behind the present, so `startsAt` is the only time sure to be accepted. It
   waits for the copy to be available, and deletes it at teardown. Then it waits for the export to
   be listed. The guard allows only export and recovery on the kept database, and a recovery body
   with only this run's `pg-pitr` name and a time with an offset. Recorded exports keep their
   shape, but not their `url`, a signed link to the dump. A run stops without writing if the list
   fails, or if the database named `conformance-kept` isn't the one this scenario creates: the
   plan, version, region and owner above, no high availability or read replicas, and a 1 GB disk
   with autoscaling off, since a recovery copies the disk. To remove it, delete
   `conformance-kept` in the dashboard.

   With `--paid --failover` (`mise run conformance -- --paid --failover`), `postgres_failover`
   creates a `pro_4gb` Postgres with high availability and a 1 GB disk, waits for it to be
   available, fails it over (retrying a `500` for up to 15 minutes, which Render answers while the
   standby isn't ready), waits for it to be available again, and deletes it at teardown. It's
   billed by the minute, at several times the kept database's rate, so it never runs with plain
   `--paid`.

   `--paid` also runs `sandboxes`. The API can't delete a sandbox group, so it keeps one group named
   `conformance-kept` across runs, and the sweep never touches it. Each run makes and removes a
   credential (with versions), a build from a public Alpine image, two snapshots and two sandboxes
   on the smallest plan with a short runtime timeout: A runs commands and a file round trip through
   connect tokens, and B starts from A's snapshot and checks the file. The guard allows only the
   run's own resources inside the group. Commands and files go to the sandbox with its short-lived
   token, never the API key, and aren't recorded.

   `--paid` also runs `workflows`. It creates a workflow from
   [render-conformance-workflow](https://github.com/amalgamated-tools/render-conformance-workflow),
   builds a version at one pinned commit, runs a task to its result, cancels a running task, sends
   a signal to a sleeping flow and waits for it to succeed, streams the two finished task runs' events
   (`GET /task-runs/events`) and checks the stream sends each final status and then closes, reads that flow's steps and the failed
   first try of one, and cancels a second flow while it sleeps. The workflow is deleted at
   teardown. The guard allows a workflow only from that repo with the build and run commands,
   branch and runtime pinned in `lib.py`, auto-deploy off and no other fields. It allows a version
   only at that commit (`lib.WORKFLOW_COMMIT`), and runs only of this run's workflow. Versions and
   runs need `--paid` too; cancels and the delete don't. To change the workflow's code, push to that
   repo and update the commit.

   The Blueprint comes from `amalgamated-tools/render-conformance-blueprint` (`lib.BLUEPRINT_REPO`).
   Its first sync is planned but never approved, so nothing in that repo's `render.yaml` deploys
   and the run costs nothing. The guard allows one Blueprint per run, only from that repo with
   `branch: main`, auto-sync off and `existingResources: create_new`, all given explicitly, and refuses approving a sync or
   starting one. Creating a Blueprint isn't in the spec, so the checker skips that exchange. Render
   lists only approved Blueprints, so the crawl never reaches the draft; the scenario reads it.

   `--paid` also runs `dedicated_ips`. It creates one dedicated IP set in Oregon, waits for it to
   be `RUNNING` with IPs, renames it and lists it, and deletes it at teardown. A set bills $100 a
   month, so a run costs cents. The guard allows one set per run, with `--paid`, and never with
   `environmentIds`. A deleted set counts against the workspace's limit of 4 for a retention
   window, so if Render refuses with that limit the scenario skips rather than failing.

   The crawl reads organization audit logs when `RENDER_CONFORMANCE_ORG` holds the organization's
   `org-…` ID and `RENDER_ORG_AUDIT_KEY` holds an Audit Log API key. No API response includes the
   ID; copy it from the dashboard. Only an organization Owner can create that key (organization
   settings, Audit Logs), and the workspace's scoped key gets a `403` here. The crawl sends the
   audit key for that one read only, through a copy of the client that can't write.
2. **Read crawl**: every `GET` in `openapi.json`. It starts with operations that have no path
   parameters, and fills the others from IDs found in earlier responses. It stays within the
   conformance workspace (and any `--read-owner`). `out/<run>/crawl.json` says why any operation
   wasn't called. The two streaming endpoints are left to the web service and workflow scenarios.
   Each log line from the WebSocket is recorded as its own `101` exchange, with its text replaced as
   in `GET /logs`; the event stream is one exchange holding the parsed events, which the checker
   doesn't validate, since the spec declares the body only as a string. An operation whose query needs an ID nobody has harvested yet (a Postgres metric
   listed before `/postgres`) waits for later operations rather than being skipped.
3. **Teardown**: runs the queued deletes, the last scenario first, each in the order it was written.
4. **Sweep**: deletes everything in the ledger that is shown to be in the conformance workspace
   (its owner ID matches, or it's in the list filtered to that workspace). It never deletes by name
   alone: a resource named exactly as this run names things (`conformance-<run-id>-<suffix>`,
   suffixes from `scenarios.SUFFIXES`) but in no ledger is reported as left, and the run fails. That
   catches a create that never reached the ledger, but the name doesn't prove this run made it
   (another checkout may use the same run ID). Once you've looked, `uv run conformance/sweep.py
   --run-id <id>` deletes them. Deleting a project deletes its environments, so a project goes only
   if every environment in it is ledgered, in every pass and in the scenario's own teardown
   (checked just before the `DELETE`); one found only by name goes only if it has none. Other
   `conformance-*` resources, such as another run's or the free database the Postgres scenario
   leaves alone, are listed, not deleted. It exits non-zero if anything it set out to delete is
   still there (ledgered resources are re-read by ID), or if a list or ownership lookup fails or
   returns something it can't judge (a `null` list, a list entry with no ID, a full page with no
   cursor to the next, an entry with no name, a body that isn't the resource asked for, an environment with no project):
   only a 404 counts as gone.

`record.py` reserves `out/<run-id>/` atomically and refuses a run ID that already has a folder,
or that ends in a suffix's first word (`-prj`), so two runs never share names. Before any write
it also refuses if the workspace already has a resource with one of the run's names, so the sweep's
report of unledgered leftovers means this run. The default ID, and the one `run.sh` makes, ends in a random tail, so runs started in the same second differ. Each
recording gets a `run.json`; `check.py` and `replay_python.py` with no argument take the latest
recording by its start time that has at least one exchange, never a `sweep-…` folder, and stop
with an error on a recording with none.

### Guards

Every write goes through `lib.check_write`, which refuses:

- an `ownerId` other than the conformance workspace, or a create with no `ownerId` (except those
  tied to a resource of this run instead: environments, workflow versions, runs and disks)
- a path, `projectId`, `environmentId` or `resourceIds` (body or query) naming an ID this run didn't create (the ledger, `out/<run>/ledger.jsonl`)
- any plan other than `free` (with `--paid`, also `starter` for services and `basic_256mb` for
  Postgres, plus `pro_4gb` for Postgres with `--failover`; Key Value stays free), and a create
  other than a static site that doesn't name its plan
- on Postgres: a paid create without `diskSizeGB`, high availability except on `pro_4gb` with
  `--failover`, read replicas, disk autoscaling, a failover without `--failover`, and a recovery
  without `--paid` or with anything but this run's `pg-pitr` name and a time with an offset
- more than 2 instances (`numInstances`, autoscaling `max`), a disk over 1 GB, or a job `planId`,
  on any run

Before the first write, `record.py` checks that the workspace is visible to the key and has
`conformance` in its name. The crawl runs with writes switched off.

Recorded bodies have secret-looking string values (`value`, `content`, `password`, connection
strings…) replaced with `"<redacted>"`, which keeps their type, so the checks are unaffected. Log
lines from `/logs` keep their shape but not their `message`, and a body that isn't JSON is kept
only as its size and content type. Errors raised by a scenario quote Render's `message` field,
never a whole body.

`record.py` exits non-zero if any scenario raised, even when its cleanup succeeded.

`conformance/test.sh` (or `mise run conformance-test`, also run in CI) tests the sweep, teardown,
write guard, run isolation and drift classification offline, against a fake API.

## Reading the report

Each operation lands in one class:

| Class | Meaning | What to do |
|---|---|---|
| New drift | Fails even the patched spec | Write a patch, or add a **Client code** row to `docs/api-accommodations.md` |
| Documented drift | Fails the patched spec, but only as a **Client code** row in the doc describes, each error judged on its own: a schema failure on a success for a body-shape row, and only one matching that row's patterns in `BODY_ERRORS` in `check.py` (none are listed yet); "status not declared" only on a status row's status, or on 400 for a parameter row. An undeclared status is still held to the bodies declared for its class (a 200 to the 201's, a 400 to the error body), and an empty or non-JSON body is never documented | Refresh that row's **Live** date |
| Patch still needed | Fails upstream, passes patched | Refresh the patch's **Live** date |
| Possibly fixed | Passes upstream, a patch touches its schemas, and at least one call succeeded | See below |
| Patched, success not seen | As above, but every call failed (a declared 400, 404...), so the patched response wasn't seen | Get a successful call before judging the patch |
| Conforms | Passes both; no patch touches it | Nothing |

"Possibly fixed" is a prompt, not a verdict. A patch that widens an enum touches every operation
returning that schema, and a response that happens not to contain the odd value passes upstream
anyway. Before deleting a patch, check that the run actually contained the case it fixes.

Which patches touch which operations isn't maintained by hand. `check.py` applies the patches to
`upstream.json` one at a time, in `Scripts/patch.sh`'s order, and maps each diff to the schemas and
operations it changed.

`null` is accepted on a property only where a patch removed it from `required`, which is how the
doc tells clients to read those (section A). A `null` on a property that was already optional
upstream is still drift.

The bracketed section letters (A–I) follow `docs/api-accommodations.md` and are inferred from the
kind of validation error, so treat them as a hint.

The **Python SDK** column comes from `replay_python.py`. It feeds each recorded response to the
generated `_parse_response` with `raise_on_unexpected_status=True`, and keeps the first failure for
each operation. The TypeScript SDK has no runtime decoder; its types come from the same internal
schema, so a schema failure here means its types are wrong, not that it crashes.

## Replay server

`replay_server.py` serves a recording over HTTP as if it were Render's API, so any client in any
language can be pointed at real recorded responses instead of hand-written fixtures:

```sh
uv run conformance/replay_server.py            # latest run, on http://127.0.0.1:8787/v1
uv run conformance/replay_server.py conformance/out/<run-id> --port 9000
```

Requests match on method, path and query (order-insensitive). Repeated requests walk the recorded
sequence. `GET /__replay/exchanges` lists every exchange with its operation and path parameters, so
a driver can call each operation through its generated client; `X-Replay-Exchange: <n>` pins one
exchange. `GET /__replay/misses` lists requests that matched nothing. The module docstring has the
details and the limits (WebSocket and `text` bodies aren't replayable).

What keeps it from drifting:

- It reads only `exchanges.jsonl`, the file `lib.Client` writes. A test records a run through the
  real `lib.Client` (against a mock transport), replays it, and checks that status, content type,
  body and the parsed event stream all come back as the mock sent them. A change to the recording
  format fails that test.
- Its source of truth is a live run. Re-recording refreshes it; nothing in it is maintained by hand.
- `/__replay/misses` makes a client calling something that wasn't recorded visible, not silent.

### Go driver

`replay-go/` walks `/__replay/exchanges` and decodes each replayable exchange (pinned with
`X-Replay-Exchange`) with the parse function oapi-codegen generates from `openapi.json`.
`Scripts/go-check.sh` generates the client, builds the driver and runs it. In CI it replays the
fixtures in `replay-testdata`: everything in `good` must decode, and `bad` must fail, each exactly as its
`expected-go.txt` says, so a driver that stops really decoding fails too. To replay a conformance run instead:

```sh
Scripts/go-check.sh conformance/out/<run-id>   # also writes replay_go.json into the run
```

`replay_go.json` is keyed like `replay_python.json`: `ok`, `raw body only` (an event stream, which the
generated client doesn't decode), `not replayable`, `no parse function`, or the first error for the
operation. The parse functions return no error for a JSON body whose status or content type the spec
doesn't declare, so the driver checks that the body reached a typed field and fails if it didn't. An
empty body with an undeclared status isn't caught. The generated client doesn't compile on its own, because
`openapi.json` names a Go type for a sandbox's `plan` (`x-go-type: SandboxPlan`) that Render's own Go
SDK defines; `replay-go/render/extra.go` defines it as a string.

### Rust driver

`replay-rust/` does the same for the client progenitor generates from `openapi-rust.json`.
progenitor has no standalone parse functions, only one method per operation that sends the request
and then decodes the response in a `match` on the status code. `replay-rust/gen_replay.py` copies
each of those `match` blocks unchanged into a decoder that takes a response, so a replayed response
decodes exactly as the method would decode it; it fails if a method doesn't have that shape.
`Scripts/rust-check.sh` generates the client and the decoders, builds the driver (its dependencies
are locked in `replay-rust/Cargo.lock`) and replays the same fixtures as the Go check, comparing the
output with each one's `expected-rust.txt`:

```sh
Scripts/rust-check.sh conformance/out/<run-id>   # also writes replay_rust.json into the run
```

A status the spec doesn't declare for the operation counts as a failure. A JSON body served with
another content type doesn't, because progenitor's methods don't look at the content type. The three
operations `Scripts/rust-spec.py` drops on purpose don't fail the check: the multipart upload and the
event stream are reported as `not in openapi-rust.json`, and the WebSocket as `not replayable`, like
any other exchange the server can't replay. Any other operation
without a decoder does: `gen_replay.py` fails if `openapi-rust.json` lacks an operation that
`rust-spec.py` wouldn't drop, and the driver fails on an operationId it doesn't know.

## Not covered yet

- Swift, Ruby and Kotlin drivers for `/__replay/exchanges`, like `replay-go`.
- `replay_go.json` and `replay_rust.json` in `check.py`'s report, next to the Python SDK's result.
- A scheduled GitHub Action. It would need the scoped key and the owner ID as secrets. Add it once
  a few manual runs show cleanup is reliable.
- Write operations with no scenario: those that need a resource the harness won't create
  (starting or approving a Blueprint sync, which deploys), maintenance runs, which only Render can
  schedule, and paid operations when `--paid` (or, for failover, `--failover`) isn't given. They appear under "Not exercised".
- Build sources, unless the key has the `buildsources.read_write` scope. Without it the scenario's
  `POST /build-sources` is refused with a `403` and the rest of that part is skipped. The dashboard
  only offers the scope to workspaces with the `artifact_reuse` feature flag.
- Workspace log and metrics streams, unless receivers are configured (see above).

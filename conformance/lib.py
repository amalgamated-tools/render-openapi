"""Shared pieces of the conformance harness: the spec index, the recording HTTP client, the ledger
of created resources, and the guards that keep writes inside the conformance workspace.

Imported by record.py, sweep.py and the scenarios. It has no dependencies beyond httpx, which every
script that imports it declares.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from dataclasses import dataclass, field, replace as dataclass_replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from urllib.parse import urlencode

from runs import OUT, ROOT, RUN_MARKER, latest_recording, recordings  # noqa: F401  (re-exported)
DEFAULT_BASE_URL = "https://api.render.com/v1"

# Every name the harness creates starts with this, so the sweep can find leftovers from crashed runs.
NAME_PREFIX = "conformance-"

# Recorded bodies keep their shape (the checker needs it) but lose these string values. Exchanges are
# never committed, but a --read-owner run reads a real workspace's env vars and connection strings.
SECRET_KEYS = {
    "value", "content", "password", "authToken", "token", "secret",
    "connectionString", "internalConnectionString", "externalConnectionString", "psqlCommand",
    "redisCLICommand", "cliCommand", "internalConnectionPoolString", "externalConnectionPoolString",
}

# Render resource IDs: a short type prefix, a dash, a long lowercase id, and for datastores a
# one-letter suffix (`dpg-d1abc…-a`). Anything that looks like one must be in the ledger to be written.
ID_RE = re.compile(r"^[a-z]{2,6}-[a-z0-9]{12,}(-[a-z])?$")


def die(msg: str) -> None:
    print(f"!!! {msg}", file=sys.stderr)
    sys.exit(2)


def now_iso(offset_seconds: int = 0) -> str:
    t = datetime.now(timezone.utc).timestamp() + offset_seconds
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def unwrap(item: Any) -> Any:
    """`{"cursor": "...", "service": {...}}` -> the inner object; anything else unchanged."""
    if isinstance(item, dict) and "cursor" in item:
        rest = [v for k, v in item.items() if k != "cursor"]
        if len(rest) == 1:
            return rest[0]
    return item


def redact_logs(body: Any) -> Any:
    """Log lines are free text written by the app, so they may hold anything; keep their shape only."""
    if isinstance(body, dict) and isinstance(body.get("logs"), list):
        body = dict(body, logs=[dict(l, message="<log line, not kept>") if isinstance(l, dict) and "message" in l
                                else l for l in body["logs"]])
    return body


def redact_log_frame(body: Any) -> Any:
    """One message received on the log stream, whatever its shape: a string is replaced, as is an
    entry's string `message`. A `message` of another type keeps its type, for the checker to
    report, but an object or array is emptied, since it may hold the line's text."""
    if isinstance(body, str):
        return "<log line, not kept>"
    if isinstance(body, list):
        return []
    if isinstance(body, dict) and "message" in body:
        m = body["message"]
        if isinstance(m, str):
            return dict(body, message="<log line, not kept>")
        if isinstance(m, (dict, list)):
            return dict(body, message=type(m)())
    return body


def error_message(resp) -> str:
    """Render's error bodies are `{"id", "message"}`; report the message, never a whole body."""
    try:
        body = resp.json()
    except ValueError:
        return f"<{len(resp.content)} bytes of {resp.headers.get('content-type')}>"
    return str(body.get("message"))[:300] if isinstance(body, dict) else f"<{type(body).__name__} body>"


def redact_exports(body: Any) -> Any:
    """A Postgres export's `url` is a signed link that downloads the database dump: keep its type only."""
    if isinstance(body, list):
        return [dict(e, url="<export link, not kept>") if isinstance(e, dict) and isinstance(e.get("url"), str)
                else e for e in body]
    return body


def redact(v: Any) -> Any:
    if isinstance(v, dict):
        return {k: ("<redacted>" if k in SECRET_KEYS and isinstance(x, str) else redact(x)) for k, x in v.items()}
    if isinstance(v, list):
        return [redact(x) for x in v]
    return v


# ---------------------------------------------------------------------------------------------- spec

class Spec:
    """Operation lookup over an OpenAPI document: template matching and resolved parameters."""

    def __init__(self, path: Path):
        self.doc = json.loads(path.read_text())
        self.ops: dict[tuple[str, str], dict] = {}
        self._matchers: list[tuple[re.Pattern, str]] = []
        for tmpl, item in self.doc["paths"].items():
            item = self.deref(item)
            for method, op in item.items():
                if method in ("get", "put", "post", "patch", "delete"):
                    self.ops[(method, tmpl)] = op
            rx = "^" + re.sub(r"\\\{[^}]+\\\}", "[^/]+", re.escape(tmpl)) + "$"
            self._matchers.append((re.compile(rx), tmpl))
        # Literal segments beat parameters: /services/{id}/env-vars vs /services/{id}/{x}.
        self._matchers.sort(key=lambda m: m[1].count("{"))

    def deref(self, obj: dict) -> dict:
        seen: set[str] = set()
        while isinstance(obj, dict) and "$ref" in obj:
            if obj["$ref"] in seen:
                raise ValueError(f"$ref cycle through {obj['$ref']}")
            seen.add(obj["$ref"])
            node: Any = self.doc
            for part in obj["$ref"].lstrip("#/").split("/"):
                node = node[part.replace("~1", "/").replace("~0", "~")]
            obj = node
        return obj

    def template(self, method: str, path: str) -> str | None:
        for rx, tmpl in self._matchers:
            if rx.match(path) and (method, tmpl) in self.ops:
                return tmpl
        return None

    def operation_id(self, method: str, tmpl: str | None) -> str | None:
        op = self.ops.get((method, tmpl)) if tmpl else None
        return op.get("operationId") if op else None

    def parameters(self, method: str, tmpl: str) -> list[dict]:
        merged: dict[tuple[str, str], dict] = {}
        item = self.deref(self.doc["paths"][tmpl])
        for p in item.get("parameters", []) + self.ops[(method, tmpl)].get("parameters", []):
            p = self.deref(p)
            merged[(p["in"], p["name"])] = p
        return list(merged.values())


# -------------------------------------------------------------------------------------------- ledger

class Ledger:
    """Every resource this run created, persisted as it happens so sweep.py can finish a crashed run."""

    def __init__(self, path: Path):
        self.path = path
        self.entries: list[dict] = []
        if path.exists():
            self.entries = [json.loads(l) for l in path.read_text().splitlines() if l.strip()]

    @property
    def ids(self) -> set[str]:
        return {e["id"] for e in self.entries}

    @property
    def slugs(self) -> set[str]:
        """Slugs of this run's workflows: task and flow runs name their workflow by slug."""
        return {e["slug"] for e in self.entries if e.get("slug")}

    def add(self, id: str, kind: str, delete: str | None = None, name: str | None = None,
            slug: str | None = None) -> None:
        e = {"id": id, "kind": kind, "delete": delete, "name": name, "at": now_iso()}
        if slug:
            e["slug"] = slug
        self.entries.append(e)
        with self.path.open("a") as f:
            f.write(json.dumps(e) + "\n")


# -------------------------------------------------------------------------------------------- guards

class GuardError(Exception):
    pass


class ListError(Exception):
    """A list couldn't be read to its end."""


# Key Value stays free even with --paid: no scenario needs a paid one.
FREE_ONLY = ("key-value", "redis")

# Postgres plans beyond free. With --paid, the cheapest paid one, for the database
# scenarios/postgres_kept.py keeps for exports and point-in-time recovery (a recovery creates a new
# database on the same plan). With --failover as well, the smallest plan that allows high
# availability, for scenarios/postgres_failover.py. Every paid database names its disk, held to
# MAX_POSTGRES_DISK_GB, and none may have read replicas or disk autoscaling.
POSTGRES_PAID_PLAN = "basic_256mb"
POSTGRES_HA_PLAN = "pro_4gb"
MAX_POSTGRES_DISK_GB = 1
# The only fields a point-in-time recovery may send: no Datadog key or other settings for the copy.
RECOVERY_FIELDS = frozenset({"restoreName", "restoreTime"})
# A recovery's copy is named NAME_PREFIX + run ID + "-" + this (scenarios.name(run_id, "pg-pitr")).
RECOVERY_SUFFIX = "pg-pitr"


def _aware_time(ts: Any) -> bool:
    if not isinstance(ts, str):
        return False
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).tzinfo is not None
    except ValueError:
        return False

# With --paid (Client.paid), services may also use this plan, the cheapest paid one. Every run,
# paid or not, is held to these limits so a typo can't scale up a bill.
PAID_PLAN = "starter"
MAX_INSTANCES = 2
MAX_DISK_GB = 1

# Workspace-wide settings, addressed by the owner ID itself rather than by a resource this run made.
# Only these paths may carry the conformance owner's ID; the scenario that writes them puts back
# what it found.
OWNER_PATHS = ("/notification-settings/owners/", "/logs/streams/owner/", "/metrics-stream/")

# Workspace members. The API can't invite anyone, so the members scenario works on one account that
# was invited by hand (RENDER_CONFORMANCE_MEMBER), and the guard allows member writes on it alone.
# Its role may only be set to one of these: never ADMIN, so a run can't hand out admin rights. A
# removal needs --remove-member as well, because the account can only come back by a new invite.
MEMBER_ROLES = frozenset({"DEVELOPER", "WORKSPACE_CONTRIBUTOR", "WORKSPACE_BILLING", "WORKSPACE_VIEWER"})

# Body and query fields that name other resources. Every ID in them must be this run's, as in the
# path. `deploy` is nested: build-source builds and links pick services to deploy with it.
ID_FIELDS = ("resourceIds", "serviceIds", "envGroupIds", "environmentIds", "projectId", "environmentId",
             "workflowId", "serviceId", "sandboxGroupId", "buildSourceId", "snapshotId", "buildId")

# Resources kept between runs: the service and disk scenarios/disk_restore.py keeps so they live
# long enough for Render's daily disk snapshot, and the sandbox group scenarios/sandboxes.py keeps
# because the API can't delete one. All carry this name. It can't be any run's
# `conformance-<run-id>-<suffix>`, and the sweep skips it by name; nothing kept is ever put in a ledger.
KEPT_NAME = "conformance-kept"

# The only writes allowed on a kept resource (Client.kept), as templates with `{kept}` for its ID and
# `{own}` for a resource this run created (in its ledger). Never a delete of the kept resource: it's
# removed by hand, if ever. The group's one update is its concurrency limit, held to
# MAX_SANDBOXES by _check_cost; everything else in it is this run's own credentials, builds and
# snapshots.
KEPT_WRITES = frozenset({
    ("post", "/services/{kept}/suspend"),
    ("post", "/services/{kept}/resume"),
    ("post", "/disks/{kept}/snapshots/restore"),
    ("post", "/postgres/{kept}/export"),
    ("post", "/postgres/{kept}/recovery"),
    ("patch", "/sandbox-groups/{kept}"),
    ("post", "/sandbox-groups/{kept}/credentials"),
    ("patch", "/sandbox-groups/{kept}/credentials/{own}"),
    ("delete", "/sandbox-groups/{kept}/credentials/{own}"),
    ("post", "/sandbox-groups/{kept}/credentials/{own}/restore"),
    ("post", "/sandbox-groups/{kept}/builds"),
    ("delete", "/sandbox-groups/{kept}/builds/{own}"),
    ("delete", "/sandbox-groups/{kept}/snapshots/{own}"),
})

# Sandboxes are billed for the time they run. Every one must name the smallest plan and both
# timeouts, within these bounds: 0 turns a timeout off, and the default runtime one is a day. A
# sandbox the run loses track of therefore ends itself within MAX_SANDBOX_SECONDS. Snapshots
# must name a lifetime, so a lost one expires.
SANDBOX_PLAN = "1c-2g"

# A workflow runs whatever code it builds, and that code picks its tasks' plans, so a run may only
# build this repo at this commit (its tasks use the starter plan and short timeouts).
WORKFLOW_REPO = "https://github.com/amalgamated-tools/render-conformance-workflow"
WORKFLOW_COMMIT = "df6c0aa6fa5df79d234a76fc63ab502e09c6ae16"
# The repo alone doesn't pin what runs: the build and run commands are shell, so they're pinned
# too, and auto-deploy stays off so a push to the repo can't build anything.
WORKFLOW_BUILD = {"repo": WORKFLOW_REPO, "branch": "main", "runtime": "python"}
WORKFLOW_BUILD_COMMANDS = frozenset({"pip install -r requirements.txt",
                                     "pip install --no-cache-dir -r requirements.txt"})
WORKFLOW_RUN_COMMAND = "python main.py"
WORKFLOW_FIELDS = {"post": frozenset({"name", "ownerId", "region", "buildConfig", "runCommand", "autoDeployTrigger"}),
                   "patch": frozenset({"name", "buildConfig", "runCommand", "autoDeployTrigger"})}
MAX_SANDBOX_SECONDS = 900
MAX_IDLE_SECONDS = 300
MAX_SNAPSHOT_TTL = 86400
MAX_SANDBOXES = 2  # the kept group's concurrency limit

# A dedicated IP set bills $100 a month until it's deleted, and a deleted one still counts against
# the workspace's limit (4) through a retention window. So a run may make one, with --paid, and
# only with the fields below: `environmentIds` would apply it to services, which this run's needn't.
DEDICATED_IP_FIELDS = {"post": frozenset({"name", "description", "ownerId", "region"}),
                       "patch": frozenset({"name", "description"})}
MAX_DEDICATED_IPS = 1

# A Blueprint is created as a draft whose first sync waits for approval; approving it deploys
# whatever the repo's render.yaml names. So a run may create one draft from this repo only, with
# auto-sync off and as a new Blueprint (`adopt` would take over the workspace's existing resources,
# kept ones included), and may never approve or start a sync.
BLUEPRINT_REPO = "https://github.com/amalgamated-tools/render-conformance-blueprint"
BLUEPRINT_FIELDS = {"post": frozenset({"name", "ownerId", "source", "autoSync", "existingResources"}),
                    "patch": frozenset({"name", "autoSync"})}
MAX_BLUEPRINTS = 1

# Runs are started by naming a task or flow as `<workflow slug>/<name>`, not by ID.
RUN_STARTS = {"task-runs": "task", "flow-runs": "flow"}


def _ids_in(src: Any) -> list[tuple[str, str]]:
    """(field, id) for every ID field in a body or query, including `deploy.serviceIds` and
    `serviceDetails.buildSourceId`."""
    if not isinstance(src, dict):
        return []
    out = []
    for k in ID_FIELDS:
        v = src.get(k)
        if v is None:
            continue
        # httpx and json send tuples like lists, so both are checked; any other shape is refused
        # rather than skipped, since skipping it would let an unchecked ID through.
        values = [v] if isinstance(v, str) else v
        if not isinstance(values, (list, tuple)) or not all(isinstance(i, str) and i for i in values):
            raise GuardError(f"{k} must be a resource ID or a list of them, not {v!r}")
        out += [(k, i) for i in values]
    for nested in ("deploy", "serviceDetails"):
        out += [(f"{nested}.{k}", i) for k, i in _ids_in(src.get(nested))]
    return out


def check_write(method: str, path: str, body: Any, owner: str, ledger: Ledger, params: dict | None = None,
                paid: bool = False, kept: frozenset[str] | set[str] = frozenset(),
                member: str | None = None, remove_member: bool = False, failover: bool = False,
                run_id: str | None = None) -> None:
    """Refuse any write that could touch something other than this run's own resources, or that
    could cost more than a free plan (or, with `paid`, the `starter` plan within the limits above).
    `kept` resources (KEPT_NAME) may only get the writes in KEPT_WRITES."""
    # The guard reads IDs from the path's segments and from params. A query or fragment written into
    # the path, a percent-encoded segment or a dot segment would reach Render without being read
    # the same way, so the path must be plain segments only.
    if any(ch in path for ch in "?#%"):
        raise GuardError(f"{method.upper()} {path}: pass query parameters through params; "
                         "a write path may not contain '?', '#' or '%'")
    segs = [s for s in path.split("/") if s]
    if any(s in (".", "..") for s in segs):
        raise GuardError(f"{method.upper()} {path}: a write path may not contain '.' or '..' segments")
    if segs[:1] == ["owners"] and "members" in segs:
        _check_member_write(method, path, segs, body, owner, params, member, remove_member)
        return
    owner_path = path.startswith(OWNER_PATHS) and segs[-1] == owner
    # A sandbox group credential's ID is chosen by whoever made it, so it doesn't look like an ID
    # and the check below wouldn't catch it. It must be this run's.
    for i, s in enumerate(segs):
        if i == 3 and segs[0] == "sandbox-groups" and segs[2] == "credentials" and s not in ledger.ids:
            raise GuardError(f"{method.upper()} {path}: credential {s} was not created by this run")
    kept_segs = [s for s in segs if s in kept and s not in ledger.ids]
    if kept_segs:
        tmpl = "/" + "/".join("{kept}" if s in kept_segs else "{own}" if s in ledger.ids else s for s in segs)
        if len(kept_segs) != 1 or (method, tmpl) not in KEPT_WRITES:
            raise GuardError(f"{method.upper()} {path}: {', '.join(kept_segs)} is kept between runs; "
                             "only the writes in KEPT_WRITES may touch it")
    # The sandbox group can't be deleted, so the only one a run may create is the kept one.
    if method == "post" and segs == ["sandbox-groups"] and (body or {}).get("name") != KEPT_NAME:
        raise GuardError(f"POST {path}: a sandbox group can't be deleted, so it must be named {KEPT_NAME}")
    foreign = [s for s in segs if ID_RE.match(s) and s not in ledger.ids and s not in kept_segs
               and not (owner_path and s == owner)]
    if foreign:
        raise GuardError(f"{method.upper()} {path}: {', '.join(foreign)} was not created by this run")
    # IDs can also travel in the body or the query (POST/DELETE /environments/{id}/resources move
    # and unlink `resourceIds`); every one of those must be this run's too.
    # httpx also takes params as a string, pairs or QueryParams, which _ids_in can't read; a write
    # must use a dict so every ID in its query is checked.
    if params is not None and not isinstance(params, dict):
        raise GuardError(f"{method.upper()} {path}: a write's query parameters must be a dict, "
                         f"not {type(params).__name__}")
    for where, src in (("body", body), ("query", params)):
        # The kept sandbox group may be named in one place only: as the group a new sandbox runs in.
        foreign = [f"{k} {i}" for k, i in _ids_in(src) if i not in ledger.ids
                   and not (i in kept and method == "post" and segs == ["sandboxes"] and k == "sandboxGroupId")]
        if foreign:
            raise GuardError(f"{method.upper()} {path}: {where} {', '.join(foreign)} "
                             f"{'was' if len(foreign) == 1 else 'were'} not created by this run")
    if method == "post" and len(segs) == 1 and segs[0] in RUN_STARTS:
        # Owning the workflow is not permission to spend: a run bills while it runs.
        if not paid:
            raise GuardError(f"POST {path}: task and flow runs are billed; pass --paid")
        field_ = RUN_STARTS[segs[0]]
        target = body.get(field_) if isinstance(body, dict) else None
        slug = target.split("/", 1)[0] if isinstance(target, str) and "/" in target else None
        if slug not in ledger.slugs:
            raise GuardError(f"POST {path}: {field_} {target!r} is not in a workflow this run created")
    if method == "post" and len(segs) == 3 and segs[0] == "blueprints" and segs[2] in ("approve", "syncs"):
        raise GuardError(f"POST {path}: a Blueprint sync is never approved or started; it would deploy")
    if method == "post" and segs == ["blueprints"]:
        if sum(e["kind"] == "blueprint" for e in ledger.entries) >= MAX_BLUEPRINTS:
            raise GuardError(f"POST {path}: this run already made {MAX_BLUEPRINTS} Blueprint(s)")
    if method == "post" and segs == ["dedicated-ips"]:
        if sum(e["kind"] == "dedicated-ip" for e in ledger.entries) >= MAX_DEDICATED_IPS:
            raise GuardError(f"POST {path}: this run already made {MAX_DEDICATED_IPS} dedicated IP set(s)")
    if isinstance(body, dict):
        if "ownerId" in body and body["ownerId"] != owner:
            raise GuardError(f"{method.upper()} {path}: ownerId {body['ownerId']} is not the conformance owner")
        if (method == "post" and len(segs) == 1 and "ownerId" not in body
                and segs[0] not in ("environments", "workflowversions", "disks", *RUN_STARTS)):
            raise GuardError(f"POST {path}: create body has no ownerId")
        _check_cost(method, path, segs, body, paid)
    if segs[0] == "postgres":
        _check_postgres(method, path, segs, body, paid, failover, run_id)
    if method == "post" and len(segs) == 3 and segs[0] == "postgres" and segs[2] == "failover" and not failover:
        raise GuardError(f"POST {path}: a failover needs --failover")


def _check_postgres(method: str, path: str, segs: list[str], body: Any, paid: bool, failover: bool,
                    run_id: str | None = None) -> None:
    """A paid database: only the plans above, with their flags, a named disk within
    MAX_POSTGRES_DISK_GB, high availability only on POSTGRES_HA_PLAN with --failover, and no read
    replicas or disk autoscaling. A recovery bills a new database, so it needs --paid too, and it
    must be named for this run (RECOVERY_SUFFIX): if its response is lost, the sweep finds it by
    that name."""
    where = f"{method.upper()} {path}"
    body = body if isinstance(body, dict) else {}
    if method == "post" and len(segs) == 3 and segs[2] == "recovery":
        if not paid:
            raise GuardError(f"{where}: a recovery creates a billed database; pass --paid")
        extra = set(body) - RECOVERY_FIELDS
        if extra:
            raise GuardError(f"{where}: field(s) {', '.join(sorted(extra))} not allowed on a recovery")
        restore = body.get("restoreName")
        want = f"{NAME_PREFIX}{run_id}-{RECOVERY_SUFFIX}" if run_id else None
        if want is None or restore != want:
            raise GuardError(f"{where}: restoreName must be this run's {want!r}, not {restore!r}")
        if not _aware_time(body.get("restoreTime")):
            raise GuardError(f"{where}: restoreTime must be a date-time with an offset, not {body.get('restoreTime')!r}")
        return
    if not (method == "post" and len(segs) == 1) and not (method == "patch" and len(segs) == 2):
        return
    plan = body.get("plan")
    ha = body.get("enableHighAvailability")
    if plan == POSTGRES_HA_PLAN and not failover:
        raise GuardError(f"{where}: plan {plan!r} needs --failover")
    if ha not in (None, False) and not (ha is True and failover and plan == POSTGRES_HA_PLAN):
        raise GuardError(f"{where}: high availability needs --failover and plan {POSTGRES_HA_PLAN!r} in the same body")
    if body.get("readReplicas"):
        raise GuardError(f"{where}: read replicas are billed and not allowed")
    if body.get("enableDiskAutoscaling") not in (None, False):
        raise GuardError(f"{where}: disk autoscaling is not allowed")
    size = body.get("diskSizeGB")
    if method == "post" and plan not in (None, "free") and size is None:
        raise GuardError(f"{where}: a paid database must name its diskSizeGB")
    if size is not None and not _bounded(size, 1, MAX_POSTGRES_DISK_GB):
        raise GuardError(f"{where}: diskSizeGB {size!r} is over {MAX_POSTGRES_DISK_GB}")


def _check_cost(method: str, path: str, segs: list[str], body: dict, paid: bool) -> None:
    where = f"{method.upper()} {path}"
    details = body.get("serviceDetails") if isinstance(body.get("serviceDetails"), dict) else {}
    if segs[0] == "postgres":
        # _check_postgres holds the HA plan to --failover.
        allowed = {"free", POSTGRES_PAID_PLAN, POSTGRES_HA_PLAN} if paid else {"free"}
    else:
        allowed = {"free", PAID_PLAN} if paid and segs[0] not in FREE_ONLY else {"free"}
    # Every plan given is checked on its own: one field mustn't stand in for another that Render reads.
    # Sandbox plans are named differently; _check_sandbox holds a sandbox to the smallest.
    for plan in (body.get("plan"), details.get("plan")) if segs[0] != "sandboxes" else ():
        if plan is not None and plan not in allowed:
            raise GuardError(f"{where}: plan {plan!r} is not allowed ({' or '.join(sorted(allowed))})")
    # A create without a plan gets Render's default, which is paid for everything but static sites.
    # The plan must be where Render reads it: top level for datastores, serviceDetails for services.
    create = method == "post" and len(segs) == 1
    if create and (segs[0] in FREE_ONLY or segs[0] == "postgres") and body.get("plan") is None:
        raise GuardError(f"POST {path}: a create must name its plan")
    if create and segs[0] == "services" and body.get("type") != "static_site" and details.get("plan") is None:
        raise GuardError(f"POST {path}: a create must name its plan in serviceDetails")
    if method == "post" and segs == ["sandboxes"]:
        _check_sandbox(where, body, paid)
    if segs[0] == "workflows" and method in ("post", "patch"):
        _check_workflow(where, method, body, paid)
    if segs[0] == "dedicated-ips" and method in DEDICATED_IP_FIELDS:
        if method == "post" and not paid:
            raise GuardError(f"{where}: a dedicated IP set is billed; pass --paid")
        extra = set(body) - DEDICATED_IP_FIELDS[method]
        if extra:
            raise GuardError(f"{where}: field(s) {', '.join(sorted(extra))} not allowed on a dedicated IP set")
    if segs[0] == "blueprints" and (method, len(segs)) in (("post", 1), ("patch", 2)):
        _check_blueprint(where, method, body)
    if method == "post" and segs == ["workflowversions"] and not paid:
        raise GuardError(f"{where}: a workflow version is a billed build; pass --paid")
    if method == "post" and segs == ["workflowversions"] and body.get("commit") != WORKFLOW_COMMIT:
        raise GuardError(f"{where}: a workflow version must build commit {WORKFLOW_COMMIT}, "
                         f"not {body.get('commit')!r}")
    if method == "post" and len(segs) == 3 and segs[0] == "sandboxes" and segs[2] == "snapshots":
        ttl = body.get("ttlSeconds")
        if not isinstance(ttl, int) or isinstance(ttl, bool) or not 0 < ttl <= MAX_SNAPSHOT_TTL:
            raise GuardError(f"{where}: a snapshot must name ttlSeconds between 1 and {MAX_SNAPSHOT_TTL}, not {ttl!r}")
    if method == "patch" and len(segs) == 2 and segs[0] == "sandbox-groups":
        n = body.get("concurrencyLimit")
        if set(body) != {"concurrencyLimit"} or not isinstance(n, int) or isinstance(n, bool) or not 0 < n <= MAX_SANDBOXES:
            raise GuardError(f"{where}: only concurrencyLimit, from 1 to {MAX_SANDBOXES}, may change, not {body!r}")
    if "planId" in body:
        raise GuardError(f"{where}: planId is not allowed; a job runs on its service's plan")
    for src in (body, details):
        n = src.get("numInstances")
        if n is not None and (not isinstance(n, int) or n > MAX_INSTANCES):
            raise GuardError(f"{where}: numInstances {n!r} is over {MAX_INSTANCES}")
    for auto in (body if segs[-1] == "autoscaling" else None, details.get("autoscaling")):
        if isinstance(auto, dict) and (not isinstance(auto.get("max"), int) or auto["max"] > MAX_INSTANCES):
            raise GuardError(f"{where}: autoscaling max {auto.get('max')!r} is over {MAX_INSTANCES}")
    disk = body if segs[0] == "disks" else details.get("disk")
    # A new disk is billed, so it needs --paid and an explicit size, whether it's made on its own or
    # with its service.
    new_disk = (create and segs[0] == "disks") or (segs[0] == "services" and isinstance(details.get("disk"), dict))
    if new_disk and not paid:
        raise GuardError(f"{where}: a disk needs --paid")
    if new_disk and "sizeGB" not in disk:
        raise GuardError(f"{where}: a disk must name its sizeGB")
    if isinstance(disk, dict) and "sizeGB" in disk and (not isinstance(disk["sizeGB"], int) or disk["sizeGB"] > MAX_DISK_GB):
        raise GuardError(f"{where}: disk sizeGB {disk['sizeGB']!r} is over {MAX_DISK_GB}")


def _bounded(v: Any, low: int, high: int) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and low <= v <= high


def _check_workflow(where: str, method: str, body: dict, paid: bool) -> None:
    """A workflow's tasks bill while they run, so --paid, and only the pinned code: WORKFLOW_REPO's
    build config, build and run commands, with auto-deploy off. A create gives all of them; an update
    may leave any out, but whatever it gives must match. No other field (env vars, rootDir) is allowed."""
    if not paid:
        raise GuardError(f"{where}: workflows run billed tasks; pass --paid")
    extra = set(body) - WORKFLOW_FIELDS[method]
    if extra:
        raise GuardError(f"{where}: {', '.join(sorted(extra))} not allowed on a workflow")
    create = method == "post"
    for k in ("buildConfig", "runCommand", "autoDeployTrigger"):
        if create and k not in body:
            raise GuardError(f"{where}: a create must give {k}")
    if "runCommand" in body and body["runCommand"] != WORKFLOW_RUN_COMMAND:
        raise GuardError(f"{where}: runCommand must be {WORKFLOW_RUN_COMMAND!r}, not {body['runCommand']!r:.200}")
    if "autoDeployTrigger" in body and body["autoDeployTrigger"] != "off":
        raise GuardError(f"{where}: autoDeployTrigger must be 'off', not {body['autoDeployTrigger']!r}")
    if "buildConfig" in body:
        bc = body["buildConfig"]
        if (not isinstance(bc, dict) or set(bc) != {*WORKFLOW_BUILD, "buildCommand"}
                or any(bc[k] != v for k, v in WORKFLOW_BUILD.items())
                or bc["buildCommand"] not in WORKFLOW_BUILD_COMMANDS):
            raise GuardError(f"{where}: buildConfig must be {WORKFLOW_BUILD} with a buildCommand from "
                             f"WORKFLOW_BUILD_COMMANDS, not {bc!r:.200}")


def _check_blueprint(where: str, method: str, body: dict) -> None:
    """A Blueprint: only BLUEPRINT_FIELDS, auto-sync explicitly off, and a create from BLUEPRINT_REPO
    on main as a new Blueprint, each given explicitly rather than left to Render's defaults. An update may rename it and may give autoSync, but only as false."""
    extra = set(body) - BLUEPRINT_FIELDS[method]
    if extra:
        raise GuardError(f"{where}: {', '.join(sorted(extra))} not allowed on a Blueprint")
    if (method == "post" or "autoSync" in body) and body.get("autoSync") is not False:
        raise GuardError(f"{where}: autoSync must be false, not {body.get('autoSync')!r}")
    if method == "post":
        src = body.get("source")
        if not isinstance(src, dict) or set(src) - {"repo", "branch"} or src.get("repo") != BLUEPRINT_REPO \
                or src.get("branch") != "main":
            raise GuardError(f"{where}: source must be {{'repo': {BLUEPRINT_REPO!r}, 'branch': 'main'}}, not {src!r:.200}")
        if body.get("existingResources") != "create_new":
            raise GuardError(f"{where}: existingResources must be 'create_new', not {body.get('existingResources')!r}")


def _check_sandbox(where: str, body: dict, paid: bool) -> None:
    """A new sandbox: billed while it runs, so --paid, the smallest plan, and both timeouts set and
    short. It's made from this run's own build or snapshot by ID, or the base image; a name could
    pick up another run's."""
    if not paid:
        raise GuardError(f"{where}: a sandbox needs --paid")
    if body.get("plan") != SANDBOX_PLAN:
        raise GuardError(f"{where}: a sandbox must name plan {SANDBOX_PLAN!r}, not {body.get('plan')!r}")
    if not _bounded(body.get("timeoutSeconds"), 60, MAX_SANDBOX_SECONDS):
        raise GuardError(f"{where}: timeoutSeconds must be from 60 to {MAX_SANDBOX_SECONDS}, not {body.get('timeoutSeconds')!r}")
    if not _bounded(body.get("idleTimeoutSeconds"), 60, MAX_IDLE_SECONDS):
        raise GuardError(f"{where}: idleTimeoutSeconds must be from 60 to {MAX_IDLE_SECONDS}, "
                         f"not {body.get('idleTimeoutSeconds')!r}")
    if "sandboxGroupId" not in body:
        raise GuardError(f"{where}: a sandbox must name its sandboxGroupId; the default group isn't the kept one")
    for k in ("snapshotName", "buildName"):
        if k in body:
            raise GuardError(f"{where}: {k} may pick another run's {k[:-4]}; use its ID")


def _check_multipart(method: str, path: str, json_body: Any, form: Any, files: Any) -> None:
    """Multipart must send only what the guard checks (`form`) and what's recorded: no JSON body
    beside it, and `files` only as real uploads, `{field: (filename, content[, type])}`. httpx sends
    `(None, value)` entries as plain fields the guard never sees, and a list may repeat a field."""
    if form is None and files is None:
        return
    where = f"{method.upper()} {path}"
    if json_body is not None:
        raise GuardError(f"{where}: send either a JSON body or multipart form, not both")
    if form is not None and not isinstance(form, dict):
        raise GuardError(f"{where}: form must be a dict")
    if files is not None:
        if not isinstance(files, dict):
            raise GuardError(f"{where}: files must be a dict, so no field is sent twice")
        for k, v in files.items():
            if not (isinstance(v, tuple) and 2 <= len(v) <= 3 and isinstance(v[0], str) and v[0]):
                raise GuardError(f"{where}: files[{k!r}] must be (filename, content[, type]); "
                                 "plain fields go in form")
            if k in (form or {}):
                raise GuardError(f"{where}: {k!r} is in both form and files")


# -------------------------------------------------------------------------------------------- client

def _api_path(method: str, path: str) -> None:
    """httpx sends an absolute URL as given, with the API key, rather than under base_url. Every
    request, reads included, must be a path under the API."""
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//") or "://" in path:
        raise GuardError(f"{method.upper()} {path!r}: requests must use a path under the API, not a URL")


def _sse_event(frame: dict[str, list[str]]) -> dict:
    """One server-sent event from its fields; `data` lines join with newlines, parsed if JSON."""
    data = "\n".join(frame.get("data", [])) if "data" in frame else None
    if data is not None:
        try:
            data = json.loads(data)
        except ValueError:
            pass
    return {"event": (frame.get("event") or [None])[-1], "id": (frame.get("id") or [None])[-1], "data": data}


# Lists Render answers with null, not [], when the workspace has none (api-accommodations.md).
NULL_WHEN_EMPTY = frozenset({"/workflows", "/workflowversions", "/tasks"})


# The most of an error body that Client.stream_events reads and records.
SSE_ERROR_BODY_LIMIT = 64 * 1024


@dataclass
class Client:
    api_key: str
    owner: str
    run_dir: Path
    spec: Spec
    ledger: Ledger
    base_url: str = DEFAULT_BASE_URL
    scenario: str | None = None
    writes_allowed: bool = False
    paid: bool = False  # --paid: services may use PAID_PLAN
    kept: set[str] = field(default_factory=set)  # IDs of KEPT_NAME resources found this run
    member: str | None = None  # RENDER_CONFORMANCE_MEMBER: the one workspace member a run may change
    remove_member: bool = False  # --remove-member: the member may also be removed
    failover: bool = False  # --failover: a high-availability Postgres may be created and failed over
    run_id: str | None = None  # this run's ID; a Postgres recovery must be named for it
    _http: httpx.Client = field(init=False)
    ws_connect: Any = None  # websockets.sync.client.connect; tests pass a fake

    def __post_init__(self):
        self._http = httpx.Client(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {self.api_key}", "Accept": "application/json",
                     "User-Agent": "render-openapi-conformance"},
            timeout=60,
        )
        self._exchanges = (self.run_dir / "exchanges.jsonl").open("a")
        if self.ws_connect is None:
            def connect(*a, **kw):
                from websockets.sync.client import connect as ws_connect
                return ws_connect(*a, **kw)
            self.ws_connect = connect

    def request(self, method: str, path: str, *, params: dict | None = None, json_body: Any = None,
                form: dict | None = None, files: dict | None = None, record: bool = True) -> httpx.Response:
        """`form` and `files` send multipart/form-data instead of JSON; the guard checks `form`
        as it would a JSON body."""
        method = method.lower()
        _api_path(method, path)
        _check_multipart(method, path, json_body, form, files)
        if method != "get":
            if not self.writes_allowed:
                raise GuardError(f"{method.upper()} {path}: writes are off (owner check failed or --reads-only)")
            check_write(method, path, json_body if form is None else form, self.owner, self.ledger, params,
                        paid=self.paid, kept=self.kept, member=self.member, remove_member=self.remove_member,
                        failover=self.failover, run_id=self.run_id)
        sent = json_body
        if form is not None or files is not None:
            sent = dict(form or {}) | {k: f"<file {v[0]}>" for k, v in (files or {}).items()}
        attempts = 6
        for attempt in range(attempts):
            try:
                if form is not None or files is not None:
                    resp = self._http.request(method.upper(), path, params=params, data=form, files=files)
                else:
                    resp = self._http.request(method.upper(), path, params=params,
                                              json=json_body if json_body is not None else None)
            except httpx.TimeoutException as e:
                # Only a GET is retried: a write that timed out may still have been applied, and
                # sending it again could create a second resource. There's no response to record.
                if method != "get" or attempt == attempts - 1:
                    raise
                wait = 2 ** attempt
                print(f"    {type(e).__name__}; waiting {wait}s", file=sys.stderr)
                time.sleep(wait)
                continue
            # Every response is recorded, a 429 that's retried included, so each one is checked.
            if record:
                self._record(method, path, params, sent, resp)
            if resp.status_code == 429 and attempt < attempts - 1:
                # Ratelimit-Reset can be 0 while the limit still holds, so never wait less than the
                # exponential backoff.
                hinted = resp.headers.get("Retry-After") or resp.headers.get("Ratelimit-Reset") or "0"
                try:
                    hinted = float(hinted)
                except ValueError:
                    hinted = 0.0
                wait = max(hinted, 2 ** attempt)
                print(f"    429; waiting {wait:.0f}s", file=sys.stderr)
                time.sleep(min(wait, 120))
                continue
            break
        remaining = resp.headers.get("Ratelimit-Remaining")
        if remaining is not None and remaining.isdigit() and int(remaining) <= 2:
            time.sleep(min(float(resp.headers.get("Ratelimit-Reset", "5") or 5), 120))
        return resp

    def stream_events(self, path: str, params: dict | None = None, timeout: float = 60) -> tuple[int, list[dict], bool]:
        """GET a server-sent event stream and read it until the server closes it or `timeout`
        seconds pass, whether or not it keeps sending (keep-alives would otherwise hold it open).
        The deadline is checked on every chunk received, so a read that's in progress can overrun
        it by at most one read timeout (`timeout` again). A close that comes after the deadline
        doesn't count as closed. Returns the status, the events ({event, id, data}, with `data`
        parsed when it's JSON) and whether the server closed the stream. One exchange is recorded,
        holding the events, or for a status other than 200 the error body, read under the same
        deadline and cut off at SSE_ERROR_BODY_LIMIT bytes."""
        _api_path("get", path)
        closed = False
        events: list[dict] = []
        with self._http.stream("GET", path, params=params, headers={"Accept": "text/event-stream"},
                               timeout=httpx.Timeout(30, read=timeout)) as resp:
            deadline = time.monotonic() + timeout
            if resp.status_code != 200:
                # Not resp.read(): an error body that keeps trickling in would never let it return.
                body = b""
                try:
                    for chunk in resp.iter_bytes():
                        body += chunk
                        if len(body) >= SSE_ERROR_BODY_LIMIT or time.monotonic() > deadline:
                            break
                except httpx.ReadTimeout:
                    pass
                # A cut-off JSON body won't parse, so it's recorded as text of that many bytes.
                self._record("get", path, params, None, httpx.Response(
                    resp.status_code, content=body[:SSE_ERROR_BODY_LIMIT],
                    headers={"content-type": resp.headers.get("content-type", "")}))
                return resp.status_code, [], True
            frame: dict[str, list[str]] = {}

            def take(line: str) -> None:
                nonlocal frame
                if line == "":
                    # As in the SSE standard, a block with no data (a bare `retry:`, say) is not
                    # an event. Render sent one such block in the first live run.
                    if "data" in frame:
                        events.append(_sse_event(frame))
                    frame = {}
                elif not line.startswith(":"):
                    k, _, v = line.partition(":")
                    frame.setdefault(k, []).append(v[1:] if v.startswith(" ") else v)

            buf = ""
            try:
                # Split lines here rather than with iter_lines, so the deadline is checked per
                # chunk: a server sending text with no line break would otherwise never yield.
                for chunk in resp.iter_text():
                    if time.monotonic() > deadline:
                        break
                    text = buf + chunk
                    cut = len(text) - 1 if text.endswith("\r") else len(text)  # \r may begin a \r\n
                    *lines, buf = re.split(r"\r\n|\r|\n", text[:cut])
                    buf += text[cut:]
                    for line in lines:
                        take(line)
                else:
                    if buf.endswith("\r"):  # a held-back \r that no \n followed ends its line
                        take(buf[:-1])
                    # Anything else left, and a frame with no blank line after it, was cut off by
                    # the close and is never dispatched, as in the SSE standard.
                    closed = time.monotonic() <= deadline
            except httpx.ReadTimeout:
                pass
            self._write_exchange("get", path, params, None, resp.status_code, resp.headers.get("content-type"),
                                 "events", events)
        return resp.status_code, events, closed

    def subscribe(self, path: str, params: dict | None = None, messages: int = 5,
                  timeout: float = 30) -> tuple[int, list]:
        """Open a WebSocket on `path` and read up to `messages` messages, stopping early once
        `timeout` seconds pass with none. Returns the handshake's status and the messages (parsed
        when JSON). Each message is recorded as an exchange with the handshake's status (101); a
        refused handshake is recorded as an ordinary response."""
        _api_path("get", path)
        from websockets.exceptions import ConnectionClosedOK, InvalidStatus  # only the log stream needs websockets
        url = re.sub(r"^http", "ws", self.base_url.rstrip("/")) + path
        if params:
            url += "?" + urlencode(params, doseq=True)
        try:
            ws = self.ws_connect(url, additional_headers={"Authorization": f"Bearer {self.api_key}",
                                                          "User-Agent": "render-openapi-conformance"},
                                 open_timeout=30)
        except InvalidStatus as e:
            r = e.response
            self._record("get", path, params, None, httpx.Response(
                r.status_code, content=r.body or b"", headers={"content-type": r.headers.get("content-type", "")}))
            return r.status_code, []
        got: list = []
        with ws:
            status = ws.response.status_code
            while len(got) < messages:
                try:
                    raw = ws.recv(timeout=timeout)
                except (TimeoutError, ConnectionClosedOK):
                    break
                try:
                    body, kind = redact_log_frame(json.loads(raw)), "json"
                except ValueError:
                    body, kind = f"<{len(raw)} bytes, not JSON, not kept>", "text"
                got.append(body)
                self._write_exchange("get", path, params, None, status, "application/json", kind, body)
        return status, got

    def reading_with(self, api_key: str) -> "Client":
        """A copy that sends another key and can only read. It records to the same run."""
        return dataclass_replace(self, api_key=api_key, writes_allowed=False, paid=False, kept=set(),
                                failover=False)

    def _record(self, method, path, params, body, resp):
        if not resp.content:
            rbody, kind = None, "empty"
        else:
            try:
                rbody, kind = resp.json(), "json"
            except ValueError:
                # Not kept: a plain-text body can't be redacted by key, and only its kind is judged.
                rbody, kind = f"<{len(resp.content)} bytes of {resp.headers.get('content-type')}, not kept>", "text"
        self._write_exchange(method, path, params, body, resp.status_code, resp.headers.get("content-type"),
                             kind, rbody)

    def _write_exchange(self, method, path, params, body, status, content_type, kind, rbody):
        tmpl = self.spec.template(method, path)
        if tmpl and tmpl.startswith("/logs") and not tmpl.startswith("/logs/streams"):
            rbody = redact_logs(rbody)
        if tmpl == "/postgres/{postgresId}/export":
            rbody = redact_exports(rbody)
        ex = {
            "at": now_iso(), "scenario": self.scenario,
            "operationId": self.spec.operation_id(method, tmpl), "method": method, "template": tmpl,
            "path": path, "query": params, "requestBody": redact(body),
            "status": status, "contentType": content_type,
            "bodyKind": kind, "body": redact(rbody),
        }
        self._exchanges.write(json.dumps(ex) + "\n")
        self._exchanges.flush()

    # Convenience wrappers that fail loudly: scenarios want the body, not a status to check.
    def ok(self, method: str, path: str, **kw) -> Any:
        resp = self.request(method, path, **kw)
        if resp.status_code >= 300:
            raise RuntimeError(f"{method.upper()} {path} -> {resp.status_code}: {error_message(resp)}")
        return resp.json() if resp.content else None

    def list_all(self, path: str, params: dict | None = None, limit: int = 100, max_pages: int = 20) -> list:
        """Follow cursors; returns unwrapped items. Every page is recorded, so later pages are
        checked against the spec too.

        Raises ListError rather than return a partial list: the sweep reads an empty list as
        "nothing left", so a failed page must not look like the end of the list."""
        items, cursor = [], None
        for page in range(max_pages):
            q = dict(params or {}, limit=limit)
            if cursor:
                q["cursor"] = cursor
            resp = self.request("get", path, params=q)
            if resp.status_code != 200:
                raise ListError(f"GET {path} page {page + 1} -> {resp.status_code}: {error_message(resp)}")
            if not resp.content:
                raise ListError(f"GET {path} page {page + 1}: empty response body")
            try:
                body = resp.json()
            except ValueError as exc:
                raise ListError(f"GET {path} page {page + 1}: invalid JSON") from exc
            # A few lists say "empty" with null (docs/api-accommodations.md). Only those, and only on
            # the first page, may read null as empty; anywhere else a null could hide what's left.
            if body is None and page == 0 and path in NULL_WHEN_EMPTY:
                return items
            if not isinstance(body, list):
                raise ListError(f"GET {path} page {page + 1}: expected a list, got {type(body).__name__}")
            items += [unwrap(x) for x in body]
            if len(body) < limit:
                return items
            # A full page may have more behind it. Without a cursor to fetch it, the list can't be
            # finished, and a partial list must not pass for the whole inventory.
            cursor = body[-1].get("cursor") if isinstance(body[-1], dict) else None
            if not isinstance(cursor, str) or not cursor:
                raise ListError(f"GET {path} page {page + 1}: full page without a continuation cursor")
        raise ListError(f"GET {path}: more than {max_pages} pages of {limit}")


def foreign_environments(c: Client, pid: str) -> list[str]:
    """IDs of the project's environments no ledger this client has loaded lists. Deleting a project
    deletes its environments, so a project with any of these must be kept. Raises ListError if the
    list can't be read or holds an entry it can't judge: that is never "no strangers"."""
    out = []
    for e in c.list_all("/environments", {"projectId": [pid]}):
        if not (isinstance(e, dict) and isinstance(e.get("id"), str) and e["id"]):
            raise ListError(f"GET /environments?projectId={pid}: an entry with no ID ({type(e).__name__})")
        if e.get("projectId") not in (None, pid):
            raise ListError(f"GET /environments?projectId={pid}: {e['id']} is in project {e['projectId']}")
        if e["id"] not in c.ledger.ids:
            out.append(e["id"])
    return out


def reserve_run_dir(run_dir: Path, meta: dict) -> None:
    """Create a recording's folder, failing if it exists: two runs sharing one would share a
    ledger, resource names and cleanup. mkdir without exist_ok is atomic, so of two runs racing for
    the same ID exactly one wins. The marker tells recordings apart from sweep folders."""
    run_dir.parent.mkdir(parents=True, exist_ok=True)
    try:
        run_dir.mkdir()
    except FileExistsError:
        die(f"{run_dir} already exists; pick another --run-id")
    (run_dir / RUN_MARKER).write_text(json.dumps(meta, indent=2) + "\n")


def _check_member_write(method: str, path: str, segs: list[str], body: Any, owner: str,
                        params: dict | None, member: str | None, remove_member: bool) -> None:
    where = f"{method.upper()} {path}"
    if not member:
        raise GuardError(f"{where}: member writes need RENDER_CONFORMANCE_MEMBER")
    if segs != ["owners", owner, "members", member]:
        raise GuardError(f"{where}: the only member a run may change is {member} in {owner}")
    if params:
        raise GuardError(f"{where}: a member write takes no query parameters")
    if method == "patch":
        if not (isinstance(body, dict) and set(body) == {"role"} and body["role"] in MEMBER_ROLES):
            raise GuardError(f"{where}: the body must be just a role, one of {', '.join(sorted(MEMBER_ROLES))}")
    elif method == "delete":
        if not remove_member:
            raise GuardError(f"{where}: removing the member needs --remove-member; "
                             "it can only come back by a new invite")
        if body is not None:
            raise GuardError(f"{where}: a member removal takes no body")
    else:
        raise GuardError(f"{where}: only PATCH and DELETE may write a member")


def check_member(client: Client) -> None:
    """Stop the run if RENDER_CONFORMANCE_MEMBER is the key's own user: the members scenario would
    change, and could remove, the account running it."""
    if not client.member:
        return
    if not ID_RE.match(client.member) or not client.member.startswith("usr-"):
        die(f"RENDER_CONFORMANCE_MEMBER={client.member!r} is not a user ID (usr-...)")
    me = client.request("get", "/users")
    me_id = me.json().get("id") if me.status_code == 200 and isinstance(me.json(), dict) else None
    # Anything but a well-formed user ID can't be compared, so it can't show the member is someone else.
    if not isinstance(me_id, str) or not me_id.startswith("usr-") or not ID_RE.fullmatch(me_id):
        die(f"couldn't read this key's own user (GET /users -> {me.status_code}) to check RENDER_CONFORMANCE_MEMBER")
    if me_id == client.member:
        die(f"RENDER_CONFORMANCE_MEMBER={client.member} is this key's own user; use a separate account")


def verify_owner(client: Client) -> dict:
    """The write guard: the owner must be visible to this key and have 'conformance' in its name."""
    owners = client.list_all("/owners")
    match = [o for o in owners if isinstance(o, dict) and o.get("id") == client.owner]
    if not match:
        die(f"RENDER_CONFORMANCE_OWNER={client.owner} is not among this key's workspaces")
    if "conformance" not in match[0].get("name", "").lower():
        die(f"workspace {client.owner} is named {match[0].get('name')!r}; writes need 'conformance' in the name")
    return match[0]


def make_client(run_dir: Path, spec_path: Path = ROOT / "openapi.json", reader: bool = False,
                run_id: str | None = None) -> Client:
    """reader=True uses the read-only workspace's key and ID (RENDER_READ_API_KEY, RENDER_READ_OWNER)."""
    if reader:
        key = os.environ.get("RENDER_READ_API_KEY") or die("set RENDER_READ_API_KEY")
        owner = os.environ.get("RENDER_READ_OWNER") or die("set RENDER_READ_OWNER (tea-...)")
    else:
        key = os.environ.get("RENDER_API_KEY") or die("set RENDER_API_KEY")
        owner = os.environ.get("RENDER_CONFORMANCE_OWNER") or die("set RENDER_CONFORMANCE_OWNER (tea-...)")
    run_dir.mkdir(parents=True, exist_ok=True)
    return Client(api_key=key, owner=owner, run_dir=run_dir, spec=Spec(spec_path),
                  ledger=Ledger(run_dir / "ledger.jsonl"),
                  base_url=os.environ.get("RENDER_API_BASE_URL", DEFAULT_BASE_URL),
                  member=None if reader else os.environ.get("RENDER_CONFORMANCE_MEMBER") or None,
                  run_id=run_id)

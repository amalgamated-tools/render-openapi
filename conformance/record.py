#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["httpx>=0.27", "websockets>=13"]
# ///
"""Record real exchanges with Render's API for check.py and replay_python.py to judge.

    uv run conformance/record.py [--reads-only | --reader] [--paid] [--read-owner tea-...] [--samples 3] [--only static_site]

Usually run through conformance/run.sh (`mise run conformance`), which records and checks both
workspaces from .env.

1. Checks that RENDER_CONFORMANCE_OWNER is a workspace with "conformance" in its name; writes are
   refused otherwise (see lib.check_write for the rest of the guards).
2. Runs the write scenarios in conformance/scenarios/, each of which cleans up after itself.
3. Crawls every GET in openapi.json: operations without path parameters first, then any operation
   whose path parameters the earlier responses supplied, up to --samples IDs each.
4. Sweeps this run's ledgered resources, and reports (without deleting) unledgered resources named
   as this run names things. Exits non-zero if anything is left. To recover a killed run, or to
   delete unledgered leftovers, use sweep.py (see the README).

Output goes to conformance/out/<run-id>/: exchanges.jsonl, ledger.jsonl, crawl.json.
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import secrets
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib import (  # noqa: E402
    KEPT_NAME, OUT, POSTGRES_HA_PLAN, POSTGRES_PAID_PLAN, Client, GuardError, ListError, check_member, die, make_client,
    now_iso, reserve_run_dir, unwrap, verify_owner,
)
from scenarios import FAILOVER_ORDER, ORDER, PAID_ORDER, SUFFIXES, name, run_id_problem, run_teardown  # noqa: E402
import sweep  # noqa: E402

# list operationId -> (binding name, how to get it from an unwrapped list item).
# A binding name is usually the path parameter it fills; see binding_name() for the exceptions.
LIST_SOURCES: dict[str, tuple[str, str]] = {
    "list-services": ("serviceId", "id"),
    "list-deploys": ("deployId", "id"),
    "get-env-vars-for-service": ("envVarKey", "key"),
    "list-secret-files-for-service": ("secretFileKey", "name"),
    "list-events": ("eventId", "id"),
    "list-custom-domains": ("customDomainNameOrID", "id"),
    "list-job": ("jobId", "id"),
    "list-owners": ("ownerId", "id"),
    "list-blueprints": ("blueprintId", "id"),
    "list-disks": ("diskId", "id"),
    "list-snapshots": ("snapshotId", "id"),
    "list-dedicated-ips": ("dedicatedIpId", "id"),
    "list-registry-credentials": ("registryCredentialId", "id"),
    "list-key-value": ("redisId", "id"),
    "list-redis": ("redisId", "id"),
    "list-postgres": ("postgresId", "id"),
    "list-postgres-users": ("username", "username"),
    "list-projects": ("projectId", "id"),
    "list-environments": ("environmentId", "id"),
    "list-env-groups": ("envGroupId", "id"),
    "list-maintenance": ("maintenanceRunID", "id"),
    "list-build-sources": ("buildSourceId", "id"),
    "list-builds-in-build-source": ("buildId", "id"),
    "get-env-vars-for-build-source": ("envVarKey", "key"),
    "list-secret-files-for-build-source": ("secretFileKey", "name"),
    "list-webhooks": ("webhookId", "id"),
    "list-resource-log-streams": ("resourceId", "resourceId"),
    "listWorkflows": ("workflowId", "id"),
    "listWorkflowVersions": ("workflowVersionId", "id"),
    "listTasks": ("taskId", "id"),
    "listTaskRuns": ("taskRunId", "id"),
    "listFlows": ("flowId", "id"),
    "listFlowRuns": ("flowRunId", "id"),
    "listFlowRunSteps": ("stepSeq", "seq"),
    "list-sandboxes": ("sandboxId", "id"),
    "list-sandbox-groups": ("sandboxGroupId", "id"),
    "list-sandbox-executions": ("execId", "id"),
    "list-sandbox-group-credentials": ("credentialId", "id"),
    "list-sandbox-builds": ("buildId", "id"),
    "list-sandbox-snapshots": ("snapshotId", "id"),
}

# The conformance workspace's organization ID (`org-…`), for its audit logs. Optional.
ORG_ENV = "RENDER_CONFORMANCE_ORG"
# Only an organization Owner's Audit Log API key can read them; it's sent for that one read only.
ORG_AUDIT_KEY_ENV = "RENDER_ORG_AUDIT_KEY"
ORG_AUDIT_OP = "list-organization-audit-logs"

# Streaming endpoints (WebSocket, server-sent events): a plain GET would hang or mean nothing. The
# web service and workflow scenarios open them instead (Client.subscribe, Client.stream_events).
SKIP = {"subscribe-logs", "streamTaskRunsEvents"}

# Metrics endpoints that take a datastore rather than a service as `resource`.
DATASTORE_METRICS = ("postgres", "replication", "active-connections")


def binding_name(tmpl: str, param: str) -> str:
    # Env var keys and secret file names share the path parameter name but not their values.
    if param == "envVarKey" and "/secret-files/" in tmpl:
        return "secretFileKey"
    # Headers and routes exist only on static sites; other services answer 400 (a documented quirk
    # that says nothing new on every run).
    if param == "serviceId" and re.match(r"/services/\{serviceId\}/(headers|routes)\b", tmpl):
        return "staticSiteId"
    return param


class Crawl:
    def __init__(self, c: Client, owners: list[str], samples: int, by_op: dict[str, Client] | None = None):
        self.c, self.owners, self.samples = c, owners, samples
        self.by_op = by_op or {}  # operations sent with another key
        self.pool: list[dict] = [{"ownerId": o} for o in owners]
        self.status: dict[str, str] = {}

    def allowed(self, item) -> bool:
        if not isinstance(item, dict):
            return False
        # Every ownership field present must name one of our workspaces. A malformed one (null, not
        # a string, a bare string `owner`) or two that disagree is rejected; only an item with no
        # ownership field at all (a deploy, say) is taken on its parent's say-so.
        ids = [item[k] for k in ("ownerId", "workspaceId") if k in item]
        if "owner" in item:
            nested = item["owner"]
            ids.append(nested.get("id") if isinstance(nested, dict) else None)
        return all(isinstance(i, str) and i in self.owners for i in ids) and len(set(ids)) <= 1

    def harvest(self, op_id: str, binding: dict, body) -> None:
        if op_id == "retrieve-env-group" and isinstance(body, dict):
            # Harvest only well-formed entries: a drifted body is the checker's to report, not a crash.
            for field, name, key in (("envVars", "envVarKey", "key"), ("secretFiles", "secretFileKey", "name")):
                entries = body.get(field)
                for e in entries if isinstance(entries, list) else []:
                    if isinstance(e, dict) and isinstance(e.get(key), str) and e[key]:
                        self.pool.append(dict(binding, **{name: e[key]}))
        src = LIST_SOURCES.get(op_id)
        if not src:
            return
        items = body.get("steps") if isinstance(body, dict) and op_id == "listFlowRunSteps" else body
        if not isinstance(items, list):
            return
        name, key = src
        for raw in items:
            item = unwrap(raw)
            if not self.allowed(item) or item.get(key) in (None, ""):
                continue
            if op_id == "list-owners" and item[key] not in self.owners:
                continue
            b = dict(binding, **{name: str(item[key])})
            if op_id == "list-services" and item.get("type") == "cron_job":
                b["cronJobId"] = item[key]
            if op_id == "list-services" and item.get("type") == "static_site":
                b["staticSiteId"] = item[key]
            if op_id == "listFlowRunSteps":
                b["attempt"] = "1"
            self.pool.append(b)

    def candidates(self, tmpl: str, path_params: list[str]) -> list[dict]:
        need = [binding_name(tmpl, p) for p in path_params]
        seen, out = set(), []
        for b in self.pool:
            if all(n in b for n in need):
                proj = tuple(b[n] for n in need)
                if proj not in seen:
                    seen.add(proj)
                    out.append({p: b[binding_name(tmpl, p)] for p in path_params} | {"_binding": b})
        return out[: self.samples]

    def ids_of(self, name: str) -> list[str]:
        return list(dict.fromkeys(b[name] for b in self.pool if name in b))[: self.samples]

    def query_sets(self, op_id: str, tmpl: str, params: list[dict]) -> list[dict] | str:
        """Query parameter sets to try, or the reason the operation can't be called. A NeedIDs
        reason may go away once later operations have harvested more IDs."""
        q: dict = {}
        variants: list[dict] = [{}]
        for p in (p for p in params if p["in"] == "query"):
            n, schema, req = p["name"], self.c.spec.deref(p.get("schema", {})), p.get("required", False)
            is_array = schema.get("type") == "array"
            if n == "ownerId":
                q[n] = self.owners if is_array else self.owners[0]
            elif n in ("startTime", "endTime"):
                q[n] = now_iso(-3600) if n == "startTime" else now_iso()
            elif n == "limit":
                q[n] = 20
            elif n == "projectId" and req:
                ids = self.ids_of("projectId")
                if not ids:
                    return NeedIDs("no project to list environments of")
                variants = [{"projectId": i} for i in ids]
            elif n in ("resource", "service") and tmpl.startswith("/metrics"):
                if n == "service" and any(x["name"] == "resource" for x in params):
                    continue
                if "task-runs" in tmpl:
                    ids = self.ids_of("workflowId")
                elif any(k in tmpl for k in DATASTORE_METRICS):
                    ids = self.ids_of("postgresId") + self.ids_of("redisId")
                else:
                    ids = self.ids_of("serviceId")
                if not ids:
                    return NeedIDs("no resource of the kind this metric measures")
                variants = [{n: i} for i in ids]
            elif n == "resource" and tmpl.startswith("/logs") and not tmpl.startswith("/logs/streams"):
                # Optional in the spec, but Render answers 400 "must specify at least one resource
                # in filters" without it (2026-12-13).
                ids = self.ids_of("serviceId") + self.ids_of("postgresId") + self.ids_of("redisId")
                if not ids:
                    return NeedIDs("no service or datastore to read logs of")
                q[n] = ids[:1]
            elif n == "quantile" and tmpl == "/metrics/http-latency":
                # Optional in the spec, but Render answers 400 "required parameter [quantile] not
                # present" without it (2026-12-13).
                q[n] = 0.95
            elif n == "aggregationMethod" and "task-runs" in tmpl:
                q[n] = "SUM"
            elif n == "taskRunIds":
                return "streaming"
            elif req:
                enum = schema.get("enum") or self.c.spec.deref(schema.get("items", {})).get("enum")
                if not enum:
                    return f"no value for required parameter {n}"
                q[n] = [enum[0]] if is_array else enum[0]
        return [q | v for v in variants]

    def run(self) -> None:
        gets = [(t, op) for (m, t), op in self.c.spec.ops.items() if m == "get"]
        pending = {op["operationId"]: (t, op) for t, op in gets if op["operationId"] not in SKIP}
        for op_id in SKIP:
            self.status[op_id] = "skipped: streaming"
        waiting: dict[str, str] = {}
        progress = True
        while pending and progress:
            progress = False
            for op_id, (tmpl, op) in list(pending.items()):
                params = self.c.spec.parameters("get", tmpl)
                path_params = [p["name"] for p in params if p["in"] == "path"]
                cands = self.candidates(tmpl, path_params) if path_params else [{"_binding": {}}]
                if not cands:
                    continue
                qsets = self.query_sets(op_id, tmpl, params)
                if isinstance(qsets, NeedIDs):
                    waiting[op_id] = qsets  # retried after other operations harvest more IDs
                    continue
                del pending[op_id]
                waiting.pop(op_id, None)
                progress = True
                if isinstance(qsets, str):
                    self.status[op_id] = f"not exercised: {qsets}"
                    continue
                codes = []
                for cand in cands:
                    binding = cand.pop("_binding")
                    path = tmpl
                    for k, v in cand.items():
                        path = path.replace("{" + k + "}", str(v))
                    for q in qsets[: self.samples]:
                        try:
                            resp = self.by_op.get(op_id, self.c).request("get", path, params=q)
                        except GuardError as e:
                            codes.append(f"guard: {e}")
                            continue
                        codes.append(resp.status_code)
                        if resp.status_code == 200 and resp.content:
                            try:
                                self.harvest(op_id, binding | cand, resp.json())
                            except ValueError:
                                pass
                self.status[op_id] = f"called: {codes}"
                print(f"  {op_id}: {codes}")
        for op_id in pending:
            self.status[op_id] = f"not exercised: {waiting.get(op_id, 'no IDs for its path parameters')}"


class NeedIDs(str):
    """A reason an operation can't be called yet: the IDs it needs haven't been harvested."""


def check_run_id(run_id: str) -> None:
    if problem := run_id_problem(run_id):
        die(problem)


def _positive(text: str) -> int:
    n = int(text)
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return n


def make_crawl(c: Client, read_owners: list[str], samples: int, reader: bool, env) -> Crawl:
    """The crawl main() runs. The organization's audit logs are read only when its ID is given (no
    API response carries it), and with RENDER_ORG_AUDIT_KEY for that one operation when that's set.
    Both belong to the conformance key's organization, so neither is used with the reader key."""
    by_op = {}
    if env.get(ORG_AUDIT_KEY_ENV) and not reader:
        by_op[ORG_AUDIT_OP] = c.reading_with(env[ORG_AUDIT_KEY_ENV])
    crawl = Crawl(c, [c.owner] + read_owners, samples, by_op)
    if env.get(ORG_ENV) and not reader:
        crawl.pool.append({"orgId": env[ORG_ENV]})
    return crawl


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--reads-only", action="store_true", help="skip the write scenarios")
    ap.add_argument("--read-owner", action="append", default=[], help="also crawl this workspace (reads only)")
    ap.add_argument("--samples", type=_positive, default=3, help="IDs to try per operation (default 3)")
    ap.add_argument("--only", action="append", help="run only these scenarios")
    ap.add_argument("--no-crawl", action="store_true")
    ap.add_argument("--paid", action="store_true",
                    help=f"also run the paid scenarios ({', '.join(PAID_ORDER)}). Most use the starter plan "
                         "and bill for their minutes, but postgres_kept keeps a "
                         f"{POSTGRES_PAID_PLAN} Postgres named {KEPT_NAME} that is billed every month "
                         "until you delete it in the dashboard")
    ap.add_argument("--reader", action="store_true",
                    help="crawl the read-only workspace (RENDER_READ_API_KEY, RENDER_READ_OWNER); implies --reads-only")
    ap.add_argument("--run-id", help="name of the output folder (default: the UTC time and a random tail)")
    ap.add_argument("--remove-member", action="store_true",
                    help="let the members scenario remove RENDER_CONFORMANCE_MEMBER from the workspace; "
                         "it can only come back by a new invite from the dashboard")
    ap.add_argument("--failover", action="store_true",
                    help=f"also run {', '.join(FAILOVER_ORDER)}: a high-availability Postgres on "
                         f"{POSTGRES_HA_PLAN}, created, failed over and deleted; needs --paid")
    args = ap.parse_args()
    if args.failover and (args.reads_only or args.reader or not args.paid):
        die("--failover needs --paid, and can't be used with --reads-only or --reader")
    if args.remove_member and (args.reads_only or args.reader):
        die("--remove-member is a write; it can't be used with --reads-only or --reader")
    if args.reader:
        args.reads_only = True

    # The random tail keeps two runs started in the same second (or from two checkouts aimed at
    # the same workspace) from picking the same ID and so the same resource names.
    run_id = args.run_id or datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)
    check_run_id(run_id)
    run_dir = OUT / run_id
    # A reused ID would share a ledger and resource names with the earlier run, and the sweep would
    # treat that run's leftovers as this one's; reserving the folder atomically rules that out.
    reserve_run_dir(run_dir, {"runId": run_id, "started": now_iso(), "readsOnly": args.reads_only})
    c = make_client(run_dir, reader=args.reader, run_id=run_id)
    unknown = sorted(set(args.only or ()) - set(ORDER) - set(PAID_ORDER) - set(FAILOVER_ORDER))
    if unknown:
        die(f"no such scenario: {', '.join(unknown)}")
    paid_only = sorted(set(args.only or ()) & set(PAID_ORDER))
    if paid_only and not args.paid:
        die(f"{', '.join(paid_only)} need --paid")
    failover_only = sorted(set(args.only or ()) & set(FAILOVER_ORDER))
    if failover_only and not args.failover:
        die(f"{', '.join(failover_only)} need --paid --failover")
    c.paid = args.paid and not args.reads_only
    c.failover = args.failover and c.paid
    print(f"run {run_id} -> {run_dir}")

    if args.reads_only:
        # Print which workspace this key and owner actually point at, so a run against the wrong
        # one is obvious from its first lines.
        named = [o for o in c.list_all("/owners") if isinstance(o, dict) and o.get("id") == c.owner]
        print(f"workspace {c.owner}: {named[0].get('name')!r}" if named else f"workspace {c.owner}: not visible to this key")
    else:
        print(f"workspace {c.owner}: {verify_owner(c).get('name')!r}")
        check_member(c)
        if args.remove_member and not c.member:
            die("--remove-member needs RENDER_CONFORMANCE_MEMBER")
        c.remove_member = args.remove_member
        # This run's names must be free before it writes anything: the sweep reports unledgered
        # resources with them as this run's possible leftovers. Run IDs are random by default; a
        # chosen one may not be. The sweep never deletes by name alone, so this is about clear
        # reports, not safety.
        try:
            taken = sweep.names_in_use(c, name(run_id, ""))
        except ListError as e:
            die(f"couldn't check the workspace for this run's names: {e}")
        if taken:
            die(f"run ID {run_id!r}: the workspace already has "
                + ", ".join(f"{k} {i} {n}" for k, i, n in taken) + "; pick another run ID")
        c.writes_allowed = True

    failed = []
    if not args.reads_only:
        c.teardown = {}  # scenarios queue their deletes here; they run after the crawl
    try:
        if not args.reads_only:
            for mod_name in args.only or (ORDER + (PAID_ORDER if args.paid else [])
                                          + (FAILOVER_ORDER if args.failover else [])):
                print(f"== scenario {mod_name}")
                c.scenario = mod_name
                try:
                    importlib.import_module(f"scenarios.{mod_name}").run(c, run_id)
                except Exception:  # noqa: BLE001
                    traceback.print_exc()
                    failed.append(mod_name)
            c.scenario = None
        c.writes_allowed = False  # the crawl never writes
        if not args.no_crawl:
            print("== crawl")
            crawl = make_crawl(c, args.read_owner, args.samples, args.reader, os.environ)
            crawl.run()
            (run_dir / "crawl.json").write_text(json.dumps(crawl.status, indent=2, sort_keys=True))
    finally:
        left = 0
        if not args.reads_only:
            c.writes_allowed = True
            run_teardown(c)
            print("== sweep")
            left = sweep.sweep(c, name(run_id, ""))
    if failed:
        print(f"scenarios that raised: {', '.join(failed)}")
    print(f"done: {run_dir}")
    return 1 if failed or left else 0


if __name__ == "__main__":
    sys.exit(main())

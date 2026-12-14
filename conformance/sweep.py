#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["httpx>=0.27"]
# ///
"""Delete what conformance runs left behind in the conformance workspace.

    uv run conformance/sweep.py                       after a crashed or killed run
    uv run conformance/sweep.py --run-id <id>         also delete run <id>'s unledgered leftovers, by name
    uv run conformance/sweep.py --delete-unledgered   also delete `conformance-` resources no ledger lists

record.py calls sweep() at the end of every run, limited to that run.

1. Every ledger entry (this run's; with --run-id, only that run's; with neither, every run's under
   conformance/out/, so don't run it bare while another run is going) is deleted,
   newest first, if it still exists and is proven to belong to the conformance workspace: its
   `ownerId` (or `owner.id`) matches, or, for kinds that carry no owner (webhooks, registry
   credentials), it appears in the list filtered to that workspace. No owner proof, no delete.
   A project (deleting one deletes its environments) goes only if every environment it holds is
   ledgered; a project holding any other environment is left alone, in this pass and the next.
   Sandboxes are terminated rather than deleted, and are proven the workspace's through their
   group. Builds, snapshots and credentials in the kept sandbox group are deleted like any other
   ledgered resource; the group itself never is.
2. Resources in the workspace named exactly as this run names things (`conformance-<run-id>-<suffix>`,
   suffixes from scenarios.SUFFIXES) but in no ledger are reported and kept: a name is not proof
   that this run created them (another checkout may use the same run ID, or someone may have made
   or renamed one mid-run). A create that succeeded just before a crash never reached the ledger
   and lands here too; once a person has looked, `sweep.py --run-id <id>` deletes them. A project
   found this way has no ledgered environments, so even then it goes only if it has none. Other
   `conformance-` resources belong to some other run (perhaps one still going, or the free
   database scenarios/postgres.py leaves alone), so they're only listed, unless
   --delete-unledgered is given. Sandboxes and what's in the kept sandbox group aren't looked for
   by name: a lost sandbox ends at its timeout, and a lost snapshot expires (lib._check_sandbox),
   but a lost build or credential stays until someone deletes it.
3. Exits non-zero if anything it set out to delete is still there, whether ledgered (re-read by ID)
   or found by name. A list or ownership lookup that fails counts as a failure, never as "gone".
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib import KEPT_NAME, NAME_PREFIX, OUT, Client, ListError, error_message, foreign_environments, make_client, verify_owner  # noqa: E402
from scenarios import SUFFIXES, run_id_problem  # noqa: E402

# (list path, ledger kind). Children before parents: a project's environments go before it.
KINDS = [
    ("/disks", "disk"),  # a service's disk goes with it, but a leftover one is still reported
    ("/services", "service"),
    ("/build-sources", "build-source"),
    ("/workflows", "workflow"),
    ("/key-value", "key-value"),
    ("/postgres", "postgres"),
    ("/env-groups", "env-group"),
    ("/webhooks", "webhook"),
    ("/registrycredentials", "registry-credential"),
    ("/projects", "project"),
    ("/dedicated-ips", "dedicated-ip"),
]
LIST_PATH = {kind: path for path, kind in KINDS}

# Kinds whose GET carries no owner: they're the workspace's if their parent is. The parent's path is
# the first two segments of theirs (/sandbox-groups/{id}/credentials/{cid} -> /sandbox-groups/{id}).
PARENT = {"sandbox-credential": "sandbox-group", "sandbox-build": "sandbox-group",
          "sandbox-snapshot": "sandbox-group"}

# Kinds ended by a POST to their ledgered path rather than a DELETE. A terminated sandbox can still
# be read, so it counts as gone once its status says so.
TERMINATE = {"sandbox"}


def _entry_id(item, path: str) -> str:
    """The ID of one entry of an inventory list. An entry with none can't be judged, and dropping
    it could hide the very resource being looked for, so it fails the list."""
    if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
        raise ListError(f"GET {path}: an entry with no usable ID ({type(item).__name__})")
    return item["id"]


def _owner_of(item: dict) -> str | None:
    owner = item.get("owner")
    return item.get("ownerId") or (owner.get("id") if isinstance(owner, dict) else None)


class Owned:
    """Proof that a resource is in the conformance workspace, with each owner-filtered list read once."""

    def __init__(self, c: Client):
        self.c = c
        self._listed: dict[str, set[str]] = {}
        self.names: dict[str, str] = {}  # names of resources checked, by ID

    def listed(self, list_path: str) -> set[str]:
        if list_path not in self._listed:
            self._listed[list_path] = {_entry_id(x, list_path)
                                       for x in self.c.list_all(list_path, {"ownerId": self.c.owner})}
        return self._listed[list_path]

    def check(self, kind: str, id: str, path: str) -> bool:
        """Whether the resource at `path` still exists and is the conformance workspace's. False
        means gone (a 404) or proven foreign (another owner, or absent from the workspace's list).
        Raises ListError when it can't be told: any other status, a body that isn't the resource
        asked for, an environment with no project."""
        if kind in TERMINATE:
            path = path.removesuffix("/terminate")  # the ledger holds the path that ends it
        resp = self.c.request("get", path, record=False)
        if resp.status_code == 404:
            return False
        if resp.status_code != 200:
            raise ListError(f"GET {path} -> {resp.status_code}: {error_message(resp)}")
        try:
            body = resp.json()
        except ValueError as exc:
            raise ListError(f"GET {path}: invalid JSON") from exc
        if not isinstance(body, dict):
            raise ListError(f"GET {path}: expected an object, got {type(body).__name__}")
        if body.get("id") != id:
            raise ListError(f"GET {path}: answered with {body.get('id')!r}, not {id}")
        if isinstance(body.get("name"), str):
            self.names[id] = body["name"]
        if kind == "sandbox":
            # A sandbox carries no owner; its group does.
            if body.get("status") == "terminated":
                return False
            gid = body.get("sandboxGroupId")
            if not isinstance(gid, str) or not gid:
                raise ListError(f"GET {path}: sandbox has no sandboxGroupId")
            return self.check("sandbox-group", gid, f"/sandbox-groups/{gid}")
        if kind in PARENT:
            parent = "/".join(path.split("/")[:3])
            return self.check(PARENT[kind], parent.rsplit("/", 1)[1], parent)
        if kind == "environment":
            pid = body.get("projectId")
            if not isinstance(pid, str) or not pid:
                raise ListError(f"GET {path}: environment has no projectId")
            return self.check("project", pid, f"/projects/{pid}")
        owner = _owner_of(body)
        if owner is not None:
            return owner == self.c.owner
        list_path = LIST_PATH.get(kind)
        return list_path is not None and id in self.listed(list_path)


def _matches(name: str, prefix: str | None) -> bool:
    """prefix None: any `conformance-` name but KEPT_NAME. Otherwise exactly prefix + a known
    scenario suffix."""
    if name == KEPT_NAME:
        return False
    if prefix is None:
        return name.startswith(NAME_PREFIX)
    return name.startswith(prefix) and name[len(prefix):] in SUFFIXES


def _leftovers(c: Client, prefix: str | None) -> list[tuple[str, str, str]]:
    """Resources listed under the conformance workspace whose name _matches. The list is filtered
    by ownerId; an item that names a different owner anyway is skipped."""
    out = []
    for path, kind in KINDS:
        for item in c.list_all(path, {"ownerId": c.owner}):
            id = _entry_id(item, path)
            name = item.get("name")
            if not isinstance(name, str):
                # Every kind listed here has a name; without it, whether this is one of the names
                # being looked for can't be told, and skipping it could hide exactly that.
                raise ListError(f"GET {path}: {id} has no usable name ({type(name).__name__})")
            if _matches(name, prefix) and _owner_of(item) in (None, c.owner):
                out.append((kind, id, name))
    return out


def names_in_use(c: Client, prefix: str) -> list[tuple[str, str, str]]:
    """Resources already named as a run with this prefix will name its own. record.py refuses to
    start over any of them: the sweep's name pass would take them for this run's leftovers. Raises
    ListError if the workspace can't be inventoried."""
    return _leftovers(c, prefix)


def _delete_project(c: Client, pid: str) -> bool:
    """Delete the project, which takes its environments with it, only if every environment is
    ledgered. A project holding any other environment is kept: no pass adopts environments just
    because their project's name matches. Returns whether it deleted."""
    strangers = foreign_environments(c, pid)
    if strangers:
        print(f"  keeping project {pid}: environment(s) {', '.join(strangers)} weren't created by a conformance run")
        return False
    print(f"  deleting project {pid}")
    c.request("delete", f"/projects/{pid}", record=False)
    return True


def sweep(c: Client, prefix: str | None, extra_ledgers: list[Path] = (), delete_unledgered: bool = False,
          delete_named: bool = False) -> int:
    """Delete ledgered resources. Unledgered ones named as this run (`prefix`) names them are
    reported and kept, unless delete_named (a person asked for that run's leftovers by name); a
    prefix of None means no run's names. With delete_unledgered, every `conformance-` resource
    counts as unledgered-but-ours. Returns how many resources it meant to
    delete remain, or 1 if a list or lookup failed."""
    try:
        return _sweep(c, prefix, extra_ledgers, delete_unledgered, delete_named)
    except ListError as e:
        print(f"!!! couldn't finish the sweep: {e}")
        return 1


def _sweep(c: Client, prefix: str, extra_ledgers: list[Path], delete_unledgered: bool, delete_named: bool) -> int:
    owned = Owned(c)
    entries = list(c.ledger.entries)
    for lp in extra_ledgers:
        entries += [json.loads(l) for l in lp.read_text().splitlines() if l.strip()]
    # Every ledger entry the run loaded goes into the ledger before any delete, so a project's
    # environments from an older run's ledger count as ledgered.
    for e in entries:
        if e.get("delete") and e["id"] not in c.ledger.ids:
            c.ledger.add(e["id"], e["kind"], e["delete"], e.get("name"))
    done, deleted = set(), []
    for e in reversed(entries):
        if not e.get("delete") or e["id"] in done:
            continue
        done.add(e["id"])
        if not owned.check(e["kind"], e["id"], e["delete"]):
            continue
        if e["kind"] in PARENT:
            # Its parent may be the kept sandbox group, which the guard lets this run write into
            # only once it's known as kept. Owned.check just read the parent's name.
            parent = e["delete"].split("/")[2]
            if owned.names.get(parent) == KEPT_NAME:
                c.kept.add(parent)
        if e["kind"] == "project":
            # Deleted or not, it's re-read below: a project kept for a stranger environment counts as left.
            _delete_project(c, e["id"])
        elif e["kind"] in TERMINATE:
            print(f"  terminating {e['kind']} {e['id']} {e.get('name') or ''}")
            c.request("post", e["delete"], record=False)
        else:
            print(f"  deleting {e['kind']} {e['id']} {e.get('name') or ''}")
            c.request("delete", e["delete"], record=False)
        deleted.append(e)

    target = None if delete_unledgered else prefix
    if delete_unledgered or (delete_named and target is not None):
        for kind, id, name in _leftovers(c, target):
            if id in done:
                continue  # the ledger pass already decided; a project it kept stays kept
            print(f"  deleting leftover {kind} {id} {name}")
            c.ledger.add(id, kind, f"{LIST_PATH[kind]}/{id}", name)
            if kind == "project":
                # Its environments aren't ledgered (they would be if the project were), so this
                # keeps it unless it has none. It's then reported as left for a person to judge.
                _delete_project(c, id)
            else:
                c.request("delete", c.ledger.entries[-1]["delete"], record=False)

    time.sleep(10)  # datastore deletes are asynchronous; give them a moment to leave the lists
    # Ledgered deletes are re-read by ID: a DELETE that failed must not pass as "nothing left" just
    # because the name-based check below isn't looking for that resource.
    left = [(e["kind"], e["id"], e.get("name") or "") for e in deleted
            if owned.check(e["kind"], e["id"], e["delete"])]
    if target is not None or delete_unledgered:
        seen = {x[1] for x in left}
        named = [x for x in _leftovers(c, target) if x[1] not in seen]
        if named and not (delete_unledgered or delete_named):
            print(f"!!! named as this run names things but in no ledger, so kept; if this run made them,"
                  f" delete them with: uv run conformance/sweep.py --run-id {prefix[len(NAME_PREFIX):-1]}")
        left += named
    for kind, id, name in left:
        print(f"!!! still present: {kind} {id} {name}")
    if not delete_unledgered:
        others = [x for x in _leftovers(c, None) if x[1] not in {y[1] for y in left}
                  and not (target and _matches(x[2], target))]
        for kind, id, name in others:
            print(f"  not this run's, left alone: {kind} {id} {name}")
    if not left:
        print("  nothing left")
    return len(left)


def ledgers_to_load(out: Path, run_id: str | None, own_dir: Path) -> list[Path]:
    """With a run ID, only that run's ledger: recovering one run must not delete another's ledgered
    resources, which may still be in use. With none, every run's."""
    if run_id is not None:
        return [p for p in [out / run_id / "ledger.jsonl"] if p.exists()]
    return [p for p in out.glob("*/ledger.jsonl") if p.parent != own_dir]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--delete-unledgered", action="store_true",
                    help="also delete conformance- resources that no ledger lists")
    ap.add_argument("--run-id", help="also delete unledgered resources named exactly as this run names things")
    args = ap.parse_args()
    # `is not None`, not truthiness: an empty --run-id (say, from an unset shell variable) must be
    # refused, not read as "no run ID", which loads every run's ledger.
    if args.run_id is not None and args.delete_unledgered:
        # --delete-unledgered deletes every conformance- resource no loaded ledger lists, and --run-id
        # loads only that run's ledger, so together they'd delete other runs' resources.
        print("--run-id and --delete-unledgered can't be used together", file=sys.stderr)
        return 2
    if args.run_id is not None and (problem := run_id_problem(args.run_id)):
        print(problem, file=sys.stderr)
        return 2
    run_dir = OUT / ("sweep-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S"))
    c = make_client(run_dir)
    verify_owner(c)
    c.writes_allowed = True
    ledgers = ledgers_to_load(OUT, args.run_id, run_dir)
    # With no run of its own, only ledgered resources are deleted, unless a person names a run
    # (--run-id) or asks for every conformance- resource (--delete-unledgered).
    prefix = NAME_PREFIX + args.run_id + "-" if args.run_id else None
    return 1 if sweep(c, prefix, ledgers, args.delete_unledgered, delete_named=bool(args.run_id)) else 0


if __name__ == "__main__":
    sys.exit(main())

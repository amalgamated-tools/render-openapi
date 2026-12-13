#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["httpx>=0.27"]
# ///
"""Delete what conformance runs left behind in the conformance workspace.

    uv run conformance/sweep.py                       after a crashed or killed run
    uv run conformance/sweep.py --delete-unledgered   also delete `conformance-` resources no ledger lists

record.py calls sweep() at the end of every run, limited to that run.

1. Every ledger entry (this run's, or with no run, every run's under conformance/out/) is deleted,
   newest first, if it still exists and is proven to belong to the conformance workspace: its
   `ownerId` (or `owner.id`) matches, or, for kinds that carry no owner (webhooks, registry
   credentials), it appears in the list filtered to that workspace. No owner proof, no delete.
2. Resources in the workspace whose name carries this run's ID (`conformance-<run-id>-`) are
   deleted too: a create that succeeded just before a crash never reached the ledger. Other
   `conformance-` resources belong to some other run (perhaps one still going, or the free database
   scenarios/postgres.py leaves alone), so they're only listed, unless --delete-unledgered is given.
3. Exits non-zero, listing them, if anything matching remains. A list that can't be read to its end
   counts as a failure, never as "nothing left".
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib import NAME_PREFIX, OUT, Client, ListError, make_client, verify_owner  # noqa: E402

# (list path, ledger kind). Children before parents: a project's environments go before it.
KINDS = [
    ("/services", "service"),
    ("/key-value", "key-value"),
    ("/postgres", "postgres"),
    ("/env-groups", "env-group"),
    ("/webhooks", "webhook"),
    ("/registrycredentials", "registry-credential"),
    ("/projects", "project"),
]
LIST_PATH = {kind: path for path, kind in KINDS}


def _owner_of(item: dict) -> str | None:
    owner = item.get("owner")
    return item.get("ownerId") or (owner.get("id") if isinstance(owner, dict) else None)


class Owned:
    """Proof that a resource is in the conformance workspace, with each owner-filtered list read once."""

    def __init__(self, c: Client):
        self.c = c
        self._listed: dict[str, set[str]] = {}

    def listed(self, list_path: str) -> set[str]:
        if list_path not in self._listed:
            self._listed[list_path] = {x["id"] for x in self.c.list_all(list_path, {"ownerId": self.c.owner})
                                       if isinstance(x, dict) and "id" in x}
        return self._listed[list_path]

    def check(self, kind: str, id: str, path: str) -> bool:
        """Whether the resource at `path` still exists and is the conformance workspace's."""
        resp = self.c.request("get", path, record=False)
        if resp.status_code != 200:
            return False
        body = resp.json()
        if not isinstance(body, dict):
            return False
        if kind == "environment":
            pid = body.get("projectId")
            return bool(pid) and self.check("project", pid, f"/projects/{pid}")
        owner = _owner_of(body)
        if owner is not None:
            return owner == self.c.owner
        list_path = LIST_PATH.get(kind)
        return list_path is not None and id in self.listed(list_path)


def _leftovers(c: Client, prefix: str) -> list[tuple[str, str, str]]:
    """Resources listed under the conformance workspace whose name starts with prefix. The list is
    filtered by ownerId; an item that names a different owner anyway is skipped."""
    out = []
    for path, kind in KINDS:
        for item in c.list_all(path, {"ownerId": c.owner}):
            if isinstance(item, dict) and str(item.get("name", "")).startswith(prefix):
                if _owner_of(item) in (None, c.owner):
                    out.append((kind, item["id"], item["name"]))
    return out


def _delete_project(c: Client, pid: str) -> None:
    for env in c.list_all("/environments", {"projectId": [pid]}):
        if isinstance(env, dict) and env.get("id"):
            if env["id"] not in c.ledger.ids:
                c.ledger.add(env["id"], "environment", f"/environments/{env['id']}", env.get("name"))
            c.request("delete", f"/environments/{env['id']}", record=False)
    c.request("delete", f"/projects/{pid}", record=False)


def sweep(c: Client, prefix: str, extra_ledgers: list[Path] = (), delete_unledgered: bool = False) -> int:
    """Delete ledgered resources, then unledgered ones named with `prefix` (this run's names). With
    delete_unledgered, every `conformance-` resource counts as unledgered-but-ours. Returns how many
    matching resources remain, or 1 if a list couldn't be read."""
    try:
        return _sweep(c, prefix, extra_ledgers, delete_unledgered)
    except ListError as e:
        print(f"!!! couldn't finish the sweep: {e}")
        return 1


def _sweep(c: Client, prefix: str, extra_ledgers: list[Path], delete_unledgered: bool) -> int:
    owned = Owned(c)
    entries = list(c.ledger.entries)
    for lp in extra_ledgers:
        entries += [json.loads(l) for l in lp.read_text().splitlines() if l.strip()]
    done = set()
    for e in reversed(entries):
        if not e.get("delete") or e["id"] in done:
            continue
        done.add(e["id"])
        if not owned.check(e["kind"], e["id"], e["delete"]):
            continue
        if e["id"] not in c.ledger.ids:
            c.ledger.add(e["id"], e["kind"], e["delete"], e.get("name"))
        print(f"  deleting {e['kind']} {e['id']} {e.get('name') or ''}")
        if e["kind"] == "project":
            _delete_project(c, e["id"])
        else:
            c.request("delete", e["delete"], record=False)

    target = NAME_PREFIX if delete_unledgered else prefix
    for kind, id, name in _leftovers(c, target):
        print(f"  deleting leftover {kind} {id} {name}")
        c.ledger.add(id, kind, f"{LIST_PATH[kind]}/{id}", name)
        if kind == "project":
            _delete_project(c, id)
        else:
            c.request("delete", c.ledger.entries[-1]["delete"], record=False)

    time.sleep(10)  # datastore deletes are asynchronous; give them a moment to leave the lists
    left = _leftovers(c, target)
    for kind, id, name in left:
        print(f"!!! still present: {kind} {id} {name}")
    if target != NAME_PREFIX:
        others = [x for x in _leftovers(c, NAME_PREFIX) if not x[2].startswith(target)]
        for kind, id, name in others:
            print(f"  not this run's, left alone: {kind} {id} {name}")
    if not left:
        print("  nothing left")
    return len(left)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--delete-unledgered", action="store_true",
                    help="also delete conformance- resources that no ledger lists")
    args = ap.parse_args()
    run_dir = OUT / ("sweep-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S"))
    c = make_client(run_dir)
    verify_owner(c)
    c.writes_allowed = True
    ledgers = [p for p in OUT.glob("*/ledger.jsonl") if p.parent != run_dir]
    # With no run of its own, only ledgered resources are deleted unless --delete-unledgered: a prefix
    # no resource name can start with keeps step 2 from matching anything.
    return 1 if sweep(c, "\0", ledgers, args.delete_unledgered) else 0


if __name__ == "__main__":
    sys.exit(main())

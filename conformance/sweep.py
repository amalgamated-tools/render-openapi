#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["httpx>=0.27"]
# ///
"""Delete what conformance runs left behind in the conformance workspace.

    uv run conformance/sweep.py

record.py calls sweep() at the end of every run. Run it on its own after a crashed or killed run.

1. Every ledger entry (this run's, or with no run, every run's under conformance/out/) that still
   exists and belongs to the conformance workspace is deleted, newest first.
2. Every resource in the conformance workspace whose name starts with `conformance-` is deleted.
   It is added to the ledger first, since the client refuses to delete anything the ledger lacks.
3. Exits non-zero, listing them, if any `conformance-` resources remain.
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib import NAME_PREFIX, OUT, Client, make_client, unwrap, verify_owner  # noqa: E402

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


def _belongs(c: Client, path: str) -> bool:
    resp = c.request("get", path, record=False)
    if resp.status_code != 200:
        return False
    body = resp.json()
    return isinstance(body, dict) and body.get("ownerId", c.owner) == c.owner


def _leftovers(c: Client) -> list[tuple[str, str, str]]:
    out = []
    for path, kind in KINDS:
        for item in c.list_all(path, {"ownerId": c.owner}):
            if isinstance(item, dict) and str(item.get("name", "")).startswith(NAME_PREFIX):
                if item.get("ownerId", c.owner) == c.owner:
                    out.append((kind, item["id"], item["name"]))
    return out


def _delete_project(c: Client, pid: str) -> None:
    for env in c.list_all("/environments", {"projectId": [pid]}):
        if isinstance(env, dict) and env.get("id"):
            if env["id"] not in c.ledger.ids:
                c.ledger.add(env["id"], "environment", f"/environments/{env['id']}", env.get("name"))
            c.request("delete", f"/environments/{env['id']}", record=False)
    c.request("delete", f"/projects/{pid}", record=False)


def sweep(c: Client, extra_ledgers: list[Path] = ()) -> int:
    entries = list(c.ledger.entries)
    for lp in extra_ledgers:
        entries += [json.loads(l) for l in lp.read_text().splitlines() if l.strip()]
    done = set()
    for e in reversed(entries):
        if not e.get("delete") or e["id"] in done:
            continue
        done.add(e["id"])
        if not _belongs(c, e["delete"]):
            continue
        if e["id"] not in c.ledger.ids:
            c.ledger.add(e["id"], e["kind"], e["delete"], e.get("name"))
        print(f"  deleting {e['kind']} {e['id']} {e.get('name') or ''}")
        if e["kind"] == "project":
            _delete_project(c, e["id"])
        else:
            c.request("delete", e["delete"], record=False)

    for kind, id, name in _leftovers(c):
        print(f"  deleting leftover {kind} {id} {name}")
        c.ledger.add(id, kind, f"/{dict((k, p) for p, k in KINDS)[kind].strip('/')}/{id}", name)
        if kind == "project":
            _delete_project(c, id)
        else:
            c.request("delete", c.ledger.entries[-1]["delete"], record=False)

    time.sleep(10)  # datastore deletes are asynchronous; give them a moment to leave the lists
    left = _leftovers(c)
    for kind, id, name in left:
        print(f"!!! still present: {kind} {id} {name}")
    if not left:
        print("  nothing left")
    return len(left)


def main() -> int:
    run_dir = OUT / ("sweep-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S"))
    c = make_client(run_dir)
    verify_owner(c)
    c.writes_allowed = True
    ledgers = [p for p in OUT.glob("*/ledger.jsonl") if p.parent != run_dir]
    return 1 if sweep(c, ledgers) else 0


if __name__ == "__main__":
    sys.exit(main())

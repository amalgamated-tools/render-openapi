"""Write scenarios. Each module defines `run(c: Client, run_id: str)`, which creates resources named
`conformance-<run-id>-...` in the conformance workspace, exercises create -> read -> update -> delete
on them, and deletes them in a `finally`. Every exchange is recorded by the client.

Deletes don't run when the scenario does: `delete` and `later` queue them on `c.teardown`, and
record.py runs the queue after the read crawl, so the crawl sees live resources. Each scenario's
queue runs in the order it was built; scenarios are torn down last-first.

Steps whose outcome the spec is unsure about (a status code documented wrongly, a body Render may
reject) go through `try_step`, which records the exchange and carries on, so one surprise doesn't
cost the rest of the scenario. Anything the scenario depends on goes through `c.ok`, which raises.
"""
from __future__ import annotations

import re
import time
import traceback
from typing import Any, Callable

from lib import ListError, error_message, foreign_environments

# Order matters only for readability of the exchange log; each scenario is self-contained.
ORDER = ["workspace", "members", "env_groups", "webhooks", "projects", "registry_credentials", "static_site", "web_service",
         "key_value", "postgres", "blueprints"]
# Run only with --paid: most create services on the starter plan, billed by the minute while they
# exist (a run keeps them for well under an hour). postgres_kept is the exception: its database
# (lib.KEPT_NAME) stays from run to run and is billed every month until it's deleted by hand.
PAID_ORDER = ["paid_service", "cron_job", "disk_restore", "postgres_kept", "sandboxes", "workflows", "dedicated_ips"]
# Run only with --paid --failover: a high-availability Postgres on a pro plan, several times the cost
# of anything in PAID_ORDER, so never part of a plain --paid run.
FAILOVER_ORDER = ["postgres_failover"]


# Every suffix a scenario names a resource with. The sweep matches this run's leftovers by exact
# name, not by prefix, so run `test` never claims `conformance-test-other-prj` from run `test-other`.
SUFFIXES = {
    "bp", "bp-renamed", "bs", "bs-evg", "bs-renamed", "cron", "cron-renamed", "dip", "dip-renamed", "disk", "disk-renamed", "dom", "evg",
    "evg-renamed", "kv", "kv-redis", "kv-renamed", "paid", "paid-preview", "paid-renamed", "pg",
    "pg-ha", "pg-pitr", "pg-renamed", "prj", "prj-evg", "prj-renamed", "rgc", "rgc-renamed", "srv", "srv-evg",
    "sbx", "sbx-build", "sbx-cred", "sbx-restored", "sbx-snap", "sbx-snap-fs", "srv-renamed", "web", "web-renamed", "wfl", "whk",
}


# The first word of every suffix. A run ID ending in one of them would let names collide across
# runs: run `x` names an env group `conformance-x-srv-evg`, which is run `x-srv`'s `evg`.
_SUFFIX_HEADS = {s.split("-")[0] for s in SUFFIXES}


def run_id_problem(run_id: str) -> str | None:
    """Why run_id can't be used, or None. record.py and sweep.py --run-id both check it."""
    if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", run_id):
        return f"run ID {run_id!r}: use lowercase letters, digits and single dashes"
    if run_id.rsplit("-", 1)[-1] in _SUFFIX_HEADS:
        return f"run ID {run_id!r} can't end in -{run_id.rsplit('-', 1)[-1]}, a resource name suffix"
    return None


def name(run_id: str, what: str) -> str:
    if what and what not in SUFFIXES:
        raise ValueError(f"resource name suffix {what!r} is not in scenarios.SUFFIXES")
    return f"conformance-{run_id}-{what}"


def try_step(label: str, fn: Callable[[], Any]) -> Any:
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 - a step failing is a finding, not a crash
        print(f"    step {label!r} failed: {e}")
        return None


def later(c, fn: Callable[[], Any]) -> None:
    """Run fn at teardown, or now if this client has no teardown queue."""
    queue = getattr(c, "teardown", None)
    if queue is None:
        fn()
    else:
        queue.setdefault(c.scenario, []).append(fn)


def delete(c, path: str) -> None:
    """Delete at teardown, tolerating a resource that's already gone."""
    later(c, lambda: _delete_now(c, path))


def delete_project(c, pid: str) -> None:
    """Delete a project at teardown, unless it then holds an environment this run didn't create.
    Deleting a project deletes its environments, so the check runs just before the DELETE, not when
    the scenario queued it. A kept project is ledgered, so the sweep reports it as left over."""
    def run():
        try:
            strangers = foreign_environments(c, pid)
        except ListError as e:
            print(f"    keeping project {pid}: couldn't list its environments: {e}")
            return
        if strangers:
            print(f"    keeping project {pid}: environment(s) {', '.join(strangers)} weren't created by this run")
            return
        _delete_now(c, f"/projects/{pid}")
    later(c, run)


def _delete_now(c, path: str) -> None:
    try:
        resp = c.request("delete", path)
        if resp.status_code not in (200, 202, 204, 404, 410):
            print(f"    cleanup DELETE {path} -> {resp.status_code}: {error_message(resp)}")
    except Exception:  # noqa: BLE001
        traceback.print_exc()


def wait_for(c, path: str, field: str, want: set[str], timeout: int = 600, every: int = 15) -> dict | None:
    """Poll a GET until body[field] is one of `want`, and return the last body read (None if the last
    read failed). Every read is recorded, so the checker sees each state on the way. Doesn't raise
    on timeout: callers that need the state check what comes back."""
    deadline = time.time() + timeout
    while True:
        resp = c.request("get", path)
        body = resp.json() if resp.status_code == 200 and resp.content else None
        if isinstance(body, dict) and body.get(field) in want:
            return body
        if time.time() > deadline:
            return body
        time.sleep(every)


DEPLOY_DONE = {"live", "build_failed", "update_failed", "canceled", "deactivated", "pre_deploy_failed"}


def settle_deploys(c, base: str, timeout: int = 600, every: int = 15) -> bool:
    """Wait until none of the service's recent deploys is still in flight. Every poll is recorded.
    Returns whether they settled."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        resp = c.request("get", f"{base}/deploys", params={"limit": 10})
        rows = resp.json() if resp.status_code == 200 else None
        if isinstance(rows, list) and all(
                (r.get("deploy") or {}).get("status") in DEPLOY_DONE for r in rows if isinstance(r, dict)):
            return True
        time.sleep(every)
    print(f"    deploys on {base} still in flight after {timeout}s")
    return False


def run_teardown(c) -> None:
    """Run every queued teardown: scenarios last-first, each one's steps in order."""
    queue, c.teardown = c.teardown, None
    for scenario, steps in reversed(list(queue.items())):
        print(f"== teardown {scenario}")
        c.scenario = scenario
        for fn in steps:
            try:
                fn()
            except Exception:  # noqa: BLE001 - keep tearing down; the sweep catches the rest
                traceback.print_exc()
    c.scenario = None

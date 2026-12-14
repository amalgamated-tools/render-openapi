"""Export and point-in-time recovery on a paid Postgres (paid, --paid only).

A free database can't export ("database is a free tier database"), and recovery needs backups, which
a database made during a run doesn't have yet. So this scenario keeps one database on
lib.POSTGRES_PAID_PLAN with a 1 GB disk, named KEPT_NAME, across runs. Nothing ledgers it, so teardown
never deletes it, and the sweep skips the name. The guard lets a run only export it and recover from
it (KEPT_WRITES).

- First run: creates the database and waits for it to be available.
- Every run: starts an export, and waits for it to appear in the export list after the recovery. Before then, if
  `GET /recovery` says AVAILABLE, restores the database to its earliest restore point (`startsAt`) as
  a new database, named for this run. That new database is billed on the same plan until teardown deletes it, so the
  scenario waits for it to be available and queues its delete straight away.

To remove the kept database for good, delete `conformance-kept` in the dashboard.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

from lib import KEPT_NAME, MAX_POSTGRES_DISK_GB, POSTGRES_PAID_PLAN, ListError, error_message

from . import delete, name, wait_for

VERSION = "17"
REGION = "oregon"
LIVE = "available"
# Tests shorten these.
EXPORT_TIMEOUT = 2700  # from the export's start, so it includes the recovery
RECOVERY_TIMEOUT = 1800
EVERY = 15


def _find(c) -> dict | None:
    """The kept database, or None if the workspace provably has none. A failed or malformed list
    raises (ListError) rather than read as "none", which would create a second paid database."""
    listed = c.list_all("/postgres", {"name": KEPT_NAME, "ownerId": c.owner})
    for p in listed:
        if not (isinstance(p, dict) and isinstance(p.get("id"), str) and p["id"] and isinstance(p.get("name"), str)):
            raise ListError(f"GET /postgres: an entry without an id or name: {p!r:.200}")
    found = [p for p in listed if p["name"] == KEPT_NAME]
    if len(found) > 1:
        raise RuntimeError(f"{len(found)} databases named {KEPT_NAME}; delete the extras by hand")
    if not found:
        return None
    pg = found[0]
    owner = (pg.get("owner") or {}).get("id") if isinstance(pg.get("owner"), dict) else None
    # A name alone isn't enough: it must also be the database this scenario creates, so a different
    # one that happens to share the name is left alone. A recovery copies the disk, which a recovery
    # body can't shrink, so a bigger or autoscaling disk would make a billed copy outside the guard's
    # limits: a missing or malformed disk field counts as a mismatch too.
    size = pg.get("diskSizeGB")
    if (owner != c.owner or pg.get("plan") != POSTGRES_PAID_PLAN or pg.get("version") != VERSION
            or pg.get("region") != REGION or pg.get("highAvailabilityEnabled") or pg.get("readReplicas")
            or type(size) is not int or size != MAX_POSTGRES_DISK_GB
            or pg.get("diskAutoscalingEnabled") is not False):
        raise RuntimeError(f"{pg['id']} is named {KEPT_NAME} but isn't the kept database this scenario "
                           f"creates (plan {pg.get('plan')!r}, version {pg.get('version')!r}, region "
                           f"{pg.get('region')!r}, diskSizeGB {size!r}, diskAutoscalingEnabled "
                           f"{pg.get('diskAutoscalingEnabled')!r}); rename or delete it by hand")
    return pg


def _create(c) -> str:
    pg = c.ok("post", "/postgres", json_body={
        "name": KEPT_NAME, "ownerId": c.owner, "plan": POSTGRES_PAID_PLAN, "version": VERSION,
        "region": REGION, "diskSizeGB": MAX_POSTGRES_DISK_GB,
    })
    pid = pg["id"]
    c.kept.add(pid)
    print(f"    created kept database {pid}; point-in-time recovery needs its backups, which take a while")
    return pid


def _exports(c, pid: str) -> set[str]:
    listed = c.ok("get", f"/postgres/{pid}/export")
    if listed is None:
        return set()
    if not isinstance(listed, list) or not all(isinstance(e, dict) and isinstance(e.get("id"), str) for e in listed):
        # Not the body: an export carries a signed link to the dump.
        raise RuntimeError(f"GET /postgres/{pid}/export: expected a list of exports with string IDs, "
                           f"got {type(listed).__name__}")
    return {e["id"] for e in listed}


def _start_export(c, pid: str) -> tuple[set[str], float]:
    """Start an export. Returns the exports listed before it, and when it started."""
    before = _exports(c, pid)
    c.ok("post", f"/postgres/{pid}/export")
    return before, time.monotonic()


def _await_export(c, pid: str, before: set[str], started: float) -> None:
    """Only a list read that starts by the deadline counts, and the last wait is cut to fit."""
    deadline = started + EXPORT_TIMEOUT
    while True:
        new = _exports(c, pid) - before
        if new:
            print(f"    export {sorted(new)[0]} of {pid} is listed")
            return
        left = deadline - time.monotonic()
        if left <= 0:
            raise RuntimeError(f"/postgres/{pid}: no new export listed {EXPORT_TIMEOUT}s after starting one")
        time.sleep(min(EVERY, left))


def _parse(ts) -> datetime | None:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")) if isinstance(ts, str) else None
    except ValueError:
        return None


def _restore_time(info: dict, now: datetime) -> datetime | None:
    """The earliest restore point, `startsAt`, in UTC and to the microsecond: rounding a fraction
    up could step past a window that's a single point. None if it's missing, malformed, without an
    offset or in the future. The response doesn't give the latest point, which can lag well
    behind now: a database whose window opened at 20:19 still had 20:19 as its latest point at
    20:26, and Render refused 20:21. `startsAt` is the only time the API says is in the window."""
    at = _parse(info.get("startsAt"))
    if at is None or at.tzinfo is None:
        return None
    at = at.astimezone(timezone.utc)
    return at if at <= now else None


def _format(at: datetime) -> str:
    """UTC, with a fraction only if there is one."""
    at = at.astimezone(timezone.utc)
    return at.strftime("%Y-%m-%dT%H:%M:%S.%fZ" if at.microsecond else "%Y-%m-%dT%H:%M:%SZ")


def _recover(c, run_id: str, pid: str) -> None:
    info = c.ok("get", f"/postgres/{pid}/recovery")
    status = info.get("recoveryStatus") if isinstance(info, dict) else None
    if status != "AVAILABLE":
        print(f"    recovery of {pid} is {status!r}, not AVAILABLE; skipping it this run")
        return
    at = _restore_time(info, datetime.now(timezone.utc))
    if at is None:
        print(f"    recovery of {pid} has no usable startsAt ({info.get('startsAt')!r}); skipping it")
        return
    restore = name(run_id, "pg-pitr")
    resp = c.request("post", f"/postgres/{pid}/recovery", json_body={
        "restoreName": restore, "restoreTime": _format(at),
    })
    # An error body has an `id` of its own, so only a success's ID may be ledgered and deleted.
    if resp.status_code >= 300:
        raise RuntimeError(f"POST /postgres/{pid}/recovery -> {resp.status_code}: {error_message(resp)}")
    try:
        body = resp.json() if resp.content else None
    except ValueError:
        body = None
    new = body.get("id") if isinstance(body, dict) else None
    if not (isinstance(new, str) and new.startswith("dpg-") and new != pid and body.get("name") == restore):
        # The sweep finds it by name if Render made it anyway.
        raise RuntimeError(f"POST /postgres/{pid}/recovery: the response isn't a new database named {restore} "
                           f"(id {new!r}, name {body.get('name') if isinstance(body, dict) else None!r})")
    # Ledgered and queued for deletion before anything else can fail: it's billed.
    c.ledger.add(new, "postgres", f"/postgres/{new}", restore)
    delete(c, f"/postgres/{new}")
    done = wait_for(c, f"/postgres/{new}", "status", {LIVE, "recovery_failed", "unavailable", "suspended"},
                    timeout=RECOVERY_TIMEOUT, every=EVERY)
    got = (done or {}).get("status")
    if got != LIVE:
        raise RuntimeError(f"recovered database {new} is {got!r}, not {LIVE}")
    print(f"    restored {pid} to {_format(at)} as {new}; it's deleted at teardown")


def run(c, run_id):
    pg = _find(c)
    if pg is None:
        pid = _create(c)
    else:
        pid = pg["id"]
        c.kept.add(pid)
    done = wait_for(c, f"/postgres/{pid}", "status", {LIVE, "unavailable", "suspended", "recovery_failed"},
                    timeout=RECOVERY_TIMEOUT, every=EVERY)
    if (done or {}).get("status") != LIVE:
        raise RuntimeError(f"kept database {pid} is {(done or {}).get('status')!r}, not {LIVE}")
    # An export isn't listed until it's done, which can take a while, so the recovery runs meanwhile.
    # A failed recovery still waits for the export, so one run reports both.
    before, started = _start_export(c, pid)
    try:
        _recover(c, run_id, pid)
    finally:
        _await_export(c, pid, before, started)

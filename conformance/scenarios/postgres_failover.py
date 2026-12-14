"""Fail over a high-availability Postgres (--paid --failover only).

Failover needs high availability, which needs a plan of the pro_* kind, several times the cost of the
kept database. So this runs only with its own flag, never with plain --paid. It creates a database on
lib.POSTGRES_HA_PLAN with high availability and a 1 GB disk, named for this run, and queues its delete
first. It waits for the database to be available, triggers a failover (retrying a `500` while the
standby gets ready), and waits for the database to be available again. Teardown deletes it.
"""

from __future__ import annotations

import time

from lib import MAX_POSTGRES_DISK_GB, POSTGRES_HA_PLAN, error_message

from . import delete, name, wait_for

VERSION = "17"
REGION = "oregon"
LIVE = "available"
DONE = {LIVE, "unavailable", "suspended", "recovery_failed"}
# Tests shorten these.
CREATE_TIMEOUT = 1800
SETTLE_TIMEOUT = 900
EVERY = 15
# After the failover is accepted, how long before reading the status: Render may still report the
# old state for a moment.
SETTLE_DELAY = 30
FAILOVER_RETRY = 900
FAILOVER_EVERY = 60


def _failover(c, base: str) -> None:
    """The failover is what this scenario exists for, so a refused one fails it. A `500` is retried
    for FAILOVER_RETRY seconds: Render answers that when it's asked straight after the database
    becomes available, before its standby is ready, and the API doesn't show the standby. No
    request starts after the deadline, and the last wait is cut to fit."""
    deadline = time.monotonic() + FAILOVER_RETRY
    while True:
        resp = c.request("post", f"{base}/failover")
        if resp.status_code < 300:
            return
        failed = RuntimeError(f"POST {base}/failover -> {resp.status_code}: {error_message(resp)}")
        left = deadline - time.monotonic()
        if resp.status_code != 500 or left <= 0:
            raise failed
        print(f"    failover -> 500; the standby may not be ready, trying again in {min(FAILOVER_EVERY, left):.0f}s")
        time.sleep(min(FAILOVER_EVERY, left))


def run(c, run_id):
    pg = c.ok("post", "/postgres", json_body={
        "name": name(run_id, "pg-ha"), "ownerId": c.owner, "plan": POSTGRES_HA_PLAN, "version": VERSION,
        "region": REGION, "diskSizeGB": MAX_POSTGRES_DISK_GB, "enableHighAvailability": True,
    })
    pid = pg["id"]
    c.ledger.add(pid, "postgres", f"/postgres/{pid}", pg.get("name"))
    delete(c, f"/postgres/{pid}")
    base = f"/postgres/{pid}"
    body = wait_for(c, base, "status", DONE, timeout=CREATE_TIMEOUT, every=EVERY) or {}
    if body.get("status") != LIVE:
        raise RuntimeError(f"{pid} is {body.get('status')!r} after creating it, not {LIVE}")
    if body.get("highAvailabilityEnabled") is not True:
        raise RuntimeError(f"{pid} is available but highAvailabilityEnabled is {body.get('highAvailabilityEnabled')!r}")
    _failover(c, base)
    time.sleep(SETTLE_DELAY)
    body = wait_for(c, base, "status", DONE, timeout=SETTLE_TIMEOUT, every=EVERY) or {}
    if body.get("status") != LIVE:
        raise RuntimeError(f"{pid} is {body.get('status')!r} after the failover, not {LIVE}")
    print(f"    failed over {pid}; it's available again and deleted at teardown")

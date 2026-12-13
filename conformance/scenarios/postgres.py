"""A free Postgres database. A workspace may only have one, so if one already exists this scenario
reads it and leaves it alone; otherwise it creates one, waits for it, reads it and its sub-resources,
renames it, and tries every action a free database may allow: an export, a database user, a restart,
suspend and resume. Which of those a free plan refuses is itself recorded. Then it deletes it."""
import re

from lib import ListError

from . import delete, name, try_step, wait_for

READS = ["", "/connection-info", "/recovery", "/export", "/credentials"]
LIVE = {"available"}


def run(c, run_id):
    # A workspace may have one free database, so a failed or malformed list must stop the run, not
    # read as "none" (list_all raises ListError for a failed page).
    existing = c.list_all("/postgres", {"ownerId": c.owner})
    if any(not isinstance(p, dict) or not p.get("id") or not isinstance(p.get("plan"), str) for p in existing):
        raise ListError("GET /postgres: an entry without an id or plan")
    free = [p for p in existing if p["plan"] == "free"]
    if free:
        print(f"    a free database already exists ({free[0]['id']}); reading it without create/delete")
        for suffix in READS:
            c.request("get", f"/postgres/{free[0]['id']}{suffix}")
        return

    pg = c.ok("post", "/postgres", json_body={
        "name": name(run_id, "pg"), "ownerId": c.owner, "plan": "free", "version": "17", "region": "oregon",
    })
    pid = pg["id"]
    c.ledger.add(pid, "postgres", f"/postgres/{pid}", pg.get("name"))
    try:
        wait_for(c, f"/postgres/{pid}", "status", {"available", "unavailable", "suspended"}, timeout=900)
        for suffix in READS:
            c.request("get", f"/postgres/{pid}{suffix}")
        try_step("rename", lambda: c.ok("patch", f"/postgres/{pid}", json_body={"name": name(run_id, "pg-renamed")}))
        c.request("get", f"/postgres/{pid}")

        # Actions. Each answers 202 (or 4xx on a plan that can't); the state it leads to is waited for.
        c.request("post", f"/postgres/{pid}/export")
        c.request("get", f"/postgres/{pid}/export")
        user = "conf_" + re.sub(r"[^a-z0-9]", "_", run_id.lower())[-20:]
        if c.request("post", f"/postgres/{pid}/credentials", json_body={"username": user}).status_code < 300:
            # A new user becomes the default, and Render refuses to delete the default. So delete
            # whichever user isn't the default now: normally the one the database was created with.
            # The database is this run's, so every user in it is too.
            users = c.request("get", f"/postgres/{pid}/credentials").json() or []
            spare = [u["username"] for u in users if isinstance(u, dict) and not u.get("default")]
            if spare:
                c.request("delete", f"/postgres/{pid}/credentials/{spare[0]}")
        if c.request("post", f"/postgres/{pid}/restart").status_code < 300:
            wait_for(c, f"/postgres/{pid}", "status", LIVE, timeout=600)
        if c.request("post", f"/postgres/{pid}/suspend").status_code < 300:
            wait_for(c, f"/postgres/{pid}", "status", {"suspended"}, timeout=300)
            c.request("post", f"/postgres/{pid}/resume")
            wait_for(c, f"/postgres/{pid}", "status", LIVE, timeout=600)
    finally:
        delete(c, f"/postgres/{pid}")

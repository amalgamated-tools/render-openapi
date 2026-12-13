"""A free Postgres database. A workspace may only have one, so if one already exists this scenario
reads it and leaves it alone; otherwise it creates one, waits for it, reads it and its sub-resources,
renames it and deletes it."""
from lib import unwrap

from . import delete, name, try_step, wait_for

READS = ["", "/connection-info", "/recovery", "/export", "/credentials"]


def run(c, run_id):
    existing = [unwrap(x) for x in (c.request("get", "/postgres", params={"ownerId": c.owner}).json() or [])]
    free = [p for p in existing if isinstance(p, dict) and p.get("plan") == "free"]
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
    finally:
        delete(c, f"/postgres/{pid}")

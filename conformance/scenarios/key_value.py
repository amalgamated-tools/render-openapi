"""A free Key Value instance: create, wait until it's available, read it and its connection info
(redacted in the recording), rename, delete."""
from . import delete, name, try_step, wait_for


def run(c, run_id):
    kv = c.ok("post", "/key-value", json_body={
        "name": name(run_id, "kv"), "ownerId": c.owner, "plan": "free", "region": "oregon",
    })
    kid = kv["id"]
    c.ledger.add(kid, "key-value", f"/key-value/{kid}", kv.get("name"))
    try:
        wait_for(c, f"/key-value/{kid}", "status", {"available", "unavailable", "suspended"}, timeout=600)
        c.request("get", f"/key-value/{kid}/connection-info")
        c.request("get", f"/redis/{kid}")
        try_step("rename", lambda: c.ok("patch", f"/key-value/{kid}", json_body={"name": name(run_id, "kv-renamed")}))
        c.request("get", "/key-value", params={"ownerId": c.owner})
    finally:
        delete(c, f"/key-value/{kid}")

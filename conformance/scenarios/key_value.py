"""Free Key Value instances, through both the /key-value paths and their deprecated /redis aliases.

The first instance is created with POST /key-value, read (connection info is redacted in the
recording), renamed, suspended and resumed, then renamed, suspended and resumed again through
/redis and deleted with DELETE /redis. A workspace may hold only one free instance, so that delete
has to finish before the second one, created with POST /redis, can exist. The second stays up for
the crawl and is torn down with DELETE /key-value."""
import time

from . import delete, name, try_step, wait_for

READY = {"available", "unavailable", "suspended"}


def _gone(c, path: str, timeout: int = 300) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if c.request("get", path, record=False).status_code == 404:
            return True
        time.sleep(10)
    return False


def _suspend_resume(c, base: str, kid: str) -> None:
    """Suspend then resume. Suspend answers 202 with no body, so success is judged by the status
    the instance reaches, and resume is attempted either way."""
    c.request("post", f"{base}/{kid}/suspend")
    wait_for(c, f"{base}/{kid}", "status", {"suspended"}, timeout=180, every=10)
    c.request("post", f"{base}/{kid}/resume")
    wait_for(c, f"{base}/{kid}", "status", {"available"}, timeout=300, every=10)


def run(c, run_id):
    kv = c.ok("post", "/key-value", json_body={
        "name": name(run_id, "kv"), "ownerId": c.owner, "plan": "free", "region": "oregon",
    })
    kid = kv["id"]
    c.ledger.add(kid, "key-value", f"/key-value/{kid}", kv.get("name"))
    try:
        wait_for(c, f"/key-value/{kid}", "status", READY, timeout=600)
        c.request("get", f"/key-value/{kid}/connection-info")
        c.request("get", f"/redis/{kid}")
        try_step("rename", lambda: c.ok("patch", f"/key-value/{kid}", json_body={"name": name(run_id, "kv-renamed")}))
        c.request("get", "/key-value", params={"ownerId": c.owner})
        _suspend_resume(c, "/key-value", kid)

        # The same instance through the deprecated /redis aliases.
        try_step("rename via /redis", lambda: c.ok("patch", f"/redis/{kid}", json_body={"name": name(run_id, "kv")}))
        c.request("get", "/redis", params={"ownerId": c.owner})
        _suspend_resume(c, "/redis", kid)
        c.request("delete", f"/redis/{kid}")
        if not _gone(c, f"/key-value/{kid}"):
            print(f"    {kid} still there after DELETE /redis; skipping POST /redis")
            return
    finally:
        delete(c, f"/key-value/{kid}")  # a 404 by then is fine

    r = c.ok("post", "/redis", json_body={
        "name": name(run_id, "kv-redis"), "ownerId": c.owner, "plan": "free", "region": "oregon",
    })
    rid = r["id"]
    c.ledger.add(rid, "key-value", f"/key-value/{rid}", r.get("name"))
    try:
        wait_for(c, f"/redis/{rid}", "status", READY, timeout=600)
        c.request("get", f"/redis/{rid}/connection-info")
    finally:
        delete(c, f"/key-value/{rid}")

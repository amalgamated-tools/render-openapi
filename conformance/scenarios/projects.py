"""Projects and environments: create a project with one environment, add a second, move an env group
into it and back out, rename both, delete in reverse
(after the crawl, like every scenario's deletes)."""
from . import delete, delete_project, later, name, try_step


def run(c, run_id):
    p = c.ok("post", "/projects", json_body={
        "name": name(run_id, "prj"), "ownerId": c.owner, "environments": [{"name": "production"}],
    })
    pid = p["id"]
    c.ledger.add(pid, "project", f"/projects/{pid}", p.get("name"))
    for eid in p.get("environmentIds") or []:
        c.ledger.add(eid, "environment", f"/environments/{eid}")
    evg = None
    try:
        c.ok("get", f"/projects/{pid}")
        try_step("rename project", lambda: c.ok("patch", f"/projects/{pid}", json_body={"name": name(run_id, "prj-renamed")}))
        e = c.ok("post", "/environments", json_body={"name": "staging", "projectId": pid})
        eid = e["id"]
        c.ledger.add(eid, "environment", f"/environments/{eid}", e.get("name"))
        c.ok("get", f"/environments/{eid}")
        c.request("get", "/environments", params={"projectId": pid})
        try_step("rename env", lambda: c.ok("patch", f"/environments/{eid}", json_body={"name": "staging-renamed"}))

        g = c.ok("post", "/env-groups", json_body={"name": name(run_id, "prj-evg"), "ownerId": c.owner, "envVars": []})
        evg = g["id"]
        c.ledger.add(evg, "env-group", f"/env-groups/{evg}", g.get("name"))
        try_step("add resources", lambda: c.ok("post", f"/environments/{eid}/resources", json_body={"resourceIds": [evg]}))
        c.ok("get", f"/environments/{eid}")
        try_step("remove resources", lambda: c.ok("delete", f"/environments/{eid}/resources", params={"resourceIds": [evg]}))
        delete(c, f"/environments/{eid}")
        # Deleting a project's last environment: Render answered 500 on 2026-12-13 rather than a 4xx.
        # Recorded deliberately so the report shows whether that's still so; the project delete
        # below removes it either way.
        for env_id in p.get("environmentIds") or []:
            later(c, lambda env_id=env_id: c.request("delete", f"/environments/{env_id}"))
    finally:
        if evg:
            delete(c, f"/env-groups/{evg}")
        delete_project(c, pid)

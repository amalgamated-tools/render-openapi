"""Env groups: create with an env var and a secret file, read each back, rename, add and remove a var
and a file, delete. Linking a service is in static_site.py, which has a service to link."""
from . import delete, name, try_step


def run(c, run_id):
    g = c.ok("post", "/env-groups", json_body={
        "name": name(run_id, "evg"), "ownerId": c.owner,
        "envVars": [{"key": "CONFORMANCE_A", "value": "a"}],
        "secretFiles": [{"name": "conformance-a.txt", "content": "a"}],
    })
    gid = g["id"]
    c.ledger.add(gid, "env-group", f"/env-groups/{gid}", g.get("name"))
    try:
        c.ok("get", f"/env-groups/{gid}")
        try_step("get var", lambda: c.ok("get", f"/env-groups/{gid}/env-vars/CONFORMANCE_A"))
        try_step("get file", lambda: c.ok("get", f"/env-groups/{gid}/secret-files/conformance-a.txt"))
        try_step("rename", lambda: c.ok("patch", f"/env-groups/{gid}", json_body={"name": name(run_id, "evg-renamed")}))
        try_step("put var", lambda: c.ok("put", f"/env-groups/{gid}/env-vars/CONFORMANCE_B", json_body={"value": "b"}))
        try_step("put generated var", lambda: c.ok("put", f"/env-groups/{gid}/env-vars/CONFORMANCE_GEN",
                                                   json_body={"generateValue": True}))
        try_step("put file", lambda: c.ok("put", f"/env-groups/{gid}/secret-files/conformance-b.txt",
                                          json_body={"content": "b"}))
        c.ok("get", f"/env-groups/{gid}")
        c.request("get", "/env-groups", params={"ownerId": c.owner})
        c.request("delete", f"/env-groups/{gid}/env-vars/CONFORMANCE_B")
        c.request("delete", f"/env-groups/{gid}/secret-files/conformance-b.txt")
    finally:
        delete(c, f"/env-groups/{gid}")

"""Registry credentials, with a dummy Docker Hub login. Render may validate the token and refuse it;
that refusal is recorded like any other exchange."""
from . import delete, name


def run(c, run_id):
    body = {"name": name(run_id, "rgc"), "registry": "DOCKER", "username": "render-conformance",
            "authToken": "not-a-real-token", "ownerId": c.owner}
    resp = c.request("post", "/registrycredentials", json_body=body)
    if resp.status_code >= 300:
        print(f"    create refused ({resp.status_code}); skipping the rest")
        return
    rid = resp.json()["id"]
    c.ledger.add(rid, "registry-credential", f"/registrycredentials/{rid}", body["name"])
    try:
        c.ok("get", f"/registrycredentials/{rid}")
        c.request("patch", f"/registrycredentials/{rid}", json_body=dict(body, name=name(run_id, "rgc-renamed")))
        c.request("get", "/registrycredentials", params={"ownerId": c.owner})
    finally:
        delete(c, f"/registrycredentials/{rid}")

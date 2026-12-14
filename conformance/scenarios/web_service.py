"""A free web service from Render's public Express example, plus a build source.

The service gets the operations a static site can't have: restart, a second deploy and a rollback
to the first, a cache purge, and the scaling call a free plan should refuse (what it answers is
recorded). Free plans are enforced by the guard.

The build source is built from the same repo. It exercises its env vars, secret files, an env group
link, a build, and linking the web service with `serviceScope: none`, so the link deploys nothing.
Builds use the workspace's included pipeline minutes."""
import time

from . import delete, name, try_step, wait_for

REPO = "https://github.com/render-examples/express-hello-world"
DONE = {"live", "build_failed", "update_failed", "canceled", "deactivated", "pre_deploy_failed"}


def run(c, run_id):
    created = c.ok("post", "/services", json_body={
        "type": "web_service", "name": name(run_id, "web"), "ownerId": c.owner,
        "repo": REPO, "branch": "main", "autoDeploy": "no",
        "serviceDetails": {"runtime": "node", "plan": "free", "region": "oregon",
                           "envSpecificDetails": {"buildCommand": "yarn", "startCommand": "node app.js"}},
    })
    svc = created.get("service", created)
    sid = svc["id"]
    c.ledger.add(sid, "service", f"/services/{sid}", svc.get("name"))
    # Queued first: teardown runs deletes in the order they were queued, and Render refuses (409) to
    # delete a build source while a service is still connected to it.
    delete(c, f"/services/{sid}")
    first = created.get("deployId")
    if first:
        wait_for(c, f"/services/{sid}/deploys/{first}", "status", DONE, timeout=900)
    try_step("log stream", lambda: _log_stream(c, sid))
    try_step("rename", lambda: c.ok("patch", f"/services/{sid}", json_body={"name": name(run_id, "web-renamed")}))

    second = try_step("deploy", lambda: c.ok("post", f"/services/{sid}/deploys", json_body={"clearCache": "do_not_clear"}))
    if isinstance(second, dict) and second.get("id"):
        c.ledger.add(second["id"], "deploy")
        wait_for(c, f"/services/{sid}/deploys/{second['id']}", "status", DONE, timeout=900)
    if first:
        c.ledger.add(first, "deploy")
        rb = try_step("rollback", lambda: c.ok("post", f"/services/{sid}/rollback", json_body={"deployId": first}))
        if isinstance(rb, dict) and rb.get("id"):
            c.ledger.add(rb["id"], "deploy")
            wait_for(c, f"/services/{sid}/deploys/{rb['id']}", "status", DONE, timeout=900)

    try_step("restart", lambda: c.ok("post", f"/services/{sid}/restart"))
    c.request("post", f"/services/{sid}/cache/purge")
    # A free instance can't scale; the refusal is a finding.
    c.request("post", f"/services/{sid}/scale", json_body={"numInstances": 1})
    c.request("get", f"/services/{sid}/instances")
    c.request("get", f"/services/{sid}/events")

    _build_source(c, run_id, sid)


def _log_stream(c, sid):
    """Subscribe to the service's logs. Render replays recent lines on connect
    (api-accommodations.md), and a service that has built has some, so lines arrive at once."""
    status, got = c.subscribe("/logs/subscribe", {"ownerId": c.owner, "resource": [sid]}, messages=5, timeout=30)
    if status != 101:
        raise RuntimeError(f"GET /logs/subscribe -> {status}, not a WebSocket")
    if not got:
        raise RuntimeError("GET /logs/subscribe: no log lines in 30s, though the service has built")
    for m in got:
        labels = m.get("labels") if isinstance(m, dict) else None
        if not any(isinstance(l, dict) and l.get("name") == "resource" and l.get("value") == sid
                   for l in labels or []):
            raise RuntimeError(f"GET /logs/subscribe: a line not labelled resource={sid}: {labels!r:.200}")


def _build_source(c, run_id, sid):
    created = c.request("post", "/build-sources", json_body={
        "ownerId": c.owner, "name": name(run_id, "bs"),
        "git": {"repoUrl": REPO, "branch": "main", "runtime": "node", "buildCommand": "yarn", "region": "oregon"},
        "envVars": [{"key": "CONFORMANCE_A", "value": "a"}],
    })
    if created.status_code >= 300:
        print(f"    build sources unavailable here: {created.status_code}")
        return
    bs = created.json()
    bid = bs["id"]
    # Queued after the service's delete, so teardown deletes the service (and its link) first.
    c.ledger.add(bid, "build-source", f"/build-sources/{bid}", bs.get("name"))
    delete(c, f"/build-sources/{bid}")
    base = f"/build-sources/{bid}"
    c.request("get", base)
    c.request("get", "/build-sources", params={"ownerId": c.owner})
    try_step("rename build source", lambda: c.ok("patch", base, json_body={"name": name(run_id, "bs-renamed")}))

    try_step("put vars", lambda: c.ok("put", f"{base}/env-vars", json_body=[{"key": "CONFORMANCE_A", "value": "a"},
                                                                            {"key": "CONFORMANCE_B", "value": "b"}]))
    try_step("put var", lambda: c.ok("put", f"{base}/env-vars/CONFORMANCE_C", json_body={"value": "c"}))
    c.request("get", f"{base}/env-vars")
    c.request("get", f"{base}/env-vars/CONFORMANCE_C")
    c.request("delete", f"{base}/env-vars/CONFORMANCE_C")

    try_step("put files", lambda: c.ok("put", f"{base}/secret-files", json_body=[{"name": "conformance-a.txt", "content": "a"}]))
    try_step("put file", lambda: c.ok("put", f"{base}/secret-files/conformance-b.txt", json_body={"content": "b"}))
    c.request("get", f"{base}/secret-files")
    c.request("get", f"{base}/secret-files/conformance-b.txt")
    c.request("delete", f"{base}/secret-files/conformance-b.txt")

    g = c.ok("post", "/env-groups", json_body={"name": name(run_id, "bs-evg"), "ownerId": c.owner, "envVars": []})
    c.ledger.add(g["id"], "env-group", f"/env-groups/{g['id']}", g.get("name"))
    delete(c, f"/env-groups/{g['id']}")
    try_step("link env group", lambda: c.ok("post", f"{base}/env-groups/{g['id']}"))
    try_step("unlink env group", lambda: c.ok("delete", f"{base}/env-groups/{g['id']}"))

    try_step("link service", lambda: c.ok("post", f"{base}/services", json_body={"serviceIds": [sid],
                                                                                 "deploy": {"serviceScope": "none"}}))
    build = try_step("build", lambda: c.ok("post", f"{base}/builds", json_body={"deploy": {"serviceScope": "none"}}))
    if isinstance(build, dict) and build.get("id"):
        c.ledger.add(build["id"], "build")
        _wait_build(c, f"{base}/builds/{build['id']}")
    c.request("get", f"{base}/builds")


def _wait_build(c, path: str, timeout: int = 600) -> None:
    """A build's state is `buildRun.status`, free text (see Scripts/build-source-quirks.py), so this
    waits for any status that reads as finished. Every poll is recorded."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        resp = c.request("get", path)
        run = resp.json().get("buildRun") if resp.status_code == 200 else None
        status = str(run.get("status", "")).lower() if isinstance(run, dict) else ""
        if resp.status_code != 200 or any(w in status for w in ("succeed", "success", "fail", "cancel", "live")):
            break
        time.sleep(15)

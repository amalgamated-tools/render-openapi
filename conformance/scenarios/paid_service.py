"""A starter-plan web service from the public nginx image, for what free services can't do (--paid).

It gets an image preview, a deploy that is canceled, suspend and resume, scaling to two instances
and back, autoscaling set and removed, a one-off job that is canceled, and a 1 GB disk (created,
renamed, its snapshots listed and a restore attempted, then deleted). The guard holds the plan to
`starter`, instances to 2 and the disk to 1 GB.

The disk comes last: Render doesn't allow previews or scaling past one instance on a service with
a disk. Everything is billed by the minute while it exists.
"""
import time

from . import delete, name, try_step, wait_for

IMAGE = "docker.io/library/nginx:latest"
DONE = {"live", "build_failed", "update_failed", "canceled", "deactivated", "pre_deploy_failed"}
JOB_DONE = {"succeeded", "failed", "canceled"}


def _service(c, created) -> str:
    svc = created.get("service", created)
    sid = svc["id"]
    c.ledger.add(sid, "service", f"/services/{sid}", svc.get("name"))
    delete(c, f"/services/{sid}")
    return sid


def run(c, run_id):
    created = c.ok("post", "/services", json_body={
        "type": "web_service", "name": name(run_id, "paid"), "ownerId": c.owner,
        "image": {"ownerId": c.owner, "imagePath": IMAGE},
        "serviceDetails": {"runtime": "image", "plan": "starter", "region": "oregon", "numInstances": 1},
    })
    sid = _service(c, created)
    base = f"/services/{sid}"
    first = created.get("deployId")
    if first:
        c.ledger.add(first, "deploy")
        wait_for(c, f"{base}/deploys/{first}", "status", DONE, timeout=600)
    try_step("rename", lambda: c.ok("patch", base, json_body={"name": name(run_id, "paid-renamed")}))

    preview = try_step("preview", lambda: c.ok("post", f"{base}/preview",
                                               json_body={"imagePath": "nginx:stable", "name": name(run_id, "paid-preview")}))
    if isinstance(preview, dict) and isinstance(preview.get("service"), dict):
        _service(c, preview)

    # Started and canceled at once, so the cancel has something in flight to stop.
    dep = try_step("deploy", lambda: c.ok("post", f"{base}/deploys", json_body={}))
    if isinstance(dep, dict) and dep.get("id"):
        c.ledger.add(dep["id"], "deploy")
        c.request("post", f"{base}/deploys/{dep['id']}/cancel")
        wait_for(c, f"{base}/deploys/{dep['id']}", "status", DONE, timeout=600)

    c.request("post", f"{base}/suspend")
    wait_for(c, base, "suspended", {"suspended"}, timeout=180, every=10)
    c.request("post", f"{base}/resume")
    wait_for(c, base, "suspended", {"not_suspended"}, timeout=180, every=10)

    c.request("post", f"{base}/scale", json_body={"numInstances": 2})
    c.request("get", f"{base}/instances")
    c.request("post", f"{base}/scale", json_body={"numInstances": 1})
    # Autoscaling needs a Professional workspace; a refusal is recorded as a finding.
    c.request("put", f"{base}/autoscaling", json_body={
        "enabled": True, "min": 1, "max": 2,
        "criteria": {"cpu": {"enabled": True, "percentage": 80}, "memory": {"enabled": False, "percentage": 80}},
    })
    c.request("delete", f"{base}/autoscaling")

    _job(c, base)
    # Resume and scaling start deploys, and Render refuses a disk while any is pending.
    _settle(c, base)
    _disk(c, run_id, sid)
    c.request("get", f"{base}/events")


def _settle(c, base, timeout=600, every=15):
    """Wait until none of the service's recent deploys is still in flight. Polls aren't recorded."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        resp = c.request("get", f"{base}/deploys", params={"limit": 10}, record=False)
        rows = resp.json() if resp.status_code == 200 else None
        if isinstance(rows, list) and all(
                (r.get("deploy") or {}).get("status") in DONE for r in rows if isinstance(r, dict)):
            return
        time.sleep(every)
    print(f"  deploys on {base} still in flight after {timeout}s; trying the disk anyway")


def _job(c, base):
    job = try_step("job", lambda: c.ok("post", f"{base}/jobs", json_body={"startCommand": "sleep 300"}))
    c.request("get", f"{base}/jobs")
    if not (isinstance(job, dict) and job.get("id")):
        return
    c.ledger.add(job["id"], "job")
    path = f"{base}/jobs/{job['id']}"
    c.request("get", path)
    c.request("post", f"{path}/cancel")
    wait_for(c, path, "status", JOB_DONE, timeout=300, every=10)


def _disk(c, run_id, sid):
    disk = try_step("disk", lambda: c.ok("post", "/disks", json_body={
        "name": name(run_id, "disk"), "sizeGB": 1, "mountPath": "/var/conformance", "serviceId": sid}))
    if not (isinstance(disk, dict) and disk.get("id")):
        return
    did = disk["id"]
    path = f"/disks/{did}"
    c.ledger.add(did, "disk", path, disk.get("name"))
    c.request("get", "/disks", params={"ownerId": c.owner})
    c.request("get", path)
    try_step("rename disk", lambda: c.ok("patch", path, json_body={"name": name(run_id, "disk-renamed")}))
    snaps = c.request("get", f"{path}/snapshots")
    listed = snaps.json() if snaps.status_code == 200 else None
    # Snapshots are taken daily, so a new disk has none; restoring an unknown key records the error
    # shape instead. A restore of a real snapshot would redeploy onto the same empty data.
    key = listed[0].get("snapshotKey") if isinstance(listed, list) and listed and isinstance(listed[0], dict) else None
    c.request("post", f"{path}/snapshots/restore", json_body={"snapshotKey": key or "conformance-no-such-snapshot"})
    # Deleted here rather than at teardown, so DELETE /disks is recorded: the service's own delete
    # takes the disk with it.
    c.request("delete", path)

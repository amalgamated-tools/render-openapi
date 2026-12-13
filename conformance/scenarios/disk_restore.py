"""Restore a real disk snapshot (paid, --paid only).

Render snapshots disks once a day and has no call to take one on demand, so a disk created by a run
never has a snapshot to restore. This scenario keeps one starter service with a 1 GB disk, both named
KEPT_NAME, across runs: nothing ledgers them, so teardown never deletes them, and the sweep skips the
name. The guard lets a run only suspend, resume and restore a snapshot onto them (KEPT_WRITES).

- First run: creates the service with its disk, waits for the deploy, suspends it, and stops. That
  costs the disk (about $0.25 a month) and, if Render bills suspended services, the service.
- Later runs: list the disk's snapshots. With none yet, stop. Otherwise resume the service, restore
  the newest snapshot, wait for the deploys it starts, check the service is live, and suspend again.

Whether Render keeps snapshotting a suspended service's disk is one of the things this finds out: if
the disk is days old and still has no snapshots, it doesn't.

To remove the kept service for good, delete `conformance-kept` in the dashboard.
"""

from __future__ import annotations

from lib import KEPT_NAME

from . import DEPLOY_DONE, settle_deploys, try_step, wait_for

IMAGE = "docker.io/library/nginx:alpine"
MOUNT = "/var/conformance"


def _find(c) -> dict | None:
    resp = c.request("get", "/services", params={"name": KEPT_NAME, "ownerId": c.owner, "limit": 20})
    rows = resp.json() if resp.status_code == 200 else None
    found = [r.get("service", r) for r in rows or [] if isinstance(r, dict)]
    found = [s for s in found if s.get("name") == KEPT_NAME and s.get("ownerId") == c.owner]
    if len(found) > 1:
        raise RuntimeError(f"{len(found)} services named {KEPT_NAME}; delete the extras by hand")
    return found[0] if found else None


def _create(c) -> None:
    created = c.ok("post", "/services", json_body={
        "type": "web_service", "name": KEPT_NAME, "ownerId": c.owner,
        "image": {"ownerId": c.owner, "imagePath": IMAGE},
        "serviceDetails": {"runtime": "image", "plan": "starter", "region": "oregon", "numInstances": 1,
                           "disk": {"name": KEPT_NAME, "mountPath": MOUNT, "sizeGB": 1}},
    })
    svc = created.get("service", created)
    sid = svc["id"]
    c.kept.add(sid)
    print(f"    created kept service {sid}; its first snapshot should be ready in about a day")
    if created.get("deployId"):
        wait_for(c, f"/services/{sid}/deploys/{created['deployId']}", "status", DEPLOY_DONE, timeout=600)
    settle_deploys(c, f"/services/{sid}")
    c.request("post", f"/services/{sid}/suspend")


def run(c, run_id):  # noqa: ARG001 - the kept service has a fixed name, not a per-run one
    svc = _find(c)
    if svc is None:
        _create(c)
        return
    sid = svc["id"]
    base = f"/services/{sid}"
    c.kept.add(sid)

    disks = c.request("get", "/disks", params={"serviceId": sid, "ownerId": c.owner})
    rows = disks.json() if disks.status_code == 200 else None
    found = [r.get("disk", r) for r in rows or [] if isinstance(r, dict)]
    disk = next((d for d in found if isinstance(d, dict) and d.get("serviceId") == sid), None)
    if disk is None:
        raise RuntimeError(f"kept service {sid} has no disk; delete it by hand and rerun to recreate it")
    did = disk["id"]
    c.kept.add(did)
    path = f"/disks/{did}"

    snaps = c.request("get", f"{path}/snapshots")
    listed = snaps.json() if snaps.status_code == 200 else None
    listed = [s.get("snapshot", s) for s in listed or [] if isinstance(s, dict)]
    listed = [s for s in listed if isinstance(s, dict) and s.get("snapshotKey")]
    if not listed:
        print(f"    kept disk {did} (created {disk.get('createdAt')}) has no snapshots yet; "
              f"suspended={svc.get('suspended')}")
        return
    newest = max(listed, key=lambda s: s.get("createdAt") or "")

    try:
        if svc.get("suspended") == "suspended":
            c.request("post", f"{base}/resume")
            settle_deploys(c, base)
        try_step("restore snapshot", lambda: c.ok("post", f"{path}/snapshots/restore",
                                                  json_body={"snapshotKey": newest["snapshotKey"]}))
        settle_deploys(c, base)
        c.request("get", base)
        c.request("get", f"{base}/deploys", params={"limit": 5})
        c.request("get", f"{base}/events")
    finally:
        # Suspend again even when a step failed, so the service isn't left billing between runs.
        c.request("post", f"{base}/suspend")

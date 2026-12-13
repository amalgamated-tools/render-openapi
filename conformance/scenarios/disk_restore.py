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

from lib import KEPT_NAME, ListError

from . import DEPLOY_DONE, settle_deploys, wait_for

IMAGE = "docker.io/library/nginx:alpine"
MOUNT = "/var/conformance"


def _find(c) -> dict | None:
    """The kept service, or None if the workspace provably has none. A failed or malformed list
    raises (ListError) rather than read as "none", which would create a second paid service."""
    listed = c.list_all("/services", {"name": KEPT_NAME, "ownerId": c.owner})
    # Every entry must be readable before any is ruled out: one without a name could be the kept
    # service, and missing it would create a second one.
    for s in listed:
        if not (isinstance(s, dict) and isinstance(s.get("id"), str) and s["id"]
                and isinstance(s.get("name"), str) and isinstance(s.get("ownerId"), str)):
            raise ListError(f"GET /services: an entry without an id, name or ownerId: {s!r:.200}")
    found = [s for s in listed if s["name"] == KEPT_NAME]
    if len(found) > 1:
        raise RuntimeError(f"{len(found)} services named {KEPT_NAME}; delete the extras by hand")
    if not found:
        return None
    svc = found[0]
    # A name alone isn't enough to let a run restore onto it: it must also be the service this
    # scenario creates, so a different service that happens to share the name is left alone.
    if svc.get("ownerId") != c.owner or svc.get("type") != "web_service" or svc.get("imagePath") != IMAGE:
        raise RuntimeError(f"{svc.get('id')} is named {KEPT_NAME} but isn't the kept service this "
                           "scenario creates; rename or delete it by hand")
    return svc


def _disk(c, sid: str) -> dict:
    listed = c.list_all("/disks", {"serviceId": sid, "ownerId": c.owner})
    if any(not isinstance(d, dict) or not isinstance(d.get("serviceId"), str) for d in listed):
        raise ListError("GET /disks: an entry without a serviceId")
    disks = [d for d in listed if d["serviceId"] == sid]
    if len(disks) != 1:
        raise RuntimeError(f"kept service {sid} has {len(disks)} disks, not 1; delete it by hand and "
                           "rerun to recreate it")
    disk = disks[0]
    if disk.get("name") != KEPT_NAME or disk.get("mountPath") != MOUNT or not disk.get("id"):
        raise RuntimeError(f"kept service {sid}'s disk isn't the one this scenario creates "
                           f"(name {disk.get('name')!r}, mount {disk.get('mountPath')!r})")
    return disk


def _snapshots(c, did: str) -> list[dict]:
    listed = c.ok("get", f"/disks/{did}/snapshots")
    if listed is None:
        return []
    if not isinstance(listed, list):
        raise RuntimeError(f"GET /disks/{did}/snapshots: expected a list, got {type(listed).__name__}")
    return [s for s in listed if isinstance(s, dict) and s.get("snapshotKey")]


def _suspend(c, sid: str) -> None:
    """Suspend and confirm it took: the kept service is outside the ledger and the sweep, so if it
    is left running nothing else will stop it."""
    base = f"/services/{sid}"
    try:
        already = (c.ok("get", base) or {}).get("suspended") == "suspended"
    except Exception as e:  # noqa: BLE001 - not knowing its state is a reason to suspend, not to skip it
        print(f"    couldn't read kept service {sid} ({e}); suspending anyway")
        already = False
    if not already:
        c.ok("post", f"{base}/suspend")
        body = wait_for(c, base, "suspended", {"suspended"}, timeout=180, every=10)
        if (body or {}).get("suspended") != "suspended":
            raise RuntimeError(f"kept service {sid} did not suspend; suspend it in the dashboard, "
                               "or it bills until someone does")
    print(f"    kept service {sid} is suspended")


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
    try:
        if created.get("deployId"):
            wait_for(c, f"/services/{sid}/deploys/{created['deployId']}", "status", DEPLOY_DONE, timeout=600)
        settle_deploys(c, f"/services/{sid}")
    finally:
        _suspend(c, sid)


def run(c, run_id):  # noqa: ARG001 - the kept service has a fixed name, not a per-run one
    svc = _find(c)
    if svc is None:
        _create(c)
        return
    sid = svc["id"]
    base = f"/services/{sid}"
    # Check the disk before the service is allowed any write: a service whose disk isn't the kept one
    # gets nothing, not even the suspend below.
    disk = _disk(c, sid)
    did = disk["id"]
    path = f"/disks/{did}"
    c.kept.update((sid, did))
    try:
        listed = _snapshots(c, did)
        if not listed:
            print(f"    kept disk {did} (created {disk.get('createdAt')}) has no snapshots yet; "
                  f"suspended={svc.get('suspended')}")
            return
        newest = max(listed, key=lambda s: s.get("createdAt") or "")
        if svc.get("suspended") == "suspended":
            c.ok("post", f"{base}/resume")
            settle_deploys(c, base)
        # The restore is what this scenario exists for, so a refused one fails it.
        c.ok("post", f"{path}/snapshots/restore", json_body={"snapshotKey": newest["snapshotKey"]})
        if not settle_deploys(c, base):
            raise RuntimeError(f"kept service {sid}: deploys still in flight after the restore")
        deploys = c.ok("get", f"{base}/deploys", params={"limit": 5})
        latest = (deploys[0].get("deploy") or {}) if isinstance(deploys, list) and deploys else {}
        if latest.get("status") != "live":
            raise RuntimeError(f"kept service {sid}: latest deploy after the restore is "
                               f"{latest.get('status')!r}, not live")
        state = c.ok("get", base) or {}
        if state.get("suspended") != "not_suspended":
            raise RuntimeError(f"kept service {sid} is {state.get('suspended')!r} after the restore, not running")
        print(f"    restored snapshot {newest['snapshotKey']} onto {did}; deploy {latest.get('id')} is live")
        c.request("get", f"{base}/events")
    finally:
        # Every path ends suspended, including a run that finds the service running (say, after an
        # earlier run failed to suspend it) and one where a step raised.
        _suspend(c, sid)

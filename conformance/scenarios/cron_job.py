"""A starter-plan cron job from the public busybox image (--paid).

Its schedule is once a year, so it only runs when the scenario triggers it: one run is started,
then canceled while its `sleep` is still going. Billed by the minute while it runs.
"""
import time

from . import delete, name, try_step, wait_for

IMAGE = "docker.io/library/busybox:latest"
DONE = {"live", "build_failed", "update_failed", "canceled", "deactivated", "pre_deploy_failed"}


def run(c, run_id):
    created = c.ok("post", "/services", json_body={
        "type": "cron_job", "name": name(run_id, "cron"), "ownerId": c.owner,
        "image": {"ownerId": c.owner, "imagePath": IMAGE},
        "serviceDetails": {"runtime": "image", "plan": "starter", "region": "oregon", "schedule": "0 0 1 1 *",
                           "envSpecificDetails": {"dockerCommand": "sleep 120"}},
    })
    svc = created.get("service", created)
    sid = svc["id"]
    c.ledger.add(sid, "service", f"/services/{sid}", svc.get("name"))
    delete(c, f"/services/{sid}")
    if created.get("deployId"):
        c.ledger.add(created["deployId"], "deploy")
        wait_for(c, f"/services/{sid}/deploys/{created['deployId']}", "status", DONE, timeout=600)
    try_step("rename", lambda: c.ok("patch", f"/services/{sid}", json_body={
        "name": name(run_id, "cron-renamed"), "serviceDetails": {"schedule": "0 0 2 1 *"}}))

    started = c.request("post", f"/cron-jobs/{sid}/runs")
    if started.status_code == 200 and isinstance(started.json(), dict) and started.json().get("id"):
        c.ledger.add(started.json()["id"], "cron-run")
    time.sleep(20)  # let the run start, so the cancel has something to stop
    c.request("delete", f"/cron-jobs/{sid}/runs")
    c.request("get", f"/services/{sid}/events")

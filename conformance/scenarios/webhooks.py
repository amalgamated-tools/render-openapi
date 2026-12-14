"""Webhooks: create disabled (so nothing is ever delivered), read, change the event filter to empty
(which Render then reports as `eventFilter: null`), list deliveries, delete."""
from . import delete, name, try_step


def run(c, run_id):
    w = c.ok("post", "/webhooks", json_body={
        "ownerId": c.owner, "name": name(run_id, "whk"), "url": "https://example.com/render-conformance",
        "enabled": False, "eventFilter": ["deploy_ended"],
    })
    wid = w["id"]
    c.ledger.add(wid, "webhook", f"/webhooks/{wid}", w.get("name"))
    try:
        c.ok("get", f"/webhooks/{wid}")
        try_step("clear filter", lambda: c.ok("patch", f"/webhooks/{wid}", json_body={"eventFilter": []}))
        c.ok("get", f"/webhooks/{wid}")
        c.request("get", "/webhooks", params={"ownerId": c.owner})
        c.request("get", f"/webhooks/{wid}/events")
    finally:
        delete(c, f"/webhooks/{wid}")

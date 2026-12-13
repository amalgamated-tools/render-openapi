"""A dedicated IP set: create, wait for its IPs, read, rename, list, and delete at teardown (after
the crawl, so the crawl reads it too). Paid: $100 a month while it exists, so a run costs cents.

A deleted set still counts against the workspace's limit of 4 through a retention window, so
several runs close together can be refused with "This workspace is limited to N Dedicated IPs".
That refusal skips the scenario rather than failing it; any other refusal fails it."""
from . import delete, name, wait_for

REGION = "oregon"
SETTLED = {"RUNNING", "FAILED"}


def run(c, run_id):
    body = {"name": name(run_id, "dip"), "description": "conformance run; deleted at teardown",
            "ownerId": c.owner, "region": REGION}
    resp = c.request("post", "/dedicated-ips", json_body=body)
    if resp.status_code >= 300:
        msg = resp.text
        if "limited to" in msg and "Dedicated IP" in msg:
            print(f"    create refused at the workspace's limit ({resp.status_code}); skipping")
            return
        raise RuntimeError(f"POST /dedicated-ips -> {resp.status_code}: {msg[:300]}")
    dip = resp.json()["id"]
    path = f"/dedicated-ips/{dip}"
    c.ledger.add(dip, "dedicated-ip", path, body["name"])
    delete(c, path)

    got = wait_for(c, path, "status", SETTLED, timeout=600, every=15)
    status = (got or {}).get("status")
    if status != "RUNNING":
        raise RuntimeError(f"dedicated IP set {dip} is {status!r}, not RUNNING, after 10 minutes")
    if not got.get("ips"):
        raise RuntimeError(f"dedicated IP set {dip} is RUNNING with no IPs")
    print(f"    {dip} RUNNING with {len(got['ips'])} IP(s)")

    renamed = c.ok("patch", path, json_body={"name": name(run_id, "dip-renamed"),
                                             "description": "conformance run; renamed"})
    if renamed.get("name") != name(run_id, "dip-renamed"):
        raise RuntimeError(f"PATCH {path} answered with name {renamed.get('name')!r}")
    listed = c.ok("get", "/dedicated-ips", params={"ownerId": c.owner})
    if dip not in {x.get("id") for x in listed if isinstance(x, dict)}:
        raise RuntimeError(f"GET /dedicated-ips doesn't list {dip}")

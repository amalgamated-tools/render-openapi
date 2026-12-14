"""A Blueprint: create a draft from BLUEPRINT_REPO, read it, rename it, list its syncs, and disconnect
it. Free: the draft's first sync is planned but never approved, so nothing in the repo's render.yaml
is deployed, and the guard refuses an approval or a new sync outright.

Creating a Blueprint (POST /blueprints) isn't in the spec, so the checker skips that exchange; the
scenario exists for the operations that act on one. GET /blueprints lists only approved Blueprints,
so the draft is never listed, and the crawl never reaches it: the scenario reads it itself.

Disconnecting is the operation under test, so it happens here rather than at teardown. A teardown
DELETE is queued too, in case the scenario stops early; Render answers 204 for a Blueprint that's
already gone, so after a successful run that second DELETE is a no-op."""
from lib import BLUEPRINT_REPO

from . import delete, name


def run(c, run_id):
    body = {"name": name(run_id, "bp"), "ownerId": c.owner, "source": {"repo": BLUEPRINT_REPO},
            "autoSync": False, "existingResources": "create_new"}
    created = c.ok("post", "/blueprints", json_body=body)
    bp = (created.get("blueprint") or {}).get("id") if isinstance(created, dict) else None
    if not isinstance(bp, str) or not bp:
        raise RuntimeError(f"POST /blueprints answered without a blueprint id: {str(created)[:300]}")
    path = f"/blueprints/{bp}"
    c.ledger.add(bp, "blueprint", path, body["name"])
    delete(c, path)

    # The draft's first sync must be waiting for approval. Anything else means it either deployed
    # (success with changes can't happen here, but pending or running would) or failed to plan.
    outcome = created.get("planningOutcome")
    state = (created.get("sync") or {}).get("state")
    if outcome != "planned" or state != "created":
        raise RuntimeError(f"Blueprint {bp}: planningOutcome {outcome!r}, sync state {state!r}; "
                           "expected 'planned' and 'created'")
    print(f"    {bp} created; its first sync waits for approval")

    got = c.ok("get", path)
    if got.get("id") != bp or got.get("autoSync") is not False:
        raise RuntimeError(f"GET {path} answered with id {got.get('id')!r}, autoSync {got.get('autoSync')!r}")

    renamed = c.ok("patch", path, json_body={"name": name(run_id, "bp-renamed"), "autoSync": False})
    if renamed.get("name") != name(run_id, "bp-renamed"):
        raise RuntimeError(f"PATCH {path} answered with name {renamed.get('name')!r}")

    # Whether a draft's unapproved sync is listed isn't documented, so only the shape is required.
    syncs = c.ok("get", f"{path}/syncs")
    if not isinstance(syncs, list):
        raise RuntimeError(f"GET {path}/syncs answered with {type(syncs).__name__}, not a list")
    print(f"    {path}/syncs lists {len(syncs)} sync(s)")

    resp = c.request("delete", path)
    if resp.status_code != 204:
        raise RuntimeError(f"DELETE {path} -> {resp.status_code}: {resp.text[:300]}")
    gone = c.request("get", path)
    if gone.status_code != 404:
        raise RuntimeError(f"GET {path} after disconnecting -> {gone.status_code}, not 404")

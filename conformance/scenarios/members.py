"""Workspace member update and removal, on one account invited by hand.

The API can list, update and remove members but can't invite them, so a run can't make its own
member. This scenario works on the account in RENDER_CONFORMANCE_MEMBER, which someone invited to
the conformance workspace from the dashboard. record.py refuses that ID if it's the key's own user,
and the guard (lib.MEMBER_ROLES) allows member writes on it alone, never to ADMIN.

- Every run changes the member's role to another non-admin role, checks it took, and puts the role
  back straight away (not at teardown), as workspace.py does with notification settings.
- With --remove-member, the run then removes the member and checks it's gone. It can only come back
  by a new invite from the dashboard, so until then later runs skip this scenario.

A member that is an ADMIN, or has a role the API didn't document, is left alone."""
from lib import MEMBER_ROLES


def run(c, run_id):  # noqa: ARG001 - the member is chosen in .env, not named per run
    if not c.member:
        print("    skipping: set RENDER_CONFORMANCE_MEMBER to a member invited to the workspace by hand")
        return
    listed = _members(c)
    current = next((m for m in listed if m.get("userId") == c.member), None)
    if current is None:
        print(f"    skipping: member {c.member} isn't in the workspace; invite it again from the dashboard")
        return
    before = current.get("role")
    if before not in MEMBER_ROLES:
        print(f"    skipping: member {c.member} has role {before!r}, which this scenario never changes")
        return

    path = f"/owners/{c.owner}/members/{c.member}"
    other = "WORKSPACE_VIEWER" if before != "WORKSPACE_VIEWER" else "DEVELOPER"
    try:
        changed = c.ok("patch", path, json_body={"role": other})
        role = changed.get("role") if isinstance(changed, dict) else None
        if role != other:
            raise RuntimeError(f"PATCH {path} to {other} answered role {role!r}")
        now = next((m for m in _members(c) if m.get("userId") == c.member), {})
        if now.get("role") != other:
            raise RuntimeError(f"after PATCH {path} to {other}, the member list shows {now.get('role')!r}")
    finally:
        resp = c.request("patch", path, json_body={"role": before})
        if resp.status_code >= 300:
            print(f"    !! couldn't put member {c.member} back to {before}: {resp.status_code}")
            raise RuntimeError(f"member {c.member} is left as {other}; set it back to {before} in the dashboard")
        # A 2xx isn't enough: the restored role becomes the next run's baseline, so check it took.
        restored = next((m for m in _members(c) if m.get("userId") == c.member), {})
        if restored.get("role") != before:
            raise RuntimeError(f"after putting member {c.member} back to {before}, the member list shows "
                               f"{restored.get('role')!r}; set it back to {before} in the dashboard")
    print(f"    member {c.member}: {before} -> {other} -> {before}")

    if c.remove_member:
        c.ok("delete", path)
        if any(m.get("userId") == c.member for m in _members(c)):
            raise RuntimeError(f"DELETE {path} succeeded, but the member is still listed")
        print(f"    removed member {c.member}; invite it again from the dashboard before the next run")


def _members(c) -> list[dict]:
    path = f"/owners/{c.owner}/members"
    listed = c.ok("get", path)
    if not isinstance(listed, list):
        raise RuntimeError(f"GET {path}: expected a list, got {type(listed).__name__}")
    return [m for m in listed if isinstance(m, dict)]

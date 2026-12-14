"""Workspace-wide settings and blueprint validation. These are the only writes addressed by the
conformance owner's own ID (the guard allows exactly lib.OWNER_PATHS), so each one puts back what it
found:

- notification settings are changed and then restored to the values read first;
- the owner log stream and the metrics stream are only written when none is set. Their tokens are
  never returned, so an existing one couldn't be restored, and it's left alone.

Blueprint validation only checks a file; it creates nothing."""
from . import later, try_step

# A minimal Blueprint: one free static site. Validation checks it; nothing is created.
BLUEPRINT = b"""services:
  - type: web
    runtime: static
    name: conformance-blueprint-check
    repo: https://github.com/render-examples/create-react-app
    buildCommand: echo conformance
    staticPublishPath: public
"""
BAD_BLUEPRINT = b"services:\n  - type: not-a-type\n"


def run(c, run_id):
    o = c.owner
    _notifications(c, o)
    _log_stream(c, o)
    _metrics_stream(c, o)

    c.request("post", "/blueprints/validate", form={"ownerId": o},
              files={"file": ("render.yaml", BLUEPRINT, "application/x-yaml")})
    c.request("post", "/blueprints/validate", form={"ownerId": o},
              files={"file": ("render.yaml", BAD_BLUEPRINT, "application/x-yaml")})


def _notifications(c, o):
    path = f"/notification-settings/owners/{o}"
    resp = c.request("get", path)
    before = resp.json() if resp.status_code == 200 else None
    if not isinstance(before, dict):
        print(f"    skipping notification writes: GET {path} -> {resp.status_code}")
        return
    keep = {k: before[k] for k in ("emailEnabled", "previewNotificationsEnabled", "notificationsToSend") if k in before}
    changed = {"notificationsToSend": "failure" if keep.get("notificationsToSend") != "failure" else "all",
               "previewNotificationsEnabled": not keep.get("previewNotificationsEnabled", False)}
    try:
        try_step("change notifications", lambda: c.ok("patch", path, json_body=changed))
        c.request("get", path)
    finally:
        # Restored now, not at teardown: a crash later in the run shouldn't leave it changed.
        resp = c.request("patch", path, json_body=keep)
        if resp.status_code != 200:
            print(f"    !! couldn't restore notification settings {keep}: {resp.status_code}")


def _log_stream(c, o):
    path = f"/logs/streams/owner/{o}"
    resp = c.request("get", path)
    current = resp.json() if resp.status_code == 200 else None
    if isinstance(current, dict) and current.get("endpoint"):
        print("    an owner log stream is already set; not writing one")
        return
    # example.com never accepts the connection; nothing is sent anywhere real.
    if c.request("put", path, json_body={"endpoint": "logs.example.com:6514", "token": "conformance",
                                         "preview": "drop"}).status_code < 300:
        later(c, lambda: c.request("delete", path))
        c.request("get", path)
        try_step("update log stream", lambda: c.ok("put", path, json_body={"preview": "send"}))


def _metrics_stream(c, o):
    path = f"/metrics-stream/{o}"
    resp = c.request("get", path)
    current = resp.json() if resp.status_code == 200 else None
    if isinstance(current, dict) and current.get("url"):
        print("    a metrics stream is already set; not writing one")
        return
    if c.request("put", path, json_body={"provider": "CUSTOM", "url": "https://metrics.example.com/conformance",
                                         "token": "conformance"}).status_code < 300:
        later(c, lambda: c.request("delete", path))
        c.request("get", path)

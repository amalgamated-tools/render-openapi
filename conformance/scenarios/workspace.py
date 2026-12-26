"""Workspace-wide settings and blueprint validation. These are the only writes addressed by the
conformance owner's own ID (the guard allows exactly lib.OWNER_PATHS), so each one puts back what it
found:

- notification settings are changed and then restored to the values read first;
- the owner log stream and the metrics stream are only written when none is set. Their tokens are
  never returned, so an existing one couldn't be restored, and it's left alone. Render tests the
  connection before saving one, so they go to receivers named in RENDER_CONFORMANCE_LOG_ENDPOINT
  (syslog over TLS, host:port) and RENDER_CONFORMANCE_METRICS_URL (OpenTelemetry over HTTPS, with
  RENDER_CONFORMANCE_METRICS_TOKEN as its token, or a dummy one, since Render requires one). Without
  those, placeholder endpoints are sent and Render refuses them. A stream that is saved sends the
  whole workspace's logs or metrics, so it's deleted before the scenario ends, not at teardown.

Blueprint validation only checks a file; it creates nothing."""
import os

from . import later, try_step

# Nothing listens on these, so Render refuses them; they're used when no receiver is configured.
PLACEHOLDER_LOG_ENDPOINT = "logs.example.com:6514"
PLACEHOLDER_METRICS_URL = "https://metrics.example.com/conformance"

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
    if not _unset(c, path, "an owner log stream"):
        return
    endpoint = os.environ.get("RENDER_CONFORMANCE_LOG_ENDPOINT") or None
    body = {"endpoint": endpoint, "preview": "drop"} if endpoint else \
        {"endpoint": PLACEHOLDER_LOG_ENDPOINT, "token": "conformance", "preview": "drop"}
    if c.request("put", path, json_body=body).status_code < 300:
        try:
            c.request("get", path)
            try_step("update log stream", lambda: c.ok("put", path, json_body={"preview": "send"}))
            # The update's response has an empty endpoint; read whether the stream kept it.
            c.request("get", path)
        finally:
            _delete_stream(c, path, "log stream")


def _metrics_stream(c, o):
    path = f"/metrics-stream/{o}"
    if not _unset(c, path, "a metrics stream"):
        return
    # None is set, so this deletes nothing. The spec lists a 404 for it, but Render answers 204
    # (2026-12-26). If it ever sends the 404, this records the body, which the spec doesn't declare.
    c.request("delete", path)
    url = os.environ.get("RENDER_CONFORMANCE_METRICS_URL") or None
    # The spec makes the token optional, but Render refuses to create a stream without one
    # ("token is required when creating a metric stream"), so a receiver that ignores it gets a dummy.
    # A configured token only ever goes with the configured URL, never with the placeholder.
    token = (os.environ.get("RENDER_CONFORMANCE_METRICS_TOKEN") if url else None) or "conformance"
    body = {"provider": "CUSTOM", "url": url or PLACEHOLDER_METRICS_URL, "token": token}
    if c.request("put", path, json_body=body).status_code < 300:
        try:
            c.request("get", path)
        finally:
            _delete_stream(c, path, "metrics stream")


def _unset(c, path, what):
    """Whether Render says no stream is set. Only a 404 counts: any 200 is an existing stream, even
    one with an empty endpoint, and any other answer leaves it unknown, so the scenario fails rather
    than risk overwriting one."""
    status = c.request("get", path).status_code
    if status == 200:
        print(f"    {what} is already set; not writing one")
        return False
    if status != 404:
        raise RuntimeError(f"couldn't tell whether {what} is set: GET {path} -> {status}")
    return True


def _delete_stream(c, path, what):
    """Delete now, so the stream isn't left sending the rest of the run's data; check it's gone. If
    the delete fails or the stream is still there, try again at teardown and fail the scenario."""
    try:
        resp = c.request("delete", path)
    except Exception:
        later(c, lambda: c.request("delete", path))
        raise
    if resp.status_code >= 300:
        later(c, lambda: c.request("delete", path))
        raise RuntimeError(f"couldn't delete the {what}: DELETE {path} -> {resp.status_code}")
    gone = c.request("get", path).status_code
    if gone != 404:
        later(c, lambda: c.request("delete", path))
        raise RuntimeError(f"the {what} is still there after DELETE: GET {path} -> {gone}")

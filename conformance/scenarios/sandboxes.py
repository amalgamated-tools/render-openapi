"""Sandboxes, end to end (paid, --paid only).

The API can create a sandbox group but not delete one, so this scenario keeps a single group named
KEPT_NAME across runs, creating it on the first. Nothing ledgers it and the sweep skips the name.
The guard lets a run change only the group's concurrency limit (to at most MAX_SANDBOXES) and,
inside it, only create and delete credentials, builds and snapshots, and only the run's own
(KEPT_WRITES). Everything a run makes is ledgered and removed as soon as the scenario ends, or
by the sweep. Sandboxes end first: Render won't delete a build a live sandbox was made from.

Each run:
1. Sets the group's concurrency limit, then creates a credential, updates it to make a second
   version, lists the versions and restores the first.
2. Builds a sandbox image from a public Alpine image and waits for it.
3. Starts sandbox A from that build, with a deny-all network policy. Through connect tokens it runs
   a command (sync), uploads a file and downloads it again, and starts a long command (stream) that
   it stops through the API. It also asks for a `session` token, which it wouldn't use (that needs
   a WebSocket); as of 2026-12-13 Render refuses it with 400 "sandbox exec sessions are not
   enabled", which doesn't fail the scenario.
4. Snapshots A twice (filesystem, then runtime), suspends A, then terminates it. As of 2026-12-13
   filesystem captures in this workspace end `failed`, which doesn't fail the scenario.
5. Starts sandbox B from the runtime snapshot, with an allow-list policy, and checks the file is there.
   Then it terminates B. If the runtime snapshot failed, B starts from the build instead and the
   scenario still fails at the end, so the restore isn't reported as checked.

Every sandbox uses the smallest plan with a runtime timeout of at most MAX_SANDBOX_SECONDS, so one
the run loses ends itself. Commands and files go to the sandbox's own URL with the short-lived
token, never the API key. Those requests aren't in the spec, so they aren't recorded; the API
calls around them are.

The group costs nothing while it's empty, as far as we know. To remove it, there's no API call:
ask Render, or leave it.
"""

from __future__ import annotations

import threading
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from lib import KEPT_NAME, MAX_SANDBOXES, SANDBOX_PLAN, ListError, error_message

from . import name, try_step

SOURCE_IMAGE = "docker.io/library/alpine:3.20"
FILE_PATH = "/tmp/conformance.txt"
FILE_BODY = b"conformance sandbox file\n"
TIMEOUT = 900  # seconds a sandbox may run; MAX_SANDBOX_SECONDS
IDLE = 300
# Tests set this to reach a fake sandbox; live runs use the network.
DIRECT_TRANSPORT: httpx.BaseTransport | None = None


def _find_group(c) -> dict | None:
    """The kept group, or None if the workspace provably has none. A failed or malformed list raises
    rather than read as "none": a second group named KEPT_NAME could never be deleted."""
    listed = c.list_all("/sandbox-groups", {"ownerId": c.owner})
    for g in listed:
        if not (isinstance(g, dict) and isinstance(g.get("id"), str) and g["id"]
                and isinstance(g.get("name"), str) and isinstance(g.get("ownerId"), str)):
            raise ListError(f"GET /sandbox-groups: an entry without an id, name or ownerId: {g!r:.200}")
    found = [g for g in listed if g["name"] == KEPT_NAME]
    if len(found) > 1:
        raise RuntimeError(f"{len(found)} sandbox groups named {KEPT_NAME}; there should be one")
    return found[0] if found else None


def _check_group(c, g: dict) -> None:
    # The same checks whether it was found or just made: only then may the run write into it.
    if g.get("ownerId") != c.owner or g.get("name") != KEPT_NAME:
        raise RuntimeError(f"sandbox group {g.get('id')} isn't the conformance workspace's {KEPT_NAME}")
    if g.get("environmentId") is not None:
        raise RuntimeError(f"sandbox group {g['id']} is in environment {g['environmentId']}; "
                           f"the kept group this scenario creates is in none")


def _group(c) -> str:
    g = _find_group(c)
    if g is None:
        print(f"    creating the kept sandbox group {KEPT_NAME}; the API can't delete it")
        g = c.ok("post", "/sandbox-groups", json_body={"ownerId": c.owner, "name": KEPT_NAME})
        if not isinstance(g, dict) or not g.get("id"):
            raise RuntimeError(f"POST /sandbox-groups: no ID in {g!r:.200}")
    _check_group(c, g)
    gid = g["id"]
    c.kept.add(gid)
    c.ok("get", f"/sandbox-groups/{gid}")
    return gid


def _wait(c, path: str, want: str, fail: set[str], timeout: int, params: dict | None = None,
          every: int = 5) -> dict:
    """Poll until `status` is `want`; raise if it becomes one of `fail` or time runs out. Only the
    last poll is recorded."""
    deadline = time.time() + timeout
    while True:
        resp = c.request("get", path, params=params, record=False)
        body = resp.json() if resp.status_code == 200 and resp.content else None
        status = body.get("status") if isinstance(body, dict) else None
        if status == want or status in fail or time.time() > deadline:
            break
        time.sleep(every)
    body = c.ok("get", path, params=params)
    status = body.get("status") if isinstance(body, dict) else None
    if status != want:
        detail = body.get("failureReason") or body.get("error") if isinstance(body, dict) else None
        raise RuntimeError(f"GET {path}: status {status!r}, not {want!r}" + (f" ({detail})" if detail else ""))
    return body


def _terminate(c, sid: str) -> None:
    """End a sandbox, tolerating one that's already ended."""
    resp = c.request("post", f"/sandboxes/{sid}/terminate", params={"ownerId": c.owner})
    if resp.status_code not in (200, 202, 204, 404, 409):
        print(f"    terminate {sid} -> {resp.status_code}: {error_message(resp)}")


def _create_sandbox(c, gid: str, what: str, **source: Any) -> str:
    body = {"ownerId": c.owner, "sandboxGroupId": gid, "name": name(c.run_id, what), "plan": SANDBOX_PLAN,
            "timeoutSeconds": TIMEOUT, "idleTimeoutSeconds": IDLE, **source}
    sbx = c.ok("post", "/sandboxes", json_body=body)
    sid = sbx.get("id") if isinstance(sbx, dict) else None
    if not sid:
        raise RuntimeError(f"POST /sandboxes: no ID in {sbx!r:.200}")
    c.ledger.add(sid, "sandbox", f"/sandboxes/{sid}/terminate", body["name"])
    c.sandbox_made["sandboxes"].append(sid)
    _wait(c, f"/sandboxes/{sid}", "running", {"errored", "terminated"}, 600, {"ownerId": c.owner})
    return sid


def _token(c, sid: str, kind: str, operation: str, params: dict | None = None) -> dict:
    """A connect token for one command run or file transfer. Its URL must be HTTPS (WSS for a
    session): the token is sent there."""
    tok = c.ok("post", f"/sandboxes/{sid}/{kind}/{operation}/token", params={"ownerId": c.owner, **(params or {})})
    if not isinstance(tok, dict) or not all(isinstance(tok.get(k), str) and tok[k]
                                            for k in ("executionId", "token", "uri")):
        raise RuntimeError(f"connect token for {kind}/{operation}: missing executionId, token or uri")
    scheme = urlsplit(tok["uri"]).scheme
    if scheme != ("wss" if operation == "session" else "https"):
        raise RuntimeError(f"connect token for {kind}/{operation}: uri scheme {scheme!r}")
    c.ledger.add(tok["executionId"], "sandbox-exec")
    return tok


def _direct(tok: dict, method: str, **kw) -> httpx.Response:
    """A request to the sandbox itself, authorized by the connect token alone."""
    with httpx.Client(timeout=kw.pop("timeout", 60), transport=DIRECT_TRANSPORT) as h:
        return h.request(method, tok["uri"], headers={"Authorization": f"Bearer {tok['token']}", **kw.pop("headers", {})}, **kw)


def _run_sync(c, sid: str, command: str) -> dict:
    tok = _token(c, sid, "runs", "sync")
    resp = _direct(tok, tok.get("method") or "POST", json={"command": command})
    if resp.status_code != 200:
        raise RuntimeError(f"sync run {command!r} -> {resp.status_code}: {resp.text[:300]}")
    out = resp.json()
    code = out.get("exit_code", out.get("exitCode"))
    if code != 0:
        raise RuntimeError(f"sync run {command!r} exited {code}: {str(out.get('stderr'))[:300]}")
    c.ok("get", f"/sandboxes/{sid}/execs/{tok['executionId']}", params={"ownerId": c.owner})
    return out


def _stream_and_stop(c, sid: str) -> None:
    """Start a long command over a stream, stop it through the API, and check the stream ends."""
    tok = _token(c, sid, "runs", "stream")
    done = threading.Event()

    def stream():
        try:
            with httpx.Client(timeout=httpx.Timeout(10, read=120), transport=DIRECT_TRANSPORT) as h:
                with h.stream(tok.get("method") or "POST", tok["uri"], json={"command": "sleep 300"},
                              headers={"Authorization": f"Bearer {tok['token']}"}) as r:
                    for _ in r.iter_bytes():
                        pass
        except httpx.HTTPError as e:
            print(f"    stream ended with {type(e).__name__}")
        finally:
            done.set()

    t = threading.Thread(target=stream, daemon=True)
    t.start()
    time.sleep(5)
    if done.is_set():
        raise RuntimeError("the streamed `sleep 300` ended before it was stopped")
    c.ok("post", f"/sandboxes/{sid}/execs/{tok['executionId']}/stop", params={"ownerId": c.owner})
    if not done.wait(60):
        raise RuntimeError("the stream was still open 60s after its execution was stopped")
    c.ok("get", f"/sandboxes/{sid}/execs/{tok['executionId']}", params={"ownerId": c.owner})


def _files(c, sid: str) -> None:
    up = _token(c, sid, "files", "upload", {"path": FILE_PATH})
    resp = _direct(up, up.get("method") or "PUT", content=FILE_BODY,
                   headers={"Content-Type": "application/octet-stream"})
    if resp.status_code >= 300:
        raise RuntimeError(f"upload {FILE_PATH} -> {resp.status_code}: {resp.text[:300]}")
    down = _token(c, sid, "files", "download", {"path": FILE_PATH})
    resp = _direct(down, down.get("method") or "GET")
    if resp.status_code != 200 or resp.content != FILE_BODY:
        raise RuntimeError(f"download {FILE_PATH} -> {resp.status_code}, {len(resp.content)} bytes, "
                           "not the file uploaded")


def _credential(c, gid: str) -> None:
    cid = name(c.run_id, "sbx-cred")
    base = f"/sandbox-groups/{gid}/credentials"
    # A dummy secret for a host no sandbox here can reach (both are deny-all or allow-list without it).
    c.ok("post", base, json_body={"id": cid, "domain": "example.com", "value": "conformance-one",
                                  "methods": ["GET"], "paths": ["/conformance/*"],
                                  "injection": {"type": "header", "name": "X-Conformance"}})
    c.ledger.add(cid, "sandbox-credential", f"{base}/{cid}", cid)
    c.sandbox_made["deletes"].append(f"{base}/{cid}")
    listed = c.ok("get", base)  # not paged: no cursor or limit
    if not any(isinstance(x, dict) and x.get("id") == cid for x in listed or []):
        raise RuntimeError(f"GET {base}: credential {cid} isn't listed")
    c.ok("get", f"{base}/{cid}")
    c.ok("patch", f"{base}/{cid}", json_body={"value": "conformance-two", "enabled": False})
    versions = c.ok("get", f"{base}/{cid}/versions")
    ids = sorted(v["id"] for v in versions or [] if isinstance(v, dict) and isinstance(v.get("id"), int))
    if len(ids) < 2:
        raise RuntimeError(f"credential {cid} has versions {ids} after an update, not two or more")
    c.ok("post", f"{base}/{cid}/restore", json_body={"versionId": ids[0]})
    c.ok("get", f"{base}/{cid}")


def _build(c, gid: str) -> str:
    base = f"/sandbox-groups/{gid}/builds"
    bname = name(c.run_id, "sbx-build")
    b = c.ok("post", base, json_body={"name": bname, "sourceImage": SOURCE_IMAGE})
    bid = b.get("id") if isinstance(b, dict) else None
    if not bid:
        raise RuntimeError(f"POST {base}: no ID in {b!r:.200}")
    c.ledger.add(bid, "sandbox-build", f"{base}/{bid}", bname)
    c.sandbox_made["deletes"].append(f"{base}/{bid}")
    _wait(c, f"{base}/{bid}", "succeeded", {"failed"}, 900, every=10)
    c.list_all(base, {"name": bname})
    return bid


def _snapshot(c, gid: str, sid: str, kind: str) -> str:
    sname = name(c.run_id, "sbx-snap" if kind == "runtime" else "sbx-snap-fs")
    s = c.ok("post", f"/sandboxes/{sid}/snapshots", params={"ownerId": c.owner},
             json_body={"kind": kind, "name": sname, "ttlSeconds": 3600})
    snp = s.get("id") if isinstance(s, dict) else None
    if not snp:
        raise RuntimeError(f"POST /sandboxes/{sid}/snapshots: no ID in {s!r:.200}")
    path = f"/sandbox-groups/{gid}/snapshots/{snp}"
    c.ledger.add(snp, "sandbox-snapshot", path, sname)
    c.sandbox_made["deletes"].insert(0, path)  # before the build it may depend on
    _wait(c, path, "available", {"failed"}, 600, {"ownerId": c.owner})
    c.list_all(f"/sandbox-groups/{gid}/snapshots", {"ownerId": c.owner, "name": sname})
    return snp


def _cleanup(c) -> None:
    """End this run's sandboxes, wait until they have, then delete the rest: Render refuses to
    delete a build while a sandbox made from it hasn't ended (409 image_in_use). Runs as soon as
    the scenario ends, not at teardown, so nothing billed outlives it. The ledger and sweep catch
    anything left if this fails."""
    made = c.sandbox_made
    for sid in made["sandboxes"]:
        _terminate(c, sid)
    for sid in made["sandboxes"]:
        try:
            _wait(c, f"/sandboxes/{sid}", "terminated", set(), 300, {"ownerId": c.owner})
        except Exception as e:  # noqa: BLE001 - still try the deletes; a 409 is reported below
            print(f"    {e}")
    for path in made["deletes"]:
        params = {"ownerId": c.owner} if "/snapshots/" in path else None
        for attempt in range(6):
            resp = c.request("delete", path, params=params)
            if resp.status_code != 409:
                break
            time.sleep(10)
        if resp.status_code not in (200, 202, 204, 404):
            print(f"    delete {path} -> {resp.status_code}: {error_message(resp)}; the sweep will retry")


def run(c, run_id: str) -> None:
    c.run_id = run_id
    c.sandbox_made = {"sandboxes": [], "deletes": []}
    try:
        _run(c, run_id)
    finally:
        _cleanup(c)


def _run(c, run_id: str) -> None:
    gid = _group(c)
    c.ok("patch", f"/sandbox-groups/{gid}", json_body={"concurrencyLimit": MAX_SANDBOXES})
    try_step("credential", lambda: _credential(c, gid))

    bid = _build(c, gid)
    a = _create_sandbox(c, gid, "sbx", buildId=bid, networkPolicy={"type": "deny-all"},
                        env={"CONFORMANCE": "yes"})
    c.ok("get", f"/sandboxes/{a}", params={"ownerId": c.owner})
    c.list_all("/sandboxes", {"ownerId": c.owner, "sandboxGroupId": gid, "name": name(run_id, "sbx"),
                              "status": "running"})
    out = _run_sync(c, a, "echo hello")
    if "hello" not in str(out.get("stdout")):
        raise RuntimeError(f"`echo hello` printed {str(out.get('stdout'))[:200]!r}")
    try_step("stream and stop", lambda: _stream_and_stop(c, a))
    try_step("session token", lambda: _token(c, a, "runs", "session"))
    _files(c, a)
    c.list_all(f"/sandboxes/{a}/execs", {"ownerId": c.owner})

    # Both kinds. As of 2026-12-13 every filesystem capture in the conformance workspace ends
    # `failed` ("an internal error stopped the capture") while runtime ones work, so only a failed
    # runtime snapshot fails the scenario. If it does, A is still suspended and terminated, and B
    # starts from the build.
    try_step("filesystem snapshot", lambda: _snapshot(c, gid, a, "filesystem"))
    snp = try_step("runtime snapshot", lambda: _snapshot(c, gid, a, "runtime"))
    c.ok("post", f"/sandboxes/{a}/suspend", params={"ownerId": c.owner})
    try_step("wait for suspend", lambda: _wait(c, f"/sandboxes/{a}", "suspended", {"errored", "terminated"},
                                               300, {"ownerId": c.owner}))
    c.ok("post", f"/sandboxes/{a}/terminate", params={"ownerId": c.owner})
    _wait(c, f"/sandboxes/{a}", "terminated", set(), 300, {"ownerId": c.owner})

    source = {"snapshotId": snp} if snp else {"buildId": bid}
    b = _create_sandbox(c, gid, "sbx-restored", **source,
                        networkPolicy={"type": "allow-list", "rules": [{"domain": "example.org", "protocol": "https"}]})
    if snp:
        out = _run_sync(c, b, f"cat {FILE_PATH}")
        if out.get("stdout") != FILE_BODY.decode():
            raise RuntimeError(f"sandbox from snapshot has {str(out.get('stdout'))[:200]!r} at {FILE_PATH}, "
                               "not the file uploaded before the snapshot")
    else:
        _run_sync(c, b, "echo hello")
    if not snp:
        raise RuntimeError("the snapshot failed, so the restore from it wasn't checked")
    c.ok("post", f"/sandboxes/{b}/terminate", params={"ownerId": c.owner})
    _wait(c, f"/sandboxes/{b}", "terminated", set(), 300, {"ownerId": c.owner})

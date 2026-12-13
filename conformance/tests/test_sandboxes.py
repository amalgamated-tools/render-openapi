"""Offline tests for scenarios/sandboxes.py: a fake Render API and a fake sandbox behind connect
tokens. Every API request goes through the real Client, so through the write guard."""
from __future__ import annotations

import threading

import httpx
import pytest

from test_harness import OWN, RUN, FakeRender, client, no_sleep  # noqa: F401 - no_sleep is autouse

import lib
import scenarios
from scenarios import sandboxes

GROUP = "sbg-keptkeptkeptkeptkept"
SANDBOX_HOST = "https://sbx.example.test"


class SandboxRender:
    """Just enough of Render's sandbox API, and of a sandbox's own exec and file endpoints."""

    def __init__(self, group: dict | None = None):
        self.groups = [group] if group else []
        self.sandboxes: dict[str, dict] = {}
        self.builds: dict[str, dict] = {}
        self.snaps: dict[str, dict] = {}
        self.creds: dict[str, dict] = {}
        self.execs: dict[str, dict] = {}
        self.files: dict[str, dict[str, bytes]] = {}  # sandbox ID -> path -> content
        self.stopped: dict[str, threading.Event] = {}
        self.override: dict[tuple[str, str], tuple[int, object]] = {}
        self.token_scheme = "https"
        self.snapshot_status = {"filesystem": "available", "runtime": "available"}
        self.writes: list[tuple[str, str]] = []
        self.n = 0

    def _id(self, prefix: str) -> str:
        self.n += 1
        return f"{prefix}-{self.n:020d}"

    # ------------------------------------------------------------------ the API
    def api(self, req: httpx.Request) -> httpx.Response:
        m, path = req.method, req.url.path.removeprefix("/v1")
        if (m, path) in self.override:
            status, body = self.override[(m, path)]
            return httpx.Response(status, json=body)
        if m != "GET":
            self.writes.append((m, path))
        body = req.read() and httpx.Response(200, content=req.read()).json()
        segs = path.strip("/").split("/")
        if path == "/sandbox-groups":
            if m == "POST":
                g = {"id": GROUP, "name": body["name"], "ownerId": body["ownerId"], "environmentId": None,
                     "concurrencyLimit": 1}
                self.groups.append(g)
                return httpx.Response(201, json=g)
            return httpx.Response(200, json=[{"cursor": "c", "sandboxGroup": g} for g in self.groups])
        if segs[0] == "sandbox-groups" and len(segs) == 2:
            g = next(g for g in self.groups if g["id"] == segs[1])
            if m == "PATCH":
                g["concurrencyLimit"] = body["concurrencyLimit"]
            return httpx.Response(200, json=g)
        if segs[0] == "sandbox-groups" and segs[2] == "credentials":
            return self._cred(m, segs, body)
        if segs[0] == "sandbox-groups" and segs[2] == "builds":
            if m == "POST":
                b = {"id": self._id("sbb"), "name": body["name"], "status": "succeeded"}
                self.builds[b["id"]] = b
                return httpx.Response(201, json=b)
            if len(segs) == 3:
                return httpx.Response(200, json=[{"cursor": "c", "build": b} for b in self.builds.values()])
            if m == "DELETE":
                users = [s["id"] for s in self.sandboxes.values()
                         if s.get("buildId") == segs[3] and s["status"] != "terminated"]
                if users:
                    return httpx.Response(409, json={"message": f"image is in use by {users}", "code": "image_in_use"})
                self.builds.pop(segs[3], None)
                return httpx.Response(204)
            return httpx.Response(200, json=self.builds[segs[3]])
        if segs[0] == "sandbox-groups" and segs[2] == "snapshots":
            if len(segs) == 3:
                return httpx.Response(200, json=[{"cursor": "c", "snapshot": {k: v for k, v in s.items() if k != "files"}}
                                                 for s in self.snaps.values()])
            if m == "DELETE":
                self.snaps.pop(segs[3], None)
                return httpx.Response(204)
            return httpx.Response(200, json={k: v for k, v in self.snaps[segs[3]].items() if k != "files"})
        if path == "/sandboxes":
            if m == "POST":
                sid = self._id("sbx")
                files = dict(self.snaps[body["snapshotId"]]["files"]) if body.get("snapshotId") else {}
                self.sandboxes[sid] = {"id": sid, "sandboxGroupId": body["sandboxGroupId"], "status": "running",
                                       "plan": body["plan"], "buildId": body.get("buildId")}
                self.files[sid] = files
                return httpx.Response(201, json=self.sandboxes[sid])
            return httpx.Response(200, json=[{"cursor": "c", "sandbox": s} for s in self.sandboxes.values()])
        if segs[0] == "sandboxes":
            return self._sandbox(m, segs, body, req)
        return httpx.Response(404, json={"message": f"no route {m} {path}"})

    def _cred(self, m, segs, body):
        if len(segs) == 3:
            if m == "POST":
                self.creds[body["id"]] = {"id": body["id"], "versions": [1]}
                return httpx.Response(201, json={"id": body["id"]})
            return httpx.Response(200, json=[{"id": k} for k in self.creds])
        cred = self.creds.get(segs[3])
        if cred is None:
            return httpx.Response(404, json={"message": "not found"})
        if m == "DELETE":
            del self.creds[segs[3]]
            return httpx.Response(204)
        if m == "PATCH":
            cred["versions"].append(len(cred["versions"]) + 1)
        if len(segs) == 5 and segs[4] == "versions":
            return httpx.Response(200, json=[{"id": v} for v in reversed(cred["versions"])])
        return httpx.Response(200, json={"id": cred["id"]})

    def _sandbox(self, m, segs, body, req):
        sbx = self.sandboxes[segs[1]]
        if len(segs) == 2:
            return httpx.Response(200, json=sbx)
        op = segs[2]
        if op in ("suspend", "terminate"):
            sbx["status"] = {"suspend": "suspended", "terminate": "terminated"}[op]
            return httpx.Response(202, json=sbx)
        if op == "snapshots":
            snap = {"id": self._id("sbs"), "status": self.snapshot_status[body["kind"]], "files": dict(self.files[sbx["id"]])}
            self.snaps[snap["id"]] = snap
            return httpx.Response(201, json={k: v for k, v in snap.items() if k != "files"})
        if op in ("runs", "files"):
            eid = self._id("exc")
            self.execs[eid] = {"id": eid, "sandboxId": sbx["id"], "operation": segs[3],
                               "path": req.url.params.get("path")}
            self.stopped[eid] = threading.Event()
            scheme = "wss" if segs[3] == "session" else self.token_scheme
            return httpx.Response(200, json={"executionId": eid, "token": f"tok-{eid}",
                                             "uri": f"{scheme}://sbx.example.test/{eid}",
                                             "method": "PUT" if segs[3] == "upload" else "GET" if segs[3] == "download" else "POST",
                                             "expiresAt": "2099-01-01T00:00:00Z"})
        if op == "execs":
            if len(segs) == 3:
                return httpx.Response(200, json=[{"cursor": "c", "execution": e} for e in self.execs.values()])
            if len(segs) == 5 and segs[4] == "stop":
                self.stopped[segs[3]].set()
                return httpx.Response(202)
            return httpx.Response(200, json=self.execs[segs[3]])
        return httpx.Response(404, json={"message": "no route"})

    # ------------------------------------------------------------- the sandbox itself
    def direct(self, req: httpx.Request) -> httpx.Response:
        eid = req.url.path.strip("/")
        e = self.execs[eid]
        assert req.headers["authorization"] == f"Bearer tok-{eid}"  # never the API key
        files = self.files[e["sandboxId"]]
        if e["operation"] == "upload":
            files[e["path"]] = req.read()
            return httpx.Response(204)
        if e["operation"] == "download":
            return httpx.Response(200, content=files.get(e["path"], b""))
        command = httpx.Response(200, content=req.read()).json()["command"]
        if e["operation"] == "stream":
            stopped = self.stopped[eid]

            def chunks():
                yield b"started\n"
                stopped.wait(10)
            return httpx.Response(200, content=chunks())
        if command.startswith("echo "):
            return httpx.Response(200, json={"exit_code": 0, "stdout": command[5:] + "\n", "stderr": ""})
        if command.startswith("cat "):
            got = files.get(command[4:])
            if got is None:
                return httpx.Response(200, json={"exit_code": 1, "stdout": "", "stderr": "no such file"})
            return httpx.Response(200, json={"exit_code": 0, "stdout": got.decode(), "stderr": ""})
        return httpx.Response(200, json={"exit_code": 127, "stdout": "", "stderr": "unknown"})


def kept_group(**over) -> dict:
    return {"id": GROUP, "name": lib.KEPT_NAME, "ownerId": OWN, "environmentId": None} | over


@pytest.fixture
def sbx_client(tmp_path, monkeypatch):
    clock = iter(range(0, 10**6, 5))
    monkeypatch.setattr(scenarios.time, "time", lambda: next(clock))
    monkeypatch.setattr(scenarios.time, "sleep", lambda s: None)

    def make(fake: SandboxRender) -> lib.Client:
        monkeypatch.setattr(sandboxes, "DIRECT_TRANSPORT", httpx.MockTransport(fake.direct))
        c = client(tmp_path, FakeRender({}))
        c._http = httpx.Client(base_url=lib.DEFAULT_BASE_URL, transport=httpx.MockTransport(fake.api))
        c.paid = True
        c.teardown = {}
        c.scenario = "sandboxes"
        return c
    return make


@pytest.mark.parametrize("group", [None, kept_group()])
def test_full_run_creates_or_reuses_the_group_and_cleans_up(sbx_client, group):
    fake = SandboxRender(group)
    c = sbx_client(fake)
    sandboxes.run(c, RUN)
    assert len(fake.groups) == 1 and fake.groups[0]["concurrencyLimit"] == lib.MAX_SANDBOXES
    assert [s["status"] for s in fake.sandboxes.values()] == ["terminated", "terminated"]
    assert ("POST", f"/sandboxes/{next(iter(fake.sandboxes))}/suspend") in fake.writes
    # Cleaned up when the scenario ends, not left for teardown.
    assert fake.creds == {} and fake.builds == {} and fake.snaps == {}
    assert c.teardown == {}
    assert not any(m == "DELETE" and p.startswith("/sandbox-groups/") and p.count("/") == 2 for m, p in fake.writes)


@pytest.mark.parametrize("status,body", [
    (503, {"message": "down"}), (200, {"not": "a list"}),
    (200, [{"cursor": "c", "sandboxGroup": {"name": "conformance-kept", "ownerId": OWN}}]),  # no id
])
def test_failed_group_list_creates_nothing(sbx_client, status, body):
    fake = SandboxRender()
    fake.override[("GET", "/sandbox-groups")] = (status, body)
    with pytest.raises(lib.ListError):
        sandboxes.run(sbx_client(fake), RUN)
    assert fake.writes == []


def test_two_kept_groups_stop_the_run(sbx_client):
    fake = SandboxRender(kept_group())
    fake.groups.append(kept_group(id="sbg-otherotherotherother"))
    with pytest.raises(RuntimeError, match="2 sandbox groups"):
        sandboxes.run(sbx_client(fake), RUN)
    assert fake.writes == []


def test_same_name_group_in_an_environment_gets_no_writes(sbx_client):
    fake = SandboxRender(kept_group(environmentId="evm-somewheresomewhere"))
    with pytest.raises(RuntimeError, match="in environment"):
        sandboxes.run(sbx_client(fake), RUN)
    assert fake.writes == []


def test_file_missing_after_restore_fails_and_teardown_still_terminates(sbx_client):
    fake = SandboxRender(kept_group())
    real = fake.direct

    def lose_uploads(req):
        e = fake.execs[req.url.path.strip("/")]
        return httpx.Response(204) if e["operation"] == "upload" else real(req)
    fake.direct = lose_uploads
    c = sbx_client(fake)
    with pytest.raises(RuntimeError, match="not the file uploaded"):
        sandboxes.run(c, RUN)
    assert all(s["status"] == "terminated" for s in fake.sandboxes.values())
    assert fake.builds == {} and fake.snaps == {}


def test_token_without_https_is_never_used(sbx_client):
    fake = SandboxRender(kept_group())
    fake.token_scheme = "http"
    used = []
    fake.direct = lambda req: used.append(req) or httpx.Response(500)
    c = sbx_client(fake)
    with pytest.raises(RuntimeError, match="uri scheme 'http'"):
        sandboxes.run(c, RUN)
    assert used == []
    assert all(s["status"] == "terminated" for s in fake.sandboxes.values())


def test_failed_filesystem_snapshot_alone_does_not_fail_the_scenario(sbx_client):
    fake = SandboxRender(kept_group())
    fake.snapshot_status["filesystem"] = "failed"
    sandboxes.run(sbx_client(fake), RUN)
    assert fake.snaps == {} and all(s["status"] == "terminated" for s in fake.sandboxes.values())


def test_failed_runtime_snapshot_still_covers_the_rest_and_fails_the_scenario(sbx_client):
    fake = SandboxRender(kept_group())
    fake.snapshot_status["runtime"] = "failed"
    c = sbx_client(fake)
    with pytest.raises(RuntimeError, match="restore from it wasn't checked"):
        sandboxes.run(c, RUN)
    a, b = fake.sandboxes.values()
    assert ("POST", f"/sandboxes/{a['id']}/suspend") in fake.writes
    assert b["buildId"] and b["status"] == "terminated" and a["status"] == "terminated"
    assert fake.builds == {} and fake.snaps == {} and fake.creds == {}


def test_failure_mid_run_still_ends_the_sandbox_before_deleting_its_build(sbx_client):
    fake = SandboxRender(kept_group())
    fake.override[("POST", "/sandboxes/sbx-00000000000000000002/runs/sync/token")] = (500, {"message": "boom"})
    with pytest.raises(RuntimeError, match="boom"):
        sandboxes.run(sbx_client(fake), RUN)
    assert [s["status"] for s in fake.sandboxes.values()] == ["terminated"]
    assert fake.builds == {}
    deletes = [p for m, p in fake.writes if m == "DELETE"]
    terminate = fake.writes.index(("POST", "/sandboxes/sbx-00000000000000000002/terminate"))
    assert all(fake.writes.index(("DELETE", p)) > terminate for p in deletes)


@pytest.mark.parametrize("path,body", [
    ("/sandbox-groups", {"ownerId": OWN, "name": "conformance-r1-sbx"}),
    ("/sandboxes", {"ownerId": OWN, "sandboxGroupId": GROUP, "plan": "4c-8g", "timeoutSeconds": 900,
                    "idleTimeoutSeconds": 300}),
    ("/sandboxes", {"ownerId": OWN, "sandboxGroupId": GROUP, "plan": lib.SANDBOX_PLAN,
                    "idleTimeoutSeconds": 300}),
])
def test_guard_refuses_what_the_scenario_never_sends(tmp_path, path, body):
    ledger = lib.Ledger(tmp_path / "l.jsonl")
    with pytest.raises(lib.GuardError):
        lib.check_write("post", path, body, OWN, ledger, None, paid=True, kept={GROUP})


def test_guard_refuses_deleting_the_kept_group(tmp_path):
    with pytest.raises(lib.GuardError):
        lib.check_write("delete", f"/sandbox-groups/{GROUP}", None, OWN, lib.Ledger(tmp_path / "l.jsonl"),
                        None, paid=True, kept={GROUP})

"""Offline tests for scenarios/blueprints.py and its guard rules, against a fake Render. Every request
goes through the real Client, so through the write guard."""
from __future__ import annotations

import httpx
import pytest

from test_harness import RUN, FakeRender, client, no_sleep  # noqa: F401 - no_sleep is autouse

import lib
import scenarios
from scenarios import blueprints

OWNER = "tea-00000000000000000000"


class BlueprintRender:
    """Render's Blueprint endpoints as the source has them: a create plans a sync that waits for
    approval (`outcome`/`state` override that), and a DELETE answers 204 whether or not the
    Blueprint still exists."""

    def __init__(self, outcome="planned", state="created"):
        self.bps: dict[str, dict] = {}
        self.outcome, self.state = outcome, state
        self.requests: list[tuple[str, str]] = []

    def handle(self, req: httpx.Request) -> httpx.Response:
        m, path = req.method, req.url.path.removeprefix("/v1")
        self.requests.append((m, path))
        body = httpx.Response(200, content=req.read()).json() if req.read() else None
        if path == "/blueprints" and m == "POST":
            b = {"id": f"exs-{len(self.bps):020d}", "ownerId": body["ownerId"], "name": body["name"],
                 "repo": body["source"]["repo"], "branch": "main", "path": "render.yaml",
                 "autoSync": body["autoSync"], "status": "created", "resources": []}
            self.bps[b["id"]] = b
            return httpx.Response(201, json={"blueprint": b, "planningOutcome": self.outcome,
                                             "sync": {"id": "exe-1", "state": self.state}, "notices": []})
        segs = path.split("/")
        b = self.bps.get(segs[2]) if len(segs) > 2 else None
        if m == "DELETE":
            self.bps.pop(segs[2], None)
            return httpx.Response(204)
        if b is None:
            return httpx.Response(404, json={"message": "not found"})
        if path.endswith("/syncs"):
            return httpx.Response(200, json=[{"sync": {"id": "exe-1", "state": "created"}, "cursor": "exe-1"}])
        if m == "GET":
            return httpx.Response(200, json=b)
        if m == "PATCH":
            b |= body
            return httpx.Response(200, json=b)
        return httpx.Response(405)


@pytest.fixture
def bp_client(tmp_path):
    def make(fake: BlueprintRender) -> lib.Client:
        c = client(tmp_path, FakeRender({}))
        c._http = httpx.Client(base_url=lib.DEFAULT_BASE_URL, transport=httpx.MockTransport(fake.handle))
        c.teardown = {}
        c.scenario = "blueprints"
        return c
    return make


def test_full_run_renames_and_disconnects(bp_client):
    fake = BlueprintRender()
    c = bp_client(fake)
    blueprints.run(c, RUN)
    assert fake.bps == {}
    assert ("PATCH", "/blueprints/exs-00000000000000000000") in fake.requests
    assert ("GET", "/blueprints/exs-00000000000000000000/syncs") in fake.requests
    assert c.ledger.entries[0]["kind"] == "blueprint"
    # Teardown's DELETE of the already disconnected Blueprint is a harmless 204.
    scenarios.run_teardown(c)


@pytest.mark.parametrize("outcome,state", [("failed", "error"), ("planned", "running"), ("no_changes", "success")])
def test_sync_not_waiting_for_approval_fails_and_is_disconnected(bp_client, outcome, state):
    fake = BlueprintRender(outcome=outcome, state=state)
    c = bp_client(fake)
    with pytest.raises(RuntimeError, match="planningOutcome"):
        blueprints.run(c, RUN)
    assert len(fake.bps) == 1
    scenarios.run_teardown(c)
    assert fake.bps == {}


@pytest.fixture
def ledger(tmp_path):
    return lib.Ledger(tmp_path / "ledger.jsonl")


def _guard(method, path, body, ledger):
    lib.check_write(method, path, body, OWNER, ledger)


GOOD = {"name": "conformance-x-bp", "ownerId": OWNER, "source": {"repo": lib.BLUEPRINT_REPO},
        "autoSync": False, "existingResources": "create_new"}


def test_guard_allows_the_pinned_draft(ledger):
    _guard("post", "/blueprints", GOOD, ledger)
    _guard("post", "/blueprints", {k: v for k, v in GOOD.items() if k != "existingResources"}, ledger)


@pytest.mark.parametrize("change", [
    {"source": {"repo": "https://github.com/someone/else"}},
    {"source": {"repo": lib.BLUEPRINT_REPO, "branch": "other"}},
    {"source": {"repo": lib.BLUEPRINT_REPO, "path": "elsewhere.yaml"}},
    {"source": lib.BLUEPRINT_REPO},
    {"autoSync": True},
    {"autoSync": None},
    {"existingResources": "adopt"},
    {"extra": 1},
])
def test_guard_refuses_other_creates(ledger, change):
    with pytest.raises(lib.GuardError):
        _guard("post", "/blueprints", GOOD | change, ledger)


def test_guard_refuses_create_without_auto_sync(ledger):
    with pytest.raises(lib.GuardError, match="autoSync"):
        _guard("post", "/blueprints", {k: v for k, v in GOOD.items() if k != "autoSync"}, ledger)


def test_guard_allows_one_blueprint_per_run(ledger):
    ledger.add("exs-00000000000000000000", "blueprint", "/blueprints/exs-00000000000000000000", "x")
    with pytest.raises(lib.GuardError, match="already made"):
        _guard("post", "/blueprints", GOOD, ledger)


@pytest.mark.parametrize("body,ok", [
    ({"name": "conformance-x-bp-renamed"}, True),
    ({"name": "conformance-x-bp-renamed", "autoSync": False}, True),
    ({"autoSync": True}, False),
    ({"path": "elsewhere.yaml"}, False),
    ({"branch": "other"}, False),
])
def test_guard_limits_updates(ledger, body, ok):
    bp = "exs-00000000000000000000"
    ledger.add(bp, "blueprint", f"/blueprints/{bp}", "x")
    if ok:
        _guard("patch", f"/blueprints/{bp}", body, ledger)
    else:
        with pytest.raises(lib.GuardError):
            _guard("patch", f"/blueprints/{bp}", body, ledger)


@pytest.mark.parametrize("leaf", ["approve", "syncs"])
def test_guard_refuses_approving_or_starting_a_sync(ledger, leaf):
    bp = "exs-00000000000000000000"
    ledger.add(bp, "blueprint", f"/blueprints/{bp}", "x")
    with pytest.raises(lib.GuardError, match="never approved"):
        _guard("post", f"/blueprints/{bp}/{leaf}", {}, ledger)
    with pytest.raises(lib.GuardError, match="never approved"):
        _guard("post", f"/blueprints/{bp}/{leaf}", None, ledger)

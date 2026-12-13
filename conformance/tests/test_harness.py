"""Offline tests for the parts of the harness that delete things or judge drift. No network.

    mise run conformance-test

A real lib.Client talks to FakeRender through httpx.MockTransport, so every request goes through
the same write guard, retries and recording a live run does.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

import check  # noqa: E402
import lib  # noqa: E402
import runs  # noqa: E402
import scenarios  # noqa: E402
import sweep  # noqa: E402

OWN = "tea-conformanceowner01"
OTHER = "tea-someoneelseowner01"
SPEC = lib.Spec(lib.ROOT / "openapi.json")
RUN = "r1"
PREFIX = scenarios.name(RUN, "")

# Ledger IDs must look like Render IDs (lib.ID_RE) or the guard won't recognise them in paths.
PRJ, ENV_MINE, ENV_FOREIGN = "prj-aaaaaaaaaaaaaaaa", "evm-aaaaaaaaaaaaaaaa", "evm-ffffffffffffffff"
SRV = "srv-aaaaaaaaaaaaaaaa"


class FakeRender:
    """Resources by ID: {"kind", "name", "ownerId"?, "projectId"?}. `override[(METHOD, path)]`
    replaces one route's answer with (status, body) or (status, raw bytes)."""

    LISTS = {path: kind for path, kind in sweep.KINDS}

    def __init__(self, state: dict[str, dict]):
        self.state = {k: dict(v) for k, v in state.items()}
        self.override: dict[tuple[str, str], tuple[int, object]] = {}
        self.deletes: list[str] = []

    def obj(self, id: str) -> dict:
        return {k: v for k, v in self.state[id].items() if k != "kind"} | {"id": id}

    def handle(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path.removeprefix("/v1")
        if (req.method, path) in self.override:
            status, body = self.override[(req.method, path)]
            return httpx.Response(status, content=body) if isinstance(body, bytes) else httpx.Response(status, json=body)
        if req.method == "DELETE":
            self.deletes.append(path)
            id = path.rsplit("/", 1)[1]
            if id not in self.state:
                return httpx.Response(404, json={"message": "not found"})
            if self.state[id]["kind"] == "project":  # Render deletes a project's environments with it
                for k in [k for k, v in self.state.items() if v.get("projectId") == id]:
                    del self.state[k]
            del self.state[id]
            return httpx.Response(204)
        if path == "/environments":
            pids = req.url.params.get_list("projectId")
            return httpx.Response(200, json=[{"cursor": "c", "environment": self.obj(k)}
                                             for k, v in self.state.items()
                                             if v["kind"] == "environment" and v["projectId"] in pids])
        if path in self.LISTS:
            owner = req.url.params.get("ownerId")
            return httpx.Response(200, json=[{"cursor": "c", "item": self.obj(k)} for k, v in self.state.items()
                                             if v["kind"] == self.LISTS[path] and v.get("ownerId") == owner])
        id = path.rsplit("/", 1)[1]
        if id in self.state:
            return httpx.Response(200, json=self.obj(id))
        return httpx.Response(404, json={"message": "not found"})


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(sweep.time, "sleep", lambda s: None)
    monkeypatch.setattr(lib.time, "sleep", lambda s: None)


def client(tmp_path: Path, fake: FakeRender, ledgered: list[tuple[str, str, str | None]] = ()) -> lib.Client:
    tmp_path.mkdir(parents=True, exist_ok=True)
    c = lib.Client(api_key="k", owner=OWN, run_dir=tmp_path, spec=SPEC, ledger=lib.Ledger(tmp_path / "ledger.jsonl"))
    c._http = httpx.Client(base_url=lib.DEFAULT_BASE_URL, transport=httpx.MockTransport(fake.handle))
    c.writes_allowed = True
    for id, kind, delete in ledgered:
        c.ledger.add(id, kind, delete)
    return c


def project_state(foreign_env: bool) -> dict:
    st = {PRJ: dict(kind="project", name=PREFIX + "prj", ownerId=OWN),
          ENV_MINE: dict(kind="environment", name="production", projectId=PRJ)}
    if foreign_env:
        st[ENV_FOREIGN] = dict(kind="environment", name="someone-elses", projectId=PRJ)
    return st


LEDGERED_PROJECT = [(PRJ, "project", f"/projects/{PRJ}"), (ENV_MINE, "environment", f"/environments/{ENV_MINE}")]


# ---------------------------------------------------------------------------------- projects

def test_sweep_keeps_project_with_foreign_env_through_both_passes(tmp_path):
    """Ledgered project, named as this run names things, holding an environment nobody ledgered:
    neither the ledger pass nor the name pass may delete it, and the sweep must fail."""
    fake = FakeRender(project_state(foreign_env=True))
    c = client(tmp_path, fake, LEDGERED_PROJECT)
    assert sweep.sweep(c, PREFIX) > 0
    assert f"/projects/{PRJ}" not in fake.deletes
    assert f"/environments/{ENV_FOREIGN}" not in fake.deletes
    assert ENV_FOREIGN in fake.state


def test_sweep_deletes_project_whose_envs_are_all_ledgered(tmp_path):
    fake = FakeRender(project_state(foreign_env=False))
    c = client(tmp_path, fake, LEDGERED_PROJECT)
    assert sweep.sweep(c, PREFIX) == 0
    assert PRJ not in fake.state


def test_sweep_keeps_unledgered_project_found_by_name(tmp_path):
    """A crashed run's project that never reached the ledger: its environments aren't ledgered
    either, so it's kept and reported, even with --delete-unledgered."""
    fake = FakeRender(project_state(foreign_env=False))
    for unledgered in (False, True):
        c = client(tmp_path / str(unledgered), fake)
        assert sweep.sweep(c, PREFIX, delete_unledgered=unledgered) > 0
        assert f"/projects/{PRJ}" not in fake.deletes


@pytest.mark.parametrize("foreign_env", [True, False])
def test_teardown_project_delete_checks_envs_at_teardown(tmp_path, foreign_env):
    """scenarios.delete_project checks environments when the queued DELETE runs, not when it was
    queued: an environment added in between keeps the project."""
    fake = FakeRender(project_state(foreign_env=False))
    c = client(tmp_path, fake, LEDGERED_PROJECT)
    c.teardown, c.scenario = {}, "projects"
    scenarios.delete_project(c, PRJ)
    if foreign_env:
        fake.state[ENV_FOREIGN] = dict(kind="environment", name="added-later", projectId=PRJ)
    scenarios.run_teardown(c)
    assert (f"/projects/{PRJ}" in fake.deletes) is not foreign_env
    if not foreign_env:  # the DELETE is still recorded for the checker
        recorded = [json.loads(l) for l in (tmp_path / "exchanges.jsonl").read_text().splitlines()]
        assert any(e["method"] == "delete" and e["path"] == f"/projects/{PRJ}" for e in recorded)


def test_teardown_keeps_project_when_env_list_fails(tmp_path):
    fake = FakeRender(project_state(foreign_env=False))
    fake.override[("GET", "/environments")] = (200, b"null")
    c = client(tmp_path, fake, LEDGERED_PROJECT)
    c.teardown, c.scenario = {}, "projects"
    scenarios.delete_project(c, PRJ)
    scenarios.run_teardown(c)
    assert f"/projects/{PRJ}" not in fake.deletes


# ----------------------------------------------------------------- malformed inventories/lookups

@pytest.mark.parametrize("body", [b"null", b"[]", b'"x"', b"not json"])
def test_malformed_ownership_lookup_fails_the_sweep(tmp_path, body):
    fake = FakeRender({SRV: dict(kind="service", name="x", ownerId=OWN)})
    fake.override[("GET", f"/services/{SRV}")] = (200, body)
    c = client(tmp_path, fake, [(SRV, "service", f"/services/{SRV}")])
    assert sweep.sweep(c, None) == 1
    assert fake.deletes == []


def test_ownership_lookup_for_another_id_fails_the_sweep(tmp_path):
    fake = FakeRender({SRV: dict(kind="service", name="x", ownerId=OWN)})
    fake.override[("GET", f"/services/{SRV}")] = (200, {"id": "srv-bbbbbbbbbbbbbbbb", "ownerId": OWN})
    c = client(tmp_path, fake, [(SRV, "service", f"/services/{SRV}")])
    assert sweep.sweep(c, None) == 1
    assert fake.deletes == []


def test_environment_without_project_fails_the_sweep(tmp_path):
    fake = FakeRender({ENV_MINE: dict(kind="environment", name="production", projectId=None)})
    c = client(tmp_path, fake, [(ENV_MINE, "environment", f"/environments/{ENV_MINE}")])
    assert sweep.sweep(c, None) == 1
    assert fake.deletes == []


def test_ownership_lookup_503_fails_the_sweep(tmp_path):
    fake = FakeRender({SRV: dict(kind="service", name="x", ownerId=OWN)})
    fake.override[("GET", f"/services/{SRV}")] = (503, {"message": "down"})
    c = client(tmp_path, fake, [(SRV, "service", f"/services/{SRV}")])
    assert sweep.sweep(c, None) == 1


@pytest.mark.parametrize("body", [b"", b"null", b"{}"])
def test_list_all_rejects_non_list_bodies(tmp_path, body):
    fake = FakeRender({})
    fake.override[("GET", "/services")] = (200, body)
    with pytest.raises(lib.ListError):
        client(tmp_path, fake).list_all("/services")


def test_null_environment_list_keeps_project_and_fails_the_sweep(tmp_path):
    fake = FakeRender(project_state(foreign_env=True))
    fake.override[("GET", "/environments")] = (200, b"null")
    c = client(tmp_path, fake, LEDGERED_PROJECT)
    assert sweep.sweep(c, PREFIX) == 1
    assert f"/projects/{PRJ}" not in fake.deletes


def test_malformed_environment_entry_keeps_project(tmp_path):
    fake = FakeRender(project_state(foreign_env=False))
    fake.override[("GET", "/environments")] = (200, [{"cursor": "c", "environment": {"name": "no id"}}])
    c = client(tmp_path, fake, LEDGERED_PROJECT)
    assert sweep.sweep(c, PREFIX) == 1
    assert f"/projects/{PRJ}" not in fake.deletes


# --------------------------------------------------------------------------- scope of the sweep

def test_sweep_matches_this_runs_names_exactly(tmp_path):
    fake = FakeRender({
        "srv-1111111111111111": dict(kind="service", name=PREFIX + "srv", ownerId=OWN),
        "srv-2222222222222222": dict(kind="service", name="conformance-r1-x-srv", ownerId=OWN),
        "srv-3333333333333333": dict(kind="service", name=PREFIX + "unknown-suffix", ownerId=OWN),
    })
    assert sweep.sweep(client(tmp_path, fake), PREFIX) == 0
    assert fake.deletes == ["/services/srv-1111111111111111"]


def test_sweep_leaves_ledgered_resource_of_another_owner(tmp_path):
    fake = FakeRender({SRV: dict(kind="service", name=PREFIX + "srv", ownerId=OTHER)})
    c = client(tmp_path, fake, [(SRV, "service", f"/services/{SRV}")])
    assert sweep.sweep(c, PREFIX) == 0
    assert fake.deletes == []


def test_failed_delete_is_reported_as_left(tmp_path):
    fake = FakeRender({SRV: dict(kind="service", name="x", ownerId=OWN)})
    fake.override[("DELETE", f"/services/{SRV}")] = (500, {"message": "boom"})
    c = client(tmp_path, fake, [(SRV, "service", f"/services/{SRV}")])
    assert sweep.sweep(c, None) == 1


# ---------------------------------------------------------------------------------------- guard

@pytest.mark.parametrize("body,params,allowed", [
    ({"resourceIds": ["evg-otherotherother"]}, None, False),
    (None, {"resourceIds": ["evg-otherotherother"]}, False),
    ({"resourceIds": ["evg-minemineminemine"]}, None, True),
])
def test_guard_checks_resource_ids(tmp_path, body, params, allowed):
    led = lib.Ledger(tmp_path / "l.jsonl")
    led.add(ENV_MINE, "environment", "x")
    led.add("evg-minemineminemine", "env-group", "x")
    path = f"/environments/{ENV_MINE}/resources"
    if allowed:
        lib.check_write("post", path, body, OWN, led, params)
    else:
        with pytest.raises(lib.GuardError):
            lib.check_write("post" if body else "delete", path, body, OWN, led, params)


# ------------------------------------------------------------------------------- run isolation

def test_run_dir_is_reserved_once(tmp_path):
    lib.reserve_run_dir(tmp_path / "out" / "r1", {"runId": "r1", "started": "t"})
    with pytest.raises(SystemExit):
        lib.reserve_run_dir(tmp_path / "out" / "r1", {"runId": "r1", "started": "t"})


def test_latest_recording_skips_sweep_folders(tmp_path):
    def mk(name, started=None, at="2026-12-13T00:00:00Z"):
        d = tmp_path / name
        d.mkdir()
        (d / "exchanges.jsonl").write_text(json.dumps({"at": at}) + "\n")
        if started:
            (d / runs.RUN_MARKER).write_text(json.dumps({"started": started}))
    mk("20261213-010000", at="2026-12-13T01:00:00Z")                 # before the marker existed
    mk("20261213-020000-ab12", started="2026-12-13T02:00:00Z")
    mk("sweep-20261213-030000", at="2026-12-13T03:00:00Z")           # newer, but a sweep
    assert runs.latest_recording(tmp_path).name == "20261213-020000-ab12"
    assert [p.name for p in runs.recordings(tmp_path)] == ["20261213-010000", "20261213-020000-ab12"]


# ------------------------------------------------------------------------- drift classification

BODY = {("2XX", "body")}
STATUS_200 = {("200", "status")}
SCHEMA_ERR = {"section": "D", "path": "/x", "message": "'headers' is a required property"}


@pytest.mark.parametrize("quirks,status,errors,documented", [
    (BODY, 201, [SCHEMA_ERR], True),
    (BODY, 202, [{"section": "E", "path": "", "message": "status 202 not declared (201)"}], False),
    (BODY, 201, [{"section": "D", "path": "", "message": "non-JSON body (text/plain)"}], False),
    (BODY, 201, [{"section": "D", "path": "", "message": "empty body where the spec declares one"}], False),
    (BODY, 400, [SCHEMA_ERR], False),
    (STATUS_200, 200, [{"section": "E", "path": "", "message": "status 200 not declared (201)"}], True),
    (STATUS_200, 200, [SCHEMA_ERR], False),
    (BODY | STATUS_200, 200, [{"section": "E", "path": "", "message": "status 200 not declared (201)"}], True),
])
def test_is_documented(quirks, status, errors, documented):
    assert check.is_documented(quirks, status, errors) is documented

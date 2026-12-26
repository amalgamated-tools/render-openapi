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
import record  # noqa: E402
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
WHK = "whk-aaaaaaaaaaaaaaaa"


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


def test_list_all_reads_null_as_empty_only_where_documented(tmp_path):
    fake = FakeRender({})
    fake.override[("GET", "/workflows")] = (200, b"null")
    assert client(tmp_path, fake).list_all("/workflows") == []
    for path in ("/services", "/projects"):
        fake.override[("GET", path)] = (200, b"null")
        with pytest.raises(lib.ListError):
            client(tmp_path, fake).list_all(path)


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

def test_named_sweep_matches_this_runs_names_exactly(tmp_path):
    fake = FakeRender({
        "srv-1111111111111111": dict(kind="service", name=PREFIX + "srv", ownerId=OWN),
        "srv-2222222222222222": dict(kind="service", name="conformance-r1-x-srv", ownerId=OWN),
        "srv-3333333333333333": dict(kind="service", name=PREFIX + "unknown-suffix", ownerId=OWN),
    })
    assert sweep.sweep(client(tmp_path, fake), PREFIX, delete_named=True) == 0
    assert fake.deletes == ["/services/srv-1111111111111111"]


def test_sweep_never_deletes_by_name_alone(tmp_path):
    """A resource with this run's name but in no ledger is reported, and the run fails; only a
    person asking for that run's leftovers by name (sweep.py --run-id) deletes it."""
    fake = FakeRender({SRV: dict(kind="service", name=PREFIX + "srv", ownerId=OWN)})
    assert sweep.sweep(client(tmp_path, fake), PREFIX) == 1
    assert fake.deletes == [] and SRV in fake.state


def test_resource_named_after_preflight_survives_the_run(tmp_path, monkeypatch):
    """Another checkout with the same run ID (or a person) makes a resource with one of this run's
    names after the preflight passed, under a scenario that never makes that name."""
    fake = FakeRender({})
    c = client(tmp_path / "c", fake)
    c.writes_allowed = False

    class Other:
        @staticmethod
        def run(c, run_id):
            fake.state[SRV] = dict(kind="service", name=PREFIX + "srv", ownerId=OWN)

    monkeypatch.setattr(record, "OUT", tmp_path / "out")
    monkeypatch.setattr(record, "make_client", lambda run_dir, reader=False, run_id=None: c)
    monkeypatch.setattr(record, "verify_owner", lambda c: {"name": "conformance"})
    monkeypatch.setattr(record.importlib, "import_module", lambda m: Other)
    monkeypatch.setattr(sys, "argv", ["record.py", "--run-id", RUN, "--only", "webhooks", "--no-crawl"])
    assert record.main() == 1  # reported as left
    assert fake.deletes == [] and SRV in fake.state


@pytest.mark.parametrize("name", [None, 7, "missing"])
def test_inventory_entry_without_a_name_fails(tmp_path, name):
    item = {"id": SRV, "ownerId": OWN} | ({} if name == "missing" else {"name": name})
    fake = FakeRender({})
    fake.override[("GET", "/services")] = (200, [{"cursor": "c", "service": item}])
    with pytest.raises(lib.ListError, match="no usable name"):
        sweep.names_in_use(client(tmp_path, fake), PREFIX)
    assert sweep.sweep(client(tmp_path / "s", fake), PREFIX) == 1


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


def test_record_refuses_a_run_id_whose_names_are_taken(tmp_path, monkeypatch):
    """A resource already named as run r1 names things must stop the run before any write, even
    when the scenario that would make that name isn't selected; else the sweep would delete it."""
    fake = FakeRender({SRV: dict(kind="service", name=PREFIX + "srv", ownerId=OWN)})
    c = client(tmp_path / "c", fake)
    c.writes_allowed = False
    writes = []
    monkeypatch.setattr(record, "OUT", tmp_path / "out")
    monkeypatch.setattr(record, "make_client", lambda run_dir, reader=False, run_id=None: c)
    monkeypatch.setattr(record, "verify_owner", lambda c: {"name": "conformance"})
    monkeypatch.setattr(record.importlib, "import_module", lambda m: writes.append(m))
    monkeypatch.setattr(sys, "argv", ["record.py", "--run-id", RUN, "--only", "webhooks", "--no-crawl"])
    with pytest.raises(SystemExit):
        record.main()
    assert writes == [] and fake.deletes == [] and SRV in fake.state


def test_names_in_use_finds_this_runs_names_only(tmp_path):
    fake = FakeRender({SRV: dict(kind="service", name=PREFIX + "srv", ownerId=OWN),
                       "srv-2222222222222222": dict(kind="service", name="conformance-r2-srv", ownerId=OWN)})
    assert sweep.names_in_use(client(tmp_path, fake), PREFIX) == [("service", SRV, PREFIX + "srv")]


@pytest.mark.parametrize("entry", [{}, None, {"name": PREFIX + "whk"}, {"id": ""}, {"id": 7}])
def test_malformed_owner_list_entry_fails_the_sweep(tmp_path, entry):
    """A ledgered webhook carries no owner, so the owner-filtered list is its proof; an entry that
    can't be judged there must fail the sweep, not read as "foreign" and leave it behind."""
    fake = FakeRender({WHK: dict(kind="webhook", name="x")})  # no ownerId, like a real webhook
    fake.override[("GET", "/webhooks")] = (200, [entry])
    c = client(tmp_path, fake, [(WHK, "webhook", f"/webhooks/{WHK}")])
    assert sweep.sweep(c, None) == 1
    assert sweep.sweep(client(tmp_path / "named", fake), PREFIX) == 1  # the name inventory too


def test_full_page_without_cursor_is_not_a_complete_list(tmp_path):
    fake = FakeRender({})
    fake.override[("GET", "/environments")] = (200, [{"environment": {"id": ENV_MINE}},
                                                     {"environment": {"id": ENV_FOREIGN}}])
    with pytest.raises(lib.ListError, match="without a continuation cursor"):
        client(tmp_path, fake).list_all("/environments", limit=2)
    assert len(client(tmp_path / "short", fake).list_all("/environments", limit=3)) == 2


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


@pytest.mark.parametrize("path,allowed", [
    (f"/notification-settings/owners/{OWN}", True),
    (f"/logs/streams/owner/{OWN}", True),
    (f"/metrics-stream/{OWN}", True),
    (f"/notification-settings/owners/{OTHER}", False),   # someone else's settings
    (f"/services/{OWN}", False),                         # the owner ID only counts on settings paths
])
def test_guard_allows_the_owner_id_only_on_settings_paths(tmp_path, path, allowed):
    led = lib.Ledger(tmp_path / "l.jsonl")
    if allowed:
        lib.check_write("patch", path, {}, OWN, led)
    else:
        with pytest.raises(lib.GuardError):
            lib.check_write("patch", path, {}, OWN, led)


@pytest.mark.parametrize("body", [
    {"serviceIds": ["srv-otherotherother1"]},
    {"deploy": {"serviceIds": ["srv-otherotherother1"]}},
    {"serviceDetails": {"buildSourceId": "bsr-otherotherother"}},
    {"envGroupIds": "evg-otherotherother"},
])
def test_guard_checks_nested_and_new_id_fields(tmp_path, body):
    led = lib.Ledger(tmp_path / "l.jsonl")
    led.add(SRV, "service", f"/services/{SRV}")
    with pytest.raises(lib.GuardError, match="not created by this run"):
        lib.check_write("post", f"/services/{SRV}/deploys", body, OWN, led)
    lib.check_write("post", f"/services/{SRV}/deploys", {"deploy": {"serviceIds": [SRV]}}, OWN, led)


@pytest.mark.parametrize("path,field,target,allowed", [
    ("/task-runs", "task", "mine/add", True),
    ("/flow-runs", "flow", "mine/pipeline", True),
    ("/task-runs", "task", "theirs/add", False),
    ("/task-runs", "task", "add", False),       # no workflow slug at all
    ("/flow-runs", "flow", None, False),
])
def test_guard_starts_runs_only_in_this_runs_workflows(tmp_path, path, field, target, allowed):
    led = lib.Ledger(tmp_path / "l.jsonl")
    led.add("wfl-minemineminemine", "workflow", "/workflows/wfl-minemineminemine", "x", slug="mine")
    body = {field: target, "input": []}
    if allowed:
        lib.check_write("post", path, body, OWN, led, paid=True)
        # Owning the workflow isn't enough: a run is billed, so it also needs --paid.
        with pytest.raises(lib.GuardError, match="--paid"):
            lib.check_write("post", path, body, OWN, led)
    else:
        with pytest.raises(lib.GuardError):
            lib.check_write("post", path, body, OWN, led, paid=True)


def test_redis_alias_creates_must_be_free(tmp_path):
    led = lib.Ledger(tmp_path / "l.jsonl")
    lib.check_write("post", "/redis", {"ownerId": OWN, "plan": "free", "name": "x"}, OWN, led)
    with pytest.raises(lib.GuardError):
        lib.check_write("post", "/redis", {"ownerId": OWN, "plan": "starter", "name": "x"}, OWN, led)


SRV_ID = "srv-minemineminemine"
WEB = {"type": "web_service", "name": "x", "ownerId": OWN}


@pytest.mark.parametrize("method,path,body,paid,allowed", [
    # Without --paid, only free plans; a non-static create must name its plan.
    ("post", "/services", WEB | {"serviceDetails": {"plan": "free"}}, False, True),
    ("post", "/services", WEB | {"serviceDetails": {"plan": "starter"}}, False, False),
    ("post", "/services", WEB | {"serviceDetails": {}}, False, False),
    ("post", "/services", WEB | {"serviceDetails": {}}, True, False),
    ("post", "/services", {"type": "static_site", "name": "x", "ownerId": OWN}, False, True),
    # --paid allows starter, and nothing bigger.
    ("post", "/services", WEB | {"serviceDetails": {"plan": "starter"}}, True, True),
    ("post", "/services", WEB | {"serviceDetails": {"plan": "standard"}}, True, False),
    ("patch", f"/services/{SRV_ID}", {"serviceDetails": {"plan": "pro"}}, True, False),
    ("post", f"/services/{SRV_ID}/preview", {"imagePath": "nginx:stable", "plan": "standard"}, True, False),
    # Key Value stays free even with --paid; Postgres may use its cheapest paid plan with --paid
    # (tests/test_postgres_paid.py has the rest).
    ("post", "/key-value", {"ownerId": OWN, "name": "x", "plan": "starter"}, True, False),
    ("patch", "/postgres/dpg-minemineminemine-a", {"plan": "basic_256mb"}, True, True),
    ("patch", "/postgres/dpg-minemineminemine-a", {"plan": "basic_256mb"}, False, False),
    ("patch", "/postgres/dpg-minemineminemine-a", {"plan": "standard"}, True, False),
    ("post", "/postgres", {"ownerId": OWN, "name": "x"}, True, False),
    # Limits hold on every run.
    ("post", f"/services/{SRV_ID}/scale", {"numInstances": 2}, True, True),
    ("post", f"/services/{SRV_ID}/scale", {"numInstances": 3}, True, False),
    ("post", f"/services/{SRV_ID}/scale", {"numInstances": "2"}, True, False),
    ("post", "/services", WEB | {"serviceDetails": {"plan": "starter", "numInstances": 5}}, True, False),
    ("put", f"/services/{SRV_ID}/autoscaling", {"enabled": True, "min": 1, "max": 2}, True, True),
    ("put", f"/services/{SRV_ID}/autoscaling", {"enabled": True, "min": 1, "max": 10}, True, False),
    ("put", f"/services/{SRV_ID}/autoscaling", {"enabled": True, "min": 1}, True, False),
    ("post", "/services", WEB | {"serviceDetails": {"plan": "starter", "autoscaling": {"max": 4}}}, True, False),
    ("post", "/disks", {"name": "x", "sizeGB": 1, "mountPath": "/d", "serviceId": SRV_ID}, True, True),
    ("post", "/disks", {"name": "x", "sizeGB": 1, "mountPath": "/d", "serviceId": "srv-someoneelsesxxxx"}, True, False),
    ("post", "/disks", {"name": "x", "sizeGB": 50, "mountPath": "/d", "serviceId": SRV_ID}, True, False),
    ("patch", "/disks/dsk-minemineminemine", {"sizeGB": 2}, True, False),
    ("post", "/services", WEB | {"serviceDetails": {"plan": "starter", "disk": {"name": "d", "mountPath": "/d",
                                                                                 "sizeGB": 10}}}, True, False),
    ("post", f"/services/{SRV_ID}/jobs", {"startCommand": "true"}, True, True),
    ("post", f"/services/{SRV_ID}/jobs", {"startCommand": "true", "planId": "plan-srv-010"}, True, False),
])
def test_cost_limits(tmp_path, method, path, body, paid, allowed):
    led = lib.Ledger(tmp_path / "l.jsonl")
    led.add(SRV_ID, "service", f"/services/{SRV_ID}", "x")
    led.add("dsk-minemineminemine", "disk", "/disks/dsk-minemineminemine", "x")
    led.add("dpg-minemineminemine-a", "postgres", "/postgres/dpg-minemineminemine-a", "x")
    if allowed:
        lib.check_write(method, path, body, OWN, led, paid=paid)
    else:
        with pytest.raises(lib.GuardError):
            lib.check_write(method, path, body, OWN, led, paid=paid)


KEPT_SRV = "srv-keptkeptkeptkeptkept"
KEPT_DSK = "dsk-keptkeptkeptkeptkept"


@pytest.mark.parametrize("method,path,body,allowed", [
    ("post", f"/services/{KEPT_SRV}/suspend", None, True),
    ("post", f"/services/{KEPT_SRV}/resume", None, True),
    ("post", f"/disks/{KEPT_DSK}/snapshots/restore", {"snapshotKey": "k"}, True),
    # Never an update, delete or anything else on a kept resource.
    ("delete", f"/services/{KEPT_SRV}", None, False),
    ("patch", f"/services/{KEPT_SRV}", {"name": "x"}, False),
    ("delete", f"/disks/{KEPT_DSK}", None, False),
    ("patch", f"/disks/{KEPT_DSK}", {"name": "x"}, False),
    ("post", f"/services/{KEPT_SRV}/deploys", {}, False),
    ("post", f"/services/{KEPT_SRV}/scale", {"numInstances": 2}, False),
    # Nor may a body point at one.
    ("post", "/disks", {"name": "x", "sizeGB": 1, "mountPath": "/d", "serviceId": KEPT_SRV}, False),
    # An ID that isn't kept is still foreign.
    ("post", "/services/srv-someoneelsesxxxx/suspend", None, False),
])
def test_kept_writes(tmp_path, method, path, body, allowed):
    led = lib.Ledger(tmp_path / "l.jsonl")
    kept = {KEPT_SRV, KEPT_DSK}
    if allowed:
        lib.check_write(method, path, body, OWN, led, paid=True, kept=kept)
    else:
        with pytest.raises(lib.GuardError):
            lib.check_write(method, path, body, OWN, led, paid=True, kept=kept)


def test_sweep_skips_the_kept_name():
    assert not sweep._matches(lib.KEPT_NAME, None)
    assert sweep._matches("conformance-20261213-000000-abcd-web", None)


def test_paid_scenarios_need_the_flag(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["record.py", "--only", "paid_service", "--run-id", "t1"])
    monkeypatch.setattr(record, "OUT", tmp_path)
    monkeypatch.setattr(record, "make_client", lambda *a, **k: client(tmp_path, FakeRender({})))
    with pytest.raises(SystemExit):
        record.main()


def test_multipart_writes_are_guarded_and_recorded(tmp_path):
    fake = FakeRender({})
    sent = []
    fake.handle = lambda req: (sent.append(req), httpx.Response(200, json={"valid": True}))[1]
    c = client(tmp_path, fake)
    with pytest.raises(lib.GuardError):
        c.request("post", "/blueprints/validate", form={"ownerId": OTHER}, files={"file": ("render.yaml", b"x")})
    assert sent == []  # refused before anything was sent

    c.request("post", "/blueprints/validate", form={"ownerId": OWN}, files={"file": ("render.yaml", b"x")})
    assert sent[0].headers["content-type"].startswith("multipart/form-data")
    c._exchanges.close()
    ex = json.loads((tmp_path / "exchanges.jsonl").read_text().splitlines()[-1])
    assert ex["requestBody"] == {"ownerId": OWN, "file": "<file render.yaml>"}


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


def test_empty_recording_never_supersedes_a_real_one(tmp_path, monkeypatch):
    old, new = tmp_path / "20261213-010000-aaaa", tmp_path / "20261213-020000-bbbb"
    for d, started in ((old, "2026-12-13T01:00:00Z"), (new, "2026-12-13T02:00:00Z")):
        d.mkdir()
        (d / runs.RUN_MARKER).write_text(json.dumps({"started": started}))
    (old / "exchanges.jsonl").write_text(json.dumps({"at": "x"}) + "\n")
    (new / "exchanges.jsonl").write_text("")  # stopped before its first response
    assert runs.latest_recording(tmp_path) == old
    monkeypatch.setattr(sys, "argv", ["check.py", str(new)])
    with pytest.raises(SystemExit, match="no recorded exchanges"):
        check.main()


# ------------------------------------------------------------------------- drift classification

BODY = {("2XX", "body")}
STATUS_200 = {("200", "status")}
SCHEMA_ERR = {"section": "D", "path": "/x", "message": "'headers' is a required property"}


@pytest.mark.parametrize("quirks,status,errors,documented", [
    (BODY, 201, [SCHEMA_ERR], False),  # a body row excuses only the errors BODY_ERRORS names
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


ENUM_ERR = {"section": "C", "path": "/plan", "message": "'mega' is not one of ['starter', 'standard']"}


@pytest.mark.parametrize("errors,documented", [
    ([SCHEMA_ERR], True),
    ([SCHEMA_ERR, ENUM_ERR], False),  # a known body quirk doesn't excuse an unrelated new enum value
    ([ENUM_ERR], False),
])
def test_body_quirk_excuses_only_named_errors(errors, documented):
    assert check.is_documented(BODY, 201, errors, [r"^/x 'headers' is a required property$"]) is documented


# An undeclared success is judged through Judge.judge(), body included. POST .../headers declares
# only 201, so a 200 stands in for any success the spec leaves out.
HEADERS = "/services/{serviceId}/headers"
PATCHED = check.Judge(json.loads((lib.ROOT / "openapi.json").read_text()))


@pytest.mark.parametrize("kind,body,content_type,body_errors", [
    ("json", {"id": "a", "path": "/*", "name": "b", "value": "c"}, "application/json", []),
    ("empty", None, None, ["empty body where the spec declares one"]),
    ("text", "<html>", "text/html", ["non-JSON body (text/html)"]),
])
def test_undeclared_success_status_still_checks_the_body(kind, body, content_type, body_errors):
    ex = {"template": HEADERS, "method": "post", "status": 200, "bodyKind": kind, "body": body,
          "contentType": content_type}
    errors = PATCHED.judge(ex)
    assert errors[0]["message"].startswith("status 200 not declared")
    assert [e["message"] for e in errors[1:]] == body_errors
    assert check.is_documented(STATUS_200, 200, errors) is (not body_errors)


# GET /services/{serviceId}/secret-files doesn't declare 400, so it stands in for any undeclared error.
@pytest.mark.parametrize("kind,body,content_type,body_ok", [
    ("json", {"id": "x", "message": "invalid cursor"}, "application/json", True),
    ("empty", None, None, False),
    ("text", "<html>", "text/html", False),
    ("json", ["not", "an", "error"], "application/json", False),
])
def test_undeclared_error_status_still_checks_the_body(kind, body, content_type, body_ok):
    ex = {"template": "/services/{serviceId}/secret-files", "method": "get", "status": 400, "bodyKind": kind,
          "body": body, "contentType": content_type}
    errors = PATCHED.judge(ex)
    assert errors[0]["message"].startswith("status 400 not declared")
    assert (len(errors) == 1) is body_ok
    assert check.is_documented({("400", "status")}, 400, errors) is body_ok


def _x(status, upstream=(), patched=()):
    return {"status": status, "upstream": list(upstream), "patched": list(patched)}


@pytest.mark.parametrize("exchanges,patches,cls", [
    ([_x(400)], ["nullable-lists"], "patched, success not seen"),
    ([_x(400), _x(200)], ["nullable-lists"], "possibly fixed"),
    ([_x(101)], ["nullable-lists"], "possibly fixed"),  # a WebSocket's upgrade is its success
    ([_x(404)], [], "conforms"),
    ([_x(200, upstream=[SCHEMA_ERR])], ["nullable-lists"], "patch still needed"),
])
def test_possibly_fixed_needs_a_success(exchanges, patches, cls):
    assert check.classify(exchanges, patches, set(), []) == cls


# ------------------------------------------------------------------------- review fixes (CodeOtter)

@pytest.mark.parametrize("body,paid,allowed", [
    # Every plan given is checked: a free top-level plan can't hide a paid serviceDetails one.
    (WEB | {"plan": "free", "serviceDetails": {"plan": "standard"}}, False, False),
    (WEB | {"plan": "free", "serviceDetails": {"plan": "starter"}}, False, False),
    (WEB | {"plan": "standard", "serviceDetails": {"plan": "free"}}, False, False),
    # A service's plan must be in serviceDetails, where Render reads it.
    (WEB | {"plan": "free", "serviceDetails": {}}, False, False),
    (WEB | {"serviceDetails": {"plan": "free"}}, False, True),
])
def test_every_plan_is_checked(tmp_path, body, paid, allowed):
    led = lib.Ledger(tmp_path / "l.jsonl")
    if allowed:
        lib.check_write("post", "/services", body, OWN, led, paid=paid)
    else:
        with pytest.raises(lib.GuardError):
            lib.check_write("post", "/services", body, OWN, led, paid=paid)


@pytest.mark.parametrize("path,body,paid,allowed", [
    ("/disks", {"name": "d", "sizeGB": 1, "mountPath": "/d", "serviceId": SRV_ID}, False, False),
    ("/disks", {"name": "d", "mountPath": "/d", "serviceId": SRV_ID}, True, False),
    ("/disks", {"name": "d", "sizeGB": 1, "mountPath": "/d", "serviceId": SRV_ID}, True, True),
    ("/services", WEB | {"serviceDetails": {"plan": "starter", "disk": {"name": "d", "mountPath": "/d",
                                                                         "sizeGB": 1}}}, False, False),
    ("/services", WEB | {"serviceDetails": {"plan": "starter", "disk": {"name": "d", "mountPath": "/d"}}},
     True, False),
    ("/services", WEB | {"serviceDetails": {"plan": "starter", "disk": {"name": "d", "mountPath": "/d",
                                                                         "sizeGB": 1}}}, True, True),
])
def test_disks_need_paid_and_a_size(tmp_path, path, body, paid, allowed):
    led = lib.Ledger(tmp_path / "l.jsonl")
    led.add(SRV_ID, "service", f"/services/{SRV_ID}", "x")
    if allowed:
        lib.check_write("post", path, body, OWN, led, paid=paid)
    else:
        with pytest.raises(lib.GuardError):
            lib.check_write("post", path, body, OWN, led, paid=paid)


@pytest.mark.parametrize("kw", [
    # A plain field smuggled through files, which httpx sends but the guard never sees.
    {"form": {"ownerId": OWN}, "files": {"ownerId": (None, OTHER)}},
    {"files": {"file": ("render.yaml", b"x"), "ownerId": (None, OTHER)}},
    {"form": {"ownerId": OWN}, "files": {"file": b"x"}},
    # A JSON body that's checked but never sent.
    {"json_body": {"ownerId": OWN}, "files": {"file": ("render.yaml", b"x")}},
    # The same field twice.
    {"form": {"ownerId": OWN}, "files": {"ownerId": ("o.txt", b"x")}},
    {"form": {"ownerId": OWN}, "files": [("file", ("a.yaml", b"x")), ("file", ("b.yaml", b"y"))]},
])
def test_multipart_sends_only_what_the_guard_checked(tmp_path, kw):
    fake = FakeRender({})
    sent = []
    fake.handle = lambda req: (sent.append(req), httpx.Response(200, json={"valid": True}))[1]
    c = client(tmp_path, fake)
    with pytest.raises(lib.GuardError):
        c.request("post", "/blueprints/validate", **kw)
    assert sent == []


@pytest.mark.parametrize("statuses", [[429, 200], [429, 429, 429, 429, 429, 429]])
def test_every_response_is_recorded_retries_included(tmp_path, statuses):
    fake = FakeRender({})
    replies = iter(statuses)
    fake.handle = lambda req: httpx.Response(next(replies), json=[])
    c = client(tmp_path, fake)
    resp = c.request("get", "/owners")
    assert resp.status_code == statuses[-1]
    c._exchanges.close()
    recorded = [json.loads(line)["status"] for line in (tmp_path / "exchanges.jsonl").read_text().splitlines()]
    assert recorded == statuses


def test_a_get_that_times_out_is_retried(tmp_path):
    fake = FakeRender({})
    calls = []

    def handle(req):
        calls.append(req)
        if len(calls) < 3:
            raise httpx.ReadTimeout("timed out", request=req)
        return httpx.Response(200, json=[])
    fake.handle = handle
    c = client(tmp_path, fake)
    assert c.request("get", "/owners").status_code == 200
    assert len(calls) == 3
    c._exchanges.close()
    # A timeout has no response, so only the reply that came back is recorded.
    assert len((tmp_path / "exchanges.jsonl").read_text().splitlines()) == 1


def test_a_get_that_keeps_timing_out_raises(tmp_path):
    fake = FakeRender({})
    calls = []
    fake.handle = lambda req: (calls.append(req), (_ for _ in ()).throw(httpx.ConnectTimeout("x", request=req)))[1]
    c = client(tmp_path, fake)
    with pytest.raises(httpx.ConnectTimeout):
        c.request("get", "/owners")
    assert len(calls) == 6


def test_a_write_that_times_out_is_not_retried(tmp_path):
    fake = FakeRender({})
    calls = []
    fake.handle = lambda req: (calls.append(req), (_ for _ in ()).throw(httpx.ReadTimeout("x", request=req)))[1]
    c = client(tmp_path, fake)
    c.writes_allowed = True
    with pytest.raises(httpx.ReadTimeout):
        c.request("post", "/env-groups", json_body={"ownerId": OWN, "name": "conformance-x", "envVars": []})
    assert len(calls) == 1


@pytest.mark.parametrize("run_id", ["r1-srv", "r1-prj", "x-evg", "Bad_ID"])
def test_sweep_refuses_a_run_id_record_would_refuse(run_id, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["sweep.py", "--run-id", run_id])
    monkeypatch.setattr(sweep, "make_client", lambda *a, **k: pytest.fail("reached the network"))
    assert sweep.main() == 2


def test_sweep_with_run_id_loads_only_that_runs_ledger(tmp_path):
    for run in ("run-a", "run-b"):
        (tmp_path / run).mkdir()
        lib.Ledger(tmp_path / run / "ledger.jsonl").add(f"srv-{run}", "service", f"/services/srv-{run}", "x")
    own = tmp_path / "sweep-now"
    assert sweep.ledgers_to_load(tmp_path, "run-a", own) == [tmp_path / "run-a" / "ledger.jsonl"]
    assert sweep.ledgers_to_load(tmp_path, "run-c", own) == []
    assert sorted(sweep.ledgers_to_load(tmp_path, None, own)) == [
        tmp_path / "run-a" / "ledger.jsonl", tmp_path / "run-b" / "ledger.jsonl"]


def test_sweep_with_run_id_deletes_only_that_runs_ledgered_service(tmp_path):
    a, b = "srv-runaaaaaaaaaaaaaaa", "srv-runbbbbbbbbbbbbbbb"
    fake = FakeRender({a: dict(kind="service", name="x", ownerId=OWN), b: dict(kind="service", name="y", ownerId=OWN)})
    for run, sid in (("run-a", a), ("run-b", b)):
        (tmp_path / run).mkdir()
        lib.Ledger(tmp_path / run / "ledger.jsonl").add(sid, "service", f"/services/{sid}", "x")
    c = client(tmp_path / "sweep-now", fake)
    c.writes_allowed = True
    sweep.sweep(c, "conformance-run-a-", sweep.ledgers_to_load(tmp_path, "run-a", tmp_path / "sweep-now"),
                delete_named=True)
    assert a not in fake.state and b in fake.state


def test_judge_follows_a_path_item_ref():
    doc = {
        "openapi": "3.0.3", "info": {"title": "t", "version": "1"},
        "paths": {"/a": {"$ref": "#/x-items/a"}},
        "x-items": {"a": {"get": {"responses": {"200": {"description": "ok", "content": {"application/json": {
            "schema": {"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}}}}}}}}},
    }
    j = check.Judge(doc)
    good = {"template": "/a", "method": "get", "status": 200, "bodyKind": "json", "body": {"id": "x"},
            "contentType": "application/json"}
    assert j.judge(good) == []
    assert j.judge(good | {"body": {"id": 1}})  # the referenced schema is applied


# ------------------------------------------------------------------------------- disk_restore

from scenarios import disk_restore  # noqa: E402


class KeptRender:
    """Just enough of Render for disk_restore: the kept service, its disk and its snapshots.

    As in Render's source, a restore creates no deploy: it records an event and rolls the pod onto
    the new disk, so the deploy list keeps the same live deploy throughout. Pods show up in the
    instance list only after a few reads, after a resume as after a restore."""

    def __init__(self, svc: dict | None = None, snaps: list | None = None, suspend_works: bool = True):
        self.svc = svc
        self.disk = {"id": KEPT_DSK, "name": lib.KEPT_NAME, "mountPath": disk_restore.MOUNT, "serviceId": KEPT_SRV}
        self.snaps = snaps or []
        self.suspend_works = suspend_works
        self.deploy_status = "live"
        self.instances: list[dict] = [] if (svc or {}).get("suspended", "suspended") == "suspended" else [{"id": "pod-before"}]
        self.pending: tuple[int, list[dict]] | None = None  # (instance reads until they show, instances)
        self.restore_event = True
        self.restore_rolls_pod = True
        self.events: list[dict] = []
        self.override: dict[tuple[str, str], tuple[int, object]] = {}
        self.fail_times: dict[tuple[str, str], int] = {}  # answer 500 this many times, then normally
        self.writes: list[tuple[str, str]] = []

    def handle(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path.removeprefix("/v1")
        if self.fail_times.get((req.method, path), 0) > 0:
            self.fail_times[(req.method, path)] -= 1
            return httpx.Response(500, json={"message": "flaky"})
        if (req.method, path) in self.override:
            status, body = self.override[(req.method, path)]
            return httpx.Response(status, json=body)
        if req.method != "GET":
            self.writes.append((req.method, path))
        if (req.method, path) == ("GET", "/services"):
            return httpx.Response(200, json=[{"cursor": "c", "service": self.svc}] if self.svc else [])
        if (req.method, path) == ("POST", "/services"):
            self.svc = kept_service(suspended="not_suspended")
            return httpx.Response(201, json={"service": self.svc, "deployId": "dep-keptkeptkeptkeptkept"})
        if (req.method, path) == ("GET", "/disks"):
            return httpx.Response(200, json=[{"cursor": "c", "disk": self.disk}])
        if (req.method, path) == ("GET", f"/disks/{KEPT_DSK}/snapshots"):
            return httpx.Response(200, json=self.snaps)
        if (req.method, path) == ("POST", f"/services/{KEPT_SRV}/suspend"):
            if self.suspend_works:
                self.svc["suspended"] = "suspended"
                self.instances, self.pending = [], None
            return httpx.Response(202)
        if (req.method, path) == ("POST", f"/services/{KEPT_SRV}/resume"):
            self.svc["suspended"] = "not_suspended"
            self.pending = (2, [{"id": "pod-resumed"}])
            return httpx.Response(202)
        if (req.method, path) == ("POST", f"/disks/{KEPT_DSK}/snapshots/restore"):
            if self.restore_event:
                self.events.append({"id": "evt-restored", "type": "disk_snapshot_restored", "serviceId": KEPT_SRV})
            if self.restore_rolls_pod:
                self.pending = (2, [{"id": "pod-restored"}])
            return httpx.Response(200, json=self.svc)
        if (req.method, path) == ("GET", f"/services/{KEPT_SRV}/instances"):
            if self.pending:
                n, nxt = self.pending
                self.pending = (n - 1, nxt) if n > 1 else None
                if n <= 1:
                    self.instances = nxt
            return httpx.Response(200, json=[i | {"createdAt": "2026-12-13T00:00:00Z"} for i in self.instances])
        if (req.method, path) == ("GET", f"/services/{KEPT_SRV}/events"):
            assert dict(req.url.params).get("type") == "disk_snapshot_restored"
            return httpx.Response(200, json=[{"cursor": "c", "event": e} for e in self.events])
        if (req.method, path) == ("GET", f"/services/{KEPT_SRV}"):
            return httpx.Response(200, json=self.svc)
        if path.endswith("/deploys"):
            return httpx.Response(200, json=[{"cursor": "c", "deploy": {"id": "dep-keptkeptkeptkeptkept",
                                                                         "status": self.deploy_status}}])
        return httpx.Response(200, json={"status": "live"})


def kept_service(**over) -> dict:
    return {"id": KEPT_SRV, "name": lib.KEPT_NAME, "ownerId": OWN, "type": "web_service",
            "imagePath": disk_restore.IMAGE, "suspended": "suspended"} | over


@pytest.fixture
def kept_client(tmp_path, monkeypatch):
    clock = iter(range(0, 10**6, 5))
    monkeypatch.setattr(scenarios.time, "time", lambda: next(clock))
    monkeypatch.setattr(scenarios.time, "sleep", lambda s: None)

    def make(fake: KeptRender) -> lib.Client:
        c = client(tmp_path, FakeRender({}))
        c._http = httpx.Client(base_url=lib.DEFAULT_BASE_URL, transport=httpx.MockTransport(fake.handle))
        c.paid = True
        return c
    return make


@pytest.mark.parametrize("status,body", [
    (503, {"message": "down"}), (200, None), (200, {"not": "a list"}),
    (200, [{"cursor": "c", "service": {"id": "srv-aaaaaaaaaaaaaaaa"}}]),  # no name
    (200, [{"cursor": "c", "service": {"name": "conformance-kept", "ownerId": OWN}}]),  # no id
    (200, ["srv-aaaaaaaaaaaaaaaa"]),
])
def test_kept_service_list_failure_does_not_create_another(kept_client, status, body):
    fake = KeptRender()
    fake.override[("GET", "/services")] = (status, body)
    with pytest.raises(lib.ListError):
        disk_restore.run(kept_client(fake), RUN)
    assert fake.writes == []


@pytest.mark.parametrize("over", [{"imagePath": "docker.io/someone/real-app"}, {"type": "private_service"}])
def test_same_name_service_that_isnt_the_kept_one_gets_no_writes(kept_client, over):
    fake = KeptRender(kept_service(**over))
    with pytest.raises(RuntimeError, match="isn't the kept service"):
        disk_restore.run(kept_client(fake), RUN)
    assert fake.writes == []


def test_kept_disk_must_be_the_one_the_scenario_creates(kept_client):
    fake = KeptRender(kept_service(suspended="not_suspended"))
    fake.disk["mountPath"] = "/var/data"
    with pytest.raises(RuntimeError, match="isn't the one"):
        disk_restore.run(kept_client(fake), RUN)
    assert fake.writes == []  # not even a suspend


@pytest.mark.parametrize("status,body", [(500, {"message": "boom"}), (200, [{"cursor": "c", "disk": {"id": "x"}}])])
def test_failed_disk_list_gets_no_writes(kept_client, status, body):
    fake = KeptRender(kept_service(suspended="not_suspended"))
    fake.override[("GET", "/disks")] = (status, body)
    with pytest.raises(lib.ListError):
        disk_restore.run(kept_client(fake), RUN)
    assert fake.writes == []


def test_suspend_is_attempted_when_the_status_read_fails(kept_client):
    fake = KeptRender(kept_service(suspended="not_suspended"))
    fake.fail_times[("GET", f"/services/{KEPT_SRV}")] = 1  # only the read before the suspend; 500s aren't retried
    disk_restore.run(kept_client(fake), RUN)
    assert ("POST", f"/services/{KEPT_SRV}/suspend") in fake.writes
    assert fake.svc["suspended"] == "suspended"


def test_running_kept_service_with_no_snapshots_is_suspended(kept_client):
    fake = KeptRender(kept_service(suspended="not_suspended"))
    disk_restore.run(kept_client(fake), RUN)
    assert fake.writes == [("POST", f"/services/{KEPT_SRV}/suspend")]
    assert fake.svc["suspended"] == "suspended"


def test_failed_snapshot_list_raises_and_still_suspends(kept_client):
    fake = KeptRender(kept_service(suspended="not_suspended"))
    fake.override[("GET", f"/disks/{KEPT_DSK}/snapshots")] = (500, {"message": "boom"})
    with pytest.raises(RuntimeError, match="500"):
        disk_restore.run(kept_client(fake), RUN)
    assert fake.svc["suspended"] == "suspended"


def test_restore_runs_and_ends_suspended(kept_client):
    fake = KeptRender(kept_service(), snaps=[{"snapshotKey": "old", "createdAt": "2026-12-12T00:00:00Z"},
                                             {"snapshotKey": "new", "createdAt": "2026-12-13T00:00:00Z"}])
    disk_restore.run(kept_client(fake), RUN)
    assert fake.writes == [("POST", f"/services/{KEPT_SRV}/resume"),
                           ("POST", f"/disks/{KEPT_DSK}/snapshots/restore"),
                           ("POST", f"/services/{KEPT_SRV}/suspend")]
    assert fake.svc["suspended"] == "suspended"


@pytest.mark.parametrize("deploy_status", ["update_failed", "build_failed", "canceled"])
def test_restore_whose_deploy_fails_fails_the_scenario_and_still_suspends(kept_client, deploy_status):
    fake = KeptRender(kept_service(), snaps=[{"snapshotKey": "new", "createdAt": "2026-12-13T00:00:00Z"}])
    fake.deploy_status = deploy_status
    with pytest.raises(RuntimeError, match="not live"):
        disk_restore.run(kept_client(fake), RUN)
    assert ("POST", f"/disks/{KEPT_DSK}/snapshots/restore") in fake.writes
    assert fake.svc["suspended"] == "suspended"


def test_refused_restore_fails_the_scenario_and_still_suspends(kept_client):
    fake = KeptRender(kept_service(), snaps=[{"snapshotKey": "new", "createdAt": "2026-12-13T00:00:00Z"}])
    fake.override[("POST", f"/disks/{KEPT_DSK}/snapshots/restore")] = (400, {"message": "no"})
    with pytest.raises(RuntimeError, match="400"):
        disk_restore.run(kept_client(fake), RUN)
    assert fake.svc["suspended"] == "suspended"


def test_restore_waits_for_a_pod_the_restore_started(kept_client):
    """The live deploy is the same before and after a restore, so it proves nothing: the scenario
    must see the restore's event and an instance that wasn't running before it."""
    fake = KeptRender(kept_service(), snaps=[{"snapshotKey": "new", "createdAt": "2026-12-13T00:00:00Z"}])
    reads = []
    orig = fake.handle
    fake.handle = lambda req: (reads.append((req.method, req.url.path.removeprefix("/v1"))), orig(req))[1]
    disk_restore.run(kept_client(fake), RUN)
    restore = reads.index(("POST", f"/disks/{KEPT_DSK}/snapshots/restore"))
    after = reads[restore:]
    assert ("GET", f"/services/{KEPT_SRV}/events") in after
    # The pod the restore started was seen before the service was suspended again.
    suspend = after.index(("POST", f"/services/{KEPT_SRV}/suspend"))
    assert after[:suspend].count(("GET", f"/services/{KEPT_SRV}/instances")) >= 2
    assert fake.pending is None and fake.instances == []


def test_restore_without_a_new_pod_fails_and_still_suspends(kept_client):
    fake = KeptRender(kept_service(suspended="not_suspended"), snaps=[{"snapshotKey": "new", "createdAt": "2026-12-13T00:00:00Z"}])
    fake.restore_rolls_pod = False
    with pytest.raises(RuntimeError, match="no new instance"):
        disk_restore.run(kept_client(fake), RUN)
    assert fake.svc["suspended"] == "suspended"


def test_restore_without_its_event_fails_and_still_suspends(kept_client):
    fake = KeptRender(kept_service(), snaps=[{"snapshotKey": "new", "createdAt": "2026-12-13T00:00:00Z"}])
    fake.restore_event = False
    with pytest.raises(RuntimeError, match="disk_snapshot_restored"):
        disk_restore.run(kept_client(fake), RUN)
    assert fake.svc["suspended"] == "suspended"


def test_an_earlier_runs_restore_event_does_not_pass_for_this_one(kept_client):
    """The disk is kept across runs, so a recent restore event can already be listed. With the pod
    rolling but no new event, the restore must still fail."""
    fake = KeptRender(kept_service(), snaps=[{"snapshotKey": "new", "createdAt": "2026-12-13T00:00:00Z"}])
    fake.events.append({"id": "evt-earlier-run", "type": "disk_snapshot_restored", "serviceId": KEPT_SRV})
    fake.restore_event = False
    with pytest.raises(RuntimeError, match="no new disk_snapshot_restored"):
        disk_restore.run(kept_client(fake), RUN)
    assert fake.svc["suspended"] == "suspended"


def test_restore_passes_with_an_earlier_runs_event_listed(kept_client):
    fake = KeptRender(kept_service(), snaps=[{"snapshotKey": "new", "createdAt": "2026-12-13T00:00:00Z"}])
    fake.events.append({"id": "evt-earlier-run", "type": "disk_snapshot_restored", "serviceId": KEPT_SRV})
    disk_restore.run(kept_client(fake), RUN)
    assert fake.svc["suspended"] == "suspended"


def test_resume_pod_still_starting_is_not_taken_for_the_restores(kept_client):
    """Right after the resume, the instance list is empty. The restore must wait for the resumed pod
    first, or that pod showing up later would pass for one the restore started."""
    fake = KeptRender(kept_service(), snaps=[{"snapshotKey": "new", "createdAt": "2026-12-13T00:00:00Z"}])
    fake.restore_rolls_pod = False
    with pytest.raises(RuntimeError, match="no new instance"):
        disk_restore.run(kept_client(fake), RUN)


def test_running_service_with_no_pods_fails_before_restoring(kept_client):
    fake = KeptRender(kept_service(suspended="not_suspended"), snaps=[{"snapshotKey": "new", "createdAt": "2026-12-13T00:00:00Z"}])
    fake.instances = []
    with pytest.raises(RuntimeError, match="before the restore"):
        disk_restore.run(kept_client(fake), RUN)
    assert ("POST", f"/disks/{KEPT_DSK}/snapshots/restore") not in fake.writes
    assert fake.svc["suspended"] == "suspended"


def test_create_suspends_even_when_the_deploy_wait_fails(kept_client, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("network gone")
    monkeypatch.setattr(disk_restore, "settle_deploys", boom)
    fake = KeptRender()
    with pytest.raises(RuntimeError, match="network gone"):
        disk_restore.run(kept_client(fake), RUN)
    assert fake.writes[-1] == ("POST", f"/services/{KEPT_SRV}/suspend")
    assert fake.svc["suspended"] == "suspended"


def test_suspend_that_does_not_take_fails_loudly(kept_client):
    fake = KeptRender(kept_service(suspended="not_suspended"), suspend_works=False)
    with pytest.raises(RuntimeError, match="did not suspend"):
        disk_restore.run(kept_client(fake), RUN)


# --------------------------------------------------------------- guard shapes, sweep, spec, pages

@pytest.mark.parametrize("where", ["body", "query"])
def test_tuple_of_foreign_ids_is_refused(tmp_path, where):
    ledger = lib.Ledger(tmp_path / "ledger.jsonl")
    ledger.add(ENV_MINE, "environment", f"/environments/{ENV_MINE}", "x")
    src = {"resourceIds": (ENV_FOREIGN,)}
    with pytest.raises(lib.GuardError, match=ENV_FOREIGN):
        lib.check_write("delete", f"/environments/{ENV_MINE}/resources", src if where == "body" else None,
                        OWN, ledger, params=src if where == "query" else None)


@pytest.mark.parametrize("value", [{"id": ENV_FOREIGN}, 7, [ENV_FOREIGN, 7], [""], {ENV_FOREIGN}])
def test_id_field_of_unknown_shape_is_refused(tmp_path, value):
    ledger = lib.Ledger(tmp_path / "ledger.jsonl")
    ledger.add(ENV_MINE, "environment", f"/environments/{ENV_MINE}", "x")
    with pytest.raises(lib.GuardError, match="resourceIds"):
        lib.check_write("post", f"/environments/{ENV_MINE}/resources", {"resourceIds": value}, OWN, ledger)


def test_tuple_ids_reach_the_wire_only_when_ledgered(tmp_path):
    fake = FakeRender({})
    sent = []
    fake.handle = lambda req: sent.append(str(req.url)) or httpx.Response(204)
    c = client(tmp_path, fake, [(ENV_MINE, "environment", f"/environments/{ENV_MINE}")])
    with pytest.raises(lib.GuardError):
        c.request("delete", f"/environments/{ENV_MINE}/resources", params={"resourceIds": (ENV_FOREIGN,)})
    assert sent == []


def test_sweep_refuses_an_empty_run_id(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["sweep.py", "--run-id", ""])
    monkeypatch.setattr(sweep, "make_client", lambda *a, **k: pytest.fail("reached the network"))
    assert sweep.main() == 2
    (tmp_path / "run-a").mkdir()
    lib.Ledger(tmp_path / "run-a" / "ledger.jsonl").add("srv-a", "service", "/services/srv-a", "x")
    assert sweep.ledgers_to_load(tmp_path, "", tmp_path / "sweep-now") == []


REF_DOC = {
    "openapi": "3.0.3", "info": {"title": "t", "version": "1"},
    "paths": {"/a/{aId}": {"$ref": "#/x-items/a"}},
    "x-items": {"a": {
        "parameters": [{"name": "aId", "in": "path", "required": True, "schema": {"type": "string"}}],
        "get": {"operationId": "getA", "parameters": [{"name": "q", "in": "query", "schema": {"type": "string"}}],
                "responses": {"200": {"description": "ok"}}}}},
}


def test_spec_indexes_operations_behind_a_path_item_ref(tmp_path):
    p = tmp_path / "spec.json"
    p.write_text(json.dumps(REF_DOC))
    spec = lib.Spec(p)
    assert spec.template("get", "/a/x1") == "/a/{aId}"
    assert spec.operation_id("get", "/a/{aId}") == "getA"
    assert {(q["in"], q["name"]) for q in spec.parameters("get", "/a/{aId}")} == {("path", "aId"), ("query", "q")}


def test_check_closure_and_unexercised_follow_a_path_item_ref():
    assert ("op", "/a/{aId}", "get") in check.closure(REF_DOC, "/a/{aId}", "get")
    assert "get" in check.path_item(REF_DOC, "/a/{aId}")


def test_every_page_of_a_list_is_recorded(tmp_path):
    fake = FakeRender({})
    pages = iter([[{"cursor": "p1", "item": {"id": "a"}}, {"cursor": "p2", "item": {"id": "b"}}],
                  [{"cursor": "p3", "item": {"id": "c"}}]])
    fake.handle = lambda req: httpx.Response(200, json=next(pages))
    c = client(tmp_path, fake)
    assert [x["id"] for x in c.list_all("/services", limit=2)] == ["a", "b", "c"]
    c._exchanges.close()
    lines = (tmp_path / "exchanges.jsonl").read_text().splitlines()
    assert len(lines) == 2


@pytest.mark.parametrize("path", [f"/services/{SRV}?x=1", "/services/srv-ffffffffffffffff?x=1",
                                  f"/environments/{ENV_MINE}/resources?resourceIds={ENV_FOREIGN}",
                                  f"/services/{SRV}#x", "/services/%73rv-ffffffffffffffff",
                                  f"/services/{SRV}/../srv-ffffffffffffffff", f"/services/./{SRV}"])
def test_write_path_with_query_or_encoding_never_reaches_the_wire(tmp_path, path):
    fake = FakeRender({})
    sent = []
    fake.handle = lambda req: sent.append(str(req.url)) or httpx.Response(204)
    c = client(tmp_path, fake, [(SRV, "service", f"/services/{SRV}"), (ENV_MINE, "environment", None)])
    with pytest.raises(lib.GuardError):
        c.request("delete", path)
    assert sent == []


@pytest.mark.parametrize("items", [{"a": {"$ref": "#/x-items/a"}},
                                   {"a": {"$ref": "#/x-items/b"}, "b": {"$ref": "#/x-items/a"}}])
def test_path_item_ref_cycle_is_an_error_not_a_hang(tmp_path, items):
    doc = {"openapi": "3.0.3", "info": {"title": "t", "version": "1"},
           "paths": {"/a": {"$ref": "#/x-items/a"}}, "x-items": items}
    with pytest.raises(ValueError, match="cycle"):
        check.path_item(doc, "/a")
    with pytest.raises(ValueError, match="cycle"):
        check.Judge(doc).judge({"template": "/a", "method": "get", "status": 200, "bodyKind": "json",
                                "body": {}, "contentType": "application/json"})
    p = tmp_path / "spec.json"
    p.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match="cycle"):
        lib.Spec(p)


@pytest.mark.parametrize("status,body", [(503, {"message": "down"}),
                                         (200, [{"cursor": "c", "postgres": {"id": "dpg-aaaaaaaaaaaaaaaa"}}])])
def test_postgres_preflight_failure_does_not_create(tmp_path, status, body):
    from scenarios import postgres
    fake = FakeRender({})
    fake.override[("GET", "/postgres")] = (status, body)
    c = client(tmp_path, fake)
    with pytest.raises(lib.ListError):
        postgres.run(c, RUN)
    assert not [e for e in (tmp_path / "exchanges.jsonl").read_text().splitlines()
                if json.loads(e)["method"] != "get"]


@pytest.mark.parametrize("method", ["get", "delete"])
@pytest.mark.parametrize("url", ["https://evil.example/services", "http://api.render.com/v1/services",
                                 "//evil.example/services", "services", "evil.example://x"])
def test_request_to_anything_but_an_api_path_never_reaches_the_wire(tmp_path, method, url):
    fake = FakeRender({})
    sent = []
    fake.handle = lambda req: sent.append(str(req.url)) or httpx.Response(200, json=[])
    c = client(tmp_path, fake)
    with pytest.raises(lib.GuardError, match="path under the API"):
        c.request(method, url)
    assert sent == []


@pytest.mark.parametrize("params", [[("resourceIds", ENV_FOREIGN)], f"resourceIds={ENV_FOREIGN}",
                                    httpx.QueryParams({"resourceIds": ENV_FOREIGN}), ((("resourceIds", ENV_FOREIGN)),)])
def test_write_params_that_arent_a_dict_never_reach_the_wire(tmp_path, params):
    fake = FakeRender({})
    sent = []
    fake.handle = lambda req: sent.append(str(req.url)) or httpx.Response(204)
    c = client(tmp_path, fake, [(ENV_MINE, "environment", f"/environments/{ENV_MINE}")])
    with pytest.raises(lib.GuardError, match="must be a dict"):
        c.request("delete", f"/environments/{ENV_MINE}/resources", params=params)
    assert sent == []


def test_wait_for_records_every_poll_and_returns_the_one_that_ended_it(tmp_path, monkeypatch):
    """Intermediate states can drift too, so every poll goes to exchanges.jsonl, and the body that
    satisfied the wait is the one returned: no extra read that could see a later state."""
    monkeypatch.setattr(scenarios.time, "sleep", lambda s: None)
    states = iter(["creating", "creating", "available", "suspended"])
    c = client(tmp_path, FakeRender({}))
    c._http = httpx.Client(base_url=lib.DEFAULT_BASE_URL, transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={"id": "dpg-x", "status": next(states)})))
    body = scenarios.wait_for(c, "/postgres/dpg-x", "status", {"available"}, timeout=60, every=1)
    assert body["status"] == "available"
    c._exchanges.flush()
    rows = [json.loads(l) for l in (c.run_dir / "exchanges.jsonl").read_text().splitlines()]
    assert [r["body"]["status"] for r in rows] == ["creating", "creating", "available"]


def test_reading_with_sends_its_own_key_records_to_the_run_and_cannot_write(tmp_path):
    base = lib.Client(api_key="main-key", owner=OWN, run_dir=tmp_path, spec=SPEC,
                      ledger=lib.Ledger(tmp_path / "ledger.jsonl"))
    base.writes_allowed, base.paid = True, True
    other = base.reading_with("audit-key")
    seen = []
    other._http = httpx.Client(base_url=lib.DEFAULT_BASE_URL, headers=other._http.headers, transport=httpx.MockTransport(
        lambda r: seen.append(r.headers["authorization"]) or httpx.Response(200, json=[])))
    other.request("get", "/organizations/org-dc0agdm417fc73bndadg/audit-logs")
    assert seen == ["Bearer audit-key"]
    assert base.api_key == "main-key" and base.writes_allowed and base.paid
    with pytest.raises(lib.GuardError, match="writes are off"):
        other.request("post", "/services", json_body={})
    rows = [json.loads(l) for l in (tmp_path / "exchanges.jsonl").read_text().splitlines()]
    assert [r["operationId"] for r in rows] == ["list-organization-audit-logs"]
    assert "audit-key" not in (tmp_path / "exchanges.jsonl").read_text()


def _resp_doc(responses: dict, components: dict | None = None) -> dict:
    return {"openapi": "3.0.3", "info": {"title": "t", "version": "1"},
            "paths": {"/a": {"get": {"responses": responses}}},
            "components": {"responses": components or {}}}


def _ex(status: int, body) -> dict:
    return {"template": "/a", "method": "get", "status": status, "bodyKind": "json", "body": body,
            "contentType": "application/json"}


@pytest.mark.parametrize("components", [{"r": {"$ref": "#/components/responses/r"}},
                                        {"r": {"$ref": "#/components/responses/s"},
                                         "s": {"$ref": "#/components/responses/r"}}])
def test_response_ref_cycle_is_an_error_not_a_hang(components):
    doc = _resp_doc({"200": {"$ref": "#/components/responses/r"}}, components)
    j = check.Judge(doc)
    with pytest.raises(ValueError, match="cycle"):
        j.judge(_ex(200, {}))
    with pytest.raises(ValueError, match="cycle"):
        j.doc_resolve("#/components/responses/r")


def test_a_default_response_declares_any_other_status():
    obj = {"type": "object", "required": ["message"], "properties": {"message": {"type": "string"}}}
    doc = _resp_doc({"200": {"description": "ok"},
                     "default": {"description": "error", "content": {"application/json": {"schema": obj}}}})
    j = check.Judge(doc)
    assert j.judge(_ex(503, {"message": "down"})) == []
    errors = j.judge(_ex(503, {"message": 1}))
    assert errors and all(e["section"] != "E" for e in errors)  # the body's wrong, not the status


def test_a_shared_path_parameter_change_is_attributed_to_every_method():
    def doc(param_type):
        return {"openapi": "3.0.3", "info": {"title": "t", "version": "1"},
                "paths": {"/a": {"parameters": [{"name": "q", "in": "query", "schema": {"type": param_type}}],
                                 "get": {"responses": {}}, "post": {"responses": {}}}}}
    touched = check._units(doc("string"), doc("integer"))
    assert touched
    for method in ("get", "post"):
        assert touched & check.closure(doc("integer"), "/a", method)
    # A change to one method still isn't attributed to its sibling.
    other = doc("string")
    other["paths"]["/a"]["post"]["summary"] = "changed"
    assert not check._units(doc("string"), other) & check.closure(other, "/a", "get")


def _crawl_auth(tmp_path, reader: bool, env: dict) -> dict[str, set[str]]:
    """Run the crawl main() would build, against a fake that answers every read with an empty list,
    and return the Authorization headers seen per path."""
    seen: dict[str, set[str]] = {}

    def handle(req):
        seen.setdefault(req.url.path.removeprefix("/v1"), set()).add(req.headers.get("authorization"))
        return httpx.Response(200, json=[])

    c = lib.Client(api_key="main-key", owner=OWN, run_dir=tmp_path, spec=SPEC, ledger=lib.Ledger(tmp_path / "l.jsonl"))
    crawl = record.make_crawl(c, [], 1, reader, env)
    for x in [c, *crawl.by_op.values()]:
        x._http = httpx.Client(base_url=lib.DEFAULT_BASE_URL, headers=x._http.headers,
                               transport=httpx.MockTransport(handle))
    crawl.run()
    return seen


ORG = "org-dc0agdm417fc73bndadg"
AUDIT_ENV = {record.ORG_ENV: ORG, record.ORG_AUDIT_KEY_ENV: "audit-key"}


def test_crawl_sends_the_audit_key_for_the_org_audit_logs_only(tmp_path):
    seen = _crawl_auth(tmp_path, False, AUDIT_ENV)
    org_path = f"/organizations/{ORG}/audit-logs"
    assert seen.pop(org_path) == {"Bearer audit-key"}
    assert f"/owners/{OWN}/audit-logs" in seen  # an ordinary read in the same crawl
    assert set().union(*seen.values()) == {"Bearer main-key"}


def test_crawl_without_the_audit_key_reads_org_audit_logs_with_the_main_key(tmp_path):
    seen = _crawl_auth(tmp_path, False, {record.ORG_ENV: ORG})
    assert seen[f"/organizations/{ORG}/audit-logs"] == {"Bearer main-key"}


def test_reader_crawl_never_uses_the_audit_key_or_org(tmp_path):
    seen = _crawl_auth(tmp_path, True, AUDIT_ENV)
    assert not any(p.startswith("/organizations/") for p in seen)
    assert set().union(*seen.values()) == {"Bearer main-key"}


@pytest.mark.parametrize("body", [
    {"events": []},                                   # an object, not a list
    [{"cursor": "c", "event": None}],                 # an entry without an event
    [{"cursor": "c", "event": {"type": "disk_snapshot_restored"}}],  # a restore event without an ID
])
def test_unreadable_restore_events_fail_rather_than_make_an_empty_baseline(kept_client, body):
    fake = KeptRender(kept_service(), snaps=[{"snapshotKey": "new", "createdAt": "2026-12-13T00:00:00Z"}])
    fake.override[("GET", f"/services/{KEPT_SRV}/events")] = (200, body)
    with pytest.raises(RuntimeError, match="/events"):
        disk_restore.run(kept_client(fake), RUN)
    assert ("POST", f"/disks/{KEPT_DSK}/snapshots/restore") not in fake.writes
    assert fake.svc["suspended"] == "suspended"


def test_a_malformed_env_group_does_not_stop_the_crawl(tmp_path):
    group = "evg-minemineminemine"
    seen: list[str] = []

    def handle(req):
        path = req.url.path.removeprefix("/v1")
        seen.append(path)
        if path == "/env-groups":
            return httpx.Response(200, json=[{"id": group, "ownerId": OWN}])
        if path == f"/env-groups/{group}":
            return httpx.Response(200, json={"id": group, "ownerId": OWN, "envVars": [None, 3, {"key": "OK"}],
                                             "secretFiles": "not-a-list"})
        return httpx.Response(200, json=[])

    c = lib.Client(api_key="k", owner=OWN, run_dir=tmp_path, spec=SPEC, ledger=lib.Ledger(tmp_path / "l.jsonl"))
    crawl = record.make_crawl(c, [], 1, True, {})
    c._http = httpx.Client(base_url=lib.DEFAULT_BASE_URL, transport=httpx.MockTransport(handle))
    crawl.run()
    assert f"/env-groups/{group}/env-vars/OK" in seen  # only the well-formed entry was harvested
    assert seen[-1] != f"/env-groups/{group}"  # the crawl went on past the malformed body


@pytest.mark.parametrize("item,ok", [
    ({"id": "x"}, True),                                   # no ownership field: a deploy, say
    ({"id": "x", "ownerId": OWN}, True),
    ({"id": "x", "owner": {"id": OWN}}, True),
    ({"id": "x", "owner": "tea-someone"}, False),          # a bare string owner
    ({"id": "x", "ownerId": None}, False),
    ({"id": "x", "ownerId": 7}, False),
    ({"id": "x", "owner": {"id": None}}, False),
    ({"id": "x", "ownerId": OWN, "owner": {"id": "tea-someone"}}, False),  # they disagree
    ({"id": "x", "ownerId": OWN, "workspaceId": "tea-someone"}, False),
])
def test_crawl_takes_only_items_whose_ownership_is_ours(item, ok):
    assert record.Crawl(None, [OWN], 1).allowed(item) is ok


def test_crawl_rejects_disagreeing_ownership_even_when_both_workspaces_are_allowed():
    other = "tea-otherotherotherother"
    crawl = record.Crawl(None, [OWN, other], 1)
    assert not crawl.allowed({"id": "x", "ownerId": OWN, "workspaceId": other})
    assert not crawl.allowed({"id": "x", "ownerId": OWN, "owner": {"id": other}})
    assert crawl.allowed({"id": "x", "ownerId": other, "owner": {"id": other}})


@pytest.mark.parametrize("value", ["0", "-2"])
def test_samples_must_be_positive(value):
    import argparse
    with pytest.raises(argparse.ArgumentTypeError):
        record._positive(value)


def _limited(status: int, failed: bool = False) -> dict:
    errs = [{"message": f"status {status} not declared (200)", "section": "E", "path": "/"}] if failed else []
    return {"status": status, "upstream": errs, "patched": errs}


def test_a_retried_rate_limit_does_not_hide_a_key_refusal():
    assert check.classify([_limited(429), _limited(403)], [], set(), []) == "refused by the key"


def test_an_undeclared_rate_limit_beside_a_refusal_is_still_drift():
    assert check.classify([_limited(429, failed=True), _limited(403, failed=True)], [], set(), []) == "new drift"


def test_a_malformed_403_body_beside_a_retried_rate_limit_is_still_drift():
    refused = {"status": 403, "upstream": [SCHEMA_ERR], "patched": [SCHEMA_ERR]}
    assert check.classify([_limited(429), refused], [], set(), []) == "new drift"
    assert check.classify([refused], [], set(), []) == "new drift"


def test_only_rate_limits_are_not_a_key_refusal():
    assert check.classify([_limited(429)], [], set(), []) != "refused by the key"


def test_a_status_the_spec_now_declares_is_no_longer_a_documented_quirk():
    """Render's spec declares 429 on the metrics endpoints since 2026-12-15, so losing it again is drift."""
    quirks = check.documented_ops()
    assert ("400", "status") in quirks["GET /logs"]  # rows are still being read
    assert ("429", "status") not in quirks.get("GET /metrics/memory-limit", set())
    assert ("429", "status") not in quirks.get("DELETE /metrics-stream/{}", set())


def test_the_general_403_row_excuses_no_operation():
    """A refusal is judged by classify(). If the row named operations in its first column, an
    undeclared 403 on them would pass as known."""
    assert not [op for op, q in check.documented_ops().items() if ("403", "status") in q]


def test_sweep_refuses_run_id_with_delete_unledgered(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["sweep.py", "--run-id", "20261213-000000-abcd", "--delete-unledgered"])
    monkeypatch.setattr(sweep, "make_client", lambda *a, **k: pytest.fail("built a client"))
    assert sweep.main() == 2
    assert "can't be used together" in capsys.readouterr().err

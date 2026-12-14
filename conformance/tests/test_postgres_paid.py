"""Offline tests for the paid Postgres scenarios (scenarios/postgres_kept.py and
scenarios/postgres_failover.py) and their guard rules, against a fake Render. Every request goes
through the real Client, so through the write guard."""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from test_harness import OWN, RUN, FakeRender, client, no_sleep  # noqa: F401 - no_sleep is autouse

import lib
import scenarios
from scenarios import postgres_failover, postgres_kept

KEPT = "dpg-keptkeptkeptkeptkept-a"
MINE = "dpg-minemineminemine-a"
GOOD = {"ownerId": OWN, "name": "x", "plan": lib.POSTGRES_PAID_PLAN, "diskSizeGB": 1}
HA = {"ownerId": OWN, "name": "x", "plan": lib.POSTGRES_HA_PLAN, "diskSizeGB": 1, "enableHighAvailability": True}
PITR = {"restoreName": scenarios.name(RUN, "pg-pitr"), "restoreTime": "2026-12-14T00:00:00Z"}


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------------------- guard

@pytest.mark.parametrize("method,path,body,paid,failover,allowed", [
    # The kept database's plan with --paid, a named disk of 1 GB, and nothing else billed.
    ("post", "/postgres", GOOD, True, False, True),
    ("post", "/postgres", GOOD, False, False, False),
    ("post", "/postgres", {k: v for k, v in GOOD.items() if k != "diskSizeGB"}, True, False, False),
    ("post", "/postgres", GOOD | {"diskSizeGB": 2}, True, False, False),
    ("post", "/postgres", GOOD | {"diskSizeGB": True}, True, False, False),
    ("post", "/postgres", GOOD | {"plan": "standard"}, True, True, False),
    ("post", "/postgres", GOOD | {"plan": "pro_8gb"}, True, True, False),
    ("post", "/postgres", GOOD | {"readReplicas": [{"name": "r"}]}, True, False, False),
    ("post", "/postgres", GOOD | {"enableDiskAutoscaling": True}, True, False, False),
    ("post", "/postgres", GOOD | {"enableHighAvailability": False}, True, False, True),
    # The HA plan and high availability only with --failover, and only together.
    ("post", "/postgres", HA, True, True, True),
    ("post", "/postgres", HA, True, False, False),
    ("post", "/postgres", HA, False, True, False),
    ("post", "/postgres", HA | {"plan": lib.POSTGRES_PAID_PLAN}, True, True, False),
    ("post", "/postgres", {k: v for k, v in HA.items() if k != "enableHighAvailability"}, True, False, False),
    ("post", "/postgres", HA | {"enableHighAvailability": "true"}, True, True, False),
    ("patch", f"/postgres/{MINE}", {"enableHighAvailability": True}, True, True, False),
    ("patch", f"/postgres/{MINE}", {"diskSizeGB": 5}, True, False, False),
    ("patch", f"/postgres/{MINE}", {"plan": lib.POSTGRES_HA_PLAN}, True, False, False),
    # A failover, even of this run's database, needs --failover.
    ("post", f"/postgres/{MINE}/failover", None, True, False, False),
    ("post", f"/postgres/{MINE}/failover", None, True, True, True),
    # The kept database: an export, and a recovery with only a run name and a time, with --paid.
    ("post", f"/postgres/{KEPT}/export", None, True, False, True),
    ("post", f"/postgres/{KEPT}/recovery", PITR, True, False, True),
    ("post", f"/postgres/{KEPT}/recovery", PITR, False, False, False),
    ("post", f"/postgres/{KEPT}/recovery", PITR | {"datadogApiKey": "k"}, True, False, False),
    ("post", f"/postgres/{KEPT}/recovery", PITR | {"restoreName": "prod-copy"}, True, False, False),
    ("post", f"/postgres/{KEPT}/recovery", PITR | {"restoreName": lib.KEPT_NAME}, True, False, False),
    ("post", f"/postgres/{KEPT}/recovery", None, True, False, False),
    ("post", f"/postgres/{KEPT}/failover", None, True, True, False),
    ("delete", f"/postgres/{KEPT}", None, True, True, False),
    ("patch", f"/postgres/{KEPT}", {"name": "x"}, True, True, False),
    ("post", f"/postgres/{KEPT}/suspend", None, True, True, False),
    ("post", f"/postgres/{KEPT}/credentials", {"username": "u"}, True, True, False),
    # A database that's neither this run's nor kept gets nothing.
    ("post", "/postgres/dpg-someoneelsesxxxxx-a/export", None, True, True, False),
])
def test_postgres_guard(tmp_path, method, path, body, paid, failover, allowed):
    led = lib.Ledger(tmp_path / "l.jsonl")
    led.add(MINE, "postgres", f"/postgres/{MINE}", "x")
    kw = dict(paid=paid, failover=failover, kept={KEPT}, run_id=RUN)
    if allowed:
        lib.check_write(method, path, body, OWN, led, **kw)
    else:
        with pytest.raises(lib.GuardError):
            lib.check_write(method, path, body, OWN, led, **kw)


def test_export_links_are_not_recorded(tmp_path):
    fake = FakeRender({})
    fake.override[("GET", f"/postgres/{KEPT}/export")] = (200, [
        {"id": "exp-1", "createdAt": "2026-12-14T00:00:00Z", "url": "https://signed.example/dump?sig=s3cret"},
        {"id": "exp-2", "createdAt": "2026-12-14T00:00:00Z"},
    ])
    c = client(tmp_path, fake)
    c.request("get", f"/postgres/{KEPT}/export")
    (ex,) = [json.loads(l) for l in (tmp_path / "exchanges.jsonl").read_text().splitlines()]
    assert "s3cret" not in json.dumps(ex)
    assert ex["body"][0]["url"] == "<export link, not kept>" and ex["body"][0]["id"] == "exp-1"
    assert "url" not in ex["body"][1]


# ------------------------------------------------------------------------------------- fake Render

class PgRender:
    """Postgres databases: each is `creating` for one read, then `end` (per ID, default available).
    Exports appear in the list one read after they're started."""

    def __init__(self, dbs=(), recovery=None, refuse=None, end=None, list_status=200, latest=None):
        self.dbs = {d["id"]: d for d in dbs}
        self.reads: dict[str, int] = {}
        self.exports: dict[str, list] = {}
        self.pending: dict[str, int] = {}
        self.recovery = recovery or {"recoveryStatus": "NOT_AVAILABLE"}
        self.refuse = refuse or {}  # (method, suffix) -> (status, body)
        self.end = end or {}
        self.list_status = list_status
        self.calls: list[tuple[str, str, object]] = []
        self.export_never = False
        # The latest restore point, which Render doesn't report; defaults to startsAt, as live.
        self.latest = latest or self.recovery.get("startsAt")

    def _db(self, body, **over) -> dict:
        pid = f"dpg-{len(self.dbs):020d}-a"
        d = {"id": pid, "owner": {"id": OWN}, "status": "creating", "version": "17",
             "highAvailabilityEnabled": bool(body.get("enableHighAvailability"))} | body | over
        d["id"] = pid
        self.dbs[pid] = d
        return d

    def handle(self, req: httpx.Request) -> httpx.Response:
        m, path = req.method, req.url.path.removeprefix("/v1")
        body = json.loads(req.read()) if req.read() else None
        self.calls.append((m, path, body))
        segs = path.strip("/").split("/")
        if path == "/postgres" and m == "GET":
            if self.list_status != 200:
                return httpx.Response(self.list_status, json={"message": "down"})
            want = req.url.params.get("name")
            return httpx.Response(200, json=[{"cursor": "c", "postgres": d} for d in self.dbs.values()
                                             if want is None or d.get("name") == want])
        if path == "/postgres" and m == "POST":
            return httpx.Response(201, json=self._db(body))
        pid = segs[1]
        d = self.dbs.get(pid)
        if d is None:
            return httpx.Response(404, json={"message": "not found"})
        suffix = segs[2] if len(segs) > 2 else ""
        if (m, suffix) in self.refuse:
            status, rbody = self.refuse[(m, suffix)]
            return httpx.Response(status, json=rbody)
        if suffix == "" and m == "GET":
            self.reads[pid] = self.reads.get(pid, 0) + 1
            if d["status"] == "creating" and self.reads[pid] >= 2:
                d["status"] = self.end.get(pid, self.end.get("*", "available"))
            return httpx.Response(200, json=d)
        if suffix == "" and m == "DELETE":
            del self.dbs[pid]
            return httpx.Response(204)
        if suffix == "export" and m == "POST":
            self.pending[pid] = self.pending.get(pid, 0) + 1
            return httpx.Response(202)
        if suffix == "export" and m == "GET":
            if self.pending.get(pid) and not self.export_never:
                n = len(self.exports.setdefault(pid, []))
                self.exports[pid].append({"id": f"exp-{n}", "createdAt": "2026-12-14T00:00:00Z",
                                          "url": "https://signed.example/x"})
                self.pending[pid] -= 1
            return httpx.Response(200, json=self.exports.get(pid, []))
        if suffix == "recovery" and m == "GET":
            return httpx.Response(200, json=self.recovery)
        if suffix == "recovery" and m == "POST":
            at = datetime.fromisoformat(body["restoreTime"].replace("Z", "+00:00"))
            first = datetime.fromisoformat(self.recovery["startsAt"].replace("Z", "+00:00"))
            last = datetime.fromisoformat(self.latest.replace("Z", "+00:00"))
            if not first <= at <= last:
                return httpx.Response(400, json={"message": f"restore time of {at} is outside {first}..{last}"})
            new = self._db({"name": body["restoreName"], "plan": d["plan"]})
            return httpx.Response(200, json=new)
        if suffix == "failover" and m == "POST":
            d["status"] = "updating_instance"
            self.reads[pid] = 0
            d["status"] = "creating"  # back to available on the next-but-one read
            return httpx.Response(202)
        return httpx.Response(405, json={"message": f"{m} {path}"})

    def writes(self):
        return [(m, p, b) for m, p, b in self.calls if m != "GET"]


def kept_db(**over) -> dict:
    return {"id": KEPT, "name": lib.KEPT_NAME, "owner": {"id": OWN}, "plan": lib.POSTGRES_PAID_PLAN,
            "version": "17", "status": "available", "highAvailabilityEnabled": False, "region": "oregon",
            "diskSizeGB": 1, "diskAutoscalingEnabled": False} | over


@pytest.fixture
def pg_client(tmp_path, monkeypatch):
    clock = iter(range(0, 10**7, 5))
    monkeypatch.setattr(scenarios.time, "time", lambda: next(clock))
    monkeypatch.setattr(scenarios.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(scenarios.time, "sleep", lambda s: None)

    def make(fake: PgRender, failover=False, scenario="postgres_kept") -> lib.Client:
        c = client(tmp_path, FakeRender({}))
        c._http = httpx.Client(base_url=lib.DEFAULT_BASE_URL, transport=httpx.MockTransport(fake.handle))
        c.paid, c.failover = True, failover
        c.run_id = RUN
        c.teardown = {}
        c.scenario = scenario
        return c
    return make


def teardown(c):
    scenarios.run_teardown(c)


# ------------------------------------------------------------------------------------ postgres_kept

def test_first_run_creates_the_kept_database_and_exports(pg_client):
    fake = PgRender()
    c = pg_client(fake)
    postgres_kept.run(c, RUN)
    teardown(c)
    (d,) = fake.dbs.values()
    assert d["name"] == lib.KEPT_NAME and d["plan"] == lib.POSTGRES_PAID_PLAN and d["diskSizeGB"] == 1
    assert d["id"] in c.kept and d["id"] not in c.ledger.ids
    assert [(m, p.split("/")[-1]) for m, p, _ in fake.writes()] == [("POST", "postgres"), ("POST", "export")]
    assert fake.exports[d["id"]]


def test_recovery_restores_to_a_new_database_that_teardown_deletes(pg_client):
    starts = datetime.now(timezone.utc) - timedelta(days=1)
    fake = PgRender([kept_db()], recovery={"recoveryStatus": "AVAILABLE", "startsAt": _iso(starts)})
    c = pg_client(fake)
    postgres_kept.run(c, RUN)
    (rec,) = [b for m, p, b in fake.writes() if p.endswith("/recovery")]
    assert set(rec) == {"restoreName", "restoreTime"} and rec["restoreName"] == scenarios.name(RUN, "pg-pitr")
    assert rec["restoreTime"] == _iso(starts)
    new = [i for i in fake.dbs if i != KEPT]
    assert len(new) == 1 and new[0] in c.ledger.ids
    teardown(c)
    assert list(fake.dbs) == [KEPT]
    assert not any(m == "DELETE" and KEPT in p for m, p, _ in fake.calls)


def test_recovery_not_ready_is_skipped(pg_client):
    fake = PgRender([kept_db()], recovery={"recoveryStatus": "BACKUP_NOT_READY"})
    postgres_kept.run(pg_client(fake), RUN)
    assert not any(p.endswith("/recovery") for m, p, _ in fake.writes())


def test_restore_time_is_the_earliest_point():
    now = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
    at = postgres_kept._restore_time
    assert at({"startsAt": "2026-12-14T11:59:00Z"}, now) == datetime(2026, 12, 14, 11, 59, tzinfo=timezone.utc)
    assert at({"startsAt": "2026-12-13T00:00:00Z"}, now) == datetime(2026, 12, 13, tzinfo=timezone.utc)
    # A fraction is kept, not rounded up past a window that's a single point; an offset becomes UTC.
    assert at({"startsAt": "2026-12-14T11:59:00.25Z"}, now) == datetime(2026, 12, 14, 11, 59, 0, 250000, tzinfo=timezone.utc)
    assert at({"startsAt": "2026-12-14T13:59:00+02:00"}, now).tzinfo == timezone.utc
    for bad in ({}, {"startsAt": None}, {"startsAt": "soon"}, {"startsAt": "2026-12-14T11:59:00"},
                {"startsAt": "2026-12-14T12:01:00Z"}):
        assert at(bad, now) is None, bad


def test_recovery_with_a_one_point_window_succeeds(pg_client):
    # Live on 2026-12-14: startsAt 20:19:28, latest 20:19, and a restore to 20:21 got 400.
    starts = _iso(datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=7))
    fake = PgRender([kept_db()], recovery={"recoveryStatus": "AVAILABLE", "startsAt": starts}, latest=starts)
    c = pg_client(fake)
    postgres_kept.run(c, RUN)
    assert len(fake.dbs) == 2
    teardown(c)


def test_recovery_without_a_past_start_is_skipped(pg_client):
    starts = datetime.now(timezone.utc) + timedelta(minutes=1)
    fake = PgRender([kept_db()], recovery={"recoveryStatus": "AVAILABLE", "startsAt": _iso(starts)})
    postgres_kept.run(pg_client(fake), RUN)
    assert not any(p.endswith("/recovery") for m, p, _ in fake.writes())


def test_a_failed_recovery_fails_and_is_still_deleted(pg_client):
    fake = PgRender([kept_db()], recovery={"recoveryStatus": "AVAILABLE", "startsAt": "2026-01-01T00:00:00Z"},
                    end={"*": "recovery_failed"})
    c = pg_client(fake)
    with pytest.raises(RuntimeError, match="recovery_failed"):
        postgres_kept.run(c, RUN)
    assert fake.exports.get(KEPT), "the export is still waited for"
    teardown(c)
    assert list(fake.dbs) == [KEPT]


def test_the_recovery_runs_while_the_export_is_pending(pg_client):
    fake = PgRender([kept_db()], recovery={"recoveryStatus": "AVAILABLE", "startsAt": "2026-01-01T00:00:00Z"})
    c = pg_client(fake)
    postgres_kept.run(c, RUN)
    order = [p.rsplit("/", 1)[-1] for m, p, _ in fake.writes()]
    assert order == ["export", "recovery"]
    teardown(c)


def test_a_refused_recovery_fails(pg_client):
    fake = PgRender([kept_db()], recovery={"recoveryStatus": "AVAILABLE", "startsAt": "2026-01-01T00:00:00Z"},
                    refuse={("POST", "recovery"): (400, {"message": "no"})})
    c = pg_client(fake)
    with pytest.raises(RuntimeError, match="400"):
        postgres_kept.run(c, RUN)
    assert not c.ledger.ids


def test_an_export_that_never_appears_fails(pg_client, monkeypatch):
    monkeypatch.setattr(postgres_kept, "EXPORT_TIMEOUT", 60)
    fake = PgRender([kept_db()])
    fake.export_never = True
    with pytest.raises(RuntimeError, match="no new export"):
        postgres_kept.run(pg_client(fake), RUN)


@pytest.mark.parametrize("over", [
    {"plan": "pro_4gb"}, {"plan": "free"}, {"version": "16"}, {"owner": {"id": "tea-someoneelsexxxxxx"}},
    {"owner": None}, {"highAvailabilityEnabled": True}, {"readReplicas": [{"id": "x"}]},
])
def test_a_database_that_only_shares_the_name_is_left_alone(pg_client, over):
    fake = PgRender([kept_db(**over)])
    c = pg_client(fake)
    with pytest.raises(RuntimeError, match="isn't the kept database"):
        postgres_kept.run(c, RUN)
    assert not fake.writes() and not c.kept


def test_two_kept_databases_are_refused(pg_client):
    fake = PgRender([kept_db(), kept_db(id="dpg-keptkeptkeptkeptkep2-a")])
    with pytest.raises(RuntimeError, match="2 databases"):
        postgres_kept.run(pg_client(fake), RUN)
    assert not fake.writes()


def test_a_failed_list_does_not_create_another(pg_client):
    fake = PgRender(list_status=503)
    with pytest.raises(lib.ListError):
        postgres_kept.run(pg_client(fake), RUN)
    assert not fake.writes()


def test_a_kept_database_that_is_not_available_fails_before_writing(pg_client):
    fake = PgRender([kept_db(status="suspended")])
    with pytest.raises(RuntimeError, match="suspended"):
        postgres_kept.run(pg_client(fake), RUN)
    assert not fake.writes()


# -------------------------------------------------------------------------------- postgres_failover

def test_failover_creates_fails_over_and_deletes(pg_client):
    fake = PgRender()
    c = pg_client(fake, failover=True, scenario="postgres_failover")
    postgres_failover.run(c, RUN)
    (d,) = fake.dbs.values()
    assert d["name"] == scenarios.name(RUN, "pg-ha") and d["plan"] == lib.POSTGRES_HA_PLAN
    assert d["enableHighAvailability"] is True and d["diskSizeGB"] == 1
    assert ("POST", f"/postgres/{d['id']}/failover", None) in fake.calls
    teardown(c)
    assert not fake.dbs


def test_failover_needs_high_availability_on_the_database(pg_client, monkeypatch):
    fake = PgRender()
    real = fake._db
    monkeypatch.setattr(fake, "_db", lambda body, **o: real(body, highAvailabilityEnabled=False))
    c = pg_client(fake, failover=True, scenario="postgres_failover")
    with pytest.raises(RuntimeError, match="highAvailabilityEnabled"):
        postgres_failover.run(c, RUN)
    assert not any(p.endswith("/failover") for _, p, _ in fake.calls)
    teardown(c)
    assert not fake.dbs


def test_a_refused_failover_fails_at_once_and_still_deletes(pg_client):
    fake = PgRender(refuse={("POST", "failover"): (400, {"message": "not highly available"})})
    c = pg_client(fake, failover=True, scenario="postgres_failover")
    with pytest.raises(RuntimeError, match="400"):
        postgres_failover.run(c, RUN)
    assert sum(1 for m, p, _ in fake.calls if p.endswith("/failover")) == 1
    teardown(c)
    assert not fake.dbs


def test_a_failover_500_is_retried_until_accepted(pg_client):
    fake = PgRender(refuse={("POST", "failover"): (500, {"message": "internal server error"})})
    real = fake.handle
    tries = []

    def handle(req):
        if req.url.path.endswith("/failover"):
            tries.append(1)
            if len(tries) == 3:
                fake.refuse.clear()
        return real(req)
    fake.handle = handle
    c = pg_client(fake, failover=True, scenario="postgres_failover")
    postgres_failover.run(c, RUN)
    assert len(tries) == 3


def test_a_failover_500_that_never_clears_fails_and_still_deletes(pg_client):
    fake = PgRender(refuse={("POST", "failover"): (500, {"message": "internal server error"})})
    c = pg_client(fake, failover=True, scenario="postgres_failover")
    with pytest.raises(RuntimeError, match="500"):
        postgres_failover.run(c, RUN)
    assert sum(1 for m, p, _ in fake.calls if p.endswith("/failover")) > 1
    teardown(c)
    assert not fake.dbs


def test_failover_without_the_flag_is_refused_by_the_guard(pg_client):
    fake = PgRender()
    c = pg_client(fake, failover=False, scenario="postgres_failover")
    with pytest.raises(lib.GuardError):
        postgres_failover.run(c, RUN)
    assert not fake.writes()


# ---------------------------------------------------------------------------------------- record.py

@pytest.mark.parametrize("flags", [["--failover"], ["--failover", "--paid", "--reads-only"],
                                   ["--failover", "--paid", "--reader"]])
def test_failover_flag_needs_paid_and_writes(tmp_path, monkeypatch, flags):
    import record
    monkeypatch.setattr(record, "OUT", tmp_path / "out")
    monkeypatch.setattr(record, "make_client", lambda *a, **k: pytest.fail("got past the flag check"))
    monkeypatch.setattr(sys, "argv", ["record.py", "--run-id", RUN, *flags])
    with pytest.raises(SystemExit):
        record.main()
    assert not (tmp_path / "out").exists()


def test_only_failover_needs_the_flag(tmp_path, monkeypatch):
    import record
    monkeypatch.setattr(record, "OUT", tmp_path / "out")
    monkeypatch.setattr(record, "make_client", lambda *a, **k: object())
    monkeypatch.setattr(sys, "argv", ["record.py", "--run-id", RUN, "--paid", "--only", "postgres_failover"])
    with pytest.raises(SystemExit):
        record.main()


def test_failover_is_not_part_of_a_plain_paid_run():
    assert "postgres_failover" not in scenarios.PAID_ORDER + scenarios.ORDER
    assert "postgres_kept" in scenarios.PAID_ORDER


# ---------------------------------------------------------------------------------------- PR #11 review

class Clock:
    """Time that moves only when the code sleeps, so a test can see when each request starts."""

    def __init__(self, monkeypatch):
        self.t = 0.0
        monkeypatch.setattr(scenarios.time, "time", lambda: self.t)
        monkeypatch.setattr(scenarios.time, "monotonic", lambda: self.t)
        monkeypatch.setattr(scenarios.time, "sleep", self.sleep)

    def sleep(self, s):
        assert s >= 0
        self.t += s


@pytest.mark.parametrize("over", [
    {"diskSizeGB": 2}, {"diskSizeGB": None}, {"diskSizeGB": True}, {"diskSizeGB": "1"},
    {"diskAutoscalingEnabled": True}, {"diskAutoscalingEnabled": None}, {"region": "frankfurt"},
])
def test_a_kept_database_outside_the_cost_limits_is_left_alone(pg_client, over):
    # A recovery copies the disk, so a bigger or autoscaling one would make a billed copy past the limits.
    fake = PgRender([kept_db(**over)], recovery={"recoveryStatus": "AVAILABLE", "startsAt": "2026-01-01T00:00:00Z"})
    c = pg_client(fake)
    with pytest.raises(RuntimeError, match="isn't the kept database"):
        postgres_kept.run(c, RUN)
    assert not fake.writes() and not c.kept


def test_a_kept_database_missing_its_disk_fields_is_left_alone(pg_client):
    db = {k: v for k, v in kept_db().items() if k not in ("diskSizeGB", "diskAutoscalingEnabled")}
    fake = PgRender([db])
    with pytest.raises(RuntimeError, match="isn't the kept database"):
        postgres_kept.run(pg_client(fake), RUN)
    assert not fake.writes()


def test_a_refused_recovery_with_an_error_id_deletes_nothing(pg_client):
    # Render's error schema has an `id` of its own; it isn't a database to delete.
    fake = PgRender([kept_db(), kept_db(id="dpg-otherotherotherother-a", name="someone-else")],
                    recovery={"recoveryStatus": "AVAILABLE", "startsAt": "2026-01-01T00:00:00Z"},
                    refuse={("POST", "recovery"): (400, {"id": "dpg-otherotherotherother-a", "message": "no"})})
    c = pg_client(fake)
    with pytest.raises(RuntimeError, match="400"):
        postgres_kept.run(c, RUN)
    teardown(c)
    assert not c.ledger.ids
    assert "dpg-otherotherotherother-a" in fake.dbs
    assert not [p for m, p, _ in fake.calls if m == "DELETE"]


@pytest.mark.parametrize("answer", [
    {"id": "dpg-otherotherotherother-a", "name": "someone-else"},
    {"id": "not-a-database", "name": None},
    {"id": KEPT, "name": lib.KEPT_NAME},
])
def test_a_recovery_answer_that_is_not_the_copy_deletes_nothing(pg_client, answer):
    fake = PgRender([kept_db(), kept_db(id="dpg-otherotherotherother-a", name="someone-else")],
                    recovery={"recoveryStatus": "AVAILABLE", "startsAt": "2026-01-01T00:00:00Z"},
                    refuse={("POST", "recovery"): (200, answer)})
    c = pg_client(fake)
    with pytest.raises(RuntimeError, match="isn't a new database named"):
        postgres_kept.run(c, RUN)
    teardown(c)
    assert not c.ledger.ids
    assert not [p for m, p, _ in fake.calls if m == "DELETE"]


@pytest.mark.parametrize("listed", [
    {"url": "https://signed.example/secret-dump"},
    [{"id": 7, "url": "https://signed.example/secret-dump"}],
])
def test_a_malformed_export_list_does_not_leak_the_link(pg_client, listed):
    fake = PgRender([kept_db()], refuse={("GET", "export"): (200, listed)})
    with pytest.raises(RuntimeError) as err:
        postgres_kept.run(pg_client(fake), RUN)
    assert "signed.example" not in str(err.value)
    assert "expected a list of exports" in str(err.value)


def test_a_start_with_an_offset_is_sent_in_utc(pg_client):
    # 23:00 at -05:00 is 04:00 the next day in UTC; relabelling it Z would ask for five hours earlier.
    fake = PgRender([kept_db()], recovery={"recoveryStatus": "AVAILABLE", "startsAt": "2026-01-01T23:00:00-05:00"},
                    latest="2026-01-02T04:00:00Z")
    c = pg_client(fake)
    postgres_kept.run(c, RUN)
    sent = [b for m, p, b in fake.calls if m == "POST" and p.endswith("/recovery")]
    assert sent[0]["restoreTime"] == "2026-01-02T04:00:00Z"
    teardown(c)


def test_a_fractional_one_point_window_is_kept_exact(pg_client):
    # Rounding 00.25 up to 01 would step past a window that's a single point.
    fake = PgRender([kept_db()], recovery={"recoveryStatus": "AVAILABLE", "startsAt": "2026-01-01T11:59:00.25Z"})
    c = pg_client(fake)
    postgres_kept.run(c, RUN)
    sent = [b for m, p, b in fake.calls if m == "POST" and p.endswith("/recovery")]
    assert sent[0]["restoreTime"] == "2026-01-01T11:59:00.250000Z"
    assert len(c.ledger.ids) == 1
    teardown(c)


def test_an_export_listed_only_after_the_deadline_fails(pg_client, monkeypatch):
    monkeypatch.setattr(postgres_kept, "EXPORT_TIMEOUT", 60)
    clock = Clock(monkeypatch)
    fake = PgRender([kept_db()])
    fake.export_never = True
    reads = []
    handle = fake.handle

    def late(req):
        if req.method == "GET" and req.url.path.endswith("/export"):
            reads.append(clock.t)
            fake.export_never = clock.t <= 60  # listed only once the deadline has passed
        return handle(req)
    fake.handle = late
    with pytest.raises(RuntimeError, match="no new export"):
        postgres_kept.run(pg_client(fake), RUN)
    assert reads and max(reads) <= 60


def test_failover_sends_nothing_after_its_deadline(pg_client, monkeypatch):
    monkeypatch.setattr(postgres_failover, "FAILOVER_RETRY", 100)
    monkeypatch.setattr(postgres_failover, "FAILOVER_EVERY", 60)
    fake = PgRender(refuse={("POST", "failover"): (500, {"message": "internal server error"})})
    clock = Clock(monkeypatch)
    sent = []
    handle = fake.handle

    def timed(req):
        if req.method == "POST" and req.url.path.endswith("/failover"):
            sent.append(clock.t)
        return handle(req)
    fake.handle = timed
    c = pg_client(fake, failover=True, scenario="postgres_failover")
    with pytest.raises(RuntimeError, match="500"):
        postgres_failover.run(c, RUN)
    start = sent[0]
    assert len(sent) >= 2 and all(t - start <= 100 for t in sent), sent
    teardown(c)
    assert not fake.dbs


@pytest.mark.parametrize("body,run_id", [
    (PITR | {"restoreName": scenarios.name("20261214-000000-beef", "pg-pitr")}, RUN),
    (PITR | {"restoreName": scenarios.name(RUN, "pg")}, RUN),
    (PITR | {"restoreName": "conformance-anything"}, RUN),
    (PITR, None),
    (PITR | {"restoreTime": "2026-12-14T00:00:00"}, RUN),
    (PITR | {"restoreTime": "yesterday"}, RUN),
    (PITR | {"restoreTime": 1765670400}, RUN),
    ({k: v for k, v in PITR.items() if k != "restoreTime"}, RUN),
])
def test_a_recovery_must_be_named_for_this_run_at_a_real_time(tmp_path, body, run_id):
    led = lib.Ledger(tmp_path / "ledger.jsonl")
    with pytest.raises(lib.GuardError):
        lib.check_write("post", f"/postgres/{KEPT}/recovery", body, OWN, led, paid=True, kept={KEPT}, run_id=run_id)


def test_paid_help_names_the_monthly_database(capsys, monkeypatch):
    import record
    monkeypatch.setattr(sys, "argv", ["record.py", "--help"])
    with pytest.raises(SystemExit):
        record.main()
    out = " ".join(capsys.readouterr().out.split())
    assert lib.KEPT_NAME in out and "every month" in out

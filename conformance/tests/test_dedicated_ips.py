"""Offline tests for scenarios/dedicated_ips.py and its guard rules, against a fake Render. Every
request goes through the real Client, so through the write guard."""
from __future__ import annotations

import httpx
import pytest

from test_harness import RUN, FakeRender, client, no_sleep  # noqa: F401 - no_sleep is autouse

import lib
import scenarios
from scenarios import dedicated_ips


class DipRender:
    """A set is CREATING for two reads, then `end`. Deleting it makes later reads 410."""

    def __init__(self, end="RUNNING", refuse=None):
        self.sets: dict[str, dict] = {}
        self.reads: dict[str, int] = {}
        self.end, self.refuse = end, refuse
        self.creates = 0

    def handle(self, req: httpx.Request) -> httpx.Response:
        m, path = req.method, req.url.path.removeprefix("/v1")
        body = httpx.Response(200, content=req.read()).json() if req.read() else None
        if path == "/dedicated-ips" and m == "POST":
            self.creates += 1
            if self.refuse:
                return httpx.Response(self.refuse[0], json={"message": self.refuse[1]})
            d = {"id": f"egs-{len(self.sets):020d}", "environmentIds": [], "ips": [], "status": "CREATING",
                 "createdAt": "2026-12-13T00:00:00Z", "description": ""} | body
            self.sets[d["id"]] = d
            self.reads[d["id"]] = 0
            return httpx.Response(201, json=d)
        if path == "/dedicated-ips":
            return httpx.Response(200, json=[d for d in self.sets.values() if d["status"] != "DELETED"])
        did = path.split("/")[2]
        d = self.sets.get(did)
        if d is None:
            return httpx.Response(404, json={"message": "not found"})
        if d["status"] == "DELETED":
            return httpx.Response(410, json={"message": "gone"})
        if m == "GET":
            self.reads[did] += 1
            if self.reads[did] >= 2 and d["status"] == "CREATING":
                d["status"] = self.end
                d["ips"] = ["203.0.113.7"] if self.end == "RUNNING" else []
            return httpx.Response(200, json=d)
        if m == "PATCH":
            d |= body
            return httpx.Response(200, json=d)
        if m == "DELETE":
            d["status"] = "DELETED"
            return httpx.Response(204)
        return httpx.Response(405)


@pytest.fixture
def dip_client(tmp_path, monkeypatch):
    clock = iter(range(0, 10**6, 5))
    monkeypatch.setattr(scenarios.time, "time", lambda: next(clock))
    monkeypatch.setattr(scenarios.time, "sleep", lambda s: None)

    def make(fake: DipRender, paid=True) -> lib.Client:
        c = client(tmp_path, FakeRender({}))
        c._http = httpx.Client(base_url=lib.DEFAULT_BASE_URL, transport=httpx.MockTransport(fake.handle))
        c.paid = paid
        c.teardown = {}
        c.scenario = "dedicated_ips"
        return c
    return make


def test_full_run_renames_lists_and_teardown_deletes(dip_client):
    fake = DipRender()
    c = dip_client(fake)
    dedicated_ips.run(c, RUN)
    (d,) = fake.sets.values()
    assert d["name"] == scenarios.name(RUN, "dip-renamed")
    assert d["status"] == "RUNNING"
    scenarios.run_teardown(c)
    assert d["status"] == "DELETED"


def test_failed_set_fails_and_is_still_deleted(dip_client):
    fake = DipRender(end="FAILED")
    c = dip_client(fake)
    with pytest.raises(RuntimeError, match="FAILED"):
        dedicated_ips.run(c, RUN)
    scenarios.run_teardown(c)
    assert [d["status"] for d in fake.sets.values()] == ["DELETED"]


def test_workspace_limit_skips(dip_client, capsys):
    fake = DipRender(refuse=(400, "This workspace is limited to 4 Dedicated IPs"))
    dedicated_ips.run(dip_client(fake), RUN)
    assert "skipping" in capsys.readouterr().out


def test_other_refusal_fails(dip_client):
    fake = DipRender(refuse=(402, "payment required"))
    with pytest.raises(RuntimeError, match="402"):
        dedicated_ips.run(dip_client(fake), RUN)


def test_guard_needs_paid(dip_client):
    fake = DipRender()
    with pytest.raises(lib.GuardError, match="--paid"):
        dedicated_ips.run(dip_client(fake, paid=False), RUN)
    assert fake.creates == 0


def test_guard_allows_one_set_per_run(dip_client):
    fake = DipRender()
    c = dip_client(fake)
    dedicated_ips.run(c, RUN)
    with pytest.raises(lib.GuardError, match="already made"):
        dedicated_ips.run(c, RUN)
    assert fake.creates == 1


@pytest.mark.parametrize("method,path,body", [
    ("post", "/dedicated-ips", {"environmentIds": ["evm-00000000000000000000"]}),
    ("patch", "/dedicated-ips/{id}", {"environmentIds": []}),
])
def test_guard_refuses_environment_ids(dip_client, method, path, body):
    fake = DipRender()
    c = dip_client(fake)
    if method == "patch":
        dedicated_ips.run(c, RUN)
        path = path.format(id=next(iter(fake.sets)))
    else:
        body |= {"name": scenarios.name(RUN, "dip"), "ownerId": c.owner, "region": "oregon"}
    with pytest.raises(lib.GuardError, match="environmentIds"):
        c.request(method, path, json_body=body)

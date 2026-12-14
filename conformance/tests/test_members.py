"""Offline tests for scenarios/members.py and the member write guard, against a fake Render. Every
request goes through the real Client, so through the write guard."""
from __future__ import annotations

import json

import httpx
import pytest

from test_harness import OWN, RUN, FakeRender, client

import lib
from scenarios import members

ME = "usr-aaaaaaaaaaaaaaaaaaaa"
OTHER = "usr-bbbbbbbbbbbbbbbbbbbb"
THIRD = "usr-cccccccccccccccccccc"
PATH = f"/owners/{OWN}/members/{OTHER}"


class MembersRender:
    """The workspace's members. `fail_patch_to` makes a PATCH to that role answer 500."""

    def __init__(self, role="WORKSPACE_CONTRIBUTOR", fail_patch_to=None, fail_restore=False):
        self.members = {ME: "ADMIN", OTHER: role, THIRD: "DEVELOPER"}
        self.fail_patch_to, self.fail_restore = fail_patch_to, fail_restore
        self.writes: list[tuple[str, str, object]] = []

    def handle(self, req: httpx.Request) -> httpx.Response:
        m, path = req.method, req.url.path.removeprefix("/v1")
        body = json.loads(req.content) if req.content else None
        if m == "GET" and path == "/users":
            return httpx.Response(200, json={"id": ME, "email": "me@example.com", "name": "Me"})
        if m == "GET" and path == f"/owners/{OWN}/members":
            return httpx.Response(200, json=[
                {"userId": u, "role": r, "email": f"{u}@example.com", "name": "", "status": "active",
                 "mfaEnabled": False} for u, r in self.members.items()])
        uid = path.rsplit("/", 1)[-1]
        self.writes.append((m, uid, body))
        if uid not in self.members:
            return httpx.Response(404, json={"message": "not found"})
        if m == "PATCH":
            restoring = self.writes[:-1] and any(w[0] == "PATCH" for w in self.writes[:-1])
            if body["role"] == self.fail_patch_to or (self.fail_restore and restoring):
                return httpx.Response(500, json={"message": "boom"})
            self.members[uid] = body["role"]
            return httpx.Response(200, json={"userId": uid, "role": body["role"], "email": "x@example.com",
                                             "name": "", "status": "active", "mfaEnabled": False})
        if m == "DELETE":
            del self.members[uid]
            return httpx.Response(204)
        return httpx.Response(405)


@pytest.fixture
def mclient(tmp_path):
    def make(fake: MembersRender, member=OTHER, remove=False) -> lib.Client:
        c = client(tmp_path, FakeRender({}))
        c._http = httpx.Client(base_url=lib.DEFAULT_BASE_URL, transport=httpx.MockTransport(fake.handle))
        c.member, c.remove_member = member, remove
        c.scenario = "members"
        return c
    return make


def test_changes_the_role_and_puts_it_back(mclient):
    fake = MembersRender()
    members.run(mclient(fake), RUN)
    assert [(w[0], w[2]) for w in fake.writes] == [("PATCH", {"role": "WORKSPACE_VIEWER"}),
                                                   ("PATCH", {"role": "WORKSPACE_CONTRIBUTOR"})]
    assert fake.members[OTHER] == "WORKSPACE_CONTRIBUTOR"


def test_a_viewer_is_changed_to_developer_and_back(mclient):
    fake = MembersRender(role="WORKSPACE_VIEWER")
    members.run(mclient(fake), RUN)
    assert [w[2]["role"] for w in fake.writes] == ["DEVELOPER", "WORKSPACE_VIEWER"]


def test_a_failed_change_still_puts_the_role_back(mclient):
    fake = MembersRender(fail_patch_to="WORKSPACE_VIEWER")
    with pytest.raises(RuntimeError, match="500"):
        members.run(mclient(fake), RUN)
    assert fake.writes[-1] == ("PATCH", OTHER, {"role": "WORKSPACE_CONTRIBUTOR"})
    assert fake.members[OTHER] == "WORKSPACE_CONTRIBUTOR"


def test_a_failed_restore_fails_the_scenario(mclient, capsys):
    fake = MembersRender(fail_restore=True)
    with pytest.raises(RuntimeError, match="set it back to WORKSPACE_CONTRIBUTOR"):
        members.run(mclient(fake), RUN)
    assert "couldn't put member" in capsys.readouterr().out


def test_no_removal_without_the_flag(mclient):
    fake = MembersRender()
    members.run(mclient(fake), RUN)
    assert OTHER in fake.members
    assert not any(w[0] == "DELETE" for w in fake.writes)


def test_removes_with_the_flag(mclient):
    fake = MembersRender()
    members.run(mclient(fake, remove=True), RUN)
    assert OTHER not in fake.members
    assert fake.writes[-1] == ("DELETE", OTHER, None)


@pytest.mark.parametrize("member, state, said", [
    (None, None, "set RENDER_CONFORMANCE_MEMBER"),
    (OTHER, "gone", "invite it again"),
    (OTHER, "ADMIN", "never changes"),
    (OTHER, "OWNER", "never changes"),
])
def test_skips_without_writing(mclient, capsys, member, state, said):
    fake = MembersRender()
    if state == "gone":
        del fake.members[OTHER]
    elif state:
        fake.members[OTHER] = state
    members.run(mclient(fake, member=member), RUN)
    assert said in capsys.readouterr().out
    assert fake.writes == []


# The guard, called directly: what the scenario never sends must be refused.

def _check(method, path, body=None, member=OTHER, remove=False, params=None, tmp_path=None):
    lib.check_write(method, path, body, OWN, lib.Ledger(tmp_path / "ledger.jsonl"), params,
                    member=member, remove_member=remove)


@pytest.mark.parametrize("method, path, body, member, remove, match", [
    ("patch", PATH, {"role": "DEVELOPER"}, None, False, "RENDER_CONFORMANCE_MEMBER"),
    ("patch", f"/owners/{OWN}/members/{THIRD}", {"role": "DEVELOPER"}, OTHER, False, "only member"),
    ("patch", f"/owners/tea-someotherowner0/members/{OTHER}", {"role": "DEVELOPER"}, OTHER, False, "only member"),
    ("patch", PATH, {"role": "ADMIN"}, OTHER, False, "just a role"),
    ("patch", PATH, {"role": "DEVELOPER", "email": "x@example.com"}, OTHER, False, "just a role"),
    ("patch", PATH, None, OTHER, False, "just a role"),
    ("delete", PATH, None, OTHER, False, "--remove-member"),
    ("delete", PATH, {"x": 1}, OTHER, True, "no body"),
    ("post", PATH, {"role": "DEVELOPER"}, OTHER, True, "only PATCH and DELETE"),
    ("delete", f"/owners/{OWN}/members/{THIRD}", None, OTHER, True, "only member"),
])
def test_guard_refuses(tmp_path, method, path, body, member, remove, match):
    with pytest.raises(lib.GuardError, match=match):
        _check(method, path, body, member, remove, tmp_path=tmp_path)


def test_guard_refuses_query_parameters(tmp_path):
    with pytest.raises(lib.GuardError, match="no query"):
        _check("patch", PATH, {"role": "DEVELOPER"}, params={"x": "1"}, tmp_path=tmp_path)


@pytest.mark.parametrize("method, body, remove", [
    ("patch", {"role": "WORKSPACE_VIEWER"}, False),
    ("patch", {"role": "WORKSPACE_CONTRIBUTOR"}, False),
    ("delete", None, True),
])
def test_guard_allows(tmp_path, method, body, remove):
    _check(method, PATH, body, remove=remove, tmp_path=tmp_path)


def test_check_member_refuses_the_keys_own_user(mclient):
    with pytest.raises(SystemExit):
        lib.check_member(mclient(MembersRender(), member=ME))


def test_check_member_refuses_a_non_user_id(mclient):
    with pytest.raises(SystemExit):
        lib.check_member(mclient(MembersRender(), member="tea-aaaaaaaaaaaaaaaa"))


def test_check_member_allows_another_user(mclient):
    lib.check_member(mclient(MembersRender(), member=OTHER))

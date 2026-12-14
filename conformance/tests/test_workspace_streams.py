"""Offline tests for the owner log stream and metrics stream steps in scenarios/workspace.py, against
a fake Render. Every request goes through the real Client, so through the write guard."""
from __future__ import annotations

import json

import httpx
import pytest

from test_harness import OWN, FakeRender, client

import lib
from scenarios import workspace

LOGS = f"/logs/streams/owner/{OWN}"
METRICS = f"/metrics-stream/{OWN}"
LOG_ENDPOINT = "receiver.example.net:443"
METRICS_URL = "https://receiver.example.net:8443/opentelemetry/v1/metrics"


class StreamsRender:
    """Render's two workspace streams. A PUT is accepted only for an endpoint in `reachable`, the way
    Render tests the connection before saving."""

    def __init__(self, reachable=(LOG_ENDPOINT, METRICS_URL), existing=None, fail_delete=False,
                 keep_after_delete=False):
        self.reachable, self.fail_delete, self.keep_after_delete = set(reachable), fail_delete, keep_after_delete
        self.streams: dict[str, dict] = dict(existing or {})
        self.calls: list[tuple[str, str, object]] = []

    def handle(self, req: httpx.Request) -> httpx.Response:
        m, path = req.method, req.url.path.removeprefix("/v1")
        body = json.loads(req.content) if req.content else None
        self.calls.append((m, path, body))
        if m == "GET":
            if path in self.streams:
                return httpx.Response(200, json={k: v for k, v in self.streams[path].items() if k != "token"})
            return httpx.Response(404, json={"message": "not found"})
        if m == "PUT":
            merged = {**self.streams.get(path, {}), **body}
            if merged.get("endpoint", merged.get("url")) not in self.reachable:
                return httpx.Response(400, json={"message": "couldn't connect"})
            self.streams[path] = merged
            return httpx.Response(200, json={k: v for k, v in merged.items() if k != "token"})
        if m == "DELETE":
            if self.fail_delete:
                return httpx.Response(500, json={"message": "boom"})
            if not self.keep_after_delete:
                self.streams.pop(path, None)
            return httpx.Response(204)
        return httpx.Response(405)

    def writes(self, path):
        return [(m, b) for m, p, b in self.calls if p == path and m != "GET"]


@pytest.fixture
def sclient(tmp_path):
    def make(fake: StreamsRender) -> lib.Client:
        c = client(tmp_path, FakeRender({}))
        c._http = httpx.Client(base_url=lib.DEFAULT_BASE_URL, transport=httpx.MockTransport(fake.handle))
        c.scenario = "workspace"
        c.teardown = {}
        return c
    return make


@pytest.fixture
def receivers(monkeypatch):
    monkeypatch.delenv("RENDER_CONFORMANCE_METRICS_TOKEN", raising=False)
    monkeypatch.setenv("RENDER_CONFORMANCE_LOG_ENDPOINT", LOG_ENDPOINT)
    monkeypatch.setenv("RENDER_CONFORMANCE_METRICS_URL", METRICS_URL)


@pytest.fixture
def no_receivers(monkeypatch):
    monkeypatch.delenv("RENDER_CONFORMANCE_LOG_ENDPOINT", raising=False)
    monkeypatch.delenv("RENDER_CONFORMANCE_METRICS_TOKEN", raising=False)
    monkeypatch.delenv("RENDER_CONFORMANCE_METRICS_URL", raising=False)


def test_log_stream_goes_to_the_receiver_and_is_deleted_before_the_scenario_ends(sclient, receivers):
    fake = StreamsRender()
    c = sclient(fake)
    workspace._log_stream(c, OWN)
    assert fake.writes(LOGS) == [("PUT", {"endpoint": LOG_ENDPOINT, "preview": "drop"}),
                                 ("PUT", {"preview": "send"}),
                                 ("DELETE", None)]
    assert LOGS not in fake.streams
    assert c.teardown == {}
    # read before, once set, after the update, and checked gone after the delete
    assert [m for m, p, _ in fake.calls if p == LOGS].count("GET") == 4


def test_metrics_stream_goes_to_the_receiver_and_is_deleted_before_the_scenario_ends(sclient, receivers):
    fake = StreamsRender()
    c = sclient(fake)
    workspace._metrics_stream(c, OWN)
    assert fake.writes(METRICS) == [("PUT", {"provider": "CUSTOM", "url": METRICS_URL, "token": "conformance"}),
                                    ("DELETE", None)]
    assert METRICS not in fake.streams
    assert c.teardown == {}


def test_no_log_token_is_sent_to_a_configured_receiver(sclient, receivers):
    fake = StreamsRender()
    workspace._log_stream(sclient(fake), OWN)
    assert all("token" not in (b or {}) for _, _, b in fake.calls)


def test_the_metrics_token_comes_from_the_environment(sclient, receivers, monkeypatch):
    monkeypatch.setenv("RENDER_CONFORMANCE_METRICS_TOKEN", "receiver-token")
    fake = StreamsRender()
    workspace._metrics_stream(sclient(fake), OWN)
    assert fake.writes(METRICS)[0][1]["token"] == "receiver-token"


def test_without_receivers_the_placeholders_are_sent_and_refused(sclient, no_receivers):
    fake = StreamsRender(reachable=())
    c = sclient(fake)
    workspace._log_stream(c, OWN)
    workspace._metrics_stream(c, OWN)
    assert fake.writes(LOGS) == [("PUT", {"endpoint": workspace.PLACEHOLDER_LOG_ENDPOINT, "token": "conformance",
                                          "preview": "drop"})]
    assert fake.writes(METRICS) == [("PUT", {"provider": "CUSTOM", "url": workspace.PLACEHOLDER_METRICS_URL,
                                             "token": "conformance"})]
    assert fake.streams == {}


def test_an_existing_stream_is_left_alone(sclient, receivers):
    fake = StreamsRender(existing={LOGS: {"endpoint": "theirs.example.net:443", "preview": "send"},
                                   METRICS: {"provider": "DATADOG", "url": "https://theirs.example.net"}})
    c = sclient(fake)
    workspace._log_stream(c, OWN)
    workspace._metrics_stream(c, OWN)
    assert fake.writes(LOGS) == [] and fake.writes(METRICS) == []


def test_a_failed_update_still_deletes_the_log_stream(sclient, receivers):
    fake = StreamsRender()
    orig = fake.handle

    def handle(req):
        if req.method == "PUT" and json.loads(req.content) == {"preview": "send"}:
            fake.calls.append(("PUT", LOGS, {"preview": "send"}))
            return httpx.Response(500, json={"message": "boom"})
        return orig(req)
    fake.handle = handle
    workspace._log_stream(sclient(fake), OWN)
    assert fake.writes(LOGS)[-1] == ("DELETE", None)
    assert LOGS not in fake.streams


@pytest.mark.parametrize("step,path", [("_log_stream", LOGS), ("_metrics_stream", METRICS)])
def test_a_failed_delete_fails_and_is_retried_at_teardown(sclient, receivers, step, path):
    fake = StreamsRender(fail_delete=True)
    c = sclient(fake)
    with pytest.raises(RuntimeError, match="couldn't delete"):
        getattr(workspace, step)(c, OWN)
    assert len(c.teardown["workspace"]) == 1
    fake.fail_delete = False
    c.teardown["workspace"][0]()
    assert path not in fake.streams


@pytest.mark.parametrize("step", ["_log_stream", "_metrics_stream"])
def test_a_stream_still_there_after_delete_fails(sclient, receivers, step):
    fake = StreamsRender(keep_after_delete=True)
    with pytest.raises(RuntimeError, match="still there"):
        getattr(workspace, step)(sclient(fake), OWN)

"""Offline tests for the streaming client calls: Client.stream_events (server-sent events) and
Client.subscribe (WebSocket), and the web service scenario's log stream step."""
from __future__ import annotations

import json

import httpx
import pytest
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosedOK, InvalidStatus
from websockets.frames import Close
from websockets.http11 import Response as WsResponse

from test_harness import OWN, PATCHED, FakeRender, client, no_sleep  # noqa: F401 - no_sleep is autouse

import lib
from scenarios import web_service

SID = "srv-" + "a" * 20


class FakeSocket:
    """Sends `messages`, then times out as a quiet stream does, or (close_ok) closes normally."""

    def __init__(self, messages, status=101, close_ok=False):
        self.messages = list(messages)
        self.response = WsResponse(status, "Switching Protocols", Headers())
        self.closed = False
        self.close_ok = close_ok

    def recv(self, timeout=None):
        if not self.messages:
            if self.close_ok:
                raise ConnectionClosedOK(Close(1000, ""), Close(1000, ""), True)
            raise TimeoutError
        return self.messages.pop(0)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.closed = True


def entry(message="hello", resource=SID, **extra):
    return json.dumps({"id": "log-1", "message": message, "timestamp": "2026-12-14T00:00:00Z",
                       "labels": [{"name": "resource", "value": resource}, {"name": "type", "value": "app"}]} | extra)


def ws_client(tmp_path, sock=None, refuse=None):
    c = client(tmp_path, FakeRender({}))
    calls = []

    def connect(url, **kw):
        calls.append((url, kw))
        if refuse:
            status, body = refuse
            raise InvalidStatus(WsResponse(status, "No", Headers({"Content-Type": "application/json"}),
                                           json.dumps(body).encode()))
        return sock
    c.ws_connect = connect
    return c, calls


def rows(c) -> list[dict]:
    c._exchanges.flush()
    return [json.loads(l) for l in (c.run_dir / "exchanges.jsonl").read_text().splitlines()]


# ------------------------------------------------------------------------------------- WebSocket

def test_subscribe_records_each_message_with_its_line_redacted(tmp_path):
    sock = FakeSocket([entry("secret=hunter2"), entry("two"), entry("three")])
    c, calls = ws_client(tmp_path, sock)
    status, got = c.subscribe("/logs/subscribe", {"ownerId": OWN, "resource": [SID]}, messages=2)
    assert status == 101 and [m["message"] for m in got] == ["<log line, not kept>"] * 2
    [(url, kw)] = calls
    assert url == f"wss://api.render.com/v1/logs/subscribe?ownerId={OWN}&resource={SID}"
    assert kw["additional_headers"]["Authorization"] == "Bearer k"
    recorded = rows(c)
    assert [(r["status"], r["bodyKind"], r["operationId"]) for r in recorded] == [(101, "json", "subscribe-logs")] * 2
    assert all(r["body"]["message"] == "<log line, not kept>" for r in recorded)
    assert "hunter2" not in (c.run_dir / "exchanges.jsonl").read_text()
    assert sock.closed


def test_subscribe_stops_when_the_stream_goes_quiet(tmp_path):
    c, _ = ws_client(tmp_path, FakeSocket([entry()]))
    assert c.subscribe("/logs/subscribe", {"ownerId": OWN}, messages=5)[1] != []
    assert len(rows(c)) == 1


def test_subscribe_records_a_non_json_message_as_text(tmp_path):
    c, _ = ws_client(tmp_path, FakeSocket(["not json"]))
    c.subscribe("/logs/subscribe", {"ownerId": OWN})
    [r] = rows(c)
    assert r["bodyKind"] == "text" and "not json" not in r["body"]
    errors = PATCHED.judge(r)
    assert errors and errors[0]["message"].startswith("non-JSON body")


def test_refused_handshake_is_recorded_as_a_response(tmp_path):
    c, _ = ws_client(tmp_path, refuse=(400, {"id": "x", "message": "too many resources"}))
    assert c.subscribe("/logs/subscribe", {"ownerId": OWN}) == (400, [])
    [r] = rows(c)
    assert (r["status"], r["bodyKind"], r["body"]["message"]) == (400, "json", "too many resources")
    assert PATCHED.judge(r) == []


def test_subscribe_must_use_a_path_under_the_api(tmp_path):
    c, calls = ws_client(tmp_path, FakeSocket([]))
    with pytest.raises(lib.GuardError):
        c.subscribe("wss://evil.example/logs", {})
    assert calls == []


def test_subscribe_returns_what_it_got_when_the_server_closes_normally(tmp_path):
    c, _ = ws_client(tmp_path, FakeSocket([entry(), entry()], close_ok=True))
    status, got = c.subscribe("/logs/subscribe", {"ownerId": OWN}, messages=5)
    assert (status, len(got), len(rows(c))) == (101, 2, 2)
    web_service._log_stream(*ws_client(tmp_path, FakeSocket([entry()], close_ok=True))[:1], SID)


def test_malformed_stream_frames_are_still_redacted(tmp_path):
    c, _ = ws_client(tmp_path, FakeSocket([json.dumps({"id": "log-2", "message": "secret=hunter2"}),
                                           json.dumps("secret=hunter3")]))
    c.subscribe("/logs/subscribe", {"ownerId": OWN})
    no_labels, bare = rows(c)
    assert no_labels["body"] == {"id": "log-2", "message": "<log line, not kept>"}
    assert bare["body"] == "<log line, not kept>"
    assert "hunter" not in (c.run_dir / "exchanges.jsonl").read_text()


@pytest.mark.parametrize("message", [None, 7, {"text": "x"}])
def test_a_non_string_message_is_kept_for_the_checker(tmp_path, message):
    c, _ = ws_client(tmp_path, FakeSocket([entry(message)]))
    c.subscribe("/logs/subscribe", {"ownerId": OWN})
    [r] = rows(c)
    assert type(r["body"]["message"]) is type(message) and r["body"]["message"] in (None, 7, {})
    assert PATCHED.judge(r) != []


@pytest.mark.parametrize("frame", [{"id": "log-2", "message": {"text": "secret=hunter2"}},
                                   {"id": "log-2", "message": ["secret=hunter2"]},
                                   ["secret=hunter2"]])
def test_structured_log_text_is_emptied(tmp_path, frame):
    c, _ = ws_client(tmp_path, FakeSocket([json.dumps(frame)]))
    c.subscribe("/logs/subscribe", {"ownerId": OWN})
    [r] = rows(c)
    assert "hunter2" not in (c.run_dir / "exchanges.jsonl").read_text()
    assert type(r["body"]) is type(frame)


def test_log_entries_are_judged_against_the_101_schema(tmp_path):
    c, _ = ws_client(tmp_path, FakeSocket([entry(), json.dumps({"id": "log-2", "message": "m"})]))
    c.subscribe("/logs/subscribe", {"ownerId": OWN})
    good, bad = rows(c)
    assert PATCHED.judge(good) == []
    assert any("required" in e["message"] for e in PATCHED.judge(bad))


# ----------------------------------------------------------------------- the web service step

def test_log_stream_step_passes_on_the_service_lines(tmp_path):
    c, calls = ws_client(tmp_path, FakeSocket([entry(), entry()]))
    web_service._log_stream(c, SID)
    assert f"resource={SID}" in calls[0][0]


def test_log_stream_with_no_lines_fails(tmp_path):
    c, _ = ws_client(tmp_path, FakeSocket([]))
    with pytest.raises(RuntimeError, match="no log lines"):
        web_service._log_stream(c, SID)


def test_log_stream_with_another_resource_lines_fails(tmp_path):
    c, _ = ws_client(tmp_path, FakeSocket([entry(), entry(resource="srv-" + "b" * 20)]))
    with pytest.raises(RuntimeError, match="not labelled"):
        web_service._log_stream(c, SID)


def test_log_stream_refused_fails(tmp_path):
    c, _ = ws_client(tmp_path, refuse=(403, {"id": "x", "message": "forbidden"}))
    with pytest.raises(RuntimeError, match="403"):
        web_service._log_stream(c, SID)


# --------------------------------------------------------------------------- server-sent events

def sse_client(tmp_path, chunks, close=True, status=200):
    def handle(req):
        def body():
            yield from (ch.encode() for ch in chunks)
            if not close:
                raise httpx.ReadTimeout("quiet")
        return httpx.Response(status, headers={"content-type": "text/event-stream"}, content=body())
    c = client(tmp_path, FakeRender({}))
    c._http = httpx.Client(base_url=lib.DEFAULT_BASE_URL, transport=httpx.MockTransport(handle))
    return c


def test_sse_frames_are_parsed(tmp_path):
    c = sse_client(tmp_path, [": comment\n\n", "event: task.completed\nid: 1\ndata: {\"a\":\n",
                              "data:  1}\n\n", "data: plain text\n\n", "event: last\ndata: {\"b\": 2}"])
    status, events, closed = c.stream_events("/task-runs/events", {"taskRunIds": ["trn-1"]})
    assert (status, closed) == (200, True)
    # The last frame has no blank line after it, so it's never dispatched.
    assert events == [{"event": "task.completed", "id": "1", "data": {"a": 1}},
                      {"event": None, "id": None, "data": "plain text"}]
    [r] = rows(c)
    assert (r["operationId"], r["bodyKind"], r["body"]) == ("streamTaskRunsEvents", "events", events)
    assert PATCHED.judge(r) == []


def test_sse_blocks_without_data_are_not_events(tmp_path):
    c = sse_client(tmp_path, ["retry: 3000\n\n", "event: ping\nid: 7\n\n", "data: {}\n\n", "retry: 1"])
    assert c.stream_events("/task-runs/events", {"taskRunIds": ["trn-1"]})[1] == [{"event": None, "id": None, "data": {}}]


def test_sse_keep_alives_do_not_hold_the_stream_open_past_the_timeout(tmp_path):
    def handle(req):
        def body():
            yield b"data: {}\n\n"
            while True:
                yield b": keep-alive\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body())
    c = client(tmp_path, FakeRender({}))
    c._http = httpx.Client(base_url=lib.DEFAULT_BASE_URL, transport=httpx.MockTransport(handle))
    status, events, closed = c.stream_events("/task-runs/events", {"taskRunIds": ["trn-1"]}, timeout=0.2)
    assert (status, events, closed) == (200, [{"event": None, "id": None, "data": {}}], False)
    assert len(rows(c)) == 1


def test_sse_text_without_line_breaks_does_not_hold_the_stream_open(tmp_path):
    def handle(req):
        def body():
            yield b"data: {}\n\n"
            while True:
                yield b"x"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body())
    c = client(tmp_path, FakeRender({}))
    c._http = httpx.Client(base_url=lib.DEFAULT_BASE_URL, transport=httpx.MockTransport(handle))
    status, events, closed = c.stream_events("/task-runs/events", {"taskRunIds": ["trn-1"]}, timeout=0.2)
    assert (status, events, closed) == (200, [{"event": None, "id": None, "data": {}}], False)
    assert len(rows(c)) == 1


@pytest.mark.parametrize("sep", ["\n", "\r\n", "\r"])
def test_sse_line_endings_split_across_chunks(tmp_path, sep):
    text = f"event: a{sep}data: {{\"x\": 1}}{sep}{sep}data: two{sep}{sep}"
    def handle(req):
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content=iter([text[i:i + 1].encode() for i in range(len(text))]))
    c = client(tmp_path, FakeRender({}))
    c._http = httpx.Client(base_url=lib.DEFAULT_BASE_URL, transport=httpx.MockTransport(handle))
    assert c.stream_events("/task-runs/events", {"taskRunIds": ["trn-1"]})[1:] == (
        [{"event": "a", "id": None, "data": {"x": 1}}, {"event": None, "id": None, "data": "two"}], True)


def test_sse_stream_that_goes_quiet_is_not_closed(tmp_path):
    c = sse_client(tmp_path, ["data: {}\n\n"], close=False)
    assert c.stream_events("/task-runs/events", {"taskRunIds": ["trn-1"]})[1:] == ([{"event": None, "id": None, "data": {}}], False)
    assert len(rows(c)) == 1


def test_sse_refused_stream_records_its_error_body(tmp_path):
    c = sse_client(tmp_path, ['{"id": "not_found", "message": "no such task run"}'], status=404)
    assert c.stream_events("/task-runs/events", {"taskRunIds": ["trn-1"]}) == (404, [], True)
    [r] = rows(c)
    assert (r["status"], r["bodyKind"], r["body"]) == (404, "json", {"id": "not_found", "message": "no such task run"})


def test_sse_error_body_that_keeps_coming_does_not_hold_the_stream_open(tmp_path):
    def handle(req):
        def body():
            while True:
                yield b"x"
        return httpx.Response(500, headers={"content-type": "application/json"}, content=body())
    c = client(tmp_path, FakeRender({}))
    c._http = httpx.Client(base_url=lib.DEFAULT_BASE_URL, transport=httpx.MockTransport(handle))
    assert c.stream_events("/task-runs/events", {"taskRunIds": ["trn-1"]}, timeout=0.2) == (500, [], True)
    [r] = rows(c)
    assert (r["status"], r["bodyKind"]) == (500, "text")


def test_sse_error_body_is_cut_off_at_the_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(lib, "SSE_ERROR_BODY_LIMIT", 10)
    c = sse_client(tmp_path, ['{"message": "', "y" * 50, '"}'], status=500)
    assert c.stream_events("/task-runs/events", {"taskRunIds": ["trn-1"]}) == (500, [], True)
    [r] = rows(c)
    assert r["body"] == "<10 bytes of text/event-stream, not kept>"


def test_sse_close_after_the_deadline_is_not_closed(tmp_path, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(lib.time, "monotonic", lambda: now[0])
    def handle(req):
        def body():
            yield b"data: {}\n\n"
            now[0] = 100.0  # the close arrives after the 60 s deadline, with no chunk in between
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body())
    c = client(tmp_path, FakeRender({}))
    c._http = httpx.Client(base_url=lib.DEFAULT_BASE_URL, transport=httpx.MockTransport(handle))
    assert c.stream_events("/task-runs/events", {"taskRunIds": ["trn-1"]})[1:] == (
        [{"event": None, "id": None, "data": {}}], False)

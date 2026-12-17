"""Offline tests for replay_server.py: a synthetic recording served on a free local port."""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import httpx
import pytest

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

import replay_server  # noqa: E402

SRV = "srv-aaaaaaaaaaaaaaaa"
DEP = "dep-bbbbbbbbbbbbbbbb"


def ex(method, template, path, status, body=None, kind="json", query=None, ctype="application/json; charset=utf-8",
       op=None):
    return {"at": "2026-12-16T00:00:00Z", "scenario": "s", "operationId": op, "method": method,
            "template": template, "path": path, "query": query, "requestBody": None, "status": status,
            "contentType": ctype, "bodyKind": kind, "body": body}


EXCHANGES = [
    ex("get", "/services", "/services", 200, [{"cursor": "c1", "service": {"id": SRV}}],
       query={"ownerId": ["tea-1", "tea-2"], "includePreviews": True, "limit": 20}, op="listServices"),
    ex("get", "/services/{serviceId}/deploys/{deployId}", f"/services/{SRV}/deploys/{DEP}", 200,
       {"id": DEP, "status": "build_in_progress"}, op="retrieveDeploy"),
    ex("get", "/services/{serviceId}/deploys/{deployId}", f"/services/{SRV}/deploys/{DEP}", 200,
       {"id": DEP, "status": "live"}, op="retrieveDeploy"),
    ex("delete", "/services/{serviceId}", f"/services/{SRV}", 204, None, kind="empty", ctype=None, op="deleteService"),
    ex("get", "/task-runs/events", "/task-runs/events", 200,
       [{"event": "status", "id": "1", "data": {"status": "running"}},
        {"event": "status", "id": "2", "data": "line one\nline two"}],
       kind="events", query={"taskRunIds": "trn-1,trn-2"}, ctype="text/event-stream", op="streamTaskRunEvents"),
    ex("get", "/logs/subscribe", "/logs/subscribe", 101, {"message": "<redacted>"}, op="subscribeLogs"),
    ex("get", "/logs/subscribe", "/logs/subscribe", 101, "<9 bytes, not JSON, not kept>", kind="text",
       op="subscribeLogs"),
    ex("get", "/blueprints/{blueprintId}", "/blueprints/exs-1", 502, "<12 bytes of text/html, not kept>",
       kind="text", ctype="text/html"),
    ex("post", "/services/{serviceId}/restart", f"/services/{SRV}/restart", 404, {"message": "not found"},
       op="restartService"),
    ex("get", "/services/{serviceId}/secret-files/{name}", f"/services/{SRV}/secret-files/a file.txt", 200,
       {"name": "a file.txt"}, query={"stepKey": None, "tags": ["x", None]}),
]


@pytest.fixture()
def base(tmp_path):
    (tmp_path / "exchanges.jsonl").write_text("".join(json.dumps(e) + "\n" for e in EXCHANGES))
    server = replay_server.serve(replay_server.Recording.load(tmp_path))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    yield f"http://{host}:{port}"
    server.shutdown()
    server.server_close()


def test_serves_a_recorded_json_body_with_its_status_and_content_type(base):
    r = httpx.post(f"{base}/v1/services/{SRV}/restart", json={"anything": "ignored"})
    assert r.status_code == 404
    assert r.headers["content-type"] == "application/json; charset=utf-8"
    assert r.json() == {"message": "not found"}


def test_the_v1_prefix_is_optional(base):
    assert httpx.post(f"{base}/services/{SRV}/restart").json() == {"message": "not found"}


def test_query_matches_regardless_of_order_repetition_style_and_bool_spelling(base):
    for q in ("ownerId=tea-1&ownerId=tea-2&includePreviews=true&limit=20",
              "limit=20&includePreviews=true&ownerId=tea-2,tea-1"):
        r = httpx.get(f"{base}/v1/services?{q}")
        assert r.status_code == 200, q
        assert r.json()[0]["service"]["id"] == SRV


def test_a_different_query_is_a_miss_and_is_listed(base):
    r = httpx.get(f"{base}/v1/services?ownerId=tea-1")
    assert r.status_code == 404
    assert r.headers["x-replay-miss"] == "1"
    assert "no recorded exchange for GET /services?ownerId=tea-1" in r.json()["message"]
    assert httpx.get(f"{base}/__replay/misses").json() == [
        {"method": "get", "path": "/services", "query": [["ownerId", "tea-1"]]}]


def test_repeated_requests_walk_the_recorded_sequence_then_repeat_the_last(base):
    url = f"{base}/v1/services/{SRV}/deploys/{DEP}"
    assert [httpx.get(url).json()["status"] for _ in range(3)] == ["build_in_progress", "live", "live"]


def test_a_pinned_exchange_is_served_when_the_request_is_its_own(base):
    url = f"{base}/v1/services/{SRV}/deploys/{DEP}"
    assert httpx.get(url, headers={"X-Replay-Exchange": "2"}).json()["status"] == "live"
    assert httpx.get(url, headers={"X-Replay-Exchange": "1"}).json()["status"] == "build_in_progress"


def test_a_pinned_exchange_for_another_request_is_a_miss(base):
    r = httpx.get(f"{base}/v1/services/{SRV}/deploys/{DEP}", headers={"X-Replay-Exchange": "0"})
    assert r.status_code == 404
    assert "as exchange 0" in r.json()["message"]
    assert httpx.get(f"{base}/v1/services", headers={"X-Replay-Exchange": "99"}).status_code == 404
    assert httpx.get(f"{base}/v1/services", headers={"X-Replay-Exchange": "x"}).status_code == 400


def test_an_empty_body_is_served_empty(base):
    r = httpx.delete(f"{base}/v1/services/{SRV}")
    assert r.status_code == 204
    assert r.content == b""
    assert "content-length" not in r.headers


def test_an_event_stream_is_rebuilt_so_a_reader_gets_the_recorded_events(base):
    r = httpx.get(f"{base}/v1/task-runs/events?taskRunIds=trn-1&taskRunIds=trn-2")
    assert r.status_code == 200
    assert r.headers["content-type"] == "text/event-stream"
    events, frame = [], {}
    for line in r.text.split("\n"):
        if line == "":
            if frame:
                events.append({"event": frame["event"][0], "id": frame["id"][0], "data": "\n".join(frame["data"])})
            frame = {}
        else:
            k, _, v = line.partition(": ")
            frame.setdefault(k, []).append(v)
    assert events == [{"event": "status", "id": "1", "data": '{"status": "running"}'},
                      {"event": "status", "id": "2", "data": "line one\nline two"}]


def test_websocket_messages_are_not_served_even_as_text(base):
    for pinned in (None, "5", "6"):
        headers = {"X-Replay-Exchange": pinned} if pinned else {}
        assert httpx.get(f"{base}/v1/logs/subscribe", headers=headers).status_code == 404
    assert len(httpx.get(f"{base}/__replay/misses").json()) == 3


def test_an_event_stream_with_no_recorded_type_is_served_as_text_event_stream():
    e = ex("get", "/task-runs/events", "/task-runs/events", 200, [], kind="events", ctype=None)
    assert replay_server.response_for(e)[1] == "text/event-stream"
    e["contentType"] = "application/json"  # a stray type can't relabel an event stream
    assert replay_server.response_for(e)[1] == "text/event-stream"


def test_a_null_query_value_matches_the_empty_value_httpx_sent(base):
    url = f"{base}/v1/services/{SRV}/secret-files/a file.txt"
    assert httpx.get(url, params={"stepKey": None, "tags": ["x", None]}).json() == {"name": "a file.txt"}
    assert httpx.get(url, params={"tags": ["x", None]}).status_code == 404  # leaving it out isn't the same


def test_a_percent_escaped_path_matches_the_unescaped_recorded_one(base):
    url = f"{base}/v1/services/{SRV}/secret-files/a%20file.txt?stepKey=&tags=x&tags="
    assert httpx.get(url).status_code == 200
    assert httpx.get(url, headers={"X-Replay-Exchange": "9"}).status_code == 200


def test_a_chunked_request_body_leaves_the_connection_usable(base):
    with httpx.Client(base_url=f"{base}/v1") as c:
        r = c.post(f"/services/{SRV}/restart", content=iter([b'{"a":', b' 1}']))  # chunked, no length
        assert r.status_code == 404 and r.json() == {"message": "not found"}
        assert c.delete(f"/services/{SRV}").status_code == 204  # same connection, still in sync


def test_a_json_looking_string_stays_a_string_in_an_event_stream():
    text = replay_server.sse_text([{"event": None, "id": None, "data": d}
                                   for d in ("123", "true", "null", '{"a": 1}', "plain", "two\nlines", "", "cr\rhere")])
    datas = [line[len("data: "):] for line in text.split("\n") if line.startswith("data: ")]
    assert datas == ['"123"', '"true"', '"null"', '"{\\"a\\": 1}"', "plain", "two", "lines", "", '"cr\\rhere"']


def test_the_index_lists_every_exchange_with_path_params_and_replayability(base):
    index = httpx.get(f"{base}/__replay/exchanges").json()
    assert len(index) == len(EXCHANGES)
    assert [e["index"] for e in index] == list(range(len(EXCHANGES)))
    assert index[1]["pathParams"] == {"serviceId": SRV, "deployId": DEP}
    assert index[1]["operationId"] == "retrieveDeploy"
    assert {e["path"]: e["replayable"] for e in index if not e["replayable"]} == {
        "/logs/subscribe": False, "/blueprints/exs-1": False}
    assert httpx.get(f"{base}/__replay/health").json() == {"ok": True, "exchanges": len(EXCHANGES)}


def test_a_text_placeholder_is_served_as_recorded(base):
    r = httpx.get(f"{base}/v1/blueprints/exs-1")
    assert r.status_code == 502
    assert r.headers["content-type"] == "text/html"


def test_path_params_need_the_whole_path_to_match():
    assert replay_server.path_params("/services/{serviceId}", "/services/srv-1/deploys") == {}
    assert replay_server.path_params("/a.b/{x}", "/aXb/1") == {}
    assert replay_server.path_params(None, "/x") == {}


# ----------------------------------------------------------- round trip through lib.Client
# The server reads what lib.Client writes. Recording through the real client, then replaying, keeps
# the two from drifting apart: a change to the recording format fails here, not in a client's CI.

LIVE = {
    ("GET", "/v1/services"): (200, "application/json; charset=utf-8",
                              json.dumps([{"cursor": "c1", "service": {"id": SRV, "suspended": "not_suspended"}}]).encode()),
    ("GET", f"/v1/services/{SRV}"): (200, "application/json", json.dumps({"id": SRV, "name": "web"}).encode()),
    ("DELETE", f"/v1/services/{SRV}"): (204, None, b""),
    ("POST", f"/v1/services/{SRV}/restart"): (404, "application/json", b'{"message":"not found"}'),
    ("GET", "/v1/task-runs/events"): (200, "text/event-stream; charset=utf-8",
                                      b'event: status\nid: 1\ndata: {"status":"running"}\n\n'
                                      b"event: status\nid: 2\ndata: line one\ndata: line two\n\n"
                                      b'event: status\nid: 3\ndata: "123"\n\n'
                                      b'event: status\nid: 4\ndata: "first\\rsecond"\n\n'),
}


def fake_render(req: httpx.Request) -> httpx.Response:
    status, ctype, body = LIVE[(req.method, req.url.path)]
    return httpx.Response(status, content=body, headers={"content-type": ctype} if ctype else {})


def test_a_run_recorded_by_lib_client_replays_as_render_sent_it(tmp_path):
    import lib

    c = lib.Client(api_key="k", owner="tea-conformanceowner01", run_dir=tmp_path,
                   spec=lib.Spec(lib.ROOT / "openapi.json"), ledger=lib.Ledger(tmp_path / "ledger.jsonl"))
    c._http = httpx.Client(base_url=lib.DEFAULT_BASE_URL, transport=httpx.MockTransport(fake_render))
    c.writes_allowed = True
    c.ledger.add(SRV, "service", f"/services/{SRV}")
    query = {"ownerId": ["tea-conformanceowner01"], "includePreviews": True, "limit": 20}
    c.request("get", "/services", params=query)
    c.request("get", f"/services/{SRV}")
    c.request("post", f"/services/{SRV}/restart")
    c.request("delete", f"/services/{SRV}")
    status, events, _ = c.stream_events("/task-runs/events", params={"taskRunIds": ["trn-1"]}, timeout=5)
    assert status == 200 and len(events) == 4 and events[2]["data"] == "123"
    assert events[3]["data"] == "first\rsecond"
    c._exchanges.close()

    server = replay_server.serve(replay_server.Recording.load(tmp_path))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address[:2]
    try:
        replay = httpx.Client(base_url=f"http://{host}:{port}/v1")
        live = httpx.Client(base_url=lib.DEFAULT_BASE_URL, transport=httpx.MockTransport(fake_render))
        for method, path, params in (("GET", "/services", query), ("GET", f"/services/{SRV}", None),
                                     ("POST", f"/services/{SRV}/restart", None),
                                     ("DELETE", f"/services/{SRV}", None)):
            want, got = live.request(method, path, params=params), replay.request(method, path, params=params)
            assert got.status_code == want.status_code, path
            assert got.headers.get("content-type") == want.headers.get("content-type"), path
            assert (got.json() if want.content else got.content) == (want.json() if want.content else b""), path

        # The replayed stream, read by the same client code, gives the same events.
        (tmp_path / "again").mkdir()
        c2 = lib.Client(api_key="k", owner="tea-conformanceowner01", run_dir=tmp_path / "again",
                        spec=lib.Spec(lib.ROOT / "openapi.json"), ledger=lib.Ledger(tmp_path / "l2.jsonl"),
                        base_url=f"http://{host}:{port}/v1")
        status2, events2, closed = c2.stream_events("/task-runs/events", params={"taskRunIds": ["trn-1"]}, timeout=5)
        assert (status2, events2, closed) == (200, events, True)
        sse = replay.get("/task-runs/events", params={"taskRunIds": ["trn-1"]})
        assert sse.headers["content-type"] == "text/event-stream; charset=utf-8"
        assert httpx.get(f"http://{host}:{port}/__replay/misses").json() == []
    finally:
        server.shutdown()
        server.server_close()

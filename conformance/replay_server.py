#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Serve a recorded run over HTTP as if it were Render's API, so any generated client can be pointed
at real responses.

    uv run conformance/replay_server.py [conformance/out/<run-id>] [--host 127.0.0.1] [--port 8787]

With no run it serves the latest recording, as check.py does. Point a client's base URL at
`http://<host>:<port>/v1` (or at `http://<host>:<port>`: the `/v1` prefix is optional). Each client
then decodes exactly what Render sent, in every language, with no per-language fixtures.

How a request finds its answer:

1. If it carries `X-Replay-Exchange: <n>`, the server answers with exchange n (its position in the
   `/__replay/exchanges` index), provided the request's method, path and query are that exchange's.
   A driver that walks the index uses this to decode every recorded response, not just the first per
   route.
2. Otherwise it matches on method, path and query. The query is compared as a multiset of
   (name, value) pairs, so parameter order doesn't matter, and `a=1,2` equals `a=1&a=2`. Booleans
   recorded as Python values match `true` and `false`, and None matches an empty value (`a=`), as
   httpx sends it. The path is compared unescaped, as it was recorded. When several exchanges match (a resource
   polled while it changed state), they're served in recorded order, and the last one repeats.
3. A request that matches nothing gets a `404` with a `message` saying so, and is listed at
   `/__replay/misses`.

The request body isn't compared: a recording redacts secrets, so a client's real body would never
match.

What can't be replayed:

- A body recorded as `text` is kept only as a placeholder (`<N bytes of …, not kept>`). It's served
  as recorded, with `"replayable": false` in the index, so a driver can skip it.
- WebSocket messages (status `101`) aren't served at all, and are marked the same way.
- An event stream (`bodyKind: "events"`) is rebuilt from the parsed events and served with its
  recorded content type, parameters included (plain `text/event-stream` if none was recorded).
  Comments and `retry:` lines weren't recorded, so they aren't sent.

Control routes, all `GET`:

- `/__replay/exchanges`: the index. One entry per exchange: `index`, `operationId`, `method`,
  `template`, `path`, `pathParams` (taken from the path by the template), `query`, `status`,
  `bodyKind` and `replayable`. A driver walks it to call each operation through its generated client.
- `/__replay/misses`: every request that matched nothing, as `{method, path, query}`.
- `/__replay/health`: `{"ok": true, "exchanges": N}`.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import threading
from collections import Counter, defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from runs import has_exchanges, latest_recording  # noqa: E402

CONTROL = "/__replay"
EXCHANGE_HEADER = "X-Replay-Exchange"


def _query_value(v: Any) -> list[str]:
    """One recorded query value as the strings a client would send. httpx sends a list as repeated
    parameters, a bool as `true` or `false` and None as an empty value (`a=`); a comma-separated value
    is split so `a=1,2` (OpenAPI's `explode: false`) matches `a=1&a=2`."""
    if isinstance(v, (list, tuple)):
        return [s for item in v for s in _query_value(item)]
    if isinstance(v, bool):
        return ["true" if v else "false"]
    if v is None:
        return [""]
    return str(v).split(",")


def query_key(pairs: list[tuple[str, Any]]) -> tuple[tuple[str, str], ...]:
    """A query as a sorted multiset of (name, value) pairs."""
    return tuple(sorted((k, s) for k, v in pairs for s in _query_value(v)))


def recorded_query_key(query: dict | None) -> tuple[tuple[str, str], ...]:
    return query_key(list((query or {}).items()))


def path_params(template: str | None, path: str) -> dict[str, str]:
    """{"serviceId": "srv-…"} for template `/services/{serviceId}` and path `/services/srv-…`."""
    if not template:
        return {}
    names = re.findall(r"\{([^}]+)\}", template)
    pattern = "^" + re.sub(r"\\\{[^}]+\\\}", "([^/]+)", re.escape(template)) + "$"
    m = re.match(pattern, path)
    return dict(zip(names, m.groups())) if m else {}


def _parses_as_json(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def sse_text(events: list[dict]) -> str:
    """Rebuild an event stream from events recorded as {event, id, data}. `data` was parsed when it
    was JSON, so it's written back as JSON. A string that would itself parse as JSON (`"123"`,
    `"true"`) came from a JSON string literal, so it's written as one, or a reader would get a number
    back. So is one holding a carriage return, which a reader would take as a line break. Any other string went out raw: a multi-line one as one `data:` line per line, which a
    reader joins back with newlines."""
    out = []
    for ev in events:
        if ev.get("event") is not None:
            out.append(f"event: {ev['event']}")
        if ev.get("id") is not None:
            out.append(f"id: {ev['id']}")
        data = ev.get("data")
        text = data if isinstance(data, str) and "\r" not in data and not _parses_as_json(data) else json.dumps(data)
        out.extend(f"data: {line}" for line in text.split("\n"))
        out.append("")
    return "\n".join(out) + ("\n" if out else "")


class Recording:
    """The exchanges of one run, and which one answers each request."""

    def __init__(self, exchanges: list[dict]):
        self.exchanges = exchanges
        self._by_key: dict[tuple, list[int]] = defaultdict(list)
        for i, ex in enumerate(exchanges):
            # Text bodies are served as recorded placeholders; WebSocket messages (101) never are.
            if ex.get("status") != 101 and (self.replayable(ex) or ex.get("bodyKind") == "text"):
                self._by_key[self._key(ex["method"], ex["path"], recorded_query_key(ex.get("query")))].append(i)
        self._served: Counter = Counter()
        self.misses: list[dict] = []
        self._lock = threading.Lock()

    @classmethod
    def load(cls, run: Path) -> "Recording":
        lines = (run / "exchanges.jsonl").read_text().splitlines()
        return cls([json.loads(line) for line in lines if line.strip()])

    @staticmethod
    def _key(method: str, path: str, query: tuple) -> tuple:
        return method.lower(), path, query

    @staticmethod
    def replayable(ex: dict) -> bool:
        return ex.get("status") != 101 and ex.get("bodyKind") in ("json", "empty", "events")

    def index(self) -> list[dict]:
        return [{
            "index": i, "operationId": ex.get("operationId"), "method": ex["method"],
            "template": ex.get("template"), "path": ex["path"],
            "pathParams": path_params(ex.get("template"), ex["path"]), "query": ex.get("query"),
            "status": ex["status"], "bodyKind": ex.get("bodyKind"), "replayable": self.replayable(ex),
        } for i, ex in enumerate(self.exchanges)]

    def find(self, method: str, path: str, query: tuple, pinned: int | None = None) -> dict | None:
        """The exchange that answers this request, or None. A pinned exchange must be this request's."""
        key = self._key(method, path, query)
        if pinned is not None:
            if not 0 <= pinned < len(self.exchanges):
                return None
            ex = self.exchanges[pinned]
            if ex.get("status") == 101 or self._key(ex["method"], ex["path"], recorded_query_key(ex.get("query"))) != key:
                return None
            return ex
        candidates = self._by_key.get(key)
        if not candidates:
            return None
        with self._lock:
            n = self._served[key]
            self._served[key] += 1
        return self.exchanges[candidates[min(n, len(candidates) - 1)]]

    def miss(self, method: str, path: str, query: list[tuple[str, str]]) -> None:
        with self._lock:
            self.misses.append({"method": method.lower(), "path": path, "query": query})


def response_for(ex: dict) -> tuple[int, str | None, bytes]:
    """(status, content type, body) for a recorded exchange."""
    kind, body, ctype = ex.get("bodyKind"), ex.get("body"), ex.get("contentType")
    if kind == "empty":
        return ex["status"], ctype, b""
    if kind == "events":
        # Keep the recorded type and its parameters (charset=utf-8); the body is always an event stream.
        sse = ctype if (ctype or "").split(";")[0].strip().lower() == "text/event-stream" else "text/event-stream"
        return ex["status"], sse, sse_text(body or []).encode()
    if kind == "json":
        return ex["status"], ctype or "application/json", json.dumps(body).encode()
    return ex["status"], ctype or "text/plain", str(body).encode()


def make_handler(recording: Recording) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # quiet by default; misses are in /__replay/misses
            pass

        def _send(self, status: int, ctype: str | None, body: bytes, extra: dict | None = None) -> None:
            self.send_response(status)
            if ctype:
                self.send_header("Content-Type", ctype)
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            if status != 204 and not 100 <= status < 200:  # RFC 9110 8.6: they carry no length
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _drain_body(self) -> None:
            if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
                while True:
                    size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                    if size == 0:
                        while self.rfile.readline() not in (b"\r\n", b"\n", b""):  # trailers
                            pass
                        return
                    self.rfile.read(size + 2)  # the chunk and its CRLF
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)

        def _json(self, status: int, body: Any, extra: dict | None = None) -> None:
            self._send(status, "application/json", json.dumps(body).encode(), extra)

        def _handle(self) -> None:
            self._drain_body()  # not compared; read so the connection can be reused
            url = urlsplit(self.path)
            path = unquote(url.path)  # lib.Client records the path as the caller wrote it, unescaped
            if path.startswith(CONTROL):
                route = path[len(CONTROL):]
                if self.command == "GET" and route == "/exchanges":
                    return self._json(200, recording.index())
                if self.command == "GET" and route == "/misses":
                    return self._json(200, recording.misses)
                if self.command == "GET" and route == "/health":
                    return self._json(200, {"ok": True, "exchanges": len(recording.exchanges)})
                return self._json(404, {"message": f"replay: no control route {self.command} {path}"})
            if path == "/v1" or path.startswith("/v1/"):
                path = path[3:] or "/"
            pairs = parse_qsl(url.query, keep_blank_values=True)
            pinned_raw = self.headers.get(EXCHANGE_HEADER)
            pinned = None
            if pinned_raw is not None:
                try:
                    pinned = int(pinned_raw)
                except ValueError:
                    return self._json(400, {"message": f"replay: {EXCHANGE_HEADER} must be an integer"})
            ex = recording.find(self.command, path, query_key(pairs), pinned)
            if ex is None:
                recording.miss(self.command, path, pairs)
                where = f" as exchange {pinned}" if pinned is not None else ""
                return self._json(404, {"message": f"replay: no recorded exchange for "
                                                   f"{self.command} {path}{'?' + url.query if url.query else ''}{where}"},
                                  {"X-Replay-Miss": "1"})
            status, ctype, body = response_for(ex)
            self._send(status, ctype, body)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = _handle

    return Handler


def serve(recording: Recording, host: str = "127.0.0.1", port: int = 0) -> ThreadingHTTPServer:
    """A server for the recording, bound but not yet serving. `port=0` picks a free port; read it
    back from `server.server_address`. Call `serve_forever()`, or run it on a thread."""
    server = ThreadingHTTPServer((host, port), make_handler(recording))
    server.daemon_threads = True
    return server


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("run", nargs="?", help="a recording folder (default: the latest)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8787, help="0 picks a free port")
    args = ap.parse_args()
    run = Path(args.run) if args.run else latest_recording()
    if not has_exchanges(run):
        sys.exit(f"{run}: no recorded exchanges to serve")
    recording = Recording.load(run)
    server = serve(recording, args.host, args.port)
    host, port = server.server_address[:2]
    skipped = sum(not Recording.replayable(ex) for ex in recording.exchanges)
    print(f"Serving {len(recording.exchanges)} exchanges from {run} at http://{host}:{port}/v1 "
          f"({skipped} not replayable). Ctrl-C stops.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

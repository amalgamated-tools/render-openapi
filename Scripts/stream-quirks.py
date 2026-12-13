#!/usr/bin/env python3
"""Make the log and metrics stream responses decode what Render sends.

Measured 2026-12 against the test workspace:
- `GET /logs/streams/resource` answers `null`, not `[]`, when no resource has an override (and when
  a `setting` filter matches nothing). The spec says it's an array, so the generated decoder threw
  on every workspace without overrides. Marking the response `nullable` lets it decode as nil.
- The provider a metrics stream sends to, and a log stream's `send`/`drop` setting, are closed enums.
  The generated decoder rejects a value it doesn't know, so one provider Render adds later would
  fail the metrics stream screen. Responses get plain strings; the app maps them itself. Request
  bodies keep their enums, since the app only sends values it knows.

- `GET /logs/values` answers `null`, not `[]`, when the window has no values for the label. Measured
  2026-12-13 by the conformance harness (`label=instance` on a web service). Same fix: the
  response, `components/responses/LogsValues200Response`, is marked `nullable`.

Not changed here, because the spec already allows it: a workspace with no log or metrics stream
answers `404` to `GET /logs/streams/owner/{ownerId}` and `GET /metrics-stream/{ownerId}`.

Runs after flatten-path-refs.py in patch.sh. Idempotent.
"""
import json
import sys

NOTE = "Free text: see Scripts/stream-quirks.py."


def response_schema(spec, path, method):
    try:
        return spec["paths"][path][method]["responses"]["200"]["content"]["application/json"]["schema"]
    except KeyError:
        print(f"  warn: {method.upper()} {path} 200 not found, spec may have changed", file=sys.stderr)
        return None


def free_text(schema, prop, where):
    props = (schema or {}).get("properties", {})
    if prop not in props:
        print(f"  warn: {where}.{prop} not found, spec may have changed", file=sys.stderr)
        return
    props[prop] = {"type": "string", "description": NOTE}


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "openapi/render.json"
    with open(path) as f:
        spec = json.load(f)

    listed = response_schema(spec, "/logs/streams/resource", "get")
    if listed is not None:
        listed["nullable"] = True
        free_text(listed.get("items"), "setting", "resource log stream list item")

    values = (spec.get("components", {}).get("responses", {}).get("LogsValues200Response", {})
              .get("content", {}).get("application/json", {}).get("schema"))
    if values is None:
        print("  warn: LogsValues200Response schema not found, spec may have changed", file=sys.stderr)
    else:
        values["nullable"] = True

    for method in ("get", "put"):
        free_text(response_schema(spec, "/logs/streams/owner/{ownerId}", method), "preview", "owner log stream")
        free_text(response_schema(spec, "/logs/streams/resource/{resourceId}", method), "setting", "resource log stream")
        free_text(response_schema(spec, "/metrics-stream/{ownerId}", method), "provider", "metrics stream")

    with open(path, "w") as f:
        json.dump(spec, f, indent=2)
        f.write("\n")


if __name__ == "__main__":
    main()

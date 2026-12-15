#!/usr/bin/env python3
"""Make build source runtimes and regions, and build statuses and runtimes, plain strings in responses.

All are closed enums in the spec. The generated decoder rejects an enum value it doesn't know, and a
list is decoded whole, so one build source on a runtime or region Render adds later, or one build in a
new status, would fail the whole list. As with registry-ip-quirks.py, this is ahead of a failure, not
after one: the test workspace has no build sources, and the API key can't create one, so no populated
response has been seen live.

The build source schemas are inline in each path rather than named, so this walks every response
under `/build-sources` and loosens any `runtime`, `region` or `status` property that is an enum.
Request bodies keep their enums, since the app only sends values it knows.

It also drops `queuedServices` from `required` in the `POST /build-sources/{id}/builds` response.
The spec published on 2026-12-14 added it as required, but the API didn't send it on 2026-12-15, so
the decode of a successful build trigger would fail. A missing list and an empty one mean the same
here: no service is waiting in its queue.

Runs after flatten-path-refs.py in patch.sh. Idempotent.
"""
import json
import sys

NOTE = "Free text: see Scripts/build-source-quirks.py."
LOOSENED = {"runtime", "region", "status"}
NOT_YET_SENT = {"queuedServices"}


def loosen(schema, count):
    if isinstance(schema, dict):
        props = schema.get("properties")
        if isinstance(props, dict):
            for name, prop in props.items():
                if name in LOOSENED and isinstance(prop, dict) and "enum" in prop:
                    props[name] = {"type": "string", "description": NOTE}
                    count[0] += 1
        for key, value in schema.items():
            loosen(value, count)
    elif isinstance(schema, list):
        for item in schema:
            loosen(item, count)


def drop_required(schema, count):
    """Drop NOT_YET_SENT from every `required` list under `schema`."""
    if isinstance(schema, dict):
        required = schema.get("required")
        if isinstance(required, list) and NOT_YET_SENT & set(required):
            schema["required"] = [r for r in required if r not in NOT_YET_SENT]
            count[0] += 1
        for value in schema.values():
            drop_required(value, count)
    elif isinstance(schema, list):
        for item in schema:
            drop_required(item, count)


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "openapi/render.json"
    with open(path) as f:
        spec = json.load(f)

    count = [0]
    for route, operations in spec.get("paths", {}).items():
        if not route.startswith("/build-sources"):
            continue
        for operation in operations.values():
            if isinstance(operation, dict):
                loosen(operation.get("responses", {}), count)
    if count[0] == 0:
        print("  note: no build source enums left to loosen (already done, or the spec changed)", file=sys.stderr)

    count = [0]
    trigger = spec.get("paths", {}).get("/build-sources/{buildSourceId}/builds", {}).get("post", {})
    drop_required(trigger.get("responses", {}).get("201", {}), count)
    if count[0] == 0:
        print("  note: queuedServices isn't required in the build trigger response (already done, or the spec changed)", file=sys.stderr)

    with open(path, "w") as f:
        json.dump(spec, f, indent=2)
        f.write("\n")


if __name__ == "__main__":
    main()

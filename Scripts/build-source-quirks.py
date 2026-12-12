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

Runs after flatten-path-refs.py in patch.sh. Idempotent.
"""
import json
import sys

NOTE = "Free text: see Scripts/build-source-quirks.py."
LOOSENED = {"runtime", "region", "status"}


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

    with open(path, "w") as f:
        json.dump(spec, f, indent=2)
        f.write("\n")


if __name__ == "__main__":
    main()

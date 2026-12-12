#!/usr/bin/env python3
"""Make sandbox, execution, snapshot and build statuses and kinds plain strings in responses.

All of them are closed enums in the spec. The generated decoder rejects an enum value it doesn't
know, and a list is decoded whole, so one sandbox in a status Render adds later would fail the
whole sandbox list, and the same goes for executions, snapshots and builds. Sandboxes are a new
API, and `suspend` and stopping an execution were both added after the spec's first sandbox
release, so new values are likely. As with registry-ip-quirks.py, this is ahead of a failure.

The app maps the raw strings to its own types and shows a value it doesn't know as Render sent it.
Plans already decode any string: the spec's `anyOf` falls back to free text.

Covers, in GET /sandboxes, GET /sandboxes/{sandboxId}, the executions list and detail, and the
snapshot and build lists and details:
- a sandbox's `status`, and its network policy's `type`, `default` and `rules[].protocol`
- an execution's `type` and `operation`
- a snapshot's `kind` and `status`
- a build's `status`

The create request bodies keep their enums, since the app doesn't create any of these.

Runs after flatten-path-refs.py in patch.sh. Idempotent.
"""
import json
import sys

NOTE = "Free text: see Scripts/sandbox-quirks.py."


def free_text(schema, where):
    if schema is None:
        print(f"  warn: {where} not found, spec may have changed", file=sys.stderr)
        return
    schema.pop("enum", None)
    schema["type"] = "string"
    described = schema.get("description", "")
    if NOTE not in described:
        schema["description"] = f"{described} {NOTE}".strip()


def prop(schema, *names):
    """Follows property names, stepping into `allOf` members and array items as needed."""
    for name in names:
        if schema is None:
            return None
        if name == "[]":
            schema = schema.get("items")
            continue
        found = schema.get("properties", {}).get(name)
        if found is None:
            for member in schema.get("allOf", []):
                found = member.get("properties", {}).get(name)
                if found is not None:
                    break
        schema = found
    return schema


def response(spec, path):
    return (
        spec.get("paths", {}).get(path, {}).get("get", {})
        .get("responses", {}).get("200", {}).get("content", {}).get("application/json", {}).get("schema")
    )


SANDBOX_FIELDS = [
    ("status",),
    ("networkPolicy", "type"),
    ("networkPolicy", "default"),
    ("networkPolicy", "rules", "[]", "protocol"),
]
EXECUTION_FIELDS = [("type",), ("operation",)]
SNAPSHOT_FIELDS = [("kind",), ("status",)]
BUILD_FIELDS = [("status",)]


def apply(schema, fields, where):
    for names in fields:
        free_text(prop(schema, *names), f"{where}.{'.'.join(names)}")


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "openapi/render.json"
    with open(path) as f:
        spec = json.load(f)

    schemas = spec.get("components", {}).get("schemas", {})
    apply(prop(schemas.get("sandboxWithCursor"), "sandbox"), SANDBOX_FIELDS, "sandboxWithCursor.sandbox")
    apply(prop(schemas.get("executionWithCursor"), "execution"), EXECUTION_FIELDS, "executionWithCursor.execution")
    apply(prop(schemas.get("sandboxSnapshotWithCursor"), "snapshot"), SNAPSHOT_FIELDS, "sandboxSnapshotWithCursor.snapshot")
    apply(prop(schemas.get("sandboxBuildWithCursor"), "build"), BUILD_FIELDS, "sandboxBuildWithCursor.build")

    apply(response(spec, "/sandboxes/{sandboxId}"), SANDBOX_FIELDS, "GET /sandboxes/{sandboxId}")
    apply(response(spec, "/sandboxes/{sandboxId}/execs/{execId}"), EXECUTION_FIELDS, "GET /sandboxes/{sandboxId}/execs/{execId}")
    apply(response(spec, "/sandbox-groups/{sandboxGroupId}/snapshots/{snapshotId}"), SNAPSHOT_FIELDS,
          "GET /sandbox-groups/{sandboxGroupId}/snapshots/{snapshotId}")
    apply(response(spec, "/sandbox-groups/{sandboxGroupId}/builds/{buildId}"), BUILD_FIELDS,
          "GET /sandbox-groups/{sandboxGroupId}/builds/{buildId}")

    with open(path, "w") as f:
        json.dump(spec, f, indent=2)
        f.write("\n")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Declare the JSON bodies of two responses the spec describes without one.

Both were recorded by the conformance harness on 2026-12-17:
- `GET /metrics-stream/{ownerId}` answers `404` with the usual error body, `{"message": "not found"}`,
  when no stream is set up. It gets the shared 404 response's content.
- `POST /postgres/{postgresId}/credentials` answers `201` with `{}`. The spec says so, but only in the
  description. It gets a free-form object.

A generated client doesn't decode a body the spec leaves out: the caller never sees the error's
message, and the conformance Go driver, which checks that every JSON body reached a typed field, fails.

A response that already declares content is left alone, so this stops doing anything once Render
documents the bodies. Runs after flatten-path-refs.py in patch.sh. Idempotent.
"""
import json
import sys

ERROR = {"$ref": "#/components/schemas/error"}
BODIES = [
    ("get", "/metrics-stream/{ownerId}", "404", ERROR),
    ("post", "/postgres/{postgresId}/credentials", "201", {"type": "object"}),
]


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "openapi/render.json"
    with open(path) as f:
        spec = json.load(f)

    for method, template, status, schema in BODIES:
        response = spec["paths"].get(template, {}).get(method, {}).get("responses", {}).get(status)
        if response is None:
            print(f"  warn: {method.upper()} {template} {status} not found, spec may have changed", file=sys.stderr)
        elif "$ref" not in response and not response.get("content"):
            response["content"] = {"application/json": {"schema": dict(schema)}}

    with open(path, "w") as f:
        json.dump(spec, f, indent=2)
        f.write("\n")


if __name__ == "__main__":
    main()

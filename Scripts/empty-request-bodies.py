#!/usr/bin/env python3
"""Drop request bodies that declare no media type.

`POST /services/{serviceId}/cache/purge` declares an optional request body with an empty `content`
map, which says there may be a body but not what it is. The endpoint takes no body: the conformance
harness calls it without one (conformance/scenarios/web_service.py) and Render answers 200.
openapi-generator, used for the Ruby and Kotlin clients, rejects the whole spec over it
("requestBody.content with no media type is unsupported"). Dropping it describes the endpoint as it
works.

Applies to every operation, so an endpoint Render adds later with the same shape is covered too.
Only that exact shape is dropped: an optional body whose `content` is an empty map. A required body
with no media type, or one with missing or malformed `content`, is left alone so the generators fail
on it and someone looks at it, rather than every SDK silently losing a body the endpoint may need.
Runs after flatten-path-refs.py in patch.sh. Idempotent.
"""
import json
import sys

METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "openapi/render.json"
    with open(path) as f:
        spec = json.load(f)

    for route, item in spec.get("paths", {}).items():
        for method, op in item.items():
            if method not in METHODS or not isinstance(op, dict):
                continue
            body = op.get("requestBody")
            if (
                isinstance(body, dict)
                and "$ref" not in body
                and body.get("required", False) is False
                and body.get("content") == {}
            ):
                del op["requestBody"]
                print(f"  dropped the empty request body of {method.upper()} {route}")

    with open(path, "w") as f:
        json.dump(spec, f, indent=2)
        f.write("\n")


if __name__ == "__main__":
    main()

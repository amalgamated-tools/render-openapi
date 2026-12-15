#!/usr/bin/env python3
"""Derive openapi-rust.json, a copy of openapi.json that progenitor (Rust) can generate a client from.

Usage: Scripts/rust-spec.py <openapi.json> <openapi-rust.json>

openapi.json stays the shared input for every SDK. These edits live in a separate file because they
would change other generators' output: render-swift exposes the sandbox `plan` as an `anyOf` with
`value1`/`value2` accessors, and render-ios reads those.

Each step was found by generating with progenitor 0.17 from the 2026.12.12 release:

1. Operations progenitor can't express are dropped, found by shape rather than by path:
   - a `multipart/form-data` request body (POST /blueprints/validate)
   - a `text/event-stream` response (GET /task-runs/events)
   - a `101` WebSocket upgrade (GET /logs/subscribe)
   A Rust client hand-writes these, as render-swift does.
2. Open enums, `anyOf: [{enum}, {type: string}]`, become `oneOf`. progenitor rejects the `anyOf`
   form; as a `oneOf` it emits an untagged enum with a `String` fallback, so a value Render adds
   later still decodes. A known value matches both members, so this isn't valid `oneOf` in the
   strict JSON Schema sense; progenitor tries the members in order, which is what's wanted.
3. progenitor allows one success type per operation. A body-less 2xx next to a 2xx with a body is
   dropped (POST /services/{serviceId}/deploys answers 202 "Queued" with no body when a deploy is
   already queued); the client sees it as an unexpected response and handles it by hand.
4. progenitor also allows one error type per operation. Where some error responses have a body and
   others don't (the metrics-stream 404), the body-less ones get the shared `error` schema. An
   error whose schema is a union with the shared `error` as one member (the 409 from
   PUT /sandboxes/{sandboxId}/ports/{port}, added 2026-12-14, which also has a `port_limit_exceeded`
   body with `limit` and `usage`) becomes just `error`. The Rust client then decodes the `message`
   and `code`; the union's extra fields are only in the raw body.

Deterministic, and running it on its own output changes nothing.
"""
import copy
import json
import sys

METHODS = ("get", "put", "post", "delete", "patch", "head", "options", "trace")


def operations(spec):
    for path, item in spec["paths"].items():
        for method in METHODS:
            if method in item:
                yield path, method, item[method]


def unsupported(op):
    body = op.get("requestBody", {}).get("content", {})
    if "multipart/form-data" in body:
        return "multipart/form-data request body"
    responses = op.get("responses", {})
    if "101" in responses:
        return "WebSocket upgrade"
    for response in responses.values():
        if "text/event-stream" in response.get("content", {}):
            return "text/event-stream response"
    return None


def drop_unsupported(spec):
    for path, method, op in list(operations(spec)):
        reason = unsupported(op)
        if reason:
            del spec["paths"][path][method]
            print(f"  dropped {method.upper()} {path}: {reason}")
            if not any(m in spec["paths"][path] for m in METHODS):
                del spec["paths"][path]


def is_open_enum(schema):
    members = schema.get("anyOf")
    return (
        isinstance(members, list)
        and len(members) == 2
        and all(isinstance(m, dict) and m.get("type") == "string" for m in members)
        and any("enum" in m for m in members)
        and any("enum" not in m for m in members)
    )


def open_enums_to_oneof(node, count=None):
    count = count if count is not None else [0]
    if isinstance(node, dict):
        if is_open_enum(node):
            # The enum member goes first: progenitor's untagged enum tries members in order, and
            # a plain string first would swallow every known value.
            node["oneOf"] = sorted(node.pop("anyOf"), key=lambda member: "enum" not in member)
            count[0] += 1
        for value in node.values():
            open_enums_to_oneof(value, count)
    elif isinstance(node, list):
        for value in node:
            open_enums_to_oneof(value, count)
    return count[0]


def has_body(response):
    return "$ref" in response or bool(response.get("content"))


def one_success_type(spec):
    for path, method, op in operations(spec):
        responses = op.get("responses", {})
        success = {code: r for code, r in responses.items() if code.startswith("2")}
        if any(has_body(r) for r in success.values()):
            for code, response in success.items():
                if not has_body(response):
                    del responses[code]
                    print(f"  dropped body-less {code} from {method.upper()} {path}")


ERROR_REF = "#/components/schemas/error"


def is_error_union(schema):
    """Whether `schema` is an anyOf/oneOf with the shared error schema as one of its members."""
    return any(
        isinstance(schema.get(key), list)
        and any(member.get("$ref") == ERROR_REF for member in schema[key])
        for key in ("anyOf", "oneOf")
    )


def one_error_type(spec):
    for path, method, op in operations(spec):
        responses = op.get("responses", {})
        errors = {c: r for c, r in responses.items() if c[0] in "45" or c == "default"}
        for code, response in errors.items():
            for media in response.get("content", {}).values():
                if is_error_union(media.get("schema", {})):
                    media["schema"] = {"$ref": ERROR_REF}
                    print(f"  gave {method.upper()} {path} {code} the error schema in place of a union")
        if any(has_body(r) for r in errors.values()):
            for code, response in errors.items():
                if not has_body(response):
                    response["content"] = {
                        "application/json": {"schema": {"$ref": ERROR_REF}}
                    }
                    print(f"  gave {method.upper()} {path} {code} the error schema")


def main():
    if len(sys.argv) != 3:
        sys.exit("usage: rust-spec.py <openapi.json> <openapi-rust.json>")
    source, target = sys.argv[1:]
    with open(source) as f:
        spec = json.load(f)
    spec = copy.deepcopy(spec)

    if "error" not in spec.get("components", {}).get("schemas", {}):
        sys.exit("!!! components.schemas.error is gone; rust-spec.py needs a new shared error schema")

    drop_unsupported(spec)
    print(f"  open enums rewritten as oneOf: {open_enums_to_oneof(spec)}")
    one_success_type(spec)
    one_error_type(spec)

    with open(target, "w") as f:
        json.dump(spec, f, indent=2, ensure_ascii=False)
        f.write("\n")


if __name__ == "__main__":
    main()

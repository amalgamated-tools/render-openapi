#!/usr/bin/env python3
"""Derive openapi-ruby.json, a copy of openapi.json that openapi-generator's Ruby client decodes.

Usage: Scripts/ruby-spec.py <openapi.json> <openapi-ruby.json>

openapi.json stays the shared input for every SDK. This edit lives in a separate file because it
drops type information other generators use.

Found by generating with openapi-generator 7.28.0 from the 2026.12.15.2 release and decoding every
2xx response recorded by the conformance harness (5,561 responses over 216 operations):

1. A `oneOf` of a free-form array and a free-form object loses its `oneOf`, leaving a value of any
   type. These are the task and flow run `input` fields (POST /task-runs, GET /task-runs/{id},
   POST /flow-runs, GET /flow-runs/{id}), which hold positional or named arguments. Inside a
   `oneOf`, the Ruby client only accepts a Hash for a free-form item, so `"input": [7]` matched
   neither member. The client then set `input` to nil and rejected the response, because `input`
   is required. As a plain free-form value, it is returned as parsed.

Deterministic, and running it on its own output changes nothing.
"""
import json
import sys

FREE_FORM_KEYS = {"type", "items", "additionalProperties", "description"}


def is_free_form_array_or_object(members):
    if not isinstance(members, list) or len(members) != 2 or not all(isinstance(m, dict) for m in members):
        return False
    if sorted(str(m.get("type")) for m in members) != ["array", "object"]:
        return False
    for m in members:
        if set(m) - FREE_FORM_KEYS:
            return False
        if m["type"] == "array" and m.get("items", {}) != {}:
            return False
        if m["type"] == "object" and (m.get("properties") or m.get("additionalProperties", {}) not in ({}, True)):
            return False
    return True


def drop_free_form_unions(node, path, dropped):
    if isinstance(node, dict):
        if is_free_form_array_or_object(node.get("oneOf")):
            del node["oneOf"]
            dropped.append(path)
        for key, value in node.items():
            drop_free_form_unions(value, f"{path}/{key}", dropped)
    elif isinstance(node, list):
        for i, value in enumerate(node):
            drop_free_form_unions(value, f"{path}/{i}", dropped)


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__.split("\n\n")[1])
    with open(sys.argv[1]) as f:
        spec = json.load(f)
    dropped = []
    drop_free_form_unions(spec, "#", dropped)
    for path in dropped:
        print(f"free-form oneOf dropped: {path}")
    with open(sys.argv[2], "w") as f:
        json.dump(spec, f, indent=2, ensure_ascii=False)
        f.write("\n")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Tests for Scripts/kotlin-spec.py on small specs, for the rules openapi.json doesn't exercise today.

Each case runs the script on a spec with one schema, `U`, and checks either what `U` became or that
the script stopped with an error that names `U`. Needs only Python. Scripts/check.sh runs it.
"""
import json
import os
import subprocess
import sys
import tempfile

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kotlin-spec.py")
U = "#/components/schemas/U"


def obj(props, required=None):
    schema = {"type": "object", "properties": props}
    if required:
        schema["required"] = required
    return schema


def union(a, b, keyword="oneOf"):
    """A union of two objects that both require `p`, declared as `a` in one and `b` in the other."""
    return {keyword: [obj({"p": a}, ["p"]), obj({"p": b}, ["p"])]}


# Literal values shaped like schemas the edits rewrite: an open enum and a union of objects.
OPEN_ENUM = {"anyOf": [{"type": "string", "enum": ["a"]}, {"type": "string"}]}
UNION_OF_OBJECTS = {"oneOf": [obj({"a": {"type": "string"}}), obj({"b": {"type": "string"}})]}


SCHEMAS = {
    "Base": obj({"id": {"type": "string"}}, ["id"]),
    "Composed": {"allOf": [{"$ref": "#/components/schemas/Base"}, obj({"x": {"type": "string"}})]},
    "Deep": {"allOf": [{"$ref": "#/components/schemas/Composed"}]},
    "Str": {"allOf": [{"type": "string"}, {"maxLength": 20}]},
    "Inner": {"oneOf": [obj({"a": {"type": "string"}}), obj({"c": {"type": "string"}})],
              "discriminator": {"propertyName": "a"}},
}


def run(u, paths=None):
    """The script's output for `U` (or the whole spec, given `paths`), or the error it stopped with."""
    doc = {"openapi": "3.0.2", "paths": paths or {}, "components": {"schemas": {**SCHEMAS, "U": u}}}
    with tempfile.TemporaryDirectory() as d:
        src, dst = os.path.join(d, "in.json"), os.path.join(d, "out.json")
        with open(src, "w") as f:
            json.dump(doc, f)
        p = subprocess.run([sys.executable, SCRIPT, src, dst], capture_output=True, text=True)
        if p.returncode:
            return None, p.stderr.strip()
        with open(dst) as f:
            out = json.load(f)
        return (out if paths else out["components"]["schemas"]["U"]), None


def stops(*words):
    def check(out, err):
        return out is None and U in err and "can't merge" in err and all(w in err for w in words)
    return check


def merged_p(**expected):
    """`U` became one object whose `p` is exactly `expected`."""
    def check(out, err):
        return (out is not None and not {"oneOf", "anyOf"} & set(out)
                and {k: v for k, v in out["properties"]["p"].items() if k != "description"} == expected)
    return check


def left_alone(out, err):
    return out is not None and ("oneOf" in out or "anyOf" in out)


CASES = [
    # Edit 3: merging a union of objects.
    ("requires only what every member requires",
     {"oneOf": [obj({"a": {"type": "string"}}, ["a"]), obj({"b": {"type": "string"}})]},
     lambda out, err: out is not None and set(out["properties"]) == {"a", "b"} and "required" not in out),
    ("string enums merge to the union of their values",
     union({"type": "string", "enum": ["a"]}, {"type": "string", "enum": ["b"]}),
     merged_p(type="string", enum=["a", "b"])),
    ("a string enum and a plain string merge to a plain string",
     union({"type": "string", "enum": ["a"]}, {"type": "string"}), merged_p(type="string")),
    ("a nullable string makes the merged string nullable",
     union({"type": "string", "nullable": True, "enum": ["a"]}, {"type": "string", "enum": ["b"]}),
     merged_p(type="string", enum=["a", "b"], nullable=True)),
    ("a format every member shares is kept",
     union({"type": "string", "format": "date-time", "enum": ["a"]}, {"type": "string", "format": "date-time"}),
     merged_p(type="string", format="date-time")),
    ("different formats stop the script",
     union({"type": "string", "format": "date-time", "enum": ["a"]}, {"type": "string", "format": "date"}),
     stops("string")),
    ("a format only one member has stops the script",
     union({"type": "string", "format": "uri", "enum": ["a"]}, {"type": "string"}), stops("string")),
    ("integers that differ in more than nullable stop the script",
     union({"type": "integer", "nullable": True}, {"type": "integer", "minimum": 0, "nullable": False}),
     stops()),
    ("integers that differ only in nullable merge",
     union({"type": "integer", "minimum": 0, "nullable": True}, {"type": "integer", "minimum": 0}),
     merged_p(type="integer", minimum=0, nullable=True)),
    ("arrays that differ only in nullable merge",
     union({"type": "array", "items": {"type": "string"}}, {"type": "array", "items": {"type": "string"}, "nullable": True}),
     merged_p(type="array", items={"type": "string"}, nullable=True)),
    ("an integer and a boolean stop the script",
     union({"type": "integer"}, {"type": "boolean"}), stops()),
    ("a nullable object makes the merged object nullable",
     union({"type": "object", "nullable": True, "properties": {"a": {"type": "string"}}}, obj({"b": {"type": "string"}})),
     lambda out, err: (out is not None and out["properties"]["p"].get("nullable") is True
                       and set(out["properties"]["p"]["properties"]) == {"a", "b"})),
    ("a nullable member makes a merged union nullable",
     {"anyOf": [{**obj({"a": {"type": "string"}}), "nullable": True}, obj({"b": {"type": "string"}})]},
     lambda out, err: out is not None and out.get("nullable") is True and set(out["properties"]) == {"a", "b"}),
    ("a nullable inner union makes the merged union nullable",
     {"oneOf": [{"nullable": True, "oneOf": [obj({"a": {"type": "string"}}), obj({"c": {"type": "string"}})]},
                obj({"b": {"type": "string"}})]},
     lambda out, err: out is not None and out.get("nullable") is True and set(out["properties"]) == {"a", "b", "c"}),
    ("a union of non-nullable members stays non-nullable",
     {"oneOf": [obj({"a": {"type": "string"}}), obj({"b": {"type": "string"}})]},
     lambda out, err: out is not None and "nullable" not in out),
    ("a member with another constraint stops the script",
     {"oneOf": [{**obj({"a": {"type": "string"}}), "minProperties": 1}, obj({"b": {"type": "string"}})]},
     stops("minProperties")),
    ("a member with a discriminator stops the script",
     {"oneOf": [{**obj({"a": {"type": "string"}}), "discriminator": {"propertyName": "a"}}, obj({"b": {"type": "string"}})]},
     stops("discriminator")),
    ("a member's annotations and x- extensions don't stop the script",
     {"oneOf": [{**obj({"a": {"type": "string"}}), "description": "A.", "title": "A", "x-go-type": "A"},
                obj({"b": {"type": "string"}})]},
     lambda out, err: out is not None and set(out["properties"]) == {"a", "b"}),
    ("a nested union with another constraint stops the script",
     {"oneOf": [{"minProperties": 1, "oneOf": [obj({"a": {"type": "string"}}), obj({"c": {"type": "string"}})]},
                obj({"b": {"type": "string"}})]}, stops("nested union", "minProperties")),
    ("a nested union with a discriminator, through a $ref, stops the script",
     {"oneOf": [{"$ref": "#/components/schemas/Inner"}, obj({"b": {"type": "string"}})]},
     stops("discriminator")),
    ("properties named like annotations are compared, not ignored",
     union(obj({"description": {"type": "string"}}), obj({"description": {"type": "integer"}})), stops()),
    ("a union with properties beside it stops the script",
     {**union({"type": "string"}, {"type": "string"}), "properties": {"id": {"type": "string"}}}, stops("properties")),
    ("a member with additionalProperties stops the script",
     {"oneOf": [{**obj({"a": {"type": "string"}}), "additionalProperties": {"type": "integer"}}, obj({"b": {"type": "string"}})]},
     stops("additionalProperties")),

    # Edit 3: unions with a member built from allOf.
    ("an allOf member stops a union of objects",
     {"oneOf": [{"allOf": [{"$ref": "#/components/schemas/Base"}]}, obj({"y": {"type": "string"}})]}, stops("allOf")),
    ("an allOf member with type object stops it",
     {"anyOf": [{"type": "object", "allOf": [{"$ref": "#/components/schemas/Base"}]}, obj({"y": {"type": "string"}})]},
     stops("allOf")),
    ("an allOf member through a $ref stops it",
     {"oneOf": [{"$ref": "#/components/schemas/Composed"}, obj({"y": {"type": "string"}})]}, stops("allOf")),
    ("an allOf of an allOf through a $ref stops it",
     {"oneOf": [{"$ref": "#/components/schemas/Deep"}, obj({"y": {"type": "string"}})]}, stops("allOf")),
    ("an allOf member of a nested union stops it",
     {"oneOf": [{"oneOf": [{"$ref": "#/components/schemas/Composed"}, obj({"z": {"type": "string"}})]},
                obj({"y": {"type": "string"}})]}, stops("allOf")),
    ("an allOf object property beside a plain object stops it",
     union({"allOf": [{"$ref": "#/components/schemas/Base"}]}, obj({"y": {"type": "string"}})), stops()),
    ("an allOf that builds a string, beside an object, is left alone",
     {"oneOf": [obj({}), {"allOf": [{"type": "string"}, {"maxLength": 20}]}]}, left_alone),
    ("the same through a $ref is left alone",
     {"oneOf": [obj({}), {"$ref": "#/components/schemas/Str"}]}, left_alone),
    ("an allOf object beside a string is left alone",
     {"oneOf": [{"$ref": "#/components/schemas/Composed"}, {"type": "string"}]}, left_alone),

    # Edit 2: an open enum becomes a plain string that lists the known values.
    ("an open enum becomes a string, described with its values",
     obj({"p": {"description": "The plan. See `Plan` for known values.",
                "anyOf": [{"type": "string", "enum": ["a", "b"], "x-enum-varnames": ["A", "B"],
                           "description": "A plan. Plan a is deprecated."}, {"type": "string"}]}}),
     lambda out, err: out is not None and out["properties"]["p"]
     == {"type": "string", "description": "The plan. Known values: `a`, `b`. A plan. Plan a is deprecated."}),
    ("an enum description of one sentence is kept beside the field's",
     obj({"p": {"description": "The plan.",
                "anyOf": [{"type": "string", "enum": ["a"], "description": "Plan a is deprecated."}, {"type": "string"}]}}),
     lambda out, err: out is not None and out["properties"]["p"]["description"]
     == "The plan. Known values: `a`. Plan a is deprecated."),
    ("an open enum without its own description uses the enum's",
     obj({"p": {"anyOf": [{"type": "string", "enum": ["a"], "description": "A plan."}, {"type": "string"}]}}),
     lambda out, err: out is not None and out["properties"]["p"]
     == {"type": "string", "description": "Known values: `a`. A plan."}),
    ("a closed enum is left alone",
     obj({"p": {"type": "string", "enum": ["a", "b"]}}),
     lambda out, err: out is not None and out["properties"]["p"] == {"type": "string", "enum": ["a", "b"]}),

    # Edit 4: defaults move into descriptions, but only in schemas.
    ("a schema default moves into the description",
     obj({"p": {"type": "boolean", "default": True}}),
     lambda out, err: out is not None and "default" not in out["properties"]["p"]
     and "true" in out["properties"]["p"].get("description", "").lower()),
    ("a union with both oneOf and anyOf stops the script",
     {**union({"type": "string"}, {"type": "string"}),
      "anyOf": [obj({"a": {"type": "string"}}), obj({"b": {"type": "string"}})]},
     stops("oneOf and anyOf")),
    ("a schema with both oneOf and anyOf stops the script even when anyOf is an open enum",
     {"anyOf": [{"type": "string", "enum": ["a"]}, {"type": "string"}],
      "oneOf": [obj({"a": {"type": "string"}}), obj({"b": {"type": "string"}})]},
     stops("oneOf and anyOf")),
    ("an object default with oneOf and anyOf keys is moved, not checked as a schema",
     {**obj({"p": {"type": "string"}}), "default": {"oneOf": "first", "anyOf": "second"}},
     lambda out, err: out is not None and "default" not in out and "first" in out.get("description", "")),
    ("a property named default declared with both oneOf and anyOf stops the script",
     obj({"default": {**UNION_OF_OBJECTS, "anyOf": [obj({"c": {"type": "string"}})]}}),
     stops("oneOf and anyOf")),
    ("a security requirement naming schemes oneOf and anyOf is kept, not checked as a schema",
     obj({"p": {"type": "string"}}),
     lambda out, err: out is not None
     and out["paths"]["/x"]["get"]["security"] == [{"oneOf": [], "anyOf": []}],
     {"/x": {"get": {"security": [{"oneOf": [], "anyOf": []}], "responses": {"200": {"description": "ok"}}}}}),
    ("a property named security declared with both oneOf and anyOf stops the script",
     obj({"security": {**UNION_OF_OBJECTS, "anyOf": [obj({"c": {"type": "string"}})]}}),
     stops("oneOf and anyOf")),
    ("a property named links or servers is still edited",
     obj({"links": OPEN_ENUM, "servers": union({"type": "string"}, {"type": "string"}, "anyOf")}),
     lambda out, err: out is not None and out["properties"]["links"].get("type") == "string"
     and "anyOf" not in out["properties"]["links"] and "anyOf" not in out["properties"]["servers"]),
    ("a property declared as a union with another constraint stops the script",
     union({"oneOf": [obj({"a": {"type": "string"}}), obj({"b": {"type": "string"}})], "minProperties": 1},
           obj({"c": {"type": "string"}})), stops("nested union", "minProperties")),
    ("a property declared as a $ref to a union with a discriminator stops the script",
     union({"$ref": "#/components/schemas/Inner"}, obj({"c": {"type": "string"}})),
     stops("discriminator")),
    ("a property declared as a nullable union merges to a nullable object",
     union({"nullable": True, "oneOf": [obj({"a": {"type": "string"}}), obj({"b": {"type": "string"}})]},
           obj({"c": {"type": "string"}})),
     lambda out, err: out is not None and out["properties"]["p"].get("nullable") is True),
    ("server variable defaults and link values (even ones shaped like a union) are kept, and the operation's schema defaults move",
     obj({}),
     lambda out, err: out is not None
     and out["paths"]["/x"]["get"]["servers"][0]["variables"]["region"].get("default") == "us"
     and out["paths"]["/x"]["servers"][0]["variables"]["region"].get("default") == "us"
     and out["paths"]["/x"]["get"]["responses"]["200"]["links"]["L"]["server"]["variables"]["region"]
     .get("default") == "us"
     and out["paths"]["/x"]["get"]["responses"]["200"]["links"]["L"]["requestBody"] == {"default": "starter"}
     and out["paths"]["/x"]["get"]["responses"]["200"]["links"]["L"]["parameters"]
     == {"default": "$request.path.id", "plan": OPEN_ENUM, "kind": UNION_OF_OBJECTS}
     and "default" not in out["paths"]["/x"]["get"]["parameters"][0]["schema"],
     {"/x": {"servers": [{"url": "https://{region}.example.com", "variables": {"region": {"default": "us"}}}],
             "get": {"servers": [{"url": "https://{region}.example.com", "variables": {"region": {"default": "us"}}}],
                     "parameters": [{"name": "n", "in": "query", "schema": {"type": "integer", "default": 1}}],
                     "responses": {"default": {"description": "Error"},
                                   "200": {"description": "OK", "links": {"L": {
                                       "operationId": "x", "requestBody": {"default": "starter"},
                                       "parameters": {"default": "$request.path.id",
                                                      "plan": OPEN_ENUM, "kind": UNION_OF_OBJECTS},
                                       "server": {
                                           "url": "https://{region}.example.com",
                                           "variables": {"region": {"default": "us"}}}}}}}}}}),
    ("a property named default is kept",
     obj({"default": {"type": "string"}}), lambda out, err: out is not None and "default" in out["properties"]),
    ("an example with a default key is left alone",
     {**obj({"p": {"type": "string"}}), "example": {"default": "starter"}},
     lambda out, err: out is not None and out.get("example") == {"default": "starter"}),
    ("an x- extension with a default key is left alone",
     {**obj({"p": {"type": "string"}}), "x-thing": {"default": 1}},
     lambda out, err: out is not None and out.get("x-thing") == {"default": 1}),
]


def main():
    failed = 0
    for name, u, check, *paths in CASES:
        out, err = run(u, *paths)
        if not check(out, err):
            failed += 1
            print(f"FAIL {name}\n     got {json.dumps(out) if out is not None else err}", file=sys.stderr)
    if failed:
        sys.exit(f"{failed} of {len(CASES)} kotlin-spec.py cases failed")
    print(f"Scripts/kotlin-spec.py passes its {len(CASES)} test cases.")


if __name__ == "__main__":
    main()

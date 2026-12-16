#!/usr/bin/env python3
"""Derive openapi-kotlin.json, a copy of openapi.json for openapi-generator's Kotlin client.

Usage: Scripts/kotlin-spec.py <openapi.json> <openapi-kotlin.json>

Generate with openapi-generator's `kotlin` generator, its default Moshi serializer, and
`enumUnknownDefaultCase=true`; Scripts/kotlin-check.sh shows the exact command. openapi.json stays
the shared input for every SDK. These edits live in a separate file because they drop type
information other generators use.

Found by generating with openapi-generator 7.28.0 and decoding every 2xx response recorded by the
conformance harness (5,561 responses over 216 operations). From openapi.json, 15 operations failed.

1. A `oneOf` of a free-form array and a free-form object loses its `oneOf`, the same edit as
   Scripts/ruby-spec.py (the task and flow run `input` fields). Moshi expected an object, so
   `"input": [7]` failed to decode.

2. An open enum, an `anyOf` of a string enum and a plain string, becomes a plain string, and its
   description lists the known values. The generator makes an empty class of the `anyOf`, which
   can't hold the string Render sends (sandbox `plan`). A Kotlin enum would lose a value Render adds
   later, and callers couldn't send one, so the field keeps whatever string Render sends.
   `enumUnknownDefaultCase=true` is still needed for closed enums: a value Render adds to one later
   decodes to `unknown_default_open_api` instead of failing.

3. A `oneOf` or `anyOf` whose members are all objects becomes one object. The generator already
   merges such a union into one class, but makes a field required when any member requires it.
   A static site's `serviceDetails` has no `env`, so every service list failed to decode, and
   creating a web service required a cron job's `schedule`. The merged object has every member's
   properties and requires only those every member requires. So a union that needs exactly one
   of two fields, like an env var's `value` or `generateValue`, becomes an object where both are
   optional, and the client doesn't stop a request with neither or both. Where members declare a
   property differently, the declarations are merged the same way: objects as above, string enums
   to the union of their values, and strings to a plain string if any member has no enum. Other
   declarations are merged only if they differ in nothing but `nullable`. The merged declaration
   is `nullable` if any member's is, and keeps a string's `format` and other constraints when
   every member has the same ones. Any other disagreement stops the script, so a new one is
   noticed rather than guessed at. So does an object built with `allOf`, and a union with
   `properties` or other constraints beside it, and a member with any keyword besides `type`,
   `properties`, `required`, `nullable` and annotations, such as `additionalProperties` or
   `minProperties`: merging those would drop a field, a map's value type or a constraint.
   openapi.json has none of these today. Scripts/kotlin-spec-test.py tests these rules on small specs.

4. Every schema `default` moves into the description, unless that already mentions a default. The generator makes a default the Kotlin
   parameter's default value, and Moshi sends it, so leaving a field out sends the default instead
   of nothing. `PATCH /services/{serviceId}` would then reset `pullRequestPreviewsEnabled` and
   `maxShutdownDelaySeconds` on every update, and a merged union would send one service type's
   default to another (the web service's `region` to a static site). Render applies its own
   defaults to fields left out, so nothing is lost. This runs first, so edit 3 sees no defaults.

Every edit looks only at schemas: example payloads (`example`, `examples`), enum values and `x-`
extensions are data, so the edits leave them alone, even where they hold a `default` key (the
sandbox `networkPolicy` example does). So are servers and links, which hold only literal values.

Deterministic, and running it on its own output changes nothing.
"""
import copy
import importlib.util
import json
import os
import re
import sys

# Edit 1 is ruby-spec.py's; load it from there so the two can't drift.
_spec = importlib.util.spec_from_file_location(
    "ruby_spec", os.path.join(os.path.dirname(os.path.abspath(__file__)), "ruby-spec.py"))
ruby_spec = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ruby_spec)

# Keys that say nothing about a value's shape, ignored when comparing two declarations.
ANNOTATIONS = {"description", "default", "example", "examples", "title"}

# Keys whose value maps names to schemas or other objects, so a key in it is a name, not a keyword.
NAME_MAPS = {"properties", "patternProperties", "schemas", "responses", "parameters", "headers",
             "examples", "content", "paths", "callbacks", "links", "requestBodies", "securitySchemes"}

# Keys whose value is data, not a schema: example payloads, enum values, schema defaults and
# extensions. A property or response called `default` is in a name map, so it's still visited.
DATA = {"example", "examples", "enum", "const", "default"}

# Keys whose value holds only literal values, never schemas: a server's variables (whose `default`
# is required), a link's `parameters`, `requestBody` and `server`, and a security requirement's
# scheme names and scopes.
LITERAL = {"servers", "links", "security"}

# A string's keys that merge_declarations merges itself, or that say nothing about its values.
STRING_MERGED = {"type", "enum", "nullable"} | ANNOTATIONS

# Keywords beside a union that merging it into one object would lose.
UNION_SIBLINGS = {"properties", "required", "additionalProperties", "patternProperties", "allOf", "not"}


def children(node, names):
    """(key, value, value is a name map) for each entry of a dict to descend into. Every pass walks
    the spec with this, so they all skip the same things. In a name map (`names`) every entry is
    visited, so a property called `example` or `links` is still a schema; elsewhere data, servers
    and links are skipped."""
    if names:
        return [(k, v, False) for k, v in node.items()]
    return [(k, v, k in NAME_MAPS) for k, v in node.items()
            if k not in DATA and k not in LITERAL and not k.startswith("x-")]


def check_unions(node, path, names=False):
    """Stop on a schema with both `oneOf` and `anyOf`: the union merge reads only one of them. This
    runs before any edit, so an earlier edit can't remove one of the two first."""
    if isinstance(node, dict):
        if not names and "oneOf" in node and "anyOf" in node:
            raise SystemExit(f"{path}: a schema has both oneOf and anyOf, which kotlin-spec.py can't merge")
        for key, value, is_map in children(node, names):
            check_unions(value, f"{path}/{key}", is_map)
    elif isinstance(node, list):
        for i, value in enumerate(node):
            check_unions(value, f"{path}/{i}")


class Spec:
    def __init__(self, doc):
        self.doc = doc

    def resolve(self, node):
        seen = set()
        while isinstance(node, dict) and "$ref" in node:
            ref = node["$ref"]
            if ref in seen or not ref.startswith("#/"):
                raise SystemExit(f"can't resolve {ref}")
            seen.add(ref)
            target = self.doc
            for part in ref[2:].split("/"):
                target = target[part.replace("~1", "/").replace("~0", "~")]
            node = target
        return node

    def builds_object(self, schema, seen=()):
        """Whether a schema, or a part of an `allOf` in it, is an object."""
        schema = self.resolve(schema)
        if not isinstance(schema, dict) or id(schema) in seen:
            return False
        if schema.get("type") == "object" or "properties" in schema:
            return True
        return any(self.builds_object(part, seen + (id(schema),)) for part in schema.get("allOf", []))

    def object_members(self, node, where):
        """The object schemas a union is made of, with nested unions flattened, or None if it isn't
        a union of objects. Stops on a union of objects that one of them builds with `allOf`."""
        members = node.get("oneOf") or node.get("anyOf")
        if not isinstance(members, list) or not members:
            return None
        out = []
        composed = False
        sibling = UNION_SIBLINGS & set(node)
        for member in members:
            schema = self.resolve(member)
            if not isinstance(schema, dict):
                return None
            nested = self.flattened(schema, where)
            if nested is not None:
                out.extend(nested)
            elif "allOf" in schema and self.builds_object(schema):
                composed = True
            elif schema.get("type") == "object" or "properties" in schema:
                if {"oneOf", "anyOf"} & set(schema):
                    return None
                out.append(schema)
            else:
                return None
        if composed:
            raise SystemExit(f"{where}: a union of objects has a member built with allOf, which "
                             "kotlin-spec.py can't merge")
        if sibling:
            raise SystemExit(f"{where}: a union of objects also has {sorted(sibling)}, which "
                             "kotlin-spec.py can't merge")
        return out


    def flattened(self, node, where):
        """object_members for a union that's replaced by its members, such as one nested in
        another union or a property's declaration. Flattening keeps only the members, so this stops
        on anything else the union has, and a nullable union makes each member nullable."""
        members = self.object_members(node, where)
        if members is None:
            return None
        keyword = "oneOf" if node.get("oneOf") else "anyOf"
        allowed = {keyword, "type", "nullable", "deprecated", "externalDocs"} | ANNOTATIONS
        extra = {k for k in node if k not in allowed and not k.startswith("x-")}
        if extra:
            raise SystemExit(f"{where}: a nested union has {sorted(extra)}, which kotlin-spec.py can't merge")
        return [{**m, "nullable": True} for m in members] if node.get("nullable") else members


def shape(schema, names=False):
    """A schema without its annotations, for comparing two declarations. The keys of a name map
    are names, so a property called `description` is kept."""
    if isinstance(schema, dict):
        if names:
            return {k: shape(v) for k, v in schema.items()}
        return {k: shape(v, k in NAME_MAPS) for k, v in schema.items() if k not in ANNOTATIONS}
    if isinstance(schema, list):
        return [shape(v) for v in schema]
    return schema


# The keys a union member may have. merge_objects keeps `properties`, `required` and `nullable`.
MEMBER_KEYS = {"type", "properties", "required", "nullable", "deprecated", "externalDocs"} | ANNOTATIONS


def merge_objects(spec, members, where):
    for member in members:
        extra = {k for k in member if k not in MEMBER_KEYS and not k.startswith("x-")}
        if extra:
            raise SystemExit(f"{where}: a member has {sorted(extra)}, which kotlin-spec.py can't merge")
    names = []
    candidates = {}
    for member in members:
        for name, prop in member.get("properties", {}).items():
            if name not in candidates:
                names.append(name)
                candidates[name] = []
            candidates[name].append(prop)
    properties = {}
    for name in names:
        props = [copy.deepcopy(p) for p in candidates[name]]
        if all(shape(p) == shape(props[0]) for p in props):
            properties[name] = props[0]
        else:
            properties[name] = merge_declarations(spec, props, f"{where}/properties/{name}")
    merged = {"type": "object", "properties": properties}
    if any(member.get("nullable") for member in members):
        merged["nullable"] = True
    required = [r for r in members[0].get("required", []) if all(r in m.get("required", []) for m in members)]
    if required:
        merged["required"] = required
    return merged


def without_nullable(schema):
    return {k: v for k, v in schema.items() if k != "nullable"}


def merge_declarations(spec, props, where):
    described = next((p["description"] for p in props if isinstance(p, dict) and "description" in p), None)
    resolved = [spec.resolve(p) for p in props]
    objects = []
    for schema in resolved:
        members = spec.flattened(schema, where) if isinstance(schema, dict) else None
        if members is not None:
            objects.extend(members)
        elif (isinstance(schema, dict) and (schema.get("type") == "object" or "properties" in schema)
              and not ({"oneOf", "anyOf", "allOf"} & set(schema))):
            objects.append(schema)
        else:
            objects = None
            break
    if objects:
        merged = merge_objects(spec, objects, where)
    elif all(isinstance(s, dict) and s.get("type") == "string" and not ({"oneOf", "anyOf", "allOf"} & set(s))
             for s in resolved):
        # `format`, `pattern`, `maxLength` and the like: kept if every member agrees, else stop.
        constraints = [{k: v for k, v in s.items() if k not in STRING_MERGED and not k.startswith("x-")}
                       for s in resolved]
        if any(c != constraints[0] for c in constraints):
            raise SystemExit(f"{where}: members declare this string with different constraints, "
                             "which kotlin-spec.py can't merge")
        merged = {"type": "string", **constraints[0]}
        if all("enum" in s for s in resolved):
            merged["enum"] = []
            for s in resolved:
                merged["enum"] += [v for v in s["enum"] if v not in merged["enum"]]
    elif all(isinstance(s, dict) and shape(without_nullable(s)) == shape(without_nullable(resolved[0]))
             for s in resolved):
        merged = {k: copy.deepcopy(v) for k, v in without_nullable(resolved[0]).items() if k not in ANNOTATIONS}
    else:
        raise SystemExit(f"{where}: members declare this property in ways kotlin-spec.py can't merge")
    if any(s.get("nullable") for s in resolved):
        merged["nullable"] = True
    if described is not None:
        merged = {"description": described, **merged}
    return merged


def move_defaults(node, path, names, moved):
    if isinstance(node, dict):
        if not names and "default" in node:
            value = json.dumps(node.pop("default"), ensure_ascii=False)
            note = f"Render's default: `{value}`."
            described = node.get("description", "")
            if "default" not in described.lower():
                node["description"] = f"{described.rstrip()}\n\n{note}" if described else note
            moved.append(path)
        for key, value, is_map in children(node, names):
            move_defaults(value, f"{path}/{key}", is_map, moved)
    elif isinstance(node, list):
        for i, value in enumerate(node):
            move_defaults(value, f"{path}/{i}", False, moved)


def open_enums_to_strings(node, path, changed, names=False):
    if isinstance(node, dict):
        members = None if names else node.get("anyOf")
        if (isinstance(members, list) and len(members) == 2
                and all(isinstance(m, dict) and m.get("type") == "string" for m in members)
                and sorted("enum" in m for m in members) == [False, True]
                and all(set(m) <= {"type", "enum", "description", "x-enum-varnames"} for m in members)):
            enum = next(m for m in members if "enum" in m)
            # The field's description may point at the enum's name for its values; list them instead.
            # Keep all of the enum's own description, which can say which values are deprecated.
            field = re.sub(r"\s*See `[^`]+` for known values\.", "", node.get("description", "")).strip()
            parts = [field, "Known values: " + ", ".join(f"`{v}`" for v in enum["enum"]) + ".",
                     enum.get("description", "").strip()]
            del node["anyOf"]
            node["type"] = "string"
            node["description"] = " ".join(p for p in parts if p)
            changed.append(path)
        for key, value, is_map in children(node, names):
            open_enums_to_strings(value, f"{path}/{key}", changed, is_map)
    elif isinstance(node, list):
        for i, value in enumerate(node):
            open_enums_to_strings(value, f"{path}/{i}", changed)


def merge_object_unions(spec, node, path, changed, names=False):
    if isinstance(node, dict):
        members = None if names else spec.object_members(node, path)
        if members is not None:
            merged = merge_objects(spec, members, path)
            for key in ("oneOf", "anyOf", "type", "properties", "required"):
                node.pop(key, None)
            node.update(merged)
            changed.append(path)
        for key, value, is_map in children(node, names):
            merge_object_unions(spec, value, f"{path}/{key}", changed, is_map)
    elif isinstance(node, list):
        for i, value in enumerate(node):
            merge_object_unions(spec, value, f"{path}/{i}", changed)


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__.split("\n\n")[1])
    with open(sys.argv[1]) as f:
        doc = json.load(f)
    dropped, opened, merged, moved = [], [], [], []
    check_unions(doc, "#")
    for key in ("paths", "components"):
        move_defaults(doc.get(key), f"#/{key}", key == "paths", moved)
    ruby_spec.drop_free_form_unions(doc, "#", dropped)
    open_enums_to_strings(doc, "#", opened)
    merge_object_unions(Spec(doc), doc, "#", merged)
    for label, paths in (("default moved to description", moved), ("free-form oneOf dropped", dropped), ("open enum made a string", opened),
                         ("object union merged", merged)):
        for path in paths:
            print(f"{label}: {path}")
    with open(sys.argv[2], "w") as f:
        json.dump(doc, f, indent=2, ensure_ascii=False)
        f.write("\n")


if __name__ == "__main__":
    main()

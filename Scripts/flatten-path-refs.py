#!/usr/bin/env python3
"""Replace the $refs swift-openapi-generator can't follow with the values they point at.

swift-openapi-generator reads specs with OpenAPIKit, which resolves a $ref only when it names a
whole component: #/components/<kind>/<name>. Render's spec has about 250 that don't:

  - refs into #/paths/..., where one operation borrows another's parameter or schema
  - refs that reach inside a component, such as #/components/schemas/<name>/properties/<field>

Either kind stops generation outright. This script copies each target in place of its ref, which
leaves the schema the same. A ref that leads back to itself is left as it is.

It also reduces an anyOf, oneOf or allOf with a single member to that member, so the generator
emits the member's type rather than a one-case enum wrapping it.

Usage: flatten-path-refs.py openapi.json   (rewrites the file in place)
"""
import json
import sys
from urllib.parse import unquote

COMBINATORS = ("anyOf", "oneOf", "allOf")


def pointer_tokens(ref):
    """Split a local JSON Pointer ("#/a/b~1c") into its unescaped tokens."""
    return [unquote(token).replace("~1", "/").replace("~0", "~") for token in ref[2:].split("/")]


def is_unresolvable(ref):
    """Whether OpenAPIKit would reject this ref: anything but #/components/<kind>/<name>."""
    if ref.startswith("#/paths/"):
        return True
    if ref.startswith("#/components/"):
        return sum(1 for token in ref[2:].split("/") if token) > 3
    return False


class Flattener:
    def __init__(self, spec):
        self.spec = spec

    def lookup(self, ref):
        node = self.spec
        for token in pointer_tokens(ref):
            node = node[int(token)] if isinstance(node, list) else node[token]
        return node

    def visit(self, node, following=frozenset()):
        """Return a copy of `node` with refs inlined. `following` is the chain of refs being
        expanded on the way here, so a ref that cycles back stays a ref instead of recursing
        forever."""
        if isinstance(node, list):
            return [self.visit(item, following) for item in node]
        if not isinstance(node, dict):
            return node

        ref = node.get("$ref")
        if isinstance(ref, str) and is_unresolvable(ref):
            if ref in following:
                return node
            return self.visit(self.lookup(ref), following | {ref})

        out = {key: self.visit(value, following) for key, value in node.items()}
        return collapse_single_member(out)


def collapse_single_member(schema):
    """Merge the sole member of the first single-member combinator into `schema`."""
    for keyword in COMBINATORS:
        members = schema.get(keyword)
        if isinstance(members, list) and len(members) == 1:
            del schema[keyword]
            schema.update(members[0])
            break
    return schema


def main():
    if len(sys.argv) != 2:
        sys.exit("usage: flatten-path-refs.py <openapi.json>")
    path = sys.argv[1]
    with open(path) as f:
        spec = json.load(f)
    flattened = Flattener(spec).visit(spec)
    with open(path, "w") as f:
        json.dump(flattened, f, indent=2)
        f.write("\n")


if __name__ == "__main__":
    main()

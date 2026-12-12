#!/usr/bin/env python3
"""Make registry credential types and dedicated IP statuses and regions plain strings in responses.

All three are closed enums in the spec. The generated decoder rejects an enum value it doesn't know, and
a list is decoded whole, so one credential for a registry Render adds later, or one IP set in a new
status, would fail the whole list. As with maintenance-quirks.py, this is ahead of a failure, not
after one: the test workspace has one GitHub credential and no dedicated IPs.

The credential and dedicated IP create and update request bodies keep their enums, since the app
only sends registries it knows. One request body is loosened too: a cron job's create body reaches
`registryCredential` through `envSpecificDetails` and `dockerDetails`. The app doesn't create
services, and Render still validates the value, so that costs nothing.

Covers `registryCredential.registry` (every registry credential response), and
`dedicatedIP.status` and `dedicatedIP.region` (every dedicated IP response). Only the dedicated IP's
region changes; the shared `region` schema used by services and request bodies stays an enum.

Runs after flatten-path-refs.py in patch.sh. Idempotent.
"""
import json
import sys

NOTE = "Free text: see Scripts/registry-ip-quirks.py."


def free_text(schemas, schema_name, prop):
    props = schemas.get(schema_name, {}).get("properties", {})
    if prop not in props:
        print(f"  warn: {schema_name}.{prop} not found, spec may have changed", file=sys.stderr)
        return
    props[prop] = {"type": "string", "description": NOTE}


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "openapi/render.json"
    with open(path) as f:
        spec = json.load(f)

    schemas = spec.get("components", {}).get("schemas", {})
    free_text(schemas, "registryCredential", "registry")
    free_text(schemas, "dedicatedIP", "status")
    free_text(schemas, "dedicatedIP", "region")

    with open(path, "w") as f:
        json.dump(spec, f, indent=2)
        f.write("\n")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Mark a deploy's `commit` nullable.

The spec makes `deploy.commit` an optional object, but not nullable. Deploys of an image-backed
service send `"commit": null` beside an `image` object, so a strict decoder fails every deploy list,
deploy, deploy create and deploy cancel on such a service. Git-backed deploys send a commit object
and leave out `image`.

Seen live on 2026-12-13: every deploy of a service running `docker.io/library/nginx:latest` had
`commit: null` (list, retrieve, create and cancel).

Idempotent.
"""
import json
import sys


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "openapi/render.json"
    with open(path) as f:
        spec = json.load(f)

    commit = (
        spec.get("components", {}).get("schemas", {}).get("deploy", {})
        .get("properties", {}).get("commit")
    )
    if not isinstance(commit, dict) or "$ref" in commit:
        print("  warn: deploy.commit is missing or a bare $ref, spec may have changed", file=sys.stderr)
    else:
        commit["nullable"] = True

    with open(path, "w") as f:
        json.dump(spec, f, indent=2)
        f.write("\n")


if __name__ == "__main__":
    main()

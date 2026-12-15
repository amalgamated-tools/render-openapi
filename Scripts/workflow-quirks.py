#!/usr/bin/env python3
"""Let workflow responses decode what Render sends when there's nothing to send.

`GET /workflows`, `GET /workflowversions` and `GET /tasks` answer JSON `null`, not `[]`, for a
workspace with none. The spec says each is an array, so every generated decoder threw on any
workspace without workflows. Marking those responses `nullable` lets them decode as nil, the same
fix stream-quirks.py makes for `GET /logs/streams/resource`. `GET /workflows` was first measured
2026-12-12 against the demo workspace; all three were measured 2026-12-13 by the conformance
harness on an empty workspace; `/task-runs`, `/flows` and `/flow-runs` answered `[]`
there, so they're left alone.

`GET /task-runs/{taskRunId}` and `POST /task-runs`, on a run that has no results:

The spec marks `results` as a required array. The live API sends `"results": null` for any run that
didn't return a value: a failed run, a canceled one, and one still pending or running. A required
array can't decode `null`, so the generated client threw on exactly the runs most worth looking at.
Dropping `results` from `required` lets Render leave it out, and marking it `nullable` lets it be
`null`: in OpenAPI 3.0 an optional property still can't be `null`, and some generators and
validators hold to that.

Measured 2026-11 against a sample workflow: a failed run (4 attempts) returned `"results": null`;
a succeeded one returned `[49]`. `POST /task-runs` answers with the new run, still pending, so its
`results` is `null` too: all 10 successful creates the conformance harness recorded on
2026-12-13 and 2026-12-14 returned `"results": null`. The GET is a `$ref` to the POST's schema upstream, so both get the same edits.

Each of its `attempts` also has a `results`, which is optional but not nullable, and the live API
sends `"results": null` there on every attempt, even on a completed run whose top-level `results`
holds the value. Marking it `nullable` lets it decode as nil. Measured 2026-12-13 by the conformance
harness: a completed `square(7)` run (top-level `[49]`) and a running then canceled `wait` run.

Runs after flatten-path-refs.py in patch.sh. Idempotent.
"""
import json
import sys


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "openapi/render.json"
    with open(path) as f:
        spec = json.load(f)

    for list_path in ("/workflows", "/workflowversions", "/tasks"):
        try:
            spec["paths"][list_path]["get"]["responses"]["200"]["content"]["application/json"][
                "schema"]["nullable"] = True
        except KeyError:
            print(f"  warn: GET {list_path} 200 not found, spec may have changed", file=sys.stderr)

    # Upstream, GET /task-runs/{taskRunId} is a $ref to POST /task-runs's 202 schema, so the two
    # describe the same task run. flatten-path-refs.py inlines a copy, so each is patched here.
    for route, method, status in (("/task-runs/{taskRunId}", "get", "200"), ("/task-runs", "post", "202")):
        op = f"{method.upper()} {route}"
        try:
            schema = spec["paths"][route][method]["responses"][status]["content"]["application/json"]["schema"]
        except KeyError:
            print(f"  warn: {op} not found, spec may have changed", file=sys.stderr)
            continue
        required = schema.get("required", [])
        if "results" in required:
            required.remove("results")
        results = schema.get("properties", {}).get("results")
        if isinstance(results, dict):
            results["nullable"] = True
        else:
            print(f"  warn: {op} has no `results`, spec may have changed", file=sys.stderr)
        attempt = schema.get("properties", {}).get("attempts", {}).get("items", {}).get("properties", {})
        if "results" in attempt:
            attempt["results"]["nullable"] = True
        else:
            print(f"  warn: {op} attempts have no `results`, spec may have changed", file=sys.stderr)

    with open(path, "w") as f:
        json.dump(spec, f, indent=2)
        f.write("\n")


if __name__ == "__main__":
    main()

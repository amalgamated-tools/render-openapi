#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["openapi-schema-validator>=0.6", "jsonschema>=4.20"]
# ///
"""Judge a recorded run against Render's spec (upstream.json) and the patched one (openapi.json).

    uv run conformance/check.py [conformance/out/<run-id>]    # default: the latest run

For each recorded exchange: is its status declared, and does its body match the declared schema?
Unknown extra keys are allowed (only strict decoders reject them). Each operation then lands in one of:

- **new drift**: fails the patched spec. Needs a new patch or a client-code note.
- **patch still needed**: fails upstream, passes patched. Refresh the entry's Live date.
- **possibly fixed**: passes upstream, and a patch touches the operation's schemas. Render may have
  fixed it; confirm, then delete the patch. Needs at least one 2xx call.
- **patched, success not seen**: as above, but every call failed (a declared 400, 404...), so the
  patched response was never seen.
- **conforms**: passes both, and no patch touches it.
- **not exercised**: the run never called it (crawl.json says why).

Which patches touch an operation is computed, not maintained: the patch scripts are applied to
upstream.json one at a time in Scripts/patch.sh's order, and each one's diff is mapped to the
schemas and operations it changed.

The section letters (A–I) follow docs/api-accommodations.md and are a guess from the error kind.

Writes <run>/check.json and <run>/report.md. If replay_python.py has run, the report includes the
official Python SDK's result per operation.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any

from jsonschema.exceptions import best_match
from openapi_schema_validator import OAS30Validator

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from runs import latest_recording  # noqa: E402

SECTIONS = {
    "A": "Required fields that come back null or missing",
    "B": "Enum values the API sends but the spec doesn't list",
    "D": "Wrong response shapes",
    "E": "Wrong status codes",
    "G": "Unions without a discriminator",
    "?": "Other",
}


# ----------------------------------------------------------------------------------- patch tracing

# Structural rewrites that touch every operation without changing what any response may contain.
STRUCTURAL = {"flatten-path-refs.py"}


def patch_scripts() -> list[str]:
    return re.findall(r'python3 "\$DIR/([\w-]+\.py)"', (ROOT / "Scripts" / "patch.sh").read_text())


def _units(a, b, ptr=()) -> set[tuple]:
    """The schemas and operations that differ between two versions of the spec."""
    if a == b:
        return set()
    if len(ptr) >= 3 and ptr[0] == "components":
        return {("schema", ptr[2])} if ptr[1] == "schemas" else {(ptr[1], ptr[2])}
    if len(ptr) >= 3 and ptr[0] == "paths":
        return {("op", ptr[1], ptr[2])}
    if isinstance(a, dict) and isinstance(b, dict):
        out = set()
        for k in set(a) | set(b):
            out |= _units(a.get(k), b.get(k), ptr + (k,))
        return out
    return {("op", ptr[1], "*")} if len(ptr) == 2 and ptr[0] == "paths" else {("root",) + ptr}


def trace_patches() -> tuple[dict[str, set[tuple]], list[dict]]:
    """Apply each patch in order to a copy of upstream.json; return what each touched, and the
    intermediate documents (for computing each operation's schema closure)."""
    touched: dict[str, set[tuple]] = {}
    docs = []
    with tempfile.TemporaryDirectory() as tmp:
        spec = Path(tmp) / "spec.json"
        spec.write_text(json.dumps(json.loads((ROOT / "upstream.json").read_text()), indent=2))
        prev = json.loads(spec.read_text())
        docs.append(prev)
        for script in patch_scripts():
            r = subprocess.run([sys.executable, str(ROOT / "Scripts" / script), str(spec)],
                               capture_output=True, text=True)
            if r.returncode != 0:
                print(f"warning: {script} failed in isolation: {r.stderr.strip()[:200]}", file=sys.stderr)
                continue
            cur = json.loads(spec.read_text())
            if script not in STRUCTURAL:
                touched[script] = _units(prev, cur)
            prev = cur
            docs.append(cur)
    return touched, docs


def path_item(doc: dict, tmpl: str) -> dict:
    """The path item for tmpl, following local $refs to wherever it's declared."""
    item = doc["paths"].get(tmpl, {})
    seen: set[str] = set()
    while isinstance(item, dict) and isinstance(item.get("$ref"), str) and item["$ref"].startswith("#/"):
        if item["$ref"] in seen:
            raise ValueError(f"{tmpl}: $ref cycle through {item['$ref']}")
        seen.add(item["$ref"])
        node: Any = doc
        for part in item["$ref"][2:].split("/"):
            node = node.get(part.replace("~1", "/").replace("~0", "~"), {}) if isinstance(node, dict) else {}
        item = node
    return item if isinstance(item, dict) else {}


def closure(doc: dict, tmpl: str, method: str) -> set[tuple]:
    """The operation itself plus every component its definition reaches through $ref. Only this
    method and the path's shared parameters are walked: a sibling method's schemas aren't reachable."""
    out = {("op", tmpl, method), ("op", tmpl, "*"), ("op", tmpl, "parameters")}
    item = path_item(doc, tmpl)
    stack = [item.get(method, {}), item.get("parameters", [])]
    seen = set()
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/components/") and ref not in seen:
                seen.add(ref)
                _, _, kind, name = ref.split("/")[:4]
                out.add(("schema", name) if kind == "schemas" else (kind, name))
                target = doc["components"].get(kind, {}).get(name)
                if target is not None:
                    stack.append(target)
            stack.extend(v for k, v in node.items() if k != "$ref")
        elif isinstance(node, list):
            stack.extend(node)
    return out


def documented_ops() -> dict[str, set[tuple[str, str]]]:
    """Operations whose row in docs/api-accommodations.md is fixed by **Client code**, as
    `METHOD /path` (parameter names dropped) -> the statuses the quirk shows up on. The patched spec
    still fails on these by design, so they're listed apart from new drift, but only on those
    statuses and of that kind: any other failure on the same operation is new. A row fixed by a
    patch doesn't count. Each entry is (status, kind):

    - the response-body table: ("2XX", "body"), a schema failure on a success. The rows describe
      the shape in prose, which can't be matched against an error, so a row alone excuses nothing:
      a schema failure passes as known only if it also matches one of the operation's BODY_ERRORS
      patterns. Any other schema failure on the operation, an undeclared status, an empty body or a
      non-JSON body is new drift (see is_documented).
    - the status-code table: (code in its API column, "status"), only "status not declared".
    - the parameter table: ("400", "status"), likewise; a malformed 400 body is still new drift."""
    doc = (ROOT / "docs" / "api-accommodations.md").read_text()
    out: dict[str, set[tuple[str, str]]] = defaultdict(set)
    header = ""
    for line in doc.splitlines():
        if not line.startswith("|"):
            header = ""
            continue
        cells = [x.strip() for x in line.strip().strip("|").split("|")]
        if not header:
            header = " | ".join(cells)
            continue
        if "**Client code**" not in line or set(cells[0]) <= set("-: "):
            continue
        if header.startswith("Operation | Spec | API"):
            statuses = {(x, "status") for x in re.findall(r"\b([1-5]\d\d)\b", cells[2])}
        elif header.startswith("Operation | Spec says | API returns"):
            statuses = {("2XX", "body")}
        elif header.startswith("Operation | Problem"):
            statuses = {("400", "status")}
        else:
            continue
        for m, p in re.findall(r"`(GET|PUT|POST|PATCH|DELETE) (/[^`\s]+)", cells[0]):
            out[f"{m} {norm(p)}"] |= statuses
    return dict(out)


# The schema errors each body-shape row of docs/api-accommodations.md stands for, as patterns
# matched against "<JSON path> <message>". The doc describes shapes in prose, so a row excuses only
# what is listed here: an operation with a body row but no entry has every schema error counted as
# new drift. None is listed today. The rows' shapes either pass the patched spec (the bare header and
# route objects: the spec doesn't require `headers`), look fixed (the secret file), or aren't
# validated (the task-run event stream). Add an entry when a row's shape shows up as an error.
BODY_ERRORS: dict[str, list[str]] = {}


def is_documented(quirks: set[tuple[str, str]], status: int, errors: list[dict],
                  body_errors: list[str] = ()) -> bool:
    """Whether every one of an exchange's errors is a documented quirk of its operation, each error
    judged on its own: an undeclared status needs a status quirk for that status, even when the
    operation also has a body quirk; a schema failure needs a body quirk, a 2xx, and a match among
    `body_errors` (the operation's BODY_ERRORS patterns); an empty or non-JSON body, or an
    operation the spec lacks, is never covered (the body rows describe JSON)."""
    keys = {str(status)} | ({"2XX"} if 200 <= status < 300 else set())
    kinds = {k for s, k in quirks if s in keys}
    for e in errors:
        msg = e["message"]
        if msg.startswith("status ") and " not declared" in msg:
            ok = "status" in kinds
        elif e.get("section") == "?" or msg.startswith(("empty body", "non-JSON body")):
            ok = False
        else:
            ok = "body" in kinds and any(re.search(p, f"{e['path']} {msg}") for p in body_errors)
        if not ok:
            return False
    return True


def norm(tmpl: str) -> str:
    return re.sub(r"\{[^}]+\}", "{}", tmpl)


# ------------------------------------------------------------------------------------- validation

def esc(s: str) -> str:
    return s.replace("~", "~0").replace("/", "~1")


def dropped_required_nullable(patched: dict, upstream: dict) -> dict:
    """A copy of the patched doc where each property a patch dropped from `required` also accepts null.

    The patches drop such a property from `required` without marking it `nullable`, on the grounds
    that generated decoders read a missing key and a null the same way (docs/api-accommodations.md,
    section A). A JSON Schema validator does tell them apart, so the patched spec is judged with
    that reading made explicit, for those properties only: a null on a property that was already
    optional upstream is still drift. Properties that are a bare `$ref` are left alone (`nullable`
    beside a `$ref` is ignored in OpenAPI 3.0)."""
    def follow(doc, obj, seen=()):
        while isinstance(obj, dict) and "$ref" in obj and obj["$ref"] not in seen:
            seen = (*seen, obj["$ref"])
            target = doc
            for part in obj["$ref"].lstrip("#/").split("/"):
                part = part.replace("~1", "/").replace("~0", "~")
                target = target[int(part)] if isinstance(target, list) else target[part]
            obj = target
        return obj

    doc = json.loads(json.dumps(patched))
    stack, visited = [(doc, upstream)], set()
    while stack:
        node, up = stack.pop()
        if id(node) in visited:
            continue
        visited.add(id(node))
        up = follow(upstream, up)  # the patches rewrite some $refs, so upstream may still have one here
        if isinstance(node, dict) and isinstance(up, dict):
            props = node.get("properties")
            if isinstance(props, dict):
                dropped = set(up.get("required") or []) - set(node.get("required") or [])
                for name in dropped:
                    sub = props.get(name)
                    if isinstance(sub, dict) and "$ref" not in sub:
                        sub["nullable"] = True
            stack.extend((v, up[k]) for k, v in node.items() if k in up)
        elif isinstance(node, list) and isinstance(up, list):
            stack.extend(zip(node, up))
    return doc


class Judge:
    def __init__(self, doc: dict):
        self.doc = doc
        self._validators: dict[str, OAS30Validator] = {}

    def _validator(self, pointer: str) -> OAS30Validator:
        if pointer not in self._validators:
            self._validators[pointer] = OAS30Validator(dict(self.doc, **{"$ref": pointer}))
        return self._validators[pointer]

    def judge(self, ex: dict) -> list[dict]:
        tmpl, method, status = ex["template"], ex["method"], str(ex["status"])
        # A path item may be a $ref to one declared elsewhere; responses are pointed at where it lives.
        item_ptr = f"#/paths/{esc(tmpl)}"
        item = self.doc["paths"].get(tmpl, {})
        seen: set[str] = set()
        while isinstance(item, dict) and "$ref" in item:
            if item["$ref"] in seen:
                raise ValueError(f"{tmpl}: $ref cycle through {item['$ref']}")
            seen.add(item["$ref"])
            item_ptr = item["$ref"]
            item = self.doc_resolve(item_ptr, follow=False)
        op = item.get(method) if isinstance(item, dict) else None
        if op is None:
            return [{"section": "?", "path": "", "message": f"{method.upper()} {tmpl} is not in this spec"}]
        responses = op.get("responses", {})
        key = next((k for k in (status, status[0] + "XX", "default") if k in responses), None)
        if key is not None:
            return self._body_errors(ex, f"{item_ptr}/{method}/responses/{key}")
        # A `default` response covers any status the others don't, so there's none here.
        declared = ", ".join(responses)
        errors = [{"section": "E", "path": "", "message": f"status {status} not declared ({declared})"}]
        # An undeclared status is still held to the bodies the spec declares for its class (a 200
        # where it says 201 to the 201's, a 400 to the other 4xx error bodies), the closest one, so
        # a documented status quirk can't hide an empty, non-JSON or misshapen body. Declared
        # responses of the class with no body impose none.
        tried = [self._body_errors(ex, f"{item_ptr}/{method}/responses/{k}")
                 for k in responses if k[0] == status[0]]
        if tried:
            errors += min(tried, key=len)
        return errors

    def _body_errors(self, ex: dict, resp_ptr: str) -> list[dict]:
        """The body's failures against the response at resp_ptr; none if it declares no JSON body."""
        # A response may be a $ref (e.g. #/components/responses/500InternalServerError); point the
        # validator at wherever the response object actually lives.
        seen: set[str] = set()
        while "$ref" in (r := self.doc_resolve(resp_ptr, follow=False)):
            if resp_ptr in seen:
                raise ValueError(f"{resp_ptr}: $ref cycle through {r['$ref']}")
            seen.add(resp_ptr)
            resp_ptr = r["$ref"]
        content = (r.get("content") or {}).get("application/json")
        if not content or "schema" not in content:
            return []
        if ex["bodyKind"] == "empty":
            return [{"section": "D", "path": "", "message": "empty body where the spec declares one"}]
        if ex["bodyKind"] != "json":
            return [{"section": "D", "path": "", "message": f"non-JSON body ({ex.get('contentType')})"}]
        pointer = f"{resp_ptr}/content/application~1json/schema"
        errors = []
        for e in self._validator(pointer).iter_errors(ex["body"]):
            if e.validator == "oneOf" and not e.context:
                # Valid under more than one member. Strict oneOf fails that, but the spec has no
                # discriminator and generated decoders take the first match, so the data does
                # decode. Ordering is order-oneof.py's job and section G of the doc covers it.
                continue
            leaf = best_match(e.context) if e.context else e
            errors.append({
                "section": section_of(e, leaf),
                "path": "/" + "/".join(str(p) for p in e.absolute_path),
                "message": re.sub(r"\s+", " ", leaf.message)[:300],
            })
        return errors

    def doc_resolve(self, ptr: str, follow: bool = True):
        node = self.doc
        for part in ptr.lstrip("#/").split("/"):
            node = node[part.replace("~1", "/").replace("~0", "~")]
        return self._follow(node) if follow else node

    def _follow(self, obj):
        seen: set[str] = set()
        while isinstance(obj, dict) and "$ref" in obj:
            if obj["$ref"] in seen:
                raise ValueError(f"$ref cycle through {obj['$ref']}")
            seen.add(obj["$ref"])
            node = self.doc
            for part in obj["$ref"].lstrip("#/").split("/"):
                node = node[part.replace("~1", "/").replace("~0", "~")]
            obj = node
        return obj


def section_of(e, leaf) -> str:
    if e.validator in ("oneOf", "anyOf") and leaf is not e and leaf.validator in ("oneOf", "anyOf"):
        return "G"
    v = leaf.validator
    if v == "required" or (v == "type" and leaf.instance is None):
        return "A"
    if v == "enum":
        return "B"
    if v == "type" and len(e.absolute_path) == 0:
        return "D"
    if e.validator in ("oneOf", "anyOf"):
        return "G"
    return "?"


# ----------------------------------------------------------------------------------------- report

def _undeclared(error: dict) -> bool:
    return error["message"].startswith("status ") and " not declared" in error["message"]


def classify(exchanges: list[dict], patches: list[str], quirk: set[tuple[str, str]], excused: list[str]) -> str:
    """One operation's class, from its judged exchanges ({"status", "upstream", "patched"})."""
    up_fail = any(x["upstream"] for x in exchanges)
    pa_fail = any(x["patched"] for x in exchanges)
    # A rate-limited retry doesn't change what the key was refused; a 429 the spec doesn't declare
    # still fails the operation below.
    # Only the undeclared status is excused on a refusal; a malformed 403 body is still drift.
    refused = [x for x in exchanges if not (x["status"] == 429 and not x["patched"])]
    if refused and all(x["status"] == 403 and all(_undeclared(e) for e in x["patched"]) for x in refused):
        return "refused by the key"
    if pa_fail:
        documented = all(is_documented(quirk, x["status"], x["patched"], excused) for x in exchanges if x["patched"])
        return "documented drift" if documented else "new drift"
    if up_fail:
        return "patch still needed"
    if not patches:
        return "conforms"
    # The patches are almost all about success bodies; an operation only ever seen failing (a
    # declared 400 or 404) says nothing about whether Render fixed them.
    # A WebSocket's success is its 101 upgrade.
    ok = any(200 <= x["status"] < 300 or x["status"] == 101 for x in exchanges)
    return "possibly fixed" if ok else "patched, success not seen"


def main() -> int:
    run = Path(sys.argv[1]) if len(sys.argv) > 1 else latest_recording()
    exchanges = [json.loads(l) for l in (run / "exchanges.jsonl").read_text().splitlines() if l.strip()]
    exchanges = [e for e in exchanges if e.get("template")]
    if not exchanges:
        sys.exit(f"{run}: no recorded exchanges to check")
    upstream = json.loads((ROOT / "upstream.json").read_text())
    patched = json.loads((ROOT / "openapi.json").read_text())
    judges = {"upstream": Judge(upstream), "patched": Judge(dropped_required_nullable(patched, upstream))}

    touched, docs = trace_patches()
    known = documented_ops()
    replay = {}
    if (run / "replay_python.json").exists():
        replay = json.loads((run / "replay_python.json").read_text())

    by_op: dict[str, dict] = defaultdict(lambda: {"exchanges": []})
    for ex in exchanges:
        key = f"{ex['method'].upper()} {ex['template']}"
        rec = {"status": ex["status"], "path": ex["path"], "scenario": ex.get("scenario")}
        for name, j in judges.items():
            rec[name] = j.judge(ex)
        by_op[key]["operationId"] = ex.get("operationId")
        by_op[key]["exchanges"].append(rec)

    for key, op in by_op.items():
        method, tmpl = key.split(" ", 1)
        reach = set()
        for d in docs:
            if tmpl in d["paths"]:
                reach |= closure(d, tmpl, method.lower())
        op["patches"] = sorted(s for s, units in touched.items() if units & reach)
        op["class"] = classify(op["exchanges"], op["patches"], known.get(f"{method} {norm(tmpl)}", set()),
                               BODY_ERRORS.get(f"{method} {norm(tmpl)}", []))
        if replay.get(key):
            op["python_sdk"] = replay[key]

    crawl = json.loads((run / "crawl.json").read_text()) if (run / "crawl.json").exists() else {}
    unexercised = {}
    for tmpl in patched["paths"]:
        for m, o in path_item(patched, tmpl).items():
            if isinstance(o, dict) and "operationId" in o and f"{m.upper()} {tmpl}" not in by_op:
                unexercised[f"{m.upper()} {tmpl}"] = crawl.get(o["operationId"], "no scenario calls it" if m != "get" else "not reached")

    (run / "check.json").write_text(json.dumps({"operations": by_op, "unexercised": unexercised}, indent=2))
    report = render(run, by_op, unexercised, bool(replay))
    (run / "report.md").write_text(report)
    counts = defaultdict(int)
    for op in by_op.values():
        counts[op["class"]] += 1
    print(", ".join(f"{v} {k}" for k, v in sorted(counts.items())) + f", {len(unexercised)} not exercised")
    print(f"report: {run / 'report.md'}")
    return 1 if counts["new drift"] else 0


def _errors_md(errs: list[dict], limit=6) -> list[str]:
    seen, lines = set(), []
    for e in errs:
        # One message per location: the validator often reports a null twice (nullable, then type).
        k = (e["section"], re.sub(r"/\d+", "/*", e["path"]))
        if k in seen:
            continue
        seen.add(k)
        lines.append(f"  - [{e['section']}] `{k[1] or '/'}`: {e['message']}")
    more = len(seen) - limit
    return lines[:limit] + ([f"  - … and {more} more"] if more > 0 else [])


def render(run: Path, by_op: dict, unexercised: dict, has_replay: bool) -> str:
    out = [f"# Conformance report: {run.name}", ""]
    out.append("Sections in brackets follow `docs/api-accommodations.md` and are inferred from the error kind.")
    if has_replay:
        out.append("**Python SDK** is whether render-oss/sdk's generated `_parse_response` accepted the recorded response.")
    out.append("**Refused by the key** means every call got 403, so the response was never seen. The spec "
               "doesn't declare 403 on most operations; that's real, but it's the key's scope, not data drift.")
    out.append("")
    order = ["new drift", "documented drift", "patch still needed", "possibly fixed", "patched, success not seen",
             "refused by the key", "conforms"]
    for cls in order:
        ops = {k: v for k, v in sorted(by_op.items()) if v["class"] == cls}
        out += [f"## {cls.capitalize()} ({len(ops)})", ""]
        for key, op in ops.items():
            statuses = sorted({str(x["status"]) for x in op["exchanges"]})
            line = f"- `{key}` ({op['operationId']}; {len(op['exchanges'])} calls; {', '.join(statuses)})"
            if op["patches"] and cls != "conforms":
                line += f" — patches: {', '.join(op['patches'])}"
            if has_replay and op.get("python_sdk"):
                line += f" — Python SDK: {op['python_sdk']}"
            out.append(line)
            if cls in ("new drift", "documented drift"):
                out += _errors_md([e for x in op["exchanges"] for e in x["patched"]])
            elif cls == "patch still needed":
                out += _errors_md([e for x in op["exchanges"] for e in x["upstream"]], limit=3)
        out.append("")
    out += [f"## Not exercised ({len(unexercised)})", ""]
    for k, why in sorted(unexercised.items()):
        out.append(f"- `{k}`: {why}")
    return "\n".join(out) + "\n"


if __name__ == "__main__":
    sys.exit(main())

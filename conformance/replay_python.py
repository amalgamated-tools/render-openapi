#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Feed recorded responses to the official Python SDK's generated decoders (render-oss/sdk).

    uv run --with <sdk>/python conformance/replay_python.py [--sdk ../../render/sdk] [conformance/out/<run-id>]

The `--with` makes the SDK and its dependencies importable; the script also adds <sdk>/python to the
path so a checkout with uncommitted changes is what's tested. For each recorded exchange it finds the
generated module by the method and URL template in each module's `_get_kwargs`, builds an HTTP response from the recording, and
calls `_parse_response` with `raise_on_unexpected_status=True`, as a strict caller would.

Writes <run>/replay_python.json: `{"GET /env-groups": "ok" | "KeyError: 'id'" | ...}`, keeping the
first failure per operation. check.py folds it into the report.

Recorded secrets are redacted to "<redacted>"; that never changes a value's type, so it can't cause a
decode failure. Responses of operations the SDK doesn't generate are reported as "no module".
"""
from __future__ import annotations

import argparse
import importlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from runs import has_exchanges, latest_recording  # noqa: E402


def module_index(sdk_python: Path) -> dict[tuple[str, str], str]:
    """(method, url template) -> module name, read from each module's _get_kwargs source."""
    idx = {}
    api = sdk_python / "render" / "public_api" / "api"
    for f in api.glob("*/*.py"):
        src = f.read_text()
        m = re.search(r'"method":\s*"(\w+)"', src)
        u = re.search(r'"url":\s*f?"([^"]+)"', src)
        if m and u:
            tmpl = re.sub(r"\{[^}]+\}", "{}", u.group(1))
            mod = ".".join(f.relative_to(sdk_python).with_suffix("").parts)
            idx[(m.group(1).lower(), tmpl)] = mod
    return idx


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sdk", default=str(ROOT.parent.parent / "render" / "sdk"))
    ap.add_argument("run", nargs="?")
    args = ap.parse_args()
    sdk_python = Path(args.sdk).expanduser().resolve() / "python"
    if not (sdk_python / "render" / "public_api").is_dir():
        sys.exit(f"no render/public_api under {sdk_python}")
    sys.path.insert(0, str(sdk_python))
    try:
        import httpx2 as httpx  # the SDK's generated code imports httpx2
    except ImportError:
        import httpx  # older SDK checkouts
    from render.public_api.client import Client

    run = Path(args.run) if args.run else latest_recording()
    if not has_exchanges(run):
        sys.exit(f"{run}: no recorded exchanges to replay")
    index = module_index(sdk_python)
    client = Client(base_url="https://api.render.com/v1", raise_on_unexpected_status=True)

    results: dict[str, str] = {}
    for line in (run / "exchanges.jsonl").read_text().splitlines():
        ex = json.loads(line)
        if not ex.get("template"):
            continue
        key = f"{ex['method'].upper()} {ex['template']}"
        if results.get(key, "ok") != "ok":
            continue  # keep the first failure
        mod_name = index.get((ex["method"], re.sub(r"\{[^}]+\}", "{}", ex["template"])))
        if not mod_name:
            results[key] = "no module"
            continue
        mod = importlib.import_module(mod_name)
        # An event stream's body is kept as parsed events, which have no bytes to replay.
        body = ex["body"] if isinstance(ex["body"], str) else ""
        content = json.dumps(ex["body"]).encode() if ex["bodyKind"] == "json" else body.encode()
        resp = httpx.Response(ex["status"], content=content,
                              headers={"content-type": ex.get("contentType") or "application/json"})
        try:
            mod._parse_response(client=client, response=resp)
            results[key] = "ok"
        except Exception as e:  # noqa: BLE001 - every exception is the finding
            msg = " ".join(str(e).split("Response content:")[0].split())
            results[key] = f"{type(e).__name__}: {msg[:160]}"

    (run / "replay_python.json").write_text(json.dumps(results, indent=2, sort_keys=True))
    bad = {k: v for k, v in results.items() if v not in ("ok", "no module")}
    print(f"{len(results)} operations: {len(bad)} failed to decode, "
          f"{sum(v == 'no module' for v in results.values())} have no generated module")
    for k, v in sorted(bad.items()):
        print(f"  {k}: {v}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

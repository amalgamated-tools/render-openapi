"""Write scenarios. Each module defines `run(c: Client, run_id: str)`, which creates resources named
`conformance-<run-id>-...` in the conformance workspace, exercises create -> read -> update -> delete
on them, and deletes them in a `finally`. Every exchange is recorded by the client.

Steps whose outcome the spec is unsure about (a status code documented wrongly, a body Render may
reject) go through `try_step`, which records the exchange and carries on, so one surprise doesn't
cost the rest of the scenario. Anything the scenario depends on goes through `c.ok`, which raises.
"""
from __future__ import annotations

import time
import traceback
from typing import Any, Callable

# Order matters only for readability of the exchange log; each scenario is self-contained.
ORDER = ["env_groups", "webhooks", "projects", "registry_credentials", "static_site", "key_value", "postgres"]


def name(run_id: str, what: str) -> str:
    return f"conformance-{run_id}-{what}"


def try_step(label: str, fn: Callable[[], Any]) -> Any:
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 - a step failing is a finding, not a crash
        print(f"    step {label!r} failed: {e}")
        return None


def delete(c, path: str) -> None:
    """Delete, tolerating a resource that's already gone."""
    try:
        resp = c.request("delete", path)
        if resp.status_code not in (200, 202, 204, 404):
            print(f"    cleanup DELETE {path} -> {resp.status_code}: {resp.text[:200]}")
    except Exception:  # noqa: BLE001
        traceback.print_exc()


def wait_for(c, path: str, field: str, want: set[str], timeout: int = 600, every: int = 15) -> dict | None:
    """Poll a GET until body[field] is one of `want`. Only the last poll is recorded."""
    deadline = time.time() + timeout
    body = None
    while time.time() < deadline:
        resp = c.request("get", path, record=False)
        body = resp.json() if resp.status_code == 200 else None
        if body and body.get(field) in want:
            break
        time.sleep(every)
    c.request("get", path)
    return body

"""Workflows, end to end (paid, --paid only).

Creates a workflow from WORKFLOW_REPO, builds a version at WORKFLOW_COMMIT, and runs its tasks and
its flow. The repo's code is written for this scenario (its README says what each piece is for):

- `square(n)` returns n*n, so a task run is checked from start to result.
- `wait(seconds)` sleeps, so a running task run can be canceled.
- `exercise(n, sleep)` is a flow with an inline step that fails once and is retried, a step that
  runs `square` as its own task run, and a sleep.

Each run:
1. Creates the workflow (Render builds nothing until a version is created), reads it, updates it.
2. Creates a version at the pinned commit and waits for it to be ready, then reads the versions and
   the tasks it registered.
3. Runs `square(7)` and checks the result is 49. Starts `wait(600)`, cancels it while it runs, and
   checks it ends canceled.
4. Starts `exercise(5, "60s")`. While it sleeps, delivers a signal to it and reads its steps, each
   step, and the failed attempt of the step that fails once. Then waits for it to succeed with
   {"tries": 2, "squared": 25}.
5. Starts `exercise(2, "10m")`, cancels it while it sleeps, and checks it ends canceled.
6. Lists task and flow runs for the workflow.

The workflow is deleted at teardown, or by the sweep. Every task uses the starter plan.
"""

from __future__ import annotations

import time
from typing import Any

from lib import WORKFLOW_BUILD, WORKFLOW_COMMIT, WORKFLOW_RUN_COMMAND

from . import delete, name, try_step

BUILD_TIMEOUT = 1200
RUN_TIMEOUT = 300
SIGNAL_CHANNEL = "conformance"
TASK_DONE = {"completed", "succeeded", "failed", "canceled"}
FLOW_DONE = {"succeeded", "failed", "canceled"}
# Tests shorten the polling.
EVERY = 5
EVENT_TIMEOUT = 60


def _poll(c, path: str, done, timeout: int, params: dict | None = None) -> Any:
    """GET path until done(body) is true, and return that body. Every read is recorded, so the
    checker sees each state the resource passes through. Raises if time runs out."""
    deadline = time.time() + timeout
    while True:
        resp = c.request("get", path, params=params)
        body = resp.json() if resp.status_code == 200 and resp.content else None
        if done(body):
            return body
        if time.time() > deadline:
            raise TimeoutError(f"GET {path}: still not done after {timeout}s; "
                               f"last status {resp.status_code}, body {body!r:.200}")
        time.sleep(EVERY)


def _status(body: Any) -> Any:
    return body.get("status") if isinstance(body, dict) else None


def _wait_status(c, path: str, want: str, done: set[str], timeout: int = RUN_TIMEOUT) -> dict:
    body = _poll(c, path, lambda b: _status(b) in done | {want}, timeout)
    if _status(body) != want:
        err = body.get("error") if isinstance(body, dict) else None
        raise RuntimeError(f"GET {path}: status {_status(body)!r}, not {want!r}" + (f" ({err})" if err else ""))
    return body


def _event_stream(c, want: dict[str, str]) -> None:
    """Stream events for runs that have all finished. Render sends a finished run's event as soon
    as the stream opens, and closes the stream once every requested run has finished
    (api-accommodations.md), so each run's final status arrives and then the stream ends."""
    status, events, closed = c.stream_events("/task-runs/events", {"taskRunIds": list(want)}, timeout=EVENT_TIMEOUT)
    if status != 200:
        raise RuntimeError(f"GET /task-runs/events -> {status}")
    seen = {e["data"].get("id"): e["data"].get("status") for e in events if isinstance(e.get("data"), dict)}
    if any(seen.get(rid) != st for rid, st in want.items()):
        raise RuntimeError(f"GET /task-runs/events: expected {want}, got {seen} from {len(events)} events")
    if not closed:
        raise RuntimeError(f"GET /task-runs/events: still open {EVENT_TIMEOUT}s after the last event, "
                           "though every run has finished")


def _start(c, kind: str, target: str, input_: list) -> str:
    """Start a task or flow run. Its ID is ledgered so the guard lets the run cancel it."""
    path = "/task-runs" if kind == "task" else "/flow-runs"
    run = c.ok("post", path, json_body={kind: target, "input": input_})
    rid = run.get("id") if isinstance(run, dict) else None
    if not rid:
        raise RuntimeError(f"POST {path}: no ID in {run!r:.200}")
    c.ledger.add(rid, f"{kind}-run", None, target)
    return rid


def _steps(c, fid: str) -> list:
    body = c.ok("get", f"/flow-runs/{fid}/steps")
    steps = body.get("steps") if isinstance(body, dict) else None
    if not isinstance(steps, list):
        raise RuntimeError(f"GET /flow-runs/{fid}/steps: no steps list in {body!r:.200}")
    return steps


def _wait_sleeping(c, fid: str, timeout: int = RUN_TIMEOUT) -> None:
    """Wait until the flow run is asleep in its sleep step."""
    run = _poll(c, f"/flow-runs/{fid}", lambda b: _status(b) in FLOW_DONE | {"sleeping"}, timeout)
    if _status(run) != "sleeping":
        raise RuntimeError(f"flow run {fid} is {_status(run)!r}, not sleeping")


def _results(body: dict) -> Any:
    """A run's results are a list holding its return value."""
    r = body.get("results")
    return r[0] if isinstance(r, list) and len(r) == 1 else r


def _read_steps(c, fid: str) -> None:
    """Read every step, with attempts, and the failed attempt of the step that fails once."""
    steps = _steps(c, fid)
    kinds = {s.get("type") for s in steps if isinstance(s, dict)}
    if not {"inline", "detached", "sleep"} <= kinds:
        raise RuntimeError(f"flow run {fid} has steps of types {sorted(map(str, kinds))}, "
                           "not inline, detached and sleep")
    flaky = None
    for s in steps:
        seq = s.get("seq")
        step = c.ok("get", f"/flow-runs/{fid}/steps/{seq}",
                    params={"includeAttempts": True, "stepKey": s.get("stepKey")})
        if s.get("name") == "fails_once" or s.get("stepKey") == "fails_once":
            flaky = step
    if flaky is None:
        raise RuntimeError(f"flow run {fid} has no fails_once step")
    failed = flaky.get("failedAttempts") or []
    if not failed:
        raise RuntimeError(f"step fails_once of flow run {fid} lists no failed attempt")
    c.ok("get", f"/flow-runs/{fid}/steps/{flaky['seq']}/attempts/{failed[0]['attempt']}",
         params={"stepKey": flaky.get("stepKey")})


def run(c, run_id: str) -> None:
    wname = name(run_id, "wfl")
    body = {
        "name": wname, "ownerId": c.owner, "region": "oregon", "runCommand": WORKFLOW_RUN_COMMAND,
        "autoDeployTrigger": "off",
        "buildConfig": {**WORKFLOW_BUILD, "buildCommand": "pip install -r requirements.txt"},
    }
    w = c.ok("post", "/workflows", json_body=body)
    wid, slug = (w.get("id"), w.get("slug")) if isinstance(w, dict) else (None, None)
    if not wid or not slug:
        raise RuntimeError(f"POST /workflows: no ID or slug in {w!r:.200}")
    c.ledger.add(wid, "workflow", f"/workflows/{wid}", wname, slug=slug)
    delete(c, f"/workflows/{wid}")

    c.ok("get", f"/workflows/{wid}")
    c.ok("get", "/workflows", params={"workflowID": [wid], "ownerId": [c.owner]})
    updated = c.ok("patch", f"/workflows/{wid}", json_body={
        "buildConfig": {**body["buildConfig"], "buildCommand": "pip install --no-cache-dir -r requirements.txt"}})
    if isinstance(updated, dict) and updated.get("slug") not in (None, slug):
        raise RuntimeError(f"PATCH /workflows/{wid} changed the slug from {slug} to {updated['slug']}")

    v = c.ok("post", "/workflowversions", json_body={"workflowId": wid, "commit": WORKFLOW_COMMIT})
    vid = v.get("id") if isinstance(v, dict) else None
    if not vid:
        raise RuntimeError(f"POST /workflowversions: no ID in {v!r:.200}")
    _wait_status(c, f"/workflowversions/{vid}", "ready", {"build_failed", "registration_failed"}, BUILD_TIMEOUT)
    c.ok("get", "/workflowversions", params={"workflowID": [wid], "ownerId": [c.owner]})

    tasks = c.ok("get", "/tasks", params={"workflowId": [wid]}) or []
    names = {}
    for t in tasks:
        task = t.get("task") if isinstance(t, dict) else None
        if isinstance(task, dict) and task.get("id"):
            names[task.get("name")] = task["id"]
    if not {"square", "wait"} <= set(names):
        raise RuntimeError(f"version {vid} registered tasks {sorted(map(str, names))}, not square and wait")
    c.ok("get", f"/tasks/{names['square']}")

    # A task run from start to result.
    sq = _start(c, "task", f"{slug}/square", [7])
    done = _poll(c, f"/task-runs/{sq}", lambda b: _status(b) in TASK_DONE, RUN_TIMEOUT)
    if _status(done) not in ("completed", "succeeded") or _results(done) != 49:
        raise RuntimeError(f"square(7) ended {_status(done)!r} with {done.get('results')!r}, not 49")
    done_square = _status(done)

    # A task run canceled while it runs.
    wt = _start(c, "task", f"{slug}/wait", [600])
    # Only a run seen running proves a running task can be canceled.
    _wait_status(c, f"/task-runs/{wt}", "running", TASK_DONE)
    c.ok("delete", f"/task-runs/{wt}")
    _wait_status(c, f"/task-runs/{wt}", "canceled", TASK_DONE)
    try_step("task-run event stream", lambda: _event_stream(c, {sq: done_square, wt: "canceled"}))

    # A flow run that gets a signal while it sleeps, then succeeds.
    fa = _start(c, "flow", f"{slug}/exercise", [5, "60s"])
    _wait_sleeping(c, fa)
    sig = c.ok("post", f"/flow-runs/{fa}/signals/{SIGNAL_CHANNEL}", json_body={"payload": {"runId": run_id}})
    if not isinstance(sig, dict) or sig.get("flowRunId") != fa or sig.get("channelName") != SIGNAL_CHANNEL:
        raise RuntimeError(f"POST /flow-runs/{fa}/signals/{SIGNAL_CHANNEL}: unexpected {sig!r:.200}")
    # The body is optional.
    try_step("signal without a body", lambda: c.ok("post", f"/flow-runs/{fa}/signals/{SIGNAL_CHANNEL}"))
    done = _poll(c, f"/flow-runs/{fa}", lambda b: _status(b) in FLOW_DONE, RUN_TIMEOUT)
    if _status(done) != "succeeded" or _results(done) != {"tries": 2, "squared": 25}:
        raise RuntimeError(f"exercise(5) ended {_status(done)!r} with {done.get('results')!r}, "
                           "not {'tries': 2, 'squared': 25}")
    _read_steps(c, fa)

    # A flow run canceled while it sleeps.
    fb = _start(c, "flow", f"{slug}/exercise", [2, "10m"])
    _wait_sleeping(c, fb)
    c.ok("delete", f"/flow-runs/{fb}")
    _wait_status(c, f"/flow-runs/{fb}", "canceled", FLOW_DONE)

    c.ok("get", "/task-runs", params={"workflowId": [wid], "ownerId": [c.owner]})
    c.ok("get", "/task-runs", params={"rootTaskRunId": [fa]})
    c.ok("get", "/flow-runs", params={"workflowId": [wid], "ownerId": [c.owner]})

"""Where recordings live and which one is the latest. No dependencies, so check.py and
replay_python.py can use it without lib.py's httpx."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "conformance" / "out"

# record.py writes this into every recording's folder; sweep folders (`sweep-<time>`) don't have one.
RUN_MARKER = "run.json"


def _started(p: Path) -> str:
    if (p / RUN_MARKER).exists():
        return json.loads((p / RUN_MARKER).read_text()).get("started", "")
    first = (p / "exchanges.jsonl").read_text().split("\n", 1)[0]
    return json.loads(first).get("at", "") if first.strip() else ""


def recordings(out: Path = OUT) -> list[Path]:
    """Recording folders, oldest first by when they started (not by folder name: `sweep-…` sorts
    after every timestamp). A folder from before the marker existed counts if it has exchanges
    and isn't a sweep's."""
    if not out.is_dir():
        return []
    runs = [p for p in out.iterdir() if p.is_dir() and (p / "exchanges.jsonl").exists()
            and ((p / RUN_MARKER).exists() or not p.name.startswith("sweep-"))]
    return sorted(runs, key=lambda p: (_started(p), p.name))


def latest_recording(out: Path = OUT) -> Path:
    runs = recordings(out)
    if not runs:
        sys.exit(f"no recorded runs under {out} (sweep folders don't count)")
    return runs[-1]

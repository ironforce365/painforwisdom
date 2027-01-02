"""Where a run got its inputs, and what each content type made of them
(spec 2027-01-01-activity-source 7.1). Reads the run's files only; whatever is missing or broken is said, not raised."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from pipeline.activity import decisions, inputs, short
from pipeline.ui import runs

WINDOW_KEYS = ("id", "kind", "label", "start_s", "end_s")
NOT_COLLECTED = "This run has not collected the inputs of its activity."
UNREADABLE = "The inputs of this run's activity (activity/inputs.json) cannot be read."
BAD_RECORD = "its record cannot be read"


def _read(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _inputs(rd: Path) -> tuple[Optional[dict], Optional[str]]:
    """(inputs.json, why it cannot be shown)."""
    path = rd / "activity" / "inputs.json"
    if not path.is_file():
        return None, NOT_COLLECTED
    try:
        return inputs.load(path), None
    except (OSError, ValueError):
        return None, UNREADABLE


def _chosen(selection: dict) -> list[dict]:
    """The chosen parts as run.json names them, for a run that has not collected its inputs."""
    if selection.get("whole"):
        return [{"id": "whole", "kind": "whole", "label": "Whole activity", "start_s": None, "end_s": None}]
    window = selection.get("window")
    custom = [{"id": "custom", "kind": "custom", "label": "Custom window", **window}] if isinstance(window, dict) else []
    return [{k: s.get(k) for k in WINDOW_KEYS} for s in [*(selection.get("segments") or []), *custom] if isinstance(s, dict)]


def _activity(rd: Path, rec: dict, data: Optional[dict]) -> dict:
    """Never its page addresses: nothing on a screen links to the activity."""
    chosen = rec["activity"] or _read(rd / "activity" / "selection.json")
    chosen = chosen if isinstance(chosen, dict) else {}
    known = data["activity"] if data else chosen
    selection = data["selection"] if data else chosen
    return {**{k: known.get(k) for k in ("title", "date", "page_public")}, "whole": bool(selection.get("whole")),
            "windows": [{k: w[k] for k in WINDOW_KEYS} for w in data["selection"]["windows"]] if data else _chosen(chosen)}


def _decision(rd: Path, stage: str) -> Optional[dict]:
    path = decisions.path_for(rd, stage)
    if not path.is_file():
        return None
    record = _read(path)
    try:
        return {"stage": stage, "content": record["content"], "decision": record["decision"], "reason": record["reason"],
                "complete": record["complete"], "source": record["source"],
                "inputs": [{k: i[k] for k in ("id", "used", "reason")} for i in record["inputs"]],
                "rejected": [{k: r[k] for k in ("id", "reason")} for r in record["rejected"]]}
    except (KeyError, TypeError):
        return {"stage": stage, "content": decisions.CONTENT[stage], "decision": None, "reason": BAD_RECORD,
                "complete": False, "source": None, "inputs": [], "rejected": []}


def view(rd: Path) -> dict:
    """`source` for every run; the lists are empty without an activity. Skipped outputs come first."""
    rec = runs._record(rd, None)
    path = rec["input"].get("path")
    source = {"kind": rec["input"].get("kind"), "name": Path(path).name if isinstance(path, str) and path else None,
              "activity": None, "video": None}
    if not short.is_activity_dir(rd):
        return {"source": source, "inputs": [], "media": [], "decisions": [], "problem": None}
    data, problem = _inputs(rd)
    video = data["video"] if data else None
    source |= {"activity": _activity(rd, rec, data),
               "video": {k: video[k] for k in ("timing", "reason", "start_offset_s", "duration_s")} if video else None}
    found = [d for stage in decisions.CONTENT if (d := _decision(rd, stage))]
    return {"source": source, "inputs": data["inputs"] if data else [], "media": data["media"] if data else [],
            "decisions": sorted(found, key=lambda d: d["decision"] != "skip"), "problem": problem}

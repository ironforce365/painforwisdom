"""Stage 4c — extract a featured image from the source video.

Parallel branch from ``extract``. Writes the JPEG into the run directory at
``langgraph/wordpress-draft/featured.jpg`` so the WordPress draft node can
pick it up without re-deriving the path. The uncropped candidate frames stay
next to it in ``frames/`` for the console's picture editor.

Skip rules:
  - ``validator_verdict == "FAIL"`` (defensive; validator runs later but
    backfill or retries may re-execute this node with verdict already set).
  - ``video_path`` missing or file not found — common in backfill / test
    modes where the pipeline replays from a transcript.

Failures inside the extractor (ffmpeg missing, OpenCV missing, malformed
video) are caught and reported via ``image_extraction_failed=True``; the
WordPress node must tolerate a missing image.

In an activity run (spec 2027-01-01-activity-source 5.4) the candidates are the
selection's photos and frames of its video or clips, and a decision record says
why each photo was or was not chosen. No video is needed.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from pipeline.activity import decisions, inputs
from pipeline.contracts import assert_inputs
from pipeline.image_extractor import (
    FRAMES_DIR,
    FrameCandidate,
    ImageExtractionError,
    NoCandidatesError,
    pick_and_resize_best,
    pick_from_activity,
)
from pipeline.runtime import append_metric, run_telemetry_path
from pipeline.state import State


def _write_marker(out_dir: Path, name: str, body: str) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / name).write_text(body)


TEXT_UNUSED = "the picture is chosen by how it looks, not by a text"


def _not_chosen(best: FrameCandidate, other: FrameCandidate) -> str:
    return ("a candidate, but the chosen picture shows a face" if best.face and not other.face
            else "a candidate, but another one scored higher")


def _record(run_dir: Path, data: Dict[str, Any], best: FrameCandidate, candidates: Sequence[FrameCandidate],
            rejected: List[Dict[str, str]]) -> None:
    """Every photo and video with why it is or is not the picture. The one input used is the chosen photo's."""
    why = {r["id"]: r["reason"] for r in rejected}
    for c in candidates:
        why.setdefault(c.origin, _not_chosen(best, c))
    kind = "photo" if any(m["id"] == best.origin and m["kind"] == "photo" for m in data["media"]) else "video frame"
    chosen = f"the best-scoring {kind}{' with a face' if best.face else ''} among {len(candidates)} candidates"
    why[best.origin] = chosen
    rows = [{"id": i["id"], "used": i["kind"] == "photo" and i["media"] == best.origin,
             "reason": why.get(i["media"] or "", TEXT_UNUSED) if i["kind"] == "photo" else TEXT_UNUSED}
            for i in data["inputs"]]
    decisions.record(run_dir, "extract_image", decisions.CONTENT["extract_image"],
                     {"decision": "use", "reason": chosen, "inputs": rows}, data, decision="use", source=best.origin,
                     rejected=[{"id": i, "reason": r} for i, r in why.items() if i != best.origin])


def _activity_picture(state: State, data: Dict[str, Any], t0: float) -> Dict[str, Any]:
    run_dir = Path(state["run_dir"])
    out_dir = run_dir / "wordpress-draft"
    telemetry = run_telemetry_path(state["run_dir"])
    reason: Optional[str] = "validator FAIL" if state.get("validator_verdict") == "FAIL" else None
    marker = "IMAGE_SKIPPED.md"
    rejected: List[Dict[str, str]] = []
    if reason is None:
        try:
            best, candidates, rejected = pick_from_activity(run_dir, data, out_dir / "featured.jpg")
        except NoCandidatesError as exc:
            reason, rejected = str(exc), exc.rejected
        except Exception as exc:  # noqa: BLE001 - as below; the message of an unknown error may hold a path
            reason, marker = f"crash: {type(exc).__name__}", "IMAGE_EXTRACTION_FAILED.md"
        else:
            _record(run_dir, data, best, candidates, rejected)
            duration = time.time() - t0
            photos = {m["id"] for m in data["media"] if m["kind"] == "photo"}
            append_metric(
                telemetry, "extract-image", duration_s=round(duration, 2), score=round(best.score, 2),
                candidates=len(candidates), photos=sum(c.origin in photos for c in candidates),
                face_found=any(c.face for c in candidates),
                frames_bytes=sum(f.stat().st_size for f in (out_dir / FRAMES_DIR).iterdir()),
                path=str(out_dir / "featured.jpg"))
            print(f"[extract-image] done {duration:.1f}s candidates={len(candidates)} rejected={len(rejected)}")
            return {"featured_image_path": str(out_dir / "featured.jpg"), "featured_image_score": float(best.score),
                    "image_extraction_failed": False}
    decisions.record_skip(run_dir, "extract_image", decisions.CONTENT["extract_image"], reason, data,
                          rejected=rejected)
    _write_marker(out_dir, marker, f"No picture: {reason}\n")
    append_metric(telemetry, "extract-image", duration_s=round(time.time() - t0, 2), skipped=True, reason=reason)
    print("[extract-image] no picture, see the decision record")
    return {"image_extraction_failed": True}


def node_extract_image(state: State) -> Dict[str, Any]:
    assert_inputs("extract_image", state)
    t0 = time.time()
    print("[extract-image] start")

    run_dir = Path(state["run_dir"])
    out_dir = run_dir / "wordpress-draft"
    out_dir.mkdir(parents=True, exist_ok=True)

    activity = inputs.for_run(state)
    if activity:
        return _activity_picture(state, activity, t0)

    if state.get("validator_verdict") == "FAIL":
        _write_marker(
            out_dir,
            "IMAGE_SKIPPED.md",
            "Image extraction skipped: validator_verdict=FAIL\n",
        )
        print("[extract-image] skipped (validator FAIL)")
        return {"image_extraction_failed": True}

    video_path_str = state.get("video_path", "")
    if not video_path_str or not Path(video_path_str).is_file():
        _write_marker(
            out_dir,
            "IMAGE_SKIPPED.md",
            f"Image extraction skipped: video_path missing or not a file (got {video_path_str!r}).\n",
        )
        print("[extract-image] skipped (no video)")
        return {"image_extraction_failed": True}

    video_path = Path(video_path_str)
    out_path = out_dir / "featured.jpg"

    try:
        result_path, score, candidates = pick_and_resize_best(video_path, out_path)
    except ImageExtractionError as exc:
        _write_marker(
            out_dir,
            "IMAGE_EXTRACTION_FAILED.md",
            f"Image extraction failed: {type(exc).__name__}: {exc}\n",
        )
        duration = time.time() - t0
        append_metric(
            run_telemetry_path(state["run_dir"]),
            "extract-image",
            duration_s=round(duration, 2),
            error=f"{type(exc).__name__}: {exc}",
        )
        print(f"[extract-image] failed {duration:.1f}s: {exc}")
        return {"image_extraction_failed": True}
    except Exception as exc:  # noqa: BLE001 — last-resort safety net
        _write_marker(
            out_dir,
            "IMAGE_EXTRACTION_FAILED.md",
            f"Image extraction crashed: {type(exc).__name__}: {exc}\n",
        )
        duration = time.time() - t0
        append_metric(
            run_telemetry_path(state["run_dir"]),
            "extract-image",
            duration_s=round(duration, 2),
            error=f"crash:{type(exc).__name__}: {exc}",
        )
        print(f"[extract-image] crash {duration:.1f}s: {exc}")
        return {"image_extraction_failed": True}

    duration = time.time() - t0
    append_metric(
        run_telemetry_path(state["run_dir"]),
        "extract-image",
        duration_s=round(duration, 2),
        score=round(score, 2),
        candidates=len(candidates),
        face_found=any(c.face for c in candidates),
        frames_bytes=sum(f.stat().st_size for f in (out_dir / FRAMES_DIR).iterdir()),
        path=str(result_path),
    )
    print(f"[extract-image] done {duration:.1f}s score={score:.1f} path={result_path}")
    return {
        "featured_image_path": str(result_path),
        "featured_image_score": float(score),
        "image_extraction_failed": False,
    }

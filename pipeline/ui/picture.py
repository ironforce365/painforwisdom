"""The blog post's picture: a run's candidate frames and the operator's edit
(spec 2026-12-20-post-picture-editor section 4). `publish.py` owns when an edit may be written; this module how."""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Optional

from pipeline import framing, image_extractor
from pipeline.activity import short

ROLE = "featured_image"
TARGET = "blog"
EDITED = "featured-edited.jpg"  # outside frames/ (a replay rebuilds that), and not matched by featured.*
ACTIVE_REASON = "the run is still active"

_jobs: set[Path] = set()  # run folders whose frames are being extracted
_failed: dict[Path, str] = {}  # why the last extraction gave no frames, until one request has reported it
_lock = threading.Lock()


class PictureError(ValueError):
    """The edit cannot be made from this run's frames: nothing was written."""


# --- candidate frames ----------------------------------------------------------------


def frames_dir(rd: Path) -> Path:
    return rd / "wordpress-draft" / "frames"


def _usable(folder: Path, frame: Any) -> bool:
    """A listed frame with a plain file name (never a path) whose file is there."""
    if not isinstance(frame, dict):
        return False
    name = frame.get("file")
    return (isinstance(name, str) and name not in {"", ".", ".."} and Path(name).name == name
            and all(type(frame.get(k)) is int for k in ("width", "height"))
            and isinstance(frame.get("timestamp_s"), (int, float)) and (folder / name).is_file())


def manifest(rd: Path) -> Optional[dict]:
    """frames.json, only while every frame it lists is there. Never extracts."""
    folder = frames_dir(rd)
    try:
        data = json.loads((folder / "frames.json").read_text())
    except (OSError, ValueError):
        return None
    frames = data.get("frames") if isinstance(data, dict) else None
    if not isinstance(frames, list) or not frames or not all(_usable(folder, f) for f in frames):
        return None
    return data


def _listed(data: Optional[dict], name: Any) -> Optional[dict]:
    return next((f for f in (data or {}).get("frames", []) if f["file"] == name), None)


def frame_file(rd: Path, name: str) -> Optional[Path]:
    """The file of a frame the manifest lists; any other name is unknown."""
    frame = _listed(manifest(rd), name)
    return frames_dir(rd) / frame["file"] if frame else None


def _extract(rd: Path, video: Optional[Path]) -> Optional[str]:
    """Why there are still no frames, or None once there are."""
    try:
        got = image_extractor.ensure_candidates(rd, video)
    except Exception as exc:  # noqa: BLE001 - a background thread has nobody to raise to
        return f"frames could not be extracted: {exc}"
    if isinstance(got, str):
        return got
    return None if manifest(rd) else "frames could not be extracted: the frames folder is incomplete"


def _extract_job(rd: Path, video: Optional[Path]) -> None:
    reason = _extract(rd, video)
    with _lock:
        _jobs.discard(rd)
        if reason is not None:
            _failed[rd] = reason


def extracting(rd: Path) -> bool:
    """An extraction writes under the run's folder right now."""
    with _lock:
        return rd.resolve() in _jobs


def state(rd: Path, video: Optional[Path], active: bool) -> dict:
    """ready, extracting or unavailable. Starts one extraction per run when its frames are gone and its video is not;
    an activity run has its own photos and clips to start from, with or without a video.

    A failed extraction is reported once; asking again after that retries it."""
    rd = rd.resolve()
    with _lock:
        if rd in _jobs:
            return {"state": "extracting"}
        reason = _failed.pop(rd, None)
    data = manifest(rd)
    if data is None and reason is None:
        if active:
            reason = ACTIVE_REASON
        elif (video is not None and video.is_file()) or short.is_activity_dir(rd):
            with _lock:
                started = rd not in _jobs
                _jobs.add(rd)
            if started:
                threading.Thread(target=_extract_job, args=(rd, video), daemon=True).start()
            return {"state": "extracting"}
        else:  # nothing to extract from: the answer is a reason, at once
            reason = _extract(rd, video)
            data = manifest(rd)
    if data is not None:
        return {"state": "ready", "frames": data}
    return {"state": "unavailable", "reason": reason}


# --- the edit ------------------------------------------------------------------------


def automatic_file(rd: Path) -> Optional[Path]:
    """The picture the run chose."""
    return next((p.resolve() for p in sorted((rd / "wordpress-draft").glob("featured.*"))), None)


def current(pkg: Optional[dict]) -> Optional[dict]:
    """The edit the package holds, or None: the picture is the automatic one."""
    return next((a["edit"] for a in (pkg or {}).get("assets", []) if a.get("role") == ROLE and "edit" in a), None)


def _with(assets: list[dict], picture: Optional[dict]) -> list[dict]:
    """`assets` with its picture replaced where it stands, added when there was none, or removed."""
    at = next((i for i, a in enumerate(assets) if a.get("role") == ROLE), len(assets))
    return [*assets[:at], *([picture] if picture else []), *(a for a in assets[at:] if a.get("role") != ROLE)]


def apply(rd: Path, target: str, assets: list[dict], image: Any) -> list[dict]:
    """The package's assets after `image`: {"frame", "rect"} or {"automatic": true}.

    Renders the edited file, so call it under the package lock and after the version check. Raises PictureError
    before anything is written."""
    if target != TARGET:
        raise PictureError(f"image: only the {TARGET} post's picture can be edited")
    if isinstance(image, dict) and set(image) == {"automatic"} and image["automatic"] is True:
        automatic = automatic_file(rd)
        return _with(assets, {"role": ROLE, "path": str(automatic)} if automatic else None)
    if not isinstance(image, dict) or set(image) != {"frame", "rect"}:
        raise PictureError('image: must be {"frame", "rect"} or {"automatic": true}')
    frame = _listed(manifest(rd), image["frame"])
    if frame is None:
        raise PictureError(f"image: {image['frame']!r} is not one of this run's frames")
    rect = image["rect"]
    if not framing.valid_rect(frame["width"], frame["height"], rect):
        raise PictureError(f"image: the crop {rect} is not allowed on a {frame['width']}x{frame['height']} frame")
    edited = (rd / "wordpress-draft").resolve() / EDITED
    try:
        framing.render(frames_dir(rd) / frame["file"], rect, edited)
    except ValueError as exc:  # the file is not the picture the manifest describes
        raise PictureError(f"image: {exc}") from exc
    return _with(assets, {"role": ROLE, "path": str(edited),
                          "edit": {"frame": frame["file"], "timestamp_s": frame["timestamp_s"], "rect": rect}})

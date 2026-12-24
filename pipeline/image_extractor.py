"""Smart frame extraction for WordPress featured images.

Strategy:
  1. Probe video duration via ``ffprobe``.
  2. Sample N timestamps in a band around the midpoint
     (default: 10 samples in [midpoint - 20%, midpoint + 20%]).
  3. Extract each candidate frame via ``ffmpeg -ss <ts> -vframes 1``.
  4. Score each frame on Laplacian variance (focus) plus a brightness term
     that penalises over/under-exposed frames.
  5. Keep every candidate, uncropped, in ``frames/`` next to the picture, with
     its scores, its face and its automatic crop in ``frames/frames.json``.
  6. Pick the best frame that shows a face, else the best frame, and render its
     automatic crop (``pipeline/framing.py``) as the 1200x630 picture.

``ensure_candidates`` gives the console the stored candidates of a run, and
extracts them again for a run that has none.

Hard requirements on the host:
  - ``ffmpeg`` and ``ffprobe`` binaries on PATH.
  - ``opencv-python-headless`` and ``numpy`` Python packages.

The node wraps this module in a try/except so a missing dep degrades the
pipeline to "no featured image" rather than failing the run.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from pipeline import framing

FRAMES_DIR = "frames"
MANIFEST = "frames.json"
MANIFEST_SCHEMA = 1
DETECTOR = "haar-opencv"
MAX_FRAMES = 10
MAX_SHORT_EDGE = 1080
FRAME_JPEG_QUALITY = 90


@dataclass
class FrameCandidate:
    timestamp_s: float
    path: Path
    score: float
    focus: float
    brightness_term: float
    width: int
    height: int
    face: Optional[framing.Rect]


class ImageExtractionError(RuntimeError):
    """Raised when ffmpeg, ffprobe, OpenCV, or numpy are unavailable or fail."""


def _require_ffmpeg() -> None:
    for binary in ("ffmpeg", "ffprobe"):
        try:
            subprocess.run(
                [binary, "-version"],
                check=True,
                capture_output=True,
                timeout=10,
            )
        except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            raise ImageExtractionError(
                f"{binary} not available on PATH. Install via: apt install ffmpeg"
            ) from exc


def get_duration_seconds(video_path: Path) -> float:
    """Return the duration of the video in seconds (ffprobe)."""
    _require_ffmpeg()
    result = subprocess.run(
        [
            "ffprobe",
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "json",
            str(video_path),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    payload = json.loads(result.stdout)
    duration_str = payload.get("format", {}).get("duration", "0")
    return float(duration_str)


def sample_candidate_timestamps(
    duration: float,
    *,
    samples: int = 10,
    center: float = 0.5,
    spread: float = 0.2,
) -> List[float]:
    """Return ``samples`` evenly spaced timestamps in
    ``[duration * (center - spread), duration * (center + spread)]``.

    Clamps to ``[0.1, duration - 0.1]`` so ffmpeg always has a real frame.
    """
    if duration <= 0:
        return []
    start = max(0.1, duration * (center - spread))
    end = min(duration - 0.1, duration * (center + spread))
    if end <= start:
        return [duration * center]
    if samples <= 1:
        return [(start + end) / 2.0]
    step = (end - start) / (samples - 1)
    return [start + i * step for i in range(samples)]


def extract_frame(video_path: Path, ts_seconds: float, out_path: Path) -> Path:
    """Extract a single frame at ``ts_seconds`` to ``out_path`` as JPEG."""
    _require_ffmpeg()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-ss", f"{ts_seconds:.3f}",
            "-i", str(video_path),
            "-vframes", "1",
            "-q:v", "2",
            str(out_path),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return out_path


def _score_components(frame_path: Path) -> Tuple[float, float, float]:
    """Return (focus, brightness_term, combined_score) for a JPEG path.

    focus            = Laplacian variance — higher means sharper edges.
    brightness_term  = inverted distance from the well-exposed band
                       [60, 195] on the 0..255 mean-grayscale axis. 1.0
                       inside the band; falls off toward 0.0 at extremes.
    combined_score   = focus * brightness_term so a perfectly sharp but
                       black/white frame still loses to a slightly softer,
                       well-exposed one.
    """
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
    except ImportError as exc:  # pragma: no cover — surfaced via ImageExtractionError
        raise ImageExtractionError(
            "OpenCV / numpy not installed. Install via: "
            "pip install opencv-python-headless numpy"
        ) from exc

    image = cv2.imread(str(frame_path), cv2.IMREAD_COLOR)
    if image is None:
        return (0.0, 0.0, 0.0)
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    focus = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    mean_brightness = float(np.mean(gray))
    lo, hi = 60.0, 195.0
    if lo <= mean_brightness <= hi:
        brightness_term = 1.0
    else:
        distance = lo - mean_brightness if mean_brightness < lo else mean_brightness - hi
        falloff = max(0.0, 1.0 - (distance / 60.0))
        brightness_term = falloff
    combined = focus * brightness_term
    return (focus, brightness_term, combined)


def score_frame(path: Path) -> float:
    """Public wrapper — combined Laplacian-variance * brightness-term score."""
    return _score_components(path)[2]


def _center_crop_resize(src: Path, dst: Path, size: Tuple[int, int]) -> Path:
    """Center-crop the source image to the target aspect ratio, then resize.

    The crop preserves the centre of the frame, which is where Gonzalo
    typically is when filming a video log.
    """
    try:
        import cv2  # type: ignore
    except ImportError as exc:  # pragma: no cover
        raise ImageExtractionError(
            "OpenCV not installed. Install via: pip install opencv-python-headless"
        ) from exc

    image = cv2.imread(str(src), cv2.IMREAD_COLOR)
    if image is None:
        raise ImageExtractionError(f"Failed to read frame {src}")

    target_w, target_h = size
    target_aspect = target_w / target_h
    h, w = image.shape[:2]
    src_aspect = w / h

    if src_aspect > target_aspect:
        # Source is wider — crop sides.
        new_w = int(h * target_aspect)
        x0 = max(0, (w - new_w) // 2)
        cropped = image[:, x0 : x0 + new_w]
    else:
        # Source is taller — crop top/bottom.
        new_h = int(w / target_aspect)
        y0 = max(0, (h - new_h) // 2)
        cropped = image[y0 : y0 + new_h, :]

    resized = cv2.resize(cropped, (target_w, target_h), interpolation=cv2.INTER_AREA)
    dst.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(dst), resized, [cv2.IMWRITE_JPEG_QUALITY, 88])
    return dst


def _store_frame(src: Path, dst: Path) -> Optional[Tuple[int, int, Optional[framing.Rect]]]:
    """Write ``src`` to ``dst`` in its stored size; return (width, height, face), None if unreadable.

    The face is looked for in the picture as stored, so its box is in stored pixels.
    """
    import cv2  # type: ignore

    image = cv2.imread(str(src), cv2.IMREAD_COLOR)
    if image is None:
        return None
    height, width = image.shape[:2]
    scale = MAX_SHORT_EDGE / min(width, height)
    if scale < 1.0:
        width, height = round(width * scale), round(height * scale)
        image = cv2.resize(image, (width, height), interpolation=cv2.INTER_AREA)
    if not cv2.imwrite(str(dst), image, [cv2.IMWRITE_JPEG_QUALITY, FRAME_JPEG_QUALITY]):
        raise ImageExtractionError(f"Failed to write frame {dst}")
    return width, height, framing.detect_face(image)


def _choose(candidates: List[FrameCandidate]) -> FrameCandidate:
    """The best-scoring candidate with a face, else the best-scoring one."""
    return max([c for c in candidates if c.face] or candidates, key=lambda c: c.score)


def _manifest(candidates: List[FrameCandidate], source: str) -> Dict[str, Any]:
    return {
        "schema": MANIFEST_SCHEMA,
        "source": source,
        "detector": DETECTOR,
        "chosen": _choose(candidates).path.name,
        "frames": [
            {
                "file": c.path.name,
                "timestamp_s": c.timestamp_s,
                "score": c.score,
                "focus": c.focus,
                "brightness_term": c.brightness_term,
                "width": c.width,
                "height": c.height,
                "face": c.face,
                "auto_rect": framing.auto_rect(c.width, c.height, c.face),
            }
            for c in candidates
        ],
    }


def _extract_candidates(
    video_path: Path, frames_dir: Path, *, samples: int, source: str
) -> List[FrameCandidate]:
    """Sample, score and store the candidates of a video as the new ``frames_dir``.

    The folder is built aside and swapped in when complete: a failure leaves the
    previous one as it was, and no frame of an earlier run survives a success.
    """
    _require_ffmpeg()
    duration = get_duration_seconds(video_path)
    if duration <= 0:
        raise ImageExtractionError(f"Could not determine duration for {video_path}")

    timestamps = sample_candidate_timestamps(duration, samples=min(samples, MAX_FRAMES))
    if not timestamps:
        raise ImageExtractionError(f"No candidate timestamps for {video_path}")

    building = frames_dir.with_name(f"{frames_dir.name}.tmp")
    shutil.rmtree(building, ignore_errors=True)  # left by a killed run
    building.mkdir(parents=True)
    candidates: List[FrameCandidate] = []
    try:
        with tempfile.TemporaryDirectory(prefix="painforwisdom_frames_") as tmp:
            for i, ts in enumerate(timestamps):
                name = f"frame_{i:02d}.jpg"
                raw = Path(tmp) / name
                try:
                    extract_frame(video_path, ts, raw)
                except subprocess.CalledProcessError:
                    continue
                focus, brightness_term, score = _score_components(raw)
                stored = _store_frame(raw, building / name)
                if stored is None:  # ffmpeg can exit 0 without writing a frame
                    continue
                width, height, face = stored
                candidates.append(
                    FrameCandidate(
                        timestamp_s=ts,
                        path=frames_dir / name,
                        score=score,
                        focus=focus,
                        brightness_term=brightness_term,
                        width=width,
                        height=height,
                        face=face,
                    )
                )

        if not candidates:
            raise ImageExtractionError(f"No frames could be scored for {video_path}")

        (building / MANIFEST).write_text(json.dumps(_manifest(candidates, source), indent=2))
        if frames_dir.exists():
            shutil.rmtree(frames_dir)
        os.replace(building, frames_dir)
    finally:
        shutil.rmtree(building, ignore_errors=True)
    return candidates


def pick_and_resize_best(
    video_path: Path,
    out_path: Path,
    *,
    size: Tuple[int, int] = (framing.OUT_W, framing.OUT_H),
    samples: int = MAX_FRAMES,
) -> Tuple[Path, float, List[FrameCandidate]]:
    """End-to-end: probe, sample, score, crop. Returns (out_path, chosen_score, all_candidates).

    The candidates stay in ``out_path.parent / "frames"`` (at most ``MAX_FRAMES``). The
    crop follows the face at the default size only; another ``size`` has another aspect,
    which ``framing`` does not know, and keeps the plain centre crop.

    Raises ``ImageExtractionError`` if any stage fails. Caller is responsible
    for catching this and degrading gracefully (e.g. "no featured image").
    """
    candidates = _extract_candidates(
        video_path, out_path.parent / FRAMES_DIR, samples=samples, source="pipeline"
    )
    best = _choose(candidates)
    if size == (framing.OUT_W, framing.OUT_H):
        framing.render(best.path, framing.auto_rect(best.width, best.height, best.face), out_path)
    else:
        _center_crop_resize(best.path, out_path, size)
    return out_path, best.score, candidates


def _stored_manifest(frames_dir: Path) -> Optional[Dict[str, Any]]:
    """The manifest in ``frames_dir`` when it is readable and every frame it lists is there."""
    try:
        manifest = json.loads((frames_dir / MANIFEST).read_text())
        files = [frames_dir / frame["file"] for frame in manifest["frames"]]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return manifest if files and all(path.is_file() for path in files) else None


def _describe(exc: Exception) -> str:
    """A failed command as its own last error line, not as the command line Python quotes."""
    if isinstance(exc, subprocess.CalledProcessError):
        lines = str(exc.stderr or "").splitlines()
        last = next((line.strip() for line in reversed(lines) if line.strip()), "it failed")
        return f"{exc.cmd[0]}: {last}"
    return str(exc) or type(exc).__name__


def ensure_candidates(run_dir: Path, video: Optional[Path]) -> Dict[str, Any] | str:
    """The run's candidate frames (the ``frames.json`` manifest), or why there are none.

    Stored candidates are returned as they are; a run without them gets them extracted
    from ``video`` again. Only ``frames/`` is written: never the picture, never a package.
    """
    frames_dir = run_dir / "wordpress-draft" / FRAMES_DIR
    stored = _stored_manifest(frames_dir)
    if stored is not None:
        return stored
    if video is None:
        return "this run has no video"
    if not video.is_file():
        return f"the run's video {video.name} no longer exists"
    try:
        _extract_candidates(video, frames_dir, samples=MAX_FRAMES, source="reextracted")
        return json.loads((frames_dir / MANIFEST).read_text())
    except Exception as exc:  # noqa: BLE001 — the caller shows the reason, whatever failed
        return f"frames could not be extracted: {_describe(exc)}"

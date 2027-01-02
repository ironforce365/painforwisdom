"""The post picture of an activity run from real videos (spec 2027-01-01-activity-source 5.4)."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict

import cv2
import numpy as np
import pytest

from activity_run import clip, inputs_json, phone_photo, photo, video, write_run
from pipeline import image_extractor
from pipeline.activity import decisions
from pipeline.nodes.extract_image import node_extract_image

pytestmark = pytest.mark.integration


def make_video(path: Path, colours: str, seconds: float = 3) -> Path:
    """One colour after another, with moving detail on top so that a frame has something to score."""
    path.parent.mkdir(parents=True, exist_ok=True)
    parts = "".join(f"color=c={c}:s=320x240:r=10:d={seconds},noise=alls=12:allf=t[c{i}];" for i, c in enumerate(colours.split()))
    names = "".join(f"[c{i}]" for i in range(len(colours.split())))
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-filter_complex", f"{parts}{names}concat=n={len(colours.split())}[v]",
                    "-map", "[v]", "-pix_fmt", "yuv420p", "-metadata", "location=-01.0342-004.0850/", str(path)],
                   check=True, capture_output=True)
    return path


def main_colour(path: Path) -> str:
    return "blue green red".split()[int(np.argmax(cv2.imread(str(path)).reshape(-1, 3).mean(axis=0)))]


def media(run_dir: Path, name: str) -> Path:
    return run_dir / "activity" / "media" / name


def frames(run_dir: Path) -> Dict[str, Any]:
    return json.loads((run_dir / "wordpress-draft" / "frames" / "frames.json").read_text())


def colours(run_dir: Path) -> list:
    return [main_colour(run_dir / "wordpress-draft" / "frames" / f["file"]) for f in frames(run_dir)["frames"]]


def rebuilt(run_dir: Path, raw: Path | None) -> Dict[str, Any]:
    shutil.rmtree(run_dir / "wordpress-draft" / "frames")
    got = image_extractor.ensure_candidates(run_dir, raw)
    assert isinstance(got, dict), got
    return got


def test_clips_only(tmp_path):
    make_video(media(tmp_path, "M1.mp4"), "red")
    make_video(media(tmp_path, "M2.mp4"), "blue")
    media(tmp_path, "M3.mp4").write_bytes(b"no video")
    out = node_extract_image(write_run(tmp_path, inputs_json([clip(1), clip(2), clip(3)])))  # type: ignore[arg-type]
    assert cv2.imread(out["featured_image_path"]).shape == (630, 1200, 3)
    assert colours(tmp_path) == ["red"] * 5 + ["blue"] * 5
    record = json.loads(decisions.path_for(tmp_path, "extract_image").read_text())
    assert record["source"] in ("M1", "M2") and {"id": "M3", "reason": "the clip cannot be read"} in record["rejected"]
    before = frames(tmp_path)
    assert rebuilt(tmp_path, None) == {**before, "source": "reextracted"}


def test_photos_first_then_frames_of_the_chosen_window_and_a_rebuild_keeps_both(tmp_path):
    raw = make_video(tmp_path / "in" / "own.mp4", "red green blue")
    image = np.full((240, 320, 3), (30, 30, 200), np.uint8)
    image[::8] = 20
    ok, jpeg = cv2.imencode(".jpg", image)
    for n in (1, 2):
        media(tmp_path, f"M{n}.jpg").parent.mkdir(parents=True, exist_ok=True)
        media(tmp_path, f"M{n}.jpg").write_bytes(phone_photo(jpeg.tobytes(), 1))
    data = inputs_json([photo(1, 700), photo(2, 800)], video(str(raw), cuts=[(3.2, 5.8)], length=9))
    node_extract_image(write_run(tmp_path, data))  # type: ignore[arg-type]
    found = frames(tmp_path)
    assert colours(tmp_path) == ["red"] * 2 + ["green"] * 8  # only from inside the window
    assert {f["timestamp_s"] for f in found["frames"][:2]} == {700.0, 800.0}
    assert all(3.2 <= f["timestamp_s"] <= 5.8 for f in found["frames"][2:])
    assert rebuilt(tmp_path, raw) == {**found, "source": "reextracted"} and colours(tmp_path) == ["red"] * 2 + ["green"] * 8
    for path in (tmp_path / "wordpress-draft").rglob("*.jpg"):
        assert b"Exif" not in path.read_bytes() and b"-01.0342" not in path.read_bytes()

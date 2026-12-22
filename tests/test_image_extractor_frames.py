"""Stored candidate frames and the face-aware automatic picture (ffmpeg, OpenCV).

The portrait video is built here from the committed licence-free photo; every other
video is an ffmpeg test pattern. ``detect_face`` is replaced where a test needs to say
which frame has a face.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
import pytest

from pipeline import framing, image_extractor
from pipeline.image_extractor import _center_crop_resize, ensure_candidates, pick_and_resize_best
from pipeline.nodes.extract_image import node_extract_image

pytestmark = pytest.mark.integration

FACE_PHOTO = Path(__file__).parent / "fixtures" / "face_portrait.jpg"
PHOTO_X, PHOTO_Y = 28, 40  # where the photo sits in the 1080x1920 portrait frame
EYES_AND_MOUTH = ((556, 286), (641, 284), (601, 375))  # in photo pixels, measured by eye

Rect = Dict[str, int]


def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-y", *args], check=True, capture_output=True)


def pattern_video(path: Path, size: str, seconds: float = 3) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg("-f", "lavfi", "-i", f"testsrc2=size={size}:rate=10:duration={seconds}", "-pix_fmt", "yuv420p", str(path))
    return path


def build_portrait_video(path: Path) -> Path:
    """1080x1920, 6 s: the photo at the top, its face in the upper third, over a gradient."""
    rows = np.linspace(60, 150, 1920, dtype=np.uint8)
    background = np.repeat(np.repeat(rows[:, None, None], 1080, axis=1), 3, axis=2)
    png = path.with_suffix(".png")
    assert cv2.imwrite(str(png), background)
    ffmpeg(
        "-loop", "1", "-framerate", "10", "-t", "6", "-i", str(png), "-i", str(FACE_PHOTO),
        "-filter_complex", f"[0][1]overlay={PHOTO_X}:{PHOTO_Y},format=yuv420p", str(path),
    )
    return path


@pytest.fixture(scope="module")
def portrait_video(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build_portrait_video(tmp_path_factory.mktemp("portrait") / "portrait.mp4")


@pytest.fixture(scope="module")
def small_video(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return pattern_video(tmp_path_factory.mktemp("small") / "small.mp4", "640x360")


def read(path: Path) -> np.ndarray:
    image = cv2.imread(str(path))
    assert image is not None
    return image


def frames_dir(run_dir: Path) -> Path:
    return run_dir / "wordpress-draft" / "frames"


def manifest_of(run_dir: Path) -> Dict[str, Any]:
    return json.loads((frames_dir(run_dir) / "frames.json").read_text())


def pick(video: Path, run_dir: Path) -> Tuple[Path, float, List[image_extractor.FrameCandidate]]:
    return pick_and_resize_best(video, run_dir / "wordpress-draft" / "featured.jpg")


@pytest.fixture(scope="module")
def portrait_run(portrait_video: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The portrait video's picture and frames, extracted once. Read only."""
    run_dir = tmp_path_factory.mktemp("portrait_run")
    pick(portrait_video, run_dir)
    return run_dir


@pytest.fixture(scope="module")
def _small_run(small_video: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    run_dir = tmp_path_factory.mktemp("small_run")
    pick(small_video, run_dir)
    return run_dir


@pytest.fixture
def small_run(_small_run: Path, tmp_path: Path) -> Path:
    """A finished run of the small video, a copy the test may change."""
    return Path(shutil.copytree(_small_run, tmp_path / "small_run"))


def chosen_frame(manifest: Dict[str, Any]) -> Dict[str, Any]:
    return next(f for f in manifest["frames"] if f["file"] == manifest["chosen"])


def contains(outer: Rect, inner: Rect) -> bool:
    return (
        outer["x"] <= inner["x"]
        and outer["y"] <= inner["y"]
        and inner["x"] + inner["w"] <= outer["x"] + outer["w"]
        and inner["y"] + inner["h"] <= outer["y"] + outer["h"]
    )


def overlaps(a: Rect, b: Rect) -> bool:
    return (
        a["x"] < b["x"] + b["w"] and b["x"] < a["x"] + a["w"] and a["y"] < b["y"] + b["h"] and b["y"] < a["y"] + a["h"]
    )


def stub_faces(monkeypatch: pytest.MonkeyPatch, faces: List[Optional[Rect]]) -> None:
    """The nth candidate gets the nth face."""
    left = iter(faces)
    monkeypatch.setattr(framing, "detect_face", lambda image: next(left))


def stub_scores(monkeypatch: pytest.MonkeyPatch, scores: List[float]) -> None:
    left = iter(scores)

    def components(path: Path) -> Tuple[float, float, float]:
        score = next(left)
        return score, 1.0, score

    monkeypatch.setattr(image_extractor, "_score_components", components)


# --- the automatic picture ---------------------------------------------------------------


def test_a_portrait_face_the_centre_crop_misses_is_in_the_picture(portrait_video: Path, tmp_path: Path) -> None:
    featured, score, candidates = pick(portrait_video, tmp_path)
    manifest = manifest_of(tmp_path)
    chosen = chosen_frame(manifest)
    face, region = chosen["face"], chosen["auto_rect"]
    assert (chosen["width"], chosen["height"]) == (1080, 1920)
    for x, y in EYES_AND_MOUTH:  # the box is on the real face, by a measure that is not the detector's
        assert face["x"] < x + PHOTO_X < face["x"] + face["w"]
        assert face["y"] < y + PHOTO_Y < face["y"] + face["h"]
    assert face["y"] + face["h"] <= 640  # upper third

    assert not overlaps(framing.max_rect(1080, 1920), face)
    assert contains(region, face)

    # featured.jpg is that region of the stored frame, and the face is in its pixels.
    stored = frames_dir(tmp_path) / manifest["chosen"]
    assert featured.read_bytes() == framing.render(stored, region, tmp_path / "again.jpg").read_bytes()
    assert framing.detect_face(read(featured)) is not None
    before = _center_crop_resize(stored, tmp_path / "before.jpg", (1200, 630))
    assert framing.detect_face(read(before)) is None

    assert score == chosen["score"]
    assert [c.path for c in candidates] == [frames_dir(tmp_path) / f["file"] for f in manifest["frames"]]


def test_a_frame_with_a_face_beats_a_sharper_one_without(
    small_video: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    face = {"x": 40, "y": 20, "w": 60, "h": 60}
    stub_scores(monkeypatch, [10, 20, 900, 40, 50, 60, 70, 80, 90, 100])
    stub_faces(monkeypatch, [None, face, None, face, None, face, None, None, None, None])
    featured, score, _ = pick(small_video, tmp_path)
    manifest = manifest_of(tmp_path)
    assert (manifest["chosen"], score) == ("frame_05.jpg", 60)  # the best of the three with a face
    region = framing.auto_rect(640, 360, face)
    assert chosen_frame(manifest)["auto_rect"] == region
    again = framing.render(frames_dir(tmp_path) / "frame_05.jpg", region, tmp_path / "again.jpg")
    assert featured.read_bytes() == again.read_bytes()


@pytest.mark.parametrize("size", ["1920x1080", "540x960"])
def test_without_a_face_the_picture_is_the_centre_crop_of_the_best_frame(
    size: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    video = pattern_video(tmp_path / "in.mp4", size, 1)
    stub_scores(monkeypatch, [10, 20, 900, 40, 50, 60, 70, 80, 90, 100])
    stub_faces(monkeypatch, [None] * 10)
    featured, score, _ = pick(video, tmp_path)
    manifest = manifest_of(tmp_path)
    assert (manifest["chosen"], score) == ("frame_02.jpg", 900)
    today = _center_crop_resize(frames_dir(tmp_path) / "frame_02.jpg", tmp_path / "today.jpg", (1200, 630))
    if size == "1920x1080":
        assert featured.read_bytes() == today.read_bytes()
    else:  # the same window, enlarged by framing.render with a smoother filter
        assert chosen_frame(manifest)["auto_rect"] == {"x": 0, "y": 338, "w": 540, "h": 283}
        assert cv2.absdiff(read(featured), read(today)).mean() < 3


# --- storage -----------------------------------------------------------------------------


def test_stored_frames_follow_the_schema_and_the_bounds(portrait_run: Path) -> None:
    folder, manifest = frames_dir(portrait_run), manifest_of(portrait_run)
    assert list(manifest) == ["schema", "source", "detector", "chosen", "frames"]
    assert (manifest["schema"], manifest["source"], manifest["detector"]) == (1, "pipeline", "haar-opencv")
    names = [f"frame_{i:02d}.jpg" for i in range(10)]
    assert [f["file"] for f in manifest["frames"]] == names
    assert sorted(p.name for p in folder.iterdir()) == sorted([*names, "frames.json"])
    assert sum(p.stat().st_size for p in folder.iterdir()) < 8_000_000
    times = [f["timestamp_s"] for f in manifest["frames"]]
    assert times == sorted(times)
    assert (times[0], times[-1]) == pytest.approx((1.8, 4.2), abs=0.1)  # the middle 40% of 6 s
    for frame in manifest["frames"]:
        assert list(frame) == [
            "file", "timestamp_s", "score", "focus", "brightness_term", "width", "height", "face", "auto_rect",
        ]
        assert read(folder / frame["file"]).shape[:2] == (frame["height"], frame["width"])
        assert framing.valid_rect(frame["width"], frame["height"], frame["auto_rect"])


@pytest.mark.parametrize(
    "size, stored", [("2160x3840", (1080, 1920)), ("2560x1440", (1920, 1080)), ("320x240", (320, 240))]
)
def test_frames_are_scaled_to_a_1080_short_edge_and_never_up(
    size: str, stored: Tuple[int, int], tmp_path: Path
) -> None:
    pick(pattern_video(tmp_path / "in.mp4", size, 1), tmp_path)
    frames = manifest_of(tmp_path)["frames"]
    assert {(f["width"], f["height"]) for f in frames} == {stored}
    assert read(frames_dir(tmp_path) / frames[0]["file"]).shape[:2] == (stored[1], stored[0])


def test_more_samples_than_the_bound_store_ten_frames(small_video: Path, tmp_path: Path) -> None:
    _, _, candidates = pick_and_resize_best(small_video, tmp_path / "featured.jpg", samples=25)
    assert len(candidates) == len(list((tmp_path / "frames").glob("*.jpg"))) == 10


# --- the node ----------------------------------------------------------------------------


def run_node(run_dir: Path, video: Path) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """The node's output and its metric row."""
    out = node_extract_image({"run_dir": str(run_dir), "video_path": str(video)})  # type: ignore[typeddict-item]
    row = json.loads((run_dir / "runs.jsonl").read_text().splitlines()[-1])
    assert row["stage"] == "extract-image"
    return out, row


def test_a_second_run_leaves_no_stale_frame(small_run: Path, small_video: Path) -> None:
    folder = frames_dir(small_run)
    (folder / "frame_99.jpg").write_bytes(b"stale")
    building = folder.with_name("frames.tmp")  # left by a run killed while it extracted
    building.mkdir()
    (building / "frame_98.jpg").write_bytes(b"stale")
    out, _ = run_node(small_run, small_video)
    assert out["image_extraction_failed"] is False
    listed = [f["file"] for f in manifest_of(small_run)["frames"]]
    assert sorted(p.name for p in folder.iterdir()) == sorted([*listed, "frames.json"])
    assert not building.exists()


def test_a_failed_second_run_keeps_the_previous_frames(small_run: Path, tmp_path: Path) -> None:
    before = {p.name: p.read_bytes() for p in frames_dir(small_run).iterdir()}
    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"not a video")
    out, row = run_node(small_run, broken)
    assert out == {"image_extraction_failed": True} and "error" in row
    assert {p.name: p.read_bytes() for p in frames_dir(small_run).iterdir()} == before


def test_the_metric_carries_face_found_and_frames_bytes(
    portrait_video: Path, small_video: Path, tmp_path: Path
) -> None:
    _, row = run_node(tmp_path / "face", portrait_video)
    assert row["face_found"] is True and row["candidates"] == 10 and row["duration_s"] > 0
    assert row["frames_bytes"] == sum(p.stat().st_size for p in frames_dir(tmp_path / "face").iterdir())
    _, row = run_node(tmp_path / "none", small_video)
    assert row["face_found"] is False and row["frames_bytes"] > 0


# --- ensure_candidates -------------------------------------------------------------------


def old_run(run_dir: Path) -> Dict[Path, bytes]:
    """A run from before frames were kept: a picture and packages, no frames/. Returns its files."""
    files = {
        run_dir / "wordpress-draft" / "featured.jpg": b"the picture of this run",
        run_dir / "wordpress-draft" / "package.json": b'{"target": "wordpress"}',
        run_dir / "blog-publish" / "package.json": b'{"target": "blog"}',
    }
    for path, data in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return files


def assert_untouched(run_dir: Path, files: Dict[Path, bytes]) -> None:
    """Every file outside frames/ is as it was, and there is no new one."""
    found = {p: p.read_bytes() for p in run_dir.rglob("*") if p.is_file() and frames_dir(run_dir) not in p.parents}
    assert found == files


def no_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any, **kwargs: Any) -> None:
        raise AssertionError(f"a command ran: {args}")

    monkeypatch.setattr(image_extractor.subprocess, "run", refuse)


def test_ensure_candidates_extracts_an_old_run_again(portrait_video: Path, portrait_run: Path, tmp_path: Path) -> None:
    files = old_run(tmp_path)
    manifest = ensure_candidates(tmp_path, portrait_video)
    assert isinstance(manifest, dict)
    assert manifest == manifest_of(tmp_path)
    assert manifest["source"] == "reextracted" and len(manifest["frames"]) == 10
    assert_untouched(tmp_path, files)
    # Exactly what the pipeline stores for the same video, but for the source.
    assert {**manifest, "source": "pipeline"} == manifest_of(portrait_run)


def test_ensure_candidates_returns_stored_frames_without_a_command(
    small_run: Path, small_video: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored = manifest_of(small_run)
    no_subprocess(monkeypatch)
    assert ensure_candidates(small_run, small_video) == stored
    assert ensure_candidates(small_run, None) == stored
    assert stored["source"] == "pipeline"


@pytest.mark.parametrize("damage", ["frame", "manifest"])
def test_ensure_candidates_replaces_incomplete_frames(damage: str, small_run: Path, small_video: Path) -> None:
    if damage == "frame":
        (frames_dir(small_run) / "frame_04.jpg").unlink()
    else:
        (frames_dir(small_run) / "frames.json").write_text('{"schema": 1, "fra')
    manifest = ensure_candidates(small_run, small_video)
    assert isinstance(manifest, dict) and manifest["source"] == "reextracted"
    assert all((frames_dir(small_run) / f["file"]).is_file() for f in manifest["frames"])


def test_ensure_candidates_says_why_there_is_nothing_to_edit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = old_run(tmp_path / "run")
    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"not a video")

    def reason(video: Optional[Path]) -> str:
        answer = ensure_candidates(tmp_path / "run", video)
        assert isinstance(answer, str)
        assert_untouched(tmp_path / "run", files)
        assert not frames_dir(tmp_path / "run").exists()
        return answer

    assert reason(None) == "this run has no video"
    assert reason(tmp_path / "gone.mp4") == "the run's video gone.mp4 no longer exists"
    assert reason(broken).startswith("frames could not be extracted: ffprobe: ")

    def fail(video: Path, ts: float, out: Path) -> Path:
        raise subprocess.CalledProcessError(1, ["ffmpeg"])

    with monkeypatch.context() as patch:
        patch.setattr(image_extractor, "get_duration_seconds", lambda video: 10.0)
        patch.setattr(image_extractor, "extract_frame", fail)
        assert reason(broken) == f"frames could not be extracted: No frames could be scored for {broken}"
    monkeypatch.setenv("PATH", str(tmp_path))  # no ffmpeg on this host
    assert reason(broken).startswith("frames could not be extracted: ffmpeg not available on PATH")


def test_a_frame_ffmpeg_does_not_write_is_left_out(
    small_video: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ffmpeg exits 0 without a file when the time is past the last frame."""
    extract = image_extractor.extract_frame

    def skip_the_last(video: Path, ts: float, out: Path) -> Path:
        return out if out.stem == "frame_09" else extract(video, ts, out)

    monkeypatch.setattr(image_extractor, "extract_frame", skip_the_last)
    _, _, candidates = pick(small_video, tmp_path)
    assert [c.path.name for c in candidates] == [f"frame_{i:02d}.jpg" for i in range(9)]
    assert [f["file"] for f in manifest_of(tmp_path)["frames"]] == [c.path.name for c in candidates]

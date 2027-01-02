"""The post picture of an activity run (spec 2027-01-01-activity-source 5.4, 5.5), without ffmpeg: videos are
stand-ins here, real ones are in test_activity_picture_videos.py."""
from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

import activity_run
from activity_run import clip, inputs_json, phone_photo, photo, segments, video, write_run
from pipeline import framing, image_extractor, publishing_config
from pipeline.activity import decisions, short
from pipeline.nodes import wordpress_draft
from pipeline.nodes.extract_image import node_extract_image
from pipeline.publish import package
from pipeline.ui.app import create_app
from pipeline.ui.settings import Settings

FIX = Path(__file__).parent / "fixtures"
FACE = FIX / "face_portrait.jpg"
TURNS = {1: None, 3: cv2.ROTATE_180, 6: cv2.ROTATE_90_COUNTERCLOCKWISE, 8: cv2.ROTATE_90_CLOCKWISE}


def scene(detail: float, width: int = 600, height: int = 800) -> np.ndarray:
    """Red at the top, blue at the bottom; more ``detail`` scores higher."""
    down = np.linspace(0, 1, height)[:, None] * np.ones((1, width))
    image = np.stack([40 + 160 * down, np.full_like(down, 90), 200 - 160 * down], axis=2)
    noise = np.random.default_rng(1).normal(0, detail, (height, width, 1))
    return np.clip(image + noise, 0, 255).astype(np.uint8)


def jpeg(image: np.ndarray) -> bytes:
    ok, data = cv2.imencode(".jpg", image)
    assert ok
    return data.tobytes()


def put(run_dir: Path, n: int, data: bytes) -> None:
    path = run_dir / "activity" / "media" / f"M{n}.jpg"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def manifest(run_dir: Path) -> Dict[str, Any]:
    return json.loads((run_dir / "wordpress-draft" / "frames" / "frames.json").read_text())


def record(run_dir: Path) -> Dict[str, Any]:
    return json.loads(decisions.path_for(run_dir, "extract_image").read_text())


def reasons(run_dir: Path) -> Dict[str, str]:
    return {r["id"]: r["reason"] for r in record(run_dir)["rejected"]}


def make(run_dir: Path, media: List[Dict[str, Any]], owner: Optional[Dict[str, Any]] = None, **kwargs: Any) -> Dict[str, Any]:
    state = write_run(run_dir, inputs_json(media, owner, **kwargs))
    return {**state, **node_extract_image(state)}  # type: ignore[arg-type]


@pytest.fixture
def run_dir(tmp_path: Path) -> Path:
    return tmp_path / "processed" / "act" / "langgraph"


@pytest.fixture
def videos(monkeypatch) -> List[tuple]:
    """Every video is 100 s long and gives a readable frame. What was asked for, in order."""
    asked: List[tuple] = []

    def extract(path: Path, at: float, out: Path) -> Path:
        asked.append((path.name, round(at, 1)))
        out.write_bytes(jpeg(scene(5)))
        return out

    monkeypatch.setattr(image_extractor, "get_duration_seconds", lambda _: 100.0)
    monkeypatch.setattr(image_extractor, "extract_frame", extract)
    return asked


@pytest.fixture
def no_ffmpeg(monkeypatch) -> None:
    def missing(*_: Any) -> float:
        raise image_extractor.ImageExtractionError("ffmpeg is not installed")

    monkeypatch.setattr(image_extractor, "get_duration_seconds", missing)


# --- candidates and the record ---


def test_photos_only_the_best_first_and_each_with_its_reason(run_dir, no_ffmpeg):
    for n, detail in ((1, 4), (2, 30), (3, 12)):
        put(run_dir, n, jpeg(scene(detail)))
    put(run_dir, 4, b"no picture at all")
    state = make(run_dir, [photo(1, 700), photo(2, 800), photo(3, None), photo(4), photo(5, path=None), photo(6)],
                 missing={"M5": "download failed: 404"})
    assert state["featured_image_path"].endswith("featured.jpg") and state["image_extraction_failed"] is False
    found = manifest(run_dir)
    assert [(f["file"], f["timestamp_s"]) for f in found["frames"]] == [("frame_00.jpg", 800.0), ("frame_01.jpg", 0.0), ("frame_02.jpg", 700.0)]
    assert found["chosen"] == "frame_00.jpg" and found["source"] == "pipeline"
    rec = record(run_dir)
    assert (rec["decision"], rec["source"], rec["complete"]) == ("use", "M2", True)
    assert reasons(run_dir) == {
        "M1": "a candidate, but another one scored higher", "M3": "a candidate, but another one scored higher",
        "M4": "the photo cannot be decoded", "M5": "download failed: 404", "M6": "its file is no longer there"}
    assert [i["id"] for i in rec["inputs"] if i["used"]] == ["P2"]
    assert all(i["reason"] != decisions.NOT_SAID for i in rec["inputs"])


def test_a_face_wins_over_a_sharper_photo(run_dir, no_ffmpeg):
    put(run_dir, 1, jpeg(scene(60)))
    put(run_dir, 2, FACE.read_bytes())
    make(run_dir, [photo(1), photo(2)])
    assert record(run_dir)["source"] == "M2" and "with a face" in record(run_dir)["reason"]
    assert reasons(run_dir) == {"M1": "a candidate, but the chosen picture shows a face"}


def test_beside_a_video_at_most_seven_photos_and_ten_in_all(run_dir, videos):
    for n in range(1, 10):
        put(run_dir, n, jpeg(scene(3 * n)))
    make(run_dir, [*(photo(n, float(n)) for n in range(1, 10)), clip(20), clip(21)])
    found = manifest(run_dir)["frames"]
    assert [f["timestamp_s"] for f in found[:7]] == [9.0, 8.0, 7.0, 6.0, 5.0, 4.0, 3.0]
    assert len(found) == 10 and [name for name, _ in videos] == ["M20.mp4", "M20.mp4", "M21.mp4"]
    assert {reasons(run_dir)[i] for i in ("M1", "M2")} == {"not among the 7 best-scoring photos"}


def test_few_photos_leave_the_rest_to_the_videos(run_dir, videos):
    put(run_dir, 1, jpeg(scene(3)))
    make(run_dir, [photo(1), clip(2)])
    assert len(manifest(run_dir)["frames"]) == 10 and len(videos) == 9


def test_without_a_video_all_ten_are_photos(run_dir, no_ffmpeg):
    for n in range(1, 13):
        put(run_dir, n, jpeg(scene(3 * n)))
    make(run_dir, [*(photo(n) for n in range(1, 13)), clip(20)])  # the clip cannot be read
    assert len(manifest(run_dir)["frames"]) == 10
    assert reasons(run_dir)["M20"] == "the clip cannot be read" and reasons(run_dir)["M1"] == "not among the 10 best-scoring photos"


def test_more_clips_than_places_are_sampled_over_the_whole_selection(run_dir, videos):
    make(run_dir, [clip(n) for n in range(1, 21)])
    assert [name for name, _ in videos] == [f"M{n}.mp4" for n in range(1, 21, 2)]
    assert reasons(run_dir)["M2"] == "no frame of it is a candidate"


def test_frames_of_the_owner_video_come_only_from_the_chosen_windows(run_dir, videos):
    make(run_dir, [], video(cuts=[(20, 30), (60, 90)]))
    assert len(videos) == 10 and all(20 <= at <= 30 or 60 <= at <= 90 for _, at in videos)
    assert manifest(run_dir)["frames"][0]["timestamp_s"] == pytest.approx(videos[0][1], abs=0.1)
    assert record(run_dir)["source"] in ("V1", "V2")


@pytest.mark.parametrize("owner,reason", [(video(start=None), short.UNKNOWN_PLACE), (video(), short.NOT_COVERED)])
def test_an_owner_video_outside_the_selection_gives_no_frame(run_dir, videos, owner, reason):
    put(run_dir, 1, jpeg(scene(3)))
    make(run_dir, [photo(1)], owner)
    assert videos == [] and reasons(run_dir) == {"V0": reason}


def test_the_whole_activity_takes_the_whole_video(run_dir, videos):
    make(run_dir, [], video(start=None), whole=True)
    assert len(videos) == 10 and record(run_dir)["source"] == "V0"


def test_nothing_usable_is_a_skip_with_every_reason(run_dir, no_ffmpeg):
    put(run_dir, 1, b"broken")
    state = make(run_dir, [photo(1), clip(2)])
    assert state["image_extraction_failed"] is True and "featured_image_path" not in state
    assert record(run_dir)["decision"] == "skip"
    assert reasons(run_dir) == {"M1": "the photo cannot be decoded", "M2": "the clip cannot be read"}
    assert "M1: the photo cannot be decoded" in (run_dir / "wordpress-draft" / "IMAGE_SKIPPED.md").read_text()
    assert not (run_dir / "wordpress-draft" / "frames").exists()


def test_a_failed_verdict_and_an_empty_selection_are_skips(run_dir):
    state = write_run(run_dir, inputs_json([]), validator_verdict="FAIL")
    assert node_extract_image(state) == {"image_extraction_failed": True}  # type: ignore[arg-type]
    assert record(run_dir)["reason"] == "validator FAIL"
    make(run_dir, [])
    assert record(run_dir)["reason"] == "this activity has no photo or video to take it from"


def test_an_unexpected_error_names_no_path(run_dir, monkeypatch, capsys):
    def crash(*_: Any) -> None:
        raise OSError(f"{run_dir}/secret")

    monkeypatch.setattr(image_extractor.framing, "render", crash)
    put(run_dir, 1, jpeg(scene(3)))
    make(run_dir, [photo(1)])
    assert record(run_dir)["reason"] == "crash: OSError" and "secret" not in capsys.readouterr().out


# --- the metadata of a phone photo (5.5) ---


def assert_clean_and_upright(path: Path) -> None:
    data = path.read_bytes()
    assert {marker for marker, _ in segments(data)} & set(range(0xE1, 0xF0)) == set()  # APP1 to APP15: EXIF, XMP, IPTC
    for mark in (b"Exif\0\0", b"InventedPhone", activity_run.XMP_MARK, b"xpacket", b"ns.adobe.com", b"8BIM"):
        assert mark not in data
    image = cv2.imread(str(path)).astype(int)
    rows, columns = image[:, :, 2] - image[:, :, 0], image.shape[1]
    assert rows[:20].mean() > rows[-20:].mean() + 30, "not upright"
    assert abs(rows[:, : columns // 8].mean() - rows[:, -columns // 8:].mean()) < 15, "lying down"


@pytest.fixture
def console(run_dir, tmp_path, monkeypatch) -> TestClient:
    config = json.loads(publishing_config.CONFIG_PATH.read_text())
    for target in package.NODE_DIRS:
        config[target]["mode"] = "manual"
    (tmp_path / "publishing.json").write_text(json.dumps(config))
    monkeypatch.setattr(publishing_config, "CONFIG_PATH", tmp_path / "publishing.json")
    monkeypatch.setenv("CHECKPOINT_DB_PATH", str(tmp_path / "ck.db"))
    monkeypatch.setenv("PIPELINE_PROFILE", "prod")
    monkeypatch.delenv("PIPELINE_DRY_RUN", raising=False)
    settings = Settings(processed_root=run_dir.parents[1], inbox=tmp_path, runner="fake", books_root=tmp_path)
    return TestClient(create_app(settings), base_url="http://127.0.0.1")


def _frames(console: TestClient) -> Dict[str, Any]:
    until = time.time() + 20
    while time.time() < until:
        answer = console.get("/api/runs/act/publish/blog/frames").json()
        if answer["state"] != "extracting":
            return answer
        time.sleep(0.02)
    raise AssertionError("the frames were never ready")


@pytest.mark.parametrize("orientation", sorted(TURNS))
def test_no_place_and_no_turned_picture_at_any_step(run_dir, console, no_ffmpeg, orientation):
    for n, detail in ((1, 30), (2, 10)):
        upright, turn = scene(detail), TURNS[orientation]
        original = phone_photo(jpeg(upright if turn is None else cv2.rotate(upright, turn)), orientation)
        put(run_dir, n, original)
        # The test is worth nothing unless these are there: GPS and XMP as bytes, and the turn as a reader sees it.
        (exif, xmp, iptc) = [body for marker, body in segments(original) if marker in (0xE1, 0xED)]
        assert exif.startswith(b"Exif\0\0") and b"\x25\x88\x04\0" in exif and activity_run._degrees(1, 2, 3) in exif
        assert activity_run.XMP_MARK in xmp and activity_run.IPTC_MARK in iptc
        raw = run_dir / "activity" / "media" / f"M{n}.jpg"
        assert cv2.imread(str(raw)).shape == upright.shape
        stored = cv2.imread(str(raw), cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION).shape
        assert (stored == upright.shape) == (orientation in (1, 3))
    draft = run_dir / "wordpress-draft"

    # candidate selection
    state = make(run_dir, [photo(1), photo(2)])
    assert "M1" not in json.dumps(manifest(run_dir)) and "activity" not in json.dumps(manifest(run_dir))
    stored = sorted((draft / "frames").glob("*.jpg"))
    assert len(stored) == 2 and all(not p.is_symlink() and p.stat().st_nlink == 1 for p in stored)
    for path in (*stored, draft / "featured.jpg"):
        assert_clean_and_upright(path)

    # the WordPress and blog packages
    wordpress_draft.node_wordpress_draft(state)  # type: ignore[arg-type]
    for target in ("wordpress", "blog"):
        (asset,) = package.read(run_dir, target)["assets"]
        assert asset["role"] == "featured_image" and "activity" not in Path(asset["path"]).relative_to(run_dir).parts
        assert_clean_and_upright(Path(asset["path"]))

    # a crop in the picture editor
    def crop(frame: str) -> None:
        version = console.get("/api/runs/act/publish").json()["targets"]["blog"]["version"]
        rect = {"x": 0, "y": 150, "w": 600, "h": 315}
        assert framing.valid_rect(600, 800, rect)
        saved = console.put("/api/runs/act/publish/blog", json={"fields": {}, "version": version, "image": {"frame": frame, "rect": rect}})
        assert saved.status_code == 200, saved.text
        (edited,) = saved.json()["assets"]
        assert edited["edit"]["frame"] == frame
        assert_clean_and_upright(Path(edited["path"]))

    crop("frame_01.jpg")

    # a rebuild after frames/ is gone, then a crop of what it made
    before = [(f["file"], f["timestamp_s"]) for f in manifest(run_dir)["frames"]]
    shutil.rmtree(draft / "frames")
    answer = _frames(console)
    assert answer["state"] == "ready" and manifest(run_dir)["source"] == "reextracted"
    assert [(f["file"], f["timestamp_s"]) for f in manifest(run_dir)["frames"]] == before
    for path in (draft / "frames").glob("*.jpg"):
        assert_clean_and_upright(path)
    crop("frame_00.jpg")

    for path in run_dir.rglob("*"):  # and nowhere else in the run
        if path.is_file() and "activity" not in path.relative_to(run_dir).parts:
            assert b"InventedPhone" not in path.read_bytes() and activity_run.XMP_MARK not in path.read_bytes()


# --- a rebuild (5.4) ---


def test_a_rebuild_keeps_the_photos_though_the_run_has_a_video(run_dir, videos, tmp_path):
    raw = tmp_path / "v.mp4"
    raw.write_bytes(b"raw")
    for n in (1, 2):
        put(run_dir, n, jpeg(scene(9 * n)))
    make(run_dir, [photo(1, 11.0), photo(2, 22.0)], video(str(raw), cuts=[(20, 30)]))
    before, decided = manifest(run_dir), record(run_dir)
    picture = (run_dir / "wordpress-draft" / "featured.jpg").read_bytes()
    shutil.rmtree(run_dir / "wordpress-draft" / "frames")
    got = image_extractor.ensure_candidates(run_dir, raw)
    assert got == {**before, "source": "reextracted"} and [f["timestamp_s"] for f in got["frames"][:2]] == [22.0, 11.0]
    assert record(run_dir) == decided and (run_dir / "wordpress-draft" / "featured.jpg").read_bytes() == picture


def test_unreadable_inputs_are_a_reason_never_the_raw_video(run_dir, videos, tmp_path):
    (tmp_path / "v.mp4").write_bytes(b"raw")
    write_run(run_dir, inputs_json([]))
    (run_dir / "activity" / "inputs.json").write_text("{")
    assert image_extractor.ensure_candidates(run_dir, tmp_path / "v.mp4") == "this run's activity inputs cannot be read"
    assert videos == []

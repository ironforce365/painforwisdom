"""The short.mp4 of an activity run, made by the real ffmpeg (spec 2027-01-01-activity-source 5.1, 5.3)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
import pytest

from activity_run import clip, inputs_json, video, write_run
from pipeline.activity import short

pytestmark = pytest.mark.integration

PLACE = "-01.0342-004.0850/"  # invented, in the ocean
MARKS = ("location", "-01.0342", "InventedPhone", "2026-02-03", "chapter one")


def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", *args], check=True, capture_output=True)


def phone_video(path: Path, colours: List[str], size: str = "320x180", audio: bool = True, seconds: float = 2.0,
                rotate: Optional[int] = None, apple: bool = False) -> Path:
    """One colour after another, ``seconds`` each, with what a phone writes beside the picture: an Android one, or
    (``apple``) the key names of an iPhone."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = path.with_name("raw.mp4")
    notes = path.with_name("notes.txt")
    notes.write_text(";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=900\ntitle=chapter one\n")
    picture = "".join(f"color=c={c}:s={size}:r=30:d={seconds}[c{i}];" for i, c in enumerate(colours))
    graph = picture + "".join(f"[c{i}]" for i in range(len(colours))) + f"concat=n={len(colours)}[v]"
    sound = ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds * len(colours)}"] if audio else []
    ffmpeg(*sound, "-i", str(notes), "-filter_complex", graph, "-map", "[v]", *(["-map", "0:a"] if audio else []),
           "-map_chapters", "1" if audio else "0", "-c:v", "libx264", "-g", "300", "-pix_fmt", "yuv420p", "-c:a", "aac", str(raw))
    turn = ["-display_rotation", str(rotate)] if rotate is not None else []
    day = "creation_time=2026-02-03T10:00:00Z"
    ffmpeg(*turn, "-i", str(raw), "-map", "0:v", "-map", "0:a?", "-c", "copy",
           "-metadata", f"location={PLACE}", "-metadata", "comment=InventedPhone", "-metadata", day, "-metadata:s:v:0", day,
           *(["-metadata", f"com.apple.quicktime.location.ISO6709={PLACE}", "-movflags", "use_metadata_tags"] if apple else []), str(path))
    raw.unlink()
    tags = json.dumps(probe(path))  # the test is worth nothing without them
    assert PLACE in tags and "InventedPhone" in tags and (apple or "2026-02-03" in tags)
    return path


def probe(path: Path) -> Dict[str, Any]:
    return json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-show_chapters", "-of", "json", str(path)],
        check=True, capture_output=True, text=True).stdout)


def shape(path: Path) -> Tuple[List[str], float]:
    found = probe(path)
    return [s["codec_type"] for s in found["streams"]], float(found["format"]["duration"])


def is_clean(path: Path) -> None:
    found = probe(path)
    tags = json.dumps([part.get("tags", {}) for part in (found["format"], *found["streams"])])  # names and values
    assert not [mark for mark in MARKS if mark in tags], tags
    assert found["chapters"] == [] and PLACE.encode() not in path.read_bytes()
    assert sorted(p.name for p in path.parent.iterdir()) == ["short.mp4"]  # nothing half made beside it


def colour(path: Path, at: float) -> str:
    """The main colour of the middle of the picture as it is shown at ``at`` seconds."""
    frame = at_second(path, at)
    b, g, r = frame[frame.shape[0] // 2, frame.shape[1] // 2].astype(int)
    return {(True, False, False): "red", (False, True, False): "green", (False, False, True): "blue"}.get(
        (r > 90, g > 90, b > 90), f"{r},{g},{b}")


def at_second(path: Path, at: float) -> np.ndarray:
    out = path.parent.parent / "shown.png"
    ffmpeg("-ss", str(at), "-i", str(path), "-frames:v", "1", str(out))
    image = cv2.imread(str(out))
    assert image is not None
    return image


def loudness(path: Path, start: float, length: float) -> float:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(start), "-t", str(length), "-i", str(path), "-vn", "-f", "s16le",
                          "-ac", "1", "-"], check=True, capture_output=True).stdout
    return float(np.abs(np.frombuffer(raw, np.int16).astype(float)).mean())


@pytest.fixture
def run_dir(tmp_path: Path) -> Path:
    return tmp_path / "run"


def media(run_dir: Path, n: int) -> Path:
    return run_dir / "activity" / "media" / f"M{n}.mp4"


def made(run_dir: Path, data: Dict[str, Any], source: Any) -> Path:
    """What the node does with an answer: probe the files, choose, build."""
    write_run(run_dir, data)
    found, rejected = short.on_disk(run_dir, data, "short")
    return short.build(run_dir, short.choose(source, found, rejected, "short"))


@pytest.mark.parametrize("apple", [False, True])
def test_one_clip_is_copied_as_it_is_without_its_metadata(run_dir, apple):
    src = phone_video(media(run_dir, 1), ["red", "blue"], apple=apple)
    out = made(run_dir, inputs_json([clip(1, 4.0)]), "M1")
    is_clean(out)
    assert out == run_dir / "youtube-upload" / "short.mp4"
    kinds, length = shape(out)
    assert kinds == ["video", "audio"] and length == pytest.approx(4.0, abs=0.1)

    def packets(path: Path) -> str:
        return subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v", "-c", "copy", "-f", "md5", "-"],
                              check=True, capture_output=True, text=True).stdout

    assert packets(out) == packets(src)  # not encoded again


def test_the_whole_owner_video_is_copied_and_left_where_it_was(run_dir, tmp_path):
    src = phone_video(tmp_path / "in" / "own.mp4", ["red", "blue"])
    before = src.read_bytes()
    out = made(run_dir, inputs_json(owner=video(str(src), length=4.0), whole=True), "V0")
    is_clean(out)
    assert shape(out)[1] == pytest.approx(4.0, abs=0.1) and src.read_bytes() == before


def test_a_window_is_cut_where_it_says_not_at_the_keyframe_before(run_dir, tmp_path):
    src = phone_video(tmp_path / "in" / "own.mp4", ["red", "green", "blue"])  # one keyframe, at 0
    out = made(run_dir, inputs_json(owner=video(str(src), cuts=[(2.2, 3.7)], length=6.0)), "V1")
    is_clean(out)
    kinds, length = shape(out)
    assert kinds == ["video", "audio"] and length == pytest.approx(1.5, abs=0.1)
    assert [colour(out, t) for t in (0, 0.7, 1.35)] == ["green"] * 3  # no red from before, no blue from after


def test_clips_are_joined_in_recorded_order_a_silent_one_too(run_dir):
    phone_video(media(run_dir, 1), ["red"])
    phone_video(media(run_dir, 2), ["green"], audio=False, size="200x360")
    phone_video(media(run_dir, 3), ["blue"], size="640x360")
    out = made(run_dir, inputs_json([clip(1, 2.0), clip(2, 2.0), clip(3, 2.0)]), ["M3", "M1", "M2"])
    is_clean(out)
    kinds, length = shape(out)
    assert kinds == ["video", "audio"] and length == pytest.approx(6.0, abs=0.2)
    assert [colour(out, t) for t in (1, 3, 5)] == ["red", "green", "blue"]
    assert at_second(out, 1).shape[:2] == (1080, 1920)  # two of three lie down
    assert loudness(out, 0.3, 1.3) > 500 and loudness(out, 2.4, 1.2) < 20 and loudness(out, 4.4, 1.2) > 500


def test_a_clip_without_audio_alone(run_dir):
    phone_video(media(run_dir, 1), ["red"], audio=False)
    out = made(run_dir, inputs_json([clip(1, 2.0)]), "M1")
    is_clean(out)
    assert shape(out)[0] == ["video"]


@pytest.mark.parametrize("how", ["copied", "cut", "joined"])
def test_a_rotated_clip_stays_upright(run_dir, tmp_path, how):
    """Stored lying down, shown standing."""
    src = phone_video(media(run_dir, 1), ["red"], rotate=90)
    assert at_second(src, 0.5).shape[:2] == (320, 180)
    if how == "cut":
        data, source = inputs_json(owner=video(str(src), cuts=[(0.5, 1.5)], length=2.0)), "V1"
    elif how == "joined":
        phone_video(media(run_dir, 2), ["green"], rotate=-90)
        data, source = inputs_json([clip(1, 2.0), clip(2, 2.0)]), ["M1", "M2"]
    else:
        data, source = inputs_json([clip(1, 2.0)]), "M1"
    out = made(run_dir, data, source)
    is_clean(out)
    height, width = at_second(out, 0.5).shape[:2]
    assert height > width and colour(out, 0.5) == "red"
    if how == "joined":
        assert (height, width) == (1920, 1080) and colour(out, 3) == "green"


def test_a_missing_clip_length_is_read_from_the_file(run_dir):
    phone_video(media(run_dir, 1), ["red"])
    data = inputs_json([clip(1, None)])
    write_run(run_dir, data)
    assert [round(c.length_s) for c in short.on_disk(run_dir, data, "short")[0]] == [2]


def test_a_file_that_is_no_video_fails_without_naming_it_and_keeps_nothing(run_dir):
    media(run_dir, 1).parent.mkdir(parents=True)
    media(run_dir, 1).write_bytes(b"not a video")
    with pytest.raises(short.ShortError) as failed:
        made(run_dir, inputs_json([clip(1, 2.0)]), "M1")
    assert str(run_dir) not in str(failed.value) and "M1.mp4" not in str(failed.value)
    assert list((run_dir / "youtube-upload").iterdir()) == []


def test_a_cut_past_the_end_fails(run_dir, tmp_path):
    src = phone_video(tmp_path / "in" / "own.mp4", ["red"])
    with pytest.raises(short.ShortError, match="without a picture"):
        short.build(run_dir, [short.Candidate(id="V1", path=str(src), length_s=3, window="", speech="", start_s=60, offset_s=0)])
    assert list((run_dir / "youtube-upload").iterdir()) == []

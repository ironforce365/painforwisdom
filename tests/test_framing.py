"""Face detection and crop arithmetic for the post picture (pipeline/framing.py). No ffmpeg."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Tuple

import cv2
import numpy as np
import pytest

from pipeline import framing
from pipeline.image_extractor import _center_crop_resize

FACE_PHOTO = Path(__file__).parent / "fixtures" / "face_portrait.jpg"

LANDSCAPE, PORTRAIT, SQUARE = (1920, 1080), (1080, 1920), (1080, 1080)
ULTRAWIDE = (2560, 1080)
SMALL = [(640, 360), (360, 640), (320, 240), (300, 300), (1199, 629)]
# Frames whose window today is one row off the height rule. 1200x515 is ultrawide.
TRUNCATED = {(540, 960): 283, (1024, 576): 537, (1200, 515): 515}
SIZES = [LANDSCAPE, PORTRAIT, SQUARE, ULTRAWIDE, (1200, 630), *SMALL, *TRUNCATED]

Rect = Dict[str, int]


def rect(x: int, y: int, w: int, h: int) -> Rect:
    return {"x": x, "y": y, "w": w, "h": h}


def read(path: Path) -> np.ndarray:
    image = cv2.imread(str(path))
    assert image is not None
    return image


def assert_follows_the_rule(size: Tuple[int, int], r: Rect) -> None:
    """Aspect, bounds and containment, written out here instead of asking valid_rect."""
    frame_w, frame_h = size
    assert all(type(v) is int for v in r.values())
    assert r["h"] == round(r["w"] * 630 / 1200)
    assert framing.min_width(*size) <= r["w"] <= framing.max_rect(*size)["w"]
    assert 0 <= r["x"] and r["x"] + r["w"] <= frame_w
    assert 0 <= r["y"] and r["y"] + r["h"] <= frame_h
    assert framing.valid_rect(*size, r)


def window_cut_today(
    size: Tuple[int, int], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Rect:
    """The window `_center_crop_resize` cuts, read from the pixels it hands to the resize."""
    frame_w, frame_h = size
    frame = np.zeros((frame_h, frame_w, 3), np.uint8)
    columns, rows = np.arange(frame_w), np.arange(frame_h)[:, None]
    frame[..., 0] = columns % 256
    frame[..., 1] = rows % 256
    frame[..., 2] = (columns // 256) * 16 + rows // 256
    src = tmp_path / "coordinates.png"
    assert cv2.imwrite(str(src), frame)

    crops: List[np.ndarray] = []
    resize = cv2.resize

    def spy(image: np.ndarray, *args: Any, **kwargs: Any) -> np.ndarray:
        crops.append(image)
        return resize(image, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(cv2, "resize", spy)
        _center_crop_resize(src, tmp_path / "today.jpg", (1200, 630))
    (crop,) = crops
    blue, green, red = (int(v) for v in crop[0, 0])
    return rect(blue + 256 * (red // 16), green + 256 * (red % 16), crop.shape[1], crop.shape[0])


# --- max_rect, min_width ---------------------------------------------------------------


@pytest.mark.parametrize(
    "size, expected",
    [
        (LANDSCAPE, rect(0, 36, 1920, 1008)),
        (PORTRAIT, rect(0, 676, 1080, 567)),
        (SQUARE, rect(0, 256, 1080, 567)),
        (ULTRAWIDE, rect(251, 0, 2057, 1080)),
        ((1200, 630), rect(0, 0, 1200, 630)),
        ((540, 960), rect(0, 338, 540, 284)),
    ],
)
def test_max_rect(size: Tuple[int, int], expected: Rect) -> None:
    assert framing.max_rect(*size) == expected


@pytest.mark.parametrize(
    "size, expected",
    [
        ((3840, 2160), 960),  # a quarter of the full width
        ((1921, 1080), 481),  # rounded up
        (PORTRAIT, 400),  # a quarter would be 270: the 400 px floor
        ((360, 640), 360),  # the floor is wider than the frame
    ],
)
def test_min_width(size: Tuple[int, int], expected: int) -> None:
    assert framing.min_width(*size) == expected


def test_the_rounded_height_never_leaves_the_frame() -> None:
    # Every frame around the target aspect, where rounding up could add a row too many.
    for frame_w in range(1, 1300):
        nearest = frame_w * 630 // 1200
        for frame_h in range(max(1, nearest - 1), nearest + 3):
            for r in (
                framing.max_rect(frame_w, frame_h),
                framing.rect_for(frame_w, frame_h, frame_w, frame_w, frame_h),
            ):
                assert r["h"] == round(r["w"] * 630 / 1200)
                assert r["x"] >= 0 and r["x"] + r["w"] <= frame_w, (frame_w, frame_h, r)
                assert r["y"] >= 0 and r["y"] + r["h"] <= frame_h, (frame_w, frame_h, r)


# --- rect_for, clamp_rect --------------------------------------------------------------


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("width", [1, 400, 433, 500, 999, 100_000])
def test_rect_for_follows_the_rule_wherever_it_is_centred(
    size: Tuple[int, int], width: int
) -> None:
    frame_w, frame_h = size
    for cx in (-500, 0, frame_w / 3, frame_w, frame_w + 500):
        for cy in (-500, 0, frame_h / 3, frame_h, frame_h + 500):
            assert_follows_the_rule(size, framing.rect_for(frame_w, frame_h, width, cx, cy))


def test_rect_for_centres_on_the_point() -> None:
    assert framing.rect_for(1920, 1080, 800, 960, 540) == rect(560, 330, 800, 420)


@pytest.mark.parametrize(
    "cx, cy, x, y",
    [(0, 540, 0, 330), (1920, 540, 1120, 330), (960, 0, 560, 0), (960, 1080, 560, 660)],
    ids=["left", "right", "top", "bottom"],
)
def test_rect_for_at_a_frame_edge_is_shifted_not_shrunk(cx: int, cy: int, x: int, y: int) -> None:
    assert framing.rect_for(1920, 1080, 800, cx, cy) == rect(x, y, 800, 420)


def test_rect_for_clamps_the_width() -> None:
    assert framing.rect_for(1920, 1080, 100, 960, 540)["w"] == 480
    assert framing.rect_for(1920, 1080, 5000, 960, 540) == framing.max_rect(1920, 1080)


def test_an_exact_half_height_goes_to_the_even_integer() -> None:
    # 500 -> 262.5 and 540 -> 283.5. Math.round in JS would give 263 for the first.
    assert framing.rect_for(1920, 1080, 500, 960, 540)["h"] == 262
    assert framing.rect_for(1920, 1080, 540, 960, 540)["h"] == 284


def test_clamp_rect_keeps_a_valid_rect() -> None:
    for w in range(480, 1921, 7):
        r = framing.rect_for(1920, 1080, w, 700.5, 411)
        assert framing.clamp_rect(1920, 1080, r) == r


def test_clamp_rect_repairs_an_arbitrary_rect() -> None:
    # Right width and centre, wrong height, sticking out on the right.
    assert framing.clamp_rect(1920, 1080, rect(1500, 300, 800, 100)) == rect(1120, 140, 800, 420)
    assert_follows_the_rule(PORTRAIT, framing.clamp_rect(*PORTRAIT, rect(-9000, 9000, 3, 3)))


# --- valid_rect ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        rect(-1, 0, 800, 420),
        rect(0, -1, 800, 420),
        rect(1121, 0, 800, 420),
        rect(0, 661, 800, 420),
        rect(0, 0, 800, 419),
        rect(0, 0, 800, 421),
        rect(0, 0, 479, 251),  # below min_width
        rect(0, 0, 1921, 1009),
        {"x": 0, "y": 0, "w": 800},
        {**rect(0, 0, 800, 420), "z": 1},
        {**rect(0, 0, 800, 420), "x": 0.0},
        {**rect(0, 0, 800, 420), "x": False},
        {**rect(0, 0, 800, 420), "x": "0"},
        None,
    ],
)
def test_valid_rect_refuses(bad: Any) -> None:
    assert framing.valid_rect(1920, 1080, rect(0, 0, 800, 420))
    assert framing.valid_rect(1920, 1080, rect(1120, 660, 800, 420))
    assert not framing.valid_rect(1920, 1080, bad)


@pytest.mark.parametrize("size, height", TRUNCATED.items())
def test_the_truncated_centre_window_is_the_only_exception(
    size: Tuple[int, int], height: int
) -> None:
    window = framing.auto_rect(*size, None)
    assert window["h"] == height
    assert abs(height - round(window["w"] * 630 / 1200)) == 1
    assert framing.valid_rect(*size, window)
    for key in window:
        for step in (-1, 1):
            moved = {**window, key: window[key] + step}
            follows_the_rule = moved["h"] == round(moved["w"] * 630 / 1200)
            inside = moved["x"] >= 0 and moved["x"] + moved["w"] <= size[0]
            inside = inside and moved["y"] >= 0 and moved["y"] + moved["h"] <= size[1]
            wide = moved["w"] > framing.max_rect(*size)["w"]
            assert framing.valid_rect(*size, moved) == (follows_the_rule and inside and not wide)
    assert_follows_the_rule(size, framing.clamp_rect(*size, window))


@pytest.mark.parametrize("size", [(540, 960), (1024, 576), (1200, 515)])
def test_the_truncated_height_is_refused_elsewhere(size: Tuple[int, int]) -> None:
    window = framing.auto_rect(*size, None)
    axis = "y" if window["x"] == 0 else "x"
    for position in (0, window[axis] - 1, window[axis] + 1):
        assert not framing.valid_rect(*size, {**window, axis: position})


# --- auto_rect -------------------------------------------------------------------------


@pytest.mark.parametrize("size", SIZES)
def test_auto_rect_without_a_face_is_the_window_cut_today(
    size: Tuple[int, int], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = framing.auto_rect(*size, None)
    assert window == window_cut_today(size, tmp_path, monkeypatch)
    assert framing.valid_rect(*size, window)


def test_auto_rect_puts_the_face_centre_at_40_percent() -> None:
    crop = framing.auto_rect(1080, 1920, rect(400, 500, 200, 200))
    assert (crop["w"], crop["h"]) == (1080, 567)
    assert (600 - crop["y"]) / crop["h"] == pytest.approx(0.40, abs=0.002)


def test_auto_rect_centres_the_face_horizontally_on_an_ultrawide_frame() -> None:
    crop = framing.auto_rect(2560, 1080, rect(1300, 400, 200, 200))
    assert abs(crop["x"] + crop["w"] / 2 - 1400) <= 1


@pytest.mark.parametrize("size", [PORTRAIT, LANDSCAPE, SQUARE, (540, 960)])
@pytest.mark.parametrize("corner", ["top", "bottom"])
def test_auto_rect_contains_a_face_near_an_edge(size: Tuple[int, int], corner: str) -> None:
    side = min(size) // 5
    y = 3 if corner == "top" else size[1] - side - 3
    face = rect(size[0] - side - 3, y, side, side)
    crop = framing.auto_rect(*size, face)
    assert_follows_the_rule(size, crop)
    assert crop["x"] <= face["x"] and face["x"] + side <= crop["x"] + crop["w"]
    assert crop["y"] <= face["y"] and face["y"] + side <= crop["y"] + crop["h"]


# --- detect_face -----------------------------------------------------------------------


def photo() -> np.ndarray:
    return read(FACE_PHOTO)


def assert_on_the_face(face: object, scale: float = 1.0, dx: int = 0, dy: int = 0) -> None:
    """The box holds both eyes and the mouth of the fixture photo (measured by eye)."""
    assert isinstance(face, dict)
    for x, y in ((556, 286), (641, 284), (601, 375)):
        px, py = x * scale + dx, y * scale + dy
        assert face["x"] < px < face["x"] + face["w"]
        assert face["y"] < py < face["y"] + face["h"]
    assert face["w"] < 330 * scale


def test_detect_face_finds_the_fixture_face_in_frame_pixels() -> None:
    face = framing.detect_face(photo())
    assert_on_the_face(face)
    assert face is not None and all(type(v) is int for v in face.values())
    assert_on_the_face(framing.detect_face(cv2.cvtColor(photo(), cv2.COLOR_BGR2GRAY)))


def test_the_automatic_crop_shows_a_face_the_centre_crop_misses() -> None:
    frame = np.full((1920, 1080, 3), 90, np.uint8)
    frame[0:1280, 28:1052] = photo()
    face = framing.detect_face(frame)
    assert face is not None
    assert_on_the_face(face, dx=28)
    old, new = framing.auto_rect(1080, 1920, None), framing.auto_rect(1080, 1920, face)
    assert face["y"] + face["h"] < old["y"]
    assert new["y"] <= face["y"] and face["y"] + face["h"] <= new["y"] + new["h"]


def test_the_largest_face_wins() -> None:
    frame = np.full((1280, 1700, 3), 90, np.uint8)
    frame[0:640, 0:512] = cv2.resize(photo(), (512, 640), interpolation=cv2.INTER_AREA)
    frame[:, 600:1624] = photo()
    assert_on_the_face(framing.detect_face(frame), dx=600)


def test_detect_face_returns_none_without_a_face() -> None:
    frame = np.zeros((1080, 1920, 3), np.uint8)
    frame[:] = np.linspace(20, 220, 1920).astype(np.uint8)[None, :, None]
    cv2.rectangle(frame, (200, 200), (700, 900), (40, 160, 90), -1)
    assert framing.detect_face(frame) is None


class FakeCascade:
    def __init__(self, answers: List[List[Tuple[int, int, int, int]]]) -> None:
        self.answers = answers
        self.min_sizes: List[Tuple[int, int]] = []

    def detectMultiScale(self, grey: np.ndarray, **kwargs: Any) -> Any:
        assert max(grey.shape) == 640
        self.min_sizes.append(kwargs["minSize"])
        return self.answers.pop(0)


def test_the_profile_cascade_runs_only_after_the_frontal_one_and_then_mirrored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = np.zeros((640, 1280, 3), np.uint8)  # detection runs at half size
    frontal = FakeCascade([[(1, 2, 30, 30)], [], []])
    profile = FakeCascade([[(10, 20, 40, 40)], [], [(10, 20, 40, 40), (0, 0, 25, 25)]])
    monkeypatch.setattr(
        framing, "_cascade", {framing.FRONTAL: frontal, framing.PROFILE: profile}.__getitem__
    )
    assert framing.detect_face(frame) == rect(2, 4, 60, 60)
    assert len(profile.answers) == 3
    assert framing.detect_face(frame) == rect(20, 40, 80, 80)
    assert framing.detect_face(frame) == rect(1280 - 20 - 80, 40, 80, 80)
    assert set(frontal.min_sizes) == {(20, 20)}  # 6% of the 320 px short edge, rounded up


def test_cascades_are_loaded_once() -> None:
    assert framing._cascade(framing.FRONTAL) is framing._cascade(framing.FRONTAL)


# --- render ----------------------------------------------------------------------------


def write_frame(path: Path, size: Tuple[int, int]) -> Path:
    noise = np.random.default_rng(7).integers(0, 255, (size[1] // 20, size[0] // 20, 3), np.uint8)
    assert cv2.imwrite(str(path), cv2.resize(noise, size, interpolation=cv2.INTER_CUBIC))
    return path


@pytest.mark.parametrize("size", [LANDSCAPE, PORTRAIT, *TRUNCATED])
def test_render_writes_a_1200x630_jpeg_of_the_automatic_crop(
    size: Tuple[int, int], tmp_path: Path
) -> None:
    src = write_frame(tmp_path / "frame.png", size)
    dst = tmp_path / "new" / "picture.jpg"
    assert framing.render(src, framing.auto_rect(*size, None), dst) == dst
    assert dst.read_bytes()[:3] == b"\xff\xd8\xff"
    assert read(dst).shape == (630, 1200, 3)
    assert os.listdir(dst.parent) == ["picture.jpg"]


@pytest.mark.parametrize("size", [LANDSCAPE, ULTRAWIDE])
def test_render_without_a_face_gives_the_same_file_as_today(
    size: Tuple[int, int], tmp_path: Path
) -> None:
    src = write_frame(tmp_path / "frame.png", size)
    today = _center_crop_resize(src, tmp_path / "today.jpg", (1200, 630))
    new = framing.render(src, framing.auto_rect(*size, None), tmp_path / "new.jpg")
    assert new.read_bytes() == today.read_bytes()


def test_render_cuts_the_requested_rect(tmp_path: Path) -> None:
    frame = np.zeros((1080, 1920, 3), np.uint8)
    frame[330:750, 560:1360] = 255
    src = tmp_path / "frame.png"
    assert cv2.imwrite(str(src), frame)
    out = framing.render(src, rect(560, 330, 800, 420), tmp_path / "out.jpg")
    assert read(out).min() >= 250


def test_render_refuses_an_invalid_rect_and_keeps_the_old_file(tmp_path: Path) -> None:
    src = write_frame(tmp_path / "frame.png", (540, 960))
    dst = tmp_path / "out.jpg"
    dst.write_bytes(b"old")
    with pytest.raises(ValueError):
        framing.render(src, rect(0, 0, 540, 283), dst)
    with pytest.raises(ValueError):
        framing.render(tmp_path / "missing.png", rect(0, 0, 540, 284), dst)
    assert dst.read_bytes() == b"old"


def test_a_failed_replace_keeps_the_old_file_and_leaves_no_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = write_frame(tmp_path / "frame.png", LANDSCAPE)
    dst = tmp_path / "featured.jpg"
    dst.write_bytes(b"old")
    seen: List[str] = []

    def fail(tmp: Path, target: Path) -> None:
        seen.extend(p.name for p in tmp_path.glob("featured.*"))
        assert Path(tmp).parent == dst.parent and Path(target) == dst
        raise OSError("disk full")

    monkeypatch.setattr(framing.os, "replace", fail)
    with pytest.raises(OSError):
        framing.render(src, framing.max_rect(*LANDSCAPE), dst)
    assert dst.read_bytes() == b"old"
    assert sorted(os.listdir(tmp_path)) == ["featured.jpg", "frame.png"]
    assert seen == ["featured.jpg"]  # the temp file cannot be taken for the automatic picture

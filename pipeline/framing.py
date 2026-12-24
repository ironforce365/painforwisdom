"""Face detection and crop arithmetic for the 1200x630 post picture.

The single owner of the detector choice and of the crop rules: which rectangles
are allowed, where the automatic one goes, and how one is rendered. It knows
nothing about videos, run folders or packages.

A ``Rect`` is ``{"x", "y", "w", "h"}`` in integer frame pixels, inside the frame,
with ``h == round(w * 630 / 1200)`` (one exception: see ``valid_rect``).
"""
from __future__ import annotations

import math
import os
import threading
import uuid
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Optional

if TYPE_CHECKING:
    import numpy as np

__all__ = [
    "detect_face",
    "max_rect",
    "min_width",
    "rect_for",
    "clamp_rect",
    "valid_rect",
    "auto_rect",
    "render",
]

Rect = Dict[str, int]

OUT_W, OUT_H = 1200, 630
JPEG_QUALITY = 88
MIN_CROP_W = 400
MAX_ZOOM = 4
FACE_HEADROOM = 0.40  # the face centre sits at this fraction of the crop height

DETECT_LONG_EDGE = 640
MIN_FACE_FRACTION = 0.06  # of the frame's short edge
FRONTAL = "haarcascade_frontalface_default.xml"
PROFILE = "haarcascade_profileface.xml"

# A cascade keeps per-call state, so one shared instance must not run on two threads.
_detect_lock = threading.Lock()


@lru_cache(maxsize=None)
def _cascade(name: str) -> Any:
    import cv2  # type: ignore
    from cv2.data import haarcascades  # type: ignore

    cascade = cv2.CascadeClassifier(haarcascades + name)
    if cascade.empty():
        raise RuntimeError(f"OpenCV cannot load its cascade {name}")
    return cascade


def _largest_box(name: str, grey: np.ndarray, min_side: int) -> Optional[Rect]:
    boxes = _cascade(name).detectMultiScale(
        grey, scaleFactor=1.1, minNeighbors=5, minSize=(min_side, min_side)
    )
    if len(boxes) == 0:
        return None
    x, y, w, h = max(boxes, key=lambda box: int(box[2]) * int(box[3]))
    return {"x": int(x), "y": int(y), "w": int(w), "h": int(h)}


def detect_face(image: np.ndarray) -> Optional[Rect]:
    """The largest face in a BGR (or grey) image as a box in its pixels, or None.

    Frontal cascade first; the profile cascade (which knows one side only), then
    the same on the mirrored image, run only when the previous step found nothing.
    The box is a plain bounding box: it does not follow the crop aspect.
    """
    import cv2  # type: ignore

    frame_h, frame_w = image.shape[:2]
    grey = image if image.ndim == 2 else cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    scale = min(1.0, DETECT_LONG_EDGE / max(frame_w, frame_h))
    if scale < 1.0:
        size = (max(1, round(frame_w * scale)), max(1, round(frame_h * scale)))
        grey = cv2.resize(grey, size, interpolation=cv2.INTER_AREA)
    small_w = grey.shape[1]
    min_side = max(1, math.ceil(min(grey.shape[:2]) * MIN_FACE_FRACTION))

    with _detect_lock:
        box = _largest_box(FRONTAL, grey, min_side) or _largest_box(PROFILE, grey, min_side)
        if box is None:
            box = _largest_box(PROFILE, cv2.flip(grey, 1), min_side)
            if box is not None:
                box["x"] = small_w - box["x"] - box["w"]
    if box is None:
        return None

    x0, y0 = round(box["x"] / scale), round(box["y"] / scale)
    x1 = min(frame_w, round((box["x"] + box["w"]) / scale))
    y1 = min(frame_h, round((box["y"] + box["h"]) / scale))
    return {"x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0}


def _height(width: int) -> int:
    # Python's round(): an exact half goes to the even integer (540 -> 283.5 -> 284,
    # 500 -> 262.5 -> 262). JS Math.round differs on 500; a port must match this.
    return round(width * OUT_H / OUT_W)


def _max_width(frame_w: int, frame_h: int) -> int:
    return min(frame_w, frame_h * OUT_W // OUT_H)


def max_rect(frame_w: int, frame_h: int) -> Rect:
    """The largest 1200:630 rectangle inside the frame (zoom 1), centred."""
    width = _max_width(frame_w, frame_h)
    height = _height(width)
    return {
        "x": (frame_w - width) // 2,
        "y": (frame_h - height) // 2,
        "w": width,
        "h": height,
    }


def min_width(frame_w: int, frame_h: int) -> int:
    """The narrowest allowed rectangle: 4x zoom, at least 400 px, at most ``max_rect``'s."""
    widest = _max_width(frame_w, frame_h)
    return min(widest, max(MIN_CROP_W, math.ceil(widest / MAX_ZOOM)))


def rect_for(frame_w: int, frame_h: int, width: float, cx: float, cy: float) -> Rect:
    """A rectangle of about ``width`` centred on (cx, cy), moved to lie inside the frame.

    ``width`` is rounded, then clamped to ``[min_width, max_rect width]``. Near an edge
    the rectangle is shifted, never shrunk. Its corner is ``floor(centre - size / 2)``.
    """
    w = min(_max_width(frame_w, frame_h), max(min_width(frame_w, frame_h), round(width)))
    h = _height(w)
    x = min(frame_w - w, max(0, math.floor(cx - w / 2)))
    y = min(frame_h - h, max(0, math.floor(cy - h / 2)))
    return {"x": x, "y": y, "w": w, "h": h}


def clamp_rect(frame_w: int, frame_h: int, rect: Rect) -> Rect:
    """The allowed rectangle nearest to ``rect``: its width and centre through ``rect_for``."""
    cx = rect["x"] + rect["w"] / 2
    cy = rect["y"] + rect["h"] / 2
    return rect_for(frame_w, frame_h, rect["w"], cx, cy)


def _centre_window(frame_w: int, frame_h: int) -> Rect:
    """The window ``image_extractor._center_crop_resize`` cuts.

    It truncates the height where ``_height`` rounds, and keeps the full height of a
    frame wider than 1200:630, so it can differ from ``max_rect`` by one row.
    """
    width = _max_width(frame_w, frame_h)
    height = frame_h if width < frame_w else frame_w * OUT_H // OUT_W
    return {
        "x": (frame_w - width) // 2,
        "y": (frame_h - height) // 2,
        "w": width,
        "h": height,
    }


def valid_rect(frame_w: int, frame_h: int, rect: Rect) -> bool:
    """True only for a rectangle that may be rendered from a frame of this size.

    The rule: integer x, y, w, h; fully inside the frame; ``min_width <= w <=
    max_rect width``; ``h == round(w * 630 / 1200)``, an exact half going to the even
    integer.

    The one exception to the height rule: the automatic no-face crop,
    ``auto_rect(frame_w, frame_h, None)``, is accepted as it is. It is the centre
    window the pipeline has always cut, whose height is truncated, not rounded, so on
    some frames it is one row off (540x960: 283, the rule says 284). Only that exact
    rectangle passes: the same height at any other position or width is refused.
    A port of the clamp (the console editor's JS) must send that rectangle unchanged
    or clamp it; ``clamp_rect`` gives it the rounded height.
    """
    if not isinstance(rect, dict) or set(rect) != {"x", "y", "w", "h"}:
        return False
    if any(type(value) is not int for value in rect.values()):
        return False
    if rect == _centre_window(frame_w, frame_h):
        return True
    x, y, w, h = rect["x"], rect["y"], rect["w"], rect["h"]
    return (
        min_width(frame_w, frame_h) <= w <= _max_width(frame_w, frame_h)
        and h == _height(w)
        and 0 <= x <= frame_w - w
        and 0 <= y <= frame_h - h
    )


def auto_rect(frame_w: int, frame_h: int, face: Optional[Rect]) -> Rect:
    """The automatic crop, at full width.

    With a face: centred on it horizontally, the face centre at 40% of the crop height,
    then moved inside the frame. Without: exactly the centre window of
    ``image_extractor._center_crop_resize`` (see ``valid_rect`` for its height).
    """
    if face is None:
        return _centre_window(frame_w, frame_h)
    width = _max_width(frame_w, frame_h)
    face_cx = face["x"] + face["w"] / 2
    face_cy = face["y"] + face["h"] / 2
    crop_cy = face_cy + (0.5 - FACE_HEADROOM) * _height(width)
    return rect_for(frame_w, frame_h, width, face_cx, crop_cy)


def render(src: Path, rect: Rect, dst: Path) -> Path:
    """Crop ``rect`` out of the image ``src`` and write it to ``dst`` as a 1200x630 JPEG.

    ``dst`` is replaced in one step, so a failure leaves the previous file untouched.
    Raises ``ValueError`` when ``src`` is not a readable image or ``rect`` is not valid for it.
    """
    import cv2  # type: ignore

    image = cv2.imread(str(src), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError(f"cannot read the image {src}")
    frame_h, frame_w = image.shape[:2]
    if not valid_rect(frame_w, frame_h, rect):
        raise ValueError(f"invalid crop {rect} for a {frame_w}x{frame_h} frame")

    x, y, w, h = rect["x"], rect["y"], rect["w"], rect["h"]
    interpolation = cv2.INTER_CUBIC if w < OUT_W else cv2.INTER_AREA
    picture = cv2.resize(image[y : y + h, x : x + w], (OUT_W, OUT_H), interpolation=interpolation)
    ok, jpeg = cv2.imencode(".jpg", picture, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
    if not ok:
        raise RuntimeError(f"OpenCV cannot encode the picture for {dst}")

    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.{uuid.uuid4().hex}.tmp"
    try:
        tmp.write_bytes(jpeg.tobytes())
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)
    return dst

"""Builders for the tests of an activity run's Short and picture (spec 2027-01-01-activity-source section 5).

Everything is invented: the places, the day and the coordinates, which are in the middle of the ocean.
"""
from __future__ import annotations

import json
import struct
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

WINDOW = {"id": "w1", "kind": "climb", "label": "Mount Lantern climb", "start_s": 600.0, "end_s": 1200.0}
XMP_MARK = b"invented-xmp-block"
IPTC_MARK = b"8BIM"


def clip(n: int, length: Optional[float] = 20.0, offset: Optional[float] = None, path: Optional[str] = "") -> Dict[str, Any]:
    out = {"id": f"M{n}", "kind": "clip", "path": f"activity/media/M{n}.mp4" if path == "" else path,
           "offset_s": 600.0 + n if offset is None else offset}
    return out if length is None else {**out, "duration_s": length}


def photo(n: int, offset: Optional[float] = 900.0, path: Optional[str] = "") -> Dict[str, Any]:
    return {"id": f"M{n}", "kind": "photo", "path": f"activity/media/M{n}.jpg" if path == "" else path, "offset_s": offset}


def video(path: str = "/in/v.mp4", cuts: Sequence[Tuple[float, float]] = (), start: Optional[float] = 540.0,
          length: float = 900.0) -> Dict[str, Any]:
    return {"path": path, "start_offset_s": start, "duration_s": length, "timing": "none" if start is None else "filename",
            "reason": None, "cuts": [{"window": "w1", "start_s": a, "end_s": b} for a, b in cuts]}


def inputs_json(media: Sequence[Dict[str, Any]] = (), owner: Optional[Dict[str, Any]] = None, whole: bool = False,
                missing: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """inputs.json with one input per medium (speech or description), and a transcript when there is a video."""
    missing = missing or {}
    window = {**WINDOW, "id": "whole", "kind": "whole", "label": "Ridge of Ash Loop"} if whole else WINDOW
    items: List[Dict[str, Any]] = []
    for m in media:
        prefix, kind, origin = ("C", "clip_speech", "said") if m["kind"] == "clip" else ("P", "photo", "described")
        why = missing.get(m["id"])
        items.append({"id": f"{prefix}{m['id'][1:]}", "kind": kind, "origin": origin, "offset_s": m["offset_s"], "media": m["id"],
                      "windows": [window["id"]], "missing": why, "text": "" if why else f"words of {m['id']}"})
    if owner:
        items.append({"id": "T1", "kind": "transcript", "origin": "said", "offset_s": None, "media": None, "windows": [],
                      "missing": None, "text": "I kept walking."})
    return {"schema": 1, "activity": {"id": "invented-1", "title": "Ridge of Ash Loop", "date": "2026-02-03",
                                      "page_public": False, "page_urls": []},
            "selection": {"whole": whole, "windows": [window]}, "video": owner, "media": list(media), "inputs": items}


def write_run(run_dir: Path, data: Dict[str, Any], **state: Any) -> Dict[str, Any]:
    """The run on disk as section 4 leaves it, and its state."""
    folder = run_dir / "activity"
    (folder / "media").mkdir(parents=True, exist_ok=True)
    (folder / "inputs.json").write_text(json.dumps(data))
    (run_dir / "run.json").write_text(json.dumps({
        "status": "done", "profile": "prod", "language": "en", "activity": {"activity_id": "invented-1"},
        "input": {"kind": "activity", "path": str(folder / "selection.json")}}))
    return {"run_dir": str(run_dir), "activity_selection_path": str(folder / "selection.json"),
            "activity_inputs_path": str(folder / "inputs.json"), "video_date": "2026-02-03", "language": "en",
            "extraction_report": "REPORT", "blog_post_title": "keep walking",
            "blog_post_text": "**Title:** keep walking\n\n*02/03/26*\n\nI kept walking.\n", **state}


# --- a phone photo -----------------------------------------------------------------------------------------------


def _segment(marker: int, payload: bytes) -> bytes:
    return struct.pack(">BBH", 0xFF, marker, len(payload) + 2) + payload


def _ifd(entries: Sequence[Tuple[int, int, int, bytes]], offset: int) -> bytes:
    """A TIFF directory at ``offset``: (tag, type, count, value), values longer than 4 bytes right after it."""
    data_at = offset + 2 + 12 * len(entries) + 4
    head, tail = struct.pack("<H", len(entries)), b""
    for tag, kind, count, value in entries:
        head += struct.pack("<HHI", tag, kind, count)
        if len(value) <= 4:
            head += value.ljust(4, b"\0")
        else:
            head += struct.pack("<I", data_at + len(tail))
            tail += value
    return head + struct.pack("<I", 0) + tail


def _degrees(d: int, m: int, s: int) -> bytes:
    return struct.pack("<6I", d, 1, m, 1, s, 1)


def exif(orientation: int) -> bytes:
    """Orientation, the camera's make and a GPS directory (invented: 1 2' 3" S, 4 5' 6" W)."""
    make = b"InventedPhone\0"
    size = len(_ifd([(0x010F, 2, len(make), make), (0x0112, 3, 1, b""), (0x8825, 4, 1, b"")], 8))
    first = _ifd([(0x010F, 2, len(make), make), (0x0112, 3, 1, struct.pack("<H", orientation)),
                  (0x8825, 4, 1, struct.pack("<I", 8 + size))], 8)
    gps = _ifd([(1, 2, 2, b"S\0"), (2, 5, 3, _degrees(1, 2, 3)), (3, 2, 2, b"W\0"), (4, 5, 3, _degrees(4, 5, 6))], 8 + size)
    return b"Exif\0\0" + b"II*\0" + struct.pack("<I", 8) + first + gps


def phone_photo(jpeg: bytes, orientation: int) -> bytes:
    """``jpeg`` with the metadata of a phone: EXIF with GPS, XMP and IPTC."""
    xmp = b"http://ns.adobe.com/xap/1.0/\0<x:xmpmeta xmlns:x='adobe:ns:meta/'>" + XMP_MARK + b"</x:xmpmeta>"
    iptc = b"Photoshop 3.0\0" + IPTC_MARK + b"\x04\x04\0\0" + struct.pack(">I", 8) + b"\x1c\x02\x5a\0\x03Ash"
    assert jpeg[:2] == b"\xff\xd8"
    return jpeg[:2] + _segment(0xE1, exif(orientation)) + _segment(0xE1, xmp) + _segment(0xED, iptc) + jpeg[2:]


def segments(jpeg: bytes) -> List[Tuple[int, bytes]]:
    """(marker, payload) of every segment before the pixels."""
    assert jpeg[:2] == b"\xff\xd8"
    found, at = [], 2
    while jpeg[at + 1] != 0xDA:
        marker, size = jpeg[at + 1], struct.unpack(">H", jpeg[at + 2:at + 4])[0]
        found.append((marker, jpeg[at + 4:at + 2 + size]))
        at += 2 + size
    return found

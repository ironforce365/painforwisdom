"""The Short of an activity run: which clip or cut it can be made from, the choice, and the file
(spec 2027-01-01-activity-source 5.1 to 5.3).

``youtube_metadata`` shows ``candidates`` to the model, checks its answer with ``choose`` and has ``build`` write
``<run_dir>/youtube-upload/short.mp4``, the only file of an activity run that may be uploaded: phone videos carry the
place they were recorded at, and this one does not.

Standard library only: the console server imports it. Reasons never hold a path, a title or a label.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from pipeline import video_preview

LIMIT_S = {"short": 180.0}  # by the package's `kind`; a kind that is not here has no limit
UNKNOWN_PLACE = "the video's place in the activity is unknown"
NOT_COVERED = "the video does not cover the chosen segments"
NOTHING = "this activity has no video or clip to make it from"
TIMEOUT_S = 1800
PORTRAIT, LANDSCAPE = (1080, 1920), (1920, 1080)
FPS = 30

PROMPT = """
## THE SOURCE OF THE SHORT

This run starts from a recorded activity, so the video is not fixed yet: you also choose what it is made of. The
user message lists them under `## VIDEO CANDIDATES`: an id, the length, the window it belongs to and the input that
holds its speech.

Preference: him speaking one clear thought, in one piece. Join clips only when one alone does not carry the thought.

Add one more key to the JSON object, `source`:
- one `V` id as text, `"source": "V1"`; or
- a list of clip ids, `"source": ["M2"]`. Several are joined in the order they were recorded: `"source": ["M1", "M3"]`; or
- `"source": null` with `"reason": "one sentence"` when no candidate makes an honest Short. Then title and
  description stay empty, and `decision` in the block below is `skip`. That is a good result.

Use only listed ids. Never mix a `V` id with clips. Joined clips must stay within the limit the list gives.
Title and description say what the chosen source says, not what another input says. The blog post may be missing:
the Short does not need it.
"""


@dataclass(frozen=True)
class Candidate:
    id: str
    path: str  # absolute, or relative to the run dir
    length_s: float
    window: str  # what the model reads about its place: kind and times, never a label
    speech: str
    start_s: Optional[float] = None  # a cut of the owner's video; None: the whole file
    offset_s: Optional[float] = None  # a clip's place in the activity

    @property
    def is_clip(self) -> bool:
        return self.id.startswith("M")


class ShortError(RuntimeError):
    """No Short: the message is the reason the record, the package screen and the run page show."""


# --- candidates --------------------------------------------------------------------------------------------------


def _seconds(value: float) -> str:
    return f"{round(value, 1):g} s"


def _over(length_s: float, kind: str) -> Optional[str]:
    limit = LIMIT_S.get(kind)
    return f"{_seconds(length_s)} long, over the limit of {_seconds(limit)}" if limit and length_s > limit else None


def _clock(offset_s: float) -> str:
    minutes, seconds = divmod(int(offset_s), 60)
    return f"{minutes // 60}:{minutes % 60:02d}:{seconds:02d}"


def _window_text(data: Mapping[str, Any], ids: Sequence[str]) -> str:
    """Kind and times. The label is the activity's own name for a place, and the prompt never shows it."""
    if data["selection"]["whole"]:
        return "the whole activity"
    found = [w for w in data["selection"]["windows"] if w["id"] in ids]
    return ", ".join(f"{' '.join(w['kind'].split())} from {_clock(w['start_s'])} to {_clock(w['end_s'])}"
                     for w in found) or "not known"


def _speech(data: Mapping[str, Any], kind: str, media: Optional[str] = None) -> str:
    item = next((i for i in data["inputs"] if i["kind"] == kind and (media is None or i["media"] == media)), None)
    if item is None:
        return "none"
    return f"none ({' '.join(item['missing'].split())})" if item["missing"] else f"input {item['id']}"


def missing_reason(data: Mapping[str, Any], medium: Mapping[str, Any]) -> str:
    """Why a clip or photo without a file has none, as the input that stands for it says."""
    said = next((i["missing"] for i in data["inputs"] if i["media"] == medium["id"] and i["missing"]), None)
    return " ".join(said.split()) if said else f"the {medium['kind']} could not be downloaded"


def video_spans(data: Mapping[str, Any], video_duration_s: float) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
    """(the parts of the owner's video that belong to the selection, why it or a part of it does not).

    Each part is ``{"id", "window", "start_s", "end_s"}``, the times None for the whole file. With chosen windows the
    video is never used whole: most of it was recorded somewhere else."""
    video = data["video"]
    if video is None:
        return [], []
    if data["selection"]["whole"]:
        return [{"id": "V0", "window": "whole", "start_s": None, "end_s": None}], []
    if video["start_offset_s"] is None:
        return [], [{"id": "V0", "reason": UNKNOWN_PLACE}]
    if not video["cuts"]:
        return [], [{"id": "V0", "reason": NOT_COVERED}]
    spans, rejected = [], []
    for n, cut in enumerate(video["cuts"], 1):
        start, end = max(0.0, float(cut["start_s"])), min(float(cut["end_s"]), video_duration_s)
        if end <= start:
            rejected.append({"id": f"V{n}", "reason": NOT_COVERED})
        else:
            spans.append({"id": f"V{n}", "window": cut["window"], "start_s": start, "end_s": end})
    return spans, rejected


def candidates(data: Mapping[str, Any], kind: str,
               video_duration_s: Optional[float]) -> Tuple[List[Candidate], List[Dict[str, str]]]:
    """(what the Short can be made from, what it cannot and why). ``video_duration_s`` is the owner's video as
    measured; None: what inputs.json says."""
    found: List[Candidate] = []
    duration = float(data["video"]["duration_s"]) if data["video"] and video_duration_s is None else video_duration_s or 0.0
    spans, rejected = video_spans(data, duration)
    for span in spans:
        length = duration if span["start_s"] is None else span["end_s"] - span["start_s"]
        speech = _speech(data, "transcript")
        if span["start_s"] is not None and speech.startswith("input"):
            speech += " (of the full video, not only this part)"
        found.append(Candidate(span["id"], data["video"]["path"], length, _window_text(data, [span["window"]]), speech,
                               start_s=span["start_s"]))
    for medium in data["media"]:
        if medium["kind"] != "clip":
            continue
        length = medium.get("duration_s")
        if medium["path"] is None:
            rejected.append({"id": medium["id"], "reason": missing_reason(data, medium)})
        elif not isinstance(length, (int, float)) or length <= 0:
            rejected.append({"id": medium["id"], "reason": "its length could not be read"})
        else:
            windows = [w for i in data["inputs"] if i["media"] == medium["id"] for w in i["windows"]]
            found.append(Candidate(medium["id"], medium["path"], float(length), _window_text(data, windows),
                                   _speech(data, "clip_speech", medium["id"]), offset_s=medium["offset_s"]))
    over = {c.id: reason for c in found if (reason := _over(c.length_s, kind))}
    return [c for c in found if c.id not in over], rejected + [{"id": i, "reason": r} for i, r in over.items()]


def on_disk(run_dir: Path, data: Mapping[str, Any], kind: str) -> Tuple[List[Candidate], List[Dict[str, str]]]:
    """``candidates`` with the lengths the files have, and without the ones whose file is gone."""
    clips = [{**m, "duration_s": m.get("duration_s") or _length(run_dir / m["path"])}
             if m["kind"] == "clip" and m["path"] else m for m in data["media"]]
    measured = _length(Path(data["video"]["path"])) if data["video"] else None
    found, rejected = candidates({**data, "media": clips}, kind, measured)
    gone = {c.id for c in found if not (run_dir / c.path).is_file()}
    return ([c for c in found if c.id not in gone],
            rejected + [{"id": c.id, "reason": "its file is no longer there"} for c in found if c.id in gone])


def render(found: Sequence[Candidate], kind: str) -> str:
    """The candidate list of the user message."""
    limit = LIMIT_S.get(kind)
    head = "## VIDEO CANDIDATES\n" + (f"Limit: {_seconds(limit)}, joined clips together.\n" if limit else "")
    return head + "\n".join(
        f"- {c.id} | {'clip' if c.is_clip else 'his own video' if c.start_s is None else 'part of his own video'}"
        f" | {_seconds(c.length_s)} | window: {c.window} | speech: {c.speech}" for c in found) + "\n"


# --- the choice --------------------------------------------------------------------------------------------------


def choose(source: Any, found: Sequence[Candidate], rejected: Sequence[Mapping[str, str]], kind: str) -> List[Candidate]:
    """The candidates ``source`` names, clips in recorded order. ValueError says what is wrong with it."""
    ids = [source] if isinstance(source, str) else source
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
        raise ValueError("source must be one V id, a list of clip ids, or null")
    ids = list(dict.fromkeys(i.strip() for i in ids))
    known, refused = {c.id: c for c in found}, {r["id"]: r["reason"] for r in rejected}
    for i in ids:
        if i in refused and i not in known:
            raise ValueError(f"{i} cannot be used: {refused[i]}")
        if i not in known:  # the answer itself stays out of the reason: it is the model's text
            raise ValueError("source has an id that is not in the list")
    chosen = [known[i] for i in ids]
    if len(chosen) > 1 and not all(c.is_clip for c in chosen):
        raise ValueError("source mixes the video with other candidates: one V id alone, or clips only")
    over = _over(sum(c.length_s for c in chosen), kind)
    if over:
        raise ValueError(f"the joined clips are {over}")
    listed = [c.id for c in found]
    return sorted(chosen, key=lambda c: (c.offset_s is None, c.offset_s or 0.0, listed.index(c.id)))


def source_of(chosen: Sequence[Candidate]) -> Any:
    """The record's ``source``: a V id, or the list of clips."""
    return [c.id for c in chosen] if chosen[0].is_clip else chosen[0].id


def package_mode(configured: str) -> str:
    """The mode of every package of an activity run (1.1): the owner confirms before anything from it is public."""
    return "off" if configured == "off" else "manual"


# --- the file ----------------------------------------------------------------------------------------------------


def file_for(run_dir: Path) -> Path:
    return run_dir / "youtube-upload" / "short.mp4"


def is_activity_dir(run_dir: Path) -> bool:
    """Whether the run on disk has an activity (1.2). An unreadable run.json does not make it an ordinary run while the
    activity's own folder is there: that would bring the raw video back."""
    try:
        recorded = json.loads((run_dir / "run.json").read_text(encoding="utf-8")).get("activity") is not None
    except (OSError, ValueError, AttributeError):
        recorded = False
    return recorded or any((run_dir / "activity" / name).is_file() for name in ("selection.json", "inputs.json"))


def _probe(path: Path) -> Dict[str, Any]:
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
                             capture_output=True, text=True, timeout=60, check=True).stdout
        found = json.loads(out)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    return found if isinstance(found, dict) else {}


def _length(path: Path) -> Optional[float]:
    try:
        return float(_probe(path)["format"]["duration"]) or None
    except (KeyError, TypeError, ValueError):
        return None


def _picture(probed: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    return next((s for s in probed.get("streams", []) if s.get("codec_type") == "video"
                 and not (s.get("disposition") or {}).get("attached_pic")), None)


def _portrait(stream: Mapping[str, Any]) -> bool:
    """As it is shown: phones store a portrait video lying down, with a rotation beside it."""
    turns = [d.get("rotation") for d in stream.get("side_data_list", [])] + [(stream.get("tags") or {}).get("rotate")]
    rotation = next((int(float(t)) for t in turns if t is not None), 0)
    width, height = stream.get("width", 0), stream.get("height", 0)
    return (width > height) if rotation % 180 else (height > width)


_ENCODE = ["-c:v", "libx264", "-preset", "fast", "-crf", "20", "-c:a", "aac", "-b:a", "160k"]
# Streams are picked by hand: action cameras store the GPS track in a data stream of its own.
_CLEAN = ["-map_metadata", "-1", "-map_chapters", "-1", "-movflags", "+faststart", "-f", "mp4"]


def _sdr(path: Path) -> List[str]:
    return [video_preview.TONE_MAP] if video_preview.is_hdr(path) else []


def _remux(src: Path) -> List[str]:
    return ["-i", str(src), "-map", "0:V:0", "-map", "0:a:0?", "-c", "copy"]


def _cut(src: Path, start_s: float, length_s: float) -> List[str]:
    """Encoded anew: a stream copy would start at the keyframe before the window, outside the selection."""
    filters = ",".join([*_sdr(src), "scale=trunc(iw/2)*2:trunc(ih/2)*2", "format=yuv420p"])
    return ["-ss", f"{start_s:.3f}", "-t", f"{length_s:.3f}", "-i", str(src), "-map", "0:V:0", "-map", "0:a:0?",
            "-vf", filters, *_ENCODE]


def _join(sources: Sequence[Path], lengths: Sequence[float]) -> List[str]:
    probed = [_probe(src) for src in sources]
    pictures = [_picture(p) for p in probed]
    upright = sum(1 for s in pictures if s and _portrait(s))
    width, height = PORTRAIT if upright * 2 > len(sources) else LANDSCAPE
    graph: List[str] = []
    for n, src in enumerate(sources):
        fit = [*_sdr(src), f"scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2",
               f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2", "setsar=1", f"fps={FPS}", "format=yuv420p",
               "setpts=PTS-STARTPTS"]
        graph.append(f"[{n}:V:0]{','.join(fit)}[v{n}]")
        shape = "aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo"
        if any(s.get("codec_type") == "audio" for s in probed[n].get("streams", [])):
            graph.append(f"[{n}:a:0]aresample=48000:async=1:first_pts=0,{shape}[a{n}]")
        else:
            graph.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={lengths[n]:.3f},{shape}[a{n}]")
    graph.append("".join(f"[v{n}][a{n}]" for n in range(len(sources))) + f"concat=n={len(sources)}:v=1:a=1[v][a]")
    return [*(arg for src in sources for arg in ("-i", str(src))), "-filter_complex", ";".join(graph),
            "-map", "[v]", "-map", "[a]", *_ENCODE]


def _failure(stderr: str, sources: Sequence[Path], out: Path) -> str:
    """ffmpeg's last line without the paths: a phone names its files by day and second."""
    last = next((line.strip() for line in reversed(stderr.splitlines()) if line.strip()), "it failed")
    for path in (*sources, out):
        last = last.replace(str(path), "the file").replace(path.name, "the file")
    return re.sub(r"(?:/[^\s:'\"]+)+", "the file", last)[:200]


def build(run_dir: Path, chosen: Sequence[Candidate]) -> Path:
    """Write short.mp4 from ``chosen``, whole or not at all. ShortError says why there is none."""
    sources = [run_dir / c.path for c in chosen]  # an absolute path stays as it is
    first = chosen[0]
    if len(chosen) > 1:
        args = _join(sources, [c.length_s for c in chosen])
    elif first.start_s is not None:
        args = _cut(sources[0], first.start_s, first.length_s)
    else:
        args = _remux(sources[0])
    out = file_for(run_dir)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".short.{os.getpid()}.tmp")
    try:
        done = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args, *_CLEAN, str(tmp)],
                              capture_output=True, text=True, errors="replace", timeout=TIMEOUT_S)
        if done.returncode != 0:
            raise ShortError(f"ffmpeg could not make the file: {_failure(done.stderr, sources, tmp)}")
        if not _picture(_probe(tmp)) or not _length(tmp):  # a cut past the end exits 0 and writes no frame
            raise ShortError("ffmpeg made a file without a picture")
        os.replace(tmp, out)
    except subprocess.TimeoutExpired:
        raise ShortError(f"ffmpeg took longer than {TIMEOUT_S} s") from None
    except OSError as exc:
        raise ShortError(f"the file could not be made: {type(exc).__name__}") from None
    finally:
        tmp.unlink(missing_ok=True)
    return out

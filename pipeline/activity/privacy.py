"""The check before anything made from a recorded activity is published (spec 2027-01-01-activity-source 7.2).

``check`` gives what must not be published at all (a link to the activity or to the service, a file that is not the
run's) and what the owner has to read and confirm first (names, a place, a photo). A run without an activity gets
neither. Each text says which field and what was found, so that confirming one never covers another.

Standard library only: the console server and the publisher both import it.
"""
from __future__ import annotations

import html
import json
import re
import unicodedata
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import unquote, urlsplit

from pipeline import runtime
from pipeline.activity import config, decisions, inputs, short

GENERIC_LABEL_WORDS = {"climb", "stretch", "lap"}  # a label of only these and numbers names no place
ASSET_DIRS = ("wordpress-draft", "youtube-upload")
PICTURE = "featured_image"
NO_TERMS = ("Names of places could not be listed: the extraction gave no list. "
            "Read every field for names of places and people.")
UNREADABLE = "the activity's own file (activity/inputs.json) cannot be read, so links to the activity cannot be checked"

_NUMBER = r"[-+\u2212]?\d{1,3}"
_COORDINATES = tuple(re.compile(p, re.IGNORECASE) for p in (
    # 12.345, -67.890 and 12.345 N 67.890 W: three decimals, side by side
    rf"(?<![\d.,]){_NUMBER}\.\d{{3,}}[\s°º]*[NSEWO]?[\s,;/|()]{{1,4}}{_NUMBER}\.\d{{3,}}",
    # lat 12.3456, lon -67.8901 and 12,3456 / 67,8901: four decimals, so no distance, with a few words between
    rf"(?<![\d.,]){_NUMBER}[.,]\d{{4,}}\D{{1,20}}?{_NUMBER}[.,]\d{{4,}}",
    # 12°34'N 67°8'9"W: a degree sign and a compass letter, twice
    r"\d{1,3}(?:[.,]\d+)?\s*[°º][\d\s.,'\u2019\u2032\"\u201d\u2033]*[NSEWO]\b.{0,12}?"
    r"\d{1,3}(?:[.,]\d+)?\s*[°º][\d\s.,'\u2019\u2032\"\u201d\u2033]*[NSEWO]\b",
    # N 12° 34.5' W 67° 8.9'
    r"\b[NS]\s*\d{1,3}(?:[.,]\d+)?\s*[°º].{0,16}?\b[EWO]\s*\d{1,3}(?:[.,]\d+)?\s*[°º]",
))


# --- text --------------------------------------------------------------------------------------------------------


def _fold(text: str) -> str:
    """Without case, accents and invisible characters, which would split a word nobody sees split."""
    plain = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in plain if not unicodedata.combining(c) and unicodedata.category(c) != "Cf")


def _plain(text: str) -> str:
    """The text as a reader gets it: HTML entities and percent escapes undone."""
    for _ in range(3):  # escaped twice is still readable once rendered
        text = unquote(html.unescape(text))
    return text


def _words(text: str) -> List[str]:
    return re.findall(r"[^\W_]+", _fold(text))


def _term(text: str) -> Optional[re.Pattern[str]]:
    """Matches the term as whole words in a folded text. Anything but a letter or digit may stand between its words,
    nothing included: a slug has hyphens there, a hashtag nothing."""
    joined = r"[\W_]*".join(_words(text))
    return re.compile(rf"(?<![^\W_]){joined}(?![^\W_])") if joined else None


def _texts(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _texts(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _texts(item)


def _field_texts(fields: Mapping[str, Any]) -> Iterator[Tuple[str, str]]:
    for name, value in fields.items():
        for text in _texts(value):
            yield name, text


# --- what the run knows ------------------------------------------------------------------------------------------


def _object(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _activity_inputs(run_dir: Path) -> Optional[Dict[str, Any]]:
    try:
        return inputs.load(run_dir / "activity" / "inputs.json")
    except (OSError, ValueError):
        return None


def _names(data: Mapping[str, Any], terms: Sequence[str]) -> Iterator[Tuple[str, str]]:
    """(what it is, the name) of everything a field must not say unseen; the same name only once."""
    labels = [w["label"] for w in data["selection"]["windows"]
              if not all(word in GENERIC_LABEL_WORDS or word.isnumeric() for word in _words(w["label"]))]
    seen = set()
    for what, names in (("the activity's title", [data["activity"]["title"]]), ("the name of a chosen part", labels),
                        ("a private name", terms)):
        for name in names:
            key = tuple(_words(name))
            if key and key not in seen:
                seen.add(key)
                yield what, name


# --- blocks ------------------------------------------------------------------------------------------------------


def _link_text(text: str) -> str:
    """The text as a browser would follow it: Markdown's backslashes undone too."""
    return _fold(re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", _plain(text)))


def _host_forms(host: str) -> Iterable[str]:
    """The host as written and as an international name is encoded."""
    forms = {_link_text(host)}
    for convert in (lambda h: h.encode("idna").decode("ascii"), lambda h: h.encode("ascii").decode("idna")):
        try:
            forms.add(_link_text(convert(host)))
        except UnicodeError:
            pass
    return sorted(forms)


def _host_pattern(host: str) -> str:
    return rf"(?<![^\W_])(?:{'|'.join(re.escape(h) for h in _host_forms(host))})"


def _page_pattern(url: str) -> Optional[re.Pattern[str]]:
    """Matches the page's address with or without its scheme, a port or a closing slash, but not a longer id."""
    try:
        parts = urlsplit(url.strip())
        host = parts.hostname
    except ValueError:
        parts, host = None, None
    if parts is None or host is None:
        plain = _link_text(url.strip()).rstrip("/")
        return re.compile(rf"{re.escape(plain)}(?![^\W_])") if plain else None
    path = "/+".join(re.escape(p) for p in _link_text(parts.path).rstrip("/").split("/"))
    query = re.escape(_link_text(f"?{parts.query}")) if parts.query else ""
    slash = "/*" if query else ""
    return re.compile(rf"{_host_pattern(host)}(?::\d+)?{path}{slash}{query}(?![^\W_])")


def _link_blocks(run_dir: Path, data: Optional[Mapping[str, Any]], fields: Mapping[str, Any]) -> List[str]:
    record = _object(run_dir / "run.json")
    host = config.service_host(str(record.get("profile") or ""))
    service = re.compile(rf"{_host_pattern(host)}(?![^\W_])") if host else None
    pages = [p for p in map(_page_pattern, data["activity"]["page_urls"] if data else []) if p]
    found = []
    for name, text in _field_texts(fields):
        plain = _link_text(text)
        if service and service.search(plain):
            found.append(f"{name}: has a link to the activity service: remove it")
        if any(p.search(plain) for p in pages):
            found.append(f"{name}: has a link to the activity's page: remove it")
    return found


def _own_files(run_dir: Path) -> List[Path]:
    """The run's own input, where it was launched from and where the run archived it. An activity is no file to publish."""
    source = _object(run_dir / "run.json").get("input")
    if not isinstance(source, dict) or source.get("kind") == "activity" or not isinstance(source.get("path"), str):
        return []
    launched = (runtime.PROJECT_ROOT / source["path"]).resolve()
    return [launched, (run_dir.parent / "source" / launched.name).resolve()]


def _asset_blocks(run_dir: Path, assets: Sequence[Any]) -> List[str]:
    folders = [(run_dir / name).resolve() for name in ASSET_DIRS]
    own = _own_files(run_dir)
    found = []
    for asset in assets:
        asset = asset if isinstance(asset, dict) else {}
        path = asset.get("path")
        real = Path(path).resolve() if isinstance(path, str) and path else None  # through any symbolic link
        if real is None or not (real in own or any(real.is_relative_to(f) for f in folders)):
            found.append(f"{asset.get('role') or 'a file'}: is not one of this run's own files, so it is not published")
    return found


# --- warnings ----------------------------------------------------------------------------------------------------


def _name_warnings(data: Mapping[str, Any], terms: Sequence[str], fields: Mapping[str, Any]) -> List[str]:
    names = [(what, name, _term(name)) for what, name in _names(data, terms)]
    found = []
    for field, text in _field_texts(fields):
        forms = {_fold(text), _fold(_plain(text))}  # as written too: a name may itself hold what looks like an escape
        found += [f"{field}: contains {what}, “{decisions.one_line(name)}”." for what, name, pattern in names
                  if pattern and any(pattern.search(form) for form in forms)]
    return found


def _place_warnings(fields: Mapping[str, Any]) -> List[str]:
    found = []
    for field, text in _field_texts(fields):
        plain = _plain(text)
        matches = (m for p in _COORDINATES for m in p.finditer(plain))
        found += [f"{field}: contains what looks like coordinates, “{decisions.one_line(m.group(0))}”." for m in matches]
    place = decisions.one_line(" ".join(_texts(fields.get("location"))))
    return found + ([f"location: names a place, “{place}”."] if place else [])


def _picture_warning(run_dir: Path, data: Mapping[str, Any], assets: Sequence[Any]) -> Optional[str]:
    """The picture is a photo, or may be one: the frames of a run do not say which of them were photos."""
    picture = next((a for a in assets if isinstance(a, dict) and a.get("role") == PICTURE), None)
    photos = {m["id"] for m in data["media"] if m["kind"] == "photo"}
    if picture is None or not photos:
        return None
    edit = picture.get("edit")
    which = f"The picture ({edit.get('frame')})" if isinstance(edit, dict) else "The picture"
    source = None if isinstance(edit, dict) else _object(decisions.path_for(run_dir, "extract_image")).get("source")
    only_photos = not data["video"] and len(photos) == len(data["media"])
    if only_photos or source in photos:
        return f"{which} comes from a photo: check what the photo shows."
    if isinstance(source, str) and source:
        return None
    return f"{which} may come from a photo: check what the photo shows."


def check(run_dir: Path, target: str, fields: Mapping[str, Any], assets: Sequence[Any]) -> Tuple[List[str], List[str]]:
    """(blocks, warnings) of publishing ``fields`` and ``assets`` to ``target``; both empty without an activity.

    The rules are the same for every target today; the name is there so that a target can get its own."""
    del target
    run_dir = Path(run_dir)
    if not short.is_activity_dir(run_dir):
        return [], []
    data = _activity_inputs(run_dir)
    blocks = _link_blocks(run_dir, data, fields) + _asset_blocks(run_dir, assets)
    if data is None:
        return [UNREADABLE, *blocks], []
    terms = decisions.private_terms(run_dir)
    warnings = _name_warnings(data, terms or [], fields) + _place_warnings(fields)
    picture = _picture_warning(run_dir, data, assets)
    warnings += [picture] if picture else []
    warnings += [NO_TERMS] if terms is None else []
    return list(dict.fromkeys(blocks)), list(dict.fromkeys(warnings))

"""C9 publish package: read, atomic write, lock, field validation (spec 2026-11-03-console-operability §1.2).

Standard library only: the UI server imports this module and must not reach a client that reads secrets.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import urlparse

from pipeline import post_override
from pipeline.post_guard import non_post_reason
from pipeline.publish.post_text import split_post
from pipeline.publish.specs import field_spec  # noqa: F401 - historical home

NODE_DIRS = {"wordpress": "wordpress-draft", "youtube": "youtube-upload", "blog": "blog-publish"}


def package_path(run_dir: Path, target: str) -> Path:
    return run_dir / NODE_DIRS[target] / "package.json"


def lock_path(run_dir: Path, target: str) -> Path:
    return run_dir / NODE_DIRS[target] / "publish.lock"


def read(run_dir: Path, target: str) -> Optional[dict]:
    """None for an unknown target or a run without that package."""
    if target not in NODE_DIRS:
        return None
    try:
        return json.loads(package_path(run_dir, target).read_text())
    except FileNotFoundError:
        return None


def write(run_dir: Path, package: dict) -> dict:
    """Atomic replace, stamps `updated_at`, returns what was written."""
    written = {**package, "updated_at": time.time()}
    path = package_path(run_dir, package["target"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".package.json.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(written, indent=2))
    os.replace(tmp, path)
    return written


def new_package(target: str, mode: str, fields: dict, field_specs: dict, readonly: Optional[dict] = None,
                assets: Optional[list[dict]] = None) -> dict:
    return {"schema": 1, "target": target, "mode": mode, "status": "pending", "fields": fields,
            "field_specs": field_specs, "readonly": readonly or {}, "assets": assets or [], "result": None,
            "error": None, "updated_at": time.time()}


def replay_mode(existing: Optional[dict], configured: str) -> str:
    """The mode of a node's replay: a package already there auto-publishes only if it says so (prepare writes `manual`)."""
    return existing["mode"] if existing and configured == "auto" else configured


def kept_on_replay(existing: Optional[dict], fresh: dict) -> dict:
    """What a node writes when it replays: the user's edits, the mode and the outcome survive; the rest is rebuilt.
    So does a picture the user edited (an asset with an `edit`), while its file exists."""
    if existing is None:
        return fresh
    edited = [a for a in existing.get("assets", [])
              if a.get("role") == "featured_image" and "edit" in a and Path(a["path"]).is_file()]
    if edited:
        fresh = {**fresh, "assets": edited + [a for a in fresh["assets"] if a["role"] != "featured_image"]}
    return {**fresh, "fields": {**fresh["fields"], **existing["fields"]}, "mode": existing["mode"],
            "status": existing["status"], "error": existing["error"]}


def acquire_lock(run_dir: Path, target: str, pid: int) -> bool:
    """O_EXCL create holding `pid`; False when a publish already holds the lock."""
    try:
        fd = os.open(lock_path(run_dir, target), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w") as f:
        f.write(str(pid))
    return True


def set_lock_pid(run_dir: Path, target: str, pid: int) -> None:
    """Hand the lock to the spawned publisher; no-op when it already finished and removed the lock."""
    try:
        fd = os.open(lock_path(run_dir, target), os.O_WRONLY | os.O_TRUNC)
    except FileNotFoundError:
        return
    with os.fdopen(fd, "w") as f:
        f.write(str(pid))


def lock_pid(run_dir: Path, target: str) -> Optional[int]:
    """The holder's pid; None when there is no lock or it names no pid."""
    try:
        return int(lock_path(run_dir, target).read_text())
    except (FileNotFoundError, ValueError):
        return None


def release_lock(run_dir: Path, target: str) -> None:
    lock_path(run_dir, target).unlink(missing_ok=True)


_DATETIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")  # what <input type="datetime-local"> gives, local time


def _valid_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc) and not any(c in value for c in ' \t\r\n"<>')


def _field_errors(name: str, spec: dict, value: Any, required: bool = True) -> list[str]:
    type_, max_ = spec["type"], spec.get("max")
    if type_ == "tags":
        if not isinstance(value, list) or not all(isinstance(t, str) for t in value):
            return [f"{name}: must be a list of strings"]
        empty, size = not value, sum(len(t) for t in value)
    elif not isinstance(value, str):
        return [f"{name}: must be a string"]
    else:
        empty, size = not value.strip(), len(value)
    if required and spec.get("required") and empty:
        return [f"{name}: required"]
    if max_ is not None and size > max_:
        return [f"{name}: over max {max_}"]
    if type_ == "enum" and value not in (spec.get("options") or []):
        return [f"{name}: must be one of {spec.get('options')}"]
    if type_ == "url" and value and not _valid_url(str(value)):
        return [f"{name}: not an http(s) url"]
    if type_ == "datetime" and value and not _DATETIME.fullmatch(value):
        return [f"{name}: not a date and time (YYYY-MM-DDTHH:MM)"]
    return []


LINK_MARKER = "[[link:"


def marker_errors(fields: dict) -> list[str]:
    """Fields holding the writer's `[[link:<slug>]]` marker: nothing resolves it, so it would publish as raw text."""
    return [f"{name}: contains an unresolved {LINK_MARKER}...]] marker; rewrite that sentence before publishing"
            for name, value in fields.items() if isinstance(value, str) and LINK_MARKER in value]


def non_post_input(fields: dict) -> Optional[tuple[str, str]]:
    """The (title, body) the non-post check reads from a package's fields; None without both (YouTube).

    The title header put back lets split_post drop the rest of a WordPress body's header (Shape, stamp, video
    line: split_post reads Shape only after a title); a blog body has no header and comes out unchanged."""
    title, body = fields.get("title"), fields.get("body")
    if not (isinstance(title, str) and isinstance(body, str)):
        return None
    return title, split_post(f"**Title:** {' '.join(title.split())}\n{body}").body


def non_post_errors(fields: dict, accepted: Iterable[str] = ()) -> list[str]:
    """A package whose `title` and `body` are not a post (a writer refusal or a meta reply to the requester):
    it must never be published. Packages without both fields (YouTube) are not checked.

    `accepted`: fingerprints from the run's `pipeline.post_override` record. A flagged title and body whose
    fingerprint is among them passes (an operator accepted exactly that text); any edit makes it fail again."""
    pair = non_post_input(fields)
    if pair is None:
        return []
    reason = non_post_reason(*pair)
    if reason and post_override.fingerprint(*pair) in frozenset(accepted):
        return []
    field = "title" if reason and reason.endswith("empty title") else "body"
    return [f"{field}: {reason}; this is not a blog post, nothing is published"] if reason else []


def validate_fields(package: dict, fields: dict, required: bool = True) -> list[str]:
    """One `<field>: <problem>` string per bad field; empty means valid. A `tags` max counts total characters.

    `required=False` is a save: types and max only, a draft may be incomplete. `required=True` (Publish) also
    runs `run_target`'s refusals (`marker_errors`, `non_post_errors`), so the confirm shows them before Publish.
    """
    specs = package["field_specs"]
    errors = [f"{name}: unknown field" for name in fields if name not in specs]
    for name, spec in specs.items():
        if name in fields:
            errors += _field_errors(name, spec, fields[name], required)
        elif required and spec.get("required"):
            errors.append(f"{name}: required")
    if required:
        # A field already reported (an empty title is `title: required`) is not reported again as a non-post.
        bad = {e.split(":", 1)[0] for e in errors}
        # The override copy the node put in the package (`pipeline.post_override.package_copy`); `run_target`
        # checks the run's own record again before anything is published.
        accepted = post_override.package_fingerprints(package)
        errors += marker_errors(fields) + [e for e in non_post_errors(fields, accepted) if e.split(":", 1)[0] not in bad]
    return errors

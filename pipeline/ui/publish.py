"""C3 publish API logic (spec 2026-11-03-console-operability §6.4). Never imports a client that reads secrets."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Optional, Sequence
from urllib.parse import quote

from pipeline import publishing_config, runtime
from pipeline.activity import decisions, privacy, short
from pipeline.publish import blog, package, post_text, specs, video_meta
from pipeline.ui import launcher, picture, runs
from pipeline.ui.settings import Settings

PUBLISHER_DIED = "publisher died before recording a result"
UNPUBLISHER_DIED = "unpublish died before recording a result: check the page and unpublish again"
BUSY = {"publishing", "unpublishing"}
CHANGED_ELSEWHERE = ("the package changed elsewhere (another tab, a Prepare or the run) since this form was loaded: "
                     "reload it, then save again")


def version(pkg: dict) -> str:
    """What a save says it was made from: a hash of the package as stored. Any write changes it, whatever the clock."""
    stored = {k: v for k, v in pkg.items() if k != "version"}
    return hashlib.sha256(json.dumps(stored, sort_keys=True).encode()).hexdigest()[:16]


def versioned(pkg: dict) -> dict:
    """The package as the API hands it out: with its `version`, which is never written to package.json."""
    return {**pkg, "version": version(pkg)}


def _need_version(from_version: Optional[str]) -> None:
    """A request that writes form fields says which package the form was loaded from (decisions 2026-12-09)."""
    if not from_version:
        raise PublishError(400, {"detail": "version: required, the version of the package this form was loaded from"})


def _same_version(pkg: dict, from_version: str) -> None:
    """Called under the package lock: no write can land between this check and the caller's own."""
    if version(pkg) != from_version:
        raise PublishError(409, {"detail": CHANGED_ELSEWHERE, "conflict": "version"})


class PublishError(Exception):
    def __init__(self, status: int, body: dict[str, Any]):
        super().__init__(str(body))
        self.status, self.body = status, body


def reconcile(rd: Path, target: str) -> Optional[dict]:
    """Read the package; a publisher killed before its `finally` must not wedge it in `publishing` forever."""
    if target not in package.NODE_DIRS:
        return None
    lock_exists = package.lock_path(rd, target).exists()
    holder = package.lock_pid(rd, target)  # a lock naming no pid counts as live
    pkg = package.read(rd, target)  # after the lock: a publisher writes its result before it releases
    if pkg is None:
        return None
    dead = holder is not None and not runs.pid_alive(holder)
    if dead:
        package.release_lock(rd, target)
    if pkg["status"] == "publishing" and (dead or not lock_exists):
        return package.write(rd, {**pkg, "status": "failed", "error": PUBLISHER_DIED})
    if pkg["status"] == "unpublishing" and (dead or not lock_exists):  # the post may still be live
        return package.write(rd, {**pkg, "status": "published", "error": UNPUBLISHER_DIED})
    return pkg


def list_packages(rd: Path) -> dict:
    return {t: versioned(pkg) for t in package.NODE_DIRS if (pkg := reconcile(rd, t)) is not None}


def readiness(rd: Path, pkg: Optional[dict] = None) -> list[str]:
    """What the run's own files say against publishing it (io-8fc1eff4). Any warning needs an explicit acknowledge.

    With a package, also what the privacy check warns about in its fields and picture (activity runs only)."""
    warnings = []
    if (rd / "painforwisdom-writer" / "DECLINED.md").is_file():
        warnings.append("The writer declined to write this post (painforwisdom-writer/DECLINED.md).")
    report = rd / "coaching-thought-extractor" / "extraction_report.md"
    raw = runtime.parse_extraction_field(report.read_text(), "Content Quality") if report.is_file() else None
    quality = raw.split()[0].strip("*.,:") if raw and raw.split() else ""
    if quality.lower() in {"weak", "flagged"}:
        warnings.append(f"The extraction rated the content {quality.capitalize()}.")
    verdict = runs._record(rd, None)["verdict"]
    if verdict != "PASS":
        warnings.append(f"The validator verdict is {verdict or 'missing'}, not PASS.")
    return warnings + (privacy.check(rd, pkg["target"], pkg["fields"], pkg.get("assets") or [])[1] if pkg else [])


def overview(settings: Settings, rd: Path) -> dict:
    targets = list_packages(rd)
    rec = runs._record(rd, None)
    # What the privacy check says depends on the target's own fields, so an activity run has a list per package too.
    own = {"target_warnings": {t: readiness(rd, pkg) for t, pkg in targets.items()}} if short.is_activity_dir(rd) else {}
    return {"targets": targets, "prepare": {t: _prepare_state(settings, rd, rec, t, t in targets) for t in package.NODE_DIRS},
            "warnings": readiness(rd), **own}


# --- prepare: a package for a run older than the feature, from the run's files -------


_TITLE = re.compile(r"^\s*(?:\*\*Title:\*\*|#)\s+(.+?)\s*$", re.MULTILINE)
_DATED = re.compile(r"PXL_\d{8}_|\d{4}-\d{2}-\d{2}")
_EXCERPT_WORDS = 50


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _strs(value: Any) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _capped(value: Any, name: str, target_specs: dict) -> str:
    max_ = target_specs[name]["max"]
    text = value if isinstance(value, str) else ""
    return text[:max_] if max_ else text


def _blog_source(rd: Path) -> Optional[tuple[str, str]]:
    """(title, body) from the WordPress bundle, else from the writer's output."""
    post = rd / "wordpress-draft" / "post.md"
    blog = rd / "painforwisdom-writer" / "blog_post.md"
    text = blog.read_text() if blog.is_file() else ""
    m = _TITLE.search(text)
    if post.is_file():
        return (m.group(1) if m else ""), post.read_text()
    if not text:
        return None
    return (m.group(1), (text[:m.start()] + text[m.end():]).strip() + "\n") if m else ("", text)


def _input_video(rd: Path, rec: dict) -> Optional[Path]:
    path = runs.input_file(rd, rec)
    return path if path and launcher.input_kind(path.name) == "video" else None


def _recorded_video(rd: Path, rec: dict) -> Optional[Path]:
    """`_input_video`, else the video the run was launched on though it is gone: the reason can then name it."""
    found, path = _input_video(rd, rec), rec["input"].get("path")
    if found or not path or launcher.input_kind(Path(str(path)).name) != "video":
        return found
    return runtime.PROJECT_ROOT / str(path)


def _mmddyy(path: Optional[str]) -> str:
    """The date in the input's name; date_from_filename would answer today for an undated one."""
    if not path or not _DATED.search(Path(path).name):
        return ""
    y, m, d = runtime.date_from_filename(path).split("-")
    return f"{m}/{d}/{y[2:]}"


def _wordpress_package(rd: Path, rec: dict, config: dict, source: tuple[str, str]) -> dict:
    title, body = source
    meta = _read_json(rd / "wordpress-draft" / "meta.json")
    featured = next(iter(sorted((rd / "wordpress-draft").glob("featured.*"))), None)
    url = meta.get("youtube_url")
    fields = {
        "title": _capped(meta.get("title") or title, "title", specs.WORDPRESS),
        "body": body,
        "excerpt": _capped(meta.get("excerpt") or " ".join(body.split()[:_EXCERPT_WORDS]), "excerpt", specs.WORDPRESS),
        "tags": _strs(meta.get("tags")) or ["painforwisdom", *config["default_tags"]],
        "categories": list(config["categories"]),
        "status": config["status"],
        "youtube_url": url if isinstance(url, str) and not package.validate_fields(
            {"field_specs": {"youtube_url": specs.WORDPRESS["youtube_url"]}}, {"youtube_url": url}) else "",
    }
    readonly = {"date_mmddyy": meta.get("date_mmddyy") or _mmddyy(rec["input"].get("path")),
                "notion_blog_url": meta.get("notion_blog_url", ""), "notion_blog_page_id": meta.get("notion_blog_page_id", "")}
    assets = [{"role": "featured_image", "path": str(featured.resolve())}] if featured else []
    return package.new_package("wordpress", "manual", fields, specs.WORDPRESS, readonly=readonly, assets=assets)


def _blog_package(rd: Path, rec: dict, source: tuple[str, str]) -> dict:
    title, body = source
    meta = _read_json(rd / "wordpress-draft" / "meta.json")
    url, path = meta.get("youtube_url"), rec["input"].get("path")
    date = meta.get("video_date") or (runtime.date_from_filename(path) if path and _DATED.search(Path(path).name) else "")
    return blog.new_package(
        "manual", title=meta.get("title") or title, body=post_text.post_body(body), excerpt=_blog_summary(body),
        tags=_strs(meta.get("tags")) or ["painforwisdom"], date=date[:10] if isinstance(date, str) else "",
        youtube_url=url if isinstance(url, str) and not package.validate_fields(
            {"field_specs": {"youtube_url": specs.BLOG["youtube_url"]}}, {"youtube_url": url}) else "",
        notion_blog_page_id=meta.get("notion_blog_page_id", ""), image=picture.automatic_file(rd))


def _blog_summary(post_md: str) -> str:
    """The post's Excerpt block, else its opening words: the same reading as the run-time blog package."""
    return post_text.post_excerpt(post_md, max_words=_EXCERPT_WORDS)


def _youtube_package(rd: Path, config: dict, video: Path, language: str) -> dict:
    meta = _read_json(rd / "youtube-upload" / "metadata.json")
    title, description = meta.get("title"), meta.get("description")
    readonly: dict[str, Any] = {"duration_s": None}
    if not meta:
        readonly["warning"] = "no metadata.json"
    blog = _blog_source(rd)
    if blog and not (title and description):  # a run older than the metadata node recorded both empty
        title, description = title or blog[0], description or _blog_summary(blog[1])
        readonly["warning"] = "Title or description comes from the blog post: review it before publishing."
    fields = {
        "title": _capped(title, "title", specs.YOUTUBE),
        "description": _capped(description, "description", specs.YOUTUBE),
        "tags": _strs(meta.get("tags")),
        "privacy_status": config["privacy_status"],
        "kind": config["kind"],
        **video_meta.youtube_fields(video, language),
    }
    return package.new_package("youtube", "manual", fields, specs.YOUTUBE, readonly=readonly,
                               assets=[{"role": "video", "path": str(video)}])


def _prepare_state(settings: Settings, rd: Path, rec: dict, target: str, exists: bool) -> dict:
    profile = rec["profile"] or settings.profile
    mode = publishing_config.load(profile)[target]["mode"]
    if exists:
        reason = "a package already exists"
    elif rec["status"] in runs.ACTIVE:
        reason = "the run is still active"
    elif mode == "off":
        reason = f"{target} publishing is off for profile {profile}"
    elif target in {"wordpress", "blog"}:
        reason = None if _blog_source(rd) else "this run has no blog post"
    elif short.is_activity_dir(rd):  # never the raw video: it says where it was recorded
        why = decisions.one_line(_read_json(decisions.path_for(rd, "youtube_metadata")).get("reason"))
        reason = None if short.file_for(rd).is_file() else f"this run made no Short{f': {why}' if why else ''}"
    else:
        reason = None if _input_video(rd, rec) else "this run has no video"
    return {"can": reason is None, "reason": reason, "mode": mode}


def prepare(settings: Settings, run_id: str, target: str) -> dict:
    """Build the package from the run's files. Its mode is `manual` whatever the config says: nothing auto-publishes it."""
    rd = runs.run_dir(settings.processed_root, run_id)
    if rd is None or target not in package.NODE_DIRS:
        raise PublishError(404, {"detail": "unknown run or target"})
    rec = runs._record(rd, None)
    state = _prepare_state(settings, rd, rec, target, reconcile(rd, target) is not None)
    if not state["can"]:
        conflict = reconcile(rd, target) is not None or rec["status"] in runs.ACTIVE
        raise PublishError(409 if conflict else 422, {"detail": state["reason"]})
    catalog = publishing_config.load(rec["profile"] or settings.profile)
    config = catalog[target]
    package.package_path(rd, target).parent.mkdir(parents=True, exist_ok=True)
    if not package.acquire_lock(rd, target, os.getpid()):
        raise PublishError(409, {"detail": "publishing"})
    try:
        if package.read(rd, target) is not None:
            raise PublishError(409, {"detail": "a package already exists"})
        if target == "wordpress":
            return versioned(package.write(rd, _wordpress_package(rd, rec, config, _blog_source(rd))))
        if target == "blog":
            return versioned(package.write(rd, _blog_package(rd, rec, _blog_source(rd))))
        activity = short.is_activity_dir(rd)
        pkg = _youtube_package(rd, config, short.file_for(rd) if activity else _input_video(rd, rec),
                               rec["language"] or catalog["language"])
        if activity:  # where and when stays out of anything published
            pkg["fields"].update(recording_date="", location="")
        return versioned(package.write(rd, pkg))
    finally:
        package.release_lock(rd, target)


def frames(settings: Settings, run_id: str) -> dict:
    """The frames the blog post's picture can be cut from, and the edit saved now (None: the automatic picture)."""
    rd = runs.run_dir(settings.processed_root, run_id)
    if rd is None:
        raise PublishError(404, {"detail": "unknown run"})
    rec = runs._record(rd, None)
    got = picture.state(rd, _recorded_video(rd, rec), rec["status"] in runs.ACTIVE)
    if got["state"] != "ready":
        return got
    base = f"/api/runs/{quote(run_id, safe='')}/publish/{picture.TARGET}/frames"
    listed = [{**f, "url": f"{base}/{quote(f['file'], safe='')}"} for f in got["frames"]["frames"]]
    return {"state": "ready", "frames": {**got["frames"], "frames": listed},
            "current": picture.current(package.read(rd, picture.TARGET))}


def frame_file(settings: Settings, run_id: str, name: str) -> Optional[Path]:
    rd = runs.run_dir(settings.processed_root, run_id)
    return picture.frame_file(rd, name) if rd is not None else None


def save(settings: Settings, run_id: str, target: str, fields: dict, from_version: Optional[str], *,
         image: Any = None) -> dict:
    """Write the edited fields without publishing. A failed package stays failed until it is published again.

    `image` changes the blog post's picture in the same write (`picture.apply`); None leaves it as it is. It is
    looked at last, under the lock: whatever refuses the save, neither the picture nor the package has changed.

    `from_version` is the `version` of the package the form was loaded from. The form sends every field, so a save
    from an older package would put its stale fields back: it is refused with 409 and nothing is written."""
    rd = runs.run_dir(settings.processed_root, run_id)
    if rd is None:
        raise PublishError(404, {"detail": "unknown run"})
    _need_version(from_version)
    pkg = reconcile(rd, target)
    if pkg is None:
        raise PublishError(404, {"detail": "no such package"})
    if runs._record(rd, None)["status"] in runs.ACTIVE:
        raise PublishError(409, {"detail": "run active"})
    if pkg["status"] == "published":
        raise _already_published(pkg)
    if pkg["status"] in BUSY:
        raise PublishError(409, {"detail": pkg["status"]})
    errors = package.validate_fields(pkg, fields, required=False)
    if errors:
        raise PublishError(400, {"detail": errors})
    if not package.acquire_lock(rd, target, os.getpid()):
        raise PublishError(409, {"detail": "publishing"})
    try:
        pkg = package.read(rd, target)
        if pkg["status"] == "published":
            raise _already_published(pkg)
        _same_version(pkg, from_version)
        edited = {**pkg, "fields": {**pkg["fields"], **fields}}
        if image is not None:
            try:
                edited["assets"] = picture.apply(rd, target, pkg.get("assets", []), image)
            except picture.PictureError as exc:
                raise PublishError(400, {"detail": str(exc)}) from exc
        return versioned(package.write(rd, edited))
    finally:
        package.release_lock(rd, target)


def asset_path(settings: Settings, run_id: str, target: str, role: str) -> Optional[Path]:
    """Only a path the package lists, and only while it is a file."""
    rd = runs.run_dir(settings.processed_root, run_id)
    pkg = package.read(rd, target) if rd is not None else None
    if pkg is None:
        return None
    listed = next((a["path"] for a in pkg.get("assets", []) if a.get("role") == role), None)
    path = rd / str(listed) if listed else None
    return path if path and path.is_file() else None


def build_argv(settings: Settings, rd: Path, target: str, profile: Optional[str], unpublish: bool = False) -> list[str]:
    flag = ["--unpublish"] if unpublish else []
    if settings.runner == "fake":
        return [sys.executable, "-m", "pipeline.ui.fake_runner", "publish", "--run-dir", str(rd), "--target", target,
                "--step-ms", str(launcher.FAKE_DEFAULTS["step_ms"]), *flag]
    return [sys.executable, "-m", "pipeline.publish", "--profile", profile or settings.profile, "--run-dir", str(rd),
            "--target", target, *flag]


def _already_published(pkg: dict) -> PublishError:
    return PublishError(409, {"detail": "already published", "url": (pkg.get("result") or {}).get("url")})


def confirm(settings: Settings, run_id: str, target: str, fields: dict, from_version: Optional[str],
            acknowledge_warnings: bool = False, acknowledged: Sequence[str] = ()) -> dict:
    """Validate, write the fields, set `publishing`, spawn the publisher. The publisher releases the lock.

    `from_version` as for `save`: a Publish from a form loaded on an older package would write its stale fields and
    publish them, so it is refused with 409 before anything is written or spawned.

    In an activity run the fields being published are checked, not the stored ones: a link to the activity is refused
    whatever was acknowledged, and a warning counts as read only when `acknowledged` holds it word for word."""
    run = runs.load_run(settings.processed_root, run_id, [])
    rd = runs.run_dir(settings.processed_root, run_id)
    if run is None or rd is None:
        raise PublishError(404, {"detail": "unknown run"})
    _need_version(from_version)
    pkg = reconcile(rd, target)
    if pkg is None:
        raise PublishError(404, {"detail": "no such package"})
    if run["status"] in runs.ACTIVE:
        raise PublishError(409, {"detail": "run active"})
    if run["dry_run"]:
        raise PublishError(409, {"detail": "this is a dry run: nothing is published"})
    if pkg["status"] == "published":
        raise _already_published(pkg)
    publishing = {**pkg, "fields": {**pkg["fields"], **fields}}
    blocked, _ = privacy.check(rd, target, publishing["fields"], pkg.get("assets") or [])
    if blocked:
        raise PublishError(400, {"detail": blocked})
    warnings = readiness(rd, publishing)
    unread = set(warnings).difference(acknowledged) if short.is_activity_dir(rd) else set()
    if unread or (warnings and not acknowledge_warnings):
        raise PublishError(409, {"detail": "unacknowledged warnings", "warnings": warnings})
    errors = package.validate_fields(pkg, fields)
    if errors:
        raise PublishError(400, {"detail": errors})
    if not package.acquire_lock(rd, target, os.getpid()):
        raise PublishError(409, {"detail": "publishing"})
    try:
        pkg = package.read(rd, target)  # a publisher may have finished between the check and the lock
        if pkg["status"] == "published":
            raise _already_published(pkg)
        _same_version(pkg, from_version)
        pkg = package.write(rd, {**pkg, "fields": {**pkg["fields"], **fields}, "status": "publishing", "error": None})
        _spawn(settings, rd, target, run["profile"], pkg, unpublish=False)
    except PublishError:
        package.release_lock(rd, target)
        raise
    except Exception as exc:
        package.write(rd, {**pkg, "status": "failed", "error": f"spawn failed: {exc}"})
        package.release_lock(rd, target)
        raise
    return versioned(pkg)


def _spawn(settings: Settings, rd: Path, target: str, profile: Optional[str], pkg: dict, unpublish: bool) -> None:
    """Start the publisher on the lock this process holds and hand the lock to it."""
    log = package.package_path(rd, target).with_name("publish.log")
    with open(log, "a") as fh:  # publish.log is appended across attempts; mark where each begins
        what = "unpublish" if unpublish else "attempt"
        fh.write(f"=== {what} {datetime.now().astimezone().isoformat(timespec='seconds')} target={target} ===\n")
    pid = launcher.spawn(build_argv(settings, rd.resolve(), target, profile, unpublish), log)
    package.set_lock_pid(rd, target, pid)


def unpublish(settings: Settings, run_id: str, target: str, slug: str) -> dict:
    """Take a published post down. The typed slug must match: this removes a public page."""
    run = runs.load_run(settings.processed_root, run_id, [])
    rd = runs.run_dir(settings.processed_root, run_id)
    if run is None or rd is None:
        raise PublishError(404, {"detail": "unknown run"})
    pkg = reconcile(rd, target)
    if pkg is None:
        raise PublishError(404, {"detail": "no such package"})
    if target != "blog":
        raise PublishError(422, {"detail": f"{target} has no unpublish"})
    if pkg["status"] != "published":
        raise PublishError(409, {"detail": f"not published: {pkg['status']}"})
    if slug != pkg["fields"]["slug"]:
        raise PublishError(400, {"detail": f"type the slug {pkg['fields']['slug']} to confirm"})
    if not package.acquire_lock(rd, target, os.getpid()):
        raise PublishError(409, {"detail": "publishing"})
    try:
        pkg = package.read(rd, target)
        if pkg["status"] != "published":
            raise PublishError(409, {"detail": f"not published: {pkg['status']}"})
        pkg = package.write(rd, {**pkg, "status": "unpublishing", "error": None})
        _spawn(settings, rd, target, run["profile"], pkg, unpublish=True)
    except PublishError:
        package.release_lock(rd, target)
        raise
    except Exception as exc:
        package.write(rd, {**pkg, "status": "published", "error": f"spawn failed: {exc}"})
        package.release_lock(rd, target)
        raise
    return versioned(pkg)

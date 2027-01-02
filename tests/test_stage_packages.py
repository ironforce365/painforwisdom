"""What the Short, picture and post stages write in a run without an activity, byte for byte
(spec 2027-01-01-activity-source section 5). The fixtures were committed before any of these stages was edited.

A deliberate change regenerates them: STAGE_PACKAGES_UPDATE=1 python -m pytest tests/test_stage_packages.py
Paths differ per test run, so the temporary directory is written as <TMP>. No ffmpeg: what it reads is replaced.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List

import pytest

from pipeline import publishing_config, runtime
from pipeline.nodes import extract_image, wordpress_draft, youtube_metadata, youtube_upload
from pipeline.publish import package, video_meta
from pipeline.ui import publish
from pipeline.ui.settings import Settings

FIXTURES = Path(__file__).parent / "fixtures" / "stage_packages"
VOLATILE = {"ts", "updated_at", "duration_s", "version"}
POST = "**Title:** keep walking\n\n**Shape:** reflection\n\n*02/03/26*\n\nI kept walking.\n\n**Excerpt:** I kept walking.\n"
REPLY = json.dumps({"title": "keep walking", "description": "start anyway", "tags_extra": ["hills"]})
CONFIG = {
    "schema": 1, "language": "en",
    "youtube": {"mode": "manual", "kind": "short", "privacy_status": "private", "category_id": "22",
                "made_for_kids": False, "default_tags": ["painforwisdom"], "description_suffix": "Suffix."},
    "wordpress": {"mode": "manual", "site": "example.invalid", "status": "draft", "categories": ["c"], "default_tags": ["d"]},
    "blog": {"mode": "manual", "repo_url": "", "branch": "main", "content_dir": "posts", "image_dir": "images",
             "url_template": ""},
}


@pytest.fixture
def config(tmp_path, monkeypatch):
    def write(mode: str) -> None:
        cfg = {k: {**v, "mode": mode} if isinstance(v, dict) else v for k, v in CONFIG.items()}
        (tmp_path / "publishing.json").write_text(json.dumps(cfg))

    monkeypatch.setattr(publishing_config, "CONFIG_PATH", tmp_path / "publishing.json")
    monkeypatch.setenv("PIPELINE_PROFILE", "prod")
    monkeypatch.delenv("PIPELINE_DRY_RUN", raising=False)
    monkeypatch.delenv("PIPELINE_MODEL", raising=False)
    write("manual")
    return write


@pytest.fixture
def state(tmp_path, config, monkeypatch) -> Dict[str, Any]:
    monkeypatch.setattr(youtube_upload, "get_duration_seconds", lambda _: 42.04)
    monkeypatch.setattr(youtube_upload.video_preview, "start_in_background", lambda *a: False)
    monkeypatch.setattr(video_meta, "recorded", lambda _: {"recording_date": "2026-02-03", "location": "1.23, 4.56"})
    run_dir = tmp_path / "processed" / "run" / "langgraph"
    picture = run_dir / "wordpress-draft" / "featured.jpg"
    picture.parent.mkdir(parents=True)
    picture.write_bytes(b"jpeg")
    video = tmp_path / "v.mp4"
    video.write_bytes(b"video")
    return {"run_dir": str(run_dir), "video_path": str(video), "video_date": "2026-02-03", "extraction_report": "REPORT",
            "blog_post_title": "keep walking", "blog_post_text": POST, "blog_post_excerpt": "I kept walking.",
            "featured_image_path": str(picture), "themes_attached": ["starting-anyway"], "language": "en"}


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items() if k not in VOLATILE or k == "duration_s" and v == 42.0}
    return [_plain(v) for v in value] if isinstance(value, list) else value


def _same(case: str, tmp_path: Path, got: Any) -> None:
    path = FIXTURES / f"{case}.json"
    text = json.dumps(_plain(got), indent=1, ensure_ascii=False).replace(str(tmp_path), "<TMP>") + "\n"
    if os.environ.get("STAGE_PACKAGES_UPDATE"):
        path.write_text(text)
    assert text == path.read_text(), f"{path.name} changed"


def _rows(state: Dict[str, Any]) -> List[Dict[str, Any]]:
    path = Path(state["run_dir"]) / "runs.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.is_file() else []


def _files(folder: Path) -> Dict[str, str]:
    """Every text a stage left in its folder, except the packages (their timestamps are taken off separately)."""
    return {p.name: p.read_text() for p in sorted(folder.glob("*")) if p.is_file() and p.name != "package.json"}


def _llm(monkeypatch, *replies: str) -> List[Dict[str, Any]]:
    calls: List[Dict[str, Any]] = []
    left = iter(replies)

    def fake(model, system, user, **kwargs):
        calls.append({"model": model, "system": system, "user": user, **kwargs})
        return {"text": next(left), "model": model, "stop_reason": "stop", "input_tokens": 1, "output_tokens": 1,
                "cache_read_tokens": 0, "cache_creation_tokens": 0, "cost_usd": 0.01}

    monkeypatch.setattr(youtube_metadata, "call_llm", fake)
    return calls


@pytest.mark.parametrize("case,replies", [("metadata", [REPLY]), ("metadata_retry", ["no title", REPLY]),
                                          ("metadata_no_title", ["no title", "no title"])])
def test_the_metadata_messages_and_file(case, replies, state, tmp_path, monkeypatch):
    calls = _llm(monkeypatch, *replies)
    out = youtube_metadata.node_youtube_metadata(state)
    _same(case, tmp_path, {"calls": calls, "out": out, "files": _files(Path(state["run_dir"]) / "youtube-upload"),
                           "rows": _rows(state)})


@pytest.mark.parametrize("case,change", [("no_video", {"video_path": ""}), ("fail", {"validator_verdict": "FAIL"})])
def test_the_skips(case, change, state, tmp_path):
    state.update(change)
    run_dir = Path(state["run_dir"])
    got = {"metadata": youtube_metadata.node_youtube_metadata(state), "upload": youtube_upload.node_youtube_upload(state),
           "picture": extract_image.node_extract_image(state), "rows": _rows(state)}
    got["files"] = {d: _files(run_dir / d) for d in ("youtube-upload", "wordpress-draft")}
    assert not (run_dir / "youtube-upload" / "package.json").exists()
    _same(f"skip_{case}", tmp_path, got)


@pytest.mark.parametrize("mode", ["manual", "auto", "off"])
def test_the_packages(mode, state, config, tmp_path, monkeypatch):
    config(mode)
    run_dir = Path(state["run_dir"])
    published: List[str] = []

    def run_target(folder: Path, target: str) -> Dict[str, Any]:
        published.append(target)
        return package.write(folder, {**(package.read(folder, target) or {}), "status": "published",
                                      "result": {"id": "7", "url": f"https://example.invalid/{target}"}})

    monkeypatch.setattr(youtube_upload, "run_target", run_target)
    monkeypatch.setattr(wordpress_draft, "run_target", run_target)
    _llm(monkeypatch, REPLY)
    state.update(youtube_metadata.node_youtube_metadata(state))
    upload = youtube_upload.node_youtube_upload(state)
    post = wordpress_draft.node_wordpress_draft(state)
    _same(f"packages_{mode}", tmp_path, {
        "upload": upload, "post": post, "published": published, "rows": _rows(state),
        "packages": {t: package.read(run_dir, t) for t in package.NODE_DIRS},
        "files": {d: _files(run_dir / d) for d in ("youtube-upload", "wordpress-draft", "blog-publish")}})


def test_an_upload_keeps_the_mode_and_the_edits_of_the_package_that_is_there(state, config, tmp_path, monkeypatch):
    _llm(monkeypatch, REPLY)
    state.update(youtube_metadata.node_youtube_metadata(state))
    youtube_upload.node_youtube_upload(state)
    run_dir = Path(state["run_dir"])
    edited = package.read(run_dir, "youtube") or {}
    package.write(run_dir, {**edited, "fields": {**edited["fields"], "title": "mine", "location": "9.99, 9.99"}})
    config("auto")
    out = youtube_upload.node_youtube_upload(state)
    _same("replay", tmp_path, {"out": out, "package": package.read(run_dir, "youtube")})


def test_the_package_the_console_prepares(state, tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "PROJECT_ROOT", tmp_path)
    run_dir = Path(state["run_dir"])
    (run_dir / "run.json").write_text(json.dumps({"status": "done", "profile": "prod", "language": "en",
                                                  "input": {"kind": "video", "path": state["video_path"]}}))
    _llm(monkeypatch, REPLY)
    youtube_metadata.node_youtube_metadata(state)
    settings = Settings(processed_root=tmp_path / "processed", inbox=tmp_path, runner="fake", books_root=tmp_path)
    _same("prepared", tmp_path, publish.prepare(settings, "run", "youtube"))

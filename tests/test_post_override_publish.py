"""After `python -m pipeline.post_override`, the blog package of the accepted text publishes; an edit is refused again.

Same setup as test_publish_blog_mode_guard.py: a local bare remote, urlopen stubbed (no real HTTP). Synthetic text.
"""
from __future__ import annotations

import html
import json
import subprocess
from pathlib import Path

import pytest

from pipeline import post_override, publishing_config
from pipeline.publish import __main__ as cli
from pipeline.publish import blog, package
from test_post_override import _packaged  # tests/ is on sys.path (pytest prepend import mode)

pytestmark = pytest.mark.integration


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def remote(tmp_path) -> Path:
    bare = tmp_path / "site.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", str(bare), str(seed))
    (seed / "README.md").write_text("site\n")
    _git(seed, "add", "-A")
    _git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "seed")
    _git(seed, "push", "origin", "HEAD:main")
    return bare


class _Live:
    """A live post page as the site serves it: 200 at the url asked for, `<post title> · Pain for Wisdom`."""

    status = 200

    def __init__(self, url: str, title: str):
        self.url, self._body = url, (f"<html><head><title>{html.escape(title)} · Pain for Wisdom</title></head>"
                                     "<body></body></html>").encode()

    def geturl(self) -> str:
        return self.url  # no redirect: the answer comes from the host asked

    def getcode(self) -> int:
        return self.status

    def read(self, amt: int = -1) -> bytes:
        return self._body if amt is None or amt < 0 else self._body[:amt]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def page() -> dict:
    """What the site shows: the test sets "title" to the title of the post it publishes."""
    return {"title": ""}


@pytest.fixture
def http(monkeypatch, page) -> list:
    """Every url asked for; each answers 200 with the post's page, as a live post would."""
    seen: list = []

    def urlopen(req, *a, **kw):
        url = getattr(req, "full_url", req)
        seen.append(url)
        return _Live(url, page["title"])

    monkeypatch.setattr(blog.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(blog, "LIVE_TIMEOUT_S", 0)
    return seen


@pytest.fixture
def notion(monkeypatch) -> list:
    calls: list = []
    monkeypatch.setattr("pipeline.notion_client.update_blog_page_url", lambda *a, **kw: calls.append(a))
    return calls


@pytest.fixture(autouse=True)
def config(tmp_path, monkeypatch, remote):
    cfg = json.loads(publishing_config.CONFIG_PATH.read_text())
    cfg["blog"].update({"mode": "manual", "repo_url": str(remote),
                        "url_template": "https://blog.test/{yyyy}/{mm}/{dd}/{slug}/"})
    cfg["wordpress"]["mode"] = "manual"  # no WordPress API call
    path = tmp_path / "publishing.json"
    path.write_text(json.dumps(cfg))
    monkeypatch.setattr(publishing_config, "CONFIG_PATH", path)
    monkeypatch.setenv("PIPELINE_PROFILE", "prod")
    key = tmp_path / "deploy_key"
    key.write_text("k")
    monkeypatch.setenv("BLOG_DEPLOY_KEY", str(key))
    monkeypatch.setattr(cli, "load_dotenv", lambda *a, **kw: None)  # never read a real env file


def test_publish_of_the_overridden_post_is_not_refused(tmp_path, remote, http, page, notion, capsys):
    rd = _packaged(tmp_path)
    page["title"] = package.read(rd, "blog")["fields"]["title"]
    assert package.non_post_errors(package.read(rd, "blog")["fields"])  # the detector still flags it
    capsys.readouterr()
    assert cli.main(["--profile", "prod", "--run-dir", str(rd), "--target", "blog"]) == 0
    out = capsys.readouterr().out
    assert "[publish] blog: non-post guard overridden by " in out
    assert "[publish] blog: published https://blog.test/2026/11/18/mile-nineteen/" in out
    assert _git(remote, "rev-list", "--count", "main") == "2"
    assert http == ["https://blog.test/2026/11/18/mile-nineteen/"]
    assert package.read(rd, "blog")["status"] == "published"


def test_publish_of_an_edited_overridden_post_is_refused(tmp_path, remote, http, notion, capsys):
    rd = _packaged(tmp_path)
    pkg = package.read(rd, "blog")
    body = pkg["fields"]["body"].replace("I tied my shoes", "I laced my shoes")
    package.write(rd, {**pkg, "fields": {**pkg["fields"], "body": body}})
    assert cli.main(["--profile", "prod", "--run-dir", str(rd), "--target", "blog"]) == 1
    assert capsys.readouterr().out.splitlines()[-1].startswith("[publish] blog: failed ValueError: body: not a post: ")
    assert _git(remote, "rev-list", "--count", "main") == "1" and http == [] and notion == []
    assert post_override.load(rd) is not None  # the record stays; it covers the accepted text only

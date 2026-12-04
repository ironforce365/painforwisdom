"""A profile whose blog.mode is not manual or auto never pushes to the site repo nor asks its host anything.

The sandbox profile overrides only blog.mode and inherits prod's repo_url and url_template. Own module, without
test_publish_blog.py's autouse stubs of the page helpers: here every HTTP request reaches `urlopen` and is recorded.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from pipeline import publish as publish_core
from pipeline import publishing_config
from pipeline.publish import __main__ as cli
from pipeline.publish import blog, package

pytestmark = pytest.mark.integration

_MISSING = object()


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


@pytest.fixture
def http(monkeypatch) -> list:
    """Every url the blog adapter requests, whatever helper asks; none is sent."""
    seen: list = []

    def urlopen(req, *a, **kw):
        seen.append(getattr(req, "full_url", req))
        raise OSError("no network in tests")

    monkeypatch.setattr(blog.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(blog, "LIVE_TIMEOUT_S", 0)
    return seen


@pytest.fixture
def notion(monkeypatch) -> list:
    calls: list = []
    monkeypatch.setattr("pipeline.notion_client.update_blog_page_url", lambda *a, **kw: calls.append(a))
    monkeypatch.setattr("pipeline.notion_client.clear_blog_page_url", lambda *a, **kw: calls.append(a))
    return calls


@pytest.fixture
def config(tmp_path, monkeypatch, remote):
    """The real publishing.json with prod's site pointed at the bare remote; `sandbox` keeps its own override."""
    def setup(profile: str, mode=_MISSING) -> None:
        cfg = json.loads(publishing_config.CONFIG_PATH.read_text())
        cfg["blog"].update({"repo_url": str(remote), "url_template": "https://blog.test/{yyyy}/{mm}/{dd}/{slug}/"})
        if mode is not _MISSING:
            cfg["blog"]["mode"] = mode
        elif profile == "prod":
            del cfg["blog"]["mode"]
        path = tmp_path / "publishing.json"
        path.write_text(json.dumps(cfg))
        monkeypatch.setattr(publishing_config, "CONFIG_PATH", path)
        monkeypatch.setenv("PIPELINE_PROFILE", profile)
        key = tmp_path / "deploy_key"
        key.write_text("k")
        monkeypatch.setenv("BLOG_DEPLOY_KEY", str(key))  # the guard must hold even with a deploy key
    return setup


def _run(tmp_path: Path, status: str = "pending") -> Path:
    rd = tmp_path / "run" / "langgraph"
    pkg = blog.new_package("manual", title="Heat", body="Body.\n", excerpt="Ex", tags=["heat"],
                           youtube_url="", date="2026-10-30", notion_blog_page_id="page-1")
    result = {"id": "abc", "url": "https://blog.test/2026/10/30/heat/"} if status == "published" else None
    package.write(rd, {**pkg, "status": status, "result": result})
    return rd


@pytest.mark.parametrize("profile,mode,shown", [
    ("sandbox", _MISSING, "'off'"),  # config/publishing.json as committed
    ("prod", "Off", "'Off'"),
    ("prod", "disabled", "'disabled'"),
    ("prod", "", "''"),
    ("prod", _MISSING, "None"),  # no blog.mode key at all
])
def test_publish_refuses_unless_mode_is_manual_or_auto(tmp_path, config, remote, http, notion, profile, mode, shown):
    config(profile, mode)
    rd = _run(tmp_path)
    done = publish_core.run_target(rd, "blog")
    assert done["status"] == "failed"
    assert done["error"] == (f"ValueError: blog publishing is off for profile {profile} (blog.mode is {shown}, "
                             "not manual or auto): nothing is pushed")
    assert _git(remote, "rev-list", "--count", "main") == "1" and http == [] and notion == []
    assert not package.lock_path(rd, "blog").exists()


def test_unpublish_refuses_when_blog_is_off(tmp_path, config, remote, http, notion):
    config("sandbox")
    rd = _run(tmp_path, status="published")
    done = publish_core.unpublish_target(rd, "blog")
    assert done["status"] == "published" and done["result"]["url"] == "https://blog.test/2026/10/30/heat/"
    assert done["error"] == ("unpublish failed: ValueError: blog publishing is off for profile sandbox "
                             "(blog.mode is 'off', not manual or auto): nothing is pushed")
    assert _git(remote, "rev-list", "--count", "main") == "1" and http == [] and notion == []


def test_cli_prints_the_refusal_and_exits_1(tmp_path, config, remote, http, monkeypatch, capsys):
    config("sandbox")
    rd = _run(tmp_path)
    monkeypatch.setattr(cli, "load_dotenv", lambda *a, **kw: None)  # never read a real env file
    assert cli.main(["--profile", "sandbox", "--run-dir", str(rd), "--target", "blog"]) == 1
    assert capsys.readouterr().out == ("[publish] blog: failed ValueError: blog publishing is off for profile sandbox "
                                       "(blog.mode is 'off', not manual or auto): nothing is pushed\n")
    assert _git(remote, "rev-list", "--count", "main") == "1" and http == []


@pytest.mark.parametrize("mode", ["manual", "auto"])
def test_manual_and_auto_still_reach_the_site(tmp_path, config, remote, http, notion, mode):
    """The guard's other side: the same setup pushes, then asks the host (which here never answers)."""
    config("prod", mode)
    done = publish_core.run_target(_run(tmp_path), "blog")
    assert done["status"] == "failed" and "not live after 0s" in done["error"]
    assert _git(remote, "rev-list", "--count", "main") == "2" and http == ["https://blog.test/2026/10/30/heat/"]


def test_dry_run_turns_auto_into_manual_and_still_passes_the_guard(tmp_path, config, remote, http, notion, monkeypatch):
    config("prod", "auto")
    monkeypatch.setenv("PIPELINE_DRY_RUN", "1")
    assert blog._site_config({"slug": "heat"})["mode"] == "manual"

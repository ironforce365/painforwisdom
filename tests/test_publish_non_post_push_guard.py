"""A blog package whose post is a writer refusal never pushes to the site repo nor asks its host anything.

Same setup as test_publish_blog_mode_guard.py: a local bare remote, every urlopen recorded and refused. Synthetic text.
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

REFUSAL_EN = ("I'm sorry, but I can't write a blog post from this transcript because it has no story.\n\n"
              "Could you share more details?\n")
REFUSAL_ES = ("Lo siento, pero no puedo escribir una entrada a partir de esta transcripción.\n\n"
              "¿Podrías compartir más detalles?\n")
POST = "The hill does not care how you feel. I cannot run today, and that is fine.\n\n**Keep walking.**\n"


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
    return calls


@pytest.fixture(autouse=True)
def config(tmp_path, monkeypatch, remote):
    cfg = json.loads(publishing_config.CONFIG_PATH.read_text())
    cfg["blog"].update({"mode": "manual", "repo_url": str(remote),
                        "url_template": "https://blog.test/{yyyy}/{mm}/{dd}/{slug}/"})
    path = tmp_path / "publishing.json"
    path.write_text(json.dumps(cfg))
    monkeypatch.setattr(publishing_config, "CONFIG_PATH", path)
    monkeypatch.setenv("PIPELINE_PROFILE", "prod")
    key = tmp_path / "deploy_key"
    key.write_text("k")
    monkeypatch.setenv("BLOG_DEPLOY_KEY", str(key))


def _run(tmp_path: Path, body: str) -> Path:
    rd = tmp_path / "run" / "langgraph"
    pkg = blog.new_package("manual", title="A synthetic title", body=body, excerpt="Ex", tags=["t"],
                           youtube_url="", date="2026-10-30", notion_blog_page_id="page-1")
    package.write(rd, pkg)
    return rd


@pytest.mark.parametrize("body", [REFUSAL_EN, REFUSAL_ES], ids=["en", "es"])
def test_publish_of_a_refusal_fails_with_no_push_and_no_http(tmp_path, remote, http, notion, body):
    rd = _run(tmp_path, body)
    done = publish_core.run_target(rd, "blog")
    assert done["status"] == "failed" and done["result"] is None
    assert done["error"].startswith("ValueError: body: not a post: apology with refusal to write at the start")
    assert done["error"].endswith("; this is not a blog post, nothing is published")
    assert _git(remote, "rev-list", "--count", "main") == "1" and http == [] and notion == []
    assert not package.lock_path(rd, "blog").exists()


def test_cli_prints_the_refusal_and_exits_1(tmp_path, remote, http, monkeypatch, capsys):
    rd = _run(tmp_path, REFUSAL_EN)
    monkeypatch.setattr(cli, "load_dotenv", lambda *a, **kw: None)  # never read a real env file
    assert cli.main(["--profile", "prod", "--run-dir", str(rd), "--target", "blog"]) == 1
    out = capsys.readouterr().out
    assert out.startswith("[publish] blog: failed ValueError: body: not a post: ")
    assert _git(remote, "rev-list", "--count", "main") == "1" and http == []


def test_a_real_post_still_reaches_the_site(tmp_path, remote, http, notion):
    """The guard's other side: the same setup pushes, then asks the host (which here never answers)."""
    done = publish_core.run_target(_run(tmp_path, POST), "blog")
    assert done["status"] == "failed" and "not live after 0s" in done["error"]
    assert _git(remote, "rev-list", "--count", "main") == "2" and http == ["https://blog.test/2026/10/30/a-synthetic-title/"]

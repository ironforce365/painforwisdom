"""A writer refusal is never built into a blog package nor published (beside the [[link:...]] marker refusal).

Synthetic text only.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import pipeline.publish as publish
from pipeline import publishing_config
from pipeline.nodes.wordpress_draft import node_wordpress_draft
from pipeline.publish import package, run_target, specs

REFUSAL_EN = ("I'm sorry, but I can't write a blog post from this transcript because it has no story.\n\n"
              "Could you share more details?\n")
REFUSAL_ES = ("Lo siento, pero no puedo escribir una entrada a partir de esta transcripción.\n\n"
              "¿Podrías compartir más detalles?\n")
POST = "The hill does not care how you feel. I cannot run today, and that is fine.\n\n**Keep walking.**\n"
REFUSALS = pytest.mark.parametrize("body", [REFUSAL_EN, REFUSAL_ES], ids=["en", "es"])


def _pkg(tmp_path, body, target="blog"):
    if target == "blog":
        fields = {"title": "A synthetic title", "slug": "t", "date": "2026-11-18", "body": body, "excerpt": "",
                  "tags": [], "youtube_url": ""}
        return package.write(tmp_path, package.new_package("blog", "manual", fields, specs.BLOG))
    fields = {"title": "A synthetic title", "body": f"*11/18/26*\n\n{body}", "excerpt": "", "tags": [],
              "categories": [], "status": "draft", "youtube_url": ""}
    return package.write(tmp_path, package.new_package("wordpress", "manual", fields, specs.WORDPRESS))


# --- package creation ---------------------------------------------------------------------------------------

@pytest.fixture
def blog_manual(tmp_path, monkeypatch):
    cfg = json.loads(publishing_config.CONFIG_PATH.read_text())
    cfg["blog"]["mode"], cfg["wordpress"]["mode"] = "manual", "off"
    path = tmp_path / "publishing.json"
    path.write_text(json.dumps(cfg))
    monkeypatch.setattr(publishing_config, "CONFIG_PATH", path)
    monkeypatch.setenv("PIPELINE_PROFILE", "prod")


def _node(tmp_path, body) -> Path:
    rd = tmp_path / "node" / "langgraph"
    rd.mkdir(parents=True)
    node_wordpress_draft({"run_dir": str(rd), "blog_post_title": "A synthetic title",
                          "blog_post_text": f"**Title:** A synthetic title\n\n*11/18/26*\n\n{body}",
                          "video_date": "2026-11-18", "featured_image_path": "", "youtube_url": ""})
    return rd


@REFUSALS
def test_node_builds_no_blog_package_for_a_refusal(tmp_path, blog_manual, capsys, body):
    rd = _node(tmp_path, body)
    assert package.read(rd, "blog") is None
    assert "[wordpress-draft] blog package refused: body: not a post: " in capsys.readouterr().out


def test_node_still_builds_a_real_post(tmp_path, blog_manual):
    pkg = package.read(_node(tmp_path, POST), "blog")
    assert pkg["status"] == "pending" and pkg["fields"]["body"].startswith("The hill does not care")
    assert package.validate_fields(pkg, pkg["fields"]) == []


# --- run_target (the CLI's and the console's publisher) -----------------------------------------------------

@REFUSALS
def test_console_validation_leaves_the_refusal_to_run_target(tmp_path, body):
    """validate_fields (the console's confirm) does not run the check: run_target refuses, as tested below."""
    pkg = _pkg(tmp_path, body)
    assert package.validate_fields(pkg, pkg["fields"]) == []


def test_youtube_fields_are_not_checked():
    assert package.non_post_errors({"title": "t", "description": REFUSAL_EN}) == []


@REFUSALS
@pytest.mark.parametrize("target", ["blog", "wordpress"])
def test_run_target_refuses_a_refusal_before_the_adapter(tmp_path, monkeypatch, target, body):
    called = []
    monkeypatch.setitem(publish.TARGETS, target, lambda rd, p: called.append(1) or {})
    _pkg(tmp_path, body, target)
    done = run_target(tmp_path, target)
    assert done["status"] == "failed" and done["result"] is None
    assert done["error"].startswith("ValueError: body: not a post: ")
    assert called == [] and not package.lock_path(tmp_path, target).exists()


@pytest.mark.parametrize("target", ["blog", "wordpress"])
def test_run_target_still_publishes_a_real_post(tmp_path, monkeypatch, target):
    monkeypatch.setitem(publish.TARGETS, target, lambda rd, p: {"id": "1", "url": "https://blog.test/x/"})
    _pkg(tmp_path, POST, target)
    done = run_target(tmp_path, target)
    assert done["status"] == "published" and done["error"] is None


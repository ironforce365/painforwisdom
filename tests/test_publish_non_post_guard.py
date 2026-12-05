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


def _pkg(tmp_path, body):
    fields = {"title": "A synthetic title", "slug": "t", "date": "2026-11-18", "body": body, "excerpt": "",
              "tags": [], "youtube_url": ""}
    return package.write(tmp_path, package.new_package("blog", "manual", fields, specs.BLOG))


def _writer_post(body: str) -> str:
    """The writer's whole template (since PR #164), as blog_post.md holds it."""
    return ("**Title:** A synthetic title\n**Shape:** reflection\n\n*11/18/26*\n\n*[YOUTUBE_SHORT_URL]*\n\n"
            f"{body}\n**Excerpt:** A synthetic excerpt.\n")


# --- package creation ---------------------------------------------------------------------------------------

@pytest.fixture
def blog_manual(tmp_path, monkeypatch):
    cfg = json.loads(publishing_config.CONFIG_PATH.read_text())
    cfg["blog"]["mode"], cfg["wordpress"]["mode"] = "manual", "manual"  # manual: no WordPress API call
    path = tmp_path / "publishing.json"
    path.write_text(json.dumps(cfg))
    monkeypatch.setattr(publishing_config, "CONFIG_PATH", path)
    monkeypatch.setenv("PIPELINE_PROFILE", "prod")


def _node(tmp_path, body) -> Path:
    rd = tmp_path / "node" / "langgraph"
    rd.mkdir(parents=True)
    node_wordpress_draft({"run_dir": str(rd), "blog_post_title": "A synthetic title",
                          "blog_post_text": _writer_post(body),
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

# --- validate_fields (the console's Publish confirm and the CLI) --------------------------------------------

AI_REFUSAL = "As an AI language model, I am sorry, but I cannot write this post.\n"


def test_publish_validation_reports_a_refusal(tmp_path):
    """The confirm shows the refusal before Publish, as it shows a [[link:...]] marker."""
    pkg = _pkg(tmp_path, AI_REFUSAL)
    errors = package.validate_fields(pkg, pkg["fields"])
    assert errors == package.non_post_errors(pkg["fields"])
    assert len(errors) == 1 and errors[0].startswith("body: not a post: ")
    assert errors[0].endswith("; this is not a blog post, nothing is published")


def test_publish_validation_passes_a_real_post(tmp_path):
    pkg = _pkg(tmp_path, POST)
    assert package.validate_fields(pkg, pkg["fields"]) == []


def test_saving_a_draft_with_a_refusal_is_allowed(tmp_path):
    """A save (required=False) skips the check, as it skips the marker check."""
    pkg = _pkg(tmp_path, AI_REFUSAL)
    assert package.validate_fields(pkg, pkg["fields"], required=False) == []


def test_youtube_fields_are_not_checked():
    assert package.non_post_errors({"title": "t", "description": REFUSAL_EN}) == []


@REFUSALS
def test_run_target_refuses_a_blog_refusal_before_the_adapter(tmp_path, monkeypatch, body):
    called = []
    monkeypatch.setitem(publish.TARGETS, "blog", lambda rd, p: called.append(1) or {})
    _pkg(tmp_path, body)
    done = run_target(tmp_path, "blog")
    assert done["status"] == "failed" and done["result"] is None
    assert done["error"].startswith("ValueError: body: not a post: ")
    assert called == [] and not package.lock_path(tmp_path, "blog").exists()


def test_run_target_still_publishes_a_real_blog_post(tmp_path, monkeypatch):
    monkeypatch.setitem(publish.TARGETS, "blog", lambda rd, p: {"id": "1", "url": "https://blog.test/x/"})
    _pkg(tmp_path, POST)
    assert run_target(tmp_path, "blog")["status"] == "published"


@REFUSALS
def test_run_target_refuses_the_wordpress_package_the_node_builds(tmp_path, blog_manual, monkeypatch, body):
    """The node's WordPress body keeps the Shape, stamp and video lines: the check must see past them."""
    called = []
    monkeypatch.setitem(publish.TARGETS, "wordpress", lambda rd, p: called.append(1) or {})
    rd = _node(tmp_path, body)
    assert package.read(rd, "wordpress")["fields"]["body"].startswith("**Shape:** reflection")
    done = run_target(rd, "wordpress")
    assert done["status"] == "failed" and done["error"].startswith("ValueError: body: not a post: apology with ")
    assert called == [] and not package.lock_path(rd, "wordpress").exists()


def test_run_target_still_publishes_the_wordpress_package_of_a_real_post(tmp_path, blog_manual, monkeypatch):
    monkeypatch.setitem(publish.TARGETS, "wordpress", lambda rd, p: {"id": "1", "url": "https://wp.test/x/"})
    done = run_target(_node(tmp_path, POST), "wordpress")
    assert done["status"] == "published" and done["error"] is None

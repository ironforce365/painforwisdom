"""One reading of a writer post for every blog package builder (PR #164, third review)."""
from __future__ import annotations

import json

import pytest

from pipeline.nodes.wordpress_draft import _strip_title_line, node_wordpress_draft
from pipeline.publish import package
from pipeline.publish.post_text import post_body, post_excerpt, split_post
from pipeline.ui import publish as console

# Writer output before PR #164: no Shape line, footnotes between two rules.
OLD = (
    "---\n**Title:** an old post\n\n*11/05/26*\n*[YOUTUBE_SHORT_URL]*\n\n"
    "First paragraph [1].\n\n**Bold** second paragraph.\n\n"
    "**Excerpt:** an old hook\nover two lines.\n\n---\n*Footnotes (if any):*\n1. A note.\n---\n"
)
# Writer output after PR #164, as saved in blog_post.md (Shape line already removed), with a section break.
NEW = (
    "---\n**Title:** a new post\n\n*11/18/26*\n*[YOUTUBE_SHORT_URL]*\n\n"
    "Opening line.\n\n---\n\nAfter a section break.\n\n**Excerpt:** a new hook.\n\n---\n"
)
OLD_NO_EXCERPT = "---\n**Title:** t\n\n*11/05/26*\n*[YOUTUBE_SHORT_URL]*\n\nOnly paragraph here.\n\n---\n"
SCAFFOLD = ("**Title:**", "11/05/26", "11/18/26", "YOUTUBE_SHORT_URL", "Excerpt", "hook")


@pytest.mark.parametrize("text", [OLD, NEW, OLD_NO_EXCERPT])
def test_body_has_no_template_scaffolding(text):
    body = post_body(text)
    assert not body.startswith("---") and not body.rstrip().endswith("---")
    for leftover in SCAFFOLD:
        assert leftover not in body


def test_old_post_keeps_footnotes_after_one_separator():
    assert post_body(OLD) == "First paragraph [1].\n\n**Bold** second paragraph.\n\n---\n\n*Footnotes (if any):*\n1. A note.\n"


def test_section_break_inside_the_body_is_kept():
    assert post_body(NEW) == "Opening line.\n\n---\n\nAfter a section break.\n"


def test_inline_excerpt_mid_body_keeps_its_paragraph():
    text = "**Title:** t\n\n*11/18/26*\n\n**Excerpt:** is a word I use here.\n\nMore body.\n\n**Excerpt:** real one.\n\n---\n"
    assert post_body(text) == "**Excerpt:** is a word I use here.\n\nMore body.\n"
    assert post_excerpt(text) == "real one."


def test_body_line_starting_with_shape_is_kept():
    text = "**Title:** t\n\n**Shape:** lesson\n\n*11/18/26*\n*[YOUTUBE_SHORT_URL]*\n\nShape: matters more than size.\n"
    assert post_body(text) == "Shape: matters more than size.\n"


def test_title_with_hash_heading_is_header():
    assert post_body("# H1 title\n\nBody\n") == "Body\n"


def test_post_without_any_template_is_left_alone():
    assert post_body("no title here\n") == "no title here\n"


def test_excerpt_is_the_trailing_block_cleaned():
    assert post_excerpt(OLD) == "an old hook over two lines."


def test_excerpt_falls_back_to_opening_words_of_the_body():
    assert post_excerpt(OLD_NO_EXCERPT) == "Only paragraph here."
    long = "**Title:** t\n\n" + "**word** " * 80
    assert post_excerpt(long, max_words=50).split()[:2] == ["word", "word"]
    assert len(post_excerpt(long, max_words=50).split()) == 50


def test_split_post_counts_shape_only_in_the_header():
    parts = split_post("**Title:** t\n**Shape:** story\n\n*11/18/26*\n\nshape: (3, 4) is the size.\n")
    assert parts.shape_line == "**Shape:** story"
    assert parts.body == "shape: (3, 4) is the size."


# --- both blog package builders agree, for old and new posts ----------------------------------------------------

def _runtime_package(tmp_path, text, monkeypatch):
    monkeypatch.setattr("pipeline.nodes.wordpress_draft.current_profile", lambda: "prod")
    rd = tmp_path / "runtime"
    rd.mkdir()
    title = split_post(text).title
    node_wordpress_draft({"run_dir": str(rd), "blog_post_title": title, "video_date": "2026-11-18",
                          "blog_post_text": text, "blog_post_excerpt": "state excerpt ignored by the blog",
                          "featured_image_path": ""})
    return package.read(rd, "blog")["fields"]


def _console_package(tmp_path, text, *, with_post_md):
    rd = tmp_path / ("console-postmd" if with_post_md else "console-blogmd")
    (rd / "painforwisdom-writer").mkdir(parents=True)
    (rd / "painforwisdom-writer" / "blog_post.md").write_text(text)
    if with_post_md:  # what wordpress_draft wrote before this PR
        (rd / "wordpress-draft").mkdir()
        (rd / "wordpress-draft" / "post.md").write_text(_strip_title_line(text))
        (rd / "wordpress-draft" / "meta.json").write_text(json.dumps({"excerpt": "old bundle excerpt", "video_date": "2026-11-18"}))
    return console._blog_package(rd, {"input": {"path": "/x/transcript_2026-11-18.txt"}}, console._blog_source(rd))["fields"]


@pytest.mark.parametrize("text", [OLD, NEW, OLD_NO_EXCERPT])
def test_runtime_and_console_builders_give_the_same_clean_body_and_excerpt(tmp_path, monkeypatch, text):
    runtime = _runtime_package(tmp_path, text, monkeypatch)
    for with_post_md in (True, False):
        built = _console_package(tmp_path, text, with_post_md=with_post_md)
        assert (built["body"], built["excerpt"]) == (runtime["body"], runtime["excerpt"])
    assert runtime["body"] == post_body(text) and runtime["excerpt"] == post_excerpt(text)

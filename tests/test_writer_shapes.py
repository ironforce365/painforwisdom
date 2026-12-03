"""Writer post shapes (queue item 113): story, reflection, lesson, technical; length follows the material."""
from __future__ import annotations

from unittest.mock import patch

import pytest

from pipeline.graph import end_result
from pipeline.nodes.writer import (
    DECLINE_MARKER,
    MIN_BODY_WORDS,
    POST_SHAPES,
    SHAPE_LIMITS,
    WriterOutputError,
    _body_word_count,
    _build_cross_post_context,
    _build_system_prompt,
    _check_post,
    _parse_decline,
    _parse_shape,
    _strip_shape_line,
    node_writer,
)
from pipeline.publish.post_text import post_body


def _post(shape: str | None, body_words: int, *, excerpt_words: int = 45) -> str:
    shape_line = f"**Shape:** {shape}\n\n" if shape is not None else ""
    return (
        "---\n**Title:** a short title\n\n" + shape_line
        + "*11/18/26*\n*[YOUTUBE_SHORT_URL]*\n\n"
        + ("word " * body_words).strip() + "\n\n"
        + "**Excerpt:** " + ("hook " * excerpt_words).strip() + "\n\n---\n"
    )


def _llm(text):
    return {"text": text, "model": "m", "input_tokens": 1, "output_tokens": 1,
            "cache_read_tokens": 0, "cache_creation_tokens": 0, "cost_usd": 0.0}


def _write(tmp_path, text):
    state = {"extraction_report": "r", "transcript_text": "t", "video_date": "2026-11-18", "run_dir": str(tmp_path)}
    with patch("pipeline.nodes.writer.call_llm", return_value=_llm(text)), \
         patch("pipeline.nodes.writer._build_cross_post_context", return_value=""):
        return node_writer(state)


# --- decline parsing is unchanged -------------------------------------------------------------------------------

def test_parse_decline_reason_and_needed():
    assert _parse_decline(f"{DECLINE_MARKER} too thin\n1. more") == ("too thin", "1. more")


def test_parse_decline_without_reason():
    assert _parse_decline(f"{DECLINE_MARKER}\n") == ("no reason given", "")


def test_parse_decline_none_for_a_post():
    assert _parse_decline(_post("reflection", 150)) is None


# --- shape parsing ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("shape", POST_SHAPES)
def test_parse_shape_each(shape):
    assert _parse_shape(_post(shape, 150)) == shape


def test_parse_shape_case_and_decoration():
    assert _parse_shape("**Title:** t\n**Shape:** Technical note\n") == "technical"
    assert _parse_shape("**Title:** t\n**Shape:** `Reflection`\n") == "reflection"


def test_parse_shape_missing_or_unknown():
    assert _parse_shape(_post(None, 150)) is None
    assert _parse_shape("**Shape:** essay\n") is None


def test_shapes_are_the_four():
    assert set(POST_SHAPES) == {"story", "reflection", "lesson", "technical"}
    assert set(SHAPE_LIMITS) == set(POST_SHAPES)


# --- word counting and limits -----------------------------------------------------------------------------------

def test_body_word_count_ignores_title_stamp_excerpt():
    assert _body_word_count(_post("lesson", 130, excerpt_words=50)) == 130


def test_global_floor_is_low():
    assert MIN_BODY_WORDS <= 100
    assert all(lo >= MIN_BODY_WORDS for lo, _ in SHAPE_LIMITS.values())


def test_short_shapes_allow_a_short_post():
    for shape in ("reflection", "lesson", "technical"):
        assert SHAPE_LIMITS[shape][0] <= 120
        assert SHAPE_LIMITS[shape][1] >= 300


def test_story_keeps_its_range():
    lo, hi = SHAPE_LIMITS["story"]
    assert lo <= 400 and hi >= 1000


def test_brief_story_passes():
    # sandbox 2026-11-19: an honest 132-word story from a 113-word transcript crashed on a 150 floor
    assert _check_post(_post("story", 125)) == ("story", 125)


def test_every_shape_floor_is_the_global_floor():
    assert {lo for lo, _ in SHAPE_LIMITS.values()} == {MIN_BODY_WORDS}


def test_reflection_upper_bound_below_story():
    assert SHAPE_LIMITS["reflection"][1] < SHAPE_LIMITS["story"][1]


@pytest.mark.parametrize("shape", POST_SHAPES)
def test_check_post_accepts_within_limits(shape):
    lo, hi = SHAPE_LIMITS[shape]
    assert _check_post(_post(shape, lo)) == (shape, lo)
    assert _check_post(_post(shape, hi)) == (shape, hi)


@pytest.mark.parametrize("shape", POST_SHAPES)
def test_check_post_rejects_under_and_over(shape):
    lo, hi = SHAPE_LIMITS[shape]
    with pytest.raises(WriterOutputError, match=rf"{shape}.*{lo - 1} words"):
        _check_post(_post(shape, lo - 1))
    with pytest.raises(WriterOutputError, match=rf"{shape}.*{hi + 1} words"):
        _check_post(_post(shape, hi + 1))


def test_check_post_rejects_missing_shape():
    with pytest.raises(WriterOutputError, match=r"\*\*Shape:\*\*"):
        _check_post(_post(None, 200))


def test_writer_output_error_is_not_bare_runtime_error():
    assert issubclass(WriterOutputError, RuntimeError) and WriterOutputError is not RuntimeError


# --- node behaviour ---------------------------------------------------------------------------------------------

def test_short_reflection_is_written(tmp_path):
    out = _write(tmp_path, _post("reflection", 140))
    assert out["blog_post_shape"] == "reflection"
    assert out["blog_post_word_count"] == 140
    assert out["blog_post_title"] == "a short title"
    assert out["blog_post_excerpt"].startswith("hook hook")
    saved = (tmp_path / "painforwisdom-writer" / "blog_post.md").read_text()
    assert "**Shape:**" not in saved and "**Shape:**" not in out["blog_post_text"]
    assert "**Title:** a short title" in saved and "*[YOUTUBE_SHORT_URL]*" in saved


def test_missing_excerpt_warns_and_falls_back_to_the_body_proper(tmp_path, capsys):
    text = _post("lesson", 150).split("**Excerpt:**")[0]
    out = _write(tmp_path, text)
    assert "WARN no **Excerpt:** line" in capsys.readouterr().out
    excerpt = out["blog_post_excerpt"]
    assert excerpt.startswith("word word")
    assert "---" not in excerpt and "11/18/26" not in excerpt and "YOUTUBE_SHORT_URL" not in excerpt
    assert "title" not in excerpt and "Shape" not in excerpt


def test_shape_lands_in_node_result(tmp_path):
    result = end_result(_write(tmp_path, _post("technical", 200)))
    assert result["blog_post_shape"] == "technical"
    assert result["blog_post_word_count"] == 200


def test_over_short_post_fails_clearly_and_keeps_output(tmp_path):
    with pytest.raises(WriterOutputError, match="reflection post body has 40 words"):
        _write(tmp_path, _post("reflection", 40))
    assert not (tmp_path / "painforwisdom-writer" / "blog_post.md").exists()
    assert (tmp_path / "painforwisdom-writer" / "rejected_output.md").is_file()


def test_malformed_output_fails_clearly(tmp_path):
    with pytest.raises(WriterOutputError, match="no \\*\\*Shape:\\*\\* line"):
        _write(tmp_path, "Sorry, here are some thoughts.\n" + "word " * 200)


# --- prompt -----------------------------------------------------------------------------------------------------

def test_prompt_states_the_no_invention_rule():
    prompt = _build_system_prompt()
    assert "NEVER INVENT" in prompt


@pytest.mark.parametrize("shape", POST_SHAPES)
def test_prompt_describes_each_shape(shape):
    assert f"**{shape}** —" in _build_system_prompt()


def test_prompt_names_the_shape_line():
    assert "**Shape:** <one word: story | reflection | lesson | technical>" in _build_system_prompt()


def test_prompt_drops_the_fixed_story_quota():
    prompt = _build_system_prompt()
    assert "400-1000 words in the body" not in prompt
    assert "\n- 6-9 paragraphs." not in prompt


def test_prompt_forbids_added_claims_and_answers():
    prompt = _build_system_prompt().lower()
    for kind in ("claim", "opinion", "motive", "admission", "conclusion"):
        assert kind in prompt
    assert "leave his open questions open" in prompt
    assert "select, order, tighten and rephrase" in prompt


def test_prompt_forbids_earlier_posts_and_link_markers():
    prompt = _build_system_prompt()
    assert "[[link:" not in prompt
    assert "resolves this" not in prompt
    assert "do not mention, cite or link earlier posts" in prompt.lower()


def test_prompt_states_the_floor_and_decline_rather_than_pad():
    prompt = _build_system_prompt()
    assert f"{MIN_BODY_WORDS} words" in prompt
    assert "decline rather than pad" in prompt.lower()


# --- floor agrees with decline (review C) -----------------------------------------------------------------------

def test_floor_is_sixty():
    assert MIN_BODY_WORDS == 60


def test_short_honest_post_from_a_short_transcript_passes():
    assert _check_post(_post("reflection", 75)) == ("reflection", 75)


# --- shape line tolerance (review D) ----------------------------------------------------------------------------

@pytest.mark.parametrize("line", [
    "**shape:** lesson", "**Shape**: lesson", "**Shape:** lesson.", "  **SHAPE:**   Lesson  ",
    "Shape: lesson", "**Shape:** **lesson**",
])
def test_parse_shape_tolerates_case_punctuation_whitespace(line):
    assert _parse_shape(f"**Title:** t\n{line}\n") == "lesson"


def test_strip_shape_line_removes_the_header_line_only():
    text = "**Title:** t\n\n**Shape:** lesson\n\n*11/18/26*\n\nShape: matters more than size.\n\nshape: (3, 4)"
    assert _strip_shape_line(text) == "**Title:** t\n\n*11/18/26*\n\nShape: matters more than size.\n\nshape: (3, 4)"


def test_strip_shape_line_on_a_last_line_without_newline():
    assert _strip_shape_line("**Title:** t\n**shape**: lesson") == "**Title:** t\n"


def test_body_line_starting_with_shape_is_not_the_shape():
    text = "**Title:** t\n\n*11/18/26*\n\nShape: lesson is what I learned.\n"
    assert _parse_shape(text) is None


# --- earlier posts and link markers (review B) ------------------------------------------------------------------

def test_link_marker_fails_the_output(tmp_path):
    text = _post("lesson", 150).replace("word word", "I wrote about it in [[link:2026-01-01-x]] word", 1)
    with pytest.raises(WriterOutputError, match=r"\[\[link:"):
        _write(tmp_path, text)
    assert not (tmp_path / "painforwisdom-writer" / "blog_post.md").exists()
    assert (tmp_path / "painforwisdom-writer" / "rejected_output.md").is_file()


def test_cross_post_context_has_no_link_markers():
    from pipeline.blog_context import Reference, Topic

    class Backend:
        def recent_topics(self, limit=15):
            return [Topic(name="grit", count=2, last_seen="2026-11-01")]

        def find_references(self, theme, limit=3):
            return [Reference(source="vault", title="A title", slug="2026-11-01-a", date="2026-11-01", snippet="s")]

    with patch("pipeline.nodes.writer.get_backend", return_value=Backend()):
        block = _build_cross_post_context(["grit"])
    assert "[[link:" not in block and "[[" not in block
    assert "do not mention, cite or link" in block.lower()
    assert "A title" in block


def test_prompt_says_no_story_is_not_a_reason_to_decline():
    prompt = _build_system_prompt()
    assert "not a reason to decline" in prompt.lower()


# --- what reaches the blog package (review E) -------------------------------------------------------------------

POST_WITH_FOOTNOTE = (
    "---\n**Title:** t\n\n*11/18/26*\n*[YOUTUBE_SHORT_URL]*\n\nFirst paragraph [1].\n\n**Bold** second.\n\n"
    "**Excerpt:** a hook\nthat wraps.\n\n---\n\n*Footnotes:*\n1. A note.\n"
)


def test_post_body_keeps_the_post_and_one_rule_before_footnotes():
    assert post_body(POST_WITH_FOOTNOTE) == "First paragraph [1].\n\n**Bold** second.\n\n---\n\n*Footnotes:*\n1. A note.\n"


def test_blog_package_body_has_no_writer_scaffolding(tmp_path, monkeypatch):
    from pipeline.nodes.wordpress_draft import node_wordpress_draft
    from pipeline.publish import package

    monkeypatch.setattr("pipeline.nodes.wordpress_draft.current_profile", lambda: "prod")
    rd = tmp_path / "run"
    rd.mkdir()
    node_wordpress_draft({"run_dir": str(rd), "blog_post_title": "t", "video_date": "2026-11-18",
                          "blog_post_text": POST_WITH_FOOTNOTE, "blog_post_excerpt": "a hook that wraps.",
                          "featured_image_path": ""})
    body = package.read(rd, "blog")["fields"]["body"]
    assert body.startswith("First paragraph [1].")
    assert "Excerpt" not in body and "YOUTUBE_SHORT_URL" not in body and not body.startswith("---")
    assert package.read(rd, "blog")["fields"]["excerpt"] == "a hook that wraps."

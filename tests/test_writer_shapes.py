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
    _build_system_prompt,
    _check_post,
    _parse_decline,
    _parse_shape,
    node_writer,
)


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
    assert _parse_shape("**Shape:** Technical note\n") == "technical"
    assert _parse_shape("**Shape:** `Reflection`\n") == "reflection"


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


def test_missing_excerpt_warns_but_writes(tmp_path, capsys):
    text = _post("lesson", 150).split("**Excerpt:**")[0]
    out = _write(tmp_path, text)
    assert out["blog_post_excerpt"] == ""
    assert "WARN no **Excerpt:** line" in capsys.readouterr().out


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

def test_prompt_states_no_invention_rule_and_shapes():
    prompt = _build_system_prompt()
    assert "NEVER INVENT" in prompt
    for shape in POST_SHAPES:
        assert f"**Shape:** {shape}" in prompt or shape in prompt
    assert "400-1000 words in the body" not in prompt
    assert "\n- 6-9 paragraphs." not in prompt


def test_prompt_says_no_story_is_not_a_reason_to_decline():
    prompt = _build_system_prompt()
    assert "not a reason to decline" in prompt.lower()

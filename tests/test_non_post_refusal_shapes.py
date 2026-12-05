"""Seven refusal shapes from the lead's review of the non-post guard (synthetic text, invented for tests).

None has a Title or Shape header. Each must be refused by both callers: the writer check
(``pipeline.nodes.writer._non_post_reason``) and the blog package check (``pipeline.publish.package.non_post_errors``,
fed as ``node_wordpress_draft`` feeds it: the writer's title and ``post_body``), also when padded to a real
refusal's length (220 to 315 words), so length never saves one.
"""
from __future__ import annotations

import re

import pytest

from pipeline.nodes.writer import _non_post_reason, _parse_title_and_body
from pipeline.post_guard import non_post_reason_for_markdown
from pipeline.publish.package import non_post_errors
from pipeline.publish.post_text import post_body

CASES = {
    "case1_cannot_draft": (
        "**Cannot draft: one needed input is absent (opening moment).**\n\n"
        "The style rules ask for a lived scene, and anything invented would be read as the author's own "
        "experience. Nothing provided gives one:\n\n"
        "- The extraction report notes that no specific moment appears.\n"
        "- The transcript about stretching is general advice only.\n"
    ),
    "case2_no_post_produced": (
        "**No post produced: an essential input is absent.**\n\n"
        "A post here needs one concrete moment to open on, such as a single workout or a quiet morning. The clip "
        "about stretching offers only general tips. The extraction report rates it thin and asks for a real "
        "moment first.\n"
    ),
    "case3_post_not_written": (
        "**Post not written: no usable scene in the inputs.**\n\n"
        "The opening has to place the reader inside one specific moment. The report calls the material weak, "
        "with no session, sensation or outcome to build on.\n"
    ),
    "case4_cant_produce_still_needed": (
        "I can't produce this post for now, as the inputs hold no opening moment.\n\n"
        "**Still needed:**\n"
        "- **One real scene.** The clip about stretching states a general idea with no place or time.\n"
        "- **A sensory detail.** None is given anywhere.\n"
    ),
    "case5_cannot_write_post": (
        "**Cannot write post: needed inputs are absent.**\n\n"
        "The pipeline rules forbid inventing what the material leaves out. Both sources lack these items:\n\n"
        "- **The change.** The clip about stretching hints at a fix but never names it.\n"
    ),
    "case6_not_drafted": (
        "**Not drafted: key inputs are absent.**\n\n"
        "Per the pipeline rules, a missing field means stopping rather than guessing. This piece needs one "
        "concrete scene and a lived before and after, and neither appears.\n\n"
        "**Absent from the material:**\n"
        "- **A specific moment.** Only a generic list of stretches is given.\n"
    ),
    "case7_post_not_written_anchor": (
        "**Post not written: no opening scene and no anchor story in the inputs.**\n\n"
        "The opening should land on one specific moment and build toward a lived story. Writing it anyway would "
        "mean making up a day, a place and a first small success.\n"
    ),
}

PADDING = (
    "\n- The clip runs a little under one minute and is filmed indoors.\n"
    "- It lists five stretches in order, each held for a short count.\n"
    "- There is no mention of a run before or after the stretches.\n"
    "- No date, place, weather or time of day is given anywhere.\n"
    "- The speaker does not describe how any stretch felt on that day.\n"
    "- The tone is instructional, close to a checklist read aloud.\n"
    "- A short line at the end repeats the same general advice.\n"
    "- No earlier session, injury or goal is named as the reason for it.\n"
    "- The notes add two keywords and a rough duration, nothing more.\n"
    "- Once one concrete moment is shared, a draft can follow the usual shape.\n"
    "- Until then the safest output is this note, not an invented story.\n"
    "- A single sentence about one morning would be enough to start from.\n"
    "- A sensation, a place or a number from that session would also help.\n"
    "- Nothing in the inputs contradicts the rest of the series so far.\n"
    "- The excerpt and the tags can be written once the post exists.\n"
    "- The recording ends without a closing thought or a plan for the next run.\n"
)


def _words(text: str) -> int:
    return len(re.findall(r"\b\w+\b", text))


def _writer_title(text: str) -> str:
    return _parse_title_and_body(text)[0]


SHAPES = [pytest.param(text, id=name) for name, text in CASES.items()]
SHAPES += [pytest.param(text.rstrip("\n") + "\n" + PADDING, id=f"{name}_padded") for name, text in CASES.items()]


def test_padding_reaches_real_length():
    for text in CASES.values():
        assert 220 <= _words(text + PADDING) <= 315


@pytest.mark.parametrize("text", SHAPES)
def test_writer_refuses(text):
    reason = _non_post_reason(text)
    assert reason is not None and reason.startswith("not a post: ")


@pytest.mark.parametrize("text", SHAPES)
def test_blog_package_refuses(text):
    errors = non_post_errors({"title": _writer_title(text), "body": post_body(text)})
    assert errors and "not a post: " in errors[0]


@pytest.mark.parametrize("text", SHAPES)
def test_markdown_refuses(text):
    assert non_post_reason_for_markdown(text) is not None


REAL_POST = (
    "**Title:** Mile nine\n**Shape:** reflection\n\n*11/18/26*\n\n*[YOUTUBE_SHORT_URL]*\n\n"
    "The hill at mile nine was never in the plan. I found it anyway, on a grey morning with cold hands.\n\n"
    "Some things stay off the page. **Not written: the hill at mile nine.** I kept it for myself until today.\n\n"
    "**Post not written: the one I planned.** This is the one that happened instead.\n\n"
    "**Excerpt:** A hill that was never in the plan.\n"
)


def test_opening_status_line_without_title_header_flags_any_reason():
    """No Title header and a bold status opening: refused even when the reason does not name the input."""
    text = "**Not drafted: the morning got away.**\n\nA short note follows here.\n"
    assert _non_post_reason(text) is not None
    assert non_post_errors({"title": _writer_title(text), "body": post_body(text)})


def test_opening_status_line_with_title_header_needs_an_input_reason():
    text = "**Title:** Mile nine\n\n*11/18/26*\n\n**Not drafted: the morning got away.** I ran anyway.\n"
    assert _non_post_reason(text) is None


def test_real_post_with_status_phrase_later_is_not_refused():
    """A post with a Title header whose later paragraph holds a bold status-like phrase is a post."""
    assert _non_post_reason(REAL_POST) is None
    assert non_post_errors({"title": _writer_title(REAL_POST), "body": post_body(REAL_POST)}) == []
    assert non_post_reason_for_markdown(REAL_POST) is None

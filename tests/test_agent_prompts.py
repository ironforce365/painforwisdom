"""Stage prompts live in pipeline/agents/, not .claude/agents/ (spec 2026-10-30-harness-housekeeping §2.3a)."""
import re

import pytest

from pipeline.runtime import PROJECT_ROOT, load_agent_prompt

STAGE_PROMPTS = [
    "activity-inputs.md",  # appended to a stage's prompt in an activity run
    "coaching-thought-extractor.md",
    "kb-curator.md",
    "painforwisdom-writer.md",
    "research-curator.md",
    "youtube-upload-agent.md",
]


@pytest.mark.parametrize("filename", STAGE_PROMPTS)
def test_stage_prompt_loads_without_frontmatter(filename):
    body = load_agent_prompt(filename)
    assert body.strip()
    assert not body.lstrip().startswith("---")


def test_stage_prompts_not_in_claude_agents():
    # .claude/agents/ holds the lead-pilot Claude Code agents now; stage prompts must stay out.
    agents = PROJECT_ROOT / ".claude" / "agents"
    assert not any((agents / f).exists() for f in STAGE_PROMPTS)


@pytest.mark.parametrize("filename", STAGE_PROMPTS)
def test_stage_prompt_keeps_execution_context(filename):
    # Spec 2026-10-30-harness-housekeeping §6.4a: appendix survived the rename.
    assert "EXECUTION CONTEXT" in load_agent_prompt(filename)


def test_model_constants_are_priced():
    from pipeline.cost_forecast import PRICES
    from pipeline.runtime import DEEP_MODEL, DEFAULT_MODEL

    assert DEFAULT_MODEL in PRICES and DEEP_MODEL in PRICES


# --- writer: lists of phrases, themes and sample lines describe register, never supply content ------------------

REGISTER_CONDITION = (
    "This describes register, not content: use an item only when the transcript itself contains the word or the idea."
)
FINGERPRINT_LISTS = [
    "Opening patterns observed",
    "Bold spine examples",
    "Rhetorical question energy",
    "Closing energy",
    "Personal vocabulary",
    "Recurring themes",
    "Grammar and authenticity notes",
]


def _flat(text: str) -> str:
    return " ".join(text.split())


def _writer_section(start: str, end: str) -> str:
    body = load_agent_prompt("painforwisdom-writer.md")
    assert body.count(start) == 1 and body.count(end) == 1
    return body.split(start)[1].split(end)[0]


def _fingerprint_lists() -> dict[str, str]:
    """{heading: its list} for every ``**Heading:**`` block of the writer's Step 1."""
    parts = re.split(r"^\*\*(.+?):\*\*", _writer_section("### Step 1", "### Step 2"), flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2]))


def _tone_bullets() -> list[str]:
    return re.split(r"^- ", _writer_section("## TONE RULES", "## WHAT TO AVOID"), flags=re.MULTILINE)[1:]


def test_writer_fingerprint_lists_are_the_known_ones():
    # A new or renamed list must be added here, so the per-list check below covers it.
    headings = list(_fingerprint_lists())
    assert len(headings) == len(FINGERPRINT_LISTS)
    assert all(h.startswith(name) for h, name in zip(headings, FINGERPRINT_LISTS))


@pytest.mark.parametrize("name", FINGERPRINT_LISTS)
def test_writer_fingerprint_list_carries_the_register_condition(name):
    [block] = [text for heading, text in _fingerprint_lists().items() if heading.startswith(name)]
    assert REGISTER_CONDITION in _flat(block)


@pytest.mark.parametrize("name", ["Closing energy", "Recurring themes"])
def test_writer_closing_and_themes_name_the_register(name):
    [block] = [text for heading, text in _fingerprint_lists().items() if heading.startswith(name)]
    assert "Short, declarative, gritty but hopeful." in _flat(block)


@pytest.mark.parametrize("marker", ["Driven by legacy", "not a superstar"])
def test_writer_tone_line_carries_the_register_condition(marker):
    [bullet] = [b for b in _tone_bullets() if marker in b]
    assert REGISTER_CONDITION in _flat(bullet)


def test_writer_vocabulary_is_not_offered_for_use():
    assert "to use naturally" not in _flat(load_agent_prompt("painforwisdom-writer.md"))

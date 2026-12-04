"""Extractor reports "no story" as a fact (shape hint), not as a quality verdict (queue item 113)."""
from __future__ import annotations

from unittest.mock import patch

from pipeline.nodes.extract import _build_system_prompt, node_extract

REPORT = """---
### COACHING THOUGHT EXTRACTION REPORT

**Content Quality:** Strong

**If weak or flagged, reason:**
(n/a)

---

**Core Insight:**
Pace is a skill.

**Story Anchor:**
None: no scene in the transcript.

**Shape Hint:**
technical

**Blog Post Seed:**
How he paces.

**Themes:**
pacing
---
"""


def test_prompt_asks_for_shape_hint():
    prompt = _build_system_prompt()
    assert "**Shape Hint:**" in prompt
    for shape in ("story", "reflection", "lesson", "technical"):
        assert shape in prompt


def test_no_story_is_not_a_weak_criterion():
    prompt = _build_system_prompt()
    assert "Abstract principles without a story" not in prompt
    assert "not a quality verdict" in prompt
    assert "flag it rather than polish it" in prompt  # the integrity rule stays


def test_story_anchor_does_not_ask_for_sensory_detail():
    assert "concrete sensory detail" not in _build_system_prompt()


def test_quality_with_a_trailing_note_is_its_first_word(tmp_path):
    report = REPORT.replace("**Content Quality:** Strong", "**Content Quality:** Strong (micro-content; a usable seed)")
    assert _extract(tmp_path, report)["content_quality"] == "Strong"


def _extract(tmp_path, report):
    llm = {"text": report, "model": "m", "input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0,
           "cache_creation_tokens": 0, "cost_usd": 0.0, "billing_mode": "api-credits"}
    state = {"transcript_text": "t", "transcript_path": "x.txt", "video_date": "2026-11-10", "run_dir": str(tmp_path)}
    with patch("pipeline.nodes.extract.call_llm", return_value=llm):
        return node_extract(state)


def test_node_parses_shape_hint(tmp_path):
    llm = {"text": REPORT, "model": "m", "input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0,
           "cache_creation_tokens": 0, "cost_usd": 0.0, "billing_mode": "api-credits"}
    state = {"transcript_text": "t", "transcript_path": "x.txt", "video_date": "2026-11-10", "run_dir": str(tmp_path)}
    with patch("pipeline.nodes.extract.call_llm", return_value=llm):
        out = node_extract(state)
    assert out["shape_hint"] == "technical"
    assert out["content_quality"] == "Strong"


def test_budget_fits_a_full_report_and_a_cut_is_logged(tmp_path, capsys):
    import json

    from pipeline.nodes import extract

    assert extract.MAX_TOKENS >= 4000  # 2000 cut prod reports before Themes/Frameworks
    llm = {"text": REPORT, "model": "m", "input_tokens": 1, "output_tokens": 4000, "cache_read_tokens": 0,
           "cache_creation_tokens": 0, "cost_usd": 0.0, "billing_mode": "api-credits", "stop_reason": "length"}
    state = {"transcript_text": "t", "transcript_path": "x.txt", "video_date": "2026-11-10", "run_dir": str(tmp_path)}
    with patch("pipeline.nodes.extract.call_llm", return_value=llm) as call:
        node_extract(state)
    assert call.call_args.kwargs["max_tokens"] == extract.MAX_TOKENS
    assert "WARNING: report cut at max_tokens" in capsys.readouterr().out
    metric = json.loads((tmp_path / "runs.jsonl").read_text().splitlines()[-1])
    assert metric["stop_reason"] == "length"


def test_a_complete_report_logs_no_cut_warning(tmp_path, capsys):
    import json

    llm = {"text": REPORT, "model": "m", "input_tokens": 1, "output_tokens": 900, "cache_read_tokens": 0,
           "cache_creation_tokens": 0, "cost_usd": 0.0, "billing_mode": "api-credits", "stop_reason": "stop"}
    state = {"transcript_text": "t", "transcript_path": "x.txt", "video_date": "2026-11-10", "run_dir": str(tmp_path)}
    with patch("pipeline.nodes.extract.call_llm", return_value=llm):
        node_extract(state)
    assert "WARNING" not in capsys.readouterr().out
    assert json.loads((tmp_path / "runs.jsonl").read_text().splitlines()[-1])["stop_reason"] == "stop"

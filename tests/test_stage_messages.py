"""The system and user messages of the four text stages in a run without an activity, byte for byte
(spec 2027-01-01-activity-source section 3.2). The fixtures were committed before any stage was edited.

A deliberate change of a stage prompt regenerates them: STAGE_MESSAGES_UPDATE=1 python -m pytest tests/test_stage_messages.py
Paths differ per machine and per test run, so the temporary directory is written as <TMP>.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List

import pytest

from pipeline.nodes import extract, kb_curator, research, writer

FIXTURES = Path(__file__).parent / "fixtures" / "stage_messages"
DATE = "2026-02-03"
TRANSCRIPT = "I did not want to start today.\nI started anyway, and the first hill was the worst one."
REPORT = "**Content Quality:** Strong\n\n**Core Insight:**\nStarting is the hard part.\n\n**Themes:**\nstarting-anyway"


class Captured(Exception):
    """Raised by the fake LLM: the messages are all these tests need."""


@pytest.fixture
def vault(tmp_path, monkeypatch) -> Path:
    book = tmp_path / "vault" / "gonzalo-book"
    for sub in ("themes", "frameworks", "entries"):
        (book / sub).mkdir(parents=True)
    (book / "themes" / "starting-anyway.md").write_text("# Starting anyway\n\n## Entries\n")
    (book / "frameworks" / "first-hill.md").write_text("# First hill\n")
    (book / "entries" / "2026-01-02-cold-start.md").write_text("# 2026-01-02\n")
    (book / "_index.md").write_text("| Date | Entry |\n|---|---|\n| 2026-01-02 | [[2026-01-02-cold-start]] |\n")
    (book / "book-outline.md").write_text("# Book Outline\n")
    (book / "research-index.md").write_text("| Title | Entry |\n|---|---|\n| A Book | 2026-01-02-cold-start |\n")
    stats = tmp_path / "theme_stats.json"
    stats.write_text(json.dumps({"as_of": "2026-02-01", "themes": {
        "starting-anyway": {"saturated": True, "pending": 3, "total": 40, "covered_angles": ["habit"]}}}))
    monkeypatch.setattr(kb_curator, "VAULT_PATH", tmp_path / "vault")
    monkeypatch.setattr(kb_curator, "VAULT_ROOT", book)
    monkeypatch.setattr(research, "VAULT_PATH", tmp_path / "vault")
    monkeypatch.setattr(research, "_THEME_STATS_PATH", stats)
    monkeypatch.setattr(writer, "_build_cross_post_context",
                        lambda themes, **_: f"## CROSS-POST CONTEXT\nthemes: {', '.join(themes)}")
    monkeypatch.delenv("PIPELINE_MODEL", raising=False)
    return book


def _state(tmp_path: Path) -> Dict[str, Any]:
    return {"run_dir": str(tmp_path / "run"), "video_date": DATE, "transcript_path": "/in/transcript_2026-02-03.txt",
            "transcript_text": TRANSCRIPT, "extraction_report": REPORT, "themes": ["starting-anyway"],
            "vault_entry_slug": "2026-02-03-first-hill"}


def _approval(state: Dict[str, Any]) -> None:
    kb_curator._call_llm_for_plan(state, [("NEW THEME first-hill", "yes, but call it cold-start")])


CASES = {
    "extract": (extract, extract.node_extract),
    "kb_curator": (kb_curator, kb_curator.node_kb_curator),
    "kb_curator_approval": (kb_curator, _approval),
    "writer": (writer, writer.node_writer),
    "research": (research, research.node_research),
}


@pytest.mark.parametrize("case", CASES)
def test_messages_without_an_activity_are_unchanged(case, vault, tmp_path, monkeypatch):
    module, call = CASES[case]
    calls: List[Dict[str, Any]] = []

    def fake_llm(model, system, user, **kwargs):
        calls.append({"system": system, "user": user, "call": json.dumps({"model": model, **kwargs}, sort_keys=True)})
        raise Captured

    monkeypatch.setattr(module, "call_llm", fake_llm)
    with pytest.raises(Captured):
        call(_state(tmp_path))

    for part, text in calls[0].items():
        path = FIXTURES / f"{case}.{part}.txt"
        got = text.replace(str(tmp_path), "<TMP>").encode()
        if os.environ.get("STAGE_MESSAGES_UPDATE"):
            path.write_bytes(got)
        assert got == path.read_bytes(), f"{path.name} changed"

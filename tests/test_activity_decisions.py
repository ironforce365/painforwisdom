"""The decision block of a reply and the record a stage writes (spec 2027-01-01-activity-source 1.5, 3.3)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from pipeline.activity import decisions

DATA = json.loads((Path(__file__).parent / "fixtures" / "activity" / "inputs.json").read_text())
IDS = [i["id"] for i in DATA["inputs"]]
M = decisions.MARKER
BLOCK = {"decision": "use", "reason": "he says it", "inputs": [{"id": "C1", "used": True, "reason": "his words"}]}
J = json.dumps(BLOCK)


def _full(**extra):
    return {"decision": "use", "reason": "r", "inputs": [{"id": i, "used": True, "reason": f"about {i}"} for i in IDS], **extra}


@pytest.mark.parametrize("reply, rest", [
    (f"post\n\n{M}\n{J}\n{M}\n", "post\n"),
    (f"post\n\n{M}\n{J}", "post\n"),
    (f"post\n{M}\n```json\n{J}\n```\n{M}", "post\n"),
    (f"post\n```\n{M}\n{J}\n{M}\n```\n", "post\n"),
    (f"post\n\n{J}\n", "post\n"),
    (f"post\n\n```json\n{J}\n```\n", "post\n"),
    (f"{M}\n{J}\n{M}\npost", "post\n"),
])
def test_split_takes_the_block_off(reply, rest):
    assert decisions.split(reply) == (rest, BLOCK)


def test_split_without_a_block_changes_nothing():
    text = "  ---\n**Title:** a\n---kb-plan---\n\n"
    assert decisions.split(text) == (text, None)


@pytest.mark.parametrize("broken", [
    f'{M}\n{{"decision": "use", "private_terms": ["Brannoc"\n{M}',
    f'{M}\n{{"decision": "use", "private_terms": ["Brann',
    f"{M}\nuse, because of Brannoc\n{M}",
    f'{M}\n["Brannoc"]\n{M}',
    '{"decision": "use", "private_terms": ["Brann',
])
def test_a_broken_block_is_none_and_leaves_nothing_behind(broken):
    rest, block = decisions.split(f"the post\n\n{broken}")
    assert rest == "the post\n" and block is None


def test_record_of_a_full_block(tmp_path):
    out = decisions.record(tmp_path, "writer", "blog post", _full(), DATA, decision="use")
    assert json.loads((tmp_path / "decisions" / "writer.json").read_text()) == out
    assert list(out) == ["schema", "stage", "content", "decision", "reason", "inputs", "private_terms", "source",
                         "rejected", "complete"]
    assert out["complete"] and out["private_terms"] is None and out["source"] is None and out["rejected"] == []
    assert [i["id"] for i in out["inputs"]] == IDS
    # C2 could not be obtained: it cannot have been used, whatever the stage says.
    assert [i["id"] for i in out["inputs"] if not i["used"]] == ["C2"]


def test_record_keeps_every_input_once_and_drops_unknown_ones(tmp_path):
    block = {**BLOCK, "inputs": [*BLOCK["inputs"], {"id": "C1", "used": False, "reason": "again"},
                                 {"id": "X9", "used": True, "reason": "invented"}, "junk", {"id": "N1", "used": "yes"}]}
    out = decisions.record(tmp_path, "writer", "blog post", block, DATA)
    assert [i["id"] for i in out["inputs"]] == IDS
    assert out["inputs"][0] == {"id": "C1", "used": True, "reason": "his words"}
    assert all(i == {"id": i["id"], "used": False, "reason": decisions.NOT_SAID} for i in out["inputs"][1:])
    assert out["complete"] is False


@pytest.mark.parametrize("block", [None, {}, {"decision": "perhaps", "inputs": "all"}])
def test_record_without_a_usable_block(tmp_path, block):
    out = decisions.record(tmp_path, "extract", "coaching thought", block, DATA, decision="use")
    assert out["decision"] == "use" and out["complete"] is False and out["private_terms"] is None
    assert [i["id"] for i in out["inputs"]] == IDS
    assert decisions.private_terms(tmp_path) is None


def test_what_happened_wins_over_what_the_block_says(tmp_path):
    out = decisions.record(tmp_path, "writer", "blog post", _full(), DATA, decision="skip", reason="too thin")
    assert (out["decision"], out["reason"]) == ("skip", "too thin") and not any(i["used"] for i in out["inputs"])
    out = decisions.record(tmp_path, "writer", "blog post", _full(decision="skip"), DATA, decision="use")
    assert (out["decision"], out["reason"]) == ("use", "the stage said skip: r")


@pytest.mark.parametrize("given, kept", [
    (["Brannoc", " Brannoc ", "", "Mount Lantern"], ["Brannoc", "Mount Lantern"]),
    ([], []),
    ("Brannoc", None),
    (["Brannoc", 3], None),
    (None, None),
])
def test_private_terms(tmp_path, given, kept):
    out = decisions.record(tmp_path, "extract", "coaching thought", _full(private_terms=given), DATA, decision="use")
    assert out["private_terms"] == kept == decisions.private_terms(tmp_path)
    assert out["complete"] is (kept is not None)
    assert decisions.record(tmp_path, "writer", "blog post", _full(private_terms=given), DATA)["private_terms"] is None


def test_private_terms_without_a_record(tmp_path):
    assert decisions.private_terms(tmp_path) is None


def test_record_skip_and_the_fields_of_the_short(tmp_path):
    out = decisions.record_skip(tmp_path, "research", "Notion research pages", "no entry", DATA)
    assert out["decision"] == "skip" and out["complete"] is True
    assert all(i["used"] is False and i["reason"] == "no entry" for i in out["inputs"])
    out = decisions.record(tmp_path, "youtube_metadata", "YouTube Short", _full(), DATA, source="M1",
                           rejected=[{"id": "M3", "reason": "not downloaded"}])
    assert out["source"] == "M1" and out["rejected"] == [{"id": "M3", "reason": "not downloaded"}]


@pytest.mark.parametrize("text, reason", [
    ("RESEARCH_SKIPPED: nothing to look up", "nothing to look up"),
    ("Sorry.\n**RESEARCH_SKIPPED:** nothing here", "nothing here"),
    ("RESEARCH_SKIPPED:", decisions.NO_REASON),
    ("I could reply RESEARCH_SKIPPED: but no", None),
])
def test_skip_line(text, reason):
    assert decisions.skip_line(text, "RESEARCH_SKIPPED:") == reason

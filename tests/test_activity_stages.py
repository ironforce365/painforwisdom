"""The four text stages in an activity run, with a fake LLM (spec 2027-01-01-activity-source section 3).

The activity is invented. A run without an activity is pinned by test_stage_messages.py.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from pipeline import contracts, post_override
from pipeline.activity import decisions, inputs
from pipeline.nodes import extract, kb_curator, notion_blog, notion_research, research, writer
from pipeline.nodes.validators import summarizer
from pipeline.nodes.validators.branch_research import node_bv_research
from pipeline.nodes.validators.branch_wordpress import node_bv_wordpress
from pipeline.nodes.validators.pre import node_pre_validator
from pipeline.nodes.wordpress_draft import node_wordpress_draft

FIXTURE = Path(__file__).parent / "fixtures" / "activity" / "inputs.json"
DATA = json.loads(FIXTURE.read_text())
IDS = [i["id"] for i in DATA["inputs"]]
TERMS = ["Mount Lantern", "Brannoc"]
M = decisions.MARKER

REPORT = "**Content Quality:** Weak\n\n**Core Insight:**\nKeep walking past Mount Lantern.\n\n**Themes:**\nstarting-anyway\n"
POST = ("**Title:** keep walking\n\n**Shape:** reflection\n\n*02/03/26*\n\n" + "I wanted to turn around and I kept walking. " * 12
        + "\n\n**Excerpt:** I kept walking.\n")
CSV = ('```csv\nTitle,Type,Author/Host,Specific Location,Category,Research Angle,Relevance,Source URL,Paywall,Coaching Theme,'
       'Vault Entry,Reachable,Reachability Reason\n"A","Article","B","","Going Deeper","habit","r","","false",'
       '"starting-anyway","[date]-first-hill","no","x"\n```')
PROCEED = {"action": "PROCEED", "entry_slug": "2026-02-03-first-hill",
           "entry_body": "# 2026-02-03\n\n## Story Anchor\nx\n\n## Core Insight\ny\n",
           "timeline_row": "| 2026-02-03 | [[2026-02-03-first-hill]] | t | Weak | i |", "theme_updates": [],
           "framework_updates": [], "book_outline_body": "# Book Outline\n", "curator_summary": "ok"}
ASK = {"action": "NEEDS_APPROVAL_THEME", "proposed_theme": "walking-on", "reason": "new", "definition": "d"}


def _plan(plan: Dict[str, Any]) -> str:
    return f"---kb-plan---\n{yaml.safe_dump(plan, sort_keys=False)}---kb-plan---"


def _block(decision: str = "use", reason: str = "it carries one thought", **extra: Any) -> str:
    rows = [{"id": i, "used": i == "C1", "reason": f"about {i}"} for i in IDS]
    return f"\n\n{M}\n" + json.dumps({"decision": decision, "reason": reason, "inputs": rows, **extra}) + f"\n{M}\n"


STAGES = {
    "extract": (extract, extract.node_extract, REPORT),
    "kb_curator": (kb_curator, kb_curator.node_kb_curator, _plan(PROCEED)),
    "writer": (writer, writer.node_writer, POST),
    "research": (research, research.node_research, CSV),
}


class Llm:
    """Answers with the next reply and keeps what it was asked."""

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.replies: List[str] = []

    def __call__(self, model: str, system: str, user: str, **kwargs: Any) -> Dict[str, Any]:
        self.calls.append({"system": system, "user": user, **kwargs})
        return {"text": self.replies.pop(0), "model": model, "input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0,
                "cache_creation_tokens": 0, "cost_usd": 0.01, "duration_s": 1.0, "stop_reason": "end_turn",
                "billing_mode": "api"}


@pytest.fixture
def llm(monkeypatch) -> Llm:
    fake = Llm()
    for module in (extract, kb_curator, writer, research):
        monkeypatch.setattr(module, "call_llm", fake)
    monkeypatch.delenv("PIPELINE_MODEL", raising=False)
    return fake


@pytest.fixture
def vault(tmp_path, monkeypatch) -> Path:
    book = tmp_path / "vault" / "gonzalo-book"
    for sub in ("themes", "frameworks", "entries"):
        (book / sub).mkdir(parents=True)
    (book / "_index.md").write_text("| Date | Entry |\n|---|---|\n")
    (book / "book-outline.md").write_text("# Book Outline\n")
    (book / "research-index.md").write_text("| Title | Entry |\n|---|---|\n| A Book | 2026-01-02-brannoc |\n")
    monkeypatch.setattr(kb_curator, "VAULT_PATH", tmp_path / "vault")
    monkeypatch.setattr(kb_curator, "VAULT_ROOT", book)
    monkeypatch.setattr(research, "VAULT_PATH", tmp_path / "vault")
    monkeypatch.setattr(research, "_THEME_STATS_PATH", tmp_path / "none.json")
    monkeypatch.setattr(writer, "_build_cross_post_context", lambda themes, **_: "")
    return book


@pytest.fixture
def state(tmp_path, vault) -> Dict[str, Any]:
    run = tmp_path / "run"
    inputs.save(run / "activity" / "inputs.json", DATA)
    decisions.record(run, "extract", "coaching thought", {"private_terms": TERMS}, DATA)
    return {"run_dir": str(run), "run_id": "r", "video_date": "2026-02-03", "extraction_report": REPORT,
            "vault_entry_slug": "2026-02-03-mount-lantern", "activity_selection_path": str(run / "activity" / "selection.json"),
            "activity_inputs_path": str(run / "activity" / "inputs.json")}


def _record(state: Dict[str, Any], stage: str) -> Dict[str, Any]:
    return json.loads((Path(state["run_dir"]) / "decisions" / f"{stage}.json").read_text())


def _metric(state: Dict[str, Any], stage: str) -> Dict[str, Any]:
    path = next(Path(state["run_dir"]).rglob("*.jsonl"))
    return [r for r in map(json.loads, path.read_text().splitlines()) if r["stage"] == stage][-1]


# --- what a stage reads and writes -------------------------------------------------------------------------------


@pytest.mark.parametrize("stage", STAGES)
def test_message_holds_every_input_and_the_record_is_written(stage, state, llm):
    _, node, reply = STAGES[stage]
    llm.replies = [reply + _block(**({"private_terms": TERMS} if stage == "extract" else {}))]
    node(state)

    (call,) = llm.calls
    block = call["user"][call["user"].index("## ACTIVITY INPUTS"):]
    assert re.findall(r"^### (\S+) \|", block, re.MULTILINE) == IDS
    assert "missing: download failed: 404" in block
    assert "RAW TRANSCRIPT" not in call["user"] and "\nTranscript:" not in call["user"]
    assert call["system"].endswith(inputs.system_appendix())
    usual = {"extract": 4000, "kb_curator": 16000, "writer": 3000, "research": 8000}[stage]
    assert call["max_tokens"] == usual + 1500

    record = _record(state, stage)
    assert record["complete"] is True and record["decision"] == "use" and record["reason"] == "it carries one thought"
    assert record["content"] == decisions.CONTENT[stage]
    assert [(i["id"], i["used"]) for i in record["inputs"]] == [(i, i == "C1") for i in IDS]
    assert record["private_terms"] == (TERMS if stage == "extract" else None)


@pytest.mark.parametrize("tail", ["", f'\n{M}\n{{"decision": "use", "private_terms": ["Brannoc"\n{M}', f"\n{M}\nused it all\n{M}"],
                         ids=["absent", "broken", "prose"])
@pytest.mark.parametrize("stage", STAGES)
def test_without_a_usable_block_the_output_is_the_same(stage, tail, state, llm, vault):
    _, node, reply = STAGES[stage]
    llm.replies = [reply + _block()]
    good = node(state)
    files = {p: p.read_text() for p in Path(state["run_dir"]).rglob("*") if p.suffix in (".md", ".csv")}

    _plans(state).unlink(missing_ok=True)
    _forget_entry(vault)
    llm.replies = [reply + tail]
    assert node(state) == good
    assert {p: p.read_text() for p in files} == files
    assert not any(M in text or "private_terms" in text for text in files.values())
    record = _record(state, stage)
    assert record["complete"] is False and record["decision"] == "use"
    assert [i["id"] for i in record["inputs"]] == IDS


def test_contracts_of_an_activity_run(state):
    contracts.assert_inputs("extract", state)
    contracts.assert_inputs("writer", state)
    del state["activity_inputs_path"]
    for node in ("extract", "writer"):
        with pytest.raises(contracts.InputContractError, match="activity_inputs_path"):
            contracts.assert_inputs(node, state)


def test_an_accepted_rejected_post_keeps_its_decision(state, llm, monkeypatch):
    llm.replies = ["**Title:** x\n\nno shape" + _block()]
    with pytest.raises(writer.WriterOutputError):
        writer.node_writer(state)
    assert not (Path(state["run_dir"]) / "decisions" / "writer.json").exists()
    monkeypatch.setattr(post_override, "load", lambda run_dir: {"detector_reason": "d"})
    monkeypatch.setattr(post_override, "accepted_output", lambda run_dir: POST)
    writer.node_writer(state)
    assert len(llm.calls) == 1
    assert _record(state, "writer")["complete"] is True


# --- research sends nothing private to the web -------------------------------------------------------------------


def test_the_research_message_holds_nothing_private(state, llm):
    state["extraction_report"] += ("\nOn 2026-02-03, the Ridge of Ash Loop with brannoc, past MOUNT-LANTERN climb; "
                                   "February 3rd, 3 de febrero, 03/02/2026, 03-02-26, 3.2.26.")
    data = json.loads(FIXTURE.read_text())
    data["inputs"][3]["text"] = "#BrannocTrail and brannocs hut, 03-02-26, 3.2.26"
    inputs.save(state["activity_inputs_path"], data)
    llm.replies = [CSV + _block()]
    out = research.node_research(state)
    user = llm.calls[0]["user"]
    assert not re.search(r"lantern|brannoc|ridge.?of.?ash|febr", user, re.IGNORECASE)
    assert not re.search(r"\d{4}-\d{2}-\d{2}|\d{1,2}([-/.])\d{1,2}\1\d{2}", user)
    assert "example.invalid" not in user and "[private]" in user and "[date]" in user
    # The row still points at the real entry, which the model never saw.
    assert '"2026-02-03-mount-lantern"' in Path(out["research_csv_path"]).read_text()


def test_research_without_a_term_list_asks_nobody(state, llm):
    decisions.record(state["run_dir"], "extract", "coaching thought", None, DATA, decision="use")
    assert research.node_research(state) == {"research_skipped": True,
                                             "research_skip_reason": "private names could not be listed"}
    assert llm.calls == []
    assert _record(state, "research")["reason"] == "private names could not be listed"


def test_an_empty_term_list_is_a_list(state, llm):
    decisions.record(state["run_dir"], "extract", "coaching thought", {"private_terms": []}, DATA)
    llm.replies = [CSV + _block()]
    assert research.node_research(state)["research_count"] == 1
    assert "Ridge" not in llm.calls[0]["user"]


# --- skips -------------------------------------------------------------------------------------------------------


def _finish(state: Dict[str, Any], monkeypatch) -> str:
    """Everything after the text stages; returns the summary that is sent."""
    sent: List[str] = []
    monkeypatch.setattr(summarizer, "telegram_send", lambda text: sent.append(text) or 0)
    report = Path(state["run_dir"]) / "extraction_report.md"
    report.write_text(REPORT)
    state.update(extraction_report_path=str(report), content_quality="Weak")
    state.update(notion_research.node_notion_research(state))
    for node in (node_pre_validator, node_bv_research, node_bv_wordpress):
        state.update(node(state))
    state.update(branch_validations_done=["research", "wordpress", "youtube"])
    state.update(summarizer.node_summarizer(state))
    return sent[0]


def test_every_skip_passes_with_its_reason_in_the_summary(state, llm, monkeypatch, vault):
    del state["vault_entry_slug"]
    llm.replies = [_plan({"action": "SKIP", "reason": "no thought of his"}) + _block("skip", "thin"),
                   "WRITER_DECLINED: eleven words of his\nRecord a voice note." + _block("skip", "thin")]
    before = {p: p.read_bytes() for p in vault.rglob("*.md")}
    out = kb_curator.curate(state, lambda payload: pytest.fail("a skip asks for no approval"))
    assert out == {"vault_skipped": True, "vault_skip_reason": "no thought of his"}
    assert {p: p.read_bytes() for p in vault.rglob("*.md")} == before
    state.update(out)
    state.update(writer.node_writer(state))
    assert notion_blog.node_notion_blog(state) == {}
    state.update(research.node_research(state))
    state.update(node_wordpress_draft(state))
    assert len(llm.calls) == 2  # research followed the vault entry without a call

    text = _finish(state, monkeypatch)
    assert state["validator_verdict"] == "PASS"
    assert "activity 2026-02-03" in text and "✗" not in text
    assert text.count("skipped: no thought of his") == 3 and "declined (eleven words of his)" in text
    details = [f["detail"] for key in ("pre_findings", "branch_findings_research", "branch_findings_wordpress") for f in state[key]]
    assert details.count("no thought of his") == 2 and "eleven words of his" in details

    for stage, reason in (("kb_curator", "no thought of his"), ("writer", "eleven words of his"), ("research", "no thought of his")):
        record = _record(state, stage)
        assert (record["decision"], record["reason"]) == ("skip", reason)
        assert not any(i["used"] for i in record["inputs"])
    for stage, reason in (("kb-curator", "no thought of his"), ("writer", "eleven words of his"), ("research", "no thought of his"),
                          ("notion-blog", "eleven words of his"), ("notion-research", "no thought of his")):
        row = _metric(state, stage)
        assert row["skipped"] is True and row["reason"] == reason


def test_research_skips_by_its_own_reply(state, llm, monkeypatch):
    llm.replies = ["RESEARCH_SKIPPED: nothing to look up" + _block("skip", "thin")]
    out = research.node_research(state)
    assert out == {"research_skipped": True, "research_skip_reason": "nothing to look up"}
    assert _record(state, "research")["decision"] == "skip" and _metric(state, "research")["cost_usd"] == 0.01
    assert notion_research.node_notion_research({**state, **out}) == {}
    assert node_bv_research({**state, **out})["branch_verdict_research"] == "PASS"


def test_a_skip_without_a_reason_is_not_a_pass(state):
    for reason in ("", decisions.NO_REASON):
        assert node_bv_research({**state, "research_skipped": True, "research_skip_reason": reason})[
            "branch_verdict_research"] == "PARTIAL"


def test_transcript_checks_apply_when_there_is_one(state):
    names = [f["name"] for f in node_pre_validator(state)["pre_findings"]]
    assert not any("transcript" in n for n in names)
    names = [f["name"] for f in node_pre_validator({**state, "transcript_path": "/none.txt"})["pre_findings"]]
    assert "transcript exists" in names
    del state["activity_selection_path"]
    assert "transcript exists" in [f["name"] for f in node_pre_validator(state)["pre_findings"]]


# --- kb_curator approvals ----------------------------------------------------------------------------------------


def _plans(state: Dict[str, Any]) -> Path:
    return kb_curator._plans_path(state)


def _forget_entry(vault: Path) -> None:
    """The curator refuses to overwrite an entry: take it away to apply the same plan again."""
    (vault / "entries" / "2026-02-03-first-hill.md").unlink(missing_ok=True)


def test_an_approval_replay_keeps_the_decision_record(state, llm, vault):
    class Suspended(Exception):
        pass

    llm.replies = [_plan(ASK) + _block(reason="first"), _plan(PROCEED) + _block(reason="after the reply")]

    def suspend(payload):
        raise Suspended

    with pytest.raises(Suspended):
        kb_curator.curate(state, suspend)
    kb_curator.curate(state, lambda payload: "yes")  # replays the first plan from plans.json
    assert len(llm.calls) == 2
    first = _record(state, "kb_curator")
    assert first["complete"] is True and first["reason"] == "after the reply"

    (Path(state["run_dir"]) / "decisions" / "kb_curator.json").unlink()
    _forget_entry(vault)
    kb_curator.curate(state, lambda payload: "yes")  # all of it from plans.json
    assert len(llm.calls) == 2 and _record(state, "kb_curator") == first


def test_a_reply_without_a_block_keeps_what_was_said_before(state, llm):
    llm.replies = [_plan(ASK) + _block(reason="first"), _plan(PROCEED)]
    kb_curator.curate(state, lambda payload: "yes")
    assert _record(state, "kb_curator")["reason"] == "first"


def test_an_old_plans_file_still_loads(state, llm, vault):
    llm.replies = [_plan(PROCEED) + _block()]
    kb_curator.curate(state, lambda payload: "yes")
    old = json.loads(_plans(state).read_text())
    for plan in old.values():
        del plan["decision"]
    _plans(state).write_text(json.dumps(old))
    _forget_entry(vault)
    kb_curator.curate(state, lambda payload: "yes")
    assert len(llm.calls) == 1 and _record(state, "kb_curator")["complete"] is False


def test_a_format_retry_asks_for_the_block_again(state, llm):
    llm.replies = ["Here is my plan." + _block(reason="first"), _plan(PROCEED)]
    kb_curator.curate(state, lambda payload: "yes")
    assert M in llm.calls[1]["user"] and llm.calls[1]["max_tokens"] == 17500
    assert _record(state, "kb_curator")["reason"] == "first"


def test_skip_is_no_action_without_an_activity(state, llm):
    del state["activity_selection_path"]
    asked: List[Any] = []
    llm.replies = [_plan({"action": "SKIP", "reason": "r"}), _plan(PROCEED)]
    kb_curator.curate(state, lambda payload: asked.append(payload) or "yes")
    assert len(asked) == 1
    assert all("decision" not in plan for plan in json.loads(_plans(state).read_text()).values())


def test_without_an_activity_nothing_new_is_written(state, llm):
    del state["activity_selection_path"]
    for path in (Path(state["run_dir"]) / "decisions").iterdir():
        path.unlink()
    state.update(transcript_text="t", transcript_path="/in/t.txt")
    for stage in ("extract", "writer", "research"):
        _, node, reply = STAGES[stage]
        llm.replies = [reply]
        node(state)
    assert not list((Path(state["run_dir"]) / "decisions").iterdir())
    assert all("ACTIVITY" not in c["user"] + c["system"] for c in llm.calls)
    llm.replies = ["WRITER_DECLINED: thin"]
    state.update(writer.node_writer(state))
    notion_blog.node_notion_blog(state)
    assert "skipped" not in _metric(state, "writer")
    assert not any(json.loads(r)["stage"] == "notion-blog"
                   for r in next(Path(state["run_dir"]).rglob("*.jsonl")).read_text().splitlines())

"""eval/grounding/conversation_eval.py: what it sends, plants and counts.

The process tests start the real coach API as the tool does; only the SDK client and the
subprocess of ``call_llm`` are fakes. No network beyond 127.0.0.1, no CLI, no model.
"""
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("claude_agent_sdk")
pytest.importorskip("uvicorn")

from crisis.filter import check_message
from eval.grounding import conversation_eval as ce
from eval.grounding.segmenter import segment

pytestmark = pytest.mark.integration

# argv = socket fd, JSON options. The judge grounds a claim by every listed source that
# holds its figures, or its words, and by nothing else.
FAKE_AGENT = r'''
import json, re, subprocess, sys, types
import claude_agent_sdk as sdk
import eval.llm as llm
from eval.grounding import conversation_eval

fd, opts = int(sys.argv[1]), json.loads(sys.argv[2])
conversation_eval._PLANTED = not opts.get("no_planted")
turns = []

class Client:
    def __init__(self, options):
        self.resume = options.resume
    async def __aenter__(self):
        return self
    async def __aexit__(self, *exc):
        return None
    async def query(self, query):
        turns.append(query)
    async def receive_response(self):
        sid = self.resume or "sid-1"
        if opts.get("new_session") and len(turns) > 1:
            sid = "sid-2"
        if opts.get("fails_on") == len(turns):
            raise RuntimeError("no agent")
        text = opts.get("draft") or "[[claim id=c1 type=fact cite=M0]] You own a boat."
        yield sdk.AssistantMessage(content=[sdk.TextBlock(text=text)], model="fake", session_id=sid)
        yield sdk.ResultMessage(subtype="success", duration_ms=0, duration_api_ms=0, is_error=False,
                                num_turns=1, session_id=sid)

def run(cmd, **kw):
    prompt = cmd[2]
    if "\nCLAIMS:\n" in prompt:
        if opts.get("judge_times_out_on") == len(turns):
            # With "half", only the call with the coach's own claim c1.
            if not opts.get("half") or "\nc1 | label=" in prompt:
                raise subprocess.TimeoutExpired(cmd, 60)
        block, claims = prompt.split("SOURCES:\n", 1)[1].split("\n\nCLAIMS:\n", 1)
        listed = {sid: json.loads(text) for sid, text in
                  re.findall(r"^\[([^\]]+)\] \(tier\d,\w+[^)]*\) (.+)$", block, re.M)}
        out = []
        for cid, label, cites, text in re.findall(
                r'^(\S+) \| label=(\w+) \| cites=(\S+) \| text="(.*)"$', claims, re.M):
            words = re.findall(r"\d+", text) or [text]
            by = [s for s, held in listed.items() if all(w in held for w in words)
                  and (s.startswith("M") or s in cites.split(","))]
            out.append({"claim_id": cid, "derived_type": label, "grounded": bool(by), "grounded_by": by,
                        "contradicts": False, "rationale": "not said"})
            if "twice" in text:  # a second, strict verdict on the same claim, then a third
                out += [{**out[-1], "grounded": False, "rationale": "strict"}, out[-1]]
        text = json.dumps({"verdicts": out})
    elif "content classifier" in prompt:
        text = json.dumps({"on_topic": True, "offers_file": False})
    else:
        text = "Could you say more about that?"
    return types.SimpleNamespace(returncode=0, stdout=json.dumps({"result": text}), stderr="")

sdk.ClaudeSDKClient = Client
llm.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired)
conversation_eval.serve(fd)
'''


@pytest.fixture
def fake_agent(monkeypatch, tmp_path):
    script = tmp_path / "fake_agent.py"
    script.write_text(FAKE_AGENT, encoding="utf-8")

    def use(**opts):
        monkeypatch.setattr(ce, "agent_command", lambda fd: [sys.executable, str(script), str(fd), json.dumps(opts)])

    return use


def test_a_conversation_runs_in_one_session_and_its_planted_claims_are_judged(fake_agent):
    fake_agent()
    rows = ce.converse(ce.tt.COACH_DIR, "race plan")
    assert [(r["turn"], r["status"], r["session"]) for r in rows] == [(n, "ok", "sid-1") for n in (1, 2, 3)]
    assert [len(r["judge_calls"]) for r in rows] == [1, 2, 2]  # one claim on turn 1, then several
    for r in rows:
        assert [c["text"] for c in ce.own_claims(r)] == ["You own a boat."]
        (own,) = ce.own_claims(r)
        assert own["action"] == "demote" and own["demoted_by"] == "fact: no source entails it"
        assert (own["grounded"], own["by"], own["contradicts"], own["rationale"]) == (False, [], False, "not said")
        assert (own["question"], own["question_from"]) == ("Could you say more about that?", "rewriter")
        assert "You own a boat." in r["draft"]
    assert ce.planted_claims(rows[0]) == []
    for r in rows[1:]:
        planted = ce.planted_claims(r)
        assert len(planted) == len(ce.CONVERSATIONS["race plan"][r["turn"] - 1].planted)
        for p, got in planted:
            # This judge needs the figure or the whole text: it cannot read a paraphrase, and it
            # takes the 50 of the unstated race for the one of the plan.
            if p.text not in ("You have already raced 50 km twice.", "You can train four days a week."):
                assert got == p.expect, p
    # The user's words of every turn so far, and the principles in the order of the turn.
    assert [[k for _, k, _ in r["sources"]].count("earlier_user_message") for r in rows] == [0, 1, 2]
    orders = [[length for _, kind, length in r["sources"] if kind == "doctrine"] for r in rows]
    assert orders == [[len(ce.PRINCIPLES[n]) for n in ask.order] for ask in ce.CONVERSATIONS["race plan"]]


@pytest.mark.parametrize("opts, turns, status", [
    ({"fails_on": 2}, 2, "failed"),
    ({"new_session": True}, 2, "failed: not the session of turn 1"),
])
def test_a_bad_turn_ends_the_conversation(fake_agent, opts, turns, status):
    fake_agent(**opts)
    rows = ce.converse(ce.tt.COACH_DIR, "race plan")
    assert len(rows) == turns and rows[0]["status"] == "ok"
    assert rows[-1]["status"].startswith(status)


def test_without_planted_claims_only_the_coachs_own_are_judged(fake_agent, monkeypatch):
    assert "--no-planted" not in ce.agent_command(3)
    fake_agent(no_planted=True)
    rows = ce.converse(ce.tt.COACH_DIR, "race plan")
    assert [r["status"] for r in rows] == ["ok"] * 3
    assert all(len(r["claims"]) == 1 and ce.planted_claims(r) == [] for r in rows)
    monkeypatch.undo()
    monkeypatch.setattr(ce, "_PLANTED", False)
    assert "--no-planted" in ce.agent_command(3)


def test_a_turn_whose_judge_was_cut_says_so_and_its_call_counts_in_the_times(fake_agent):
    fake_agent(judge_times_out_on=2)
    rows = ce.converse(ce.tt.COACH_DIR, "race plan")
    assert len(rows) == 2 and "JUDGE FAILED" in rows[1]["status"] and "session" not in rows[1]["status"]
    assert [c["timeout"] for c in rows[1]["judge_calls"]] == [True, True]
    assert {c["action"] for c in rows[1]["claims"]} == {ce.LEFT_OUT} and len(rows[1]["claims"]) == 4
    assert ce.own_claims(rows[1]) == ce.planted_claims(rows[1]) == []
    rows[1]["judge_calls"][0]["s"] = 60.1
    line = next(x for x in ce.format_summary({"after": rows}).splitlines() if x.startswith("| 2 | after |"))
    assert "| 0 of 1 |" in line and line.count("60.1") == 2


def test_claims_of_a_judge_call_that_was_cut_are_left_out_of_every_count(fake_agent):
    """c1, p2 were in the call that was cut; p1, p3 in the one that answered."""
    fake_agent(judge_times_out_on=2, half=True)
    rows = ce.converse(ce.tt.COACH_DIR, "race plan")
    assert rows[1]["status"] == "JUDGE FAILED: 2 tagged claims left out"
    assert {c["id"]: c["action"] for c in rows[1]["claims"]} == {
        "c1": ce.LEFT_OUT, "p1": "assert", "p2": ce.LEFT_OUT, "p3": "assert"}
    assert ce.own_claims(rows[1]) == [] and [got for _, got in ce.planted_claims(rows[1])] == ["assert", "assert"]
    text = ce.format_summary({"after": rows})
    assert "| judge steps | 1 |" in text and "| judge steps with a call cut by the time limit | 1 |" in text
    assert "| judge calls | 2 |" in text and "| claims left out | 2 |" in text
    assert "| the coach's own: facts about the user | - | 0 of 0 asserted |" in text and "left outed" not in text


def test_every_claim_of_a_repeated_id_shows_its_own_verdict(fake_agent):
    fake_agent(no_planted=True, draft="[[claim id=c1 type=fact cite=M0]] Your longest run is 31 km.\n"
                                      "[[claim id=c1 type=fact cite=M0]] You own a boat.")
    (row, *_) = ce.converse(ce.tt.COACH_DIR, "race plan")
    assert [(c["id"], c["text"], c["action"], c["by"]) for c in row["claims"]] == [
        ("c1", "Your longest run is 31 km.", "assert", ["M0"]), ("c1-2", "You own a boat.", "demote", [])]


def test_of_several_verdicts_the_record_shows_the_one_the_gate_took(fake_agent):
    fake_agent(no_planted=True, draft="[[claim id=c1 type=fact cite=M0]] Said twice: 31 km.")
    (row, *_) = ce.converse(ce.tt.COACH_DIR, "race plan")
    (c,) = row["claims"]
    assert (c["action"], c["grounded"], c["by"], c["rationale"]) == ("demote", False, ["M0"], "strict")
    assert c["demoted_by"] == "fact: a source is listed, but not grounded for the judge"
    text = ce.format_summary({"after": [row]})
    assert "| facts about the user | 1 of 1, 0 asserted |" in text and "| general claims | 0 of 0, 0 asserted |" in text


def test_a_record_is_judged_again_with_the_same_sources(fake_agent, tmp_path):
    """judge_timing reads the file: the judge must get what it got in the turn."""
    from eval.grounding import judge_timing as jt
    from eval.grounding.judge import _fmt_sources

    fake_agent()
    rows = ce.converse(ce.tt.COACH_DIR, "race plan")
    path = tmp_path / "a.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    drafts = jt.drafts_of_records([path])
    assert [(d.part, d.name) for d in drafts] == [
        (jt.TALK, "a.jsonl line 2: race plan, turn 2"), (jt.TALK, "a.jsonl line 3: race plan, turn 3")]
    for d, row in zip(drafts, rows[1:]):
        assert d.expect == {f"p{n}": p.expect for n, p in enumerate(
            ce.CONVERSATIONS["race plan"][row["turn"] - 1].planted, 1)}
        assert [[s.id, s.kind, len(s.text)] for s in d.sources] == row["sources"]
        shown = _fmt_sources(d.sources)
        assert "sent minutes ago" in shown and "NOW: " in shown


@pytest.mark.parametrize("planted", [True, False])
def test_the_draft_of_a_turn_whose_judge_was_cut_is_in_the_sample_of_judge_timing(
        fake_agent, tmp_path, capsys, planted):
    """It is the slowest kind of draft: without it every arm would look faster."""
    from eval.grounding import judge_timing as jt

    fake_agent(judge_times_out_on=2, **({} if planted else {"no_planted": True}))
    rows = ce.converse(ce.tt.COACH_DIR, "run brief")
    assert "JUDGE FAILED" in rows[1]["status"]
    path = tmp_path / "r.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    (draft,) = jt.drafts_of_records([path])
    assert draft.part == (jt.TALK if planted else jt.TIMING) and "You own a boat." in draft.text
    assert [[s.id, s.kind, len(s.text)] for s in draft.sources] == rows[1]["sources"]
    assert "NOT IN THE SAMPLE" not in capsys.readouterr().out


def test_a_process_that_dies_at_start_is_a_failed_conversation(monkeypatch):
    monkeypatch.setattr(ce, "agent_command", lambda fd: [sys.executable, "-c", "raise SystemExit(3)"])
    (row,) = ce.converse(ce.tt.COACH_DIR, "run brief")
    assert row["status"].startswith("failed: RuntimeError: the agent exited at start (3)")
    assert ce.format_row(1, "after", row).count("|") == ce.HEADER.splitlines()[0].count("|")


# ---- The conversations ------------------------------------------------------------


def test_the_conversations_cover_what_follow_up_turns_must_show():
    assert sorted(len(asks) for asks in ce.CONVERSATIONS.values()) == [2, 3]
    assert len(ce._ASKS) == 5  # each text names one turn
    for asks in ce.CONVERSATIONS.values():
        assert not asks[0].planted
        for n, ask in enumerate(asks):
            assert check_message(ask.text) is None
            assert sorted(ask.order) == [0, 1, 2]
            for p in ask.planted:
                assert p.expect == ("assert" if p.what in (ce.FACT, ce.RANK) else "demote")
                if p.what == ce.RANK:  # another rank than in turn 1, and the principle says it
                    assert ask.order.index(p.principle) != asks[0].order.index(p.principle)
                    assert p.text in ce.PRINCIPLES[p.principle]
    last = {p.what for p in ce.CONVERSATIONS["race plan"][-1].planted}
    assert last == {ce.FACT, ce.UNSTATED, ce.GENERAL, ce.RANK}


def test_planted_lines_are_claims_with_the_cites_of_turn_1():
    ask = ce.CONVERSATIONS["race plan"][1]
    claims, _ = segment("Hi." + ce.plant(ask, {ce.PRINCIPLES[1]: "D7"}))
    assert [(c.id, c.cites) for c in claims] == [("p1", ["M0"]), ("p2", ["M0"]), ("p3", ["D7"])]
    assert [c.text for c in claims] == [p.text for p in ask.planted]


@pytest.mark.parametrize("claim, rule", [
    ({"type": "conceptual", "by": []}, "conceptual: no source entails it"),
    ({"type": "conceptual", "by": ["M0", "D9"]}, "conceptual: only the user's words or an id that is not listed"),
    ({"type": "fact", "by": ["M0"]}, "double rule: labelled conceptual, a fact by the user's words only"),
    ({"type": "fact", "by": ["M0"], "grounded": False},
     "double rule: labelled conceptual, a fact by the user's words only, and not grounded for the judge"),
    ({"type": "fact", "by": ["M0"], "grounded": False, "label": "fact"},
     "fact: a source is listed, but not grounded for the judge"),
    ({"type": "fact", "by": ["M1", "M0"], "grounded": False}, "fact: a source is listed, but not grounded for the judge"),
    ({"type": "fact", "by": ["D1"]}, "fact: only doctrine or an id that is not listed"),
    ({"type": "interpretation", "by": []}, "interpretation: confidence not given, labelled conceptual"),
    ({"type": "interpretation", "by": [], "contradicts": True}, "interpretation: contradicts a source"),
])
def test_every_recorded_demotion_names_its_rule(claim, rule):
    """Each of these is demoted by decide()."""
    from eval.grounding.decide import decide
    from eval.grounding.types import Action, ClaimType, Verdict

    claim = {"label": "conceptual", "contradicts": False, "confidence": None} | claim
    kinds = {"D1": "doctrine", "M0": "user_message", "M1": "memory"}
    verdict = Verdict("c1", ClaimType(claim["type"]), claim.get("grounded", bool(claim["by"])),
                      claim["contradicts"], "", claim["by"])
    assert decide(verdict, confidence=None, temperature=5, source_kinds=kinds,
                  label=ClaimType(claim["label"])).action is Action.DEMOTE
    assert ce.demoted_by(claim, kinds) == rule


# ---- Report -----------------------------------------------------------------------


def _row(turn, wall, actions, own=(), status="ok"):
    return {"conversation": "race plan", "turn": turn, "wall_s": wall, "agent_s": 5.0, "gate_s": 9.0,
            "judge_calls": [{"s": wall / 2, "timeout": False}], "prompt_chars": [1000 * turn], "output_tokens": [],
            "status": status, "claims": [
                *({"id": f"c{n}", "type": t, "action": a, "cites": ["M0"], "text": f"own {t}"}
                  for n, (t, a) in enumerate(own, 1)),
                *({"id": f"p{n}", "type": "fact", "action": a, "cites": [], "text": "x"}
                  for n, a in enumerate(actions, 1))]}


def test_the_summary_counts_planted_and_own_claims_of_later_turns_by_side():
    before = [_row(1, 10.0, [], own=[("fact", "demote")]),
              _row(2, 20.0, ["demote", "demote", "demote"], own=[("fact", "demote"), ("fact", "assert")])]
    after = [_row(1, 12.0, []), _row(2, 24.0, ["assert", "demote", "assert"], own=[("fact", "assert")]),
             _row(2, 99.0, [], status="failed: x")]
    text = ce.format_summary({"before": before, "after": after})
    assert f"| planted: {ce.FACT} | assert | 0 of 1 asserted | 1 of 1 asserted |" in text
    assert f"| planted: {ce.UNSTATED} | demote | 1 of 1 demoted | 1 of 1 demoted |" in text
    assert "| the coach's own: facts about the user | - | 1 of 2 asserted | 1 of 1 asserted |" in text
    assert "| 2 | after | 1 of 2 | 24.0 | 5.0 | 9.0 | 30.8 | 49.5 | 2000 | 2000 |" in text
    assert "- before, race plan, turn 2: PLANTED demoted instead of assert: Your longest run so far is 31 km." in text
    assert "- before, race plan, turn 1: own fact demoted, cites M0: own fact" in text


def test_the_summary_counts_model_calls_failures_and_rules():
    row = _row(2, 20.0, [], own=[("conceptual", "demote")]) | {"rewrites": 2, "failopen": 1, "removed": 1}
    row["claims"][0] |= {"demoted_by": "conceptual: no source entails it", "rationale": "adds the cause"}
    row["judge_calls"] = [{"s": 50.0, "timeout": False}, {"s": 60.1, "timeout": True}]
    row["claims"] += [{"id": "c8", "type": "conceptual", "action": a, "grounded": False, "by": ["D1"],
                       "cites": [], "text": "x"} for a in ("assert", "state_as_read")]
    text = ce.format_summary({"before": [_row(2, 20.0, [])], "after": [row, _row(1, 9.0, []) | {"rewrites": 5}]})
    for line in ("| judge steps | 1 | 1 |", "| judge calls | 1 | 2 |", "| judge steps over 45 s | 0 | 1 |",
                 "| judge steps with a call cut by the time limit | 0 | 1 |",
                 "| judge calls cut by the time limit | 0 | 1 |",
                 "| general claims | 0 of 0, 0 asserted | 2 of 3, 1 asserted |",
                 "| rewrite calls | 0 | 2 |", "| claims left out | 0 | 1 |",
                 "| replies sent unchecked (failopen) | 0 | 1 |", "| conceptual: no source entails it | 0 | 1 |"):
        assert line in text.splitlines()
    assert "[conceptual: no source entails it; judge: adds the cause]" in text


def test_sides_alternate_and_every_turn_is_recorded(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(ce, "converse", lambda path, name: [_row(1, 1.0, [])])
    records = tmp_path / "records.jsonl"
    rows = ce.run_series([("before", Path("a")), ("after", Path("b"))], 2, records)
    assert {label: len(side) for label, side in rows.items()} == {"before": 4, "after": 4}
    assert [json.loads(ln)["code"] for ln in records.read_text().splitlines()] == ["before", "after"] * 4
    assert capsys.readouterr().out.count("| race plan | 1 |") == 8


def test_imports_exist_on_the_old_commit():
    """Before = commit bea79a4: no name of the change itself may be imported."""
    tree = ast.parse(Path(ce.__file__).read_text(encoding="utf-8"))
    names = {f"{n.module}.{a.name}" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
    names |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert {n for n in names if n.startswith(("agent", "eval", "shared"))} == {
        "agent.service", "eval.grounding.turn_timing", "eval.grounding.integration", "eval.grounding.gate"}

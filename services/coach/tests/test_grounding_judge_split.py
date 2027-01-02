"""The judge step in two calls at the same time: who gets which claim, and that a call that
fails costs its own claims and nothing else. Fake CLI, no network, no model."""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from eval import llm
from eval.grounding import integration as integ
from eval.grounding import judge as gj
from eval.grounding.gate import NOTHING_LEFT, run_gate
from eval.grounding.types import Action, Claim, ClaimType, Source, Verdict
from shared.perf import perf_step

M0 = Source(id="M0", tier=1, kind="user_message", text="I ran 5 km, then 6, then 7.")
D1 = Source(id="D1", tier=2, kind="doctrine", text="Slow is smooth.")
CLAIM_LINE = re.compile(r'^(\S+) \| label=\w+ \| cites=\S+ \| text="', re.M)


def claims(n: int) -> list[Claim]:
    return [Claim(f"c{i}", ClaimType.FACT, f"Fact {i}.", ["M0"]) for i in range(1, n + 1)]


def draft(n: int) -> str:
    return "\n".join(["Hi."] + [f"[[claim id=c{i} type=fact cite=M0]] Fact {i}." for i in range(1, n + 1)])


def verdict(cid: str, **change) -> dict:
    return {"claim_id": cid, "derived_type": "fact", "grounded": True, "grounded_by": ["M0"],
            "contradicts": False, "rationale": "said"} | change


def shown(prompt: str) -> list[str]:
    """The ids of the claims in a judge prompt."""
    return CLAIM_LINE.findall(prompt.rsplit("\nCLAIMS:\n", 1)[1])


@pytest.fixture
def cli(monkeypatch):
    """``cli(answer)``: ``answer(ids)`` is the judge's reply to the call about these claims, or
    an exception to raise. Returns the prompts of the calls."""
    def use(answer=lambda ids: [verdict(c) for c in ids]):
        prompts: list[str] = []

        def run(cmd, **_kw):
            prompts.append(cmd[2])
            out = answer(shown(cmd[2]))
            if isinstance(out, Exception):
                raise out
            if isinstance(out, SimpleNamespace):
                return out
            text = out if isinstance(out, str) else json.dumps({"verdicts": out})
            return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps({"result": text}))

        monkeypatch.setattr(llm.subprocess, "run", run)
        return prompts

    return use


CUT = subprocess.TimeoutExpired(["claude", "-p", "Fact 2. is private"], 60)
EXIT = SimpleNamespace(returncode=1, stdout="", stderr="boom")


def second_half(failure):
    """The call with c2 fails."""
    return lambda ids: failure if "c2" in ids else [verdict(c) for c in ids]


def gated(monkeypatch, text: str) -> tuple[str, str, list[str]]:
    """(the message, the gate_judge perf line, every other perf line) of a turn."""
    monkeypatch.setenv("COACH_GROUNDING_GATE", "1")
    monkeypatch.setattr(integ, "demote_to_question",
                        lambda c, s: pytest.fail("no rewrite for a claim that was not judged"))
    lines: list[str] = []
    handler = logging.Handler()
    handler.emit = lambda r: lines.append(r.getMessage())  # type: ignore[method-assign]
    log = logging.getLogger("coach.perf")
    log.addHandler(handler)
    try:
        with perf_step("gate_judge"):
            out = integ.maybe_gate(text, sources=[M0], user_id="u", thread_id="t", persist=False)
    finally:
        log.removeHandler(handler)
    (line,) = [x for x in lines if "step=gate_judge" in x]
    return out, line, [x for x in lines if x != line]


# ---- Who gets what ------------------------------------------------------------------


def test_the_claims_are_dealt_out_in_turn_and_each_call_gets_everything_else(cli):
    prompts = cli()
    got = gj.judge_claims(claims(5), [M0, D1])
    assert sorted(map(shown, prompts)) == [["c1", "c3", "c5"], ["c2", "c4"]]
    assert sorted(v.claim_id for v in got) == ["c1", "c2", "c3", "c4", "c5"] and got.failures == []
    # Apart from the claims both are the prompt of the one call.
    cli_one = cli()
    gj.judge_claims(claims(5), [M0, D1], max_calls=1)
    def without_claims(prompt):
        return "\n".join(x for x in prompt.splitlines() if not CLAIM_LINE.match(x))
    assert len(cli_one) == 1 and {without_claims(p) for p in prompts} == {without_claims(cli_one[0])}


def test_one_claim_is_one_call_with_the_prompt_of_before(cli):
    prompts = cli()
    assert [v.claim_id for v in gj.judge_claims(claims(1), [M0])] == ["c1"]
    gj.judge_claims(claims(1), [M0], max_calls=1)
    assert len(prompts) == 2 and prompts[0] == prompts[1]


def test_no_claim_is_no_call(cli):
    prompts = cli()
    assert gj.judge_claims([], [M0]) == [] and prompts == []


def test_the_two_calls_run_side_by_side(cli):
    """Each waits for the other one to be running too: one after the other, both would fail."""
    both = threading.Barrier(2, timeout=10)

    def answer(ids):
        both.wait()
        return [verdict(c) for c in ids]

    cli(answer)
    assert len(gj.judge_claims(claims(4), [M0])) == 4


@pytest.mark.integration
def test_a_cut_step_takes_one_time_limit_and_leaves_no_process_and_no_thread(monkeypatch, tmp_path):
    """The real subprocess call, with a stand-in for the CLI that never answers."""
    fake = tmp_path / "claude"
    fake.write_text(f"#!/bin/sh\necho $$ > {tmp_path}/$$.pid\nexec sleep 60\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("COACH_LLM_TIMEOUT_S", "2")
    started = time.monotonic()
    with pytest.raises(gj.AllCallsFailed) as e:
        gj.judge_claims(claims(4), [M0])
    assert time.monotonic() - started < 3.5  # one after the other: 4 s
    assert [integ._judge_error(x) for x in e.value.errors] == ["timeout", "timeout"]
    pids = [int(p.stem) for p in tmp_path.glob("*.pid")]
    assert len(pids) == 2
    for pid in pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    assert not [t for t in threading.enumerate() if t.name.startswith("judge")]


# ---- What a reply counts for ----------------------------------------------------------


def test_a_verdict_and_a_question_for_a_claim_of_the_other_call_count_for_nothing(cli):
    def answer(ids):
        if "c2" in ids:  # it says nothing of its own c2, and speaks about c1 and c3
            return json.dumps({"verdicts": [verdict("c1"), verdict("c3", derived_type="no such type")]}) + (
                "\nQUESTIONS:\nc3: Was it the other call?")
        return [verdict("c1", grounded=False, grounded_by=[]), verdict("c3", grounded=False, grounded_by=[])]

    cli(answer)
    got = gj.judge_claims(claims(3), [M0])
    assert [(v.claim_id, v.grounded, v.question) for v in got] == [("c1", False, None), ("c3", False, None)]
    assert got.failures == []


def test_a_claim_its_own_call_skipped_is_not_asserted_on_the_word_of_the_other(cli):
    cli(lambda ids: [verdict("c1")] if "c2" in ids else [])
    rewritten = []
    result = run_gate(draft(2), [M0], temperature=5,
                      rewrite_fn=lambda c, s: rewritten.append(c.id) or f"Is {c.id} so?")
    assert result.message == "Is c1 so?\nIs c2 so?\nHi." and rewritten == ["c1", "c2"]


@pytest.mark.parametrize("said, grounded", [
    (True, True), (False, False), (None, False), ("false", False), ("true", False), (1, False), ("yes", False)])
def test_grounded_is_only_the_json_value_true(cli, said, grounded):
    cli(lambda ids: [verdict("c1", grounded=said)])
    (v,) = gj.judge_claims(claims(1), [M0])
    assert v.grounded is grounded
    action = run_gate(draft(1), [M0], temperature=5, rewrite_fn=lambda c, s: "Did you?").decisions[0].action
    assert action is (Action.ASSERT if grounded else Action.DEMOTE)


@pytest.mark.parametrize("said, contradicts", [
    (False, False), (True, True), ("false", True), ("true", True), (None, True), (0, True)])
def test_contradicts_is_false_only_for_the_json_value_false(cli, said, contradicts):
    cli(lambda ids: [verdict("c1", derived_type="interpretation", contradicts=said)])
    (v,) = gj.judge_claims(claims(1), [M0])
    assert v.contradicts is contradicts


def test_a_missing_field_is_not_grounded_and_contradicts_nothing(cli):
    cli(lambda ids: [{"claim_id": "c1", "derived_type": "interpretation"}])
    (v,) = gj.judge_claims(claims(1), [M0])
    assert (v.grounded, v.contradicts) == (False, False)


# ---- The reply the user gets --------------------------------------------------------


def test_with_both_calls_good_the_reply_keeps_its_order(monkeypatch, cli):
    prompts = cli()
    out, line, others = gated(monkeypatch, draft(5))
    assert out == "Fact 1.\nFact 2.\nFact 3.\nFact 4.\nFact 5.\nHi."
    assert len(prompts) == 2 and len([x for x in others if "step=llm_subprocess" in x and "kind=judge" in x]) == 2
    assert line.endswith(" claims=5 demoted=0 rewrites=0 removed=0 failopen=0") and " judge_" not in line


@pytest.mark.parametrize("failure, why", [
    (CUT, "timeout"), (EXIT, "cli_exit"), (FileNotFoundError("claude"), "cli_start"), ("I cannot do that.", "bad_verdicts"),
    ([{"claim_id": "c2"}], "bad_verdicts")])
def test_a_call_that_fails_costs_its_own_claims_only(monkeypatch, cli, caplog, failure, why):
    cli(second_half(failure))
    out, line, others = gated(monkeypatch, draft(5))
    assert out == "Fact 1.\nFact 3.\nFact 5.\nHi."
    assert f" judge_{why}=1 " in line and line.count(" judge_") == 1
    assert line.endswith(" claims=5 demoted=0 rewrites=0 removed=2 failopen=0")
    calls = [x for x in others if "step=llm_subprocess" in x]
    assert len(calls) == 2 and sum("error=" in x for x in calls) == (why in ("timeout", "cli_start"))
    assert f"one of two judge calls failed ({why}); 2 of 5 tagged claims left out" in caplog.text
    assert "private" not in caplog.text


def test_the_first_call_can_be_the_one_that_fails(monkeypatch, cli):
    cli(lambda ids: CUT if "c1" in ids else [verdict(c) for c in ids])
    out, line, _ = gated(monkeypatch, draft(4))
    assert out == "Fact 2.\nFact 4.\nHi." and " judge_timeout=1 " in line


@pytest.mark.parametrize("second, labels", [(CUT, ["timeout"]), (EXIT, ["timeout", "cli_exit"])])
def test_when_both_calls_fail_every_tagged_claim_is_left_out(monkeypatch, cli, second, labels):
    cli(lambda ids: CUT if "c1" in ids else second)
    out, line, _ = gated(monkeypatch, draft(3))
    assert out == "Hi."
    assert re.findall(r" judge_(\w+)=1", line) == labels
    assert line.endswith(" claims=3 demoted=0 rewrites=0 removed=3 failopen=0")
    out, _, _ = gated(monkeypatch, draft(3).removeprefix("Hi.\n"))
    assert out == NOTHING_LEFT


def test_a_rejected_claim_next_to_a_failed_call_still_gets_its_question(monkeypatch, cli):
    """And no decision is made up for a claim nobody judged."""
    def answer(ids):
        return CUT if "c2" in ids else json.dumps(
            {"verdicts": [verdict("c1", grounded=False, grounded_by=[]), verdict("c3")]}) + "\nQUESTIONS:\nc1: How far was it?"

    cli(answer)
    out, line, _ = gated(monkeypatch, draft(4))
    assert out == "How far was it?\nFact 3.\nHi."
    assert line.endswith(" claims=4 demoted=1 rewrites=0 removed=2 failopen=0")
    result = run_gate(draft(4), [M0], temperature=5)
    assert [(d.claim_id, d.action) for d in result.decisions] == [("c1", Action.DEMOTE), ("c3", Action.ASSERT)]


def test_two_claims_with_one_id_do_not_share_the_call_that_answered(monkeypatch, cli):
    """The gate renames the second c1 to c1-2 first, so the failure of its call is its own."""
    cli(lambda ids: CUT if "c1-2" in ids else [verdict(c) for c in ids])
    out, line, _ = gated(monkeypatch, "[[claim id=c1 type=fact cite=M0]] Fact 1.\n[[claim id=c1 type=fact cite=M0]] Fact 2.")
    assert out == "Fact 1." and " removed=1 " in line


def test_a_judge_that_returns_a_plain_list_still_works():
    result = run_gate(draft(1), [M0], temperature=5,
                      judge_fn=lambda c, s: [Verdict("c1", ClaimType.FACT, True, False, "", ["M0"])])
    assert result.message == "Fact 1.\nHi."

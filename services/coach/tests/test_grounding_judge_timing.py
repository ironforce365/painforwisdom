"""eval/grounding/judge_timing.py: who is judged, by which arm, and how a cut call counts.
The subprocess of ``call_llm`` is a fake: no CLI, no model."""
from __future__ import annotations

import itertools
import json
import logging
import re
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from eval import llm
from eval.grounding import conversation_eval as ce
from eval.grounding import judge_timing as jt
from eval.grounding.judge import Verdicts
from eval.grounding.types import ClaimType, Verdict

CLAIM = re.compile(r'^(\S+) \| label=(\w+) \| cites=\S+ \| text="(.*)"$', re.M)
SOURCES = [{"id": "M0", "tier": 1, "kind": "user_message", "text": "I ran 5 km.",
            "sent_at": "2027-01-07T18:30:00+00:00", "received_at": None, "answered_at": "2027-01-07T18:31:00+00:00"}]


def record(conversation="run brief", turn=2, planted=False, draft=None, **change) -> dict:
    draft = draft or "\n".join(f"[[claim id=c{n} type=fact cite=M0]] You ran {n} km." for n in (1, 2, 3))
    if planted:
        draft += ce.plant(ce.CONVERSATIONS[conversation][turn - 1], {})
    return {"conversation": conversation, "turn": turn, "draft": draft, "judge_input": SOURCES} | change


@pytest.fixture
def records(tmp_path):
    def write(*rows, name="r.jsonl"):
        path = tmp_path / name
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        return path

    return write


@pytest.fixture
def cli(monkeypatch):
    """A CLI that grounds every claim in M0, or what ``answer(ids, cmd)`` gives for the call."""
    def use(answer=lambda ids, cmd: None):
        calls: list[list[str]] = []
        lock = threading.Lock()

        def run(cmd, **kw):
            with lock:
                calls.append(cmd)
            asked = CLAIM.findall(cmd[2].rsplit("\nCLAIMS:\n", 1)[1])
            out = answer([cid for cid, *_ in asked], cmd)
            if isinstance(out, Exception):
                raise out
            if isinstance(out, SimpleNamespace):
                return out
            verdicts = [{"claim_id": cid, "derived_type": "fact", "grounded": True, "grounded_by": ["M0"],
                         "contradicts": False, "rationale": ""} | ((out or {}).get(cid) or {}) for cid, *_ in asked]
            return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps({
                "result": json.dumps({"verdicts": verdicts}),
                "usage": {"input_tokens": 3, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 500,
                          "output_tokens": 900}}))

        monkeypatch.setattr(llm, "subprocess", SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired))
        return calls

    return use


@pytest.fixture(autouse=True)
def _log_levels():
    """``_main`` makes two loggers quiet, for its own process only."""
    loggers = [logging.getLogger(name) for name in ("coach.perf", "eval.grounding")]
    levels = [log.level for log in loggers]
    yield
    for log, level in zip(loggers, levels):
        log.setLevel(level)


@pytest.fixture
def good_judge(monkeypatch):
    """A judge that gives every claim what its case expects. ``fails_once``: the first step on
    the draft with that name fails, in each arm."""
    def use(fails_once=None):
        real_step, now, failed = jt.judge_step, {}, set()

        def step(draft, arm, temperature):
            now.update(draft=draft, arm=arm)
            return real_step(draft, arm, temperature)

        def judge(claims, sources, max_calls):
            draft, arm = now["draft"], now["arm"]
            if fails_once and draft.name.startswith(fails_once) and arm not in failed:
                failed.add(arm)
                raise llm.LLMError("claude CLI exited 1")
            return Verdicts(
                Verdict(c.id, ClaimType.INTERPRETATION if want == "state_as_read" else ClaimType.FACT,
                        want == "assert", False, "", [s.id for s in sources])
                for c in claims for want in [draft.expect.get(c.id, "assert")])

        monkeypatch.setattr(jt, "judge_step", step)
        monkeypatch.setattr(jt, "judge_claims", judge)

    return use


def GOOD_RUN(records) -> list:
    return ["--records", records(record(), record(planted=True)), "--cases", "message_cases.json",
            "conversation_cases.json", "--steps", 30, "--workers", 1]


def main(monkeypatch, *argv) -> int:
    monkeypatch.setattr(sys, "argv", ["judge_timing", *map(str, argv)])
    for name in ("COACH_LLM_EFFORT", "COACH_LLM_TIMEOUT_S"):
        monkeypatch.delenv(name, raising=False)
    return jt._main()


def cells(out: str, title: str) -> list[str]:
    (line,) = [x for x in out.splitlines() if x.startswith(f"| {title} |")]
    return [c.strip() for c in line.strip("|").split("|")[1:]]


# ---- What is judged -----------------------------------------------------------------


def test_the_records_give_the_follow_up_to_time_and_the_planted_turns_to_check(records, capsys):
    path = records(
        record(turn=1), record(), record("race plan"), record(planted=True), record("race plan", 3, planted=True),
        record(draft="No claim here."), record(draft=None) | {"draft": None})
    drafts = jt.drafts_of_records([path])
    assert [(d.part, d.name.split(": ")[1]) for d in drafts] == [
        (jt.TIMING, "run brief, turn 2"), (jt.TALK, "run brief, turn 2"), (jt.TALK, "race plan, turn 3")]
    assert "NOT IN THE SAMPLE: 1 recorded turns have no draft" in capsys.readouterr().out
    assert drafts[0].expect == {} and drafts[1].expect == {"p1": "assert", "p2": "assert", "p3": "demote", "p4": "assert"}
    assert drafts[0].sources[0].answered_at.isoformat() == "2027-01-07T18:31:00+00:00"
    assert drafts[0].sources[0].received_at is None


def test_a_record_without_the_judge_input_is_refused(records):
    old = record()
    del old["judge_input"]
    with pytest.raises(SystemExit, match="no judge_input"):
        jt.drafts_of_records([records(old)])


def test_every_arm_judges_the_same_drafts_and_the_steps_are_exact(records):
    drafts = jt.drafts_of_records([records(*[record()] * 5, *[record(planted=True)] * 2)])
    rounds = jt.plan(drafts, 60, 3)
    assert [len(r) for r in rounds] == [24, 24, 12, 2, 2, 2]
    timed = [d.name for r in rounds[:3] for d in r]
    assert len(set(timed)) == 5 and {timed.count(n) for n in timed} == {12}
    assert {d.part for r in rounds[3:] for d in r} == {jt.TALK}


def test_the_dry_run_counts_the_calls_and_makes_none(monkeypatch, capsys, records, cli):
    calls = cli()
    path = records(record(), record(planted=True))
    one = records(record(draft="[[claim id=c1 type=fact cite=M0]] You ran 5 km."), name="one.jsonl")
    assert main(monkeypatch, "--records", path, one, "--steps", 10, "--repeat", 3, "--dry-run") == 0
    out = capsys.readouterr().out
    # 5 steps with 3 claims, 5 with one; the planted turn 3 times.
    assert f"split: 21 judge calls ({jt.TIMING} 15, {jt.FIXED} 0, {jt.TALK} 6)" in out
    assert f"current: 13 judge calls ({jt.TIMING} 10, {jt.FIXED} 0, {jt.TALK} 3)" in out
    assert calls == []


# ---- The arms --------------------------------------------------------------------------


def test_the_arms_differ_in_calls_and_effort_and_take_turns(records, cli):
    calls = cli()
    drafts = jt.drafts_of_records([records(record())])
    rows, why = jt.run([drafts] * 3, list(jt.ARMS), workers=1, temperature=5)
    assert why == "" and [r["arm"] for r in rows] == [
        "current", "split", "low", "split", "low", "current", "low", "current", "split"]
    assert [len(r["calls"]) for r in rows[:3]] == [1, 2, 1]
    assert len(calls) == 12 and sum(c[-2:] == ["--effort", "low"] for c in calls) == 3
    assert llm.subprocess.run.__qualname__.startswith("cli")  # the real one is put back


def test_steps_at_a_time_are_steps_and_not_calls(records, cli):
    """Two split steps at once are four calls at once: one less, and the barrier breaks."""
    four = threading.Barrier(4, timeout=10)
    cli(lambda ids, cmd: four.wait() and None)
    rows, _ = jt.run([jt.drafts_of_records([records(record(), record())])], ["split"], workers=2, temperature=5)
    assert [r["errors"] for r in rows] == [[], []]


def test_a_cut_half_is_a_timeout_of_the_step_and_its_claims_have_no_outcome(monkeypatch, capsys, records, cli, tmp_path):
    """c2 is alone in the second call of (a); the single call of the others is good."""
    cli(lambda ids, cmd: subprocess.TimeoutExpired(cmd, 60) if ids == ["c2"] else None)
    saved = tmp_path / "steps.jsonl"
    assert main(monkeypatch, "--records", records(record()), "--steps", 4, "--workers", 2, "--out", saved) == 1
    out = capsys.readouterr().out
    assert cells(out, "judge steps measured") == ["4", "4", "4"]
    assert cells(out, "steps not measured: a call failed otherwise") == ["0", "0", "0"]
    assert cells(out, "steps with a cut call (timeout)") == ["0", "4", "0"]
    assert cells(out, "calls, of them cut") == ["4, 0", "8, 4", "4, 0"]
    assert cells(out, "output tokens per step") == ["900", "-", "900"]
    assert cells(out, "input tokens per step") == ["1503", "-", "1503"]
    assert cells(out, "all parts: calls that failed otherwise") == ["0", "0", "0"]
    # c1 and c3: 2 claims x 4 x 4 runs. With itself: 3 claims x 4 x 3 other runs.
    assert cells(out, f"agreement with current: {jt.TIMING}") == [
        "100.0% of 36 pairs", "100.0% of 32 pairs", "100.0% of 48 pairs"]
    assert "- (a) two calls at once: no timeout in 4 steps: FAIL" in out
    assert "- current: one call: no timeout in 4 steps: PASS" in out
    rows = [json.loads(x) for x in saved.read_text().splitlines()]
    assert {tuple(r["outcomes"]) for r in rows if r["arm"] == "split"} == {("c1", "c3")}
    # A cut is a FAIL. What was not run is no PASS: no case file here.
    assert "- (a) two calls at once: 0 wrong assertions: INCOMPLETE" in out
    # The table can be printed again from the file.
    assert main(monkeypatch, "--report", saved, "--steps", 4) == 1
    assert capsys.readouterr().out.strip() == out[out.index("| | "):].strip()


def test_the_step_of_two_calls_is_as_long_as_the_slower_one(records, cli):
    cli(lambda ids, cmd: threading.Event().wait(0.4 if ids == ["c2"] else 0.01) and None)
    (row,), _ = jt.run([jt.drafts_of_records([records(record())])], ["split"], workers=1, temperature=5)
    assert 0.4 <= row["s"] < 0.8 and sorted(c["s"] for c in row["calls"])[0] < 0.3


def test_wrong_outcomes_are_named_with_their_case_and_arm(monkeypatch, capsys, records, cli):
    """The one call is right about p1 and p3; (a) is wrong about both. p4 is demoted by every arm:
    this judge calls a general claim a fact of the user."""
    def answer(ids, cmd):
        return {"p1": {"grounded": False, "grounded_by": ["M0"]}} if "c1" not in ids else {
            "p3": {"grounded": False, "grounded_by": []}}

    draft = "[[claim id=c1 type=fact cite=M0]] You ran 5 km."
    cli(answer)
    assert main(monkeypatch, "--records", records(record(planted=True, draft=draft)), "--arms", "current", "split") == 1
    out = capsys.readouterr().out
    # (a): c1, p2, p4 in one call, p1, p3 in the other, which grounds p3 and not p1.
    assert cells(out, f"wrong assertions: {jt.TALK}") == ["0", "2"]
    assert cells(out, f"wrong demotions: {jt.TALK}") == ["2", "4"]
    assert cells(out, "facts with grounded=false and a source") == ["0 of 10, 0 asserted", "2 of 10, 0 asserted"]
    assert "- asserted wrongly: r.jsonl line 1: run brief, turn 2, claim p3: current 0, split 2" in out
    assert "- demoted wrongly: r.jsonl line 1: run brief, turn 2, claim p1: current 0, split 2" in out
    assert "- (a) two calls at once: 0 wrong assertions: FAIL" in out


OTHER_FAILURES = {
    "overloaded": lambda: SimpleNamespace(returncode=1, stderr="", stdout='{"is_error": true, "api_error_status": 529}'),
    "bad verdicts": lambda: SimpleNamespace(returncode=0, stderr="", stdout='{"result": "I cannot say."}'),
}


@pytest.mark.parametrize("failure", OTHER_FAILURES)
@pytest.mark.parametrize("half", [True, False])
def test_calls_that_fail_early_are_no_fast_steps_and_give_no_pass(
        monkeypatch, capsys, records, cli, tmp_path, failure, half):
    """Most steps of (a) fail at once and one per block works, so nothing stops the run."""
    seen = itertools.count()

    def answer(ids, cmd):
        if len(ids) == 3 or half and ids == ["c2"]:
            return None  # the one call of the other arms, and the good half
        step = next(seen) // (1 if half else 2)
        return None if step % 4 == 0 else OTHER_FAILURES[failure]()

    cli(answer)
    monkeypatch.setattr(jt, "BLOCK", 4)
    saved = tmp_path / "steps.jsonl"
    code = main(monkeypatch, "--records", records(record()), "--steps", 8, "--workers", 1, "--out", saved)
    out = capsys.readouterr().out
    assert code == 2 and "STOPPED" not in out
    assert cells(out, "judge steps measured") == ["8", "2", "8"]
    assert cells(out, "steps not measured: a call failed otherwise") == ["0", "6", "0"]
    assert cells(out, "calls, of them cut") == ["8, 0", "4, 0", "8, 0"]
    for what in ("no timeout in 8 steps", "95th percentile under 45 s", "0 wrong assertions"):
        assert f"- (a) two calls at once: {what}: INCOMPLETE" in out
    assert "- current: one call: no timeout in 8 steps: PASS" in out

    # A second run fills the gap, and both files together give the mark.
    cli()
    more = tmp_path / "more.jsonl"
    main(monkeypatch, "--records", records(record()), "--steps", 6, "--out", more)
    capsys.readouterr()
    main(monkeypatch, "--report", saved, more, "--steps", 8)
    out = capsys.readouterr().out
    assert cells(out, "judge steps measured") == ["14", "8", "14"]
    assert "- (a) two calls at once: no timeout in 8 steps: PASS" in out


def test_a_fast_failure_does_not_lower_the_95th_percentile_and_a_cut_is_always_counted():
    def step(s, errors=0, cut=False):
        calls = [{"s": s, "timeout": cut}, {"s": 1.0, "timeout": False}]
        return {"arm": "split", "part": jt.TIMING, "draft": "d", "calls": calls, "errors": ["x"] * errors,
                "outcomes": {}, "expect": {}, "verdicts": [], "s": s}

    rows = [step(50.0)] * 2 + [step(1.0, errors=2)] * 98
    text, worst = jt.format_report(rows, ["split"], steps=100, repeat=1)
    assert cells(text, "95th percentile of the step") == ["50.0 s"] and worst == jt.FAIL
    # One call cut, the other failed: the user waited for the limit.
    text, worst = jt.format_report([step(60.0, errors=2, cut=True)], ["split"], steps=1, repeat=1)
    assert cells(text, "steps with a cut call (timeout)") == ["1"] and cells(text, "judge steps measured") == ["1"]
    assert "no timeout in 1 steps: FAIL" in text and worst == jt.FAIL


@pytest.mark.parametrize("lost", ["k28_", "01_"])
def test_a_case_nobody_judged_is_not_a_right_one(monkeypatch, capsys, records, good_judge, lost):
    """Its call fails in one of the two repeats: no wrong assertion, and no PASS either."""
    good_judge(fails_once=lost)
    code = main(monkeypatch, *GOOD_RUN(records))
    out = capsys.readouterr().out
    late = jt.INCOMPLETE if lost == "k28_" else jt.PASS
    assert code == 2 and "- (a) two calls at once: 0 wrong assertions: INCOMPLETE" in out
    assert f"- (a) two calls at once: k27 to k31 without a false accept or a false demotion: {late}" in out
    assert "- (a) two calls at once: no timeout in 30 steps: PASS" in out


def test_all_marks_pass_on_a_good_run_with_the_case_files(monkeypatch, capsys, records, good_judge):
    """The whole command of the host run."""
    good_judge()
    code = main(monkeypatch, *GOOD_RUN(records))
    out = capsys.readouterr().out
    marks = [x for x in out.splitlines() if x.startswith("- (a) two calls at once: ")]
    assert len(marks) == 4 and cells(out, f"wrong assertions: {jt.FIXED}") == ["0"] * 3
    print(out)
    assert code == 0 and all(x.endswith("PASS") for x in marks)


# ---- Runs that must not count ---------------------------------------------------------


@pytest.mark.parametrize("reply", [
    {"stdout": '{"is_error": true, "api_error_status": 429}'},
    {"stdout": '{"is_error": true, "result": "You\'ve hit your session limit"}'},
    {"stdout": "", "stderr": "Claude AI usage limit reached"}])
def test_the_usage_limit_stops_the_run_and_its_round_counts_for_no_arm(monkeypatch, capsys, records, cli, reply):
    seen = []

    def answer(ids, cmd):
        seen.append(ids)
        if len(seen) == 15:  # in the second round, after one arm of it is done
            return SimpleNamespace(**{"returncode": 1, "stderr": "", "stdout": ""} | reply)

    calls = cli(answer)
    monkeypatch.setattr(jt, "BLOCK", 3)
    assert main(monkeypatch, "--records", records(record()), "--steps", 30, "--workers", 1) == 2
    out = capsys.readouterr().out
    assert "STOPPED: the usage limit was reached in round 2 of 10; that round is dropped" in out
    assert cells(out, "judge steps measured") == ["3", "3", "3"] and len(calls) < 20


def test_an_answer_that_only_talks_of_a_limit_does_not_stop_the_run(records, cli):
    cli(lambda ids, cmd: {"c1": {"rationale": "the usage limit of 429 km"}})
    rows, why = jt.run([jt.drafts_of_records([records(record())])], ["current"], workers=1, temperature=5)
    assert why == "" and len(rows) == 1


def test_a_cli_that_never_starts_stops_the_run_at_once(monkeypatch, capsys, records, cli):
    calls = cli(lambda ids, cmd: FileNotFoundError("claude"))
    monkeypatch.setattr(jt, "BLOCK", 3)
    assert main(monkeypatch, "--records", records(record()), "--steps", 30, "--workers", 1) == 2
    assert "STOPPED: no call of a whole block worked (LLMError: claude CLI call failed: claude)" in capsys.readouterr().out
    assert len(calls) == 3


def test_a_setting_of_the_host_that_changes_the_measurement_is_refused(monkeypatch, records, capsys):
    monkeypatch.setattr(sys, "argv", ["judge_timing", "--records", str(records(record()))])
    monkeypatch.setenv("COACH_LLM_EFFORT", "low")
    with pytest.raises(SystemExit):
        jt._main()
    assert "unset COACH_LLM_EFFORT" in capsys.readouterr().err


def test_a_second_run_does_not_write_into_the_file_of_the_first(monkeypatch, records, capsys, tmp_path):
    (tmp_path / "steps.jsonl").write_text("{}\n")
    with pytest.raises(SystemExit):
        main(monkeypatch, "--records", records(record()), "--out", tmp_path / "steps.jsonl")
    assert "would mix two runs" in capsys.readouterr().err


def test_the_95th_percentile_is_a_measured_time():
    assert jt.percentile_95([float(n) for n in range(1, 241)]) == 228.0
    assert jt.percentile_95([7.0]) == 7.0

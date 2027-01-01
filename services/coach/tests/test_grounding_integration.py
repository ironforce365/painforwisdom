import subprocess

import pytest

import eval.grounding.integration as integ
from eval.grounding.gate import NOTHING_LEFT, NOTHING_LEFT_ES
from eval.grounding.types import ClaimType, Verdict


def test_flag_off_returns_reply_unchanged(monkeypatch):
    monkeypatch.delenv("COACH_GROUNDING_GATE", raising=False)
    reply = "[[claim id=c1 type=fact]] You were punishing yourself."
    out = integ.maybe_gate(reply, sources=[], user_id="u", thread_id="t")
    assert out == reply  # untouched when OFF


def test_flag_on_gates(monkeypatch, tmp_path):
    monkeypatch.setenv("COACH_GROUNDING_GATE", "1")
    monkeypatch.setenv("COACH_GROUNDING_CORPUS_DIR", str(tmp_path / "corpus"))
    monkeypatch.setattr(
        integ, "judge_claims",
        lambda claims, srcs: [Verdict("c1", ClaimType.FACT, grounded=False, contradicts=False, rationale="")],
    )
    monkeypatch.setattr(integ, "demote_to_question", lambda c, s: "Were you punishing yourself?")
    out = integ.maybe_gate(
        "[[claim id=c1 type=fact]] You were punishing yourself.",
        sources=[], user_id="u", thread_id="t",
    )
    assert out == "Were you punishing yourself?"


def test_a_bug_in_the_gate_costs_the_reply_its_tagged_claims(monkeypatch):
    """It neither raises into the live turn nor sends a claim unchecked, and no tag leaks."""
    monkeypatch.setenv("COACH_GROUNDING_GATE", "1")

    def boom(*_a, **_kw):
        raise RuntimeError("a bug in the gate")

    monkeypatch.setattr(integ, "run_gate", boom)
    reply = (
        "[[claim id=c1 type=fact cite=S1]] You missed Thursday.\n"
        "[[claim id=c2 type=interpretation conf=7]] This reads like avoidance.\n"
        "What do you think?"
    )
    assert integ.maybe_gate(reply, sources=[], user_id="u", thread_id="t") == "What do you think?"


def _fake_chat_factory(reply: str):
    async def fake_chat(user_id, text):
        return (reply, ["some-slug"])

    return fake_chat


def test_turn_endpoint_unchanged_when_flag_off(monkeypatch, tmp_path):
    """The critical safety property: flag OFF => /turn behaves exactly as before."""
    import pytest

    pytest.importorskip("claude_agent_sdk")  # service import needs the SDK + fastapi
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    import agent.service as svc

    monkeypatch.setenv("COACH_INBOX_ROOT", str(tmp_path))
    monkeypatch.delenv("COACH_GROUNDING_GATE", raising=False)
    monkeypatch.setenv("COACH_DEBUG", "0")  # canary footer off: assert the bare reply
    reply = "[[claim id=c1 type=fact]] You were punishing yourself."
    monkeypatch.setattr(svc, "_chat_with_agent", _fake_chat_factory(reply))
    r = TestClient(svc.app).post("/turn", json={"user_id": "1", "text": "hi"})
    assert r.status_code == 200
    assert r.json()["reply"] == reply  # untouched


def test_turn_endpoint_gates_when_flag_on(monkeypatch, tmp_path):
    import pytest

    pytest.importorskip("claude_agent_sdk")
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    import agent.service as svc
    import eval.grounding.integration as integ
    from eval.grounding.types import ClaimType, Verdict

    monkeypatch.setenv("COACH_INBOX_ROOT", str(tmp_path))
    monkeypatch.setenv("COACH_GROUNDING_GATE", "1")
    monkeypatch.setenv("COACH_DEBUG", "0")  # canary footer off: assert the bare gated reply
    monkeypatch.setenv("COACH_GROUNDING_CORPUS_DIR", str(tmp_path / "corpus"))
    monkeypatch.setattr(
        svc, "_chat_with_agent",
        _fake_chat_factory("[[claim id=c1 type=fact]] You were punishing yourself."),
    )
    monkeypatch.setattr(
        integ, "judge_claims",
        lambda c, s: [Verdict("c1", ClaimType.FACT, grounded=False, contradicts=False, rationale="")],
    )
    monkeypatch.setattr(integ, "demote_to_question", lambda c, s: "Were you punishing yourself?")
    r = TestClient(svc.app).post("/turn", json={"user_id": "1", "text": "hi"})
    assert r.status_code == 200
    assert r.json()["reply"] == "Were you punishing yourself?"


def test_malformed_judge_question_costs_no_claim(monkeypatch, tmp_path):
    """End to end through maybe_gate with the real judge parser: a question with
    unescaped quotes and braces must not cost the verdicts (no ungated reply),
    and an unusable question falls back to one rewrite for that claim only."""
    import json

    import eval.grounding.judge as gj

    monkeypatch.setenv("COACH_GROUNDING_GATE", "1")
    monkeypatch.setenv("COACH_GROUNDING_CORPUS_DIR", str(tmp_path / "corpus"))
    reply = json.dumps({"verdicts": [
        {"claim_id": "c1", "derived_type": "fact", "grounded": False, "grounded_by": [],
         "contradicts": False, "rationale": "no memory"},
        {"claim_id": "c2", "derived_type": "fact", "grounded": False, "grounded_by": [],
         "contradicts": False, "rationale": "no memory"},
    ]}) + '\nQUESTIONS:\nc1: Was "lap 3" {really} your fastest?\nc2: You ran "fast\n'
    monkeypatch.setattr(gj, "call_llm", lambda **kw: reply)
    rewrites = []
    monkeypatch.setattr(integ, "demote_to_question",
                        lambda c, s: rewrites.append(c.id) or "Did lap 4 feel faster?")
    out = integ.maybe_gate(
        "[[claim id=c1 type=fact cite=M1]] Lap 3 was your fastest.\n"
        "[[claim id=c2 type=fact cite=M1]] Lap 4 was faster.",
        sources=[], user_id="u", thread_id="t", persist=False,
    )
    assert out == 'Was "lap 3" {really} your fastest?\nDid lap 4 feel faster?'
    assert rewrites == ["c2"]


def _gate_judge_line(monkeypatch, judge, draft="[[claim id=c1 type=fact]] You ran fast.", persist=False):
    import logging

    from shared.perf import perf_step

    monkeypatch.setenv("COACH_GROUNDING_GATE", "1")
    monkeypatch.setattr(integ, "judge_claims", judge)
    monkeypatch.setattr(integ, "demote_to_question", lambda c, s: "Is that how it felt?")
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    log = logging.getLogger("coach.perf")
    log.addHandler(handler)
    try:
        with perf_step("gate_judge"):
            out = integ.maybe_gate(draft, sources=[], user_id="u", thread_id="t", persist=persist)
    finally:
        log.removeHandler(handler)
    lines = [r.getMessage() for r in records if "step=gate_judge" in r.getMessage()]
    assert len(lines) == 1
    return out, lines[0]


def test_gate_line_failopen_0_when_the_gate_runs(monkeypatch):
    out, line = _gate_judge_line(monkeypatch, lambda c, s: [
        Verdict("c1", ClaimType.FACT, grounded=False, contradicts=False, rationale="")])
    assert out == "Is that how it felt?"
    assert line.endswith(" claims=1 demoted=1 rewrites=1 removed=0 failopen=0")


def test_gate_line_says_that_the_gate_itself_failed(monkeypatch):
    def boom(*_a):
        raise RuntimeError("rules broken")

    monkeypatch.setattr("eval.grounding.gate.decide", lambda *a, **kw: boom())
    out, line = _gate_judge_line(monkeypatch, lambda c, s: [
        Verdict("c1", ClaimType.FACT, grounded=True, contradicts=False, rationale="", grounded_by=["M0"])])
    assert out == NOTHING_LEFT
    assert line.endswith(" claims=1 demoted=0 rewrites=0 removed=1 failopen=0 gate_error=1") and " judge_" not in line


@pytest.mark.parametrize("fails", ["open", "write"])
def test_a_store_that_fails_does_not_stop_the_judge(monkeypatch, tmp_path, caplog, fails):
    """A full disk or a wrong folder costs the records, not the checks of the reply."""
    folder = tmp_path / "corpus"
    if fails == "open":
        folder.write_text("a file, so no folder can be made here")
    else:
        for name in ("corpus.jsonl", "validations/validations.jsonl"):
            (folder / name).mkdir(parents=True)
    monkeypatch.setenv("COACH_GROUNDING_CORPUS_DIR", str(folder))
    out, line = _gate_judge_line(monkeypatch, lambda c, s: [
        Verdict("c1", ClaimType.FACT, grounded=True, contradicts=False, rationale="", grounded_by=["S1"]),
        Verdict("c2", ClaimType.FACT, grounded=False, contradicts=False, rationale=""),
        Verdict("c3", ClaimType.INTERPRETATION, grounded=True, contradicts=False, rationale="")],
        "[[claim id=c1 type=fact cite=S1]] You ran fast.\n[[claim id=c2 type=fact]] You slept badly.\n"
        "[[claim id=c3 type=interpretation conf=9]] It reads like joy.", persist=True)
    assert out == "You ran fast.\nIs that how it felt?\nMy read: It reads like joy."
    assert " store_failed=1" in line and " claims=3 demoted=1 rewrites=1 removed=0" in line
    assert line.count("failopen=0") == 1 and "grounding" in caplog.text


@pytest.mark.parametrize("tag", [
    "[[claim id=c2 type=opinion conf=7]]", "[[claim id=c2 type=fact cite=M0]", "[[claim id=c2 type=fact cite=M0",
    "[[claim]]", "[[ Claim id=c2 type=fact cite=M0]]"])
def test_a_broken_tag_costs_only_its_own_claim(monkeypatch, tag):
    judged = []

    def judge(claims, _sources):
        judged.extend(c.id for c in claims)
        return [Verdict(c.id, ClaimType.FACT, grounded=True, contradicts=False, rationale="", grounded_by=["S1"])
                for c in claims]

    draft = f"Hi.\n[[claim id=c1 type=fact cite=S1]] You ran fast.\n{tag} You slept badly.\nRest. {tag} You cried."
    out, line = _gate_judge_line(monkeypatch, judge, draft)
    assert judged == ["c1"] and out == "You ran fast.\nHi.\nRest. "
    assert line.endswith(" claims=3 demoted=0 rewrites=0 removed=2 bad_tags=2 failopen=0")
    out, line = _gate_judge_line(monkeypatch, judge, f"{tag} You slept badly.")
    assert out == NOTHING_LEFT


def test_a_confidence_that_is_no_number_is_no_confidence(monkeypatch):
    """"²" is a digit to Python and int() refuses it: that raised out of the parser."""
    out, _ = _gate_judge_line(monkeypatch, lambda c, s: [
        Verdict("c1", ClaimType.INTERPRETATION, grounded=True, contradicts=False, rationale="")],
        "[[claim id=c1 type=interpretation conf=²]] It reads like joy.")
    assert out == "Is that how it felt?"


def _cli(**result):
    import types
    return lambda *a, **kw: types.SimpleNamespace(**({"returncode": 0, "stdout": "{}", "stderr": ""} | result))


def _raise(exc):
    def run(*_a, **_kw):
        raise exc
    return run


@pytest.mark.parametrize("run, why", [
    (_raise(subprocess.TimeoutExpired("claude", 60)), "timeout"),
    (_raise(FileNotFoundError("claude")), "cli_start"),
    (_raise(OSError(7, "Argument list too long")), "cli_start"),
    # Seen with the real CLI on an API error: exit 1, the reason only on its stdout.
    (_cli(returncode=1, stdout='{"is_error": true, "api_error_status": 429}'), "cli_exit"),
    (_cli(stdout='{"is_error": true, "api_error_status": 429}'), "api_error"),
    (_cli(stdout="Segmentation fault"), "cli_output"),
    (_cli(stdout='{"result": "I cannot do that."}'), "bad_verdicts"),
    (_cli(stdout='{"result": "{\\"verdicts\\": [{\\"claim_id\\": \\"c1\\"}]}"}'), "bad_verdicts"),
])
def test_the_gate_line_says_why_the_judge_gave_no_verdicts(monkeypatch, run, why):
    from eval import llm
    from eval.grounding.judge import judge_claims

    monkeypatch.setattr(llm.subprocess, "run", run)
    out, line = _gate_judge_line(monkeypatch, judge_claims)
    assert out == NOTHING_LEFT  # the draft was one claim, and no claim goes out unchecked
    assert f" judge_{why}=1 " in line and line.endswith(" claims=1 demoted=0 rewrites=0 removed=1 failopen=0")
    assert line.count(" judge_") == 1


@pytest.mark.parametrize("draft, sent", [
    ("Good run.\n[[claim id=c1 type=fact cite=M0]] You ran 18 km.\nKeep it easy. [[claim id=c2 type=conceptual "
     "cite=D40718]] Heat costs pace.\n[[claim id=c3 type=interpretation conf=7]] It reads like doubt.\nWhat now?",
     "Good run.\nKeep it easy. \nWhat now?"),
    ("[[claim id=c1 type=fact cite=M0]] Has corrido los 18 km que tenías en el plan.\n- ", NOTHING_LEFT_ES),
])
def test_a_failed_judge_costs_the_reply_its_tagged_claims_only(monkeypatch, tmp_path, caplog, draft, sent):
    """Nothing is logged as a catch or an open question either, and no private text is in the log."""
    monkeypatch.setenv("COACH_GROUNDING_GATE", "1")
    monkeypatch.setenv("COACH_GROUNDING_CORPUS_DIR", str(tmp_path / "corpus"))
    monkeypatch.setattr(integ, "judge_claims", _raise(subprocess.TimeoutExpired(["claude", "-p", "You ran 18 km."], 60)))
    monkeypatch.setattr(integ, "demote_to_question", _raise(AssertionError("no second call after a failed judge")))
    assert integ.maybe_gate(draft, sources=[], user_id="u", thread_id="t") == sent
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]
    assert "18 km" not in caplog.text and "tagged claims left out" in caplog.text


def test_gate_off_line_has_no_gate_fields(monkeypatch):
    import logging

    from shared.perf import perf_step

    monkeypatch.delenv("COACH_GROUNDING_GATE", raising=False)
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    logging.getLogger("coach.perf").addHandler(handler)
    try:
        with perf_step("gate_judge"):
            integ.maybe_gate("plain", sources=[], user_id="u", thread_id="t")
    finally:
        logging.getLogger("coach.perf").removeHandler(handler)
    line = [r.getMessage() for r in records if "step=gate_judge" in r.getMessage()][0]
    assert "failopen=" not in line and "claims=" not in line


def test_colon_claim_id_question_never_reaches_the_prefix_claim(monkeypatch, tmp_path):
    """End to end through maybe_gate with the real judge parser: with claim ids
    c1:a and c1, the line "c1:a: ..." must not give c1 the question "a: ...".
    c1:a makes the draft's ids unsafe, so both claims go to the rewriter."""
    import json

    import eval.grounding.judge as gj

    monkeypatch.setenv("COACH_GROUNDING_GATE", "1")
    monkeypatch.setenv("COACH_GROUNDING_CORPUS_DIR", str(tmp_path / "corpus"))
    reply = json.dumps({"verdicts": [
        {"claim_id": "c1:a", "derived_type": "fact", "grounded": False, "grounded_by": [],
         "contradicts": False, "rationale": ""},
        {"claim_id": "c1", "derived_type": "fact", "grounded": False, "grounded_by": [],
         "contradicts": False, "rationale": ""},
    ]}) + "\nQUESTIONS:\nc1:a: Did you quit your job in March?\nc1: Did you move to Madrid?\n"
    monkeypatch.setattr(gj, "call_llm", lambda **kw: reply)
    rewrites = []
    monkeypatch.setattr(integ, "demote_to_question",
                        lambda c, s: rewrites.append(c.id) or "When did you leave that job?")
    out = integ.maybe_gate(
        "[[claim id=c1:a type=fact cite=M1]] You quit your job in March.\n"
        "[[claim id=c1 type=fact cite=M1]] You moved to Madrid.",
        sources=[], user_id="u", thread_id="t", persist=False,
    )
    assert out == "When did you leave that job?\nWhen did you leave that job?"
    assert "a: Did you" not in out and "Did you move to Madrid?" not in out
    assert rewrites == ["c1:a", "c1"]

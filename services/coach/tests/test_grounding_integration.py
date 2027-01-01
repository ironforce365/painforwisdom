import subprocess

import pytest

import eval.grounding.integration as integ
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


def test_gate_failure_falls_back_to_ungated(monkeypatch):
    monkeypatch.setenv("COACH_GROUNDING_GATE", "1")

    def boom(claims, srcs):
        raise RuntimeError("judge down")

    monkeypatch.setattr(integ, "judge_claims", boom)
    reply = "[[claim id=c1 type=fact]] Something."
    # must not raise into the live turn; on error the claim tags are STRIPPED
    # (the contract is appended to the prompt when the flag is on, so the raw
    # reply carries tags — leaking them to the user would be worse than ungating).
    out = integ.maybe_gate(reply, sources=[], user_id="u", thread_id="t")
    assert out == "Something."
    assert "[[claim" not in out


def test_gate_failure_strips_tags_multiline(monkeypatch):
    monkeypatch.setenv("COACH_GROUNDING_GATE", "1")

    def boom(claims, srcs):
        raise RuntimeError("judge down")

    monkeypatch.setattr(integ, "judge_claims", boom)
    reply = (
        "[[claim id=c1 type=fact cite=S1]] You missed Thursday.\n"
        "[[claim id=c2 type=interpretation conf=7]] This reads like avoidance.\n"
        "What do you think?"
    )
    out = integ.maybe_gate(reply, sources=[], user_id="u", thread_id="t")
    assert "[[claim" not in out
    assert out == (
        "You missed Thursday.\n"
        "This reads like avoidance.\n"
        "What do you think?"
    )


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


def test_malformed_judge_question_does_not_fail_open(monkeypatch, tmp_path):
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


def _gate_judge_line(monkeypatch, judge):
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
            out = integ.maybe_gate("[[claim id=c1 type=fact]] You ran fast.",
                                   sources=[], user_id="u", thread_id="t", persist=False)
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


def test_gate_line_failopen_1_when_the_gate_fails_open(monkeypatch):
    def boom(claims, srcs):
        raise RuntimeError("judge timed out")

    out, line = _gate_judge_line(monkeypatch, boom)
    assert out == "You ran fast."                       # ungated, tags stripped, as before
    assert line.endswith(" claims=1 demoted=0 rewrites=0 removed=0 failopen=1")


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
    _, line = _gate_judge_line(monkeypatch, judge_claims)
    assert f" judge_{why}=1 " in line and line.endswith(" failopen=1")
    assert line.count(" judge_") == 1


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

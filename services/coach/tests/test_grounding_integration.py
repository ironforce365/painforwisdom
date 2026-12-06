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

"""A demoted claim never goes out as the coach wrote it, also when its rewrite fails.

The double rule of decide.py demotes a claim the coach labelled conceptual and the judge
calls a fact of the user. A rewrite that raises, times out or returns nothing used to
send the whole unchecked draft (raise, timeout) or a bare "?" (nothing).
"""
import subprocess

import pytest

import eval.grounding.integration as integ
import eval.grounding.rewriter as rewriter
from eval import llm
from eval.grounding.corpus import RegressionCorpus
from eval.grounding.gate import NOTHING_LEFT, NOTHING_LEFT_ES, run_gate
from eval.grounding.judge import _FORMAT
from eval.grounding.types import Action, ClaimType, Source, Verdict
from eval.grounding.validations import PendingValidations

SOURCES = [Source("M1", 1, "memory", "Ran 18 km."), Source("M0", 1, "user_message", "Heat costs me 10 percent.")]
TRUE = "You ran 18 km."
GENERAL = "Heat costs 10 percent."
UNSTATED = "You slept five hours."
DRAFT = (f"[[claim id=c1 type=fact cite=M1]] {TRUE}\n"
         f"[[claim id=c2 type=conceptual cite=M0]] {GENERAL}\n"
         f"[[claim id=c3 type=fact cite=M0]] {UNSTATED}\nKeep it easy tomorrow.")


def _verdicts(q2=None, q3=None):
    return [Verdict("c1", ClaimType.FACT, True, False, "", ["M1"]),
            Verdict("c2", ClaimType.FACT, True, False, "", ["M0"], question=q2),
            Verdict("c3", ClaimType.FACT, False, False, "", [], question=q3)]


def _raises(*_a, **_kw):
    raise llm.LLMError("claude CLI exit 1")


def _times_out(cmd, **kw):
    raise subprocess.TimeoutExpired(cmd, kw["timeout"])


@pytest.fixture(params=["raises", "times_out", "returns_nothing"])
def broken_rewriter(request, monkeypatch):
    """The real rewriter over a model call that fails."""
    if request.param == "times_out":
        monkeypatch.setattr(llm.subprocess, "run", _times_out)
    else:
        monkeypatch.setattr(rewriter, "call_llm", _raises if request.param == "raises" else lambda **kw: " ")
    return request.param


def _gate(monkeypatch, draft, verdicts):
    monkeypatch.setenv("COACH_GROUNDING_GATE", "1")
    monkeypatch.setattr(integ, "judge_claims", lambda c, s: verdicts)
    return integ.maybe_gate(draft, sources=SOURCES, user_id="u", thread_id="t", persist=False)


def test_only_the_demoted_claims_are_left_out(monkeypatch, broken_rewriter):
    assert _gate(monkeypatch, DRAFT, _verdicts()) == f"{TRUE}\nKeep it easy tomorrow."


def test_a_question_of_the_judge_is_still_used(monkeypatch, broken_rewriter):
    out = _gate(monkeypatch, DRAFT, _verdicts(q3="How did you sleep before it?"))
    assert out == f"{TRUE}\nHow did you sleep before it?\nKeep it easy tomorrow."


def test_a_claim_without_a_verdict_is_left_out_too(monkeypatch, broken_rewriter):
    assert _gate(monkeypatch, DRAFT, _verdicts()[:1]) == f"{TRUE}\nKeep it easy tomorrow."


@pytest.mark.parametrize("draft, left", [
    ("[[claim id=c2 type=conceptual cite=M0]] The heat costs you 10 percent of the pace.", NOTHING_LEFT),
    ("[[claim id=c2 type=conceptual cite=M0]] El calor te cuesta un 10 por ciento del ritmo.\n...", NOTHING_LEFT_ES),
])
def test_the_reply_is_never_empty(monkeypatch, broken_rewriter, draft, left):
    assert _gate(monkeypatch, draft, _verdicts()) == left


def test_after_a_rewrite_that_raised_no_other_is_tried():
    calls = []

    def rewrite(claim, _sources):
        calls.append(claim.id)
        raise RuntimeError("down")

    result = run_gate(DRAFT, SOURCES, temperature=5, judge_fn=lambda c, s: _verdicts(), rewrite_fn=rewrite)
    assert calls == ["c2"]
    assert [(d.action, d.question) for d in result.decisions] == [
        (Action.ASSERT, None), (Action.DEMOTE, None), (Action.DEMOTE, None)]


def test_what_was_not_asked_is_no_open_question(tmp_path):
    """The catch stays in the corpus; the user was asked nothing that they could answer."""
    corpus, validations = RegressionCorpus(tmp_path / "c"), PendingValidations(tmp_path / "v")
    run_gate(DRAFT, SOURCES, temperature=5, judge_fn=lambda c, s: _verdicts(q3="How did you sleep?"),
             rewrite_fn=lambda *_a: None, corpus=corpus, validations=validations, thread_id="t", user_id="u")
    assert [(r["claim_id"], r["demoted_question"]) for r in corpus.load(signal="catch")] == [
        ("c2", ""), ("c3", "How did you sleep?")]
    assert [i["claim_id"] for i in validations.list_open("t")] == ["c3"]


def test_the_judge_writes_the_question_of_the_double_rule():
    """So the demotion costs no second model call. Another grounded claim's line is still ignored."""
    assert "or labelled conceptual that you call a fact" in _FORMAT
    asked = []
    result = run_gate(DRAFT, SOURCES, temperature=5, rewrite_fn=lambda c, _s: asked.append(c.id),
                      judge_fn=lambda c, s: _verdicts("What does heat do to your pace?", "How did you sleep?"))
    assert asked == []
    assert result.message == f"{TRUE}\nWhat does heat do to your pace?\nHow did you sleep?\nKeep it easy tomorrow."

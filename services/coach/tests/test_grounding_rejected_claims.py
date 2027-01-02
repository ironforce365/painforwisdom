"""A claim the judge rejects never goes out as fact.

Two ways it did: ``decide`` read only ``grounded_by`` of a fact in typed mode, and the gate
kept the last verdict of a repeated claim id, for every claim with that id.
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

import eval.grounding.judge as gj
from eval.grounding.gate import run_gate
from eval.grounding.judge import judge_claims
from eval.grounding.segmenter import parse_draft
from eval.grounding.types import Action, ClaimType, Source, Verdict
from eval.grounding.validations import PendingValidations

NOW = datetime(2027, 1, 7, 18, 30, tzinfo=timezone.utc)
M0 = Source("M0", 1, "user_message", "What should I do tomorrow?", sent_at=NOW)
TRUE, FALSE = "You ran six laps.", "You skipped the warm-up."
LAPS = [Source("M1", 1, "memory", "ran six laps")]


def _rewrite(claim, _sources):
    return f"Rewritten {claim.id}?"


def _no_rewrite(*_a):
    raise AssertionError("the question of the judge was not used")


def _verdict(cid, ok, question=None):
    return Verdict(cid, ClaimType.FACT, grounded=ok, contradicts=False, rationale="",
                   grounded_by=["M1"], question=question)


def _by_text(rejected=(FALSE,)):
    """A judge that gives each claim it is shown its own verdict, and keeps the ids it saw."""
    def judge(claims, _sources):
        judge.ids = [c.id for c in claims]
        return [_verdict(c.id, c.text not in rejected) for c in claims]
    return judge


def _draft(*claims):
    return "\n".join(f"[[claim{f' id={cid}' if cid else ''} type=fact cite=M1]] {text}" for cid, text in claims)


# ---- grounded=false with a source in grounded_by --------------------------------


@pytest.mark.parametrize("source", [
    Source("M0", 1, "user_message", "I ran 18 km."),
    Source("M11", 1, "earlier_user_message", "I ran 18 km.", sent_at=NOW - timedelta(hours=5)),
    Source("M1", 1, "memory", "Ran 18 km."),
], ids=lambda s: s.kind)
def test_a_rejected_fact_becomes_the_question_of_the_judge(source):
    result = run_gate(
        "[[claim id=c1 type=fact cite=M0]] You ran 18 km this morning.", [source], temperature=1,
        judge_fn=lambda c, s: [Verdict("c1", ClaimType.FACT, False, False, "", [source.id],
                                       question="When did you run those 18 km?")],
        rewrite_fn=_no_rewrite)
    assert result.message == "When did you run those 18 km?"
    assert result.decisions[0].action is Action.DEMOTE


def test_today_of_three_days_ago_is_asked_and_not_asserted(monkeypatch):
    """The reproduced case, through the real parser of the judge's reply."""
    reply = json.dumps({"verdicts": [{
        "claim_id": "c1", "derived_type": "fact", "grounded": False, "grounded_by": ["M11"],
        "contradicts": False, "rationale": "today does not hold"}]}) + "\nQUESTIONS:\nc1: When was that 18 km run?\n"
    monkeypatch.setattr(gj, "call_llm", lambda **kw: reply)
    sources = [M0, Source("M11", 1, "earlier_user_message", "I ran 18 km today",
                          sent_at=NOW - timedelta(hours=72))]
    result = run_gate("[[claim id=c1 type=fact cite=M0]] You ran 18 km today.\nRest tomorrow.", sources,
                      temperature=5, judge_fn=judge_claims, rewrite_fn=_no_rewrite)
    assert result.message == "When was that 18 km run?\nRest tomorrow."


# ---- two claims with one id -----------------------------------------------------


@pytest.mark.parametrize("ids", [("c1", "c1"), ("c1", "C1"), ("C1", "c1"), ("auto1", None), ("AUTO1", None)])
@pytest.mark.parametrize("texts", [(TRUE, FALSE), (FALSE, TRUE)])
def test_each_claim_of_a_repeated_id_keeps_its_own_verdict(ids, texts):
    judge = _by_text()
    result = run_gate(_draft(*zip(ids, texts)), LAPS, temperature=5, judge_fn=judge, rewrite_fn=_rewrite)
    assert judge.ids[0] == ids[0]
    assert len({i.casefold() for i in judge.ids}) == 2
    assert [d.claim_id for d in result.decisions] == judge.ids
    assert result.message.splitlines() == [
        t if t == TRUE else f"Rewritten {i}?" for i, t in zip(judge.ids, texts)]


@pytest.mark.parametrize("texts", [(TRUE, FALSE), (FALSE, TRUE)])
@pytest.mark.parametrize("verdicts", [(True, False), (False, True)])
def test_a_judge_that_repeats_the_id_grounds_neither_claim(texts, verdicts):
    """Which claim each verdict is for cannot be told."""
    result = run_gate(_draft(("c1", texts[0]), ("c1", texts[1])), LAPS, temperature=5,
                      judge_fn=lambda c, s: [_verdict("c1", ok) for ok in verdicts], rewrite_fn=_rewrite)
    assert result.message == "Rewritten c1?\nRewritten c1-2?"


@pytest.mark.parametrize("ids, judged", [
    (["c1", "c1", "c1"], ["c1", "c1-2", "c1-3"]),
    (["c1", "c1", "c1-2"], ["c1", "c1-3", "c1-2"]),          # the new id is taken further down
    (["c1", "C1", "C1-2", "c1"], ["c1", "C1-3", "C1-2", "c1-4"]),
    (["c1-2", "c1", "c1", "c1-2"], ["c1-2", "c1", "c1-3", "c1-2-2"]),
    (["auto1", None, None], ["auto1", "auto1-2", "auto2"]),  # the parser calls the second one auto1
    (["auto2", "auto2", None], ["auto2", "auto2-2", "auto2-3"]),
    (["auto0-2", "auto0", "AUTO0"], ["auto0-2", "auto0", "AUTO0-3"]),
])
def test_a_new_id_meets_no_id_of_the_draft(ids, judged):
    judge = _by_text()
    texts = [f"You ran lap {n}." for n in range(len(ids))]
    result = run_gate(_draft(*zip(ids, texts)), LAPS, temperature=5, judge_fn=judge, rewrite_fn=_rewrite)
    assert judge.ids == judged
    assert result.message.splitlines() == texts


@pytest.mark.parametrize("ids", [["c1", "c2", "c10"], ["c1", "c1:", "<c1>"], [None, "auto7", None]])
def test_a_draft_without_equal_ids_reaches_the_judge_as_parsed(ids):
    draft, seen = _draft(*((i, TRUE) for i in ids)), []
    run_gate(draft, LAPS, temperature=5, rewrite_fn=_rewrite, judge_fn=lambda c, s: seen.extend(c) or [])
    assert seen == parse_draft(draft)[0]


def test_both_questions_of_a_repeated_id_stay_open(tmp_path):
    """The store keeps one open item per id."""
    store = PendingValidations(tmp_path)
    run_gate(_draft(("c1", TRUE), ("c1", FALSE)), LAPS, temperature=5, judge_fn=_by_text((TRUE, FALSE)),
             rewrite_fn=_rewrite, validations=store, thread_id="t")
    assert [i["claim_text"] for i in store.list_open("t")] == [TRUE, FALSE]


# ---- two verdicts for one claim -------------------------------------------------


@pytest.mark.parametrize("oks, sent", [
    ((True, True), TRUE),
    ((True, False), "How many laps did you run?"),
    ((False, True), "How many laps did you run?"),
    ((True, False, True), "How many laps did you run?"),
])
def test_a_claim_is_asserted_only_if_all_its_verdicts_allow_it(oks, sent):
    result = run_gate(
        _draft(("c1", TRUE)), LAPS, temperature=5, rewrite_fn=_no_rewrite,
        judge_fn=lambda c, s: [_verdict("c1", ok, "How many laps did you run?") for ok in oks])
    assert result.message == sent
    assert len(result.decisions) == 1


@pytest.mark.parametrize("fact_first", [True, False])
@pytest.mark.parametrize("conf, sent", [(8, f"My read: {TRUE}"), (2, "Rewritten c1?")])
def test_a_fact_verdict_does_not_lift_an_interpretation(conf, sent, fact_first):
    verdicts = [_verdict("c1", True), Verdict("c1", ClaimType.INTERPRETATION, False, False, "")]
    result = run_gate(f"[[claim id=c1 type=interpretation conf={conf}]] {TRUE}", LAPS, temperature=5,
                      judge_fn=lambda c, s: verdicts if fact_first else verdicts[::-1], rewrite_fn=_rewrite)
    assert result.message == sent

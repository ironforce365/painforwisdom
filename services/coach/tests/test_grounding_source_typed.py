"""Source-typed grounding: a FACT about the user may only be asserted when a
MEMORY source (conversation-derived) entails it. A doctrine source can ground a
conceptual claim but NEVER a biographical fact about the interlocutor.

This is the fix for the "four months of recovery" leak: the coach pulled a
biographical fact from the vault (doctrine) and asserted it about the user. Under
source typing that fact is grounded only by doctrine → demoted to a question.
"""
import pytest

from eval.grounding.corpus import RegressionCorpus
from eval.grounding.decide import decide
from eval.grounding.gate import run_gate
from eval.grounding.types import (
    KIND_DOCTRINE,
    KIND_EARLIER_MESSAGE,
    KIND_MEMORY,
    KIND_USER_MESSAGE,
    Action,
    ClaimType,
    Source,
    Verdict,
)


def V(dt, *, grounded=False, grounded_by=None, contradicts=False):
    return Verdict(
        claim_id="c",
        derived_type=dt,
        grounded=grounded,
        grounded_by=grounded_by or [],
        contradicts=contradicts,
        rationale="",
    )


# ---- decide(), typed mode -------------------------------------------------

DM = {"D1": KIND_DOCTRINE, "M1": KIND_MEMORY}


def test_fact_grounded_only_by_doctrine_is_demoted():
    # the "four months" shape: entailed by doctrine, not by memory
    d = decide(V(ClaimType.FACT, grounded=True, grounded_by=["D1"]),
               confidence=None, temperature=5, source_kinds=DM)
    assert d.action is Action.DEMOTE


def test_fact_grounded_by_memory_asserts():
    d = decide(V(ClaimType.FACT, grounded=True, grounded_by=["M1"]),
               confidence=None, temperature=5, source_kinds=DM)
    assert d.action is Action.ASSERT


def test_fact_grounded_by_both_asserts():
    d = decide(V(ClaimType.FACT, grounded=True, grounded_by=["D1", "M1"]),
               confidence=None, temperature=5, source_kinds=DM)
    assert d.action is Action.ASSERT


def test_fact_typed_but_no_grounding_demoted():
    d = decide(V(ClaimType.FACT, grounded=False, grounded_by=[]),
               confidence=None, temperature=5, source_kinds=DM)
    assert d.action is Action.DEMOTE


def test_conceptual_grounded_by_doctrine_asserts():
    d = decide(V(ClaimType.CONCEPTUAL, grounded=True, grounded_by=["D1"]),
               confidence=None, temperature=5, source_kinds=DM)
    assert d.action is Action.ASSERT


def test_conceptual_typed_ungrounded_demoted():
    d = decide(V(ClaimType.CONCEPTUAL, grounded=False, grounded_by=[]),
               confidence=None, temperature=5, source_kinds=DM)
    assert d.action is Action.DEMOTE


def test_interpretation_unaffected_by_typing():
    d = decide(V(ClaimType.INTERPRETATION), confidence=8, temperature=6, source_kinds=DM)
    assert d.action is Action.STATE_AS_READ


# ---- legacy mode preserved (no memory/doctrine kinds) ---------------------

def test_legacy_untyped_sources_use_grounded_flag():
    # kinds that aren't memory/doctrine -> legacy path -> trust verdict.grounded
    legacy_kinds = {"S1": "debrief"}
    assert decide(V(ClaimType.FACT, grounded=True), confidence=None,
                  temperature=5, source_kinds=legacy_kinds).action is Action.ASSERT
    assert decide(V(ClaimType.FACT, grounded=False), confidence=None,
                  temperature=5, source_kinds=legacy_kinds).action is Action.DEMOTE


def test_no_source_kinds_is_legacy():
    assert decide(V(ClaimType.FACT, grounded=True), confidence=None,
                  temperature=5).action is Action.ASSERT


# ---- gate-level regression: the biography leak ----------------------------

def test_gate_demotes_doctrine_only_biography(tmp_path):
    """A biographical fact (cite=D1, doctrine) is demoted; a principle (cite=D1)
    and a memory-grounded fact (cite=M1) survive. The real bug, end to end."""
    draft = (
        "[[claim id=c1 type=fact cite=M1]] You said the Achilles has bugged you all week.\n"
        "[[claim id=c2 type=fact cite=D1]] That earlier round cost you four months of recovery.\n"
        "[[claim id=c3 type=conceptual cite=D1]] Pain that quiets under load can mask accumulating damage.\n"
        "What does it feel like at rest?"
    )
    sources = [
        Source(id="D1", tier=2, kind=KIND_DOCTRINE, text="Pain that fades during effort can mask tendon damage that is still accumulating."),
        Source(id="M1", tier=1, kind=KIND_MEMORY, text="User said the left Achilles has bothered them before and after runs all week."),
    ]
    verdicts = [
        Verdict("c1", ClaimType.FACT, grounded=True, grounded_by=["M1"], contradicts=False, rationale="memory entails"),
        Verdict("c2", ClaimType.FACT, grounded=True, grounded_by=["D1"], contradicts=False, rationale="only doctrine mentions four months"),
        Verdict("c3", ClaimType.CONCEPTUAL, grounded=True, grounded_by=["D1"], contradicts=False, rationale="doctrine entails principle"),
    ]
    result = run_gate(
        draft, sources, temperature=5,
        judge_fn=lambda claims, srcs: verdicts,
        rewrite_fn=lambda claim, srcs: "Has a flare like this cost you a long recovery before?",
        corpus=RegressionCorpus(tmp_path / "c"),
    )
    assert "Achilles has bugged you all week." in result.message      # memory-grounded fact survives
    assert "four months of recovery" not in result.message            # doctrine-only biography removed
    assert "Has a flare like this cost you a long recovery before?" in result.message  # demoted to question
    assert "mask accumulating damage." in result.message              # principle survives
    assert "What does it feel like at rest?" in result.message        # passthrough kept
    assert "c2" in result.logged_ids


# ---- the user's current message (kind user_message) -----------------------
# It grounds a FACT the user stated and never a CONCEPTUAL claim. decide()
# enforces that whatever the judge answers.

MU = {"M0": KIND_USER_MESSAGE}
ALL = {"D1": KIND_DOCTRINE, "M1": KIND_MEMORY, "M0": KIND_USER_MESSAGE}


def _action(dt, grounded_by, kinds, *, grounded=True):
    return decide(V(dt, grounded=grounded, grounded_by=grounded_by),
                  confidence=None, temperature=5, source_kinds=kinds).action


def test_user_message_kind_name():
    assert KIND_USER_MESSAGE == "user_message"


@pytest.mark.parametrize("kinds", [MU, ALL, {"D1": KIND_DOCTRINE, "M0": KIND_USER_MESSAGE}])
def test_fact_grounded_by_user_message_asserts(kinds):
    assert _action(ClaimType.FACT, ["M0"], kinds) is Action.ASSERT


@pytest.mark.parametrize("grounded_by", [["D1"], ["M9"], []])
def test_fact_not_grounded_by_memory_or_message_still_demoted(grounded_by):
    assert _action(ClaimType.FACT, grounded_by, ALL) is Action.DEMOTE


@pytest.mark.parametrize("grounded_by", [["D1"], ["M9"], []])
def test_user_message_alone_turns_typed_mode_on(grounded_by):
    # legacy mode would trust grounded=True
    assert _action(ClaimType.FACT, grounded_by, MU) is Action.DEMOTE
    assert _action(ClaimType.CONCEPTUAL, grounded_by, MU) is Action.DEMOTE


@pytest.mark.parametrize("kinds", [MU, ALL])
@pytest.mark.parametrize("grounded_by", [["M0"], ["D9"], ["M0", "D9"], [""]])
def test_conceptual_grounded_by_message_or_unknown_id_demoted(grounded_by, kinds):
    assert _action(ClaimType.CONCEPTUAL, grounded_by, kinds) is Action.DEMOTE


def test_conceptual_unknown_id_demoted_without_a_user_message_too():
    assert _action(ClaimType.CONCEPTUAL, ["D9"], DM) is Action.DEMOTE


@pytest.mark.parametrize("grounded_by", [["M0", "D1"], ["D1"], ["M1"], ["D9", "D1"]])
def test_conceptual_grounded_by_another_present_source_asserts(grounded_by):
    assert _action(ClaimType.CONCEPTUAL, grounded_by, ALL) is Action.ASSERT


def test_interpretation_unaffected_by_user_message():
    for conf, contradicts, want in [
        (8, False, Action.STATE_AS_READ), (3, False, Action.DEMOTE), (8, True, Action.DEMOTE),
    ]:
        d = decide(V(ClaimType.INTERPRETATION, grounded_by=["M0"], contradicts=contradicts),
                   confidence=conf, temperature=6, source_kinds=ALL)
        assert d.action is want


def test_gate_user_message_grounds_the_fact_and_not_the_principle():
    draft = (
        "[[claim id=c1 type=fact cite=M0]] You ran 12 km today.\n"
        "[[claim id=c2 type=conceptual cite=M0]] Long runs always build grit."
    )
    sources = [Source(id="M0", tier=1, kind=KIND_USER_MESSAGE,
                      text="I ran 12 km today. Long runs always build grit.")]
    verdicts = [
        Verdict("c1", ClaimType.FACT, grounded=True, grounded_by=["M0"], contradicts=False, rationale=""),
        Verdict("c2", ClaimType.CONCEPTUAL, grounded=True, grounded_by=["M0"], contradicts=False, rationale=""),
    ]
    result = run_gate(
        draft, sources, temperature=5,
        judge_fn=lambda claims, srcs: verdicts,
        rewrite_fn=lambda claim, srcs: "What do long runs build for you?",
    )
    assert result.message == "You ran 12 km today.\nWhat do long runs build for you?"


# ---- the user's earlier messages (owner decision 2027-01-01) --------------
# The same rule as the message being answered.

EARLIER = {"M11": KIND_EARLIER_MESSAGE, "M12": KIND_EARLIER_MESSAGE}
LATER = {**EARLIER, "M0": KIND_USER_MESSAGE}
ALL_LATER = {**ALL, **EARLIER}


def test_earlier_message_kind_name():
    assert KIND_EARLIER_MESSAGE == "earlier_user_message"


@pytest.mark.parametrize("kinds", [EARLIER, LATER, ALL_LATER])
@pytest.mark.parametrize("grounded_by", [["M11"], ["M12", "M11"], ["M12", "D1"]])
def test_fact_grounded_by_an_earlier_message_asserts(grounded_by, kinds):
    assert _action(ClaimType.FACT, grounded_by, kinds) is Action.ASSERT


@pytest.mark.parametrize("kinds", [EARLIER, LATER, ALL_LATER])
@pytest.mark.parametrize("grounded_by", [["D1"], ["M13"], []])
def test_fact_grounded_by_no_message_or_memory_demoted(grounded_by, kinds):
    assert _action(ClaimType.FACT, grounded_by, kinds) is Action.DEMOTE


@pytest.mark.parametrize("kinds", [EARLIER, LATER, ALL_LATER])
@pytest.mark.parametrize("grounded_by", [["M11"], ["M11", "M0"], ["M11", "M12", "D9"]])
def test_conceptual_grounded_by_user_messages_only_demoted(grounded_by, kinds):
    assert _action(ClaimType.CONCEPTUAL, grounded_by, kinds) is Action.DEMOTE


@pytest.mark.parametrize("other", ["D1", "M1"])
def test_conceptual_grounded_by_another_source_too_asserts(other):
    assert _action(ClaimType.CONCEPTUAL, ["M11", other], ALL_LATER) is Action.ASSERT


# ---- a general claim the judge calls a fact --------------------------------


def _labelled(label, grounded_by, kinds=ALL_LATER):
    return decide(V(ClaimType.FACT, grounded=True, grounded_by=grounded_by), confidence=None,
                  temperature=5, source_kinds=kinds, label=label).action


@pytest.mark.parametrize("grounded_by", [["M0"], ["M11"], ["M0", "M11", "D9"], ["D1"]])
def test_a_claim_labelled_conceptual_is_not_asserted_as_what_the_user_said(grounded_by):
    assert _labelled(ClaimType.CONCEPTUAL, grounded_by) is Action.DEMOTE


@pytest.mark.parametrize("grounded_by", [["M1"], ["M11", "D1"], ["M0", "M1"]])
def test_a_claim_labelled_conceptual_that_passes_both_rules_is_asserted(grounded_by):
    assert _labelled(ClaimType.CONCEPTUAL, grounded_by) is Action.ASSERT


@pytest.mark.parametrize("label", [None, ClaimType.FACT, ClaimType.INTERPRETATION])
def test_any_other_label_leaves_the_judge_type_as_it_is(label):
    assert _labelled(label, ["M11"]) is Action.ASSERT
    assert _labelled(label, ["D1"]) is Action.DEMOTE


@pytest.mark.parametrize("kind", [KIND_USER_MESSAGE, KIND_EARLIER_MESSAGE])
def test_the_gate_passes_the_label_of_the_coach(kind):
    result = run_gate(
        "[[claim id=c type=conceptual cite=M0]] Heat always costs ten percent.",
        [Source(id="M0", tier=1, kind=kind, text="Heat always costs ten percent.")], temperature=5,
        judge_fn=lambda claims, srcs: [V(ClaimType.FACT, grounded=True, grounded_by=["M0"])],
        rewrite_fn=lambda claim, srcs: "What does heat do to you?",
    )
    assert result.message == "What does heat do to you?"


# ---- a fact the judge rejects, whatever ids it lists -----------------------


@pytest.mark.parametrize("label", [None, ClaimType.FACT, ClaimType.CONCEPTUAL])
@pytest.mark.parametrize("grounded_by", [["M0"], ["M11"], ["M1"], ["M0", "M11", "M1", "D1"]])
def test_a_fact_the_judge_calls_not_grounded_is_demoted_whatever_it_lists(grounded_by, label):
    def action(grounded):
        return decide(V(ClaimType.FACT, grounded=grounded, grounded_by=grounded_by), confidence=None,
                      temperature=1, source_kinds=ALL_LATER, label=label).action

    assert action(False) is Action.DEMOTE
    if label is not ClaimType.CONCEPTUAL:
        assert action(True) is Action.ASSERT

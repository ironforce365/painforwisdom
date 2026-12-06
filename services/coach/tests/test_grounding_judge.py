import json

import eval.grounding.judge as gj
from eval.grounding.types import Claim, ClaimType, Source


def test_judge_claims_parses_batch(monkeypatch):
    claims = [
        Claim(id="c1", type=ClaimType.FACT, text="You missed two runs.", cites=["S1"]),
        Claim(id="c2", type=ClaimType.FACT, text="You were punishing yourself.", cites=[]),
    ]
    sources = [Source(id="S1", tier=1, kind="debrief", text="missed Thursday and Friday")]
    fake = json.dumps({"verdicts": [
        {"claim_id": "c1", "derived_type": "fact", "grounded": True, "contradicts": False, "rationale": "S1 entails"},
        {"claim_id": "c2", "derived_type": "fact", "grounded": False, "contradicts": False, "rationale": "no source"},
    ]})
    monkeypatch.setattr(gj, "call_llm", lambda **kw: fake)
    verdicts = gj.judge_claims(claims, sources)
    assert {v.claim_id: v.grounded for v in verdicts} == {"c1": True, "c2": False}
    assert verdicts[1].derived_type is ClaimType.FACT


def test_uncited_conceptual_rederived_as_interpretation(monkeypatch):
    claims = [Claim(id="c3", type=ClaimType.CONCEPTUAL, text="Studies show X.", cites=[])]
    fake = json.dumps({"verdicts": [
        {"claim_id": "c3", "derived_type": "interpretation", "grounded": False, "contradicts": False, "rationale": "uncited"},
    ]})
    monkeypatch.setattr(gj, "call_llm", lambda **kw: fake)
    v = gj.judge_claims(claims, [])[0]
    assert v.derived_type is ClaimType.INTERPRETATION


def test_empty_claims_no_call(monkeypatch):
    called = {"n": 0}

    def boom(**kw):
        called["n"] += 1
        return "{}"

    monkeypatch.setattr(gj, "call_llm", boom)
    assert gj.judge_claims([], []) == []
    assert called["n"] == 0  # no LLM call when nothing to judge


def test_handles_prose_wrapped_json(monkeypatch):
    fake = 'Sure, here is the result:\n{"verdicts": [{"claim_id": "c1", "derived_type": "fact", "grounded": true, "contradicts": false, "rationale": "ok"}]}\nDone.'
    monkeypatch.setattr(gj, "call_llm", lambda **kw: fake)
    claims = [Claim(id="c1", type=ClaimType.FACT, text="x", cites=["S1"])]
    v = gj.judge_claims(claims, [Source(id="S1", tier=1, kind="debrief", text="x")])[0]
    assert v.grounded is True


# ---- demotion questions: a QUESTIONS block after the verdict JSON ---------

import pytest  # noqa: E402

_CLAIMS = [
    Claim(id="c1", type=ClaimType.FACT, text="You ran lap 3 faster.", cites=["M1"]),
    Claim(id="c2", type=ClaimType.INTERPRETATION, text="You were testing yourself.", confidence=4),
]
_SOURCES = [Source(id="M1", tier=1, kind="memory", text="ran six laps")]
_VERDICT_JSON = json.dumps({"verdicts": [
    {"claim_id": "c1", "derived_type": "fact", "grounded": False, "grounded_by": [],
     "contradicts": False, "rationale": "no memory says so"},
    {"claim_id": "c2", "derived_type": "interpretation", "grounded": False, "grounded_by": [],
     "contradicts": True, "rationale": "M1 says otherwise"},
]})


def _decision_fields(verdicts):
    """Exactly the fields decide() reads, plus the rest of the old verdict."""
    return [(v.claim_id, v.derived_type, v.grounded, v.contradicts, v.rationale, v.grounded_by)
            for v in verdicts]


def _judge(monkeypatch, reply):
    seen = {}

    def fake(**kw):
        seen.update(kw)
        return reply

    monkeypatch.setattr(gj, "call_llm", fake)
    return gj.judge_claims(_CLAIMS, _SOURCES), seen


def test_prompt_asks_questions_only_for_claims_that_may_be_demoted(monkeypatch):
    _, seen = _judge(monkeypatch, _VERDICT_JSON)
    system = seen["system"]
    assert "QUESTIONS:" in system and "EVERY claim" not in system
    # a question only for not grounded / contradicted / interpretation claims
    assert "ONLY for each claim you set grounded=false, contradicts=true, or derived_type interpretation" in system
    assert "Write NO line for a grounded fact or grounded conceptual claim" in system
    # addressed to the user, their language, nothing about the judging
    assert "Address it to the user, in the language of the claim" in system
    assert "Never mention sources, source ids, claims or this judging" in system
    assert seen["kind"] == "judge"


def test_questions_block_parsed_per_claim(monkeypatch):
    reply = _VERDICT_JSON + "\nQUESTIONS:\nc1: Was lap 3 your fastest?\nc2: Were you testing yourself?\n"
    verdicts, _ = _judge(monkeypatch, reply)
    assert [v.question for v in verdicts] == ["Was lap 3 your fastest?", "Were you testing yourself?"]


def test_old_reply_without_questions_parses_as_before(monkeypatch):
    verdicts, _ = _judge(monkeypatch, _VERDICT_JSON)
    assert [v.question for v in verdicts] == [None, None]


@pytest.mark.parametrize("block", [
    # unescaped quotes, the failure that would break a JSON string
    'QUESTIONS:\nc1: Was "lap 3" really your "fastest?\nc2: Is that " what you meant?',
    # braces after the JSON: would move rfind("}") without the block split
    "QUESTIONS:\nc1: Was {lap 3} faster?\nc2: }}}{{{",
    # backslashes and junk lines
    "QUESTIONS:\n\\\\x\nnot a question line at all\nc1: \\\"?\n:::\n",
    # marker but nothing under it
    "QUESTIONS:\n",
    # markdown-ish marker and bullets
    "**QUESTIONS:**\n- c1: Was lap 3 faster?\n- c2: Were you testing yourself?",
])
def test_malformed_questions_never_cost_the_verdicts(monkeypatch, block):
    good, _ = _judge(monkeypatch, _VERDICT_JSON)
    verdicts, _ = _judge(monkeypatch, _VERDICT_JSON + "\n" + block)
    assert _decision_fields(verdicts) == _decision_fields(good)


def test_question_lines_with_brace_without_marker_still_yield_verdicts(monkeypatch):
    # The model forgets the marker line and a question carries a brace: the old
    # first-{ to last-} slice is invalid JSON, the second parse recovers.
    reply = _VERDICT_JSON + "\nc1: Was {that} lap 3?\n"
    good, _ = _judge(monkeypatch, _VERDICT_JSON)
    verdicts, _ = _judge(monkeypatch, reply)
    assert _decision_fields(verdicts) == _decision_fields(good)
    assert [v.question for v in verdicts] == [None, None]  # no block -> rewriter fallback


def test_marker_before_json_is_ignored(monkeypatch):
    reply = "QUESTIONS:\nc1: early?\n" + _VERDICT_JSON
    good, _ = _judge(monkeypatch, _VERDICT_JSON)
    verdicts, _ = _judge(monkeypatch, reply)
    assert _decision_fields(verdicts) == _decision_fields(good)


def test_broken_verdict_json_still_raises(monkeypatch):
    # The verdicts themselves broken: the gate must fail as before (fail-open
    # upstream), the question block cannot paper over it.
    reply = '{"verdicts": [{"claim_id": "c1", "derived_type": "fact", "grounded": fal}]}\nQUESTIONS:\nc1: x?'
    monkeypatch.setattr(gj, "call_llm", lambda **kw: reply)
    with pytest.raises(json.JSONDecodeError):
        gj.judge_claims(_CLAIMS, _SOURCES)


def test_unknown_claim_ids_in_block_are_ignored(monkeypatch):
    reply = _VERDICT_JSON + "\nQUESTIONS:\nc9: Who?\nc1: Was lap 3 faster?\nc1: second one?"
    verdicts, _ = _judge(monkeypatch, reply)
    assert [v.question for v in verdicts] == ["Was lap 3 faster?", None]


def test_parse_questions_never_raises():
    assert gj.parse_questions(None) == {}  # type: ignore[arg-type]
    assert gj.parse_questions("") == {}
    assert gj.parse_questions("c1 | Is it? ") == {"c1": "Is it?"}


def test_block_without_a_line_for_the_grounded_claim(monkeypatch):
    # The prompt asks for no question for a grounded fact; its verdict simply
    # carries none (and the gate's rewriter fallback covers it if decide demotes).
    reply = json.dumps({"verdicts": [
        {"claim_id": "c1", "derived_type": "fact", "grounded": True, "grounded_by": ["M1"],
         "contradicts": False, "rationale": "M1"},
        {"claim_id": "c2", "derived_type": "interpretation", "grounded": False, "grounded_by": [],
         "contradicts": False, "rationale": ""},
    ]}) + "\nQUESTIONS:\nc2: Were you testing yourself out there?\n"
    verdicts, _ = _judge(monkeypatch, reply)
    assert [v.question for v in verdicts] == [None, "Were you testing yourself out there?"]

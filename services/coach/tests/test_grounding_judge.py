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


# ---- follow-up review of PR #204: a question belongs to exactly its claim ---


def _verdict_json(ids):
    return json.dumps({"verdicts": [
        {"claim_id": cid, "derived_type": "fact", "grounded": False, "grounded_by": [],
         "contradicts": False, "rationale": ""} for cid in ids]})


def _judge_ids(monkeypatch, ids, reply):
    claims = [Claim(id=cid, type=ClaimType.FACT, text=f"text {cid}.", cites=["M1"]) for cid in ids]
    monkeypatch.setattr(gj, "call_llm", lambda **kw: reply)
    return {v.claim_id: v.question for v in gj.judge_claims(claims, _SOURCES)}


def test_colon_in_claim_id_never_files_a_question_under_its_prefix(monkeypatch):
    # The review's draft: before the fix c1 got "a: Did you quit your job in March?".
    ids = ["c1:a", "c1"]
    reply = _verdict_json(ids) + (
        "\nQUESTIONS:\nc1:a: Did you quit your job in March?\nc1: Did you move to Madrid?\n")
    assert _judge_ids(monkeypatch, ids, reply) == {"c1:a": None, "c1": "Did you move to Madrid?"}


def test_colon_line_alone_gives_the_prefix_claim_nothing(monkeypatch):
    ids = ["c1:a", "c1"]
    reply = _verdict_json(ids) + "\nQUESTIONS:\nc1:a: Did you quit your job in March?\n"
    assert _judge_ids(monkeypatch, ids, reply) == {"c1:a": None, "c1": None}


@pytest.mark.parametrize("line", [
    "c1|a: Did you quit your job in March?",
    "c1:a | Did you quit your job in March?",
    "c1:x: Did you quit your job in March?",     # an id the draft does not have
])
def test_line_whose_whole_id_is_not_a_draft_id_is_dropped(monkeypatch, line):
    ids = ["c1"]
    reply = _verdict_json(ids) + "\nQUESTIONS:\n" + line + "\n"
    assert _judge_ids(monkeypatch, ids, reply) == {"c1": None}


def test_prefix_id_does_not_take_the_longer_ids_question(monkeypatch):
    ids = ["c1", "c10"]
    reply = _verdict_json(ids) + (
        "\nQUESTIONS:\nc10: Did you sleep ten hours?\nc1: Did you sleep at all?\n")
    assert _judge_ids(monkeypatch, ids, reply) == {
        "c1": "Did you sleep at all?", "c10": "Did you sleep ten hours?"}
    only_c10 = _verdict_json(ids) + "\nQUESTIONS:\nc10: Did you sleep ten hours?\n"
    assert _judge_ids(monkeypatch, ids, only_c10) == {"c1": None, "c10": "Did you sleep ten hours?"}


def test_parse_questions_only_files_safe_known_ids():
    text = "c1:a: x y?\nc2: Is it so?\nc9: Who is it?\nc 1: Was it?\n"
    assert gj.parse_questions(text) == {"c2": "Is it so?", "c9": "Who is it?"}
    assert gj.parse_questions(text, ["c1:a", "c2"]) == {"c2": "Is it so?"}


_SHAPES = [
    "1. c1: Was lap 3 your fastest?\n2. c2: Were you testing yourself?",
    "1) c1: Was lap 3 your fastest?\n2) c2: Were you testing yourself?",
    "**c1**: Was lap 3 your fastest?\n**c2**: Were you testing yourself?",
    "**c1:** Was lap 3 your fastest?\n**c2:** Were you testing yourself?",
    "<c1>: Was lap 3 your fastest?\n<c2>: Were you testing yourself?",
    "<c1>: <Was lap 3 your fastest?>\n<c2>: <Were you testing yourself?>",
    "[c1] Was lap 3 your fastest?\n[c2] Were you testing yourself?",
    "[c1]: Was lap 3 your fastest?\n[c2]: Were you testing yourself?",
    "c1 — Was lap 3 your fastest?\nc2 — Were you testing yourself?",   # em dash
    "c1 – Was lap 3 your fastest?\nc2 – Were you testing yourself?",   # en dash
    "- **c1**: Was lap 3 your fastest?\n* [c2] Were you testing yourself?",
]


@pytest.mark.parametrize("block", _SHAPES)
def test_question_line_shapes_are_parsed(monkeypatch, block):
    good, _ = _judge(monkeypatch, _VERDICT_JSON)
    verdicts, _ = _judge(monkeypatch, _VERDICT_JSON + "\nQUESTIONS:\n" + block + "\n")
    assert _decision_fields(verdicts) == _decision_fields(good)
    assert [v.question for v in verdicts] == ["Was lap 3 your fastest?", "Were you testing yourself?"]


@pytest.mark.parametrize("marker", ["QUESTIONS: ", "**QUESTIONS:** ", "Questions: "])
def test_marker_and_first_line_on_one_line(monkeypatch, marker):
    good, _ = _judge(monkeypatch, _VERDICT_JSON)
    reply = _VERDICT_JSON + "\n" + marker + "c1: Was lap 3 your fastest?\nc2: Were you testing yourself?\n"
    verdicts, _ = _judge(monkeypatch, reply)
    assert _decision_fields(verdicts) == _decision_fields(good)
    assert [v.question for v in verdicts] == ["Was lap 3 your fastest?", "Were you testing yourself?"]


def test_inline_marker_with_a_brace_keeps_the_verdicts(monkeypatch):
    good, _ = _judge(monkeypatch, _VERDICT_JSON)
    reply = _VERDICT_JSON + "\nQUESTIONS: c1: Was {lap 3} your fastest?\nc2: }}{{\n"
    verdicts, _ = _judge(monkeypatch, reply)
    assert _decision_fields(verdicts) == _decision_fields(good)
    assert verdicts[0].question == "Was {lap 3} your fastest?"


@pytest.mark.parametrize("line", [
    "1. c1:a: Did you quit your job in March?",
    "**c1:a**: Did you quit your job in March?",
    "**c1:a:** Did you quit your job in March?",
    "<c1:a>: Did you quit your job in March?",
    "<c1:a>: <Did you quit your job in March?>",
    "[c1:a] Did you quit your job in March?",
    "c1:a — Did you quit your job in March?",
    "c1:a – Did you quit your job in March?",
    "QUESTIONS: c1:a: Did you quit your job in March?",
])
def test_every_shape_keeps_the_whole_id_rule(monkeypatch, line):
    ids = ["c1:a", "c1"]
    block = line if line.startswith("QUESTIONS:") else "QUESTIONS:\n" + line
    reply = _verdict_json(ids) + "\n" + block + "\n"
    assert _judge_ids(monkeypatch, ids, reply) == {"c1:a": None, "c1": None}


@pytest.mark.parametrize("line, expected", [
    ("[c1] Was lap 3 your fastest?", {"c1": "Was lap 3 your fastest?"}),
    ("[c10] Was lap 3 your fastest?", {}),
    ("c1 — c10 — Was it?", {"c1": "c10 — Was it?"}),   # filed; the gate rejects it (opens with a draft id)
    ("c1-a — Was it hard?", {}),                                # hyphen is an id char
    ("c1:Was it hard?", {}),                                         # no space after the separator
])
def test_parse_questions_shapes_with_known_ids(line, expected):
    assert gj.parse_questions(line, ["c1", "c2"]) == expected


# ---- review of PR #212: leading separators, bold id after an inline marker --


@pytest.mark.parametrize("line", [
    "[c1] - Did you quit?",
    "c1: — Did you quit?",
    "c1: – Did you quit?",
    "c1: - Did you quit?",
    "**c1**: | Did you quit?",
])
def test_leading_separator_before_the_question_is_removed(monkeypatch, line):
    verdicts, _ = _judge(monkeypatch, _VERDICT_JSON + "\nQUESTIONS:\n" + line + "\n")
    assert [v.question for v in verdicts] == ["Did you quit?", None]


@pytest.mark.parametrize("first", [
    "QUESTIONS: **c1**: Did you quit?",
    "QUESTIONS: <c1>: Did you quit?",
    "QUESTIONS: [c1] Did you quit?",
    "**QUESTIONS**: c1: Did you quit?",
])
def test_inline_marker_keeps_the_ids_wrapper(monkeypatch, first):
    good, _ = _judge(monkeypatch, _VERDICT_JSON)
    reply = _VERDICT_JSON + "\n" + first + "\nc2: Were you testing yourself?\n"
    verdicts, _ = _judge(monkeypatch, reply)
    assert _decision_fields(verdicts) == _decision_fields(good)
    assert [v.question for v in verdicts] == ["Did you quit?", "Were you testing yourself?"]


# ---- review of PR #215: single-star and unclosed-bold inline markers ------


@pytest.mark.parametrize("first", [
    "**QUESTIONS: c1: Did you quit?",        # bold left open
    "*QUESTIONS:* c1: Did you quit?",        # italic, closed after the colon
    "*QUESTIONS*: c1: Did you quit?",        # italic, closed before the colon
    "*QUESTIONS: c1: Did you quit?",         # italic left open
    "*QUESTIONS:* **c1**: Did you quit?",    # closed italic, then a bold id
    "**QUESTIONS:** **c1**: Did you quit?",  # closed bold, then a bold id
    # second review of PR #215: stars after the colon that close more (or other)
    # stars than the marker opened are still eaten, as on PR 210
    "***QUESTIONS:*** c1: Did you quit?",
    "QUESTIONS:** c1: Did you quit?",
    "*QUESTIONS:** c1: Did you quit?",
    "**QUESTIONS:* c1: Did you quit?",
    "QUESTIONS:** **c1**: Did you quit?",
    "***QUESTIONS:*** <c1>: Did you quit?",
])
def test_inline_marker_star_forms(monkeypatch, first):
    good, _ = _judge(monkeypatch, _VERDICT_JSON)
    reply = _VERDICT_JSON + "\n" + first + "\nc2: Were you testing yourself?\n"
    verdicts, _ = _judge(monkeypatch, reply)
    assert _decision_fields(verdicts) == _decision_fields(good)
    assert [v.question for v in verdicts] == ["Did you quit?", "Were you testing yourself?"]


@pytest.mark.parametrize("marker", ["*QUESTIONS:*", "**QUESTIONS:", "*QUESTIONS*", "QUESTIONS"])
def test_marker_alone_on_its_line_star_forms(monkeypatch, marker):
    reply = _VERDICT_JSON + "\n" + marker + "\nc1: Did you quit?\nc2: Were you testing yourself?\n"
    verdicts, _ = _judge(monkeypatch, reply)
    assert [v.question for v in verdicts] == ["Did you quit?", "Were you testing yourself?"]

from eval.grounding.corpus import RegressionCorpus
from eval.grounding.gate import run_gate
from eval.grounding.types import ClaimType, Source, Verdict


def test_gate_demotes_ungrounded_fact(tmp_path):
    draft = (
        "[[claim id=c1 type=fact cite=S1]] You missed Thursday and Friday.\n"
        "[[claim id=c2 type=fact]] You were punishing yourself.\n"
        "How did the week feel overall?"
    )
    sources = [Source(id="S1", tier=1, kind="debrief", text="missed Thu/Fri, legs heavy")]
    verdicts = [
        Verdict("c1", ClaimType.FACT, grounded=True, contradicts=False, rationale=""),
        Verdict("c2", ClaimType.FACT, grounded=False, contradicts=False, rationale="no source"),
    ]
    corpus = RegressionCorpus(tmp_path / "c")
    result = run_gate(
        draft, sources, temperature=5,
        judge_fn=lambda claims, srcs: verdicts,
        rewrite_fn=lambda claim, srcs: "Were you punishing yourself, or just noticing the heaviness?",
        corpus=corpus,
    )
    assert "You missed Thursday and Friday." in result.message       # grounded fact survives
    assert "punishing yourself." not in result.message                # assertion removed
    assert "Were you punishing yourself" in result.message            # replaced by question
    assert "How did the week feel overall?" in result.message         # passthrough kept
    assert "c2" in result.logged_ids
    assert corpus.load(signal="catch")[0]["claim_id"] == "c2"


def test_gate_states_confident_interpretation(tmp_path):
    draft = "[[claim id=c1 type=interpretation conf=8]] This reads like self-punishment."
    verdicts = [Verdict("c1", ClaimType.INTERPRETATION, grounded=False, contradicts=False, rationale="")]
    result = run_gate(
        draft, [], temperature=6,
        judge_fn=lambda c, s: verdicts,
        rewrite_fn=lambda c, s: "Q?",
        corpus=RegressionCorpus(tmp_path / "c"),
    )
    assert "self-punishment" in result.message
    assert "my read" in result.message.lower()  # framed as the coach's read
    assert result.logged_ids == []              # nothing demoted


def test_gate_judges_midline_tag_and_never_leaks_it(tmp_path):
    # Regression for the Telegram leak: a tag buried mid-line must be (a) judged,
    # not skipped, and (b) absent from the user-facing message either way.
    draft = (
        "Every avoided discomfort is a silent withdrawal. "
        "[[claim id=c1 type=fact cite=M1]] A 100-miler will demand that account be full."
    )
    sources = [Source(id="M1", tier=1, kind="memory", text="signed up for a 100-miler")]
    verdicts = [Verdict("c1", ClaimType.FACT, grounded=False, contradicts=False, rationale="no memory")]
    result = run_gate(
        draft, sources, temperature=5,
        judge_fn=lambda c, s: verdicts,
        rewrite_fn=lambda c, s: "Will that account need to be full on race day?",
        corpus=RegressionCorpus(tmp_path / "c"),
    )
    assert "[[claim" not in result.message                         # no protocol leak
    assert "A 100-miler will demand" not in result.message         # ungrounded fact demoted
    assert "Will that account need to be full" in result.message   # replaced by question
    assert "Every avoided discomfort is a silent withdrawal." in result.message  # passthrough
    assert "c1" in result.logged_ids                               # it WAS judged


def test_gate_missing_verdict_fails_safe_to_demote(tmp_path):
    draft = "[[claim id=c1 type=fact cite=S1]] Some fact."
    result = run_gate(
        draft, [], temperature=5,
        judge_fn=lambda c, s: [],                # judge returned nothing for c1
        rewrite_fn=lambda c, s: "Is that right?",
        corpus=RegressionCorpus(tmp_path / "c"),
    )
    assert "Is that right?" in result.message
    assert "Some fact." not in result.message


# ---- judge-written demotion questions, rewriter only as fallback ----------

import logging  # noqa: E402

import pytest  # noqa: E402

from eval.grounding.gate import MAX_QUESTION_CHARS  # noqa: E402
from eval.grounding.types import Action  # noqa: E402
from shared.perf import perf_step  # noqa: E402

_MEM = [Source(id="M1", tier=1, kind="memory", text="ran six laps")]


def _draft(n):
    return "\n".join(
        [f"[[claim id=c{i} type=fact cite=M1]] You ran lap {i} faster." for i in range(1, n + 1)]
        + ["What did the last kilometre feel like?"]
    )


def _ungrounded(n, question=None):
    return [
        Verdict(f"c{i}", ClaimType.FACT, grounded=False, contradicts=False, rationale="none",
                question=question(i) if callable(question) else question)
        for i in range(1, n + 1)
    ]


class _Rewriter:
    def __init__(self):
        self.calls = []

    def __call__(self, claim, sources):
        self.calls.append(claim.id)
        return f"Rewritten {claim.id}?"


def test_demoted_claim_with_judge_question_makes_no_rewrite_call(tmp_path):
    rw = _Rewriter()
    corpus = RegressionCorpus(tmp_path / "c")
    result = run_gate(
        _draft(3), _MEM, temperature=5,
        judge_fn=lambda c, s: _ungrounded(3, lambda i: f"Was lap {i} faster than the rest?"),
        rewrite_fn=rw, corpus=corpus,
    )
    assert rw.calls == []
    assert [d.action for d in result.decisions] == [Action.DEMOTE] * 3
    assert [d.question for d in result.decisions] == [f"Was lap {i} faster than the rest?" for i in (1, 2, 3)]
    assert "Was lap 2 faster than the rest?" in result.message
    assert "You ran lap 2 faster." not in result.message
    # the corpus records the question actually put to the user
    assert [r["demoted_question"] for r in corpus.load(signal="catch")] == [
        f"Was lap {i} faster than the rest?" for i in (1, 2, 3)]


@pytest.mark.parametrize("bad", [
    None,                                   # missing
    "",                                     # empty
    "   ",                                  # blank
    "Was it " + "x" * MAX_QUESTION_CHARS + "?",  # over-long
    "You ran fast.",                        # not a question
    "Was it fast? Or slow?",                # two questions
    "Was it fast?\nReally?",                # two lines
    "Was it [[claim id=c1]] fast?",         # protocol leak
    42,                                     # not a string
])
def test_unusable_judge_question_falls_back_to_exactly_one_rewrite(tmp_path, bad):
    rw = _Rewriter()
    verdicts = _ungrounded(2)
    verdicts[0].question = bad
    verdicts[1].question = "Was lap 2 your quickest?"
    result = run_gate(_draft(2), _MEM, temperature=5, judge_fn=lambda c, s: verdicts,
                      rewrite_fn=rw, corpus=RegressionCorpus(tmp_path / "c"))
    assert rw.calls == ["c1"]
    assert [d.question for d in result.decisions] == ["Rewritten c1?", "Was lap 2 your quickest?"]


def test_judge_question_normalised_like_the_rewriter(tmp_path):
    rw = _Rewriter()
    result = run_gate(_draft(1), _MEM, temperature=5,
                      judge_fn=lambda c, s: _ungrounded(1, '  "Was lap 1 faster?"  '),
                      rewrite_fn=rw)
    assert rw.calls == [] and result.decisions[0].question == "Was lap 1 faster?"


def test_question_at_max_length_is_used(tmp_path):
    head = "Did you run "
    q = head + "x" * (MAX_QUESTION_CHARS - len(head) - 1) + "?"
    assert len(q) == MAX_QUESTION_CHARS
    rw = _Rewriter()
    result = run_gate(_draft(1), _MEM, temperature=5, judge_fn=lambda c, s: _ungrounded(1, q),
                      rewrite_fn=rw)
    assert rw.calls == [] and result.decisions[0].question == q


def test_no_verdict_fail_safe_still_rewrites_even_with_other_questions(tmp_path):
    rw = _Rewriter()
    verdicts = _ungrounded(2, "Was that lap faster?")[1:]   # judge dropped c1
    result = run_gate(_draft(2), _MEM, temperature=5, judge_fn=lambda c, s: verdicts,
                      rewrite_fn=rw)
    assert rw.calls == ["c1"]
    assert [(d.claim_id, d.action, d.question) for d in result.decisions] == [
        ("c1", Action.DEMOTE, "Rewritten c1?"), ("c2", Action.DEMOTE, "Was that lap faster?")]


def test_asserted_and_stated_claims_ignore_the_question(tmp_path):
    draft = ("[[claim id=c1 type=fact cite=M1]] You ran six laps.\n"
             "[[claim id=c2 type=interpretation conf=8]] This reads like a test.")
    verdicts = [
        Verdict("c1", ClaimType.FACT, True, False, "", grounded_by=["M1"], question="Six laps?"),
        Verdict("c2", ClaimType.INTERPRETATION, False, False, "", question="A test?"),
    ]
    rw = _Rewriter()
    result = run_gate(draft, _MEM, temperature=6, judge_fn=lambda c, s: verdicts, rewrite_fn=rw)
    assert rw.calls == []
    assert [d.action for d in result.decisions] == [Action.ASSERT, Action.STATE_AS_READ]
    assert [d.question for d in result.decisions] == [None, None]
    assert "Six laps?" not in result.message and "A test?" not in result.message


def _mixed_verdicts(with_questions):
    q = (lambda s: f"Did you mean point {s[:-1]}?") if with_questions else (lambda s: None)
    return [
        Verdict("c1", ClaimType.FACT, True, False, "", grounded_by=["M1"], question=q("A?")),
        Verdict("c2", ClaimType.FACT, False, False, "", question=q("B?")),
        Verdict("c3", ClaimType.FACT, True, False, "", grounded_by=["D1"], question=q("C?")),
        Verdict("c4", ClaimType.CONCEPTUAL, True, False, "", grounded_by=["D1"], question=q("D?")),
        Verdict("c5", ClaimType.CONCEPTUAL, False, False, "", question=q("E?")),
        Verdict("c6", ClaimType.INTERPRETATION, False, True, "", question=q("F?")),
        Verdict("c7", ClaimType.INTERPRETATION, False, False, "", question=q("G?")),
        Verdict("c8", ClaimType.INTERPRETATION, False, False, "", question=q("H?")),
    ]


def test_decisions_identical_with_and_without_judge_questions(tmp_path):
    draft = "\n".join([
        "[[claim id=c1 type=fact cite=M1]] a.", "[[claim id=c2 type=fact cite=M1]] b.",
        "[[claim id=c3 type=fact cite=D1]] c.", "[[claim id=c4 type=conceptual cite=D1]] d.",
        "[[claim id=c5 type=conceptual]] e.", "[[claim id=c6 type=interpretation conf=9]] f.",
        "[[claim id=c7 type=interpretation conf=7]] g.", "[[claim id=c8 type=interpretation conf=3]] h.",
    ])
    sources = _MEM + [Source(id="D1", tier=2, kind="doctrine", text="principle")]
    runs = {}
    for wq in (False, True):
        runs[wq] = run_gate(draft, sources, temperature=6,
                            judge_fn=lambda c, s, wq=wq: _mixed_verdicts(wq),
                            rewrite_fn=_Rewriter())
    actions = [(d.claim_id, d.action) for d in runs[True].decisions]
    assert actions == [(d.claim_id, d.action) for d in runs[False].decisions]
    assert actions == [
        ("c1", Action.ASSERT), ("c2", Action.DEMOTE), ("c3", Action.DEMOTE), ("c4", Action.ASSERT),
        ("c5", Action.DEMOTE), ("c6", Action.DEMOTE), ("c7", Action.STATE_AS_READ),
        ("c8", Action.DEMOTE),
    ]


def test_side_effects_keep_loop_order(tmp_path):
    from eval.grounding.validations import PendingValidations

    corpus = RegressionCorpus(tmp_path / "c")
    vals = PendingValidations(tmp_path / "v")
    draft = ("[[claim id=c1 type=fact cite=M1]] a.\n"
             "[[claim id=c2 type=interpretation conf=8]] b.\n"
             "[[claim id=c3 type=fact cite=M1]] c.")
    verdicts = [
        Verdict("c1", ClaimType.FACT, False, False, "", question="Was that lap faster?"),
        Verdict("c2", ClaimType.INTERPRETATION, False, False, ""),
        Verdict("c3", ClaimType.FACT, False, False, "", question=None),
    ]
    run_gate(draft, _MEM, temperature=6, judge_fn=lambda c, s: verdicts, rewrite_fn=_Rewriter(),
             corpus=corpus, validations=vals, thread_id="t1")
    assert [r["claim_id"] for r in corpus.load(signal="catch")] == ["c1", "c3"]
    assert [(i["claim_id"], i["question"]) for i in vals.list_open("t1")] == [
        ("c1", "Was that lap faster?"), ("c2", ""), ("c3", "Rewritten c3?")]


# ---- perf: claims= demoted= rewrites= on the enclosing gate_judge line ----


def _gate_line(fn):
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    log = logging.getLogger("coach.perf")
    log.addHandler(handler)
    try:
        with perf_step("gate_judge"):
            try:
                fn()
            except RuntimeError:
                pass
    finally:
        log.removeHandler(handler)
    lines = [r.getMessage() for r in records if "step=gate_judge" in r.getMessage()]
    assert len(lines) == 1
    return lines[0]


def test_gate_line_carries_claim_demotion_and_rewrite_counts():
    verdicts = _ungrounded(3, "Was it fast?")
    verdicts[2].question = None                     # one fallback rewrite
    verdicts.append(Verdict("c4", ClaimType.FACT, True, False, "", grounded_by=["M1"]))
    draft = _draft(3) + "\n[[claim id=c4 type=fact cite=M1]] You ran six laps."
    line = _gate_line(lambda: run_gate(draft, _MEM, temperature=5,
                                       judge_fn=lambda c, s: verdicts, rewrite_fn=_Rewriter()))
    assert line.endswith(" claims=4 demoted=3 rewrites=1 removed=0")


def test_gate_line_counts_with_no_claims():
    line = _gate_line(lambda: run_gate("Plain reply.", _MEM, temperature=5,
                                       judge_fn=lambda c, s: [], rewrite_fn=_Rewriter()))
    assert line.endswith(" claims=0 demoted=0 rewrites=0 removed=0")


def test_gate_line_counts_when_the_gate_fails():
    def boom(claims, sources):
        raise RuntimeError("judge down")

    line = _gate_line(lambda: run_gate(_draft(2), _MEM, temperature=5, judge_fn=boom,
                                       rewrite_fn=_Rewriter()))
    assert line.endswith(" claims=2 demoted=0 rewrites=0 removed=0")


def test_gate_line_counts_through_a_worker_thread():
    # Production runs maybe_gate via asyncio.to_thread inside the gate_judge step.
    import asyncio

    async def turn():
        with perf_step("gate_judge"):
            await asyncio.to_thread(run_gate, _draft(2), _MEM, temperature=5,
                                    judge_fn=lambda c, s: _ungrounded(2), rewrite_fn=_Rewriter())

    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    logging.getLogger("coach.perf").addHandler(handler)
    try:
        asyncio.run(turn())
    finally:
        logging.getLogger("coach.perf").removeHandler(handler)
    lines = [r.getMessage() for r in records if "step=gate_judge" in r.getMessage()]
    assert len(lines) == 1 and lines[0].endswith(" claims=2 demoted=2 rewrites=2 removed=0")


# ---- review fixes: repeated ids, stricter questions, grounded-fact fallback --


def test_repeated_claim_id_sends_the_whole_draft_to_the_rewriter(tmp_path):
    # Two demoted claims share id c1, the judge wrote a question line for each
    # (the parser keeps the first). The second claim gets an id of its own. A repeated
    # id makes the draft's ids unsafe: no claim of the draft takes a judge
    # question, c2 included, and each gets its own rewrite, as before the judge
    # wrote questions.
    from eval.grounding.judge import judge_claims
    import eval.grounding.judge as gj
    import json

    draft = ("[[claim id=c1 type=fact cite=M1]] You ran lap 3 faster.\n"
             "[[claim id=c1 type=fact cite=M1]] You skipped the warm-up.\n"
             "[[claim id=c2 type=fact cite=M1]] You ran six laps.")
    reply = json.dumps({"verdicts": [
        {"claim_id": "c1", "derived_type": "fact", "grounded": False, "grounded_by": [],
         "contradicts": False, "rationale": ""},
        {"claim_id": "c1", "derived_type": "fact", "grounded": False, "grounded_by": [],
         "contradicts": False, "rationale": ""},
        {"claim_id": "c2", "derived_type": "fact", "grounded": False, "grounded_by": [],
         "contradicts": False, "rationale": ""},
    ]}) + ("\nQUESTIONS:\nc1: Was lap 3 your fastest one?\nc1: Did you skip the warm-up?\n"
           "c2: How many laps did you run?\n")
    orig = gj.call_llm
    gj.call_llm = lambda **kw: reply
    try:
        class Rw:
            calls = []

            def __call__(self, claim, sources):
                self.calls.append(claim.text)
                return f"Rewrite of: {claim.text[:-1]}?"
        rw = Rw()
        result = run_gate(draft, _MEM, temperature=5, judge_fn=judge_claims, rewrite_fn=rw)
    finally:
        gj.call_llm = orig
    assert rw.calls == ["You ran lap 3 faster.", "You skipped the warm-up.", "You ran six laps."]
    assert [(d.claim_id, d.question) for d in result.decisions] == [
        ("c1", "Rewrite of: You ran lap 3 faster?"),
        ("c1-2", "Rewrite of: You skipped the warm-up?"),
        ("c2", "Rewrite of: You ran six laps?"),
    ]


@pytest.mark.parametrize("bad", [
    "?",
    "N/A?",
    "Is M1 right that you are burned out?",
    "Is this about your boss (see D3)?",
    "Is the claim grounded in the sources?",
    "Are you <i>tired</i>?",
    "Does the source say you ran?",
    "What is the verdict on your run?",
    "Was that S1 lap hard?",
])
def test_question_that_talks_about_the_judging_falls_back(tmp_path, bad):
    rw = _Rewriter()
    result = run_gate(_draft(1), _MEM, temperature=5, judge_fn=lambda c, s: _ungrounded(1, bad),
                      rewrite_fn=rw)
    assert rw.calls == ["c1"] and result.decisions[0].question == "Rewritten c1?"


@pytest.mark.parametrize("good", [
    "Was it hard?",
    "Fast run?",                             # two words, the minimum since the 2026-12-06 review
    "Did the Monday session feel heavy?",
    "¿Te costó la última vuelta?",           # Spanish claim, Spanish question
    "Did three laps feel easier?",
])
def test_plain_user_questions_are_used(good):
    from eval.grounding.gate import usable_question

    assert usable_question(good) == good


def test_grounded_fact_demoted_without_question_falls_back(tmp_path):
    # Typed mode: the judge says grounded, but only by doctrine, so decide demotes
    # the fact. The judge wrote no question for it (grounded) -> one rewrite.
    draft = ("[[claim id=c1 type=fact cite=D1]] You always fade in the last lap.\n"
             "[[claim id=c2 type=interpretation conf=3]] This reads like fatigue.")
    sources = _MEM + [Source(id="D1", tier=2, kind="doctrine", text="fatigue principle")]
    verdicts = [
        Verdict("c1", ClaimType.FACT, True, False, "", grounded_by=["D1"], question=None),
        Verdict("c2", ClaimType.INTERPRETATION, False, False, "",
                question="Could this be fatigue more than pacing?"),
    ]
    rw = _Rewriter()
    result = run_gate(draft, sources, temperature=6, judge_fn=lambda c, s: verdicts, rewrite_fn=rw)
    assert [d.action for d in result.decisions] == [Action.DEMOTE, Action.DEMOTE]
    assert rw.calls == ["c1"]
    assert [d.question for d in result.decisions] == [
        "Rewritten c1?", "Could this be fatigue more than pacing?"]


def test_source_id_rule_also_rejects_a_road_name():
    # Known over-rejection, accepted: anything shaped like a source id falls
    # back to the rewriter, which is the old behaviour, never a worse reply.
    from eval.grounding.gate import usable_question

    assert usable_question("Was the M25 detour planned?") is None


# ---- follow-up review of PR #204: fewer needless rewrites, no looser leaks ---


@pytest.mark.parametrize("raw, used", [
    ("¿Qué sentiste?", "¿Qué sentiste?"),                     # two words
    ("Fast run?", "Fast run?"),                               # two words
    ("What helps you feel grounded right now?",
     "What helps you feel grounded right now?"),              # "grounded" is a coaching word
    ("**¿Te dolió mucho?**", "¿Te dolió mucho?"),             # bold stripped
    ("“Was it hard?”", "Was it hard?"),             # curly double quotes stripped
    ("‘Was it hard?’", "Was it hard?"),             # curly single quotes stripped
    ("«¿Te dolió mucho?»", "¿Te dolió mucho?"),     # guillemets stripped
    ("(Did you rest on Sunday?)", "Did you rest on Sunday?"),  # parentheses stripped
    ('"**¿Te dolió mucho?**"', "¿Te dolió mucho?"),           # straight quotes, then one layer
])
def test_wrapped_and_short_questions_are_used(raw, used):
    from eval.grounding.gate import usable_question

    assert usable_question(raw) == used


@pytest.mark.parametrize("bad", [
    "?",                                     # no word
    "N/A?",                                  # one token
    "**?**",                                 # wrapped, still no word
    "«N/A?»",                      # wrapped, still one token
    "¿Sí?",                                  # one word
    "**Is the claim true?**",                # leak inside the stripped wrapper
    "(Is M1 right about you?)",              # source id inside the stripped wrapper
    "“Does the source say you ran?”",
    "«What is the verdict on your run?»",
    "**Are you <i>tired</i>?**",             # markup inside the stripped wrapper
    "Are the claims about you true?",        # plural judging word
    "Do the sources say you ran?",
    "**“Was it hard?”**",          # two layers: only one is stripped
])
def test_short_or_leaking_questions_are_still_rejected(bad):
    from eval.grounding.gate import usable_question

    assert usable_question(bad) is None


def test_grounded_fact_demoted_ignores_a_judge_question_written_anyway(tmp_path):
    # The prompt asks for no line for a grounded fact. If the judge writes one
    # anyway and decide demotes the fact (typed mode, doctrine only), the line is
    # not shown: the rewriter writes the question, as decisions.md says.
    draft = "[[claim id=c1 type=fact cite=D1]] You always fade in the last lap."
    sources = _MEM + [Source(id="D1", tier=2, kind="doctrine", text="fatigue principle")]
    verdicts = [Verdict("c1", ClaimType.FACT, True, False, "", grounded_by=["D1"],
                        question="Do you fade in the last lap?")]
    rw = _Rewriter()
    result = run_gate(draft, sources, temperature=6, judge_fn=lambda c, s: verdicts, rewrite_fn=rw)
    assert result.decisions[0].action is Action.DEMOTE
    assert rw.calls == ["c1"]
    assert result.decisions[0].question == "Rewritten c1?"
    assert "Do you fade in the last lap?" not in result.message


def test_grounded_conceptual_demoted_ignores_a_judge_question_written_anyway(tmp_path):
    # Same rule for a grounded conceptual claim decide still demotes (typed mode,
    # grounded=true but no grounded_by).
    draft = "[[claim id=c1 type=conceptual cite=D1]] Fatigue shows first in form."
    sources = _MEM + [Source(id="D1", tier=2, kind="doctrine", text="fatigue principle")]
    verdicts = [Verdict("c1", ClaimType.CONCEPTUAL, True, False, "", grounded_by=[],
                        question="Does your form go first when you tire?")]
    rw = _Rewriter()
    result = run_gate(draft, sources, temperature=6, judge_fn=lambda c, s: verdicts, rewrite_fn=rw)
    assert result.decisions[0].action is Action.DEMOTE
    assert rw.calls == ["c1"]


@pytest.mark.parametrize("cid", ["c1:a", "c1|a", "c 1", "c1>", "c1é", "",
                                 "c1:", "c1|", "c1.", "-c1", "_c1", "<c1>"])
def test_unsafe_claim_id_never_takes_a_judge_question(monkeypatch, cid):
    # Even if a verdict carries a question, a claim id with a character outside
    # [A-Za-z0-9_.-], or not beginning and ending with a letter or digit, goes to
    # the rewriter: its question line cannot be filed safely.
    from eval.grounding.types import Claim

    claim = Claim(id=cid, type=ClaimType.FACT, text="You quit your job in March.", cites=["M1"])
    import eval.grounding.gate as gate_mod

    verdicts = [Verdict(cid, ClaimType.FACT, False, False, "",
                        question="Did you quit your job in March?")]
    rw = _Rewriter()
    monkeypatch.setattr(gate_mod, "parse_draft", lambda draft: ([claim], "", 0))
    result = run_gate("ignored", _MEM, temperature=5, judge_fn=lambda c, s: verdicts,
                      rewrite_fn=rw)
    assert rw.calls == [cid]
    assert result.decisions[0].question == f"Rewritten {cid}?"


def test_colon_claim_id_end_to_end_through_the_real_parser(monkeypatch):
    # The review's draft: ids c1:a and c1. Before PR 210, c1 took
    # "a: Did you quit your job in March?". Now c1:a makes the draft's ids unsafe:
    # both claims go to the rewriter and no judge question is shown.
    import json

    import eval.grounding.judge as gj
    from eval.grounding.judge import judge_claims

    draft = ("[[claim id=c1:a type=fact cite=M1]] You quit your job in March.\n"
             "[[claim id=c1 type=fact cite=M1]] You moved to Madrid.")
    reply = json.dumps({"verdicts": [
        {"claim_id": "c1:a", "derived_type": "fact", "grounded": False, "grounded_by": [],
         "contradicts": False, "rationale": ""},
        {"claim_id": "c1", "derived_type": "fact", "grounded": False, "grounded_by": [],
         "contradicts": False, "rationale": ""},
    ]}) + "\nQUESTIONS:\nc1:a: Did you quit your job in March?\nc1: Did you move to Madrid?\n"
    monkeypatch.setattr(gj, "call_llm", lambda **kw: reply)
    rw = _Rewriter()
    result = run_gate(draft, _MEM, temperature=5, judge_fn=judge_claims, rewrite_fn=rw)
    assert rw.calls == ["c1:a", "c1"]
    assert [(d.claim_id, d.question) for d in result.decisions] == [
        ("c1:a", "Rewritten c1:a?"), ("c1", "Rewritten c1?")]


# ---- review of PR #212: wrapped ids, id-shaped openings, clean pairs, sources --


_JOB_Q = "What led you to leave your job?"
_MADRID_Q = "Did moving to Madrid change things for you?"


@pytest.mark.parametrize("wrapped_id, wrapped_line", [
    ("<c1>", "<c1>: " + _MADRID_Q),
    ("**c1**", "**c1**: " + _MADRID_Q),
    ("[c1", "[c1]: " + _MADRID_Q),
])
@pytest.mark.parametrize("wrapped_first", [True, False])
def test_ids_equal_after_unwrapping_never_take_a_judge_question(
        monkeypatch, wrapped_id, wrapped_line, wrapped_first):
    # Draft ids c1 and <c1> (or **c1**, [c1): the parser strips the wrapper, so
    # the line for <c1> is filed under c1. Neither may take a judge question.
    import json

    import eval.grounding.judge as gj
    from eval.grounding.judge import judge_claims

    draft = (f"[[claim id=c1 type=fact cite=M1]] You left your job.\n"
             f"[[claim id={wrapped_id} type=fact cite=M1]] Moving to Madrid changed things.")
    lines = [wrapped_line, "c1: " + _JOB_Q]
    if not wrapped_first:
        lines.reverse()
    reply = json.dumps({"verdicts": [
        {"claim_id": cid, "derived_type": "fact", "grounded": False, "grounded_by": [],
         "contradicts": False, "rationale": ""} for cid in ("c1", wrapped_id)]}
    ) + "\nQUESTIONS:\n" + "\n".join(lines) + "\n"
    monkeypatch.setattr(gj, "call_llm", lambda **kw: reply)
    rw = _Rewriter()
    result = run_gate(draft, _MEM, temperature=5, judge_fn=judge_claims, rewrite_fn=rw)
    assert rw.calls == ["c1", wrapped_id]
    assert [d.question for d in result.decisions] == ["Rewritten c1?", f"Rewritten {wrapped_id}?"]
    assert _MADRID_Q not in result.message and _JOB_Q not in result.message


@pytest.mark.parametrize("ids, safe", [
    (["c1", "c2", "c3"], True),
    (["c1"], True),
    ([], True),
    (["a.b-c_d", "X9", "7"], True),
    (["c1", "c1:"], False),
    (["c1", "c1|"], False),
    (["c1", "<c1>"], False),
    (["c1", "**c1**"], False),
    (["c1", "[c1"], False),
    (["c1", "c1"], False),       # repeated
    (["c1", "C1"], False),       # equal ignoring case
    (["c1", "c2", "c1:a"], False),
    (["c1", "c2", "c3."], False),
    (["c1", "c2", "_c3"], False),
    (["c1", "c2", "c 3"], False),
    (["c1", "c2", "c3é"], False),
    (["c1", ""], False),
])
def test_draft_ids_take_judge_questions(ids, safe):
    from eval.grounding.gate import draft_ids_take_judge_questions

    assert draft_ids_take_judge_questions(ids) is safe


@pytest.mark.parametrize("other_id", ["c1:", "c1|"])
@pytest.mark.parametrize("other_first", [True, False])
def test_id_with_a_trailing_separator_sends_the_draft_to_the_rewriter(
        monkeypatch, other_id, other_first):
    # Second review of PR 212: draft ids c1 and "c1:" (or "c1|"). The line
    # written for "c1:" is filed under c1 (its leftover separator is stripped),
    # so neither line may be shown: both claims are rewritten, in both orders.
    import json

    import eval.grounding.judge as gj
    from eval.grounding.judge import judge_claims

    other_q = f"Was it hard for you {other_id}?"
    own_q = "Was it hard for you c1?"
    draft = (f"[[claim id=c1 type=fact cite=M1]] It was hard for you.\n"
             f"[[claim id={other_id} type=fact cite=M1]] It was hard for you too.")
    lines = [f"{other_id} : {other_q}", f"c1: {own_q}"]
    if not other_first:
        lines.reverse()
    reply = json.dumps({"verdicts": [
        {"claim_id": cid, "derived_type": "fact", "grounded": False, "grounded_by": [],
         "contradicts": False, "rationale": ""} for cid in ("c1", other_id)]}
    ) + "\nQUESTIONS:\n" + "\n".join(lines) + "\n"
    monkeypatch.setattr(gj, "call_llm", lambda **kw: reply)
    rw = _Rewriter()
    result = run_gate(draft, _MEM, temperature=5, judge_fn=judge_claims, rewrite_fn=rw)
    assert [d.claim_id for d in result.decisions] == ["c1", other_id]
    assert rw.calls == ["c1", other_id]
    assert [d.question for d in result.decisions] == ["Rewritten c1?", f"Rewritten {other_id}?"]
    assert "Was it hard" not in result.message


def _three_claims(third_id):
    return "\n".join([
        "[[claim id=c1 type=fact cite=M1]] You ran lap 1 faster.",
        "[[claim id=c2 type=fact cite=M1]] You ran lap 2 faster.",
        f"[[claim id={third_id} type=fact cite=M1]] You ran lap 3 faster.",
    ])


def _questions_for(ids):
    return lambda c, s: [Verdict(cid, ClaimType.FACT, False, False, "",
                                 question=f"Was lap {n} hard for you?")
                         for n, cid in enumerate(ids, start=1)]


@pytest.mark.parametrize("third_id, judged_as", [("c3:", "c3:"), ("c3>", "c3>"), ("C1", "C1-2"), ("c1", "c1-2")])
def test_one_unsafe_id_among_safe_ones_no_judge_question_for_any_claim(third_id, judged_as):
    rw = _Rewriter()
    result = run_gate(_three_claims(third_id), _MEM, temperature=5,
                      judge_fn=_questions_for(["c1", "c2", judged_as]), rewrite_fn=rw)
    assert rw.calls == ["c1", "c2", judged_as]
    assert "hard for you" not in result.message


def test_normal_draft_uses_the_judge_questions():
    rw = _Rewriter()
    result = run_gate(_three_claims("c3"), _MEM, temperature=5,
                      judge_fn=_questions_for(["c1", "c2", "c3"]), rewrite_fn=rw)
    assert rw.calls == []
    assert [d.question for d in result.decisions] == [
        "Was lap 1 hard for you?", "Was lap 2 hard for you?", "Was lap 3 hard for you?"]


@pytest.mark.parametrize("q, used", [
    ("[c2] Did you rest?", False),
    ("C2: Did you rest?", False),
    ("c2 Did you rest?", False),
    ("c2. Did you rest?", False),
    ("Honestly: did you rest?", True),
    ("Sobre c2: ¿descansaste?", True),
])
def test_question_whose_first_word_is_a_claim_id_is_rejected(q, used):
    from eval.grounding.gate import usable_question

    assert (usable_question(q, claim_ids=["c1", "c2"]) == q) is used
    assert (usable_question(q, claim_ids=["c1", "c2"]) is None) is (not used)
    rw = _Rewriter()
    draft = ("[[claim id=c1 type=fact cite=M1]] You rested.\n"
             "[[claim id=c2 type=fact cite=M1]] You ran six laps.")
    verdicts = [Verdict("c1", ClaimType.FACT, False, False, "", question=q),
                Verdict("c2", ClaimType.FACT, False, False, "", question="How many laps did you run?")]
    result = run_gate(draft, _MEM, temperature=5, judge_fn=lambda c, s: verdicts, rewrite_fn=rw)
    assert rw.calls == ([] if used else ["c1"])
    assert result.decisions[0].question == (q if used else "Rewritten c1?")


_IDS_DRAFT = "\n".join([
    "[[claim id=c1 type=fact cite=M1]] You ran lap 1 faster.",
    "[[claim id=c2 type=fact cite=M1]] You ran lap 2 faster.",
    "[[claim id=c10 type=fact cite=M1]] You ran lap 10 faster.",
    "[[claim id=x type=fact cite=M1]] You ran lap x faster.",
])


@pytest.mark.parametrize("bad", [
    "c2: really?",
    "c10 — Was it?",
    "c10 – Was it?",
    "x: q?",
    "c2 | really now?",
    "**c2**: really now?",
    "<c10>: Was it hard?",
    "c1: Was it hard?",
])
def test_question_opening_with_a_draft_claim_id_falls_back(bad):
    rw = _Rewriter()
    verdicts = [Verdict(cid, ClaimType.FACT, False, False, "",
                        question=bad if cid == "c1" else "Was that lap hard?")
                for cid in ("c1", "c2", "c10", "x")]
    result = run_gate(_IDS_DRAFT, _MEM, temperature=5, judge_fn=lambda c, s: verdicts,
                      rewrite_fn=rw)
    assert rw.calls == ["c1"]
    assert result.decisions[0].question == "Rewritten c1?"


@pytest.mark.parametrize("good", [
    "Madrid: did it help you settle?",     # not a draft id
    "c3: was that the hard part?",         # not a draft id of this draft
    "Was c10 the lap that hurt?",          # an id not at the start
])
def test_question_opening_with_a_non_id_token_is_used(good):
    rw = _Rewriter()
    verdicts = [Verdict(cid, ClaimType.FACT, False, False, "",
                        question=good if cid == "c1" else "Was that lap hard?")
                for cid in ("c1", "c2", "c10", "x")]
    result = run_gate(_IDS_DRAFT, _MEM, temperature=5, judge_fn=lambda c, s: verdicts,
                      rewrite_fn=rw)
    assert rw.calls == []
    assert result.decisions[0].question == good


def test_parsed_line_whose_question_opens_with_an_id_is_rejected_by_the_gate(monkeypatch):
    # "c1 — c10 — Was it?" is filed under c1 by the parser; the gate rejects it.
    import json

    import eval.grounding.judge as gj
    from eval.grounding.judge import judge_claims

    draft = ("[[claim id=c1 type=fact cite=M1]] You ran lap 1 faster.\n"
             "[[claim id=c10 type=fact cite=M1]] You ran lap 10 faster.")
    reply = json.dumps({"verdicts": [
        {"claim_id": cid, "derived_type": "fact", "grounded": False, "grounded_by": [],
         "contradicts": False, "rationale": ""} for cid in ("c1", "c10")]}
    ) + "\nQUESTIONS:\nc1 — c10 — Was it?\nc10: Was lap 10 your fastest?\n"
    monkeypatch.setattr(gj, "call_llm", lambda **kw: reply)
    rw = _Rewriter()
    result = run_gate(draft, _MEM, temperature=5, judge_fn=judge_claims, rewrite_fn=rw)
    assert rw.calls == ["c1"]
    assert [d.question for d in result.decisions] == ["Rewritten c1?", "Was lap 10 your fastest?"]


@pytest.mark.parametrize("raw, used", [
    ("**Is it** fine?**", None),                 # not one clean pair: checked as is
    ("(Is it) fine (now?)", None),               # not one clean pair: checked as is
    ("‘Didn’t it hurt?’", "Didn’t it hurt?"),  # apostrophe is not a closing quote
    ("“Was it” hard “now?”", None),
    ("— Did you quit?", "Did you quit?"),   # leading separator removed
    ("- Did you quit?", "Did you quit?"),
])
def test_unwrap_takes_one_clean_outer_pair_only(raw, used):
    from eval.grounding.gate import usable_question

    assert usable_question(raw) == used


@pytest.mark.parametrize("q, source_ids, used", [
    ("¿Cuántos m2 tiene tu piso?", ["M1"], True),         # m2 is square metres here
    ("¿Cuántos m2 tiene tu piso?", ["M1", "M2"], False),  # ... unless M2 was a source
    ("Is M1 right?", [], False),                          # upper case: always
    ("Is M1 right?", ["M1"], False),
    ("Was the M25 detour planned?", [], False),           # upper case: always (as on main)
    ("Is m1 right that you are burned out?", ["M1"], False),
    # M1 is in the judge's system prompt (its grounded_by example) on every
    # call, so "m1" counts even when the draft had no M1 source
    ("Is m1 right that you are burned out?", ["D1"], False),
    ("Is m1 right that you are burned out?", [], False),
    ("Was that m3 talk useful?", ["D1"], True),
    ("Was that d3 rule hard on you?", ["M1", "D3"], False),
    ("Was that d3 rule hard on you?", ["M1"], True),
    ("Did s1 say you ran?", ["S1"], False),
    ("Did s1 say you ran?", [], True),
])
def test_source_id_rule_upper_case_always_lower_case_only_if_a_source(q, source_ids, used):
    from eval.grounding.gate import usable_question

    assert (usable_question(q, source_ids=source_ids) == q) is used
    assert (usable_question(q, source_ids=source_ids) is None) is (not used)


def test_lower_case_source_id_of_this_draft_falls_back_in_the_gate():
    rw = _Rewriter()
    result = run_gate(_draft(2), _MEM, temperature=5,
                      judge_fn=lambda c, s: _ungrounded(2, lambda i: (
                          "Is m1 right that you are burned out?" if i == 1
                          else "¿Cuántos m2 tiene tu piso?")),
                      rewrite_fn=rw)
    assert rw.calls == ["c1"]
    assert [d.question for d in result.decisions] == ["Rewritten c1?", "¿Cuántos m2 tiene tu piso?"]


def test_prompt_example_id_m1_is_rejected_on_a_doctrine_only_turn():
    # A doctrine-only turn: the only source is D1, but the judge's system prompt
    # shows M1 on every call, so "m1" in a question leaks the judge's input.
    from eval.grounding.gate import PROMPT_SOURCE_IDS

    assert "M1" in PROMPT_SOURCE_IDS
    draft = ("[[claim id=c1 type=interpretation]] You are burned out.\n"
             "[[claim id=c2 type=interpretation]] You fade late.")
    sources = [Source(id="D1", tier=2, kind="doctrine", text="fatigue principle")]
    verdicts = [
        Verdict("c1", ClaimType.INTERPRETATION, False, True, "",
                question="Is m1 right that you are burned out?"),
        Verdict("c2", ClaimType.INTERPRETATION, False, True, "",
                question="Do you fade late in a session?"),
    ]
    rw = _Rewriter()
    result = run_gate(draft, sources, temperature=6, judge_fn=lambda c, s: verdicts, rewrite_fn=rw)
    assert [d.action for d in result.decisions] == [Action.DEMOTE, Action.DEMOTE]
    assert rw.calls == ["c1"]
    assert [d.question for d in result.decisions] == ["Rewritten c1?", "Do you fade late in a session?"]


def test_grounded_and_contradicted_fact_uses_the_judge_question():
    # The prompt asks for a question for every contradicted claim, grounded or
    # not. decide demotes this fact (typed mode, doctrine only): the judge's
    # question is used, no rewrite.
    draft = "[[claim id=c1 type=fact cite=D1]] You always fade in the last lap."
    sources = _MEM + [Source(id="D1", tier=2, kind="doctrine", text="fatigue principle")]
    verdicts = [Verdict("c1", ClaimType.FACT, True, True, "", grounded_by=["D1"],
                        question="Do you fade in the last lap?")]
    rw = _Rewriter()
    result = run_gate(draft, sources, temperature=6, judge_fn=lambda c, s: verdicts, rewrite_fn=rw)
    assert result.decisions[0].action is Action.DEMOTE
    assert rw.calls == []
    assert result.decisions[0].question == "Do you fade in the last lap?"


def test_lower_case_cite_id_not_among_the_sources_is_still_rejected():
    # The judge prompt shows each claim's cite list ("cites=M7"), even when M7 is
    # not a source: "m7" in the question leaks it and must fall back.
    draft = ("[[claim id=c1 type=fact cite=M7]] You are burned out.\n"
             "[[claim id=c2 type=fact cite=M1]] You ran six laps.")
    verdicts = [
        Verdict("c1", ClaimType.FACT, False, False, "", question="Is m7 right about you?"),
        Verdict("c2", ClaimType.FACT, False, False, "", question="¿Cuántos m2 tiene tu piso?"),
    ]
    rw = _Rewriter()
    result = run_gate(draft, _MEM, temperature=5, judge_fn=lambda c, s: verdicts, rewrite_fn=rw)
    assert rw.calls == ["c1"]
    assert [d.question for d in result.decisions] == ["Rewritten c1?", "¿Cuántos m2 tiene tu piso?"]

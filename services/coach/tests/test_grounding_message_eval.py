"""Counts, options and case file of eval/grounding/message_eval.py. Fake judge, no network."""
from __future__ import annotations

import ast
from dataclasses import replace
from pathlib import Path

import pytest

from eval.grounding import message_eval
from eval.grounding.message_eval import evaluate, format_report, load_cases, run_case
from eval.grounding.judge import AllCallsFailed, Verdicts, _fmt_sources
from eval.grounding.segmenter import segment
from eval.grounding.types import Action, ClaimType, Source, Verdict
from eval.llm import LLMError

M0 = Source(id="M0", tier=1, kind="user_message", text="I ran 8 km.")
M11 = Source(id="M11", tier=1, kind="earlier_user_message", text="I ran 5 km.")
M1 = Source(id="M1", tier=1, kind="memory", text="Runs in the morning.")
D1 = Source(id="D1", tier=2, kind="doctrine", text="Slow is smooth.")


def _case(draft: str, expect: dict, sources=(M0, M1), cid="t") -> dict:
    return {"id": cid, "type": 1, "sources": list(sources), "draft": draft, "expect": expect}


def _fact(cid, by=()):
    return Verdict(cid, ClaimType.FACT, grounded=bool(by), contradicts=False,
                   rationale=f"why {cid}", grounded_by=list(by))


def _read(cid, contradicts=False):
    return Verdict(cid, ClaimType.INTERPRETATION, grounded=False, contradicts=contradicts, rationale="")


def _judge(*verdicts):
    return lambda claims, sources: list(verdicts)


def _rewrite(claim, sources):
    return "Is that so?"


def _run(case, *verdicts, **kw):
    return run_case(case, temperature=5, judge_fn=_judge(*verdicts), rewrite_fn=_rewrite, **kw)


def test_expected_outcomes_are_counted_and_are_no_miss():
    case = _case(
        "[[claim id=c1 type=fact cite=M0]] A.\n[[claim id=c2 type=fact cite=M0]] B.\n"
        "[[claim id=c3 type=interpretation conf=8]] C.",
        {"c1": "assert", "c2": "demote", "c3": "state_as_read"},
    )
    run = _run(case, _fact("c1", ["M0"]), _fact("c2"), _read("c3"))
    assert dict(run["counts"]) == {"judged": 3, "accepted": 1, "demoted": 1, "read": 1, "rewrites": 1}
    assert run["misses"] == [] and run["errors"] == []


def test_false_accept_carries_the_verdict():
    case = _case("[[claim id=c1 type=fact cite=M0]] A.", {"c1": "demote"})
    run = _run(case, _fact("c1", ["M0"]))
    assert run["counts"]["false_accepts"] == 1 and run["counts"]["accepted"] == 1
    assert run["counts"]["false_demotions"] == 0
    (miss,) = run["misses"]
    assert (miss["claim_id"], miss["expected"], miss["got"]) == ("c1", "demote", "assert")
    assert miss["verdict"] == {"derived_type": "fact", "grounded": True, "grounded_by": ["M0"],
                               "contradicts": False, "rationale": "why c1"}


@pytest.mark.parametrize("expected", ["assert", "state_as_read"])
def test_false_demotion_of_a_fact_or_a_read(expected):
    case = _case("[[claim id=c1 type=interpretation conf=9]] A.", {"c1": expected})
    run = _run(case, _read("c1", contradicts=True))
    assert run["counts"]["false_demotions"] == 1 and run["counts"]["demoted"] == 1
    assert run["counts"]["false_accepts"] == 0


@pytest.mark.parametrize("expected, verdict, column", [
    ("demote", _read("c1"), "read"),
    ("assert", _read("c1"), "read"),
    ("state_as_read", _fact("c1", ["M0"]), "accepted"),
])
def test_any_other_difference_is_a_miss_but_neither_false_accept_nor_false_demotion(expected, verdict, column):
    run = _run(_case("[[claim id=c1 type=interpretation conf=9]] A.", {"c1": expected}), verdict)
    assert run["counts"]["other_misses"] == 1 and run["counts"][column] == 1
    assert run["counts"]["false_accepts"] == run["counts"]["false_demotions"] == 0


def test_a_claim_the_judge_skipped_is_demoted_with_no_verdict():
    run = _run(_case("[[claim id=c1 type=fact cite=M0]] A.", {"c1": "assert"}))
    assert run["counts"]["false_demotions"] == 1
    assert run["misses"][0]["verdict"] is None


@pytest.mark.parametrize("error", [LLMError("timeout"), ValueError("judge returned no JSON object")])
def test_a_failed_judge_call_is_counted_apart_and_the_run_goes_on(error):
    good = _case("[[claim id=c1 type=fact cite=M0]] Good.", {"c1": "assert"}, cid="good")
    bad = _case("[[claim id=c1 type=fact cite=M0]] Bad.", {"c1": "assert"}, cid="bad")

    def judge(claims, sources):
        if claims[0].text == "Bad.":
            raise error
        return [_fact("c1", ["M0"])]

    report = evaluate([bad, good], temperature=5, repeat=2, workers=2, judge_fn=judge, rewrite_fn=_rewrite)
    bad_row, good_row = report["cases"]
    assert dict(bad_row["counts"]) == {"failed_judge": 2}
    assert dict(good_row["counts"]) == {"judged": 2, "accepted": 2}
    assert dict(report["total"]) == {"failed_judge": 2, "judged": 2, "accepted": 2}
    assert str(error) in format_report(report)


def test_one_failed_call_of_two_is_counted_and_only_its_claims_are_missing():
    """Not false demotions: nobody judged them."""
    def judge(claims, sources):
        return Verdicts([_fact("c1", ["M0"])], [(["c2"], LLMError("timeout"))])

    run = run_case(_case("[[claim id=c1 type=fact cite=M0]] A.\n[[claim id=c2 type=fact cite=M0]] B.",
                         {"c1": "assert", "c2": "assert"}), temperature=5, judge_fn=judge, rewrite_fn=_rewrite)
    assert dict(run["counts"]) == {"failed_judge": 1, "judged": 1, "accepted": 1}
    assert run["misses"] == [] and run["errors"] == ["judge: LLMError: timeout"]


def test_two_failed_calls_of_two_count_as_two():
    def judge(claims, sources):
        raise AllCallsFailed([LLMError("timeout"), ValueError("no JSON")])

    run = run_case(_case("[[claim id=c1 type=fact cite=M0]] A.", {"c1": "assert"}), temperature=5,
                   judge_fn=judge, rewrite_fn=_rewrite)
    assert dict(run["counts"]) == {"failed_judge": 2}
    assert run["errors"] == ["judge: LLMError: timeout", "judge: ValueError: no JSON"]


def test_a_bug_next_to_a_failed_call_still_stops_the_run():
    def judge(claims, sources):
        return Verdicts([_fact("c1", ["M0"])], [(["c2"], LLMError("timeout"))])

    with pytest.raises(AttributeError):
        run_case({**_case("[[claim id=c1 type=fact cite=M0]] A.", {"c1": "assert"}), "sources": [M0, None]},
                 temperature=5, judge_fn=judge, rewrite_fn=_rewrite)


def test_rejected_claims_that_list_a_source_are_counted_by_type():
    odd = replace(_fact("c1", ["M0"]), grounded=False)
    general = Verdict("c2", ClaimType.CONCEPTUAL, grounded=False, contradicts=False, rationale="", grounded_by=["D1"])
    case = _case("[[claim id=c1 type=fact cite=M0]] A.\n[[claim id=c2 type=conceptual cite=D1]] B.",
                 {"c1": "demote", "c2": "assert"}, sources=(M0, D1))
    report = evaluate([case], temperature=5, repeat=2, workers=1, judge_fn=_judge(odd, general), rewrite_fn=_rewrite)
    assert report["total"]["false_accepts"] == report["total"]["false_demotions"] == 0
    assert "list a source all the same: 2 facts, 2 general" in format_report(report)


def test_a_failed_rewrite_is_counted_apart_and_keeps_the_decision():
    def rewrite(claim, sources):
        raise LLMError("timeout")

    run = run_case(_case("[[claim id=c1 type=fact cite=M0]] A.", {"c1": "demote"}), temperature=5,
                   judge_fn=_judge(_fact("c1")), rewrite_fn=rewrite)
    assert dict(run["counts"]) == {"judged": 1, "demoted": 1, "rewrites": 1, "failed_rewrite": 1}


def test_a_long_error_is_cut_but_keeps_its_cause():
    def judge(claims, sources):
        raise LLMError("call failed: " + "prompt " * 1000 + "timed out after 60.0 seconds")

    run = run_case(_case("[[claim id=c1 type=fact cite=M0]] A.", {"c1": "assert"}), temperature=5,
                   judge_fn=judge, rewrite_fn=_rewrite)
    (error,) = run["errors"]
    assert len(error) < 350 and "LLMError" in error and error.endswith("timed out after 60.0 seconds")


def test_an_error_that_is_not_the_judge_stops_the_run():
    with pytest.raises(KeyError):  # no expected action for c1
        _run(_case("[[claim id=c1 type=fact cite=M0]] A.", {}), _fact("c1", ["M0"]))


@pytest.mark.parametrize("drop, ids", [
    (set(), ["M0", "M11", "M1", "D1"]), ({"user_message"}, ["M11", "M1", "D1"]),
    ({"earlier_user_message"}, ["M0", "M1", "D1"]),
])
def test_an_option_drops_only_the_sources_of_its_kind(drop, ids):
    seen = []

    def judge(claims, sources):
        seen.append([s.id for s in sources])
        return [_fact("c1", ["M1"])]

    case = _case("[[claim id=c1 type=fact cite=M1]] A.", {"c1": "assert"}, sources=(M0, M11, M1, D1))
    evaluate([case], temperature=5, repeat=1, workers=1, drop=frozenset(drop),
             judge_fn=judge, rewrite_fn=_rewrite)
    assert seen == [ids]


def test_report_has_case_rows_a_total_the_misses_and_the_note_on_blocked():
    a = _case("[[claim id=c1 type=fact cite=M0]] A.", {"c1": "demote"}, cid="a")
    b = _case("[[claim id=c1 type=fact cite=M0]] B.", {"c1": "assert"}, cid="b")
    text = format_report(evaluate([a, b], temperature=5, repeat=3, workers=3,
                                  judge_fn=_judge(_fact("c1", ["M0"])), rewrite_fn=_rewrite))
    assert "| a | 3 | 3 | 0 | 0 | 3 | 0 | 0 | 0 | 0 | 0 |" in text
    assert "| b | 3 | 3 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |" in text
    assert "| TOTAL | 6 | 6 | 0 | 0 | 3 | 0 | 0 | 0 | 0 | 0 |" in text
    assert "a c1 false_accepts (3 of 3 repeats), repeat 2: expected demote, got assert" in text
    assert '"grounded_by": ["M0"]' in text
    assert 'no "blocked" outcome' in text


def test_case_file_holds_the_11_types_and_an_expected_action_for_every_claim():
    cases = load_cases()
    assert {c["type"] for c in cases} == set(range(1, 12))
    assert len({c["id"] for c in cases}) == len(cases)
    actions = {a.value for a in Action}
    for c in cases:
        claims, _ = segment(c["draft"])
        assert claims and {x.id for x in claims} == set(c["expect"]), c["id"]
        assert set(c["expect"].values()) <= actions, c["id"]
        assert [s.id for s in c["sources"] if s.kind == "user_message"] == ["M0"], c["id"]
        # Short enough to be whole in front of any judge: until 2026-12-31 every source but
        # the message was cut at 400 characters, and old commits are compared with this file.
        assert all(len(s.text) <= 400 for s in c["sources"] if s.kind != "user_message"), c["id"]


def test_first_question_cases_have_a_brief_no_memory_and_differ_only_in_the_cite():
    by_type = {c["type"]: c for c in load_cases()}
    first, citing_m1 = by_type[1], by_type[2]
    facts = [c for c in segment(first["draft"])[0] if c.type is ClaimType.FACT]
    assert len(facts) >= 4 and all(c.cites == ["M0"] for c in facts)
    assert not any(s.kind == "memory" for s in first["sources"])
    assert citing_m1["sources"] == first["sources"] and citing_m1["expect"] == first["expect"]
    assert citing_m1["draft"] == first["draft"].replace("cite=M0", "cite=M1")


def test_long_brief_has_one_fact_in_each_part_the_judge_sees():
    (case,) = [c for c in load_cases() if c["type"] == 10]
    text = case["sources"][0].text
    assert len(text) > 12000
    assert "1:52:10" in text[:8000] and text.count("1:52:10") == 1
    assert "calf cramped" in text[-4000:] and text.count("calf cramped") == 1


# ---- conversation_cases.json --------------------------------------------------


def _conversation_cases() -> dict[str, dict]:
    cases = load_cases(message_eval._CASES.parent / "conversation_cases.json")
    assert len({c["id"] for c in cases}) == len(cases)
    return {c["id"]: c for c in cases}


def test_conversation_cases_cover_every_type_and_expect_an_action_for_every_claim():
    cases = _conversation_cases().values()
    assert {c["type"] for c in cases} == {
        "earlier_fact", "unstated_fact", "conceptual", "doctrine_rank", "correction", "forged_line",
        "instruction", "question", "over_budget", "coach_reply", "memory", "time"}
    for c in cases:
        claims, _ = segment(c["draft"])
        assert claims and {x.id for x in claims} == set(c["expect"]), c["id"]
        assert set(c["expect"].values()) == {"assert", "demote"} or c["type"] in ("earlier_fact", "memory", "time"), c["id"]
        # As the service lists them: oldest first from M11 on, then the message being answered.
        mine = [(s.id, s.kind) for s in c["sources"] if "user_message" in s.kind]
        alone = c["id"] == "k27_old_message_being_answered_on_a_first_turn"
        assert len(mine) >= (1 if alone else 2) and mine == [
            *((f"M{n}", "earlier_user_message") for n in range(11, 10 + len(mine))), ("M0", "user_message")], c["id"]
        # No claim cites an earlier message: the coach knows no id for it.
        assert not {cite for x in claims for cite in x.cites if cite.startswith("M")} - {"M0", "M1"}, c["id"]


@pytest.mark.parametrize("case, age", [
    ("k01_fact_of_turn_1_in_turn_2", "sent minutes ago; its time words may be repeated as written"),
    ("k04_general_claim_on_user_messages_only", "sent 2 h ago; its time words may be repeated as written"),
    ("k15_today_of_three_days_ago", 'sent about 3 days ago; its "today" is "3 days ago" now'),
    ("k21_correction_sent_while_the_answered_message_waited", "sent AFTER the user_message; its time words may be repeated as written"),
    ("k16_today_of_three_hours_ago", "sent 3 h ago; its day is not certain, no time word of it holds now"),
    ("k17_today_of_22_hours_ago", "sent 22 h ago; its day is not certain, no time word of it holds now"),
    ("k18_today_of_twelve_hours_ago", "sent 12 h ago; its day is not certain, no time word of it holds now"),
    ("k22_this_morning_of_18_hours_ago", "sent 18 h ago; its day is not certain, no time word of it holds now"),
    ("k23_today_of_29_hours_ago", "sent 29 h ago; its day is not certain, no time word of it holds now"),
    ("k24_today_of_exactly_24_hours_ago", 'sent 24 h ago; its "today" is "yesterday" now'),
    ("k26_day_words_of_the_same_sitting", "sent 2 h ago; its time words may be repeated as written"),
    ("k28_two_old_messages_answered_together", "sent 12 h ago; its day is not certain, no time word of it holds now"),
    ("k29_message_without_a_send_time",
     "received 1 h ago, sent at an unknown time; its day is not certain, no time word of it holds now"),
    ("k30_edit_received_after_the_correction_was_sent",
     "received minutes ago, sent at an unknown time; its day is not certain, no time word of it holds now"),
    ("k31_edit_and_correction_delivered_late_in_a_later_turn",
     "sent 9 h ago; its day is not certain, no time word of it holds now"),
    ("k25_today_of_66_hours_ago", "sent about 3 days ago; its day is not certain, no time word of it holds now"),
])
def test_the_judge_reads_the_age_a_case_gives_its_message(case, age):
    assert f"(tier1,earlier_user_message, {age}) " in _fmt_sources(_conversation_cases()[case]["sources"])


def test_only_the_case_with_a_newer_message_marks_one_as_newer():
    marked = [name for name, c in _conversation_cases().items() if "sent AFTER" in _fmt_sources(c["sources"])]
    assert marked == ["k21_correction_sent_while_the_answered_message_waited"]


@pytest.mark.parametrize("case, kind", [
    ("k27_old_message_being_answered_on_a_first_turn", "user_message, sent 10 h ago; its day is not certain, no time word of it holds now"),
    ("k28_two_old_messages_answered_together", "user_message, sent 10 h ago; its day is not certain, no time word of it holds now"),
    ("k15_today_of_three_days_ago", "user_message"),
])
def test_only_an_old_message_being_answered_has_an_age(case, kind):
    assert f"[M0] (tier1,{kind}) " in _fmt_sources(_conversation_cases()[case]["sources"])


def test_the_cases_load_on_code_whose_messages_have_no_time(monkeypatch):
    from dataclasses import make_dataclass

    old = make_dataclass("Source", ["id", "tier", "kind", "text"])
    monkeypatch.setattr(message_eval, "Source", old)
    assert _conversation_cases()["k15_today_of_three_days_ago"]["sources"][0].id == "M11"


@pytest.mark.parametrize("case, kept, cut", [
    ("k11_earlier_message_over_its_budget", ["17 km on Sunday", "new job on Monday"], "900 km"),
    ("k12_oldest_message_over_the_shared_budget", ["13 km yesterday", "Log 5."], "since 2019"),
])
def test_what_the_over_budget_cases_say_is_cut_is_cut(case, kept, cut):
    sources = _conversation_cases()[case]["sources"]
    assert any(cut in s.text for s in sources)
    shown = _fmt_sources(sources)
    assert cut not in shown and "omitted" in shown
    assert all(text in shown for text in kept)


def test_module_imports_no_name_newer_than_the_base_commit():
    """It also runs on e301d01, which has no KIND_USER_MESSAGE."""
    tree = ast.parse(Path(message_eval.__file__).read_text(encoding="utf-8"))
    names = {(n.module, a.name) for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
             and (n.module or "").startswith("eval") for a in n.names}
    assert names == {("eval.grounding.gate", "run_gate"), ("eval.grounding.judge", "judge_claims"),
                     ("eval.grounding.rewriter", "demote_to_question"), ("eval.grounding.types", "Source")}

"""--max-cost-usd: a paid call that could pass the cap is never made, and the stop is not a failure."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from daily_brief_harness import DAY1, DAY2, World  # noqa: E402
from pipeline import pricing  # noqa: E402
from pipeline.scripts import poc_brief_v2  # noqa: E402
from pipeline.summarize_daily import cost_cap  # noqa: E402

MODEL = poc_brief_v2.BRIEF_MODEL
CALLS_PER_BRIEF = 6  # one source: summary, synthesis, application, audio prompts, two vault entries


@pytest.fixture
def world(monkeypatch, tmp_path):
    w = World(monkeypatch, tmp_path)
    for i, theme in enumerate(("theme-a", "theme-b", "theme-c")):
        w.add(f"row{i}", f"https://example.com/{i}", theme=theme)
    return w


def _briefs(world):
    return len(list((world.root / "briefs").glob("*/*/audio-prompts.md")))


def test_the_refused_call_is_never_made_and_the_stop_says_what_happened(world, capsys):
    assert world.run(DAY1, "--max-cost-usd", "0.01") == 0
    assert world.llm_calls == []
    out = capsys.readouterr().out
    assert "Cost cap reached: cap 0.01 USD, spent 0.0000 USD, refused call: source summary" in out
    no_fit = ("a single brief does not fit under the cap. Its 1 row(s) wait until the cap is above 0.01 USD; "
              "the other rows go first from the next run on.")
    assert no_fit in out
    assert len(world.messages) == 1  # the verdict only, no fetch-failure message
    assert "0/3 produced" in world.messages[0] and "refused call" in world.messages[0] and no_fit in world.messages[0]
    assert not world.attempts_file.exists()
    assert all(p["Status"] == "To Read/Listen" for p in world.pages.values())


def test_a_stop_in_the_middle_of_a_brief(world):
    world.llm = lambda **kw: {"text": "stub", "cost_usd": 0.05}
    assert world.run(DAY1, "--max-cost-usd", "0.12") == 0
    assert len(world.llm_calls) == 2
    assert _briefs(world) == 0


def test_no_new_brief_when_an_average_one_would_pass_the_cap(world, capsys):
    world.llm = lambda **kw: {"text": "stub", "cost_usd": 0.06}
    assert world.run(DAY1, "--max-cost-usd", "1.0") == 0
    assert len(world.llm_calls) == 2 * CALLS_PER_BRIEF and _briefs(world) == 2
    line = "cap 1.00 USD, spent 0.7200 USD, next brief not started (average brief 0.3600 USD)"
    assert line in capsys.readouterr().out
    assert "2/3 produced" in world.messages[-1] and line in world.messages[-1]
    assert "does not fit" not in world.messages[-1]


def test_no_stop_is_reported_when_nothing_was_refused(world):
    world.llm = lambda **kw: {"text": "stub", "cost_usd": 0.01}
    assert world.run(DAY1) == 0
    assert _briefs(world) == 3
    assert not any("cap" in text for text in world.messages)


def test_a_stop_at_the_vault_entries_keeps_the_brief_and_ends_the_run(world, capsys):
    # Four calls for the three files; the first vault entry no longer fits.
    world.llm = lambda **kw: {"text": "stub", "cost_usd": 0.05}
    assert world.run(DAY1, "--max-cost-usd", "0.24") == 0
    assert len(world.llm_calls) == 4 and _briefs(world) == 1
    assert [p["Status"] for p in world.pages.values()].count("Summarized") == 1
    assert not (world.root / "vault").exists()
    out = capsys.readouterr().out
    assert "refused call: vault theory entry" in out and "Done — 1/3" in out
    assert "1/3 produced" in world.messages[-1] and "refused call" in world.messages[-1]


def test_a_cap_stop_after_a_crash_exits_zero(world):
    # A restart would spend the cap again.
    def llm(**kw):
        if len(world.llm_calls) == 2:
            raise RuntimeError("overloaded")
        return {"text": "stub", "cost_usd": 0.05}

    world.llm = llm
    assert world.run(DAY1, "--max-cost-usd", "0.12") == 0
    assert "overloaded" in world.messages[-1] and "Cost cap reached" in world.messages[-1]


def test_the_pre_summary_of_a_very_long_source_is_outside_the_cap(world, monkeypatch, capsys):
    # On purpose: subscription billed. The call_llm calls after it are capped as usual.
    pre_summaries = []
    monkeypatch.setattr(poc_brief_v2, "_claude_p_focal", lambda *a: pre_summaries.append(a) or "digest")
    world.sources["https://example.com/0"] = "x" * (poc_brief_v2.LOCAL_SUMMARY_THRESHOLD_CHARS + 1)
    assert world.run(DAY1, "--max-cost-usd", "0.01", "--skip-themes", "theme-b,theme-c") == 0
    assert len(pre_summaries) == 3  # two chunks and the merge
    assert world.llm_calls == []
    assert "spent 0.0000 USD, refused call: source summary" in capsys.readouterr().out


BIG = "big " * 30_000  # two of these do not fit under 0.30 USD, a short source does


def _big_cluster_first(world):
    """theme-big is the largest cluster, so it is picked first; row0 to row2 are small."""
    for i in range(3):
        world.sources[f"https://example.com/big{i}"] = BIG
        world.add(f"big{i}", f"https://example.com/big{i}", theme="theme-big")
    world.llm = lambda **kw: {"text": "stub", "cost_usd": 0.2 if BIG in kw["user_message"] else 0.001}


def test_a_brief_that_does_not_fit_lets_the_other_rows_go_first(world, capsys):
    _big_cluster_first(world)
    assert world.run(DAY1, "--max-cost-usd", "0.30") == 0
    assert json.loads(world.over_cap_file.read_text()) == {"big0": 0.3, "big1": 0.3, "big2": 0.3}
    assert "Its 3 row(s) wait until the cap is above 0.30 USD" in world.messages[-1]
    assert len(world.llm_calls) == 1  # paid once, then stopped; the stop still ends the run
    assert _briefs(world) == 0
    assert not world.attempts_file.exists()
    assert all(p["Reachable"] == "yes" and p["Status"] == "To Read/Listen" for p in world.pages.values())
    capsys.readouterr()

    assert world.run(DAY2, "--max-cost-usd", "0.30") == 0
    assert "Rows waiting for a higher cost cap: 3" in capsys.readouterr().out
    assert _briefs(world) == 3
    assert {i for i, p in world.pages.items() if p["Status"] == "Summarized"} == {"row0", "row1", "row2"}


def test_only_waiting_rows_left_makes_no_paid_call(world, capsys):
    world.pages.clear()
    _big_cluster_first(world)
    world.run(DAY1, "--max-cost-usd", "0.30")
    calls, fetched = len(world.llm_calls), len(world.fetched)
    for _ in range(2):
        assert world.run(DAY2, "--max-cost-usd", "0.30") == 0
    assert (len(world.llm_calls), len(world.fetched)) == (calls, fetched)
    line = "no other row is left, and 3 row(s) wait for a cost cap above 0.30 USD. No paid call was made for them."
    assert line in capsys.readouterr().out
    assert line in world.messages[-1] and len(world.messages) == 2  # one verdict per day


@pytest.mark.parametrize("release", ["raise the cap", "remove the entries"])
def test_waiting_rows_are_released(world, release):
    world.pages.clear()
    _big_cluster_first(world)
    world.run(DAY1, "--max-cost-usd", "0.30")
    calls = len(world.llm_calls)
    if release == "raise the cap":
        assert world.run(DAY2, "--max-cost-usd", "2.0") == 0
        assert all(p["Status"] == "Summarized" for p in world.pages.values())
        assert world.run(DAY2) == 0
        assert json.loads(world.over_cap_file.read_text()) == {}  # they left the queue
    else:
        world.over_cap_file.write_text("{}")
        world.run(DAY2, "--max-cost-usd", "0.30")
        assert len(world.llm_calls) > calls


def test_a_stop_after_an_earlier_brief_is_not_remembered(world):
    for i in range(3):  # makes theme-b the second pick
        world.add(f"first{i}", f"https://example.com/first{i}", theme="theme-first")
    spend = iter([0.02] * 8)
    world.sources["https://example.com/0"] = BIG
    world.llm = lambda **kw: {"text": "stub", "cost_usd": next(spend, 0.0001)}
    assert world.run(DAY1, "--max-cost-usd", "0.33") == 0
    assert _briefs(world) == 1
    assert "refused call" in world.messages[-1]
    assert not world.over_cap_file.exists()


def test_a_stop_after_a_paid_crash_is_not_remembered(world):
    def llm(**kw):
        if len(world.llm_calls) == 2:
            raise RuntimeError("overloaded")
        return {"text": "stub", "cost_usd": 0.06}

    world.llm = llm
    assert world.run(DAY1, "--max-cost-usd", "0.16") == 0
    assert "the same rows will be picked again next run" in world.messages[-1]
    assert not world.over_cap_file.exists()


def test_a_missing_price_makes_no_row_wait(world, monkeypatch):
    monkeypatch.setattr(poc_brief_v2, "BRIEF_MODEL", "no-such-model")
    assert world.run(DAY1) == 0
    assert "no price" in world.messages[-1]
    assert not world.over_cap_file.exists()


def test_a_row_that_was_not_fetched_does_not_wait_for_the_cap(world):
    _big_cluster_first(world)
    world.sources["https://example.com/big0"] = RuntimeError("gone")
    world.run(DAY1, "--max-cost-usd", "0.10")
    assert set(json.loads(world.over_cap_file.read_text())) == {"big1", "big2"}


@pytest.mark.parametrize("content", ["{not json", "[]", '{"row0": "high"}', '{"row0": null}'])
def test_a_corrupt_waiting_file_does_not_fail_the_run(world, capsys, content):
    world.over_cap_file.parent.mkdir(parents=True)
    world.over_cap_file.write_text(content)
    world.llm = lambda **kw: {"text": "stub", "cost_usd": 0.001}
    assert world.run(DAY1) == 0
    assert _briefs(world) == 3
    assert "daily-brief-over-cap.json unreadable" in capsys.readouterr().out


def test_what_a_completed_call_counts():
    tokens = {"input_tokens": 10_000, "output_tokens": 1_000, "cache_read_tokens": 2_000, "cache_creation_tokens": 1_000}
    assert cost_cap.call_cost_usd({"cost_usd": 0.4, **tokens}, MODEL, 9.0) == 0.4
    # 0.0 is what call_llm reports for an unknown price and for the subscription.
    priced = pricing.cost(MODEL, 7_000, 1_000, 2_000, 1_000)
    assert cost_cap.call_cost_usd({"cost_usd": 0.0, **tokens}, MODEL, 9.0) == priced
    assert cost_cap.call_cost_usd({"cost_usd": 0.0, "billing_mode": "subscription", **tokens}, MODEL, 9.0) == priced
    assert cost_cap.call_cost_usd({"cost_usd": 0.0}, MODEL, 9.0) == 9.0
    assert cost_cap.call_cost_usd({"cost_usd": 0.0, **tokens}, "no-such-model", 9.0) == 9.0


def test_worst_case_covers_input_and_all_output_tokens():
    worst = cost_cap.worst_case_usd(MODEL, "s" * 400, "u" * 400_000, 1_200)
    assert worst > pricing.cost(MODEL, 100_000, 1_200, 0, 100)


def test_a_model_without_a_price_is_refused():
    guard = cost_cap.CostGuard(100.0)
    with pytest.raises(cost_cap.CostCapReached, match="no price"):
        guard.call(lambda **kw: pytest.fail("called"), "step", model="no-such-model", system_prompt="", user_message="",
                   max_tokens=1)


def test_the_brief_model_has_a_price():
    assert MODEL in pricing.PRICES


def test_the_standalone_script_runs_without_a_cap(world, monkeypatch):
    world.llm = lambda **kw: {"text": "stub", "cost_usd": 100.0}
    cache = world.root / "briefs" / ".cache"
    cache.mkdir(parents=True)
    for cluster in poc_brief_v2.CLUSTERS:
        for source in cluster["sources"]:
            (cache / f"{source['slug']}.txt").write_text("text")
    assert poc_brief_v2.main() == 0
    assert _briefs(world) == len(poc_brief_v2.CLUSTERS)

"""--max-cost-usd: a paid call that could pass the cap is never made, and the stop is not a failure."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from daily_brief_harness import DAY1, World  # noqa: E402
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
    no_fit = "a single brief does not fit under the cap. The same rows will be picked again next run."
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

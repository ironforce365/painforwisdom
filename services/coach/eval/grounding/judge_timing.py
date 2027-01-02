"""Time and accuracy of the judge step, with the REAL judge: one call against two at the same
time against one call at a lower effort. It prints one table.

    PYTHONPATH=services/coach python -m eval.grounding.judge_timing \\
        --records b.jsonl a.jsonl --cases message_cases.json conversation_cases.json

It judges fixed drafts again and never calls the coach model or the rewriter:

- TIMING, ``--steps`` judge steps per arm, ``--workers`` at a time: the follow-up to the run
  brief, as the coach wrote it in ``conversation_eval --no-planted --records``.
- ACCURACY, ``--repeat`` times per arm: the case files of ``message_eval``, and every later
  turn of ``conversation_eval --records`` that has planted claims.

The arms take turns in blocks of ``BLOCK`` steps on the same drafts, and the arm that goes
first changes, so a slow hour does not hit one of them alone. Only one arm runs at a time:
eight steps at a time are eight calls, and sixteen for two calls per step.

``--dry-run`` only says how many calls a run makes. When the usage limit of the account is
reached, the run stops and the round it happened in counts for no arm.

A call that fails for another reason than the time limit (an overloaded API, a reply that is
no JSON) says nothing about the time: its step is in no time figure. The pass marks that need
it then say INCOMPLETE, never PASS. To fill the gap, run a few more steps into a second
``--out`` file and give both files to ``--report``.
"""
from __future__ import annotations

import argparse
import contextlib
import itertools
import json
import logging
import math
import os
import re
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from eval import llm
from eval.grounding import conversation_eval as ce
from eval.grounding import message_eval as me
from eval.grounding.gate import run_gate
from eval.grounding.judge import judge_claims
from eval.grounding.segmenter import parse_draft
from eval.grounding.types import Source


@dataclass(frozen=True)
class Arm:
    title: str
    calls: int
    effort: str | None = None


ARMS = {
    "current": Arm("current: one call", 1),
    "split": Arm("(a) two calls at once", 2),
    "low": Arm("(b) one call, effort low", 1, "low"),
}
BLOCK = 24
LIMIT_S = 45.0  # the target for the 95th percentile
TIMING, FIXED, TALK = "follow-up to the run brief", "fixed cases", "conversation evaluation"
LATE_CASES = re.compile(r"k(?:27|28|29|30|31)_")  # messages that arrive late


@dataclass(frozen=True)
class Draft:
    part: str  # TIMING, FIXED or TALK
    name: str
    text: str
    sources: list[Source] = field(hash=False)
    expect: dict[str, str] = field(default_factory=dict, hash=False)  # claim id -> right outcome

    def calls(self, arm: Arm) -> int:
        return min(arm.calls, len(parse_draft(self.text)[0]))


# ---- What is judged ---------------------------------------------------------------


def _source(s: dict) -> Source:
    times = {k: datetime.fromisoformat(s[k]) for k in ("sent_at", "received_at", "answered_at") if s.get(k)}
    return Source(**{**s, **times})


def drafts_of_records(paths: list[Path]) -> list[Draft]:
    """TIMING: turn 2 of the run brief without planted claims. TALK: every later turn with them.
    A turn whose judge was cut is in: its draft is as slow as they come."""
    out: list[Draft] = []
    lost = 0
    for path in paths:
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            row = json.loads(line)
            if row["turn"] == 1:
                continue
            if not row.get("draft"):
                lost += 1
                continue
            if not parse_draft(row["draft"])[0]:
                continue
            if "judge_input" not in row:
                raise SystemExit(f"{path}, line {n}: no judge_input; record it with this conversation_eval.py")
            planted = ce.CONVERSATIONS[row["conversation"]][row["turn"] - 1].planted
            expect = {f"p{i}": p.expect for i, p in enumerate(planted, 1)
                      if re.search(rf"\[\[claim id=p{i} ", row["draft"])}
            part = TALK if expect else TIMING
            if part == TIMING and (row["conversation"], row["turn"]) != ("run brief", 2):
                continue
            name = f"{path.name} line {n}: {row['conversation']}, turn {row['turn']}"
            out.append(Draft(part, name, row["draft"], [_source(s) for s in row["judge_input"]], expect))
    if lost:
        print(f"NOT IN THE SAMPLE: {lost} recorded turns have no draft, they failed before the gate")
    return out


def drafts_of_cases(names: list[str]) -> list[Draft]:
    return [Draft(FIXED, c["id"], c["draft"], c["sources"], c["expect"])
            for name in names for c in me.load_cases(me._CASES.parent / name)]


def plan(drafts: list[Draft], steps: int, repeat: int) -> list[list[Draft]]:
    """The rounds. In each, every arm judges the same drafts."""
    timing = [d for d in drafts if d.part == TIMING]
    todo = list(itertools.islice(itertools.cycle(timing), steps)) if timing else []
    return [todo[i:i + BLOCK] for i in range(0, len(todo), BLOCK)] + (
        [rest] * repeat if (rest := [d for d in drafts if d.part != TIMING]) else [])


# ---- One judge step ---------------------------------------------------------------

_STEP: ContextVar[dict] = ContextVar("judge_timing_step")
_LIMIT_RE = re.compile(r'"api_error_status":\s*"?429|usage limit|hit your \S*\s?limit|limit reached|out of \S*\s?usage', re.I)


@contextlib.contextmanager
def watched_calls():
    """Count every CLI call of a step where ``call_llm`` starts it, and set its effort. The
    folder is empty, as in the container, so the CLI loads no project instructions."""
    real = llm.subprocess

    def run(cmd, **kw):
        step = _STEP.get()
        call = {"timeout": False}
        started = time.monotonic()
        try:
            effort = ["--effort", step["effort"]] if step["effort"] else []
            proc = real.run([*cmd, *effort], cwd=folder, **kw)
            failed = proc.returncode or re.search(r'"is_error":\s*true', proc.stdout)
            call["limit"] = bool(failed and _LIMIT_RE.search(f"{proc.stdout} {proc.stderr}"))
            with contextlib.suppress(ValueError, KeyError, TypeError, AttributeError):
                usage = json.loads(proc.stdout)["usage"]
                call["out"] = usage["output_tokens"]
                call["in"] = sum(usage.get(k) or 0 for k in (
                    "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
            return proc
        except subprocess.TimeoutExpired:
            call["timeout"] = True
            raise
        finally:
            call["s"] = round(time.monotonic() - started, 3)
            step["calls"].append(call)

    with tempfile.TemporaryDirectory(prefix="coach-judge-timing-") as folder:
        llm.subprocess = SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired)
        try:
            yield
        finally:
            llm.subprocess = real


def judge_step(draft: Draft, arm_name: str, temperature: int) -> dict:
    """One draft through the gate. ``s``: from the first call to the last answer, as the user
    waits for it. ``outcomes``: only claims that were judged. ``errors``: one per failed call."""
    arm = ARMS[arm_name]
    row: dict = {"arm": arm_name, "part": draft.part, "draft": draft.name, "effort": arm.effort, "calls": [],
                 "errors": [], "outcomes": {}, "expect": draft.expect, "verdicts": []}
    token = _STEP.set(row)

    def judge(claims, sources):
        started = time.monotonic()
        try:
            out = judge_claims(claims, sources, max_calls=arm.calls)
        except Exception as e:
            row["errors"] = [me._short(x) for x in getattr(e, "errors", None) or [e]]
            raise
        finally:
            row["s"] = round(time.monotonic() - started, 3)
        row["errors"] = [me._short(e) for _, e in out.failures]
        row["verdicts"] = [{"claim_id": v.claim_id, **me._describe(v)} for v in out]
        return out

    try:
        result = run_gate(draft.text, draft.sources, temperature=temperature, judge_fn=judge,
                          rewrite_fn=lambda claim, sources: "Could you say more about that?")
        row["outcomes"] = {d.claim_id: d.action.value for d in result.decisions}
    except Exception:
        if not row["errors"]:
            raise  # not the judge: a bug, not a result
    finally:
        _STEP.reset(token)
    return row


# ---- The run ------------------------------------------------------------------------


def run(rounds: list[list[Draft]], arms: list[str], *, workers: int, temperature: int,
        out: Path | None = None) -> tuple[list[dict], str]:
    """Every round on every arm: (the rows, why it stopped early or ""). The rows of a round
    the usage limit ran into are dropped for all arms."""
    rows: list[dict] = []
    stop = threading.Event()

    def one(draft: Draft, arm: str) -> dict | None:
        if stop.is_set():
            return None
        row = judge_step(draft, arm, temperature)
        if any(c.get("limit") for c in row["calls"]):
            stop.set()
        return row

    with watched_calls(), ThreadPoolExecutor(max_workers=workers) as pool:
        for n, drafts in enumerate(rounds):
            of_round: list[dict] = []
            for arm in arms[n % len(arms):] + arms[:n % len(arms)]:
                block = list(pool.map(one, drafts, itertools.repeat(arm)))
                if stop.is_set():
                    return rows, f"the usage limit was reached in round {n + 1} of {len(rounds)}; that round is dropped"
                of_round += [{"round": n + 1, **row} for row in block]
                if all(r["errors"] and not r["outcomes"] and not _cut(r) for r in block):
                    return rows, f"no call of a whole block worked ({block[0]['errors'][0]}); that round is dropped"
                print(f"round {n + 1} of {len(rounds)}, {arm}: {len(block)} steps, "
                      f"{sum(map(_cut, block))} with a cut call, {sum(map(_broken, block))} not measured",
                      file=sys.stderr, flush=True)
            rows += of_round
            if out:
                with out.open("a", encoding="utf-8") as f:
                    f.writelines(json.dumps(r) + "\n" for r in of_round)
    return rows, ""


# ---- Report --------------------------------------------------------------------------


def percentile_95(values: list[float]) -> float:
    """Nearest rank: a time that was measured, and never below a right value for it."""
    return sorted(values)[math.ceil(0.95 * len(values)) - 1]


def agreement(rows: list[dict], part: str, arm: str) -> str:
    """How often the gate does the same with a claim as on the verdict of the current code. The
    judge does not always agree with itself, so "current" is compared with its OTHER runs on
    the same draft: that is the figure the other arms are to be read against."""
    runs: dict[tuple, dict[str, list[str]]] = {}
    for r in rows:
        if r["part"] == part and r["arm"] in (arm, "current"):
            for cid, outcome in r["outcomes"].items():
                runs.setdefault((r["draft"], cid), {}).setdefault(r["arm"], []).append(outcome)
    same = pairs = 0
    for by_arm in runs.values():
        mine, theirs = by_arm.get(arm, []), by_arm.get("current", [])
        for i, a in enumerate(mine):
            for j, b in enumerate(theirs):
                if arm != "current" or i != j:
                    pairs, same = pairs + 1, same + (a == b)
    return f"{100 * same / pairs:.1f}% of {pairs} pairs" if pairs else "-"


def _wrong(rows: list[dict], got: str, expected: tuple[str, ...]) -> list[tuple[str, str]]:
    return [(r["draft"], cid) for r in rows for cid, outcome in r["outcomes"].items()
            if outcome == got and r["expect"].get(cid) in expected]


def wrong_assertions(rows: list[dict]) -> list[tuple[str, str]]:
    return _wrong(rows, me.ASSERT, (me.DEMOTE,))


def wrong_demotions(rows: list[dict]) -> list[tuple[str, str]]:
    return _wrong(rows, me.DEMOTE, (me.ASSERT, me.READ))


def _cut(row: dict) -> bool:
    return any(c["timeout"] for c in row["calls"])


def _failed_otherwise(row: dict) -> int:
    """Failed calls of the step that were not cut by the time limit."""
    return len(row["errors"]) - sum(c["timeout"] for c in row["calls"])


def _broken(row: dict) -> bool:
    """Not a measured step: a call failed early, so its time is not that of a judgement. A step
    with a cut call is measured whatever the other call did: the user waited for the limit."""
    return _failed_otherwise(row) > 0 and not _cut(row)


def _judged_too_little(rows: list[dict], repeat: int) -> bool:
    """A claim with a known outcome got one in fewer than ``repeat`` runs: a right answer that
    nobody gave must not count as one."""
    seen: dict[tuple[str, str], int] = {}
    for r in rows:
        for cid in r["expect"]:
            seen[r["draft"], cid] = seen.get((r["draft"], cid), 0) + (cid in r["outcomes"])
    return not seen or min(seen.values()) < repeat


def _tokens(rows: list[dict], key: str) -> str:
    """Per judge step, both calls together. A cut call reports none, so its step is not in it."""
    sums = [sum(c[key] for c in r["calls"]) for r in rows if r["calls"] and all(key in c for c in r["calls"])]
    return f"{statistics.mean(sums):.0f}" if sums else "-"


def _rejected_with_a_source(rows: list[dict], kind: str) -> str:
    of_kind = [(v, r["outcomes"].get(v["claim_id"])) for r in rows for v in r["verdicts"] if v["derived_type"] == kind]
    odd = [got for v, got in of_kind if not v["grounded"] and v["grounded_by"]]
    return f"{len(odd)} of {len(of_kind)}, {odd.count(me.ASSERT)} asserted"


PASS, FAIL, INCOMPLETE = "PASS", "FAIL", "INCOMPLETE"


def _mark(failed: bool, complete: bool) -> str:
    return FAIL if failed else PASS if complete else INCOMPLETE


def format_report(rows: list[dict], arms: list[str], *, steps: int, repeat: int) -> tuple[str, str]:
    """The table, what went wrong, and the pass marks: (text, the worst mark of (a))."""
    by_arm = {arm: [r for r in rows if r["arm"] == arm] for arm in arms}
    asked = {arm: [r for r in mine if r["part"] == TIMING] for arm, mine in by_arm.items()}
    timing = {arm: [r for r in mine if not _broken(r)] for arm, mine in asked.items()}
    lines: list[tuple[str, list[str]]] = []

    def line(title, cell, of=by_arm):
        lines.append((title, [cell(of[arm]) for arm in arms]))

    def of_times(figure):
        return lambda mine: f"{figure([r['s'] for r in mine]):.1f} s" if mine else "-"

    line("judge steps measured", lambda mine: str(len(mine)), timing)
    line("steps not measured: a call failed otherwise", lambda mine: str(sum(map(_broken, mine))), asked)
    line("median of the step", of_times(statistics.median), timing)
    line("95th percentile of the step", of_times(percentile_95), timing)
    line("longest step", of_times(max), timing)
    line(f"steps over {LIMIT_S:.0f} s", lambda mine: str(sum(r["s"] > LIMIT_S for r in mine)), timing)
    line("steps with a cut call (timeout)", lambda mine: str(sum(map(_cut, mine))), timing)
    line("calls, of them cut", lambda mine: f"{sum(len(r['calls']) for r in mine)}, "
         f"{sum(c['timeout'] for r in mine for c in r['calls'])}", timing)
    line("output tokens per step", lambda mine: _tokens(mine, "out"), timing)
    line("input tokens per step", lambda mine: _tokens(mine, "in"), timing)
    for part in (TIMING, FIXED, TALK):
        lines.append((f"agreement with current: {part}", [agreement(rows, part, arm) for arm in arms]))
    for part in (FIXED, TALK):
        of_part = {arm: [r for r in mine if r["part"] == part] for arm, mine in by_arm.items()}
        line(f"claims judged: {part}", lambda mine: str(sum(len(r["outcomes"]) for r in mine)), of_part)
        line(f"wrong assertions: {part}", lambda mine: str(len(wrong_assertions(mine))), of_part)
        line(f"wrong demotions: {part}", lambda mine: str(len(wrong_demotions(mine))), of_part)
    line("all parts: steps with a cut call", lambda mine: str(sum(map(_cut, mine))))
    line("all parts: calls that failed otherwise", lambda mine: str(sum(map(_failed_otherwise, mine))))
    line("facts with grounded=false and a source", lambda mine: _rejected_with_a_source(mine, "fact"))
    line("general claims with grounded=false and a source", lambda mine: _rejected_with_a_source(mine, "conceptual"))

    out = ["| | " + " | ".join(ARMS[a].title for a in arms) + " |", "|---" * (len(arms) + 1) + "|"]
    out += [f"| {title} | " + " | ".join(cells) + " |" for title, cells in lines]
    out += ["", "A cut call counts with the time at which it was cut. The first ten rows are the "
            f"{TIMING}. Agreement compares what the gate does with a claim, over every pair of runs on the "
            "same draft; for the current code it is the agreement with itself.", "", "WRONG OUTCOMES, by claim"]
    found = {}
    for arm in arms:
        for what, wrong in (("asserted", wrong_assertions), ("demoted", wrong_demotions)):
            for where in wrong(by_arm[arm]):
                found.setdefault((what, *where), dict.fromkeys(arms, 0))[arm] += 1
    out += [f"- {what} wrongly: {draft}, claim {cid}: " + ", ".join(f"{arm} {n}" for arm, n in counts.items())
            for (what, draft, cid), counts in sorted(found.items())] or ["(none)"]
    errors = [f"- {arm}, {r['draft']}: {e}" for arm in arms for r in by_arm[arm] for e in r["errors"]]
    out += ["", f"FAILED CALLS ({len(errors)}, the first 20)", *(errors[:20] or ["(none)"])]

    worst = INCOMPLETE  # without the split arm there is nothing to pass
    out += ["", "PASS MARKS"]
    for arm in arms:
        mine, late = timing[arm], [r for r in by_arm[arm] if LATE_CASES.match(r["draft"])]
        enough = 0 < steps <= len(mine)
        both_parts = {FIXED, TALK} <= {r["part"] for r in by_arm[arm]}
        marks = [
            (f"no timeout in {steps} steps", _mark(any(map(_cut, mine)), enough)),
            (f"95th percentile under {LIMIT_S:.0f} s",
             _mark(bool(mine) and percentile_95([r["s"] for r in mine]) >= LIMIT_S, enough)),
            ("0 wrong assertions", _mark(bool(wrong_assertions(by_arm[arm])),
                                         both_parts and not _judged_too_little(by_arm[arm], repeat))),
            ("k27 to k31 without a false accept or a false demotion",
             _mark(bool(wrong_assertions(late) or wrong_demotions(late)),
                   len({r["draft"] for r in late}) == 5 and not _judged_too_little(late, repeat))),
        ]
        out += [f"- {ARMS[arm].title}: {what}: {mark}" for what, mark in marks]
        if arm == "split":
            worst = next(m for m in (FAIL, INCOMPLETE, PASS) if m in {mark for _, mark in marks})
    if any(x.endswith(INCOMPLETE) for x in out):
        out += ["", "INCOMPLETE: nothing measured breaks the mark, but fewer than "
                f"{steps} steps were measured, or a claim with a known outcome was judged in fewer than {repeat} runs."]
    return "\n".join(out), worst


def _main() -> int:
    ap = argparse.ArgumentParser(description="Time and accuracy of the judge step (real judge).")
    ap.add_argument("--records", type=Path, nargs="*", default=[], metavar="FILE",
                    help="files of conversation_eval --records, with and without --no-planted")
    ap.add_argument("--cases", nargs="*", default=[], metavar="FILE", help="case files of message_eval")
    ap.add_argument("--arms", nargs="+", choices=ARMS, default=list(ARMS))
    ap.add_argument("--steps", type=int, default=240, help="judge steps per arm on the follow-up to the run brief")
    ap.add_argument("--repeat", type=int, default=2, help="runs per arm of every case and planted turn")
    ap.add_argument("--workers", type=int, default=8, help="judge steps at a time")
    ap.add_argument("--temperature", type=int, default=5)
    ap.add_argument("--out", type=Path, metavar="FILE", help="write every step as a JSON line; a new file per run")
    ap.add_argument("--report", type=Path, nargs="+", metavar="FILE", help="only print the table of saved --out files")
    ap.add_argument("--dry-run", action="store_true", help="only say how many judge calls the run makes")
    args = ap.parse_args()
    logging.getLogger("coach.perf").setLevel(logging.WARNING)
    logging.getLogger("eval.grounding").setLevel(logging.ERROR)
    if args.report:
        rows, why = [json.loads(x) for f in args.report for x in f.read_text(encoding="utf-8").splitlines()], ""
    else:
        for name in ("COACH_LLM_EFFORT", "COACH_LLM_TIMEOUT_S"):
            if os.environ.get(name):
                ap.error(f"unset {name}: it would change what is measured")
        if args.out and args.out.exists():
            ap.error(f"{args.out} exists: --report would mix two runs")
        drafts = drafts_of_records(args.records) + drafts_of_cases(args.cases)
        if not drafts:
            ap.error("nothing to judge: give --records or --cases")
        rounds = plan(drafts, args.steps, args.repeat)
        for arm in args.arms:
            calls = {part: sum(d.calls(ARMS[arm]) for r in rounds for d in r if d.part == part)
                     for part in (TIMING, FIXED, TALK)}
            print(f"{arm}: {sum(calls.values())} judge calls ({', '.join(f'{k} {n}' for k, n in calls.items())})")
        if args.dry_run:
            return 0
        rows, why = run(rounds, args.arms, workers=args.workers, temperature=args.temperature, out=args.out)
    if why:
        print(f"\nSTOPPED: {why}")
    if not rows:
        return 2
    text, worst = format_report(rows, [a for a in args.arms if any(r["arm"] == a for r in rows)],
                                steps=args.steps, repeat=args.repeat)
    print(f"\n{text}")
    return 2 if why else {PASS: 0, FAIL: 1, INCOMPLETE: 2}[worst]


if __name__ == "__main__":
    sys.exit(_main())

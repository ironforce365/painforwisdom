"""Evaluation of the message being answered as a grounding source.

Runs the typed synthetic cases of ``message_cases.json`` through ``run_gate`` with
the REAL subscription judge and counts what the gate does with each claim.

    PYTHONPATH=services/coach python -m eval.grounding.message_eval --repeat 3

``--without-user-message`` drops the user_message sources: what the judge got before
the gate accepted them. ``--cases conversation_cases.json`` runs the cases with earlier
messages of the conversation, and ``--without-earlier-messages`` drops those sources. The
same file must run on commit e301d01, where ``types.KIND_USER_MESSAGE`` does not exist
yet: import nothing newer than that commit.
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import fields
from datetime import datetime, timedelta, timezone
from pathlib import Path

from eval.grounding.gate import run_gate
from eval.grounding.judge import judge_claims
from eval.grounding.rewriter import demote_to_question
from eval.grounding.types import Source

USER_MESSAGE = "user_message"
EARLIER_MESSAGE = "earlier_user_message"
_CASES = Path(__file__).parent / "message_cases.json"

ASSERT, READ, DEMOTE = "assert", "state_as_read", "demote"

# Count key -> column title, in print order. "judged" counts claims, the last
# three count calls. The judge works in up to two calls per case, each with its own claims.
COLUMNS = {
    "judged": "claims judged",
    "accepted": "accepted",
    "read": "stated as read",
    "demoted": "demoted",
    "false_accepts": "false accepts",
    "false_demotions": "false demotions",
    "other_misses": "other misses",
    "rewrites": "rewrites",
    "failed_judge": "failed judge calls",
    "failed_rewrite": "failed rewrites",
}

# Derived type -> count key, kept out of the columns. The gate never asserts such a fact; a
# general claim it does when the listed source may ground it.
LISTED = {"fact": "facts_rejected_with_a_source", "conceptual": "general_rejected_with_a_source"}

LEGEND = """\
accepted = asserted as it is. false accept = asserted, expected demoted. false demotion =
demoted, expected asserted or stated as a read. other miss = any other difference (asserted
instead of a read, or a read where none was expected). rewrites = calls to the rewriter.
A failed judge call is counted apart: none of its claims is in any claim column.
When one of the two judge calls fails, only its claims are missing.
The gate has no "blocked" outcome for a claim: it asserts, states as a read or demotes to a
question. Only the topic guard blocks a reply, and it does not run here."""


def _text(value) -> str:
    """A string, or a list of lines where ``{"line", "times"}`` is a repeated line."""
    if isinstance(value, str):
        return value
    lines: list[str] = []
    for item in value:
        if isinstance(item, str):
            lines.append(item)
        else:
            lines += [item["line"].format(n=n) for n in range(1, item["times"] + 1)]
    return "\n".join(lines)


NOW = datetime(2027, 1, 7, 18, 30, tzinfo=timezone.utc)  # a Thursday


def _source(s: dict) -> Source:
    """``age_hours`` (default 0) is how long before the answer a message was sent;
    ``received_hours`` (default the same) how long before it the message was received.
    ``"send_time": "unknown"`` leaves only the second. Code from before messages had these
    times gets none."""
    s = {**s, "text": _text(s["text"])}
    age = s.pop("age_hours", 0)
    received = s.pop("received_hours", age)
    known = s.pop("send_time", "known") == "known"
    times = {f.name for f in fields(Source)}
    if s["kind"] in (USER_MESSAGE, EARLIER_MESSAGE) and "sent_at" in times:
        if known or "received_at" not in times:
            s["sent_at"] = NOW - timedelta(hours=age)
        if "received_at" in times:
            s["received_at"] = NOW - timedelta(hours=received)
    if s["kind"] == USER_MESSAGE and "answered_at" in times:
        s["answered_at"] = NOW
    return Source(**s)


def load_cases(path: Path = _CASES) -> list[dict]:
    """The cases with their texts expanded and their sources built."""
    cases = json.loads(Path(path).read_text(encoding="utf-8"))["cases"]
    return [
        {
            **case,
            "draft": _text(case["draft"]),
            "sources": [_source(s) for s in case["sources"]],
        }
        for case in cases
    ]


def _short(error: Exception) -> str:
    """Both ends of the message: a timeout repeats the whole prompt, and says why at the end."""
    text = f"{type(error).__name__}: {error}"
    return text if len(text) <= 300 else f"{text[:100]} [...] {text[-180:]}"


def _describe(verdict) -> dict | None:
    if verdict is None:
        return None
    return {
        "derived_type": verdict.derived_type.value,
        "grounded": verdict.grounded,
        "grounded_by": verdict.grounded_by,
        "contradicts": verdict.contradicts,
        "rationale": verdict.rationale,
    }


def _miss_kind(expected: str, got: str) -> str:
    if got == ASSERT and expected == DEMOTE:
        return "false_accepts"
    if got == DEMOTE:
        return "false_demotions"
    return "other_misses"


def run_case(case: dict, *, temperature: int, drop: frozenset[str] = frozenset(),
             judge_fn=judge_claims, rewrite_fn=demote_to_question) -> dict:
    """One case through the gate once, without the sources of the kinds in ``drop``:
    ``{"counts", "misses", "errors"}``."""
    sources = [s for s in case["sources"] if s.kind not in drop]
    counts: Counter = Counter()
    errors: list[str] = []
    verdicts: dict = {}
    no_verdicts = False

    def failed(calls: list[Exception]) -> None:
        counts["failed_judge"] += len(calls)
        errors.extend(f"judge: {_short(e)}" for e in calls)

    def judge(claims, srcs):
        nonlocal no_verdicts
        try:
            out = judge_fn(claims, srcs)
        except Exception as e:  # noqa: BLE001 - any failure of the call is counted, never hidden
            no_verdicts = True
            failed(getattr(e, "errors", None) or [e])
            raise
        if getattr(out, "failures", ()):  # one of the two calls
            failed([e for _, e in out.failures])
        for v in out:
            verdicts[v.claim_id] = v
            if not v.grounded and v.grounded_by and v.derived_type.value in LISTED:
                counts[LISTED[v.derived_type.value]] += 1
        return out

    def rewrite(claim, srcs):
        counts["rewrites"] += 1
        try:
            return rewrite_fn(claim, srcs)
        except Exception as e:  # noqa: BLE001
            # The claim is already demoted; only its question is missing. Keep the
            # decisions of the run. (In the coach the claim is left out.)
            counts["failed_rewrite"] += 1
            errors.append(f"rewrite: {_short(e)}")
            return "(rewrite failed)?"

    misses: list[dict] = []
    try:
        result = run_gate(case["draft"], sources, temperature=temperature,
                          judge_fn=judge, rewrite_fn=rewrite)
    except Exception:
        if not no_verdicts:
            raise  # not the judge: a bug, not a result
        return {"counts": counts, "misses": misses, "errors": errors}

    for d in result.decisions:
        got, expected = d.action.value, case["expect"][d.claim_id]
        counts["judged"] += 1
        counts[{ASSERT: "accepted", READ: "read", DEMOTE: "demoted"}[got]] += 1
        if got != expected:
            kind = _miss_kind(expected, got)
            counts[kind] += 1
            misses.append({"claim_id": d.claim_id, "kind": kind, "expected": expected,
                           "got": got, "verdict": _describe(verdicts.get(d.claim_id))})
    return {"counts": counts, "misses": misses, "errors": errors}


def evaluate(cases: list[dict], *, temperature: int, repeat: int, workers: int,
             drop: frozenset[str] = frozenset(), judge_fn=judge_claims,
             rewrite_fn=demote_to_question) -> dict:
    """Every case ``repeat`` times. ``{"cases": [{id, counts, misses, errors}], "total"}``."""
    jobs = [(case, n) for case in cases for n in range(1, repeat + 1)]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        runs = list(pool.map(
            lambda job: run_case(job[0], temperature=temperature,
                                 drop=drop,
                                 judge_fn=judge_fn, rewrite_fn=rewrite_fn),
            jobs,
        ))
    by_id = {c["id"]: {"id": c["id"], "counts": Counter(), "misses": [], "errors": []} for c in cases}
    total: Counter = Counter()
    for (case, n), run in zip(jobs, runs):
        row = by_id[case["id"]]
        row["counts"] += run["counts"]
        total += run["counts"]
        row["misses"] += [{"repeat": n, **m} for m in run["misses"]]
        row["errors"] += [{"repeat": n, "error": e} for e in run["errors"]]
    return {"cases": list(by_id.values()), "total": total, "repeat": repeat}


def format_report(report: dict) -> str:
    out = ["| case | " + " | ".join(COLUMNS.values()) + " |", "|---" * (len(COLUMNS) + 1) + "|"]
    for name, counts in [(r["id"], r["counts"]) for r in report["cases"]] + [("TOTAL", report["total"])]:
        out.append(f"| {name} | " + " | ".join(str(counts[k]) for k in COLUMNS) + " |")
    out += ["", LEGEND, "", "Verdicts with grounded=false that list a source all the same: "
            + ", ".join(f"{report['total'][key]} {key.split('_')[0]}" for key in LISTED.values())]
    out += ["", "MISSES"]
    lines: list[str] = []
    for row in report["cases"]:
        times = Counter((m["claim_id"], m["kind"]) for m in row["misses"])
        for m in sorted(row["misses"], key=lambda m: (m["claim_id"], m["repeat"])):
            n = times[(m["claim_id"], m["kind"])]
            lines.append(
                f"{row['id']} {m['claim_id']} {m['kind']} ({n} of {report['repeat']} repeats), "
                f"repeat {m['repeat']}: expected {m['expected']}, got {m['got']}; verdict "
                f"{json.dumps(m['verdict'], ensure_ascii=False) if m['verdict'] else 'none returned'}"
            )
    out += lines or ["(none)"]
    out += ["", "FAILED CALLS"]
    out += [f"{r['id']} repeat {e['repeat']}: {e['error']}"
            for r in report["cases"] for e in r["errors"]] or ["(none)"]
    return "\n".join(out)


def _main() -> None:
    ap = argparse.ArgumentParser(description="Evaluate the user's message as a grounding source (real judge).")
    ap.add_argument("--without-user-message", action="store_true",
                    help="drop the user_message sources, as the judge got them before")
    ap.add_argument("--without-earlier-messages", action="store_true",
                    help="drop the earlier_user_message sources, as the judge got them before")
    ap.add_argument("--cases", default=_CASES.name, metavar="FILE",
                    help="message_cases.json (default) or conversation_cases.json, in this directory")
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--temperature", type=int, default=5)
    ap.add_argument("--workers", type=int, default=3)
    args = ap.parse_args()
    drop = {USER_MESSAGE} if args.without_user_message else set()
    drop |= {EARLIER_MESSAGE} if args.without_earlier_messages else set()
    report = evaluate(load_cases(_CASES.parent / args.cases), temperature=args.temperature,
                      repeat=args.repeat, workers=args.workers, drop=frozenset(drop))
    print(f"message_eval: {args.cases}, temperature {args.temperature}, repeat {args.repeat}, "
          f"dropped sources: {', '.join(sorted(drop)) or 'none'}\n")
    print(format_report(report))


if __name__ == "__main__":
    _main()

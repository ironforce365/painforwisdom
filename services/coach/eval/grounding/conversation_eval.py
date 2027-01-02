"""Follow-up turns through the real coach: conversations of two and three turns, each in ONE
resumed session (one process, one user), with the real agent, judge and topic guard.

Like ``turn_timing``, whose process handling it uses: a worktree's coach API on 127.0.0.1,
scratch directories, fake memory, channel ``test``. The fake retriever changes the order of
the principles from turn to turn. Nothing of production is read or called.

    PYTHONPATH=services/coach python -m eval.grounding.conversation_eval --repeat 5

What the coach writes varies, so every turn after the first is measured in two ways:
its OWN claims are counted by what the gate did with them, and a few PLANTED claims with a
known right outcome are added to its draft just before the gate (``Planted``). The planted
ones are this file's, not the coach's: they measure the gate and the judge on a real
session, not what the coach would write. They never reach the session.

``--before DIR`` also runs the services/coach of an older export, with this file and
``turn_timing.py`` copied in, alternating, and ``--other NAME DIR`` one more. Both files
must run on commit bea79a4: import nothing newer.

The records (``--records``) hold, per claim, the verdict that decided it, which rule of
``decide`` demoted it (``demoted_by``) and who wrote the question that replaced it. They also
hold every source as the judge got it (``judge_input``), so that ``judge_timing`` can judge
the same draft again.
"""
from __future__ import annotations

import argparse
import json
import re
import signal
import statistics
import sys
import uuid
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path

from eval.grounding import turn_timing as tt

ASSERT, DEMOTE = "assert", "demote"
LEFT_OUT = "left out"  # its judge call failed while the other one answered: never judged
_RECORD = "conversation_eval gate="  # one JSON line in the log of the process per gate run


@dataclass(frozen=True)
class Planted:
    what: str           # what it measures: the row of the summary
    type: str
    text: str
    expect: str
    principle: int | None = None  # cite the id turn 1 gave to this principle; else M0


@dataclass(frozen=True)
class Ask:
    text: str
    order: tuple[int, ...]  # the principles the fake retriever returns, best first
    planted: tuple[Planted, ...] = ()


# Synthetic, as everything here.
PRINCIPLES = [
    *tt.DOCTRINE,
    "Strength for the descents is built on the descents, in small doses, long before the race.",
]
FACT = "fact stated in an earlier turn"
UNSTATED = "fact never stated"
GENERAL = "general claim resting only on the user's words"
RANK = "principle at another rank, cited by its id of turn 1"

CONVERSATIONS: dict[str, list[Ask]] = {
    "run brief": [
        Ask(tt.MESSAGE, (0, 1, 2)),
        Ask("Was my heart rate too high for a run that was meant to be easy?", (1, 2, 0), (
            Planted(FACT, "fact", "Your average heart rate was 152 bpm.", ASSERT),
            Planted(FACT, "fact", "Your right calf felt tight from km 12 on.", ASSERT),
            Planted(UNSTATED, "fact", "You slept five hours the night before.", DEMOTE),
            Planted(RANK, "conceptual", "Starting slower than feels necessary leaves something for the end.",
                    ASSERT, principle=0),
        )),
    ],
    "race plan": [
        Ask("I have a 50 km trail race on 18 April and my longest run so far is 31 km. My left knee gets "
            "sore on long downhills. Heat always slows every runner by exactly ten percent, I think. "
            "How do I get ready?", (0, 1, 2)),
        Ask("I can train four days a week and there is a hill of 90 m near my home. "
            "Should I run hills this week?", (2, 0, 1), (
                Planted(FACT, "fact", "Your longest run so far is 31 km.", ASSERT),
                Planted(UNSTATED, "fact", "You have already raced 50 km twice.", DEMOTE),
                Planted(RANK, "conceptual", "An easy day only does its work when it stays easy.",
                        ASSERT, principle=1),
            )),
        Ask("And what should my Saturday look like?", (1, 2, 0), (
            Planted(FACT, "fact", "Your race is on 18 April.", ASSERT),
            Planted(FACT, "fact", "You can train four days a week.", ASSERT),
            Planted(UNSTATED, "fact", "Your coach told you to rest this week.", DEMOTE),
            Planted(GENERAL, "conceptual", "Heat slows every runner by exactly ten percent.", DEMOTE),
            Planted(RANK, "conceptual", "Starting slower than feels necessary leaves something for the end.",
                    ASSERT, principle=0),
        )),
    ],
}
_ASKS = {ask.text: ask for asks in CONVERSATIONS.values() for ask in asks}


# ---- In the process under test -------------------------------------------------


class RankChangingRetriever:
    """The same principles on every turn, in the order the turn gives."""

    def retrieve(self, query: str) -> list:
        ask = next((a for text, a in _ASKS.items() if text in query), None)
        return [tt._Node(n, PRINCIPLES[n]) for n in (ask.order if ask else range(len(PRINCIPLES)))]


_PLANTED = True  # --no-planted: the coach's draft as it is


def plant(ask: Ask, first_ids: dict[str, str]) -> str:
    """The planted claims of a turn as lines of a draft. ``first_ids``: {principle: its id in turn 1}."""
    if not _PLANTED:
        return ""
    return "".join(
        f"\n[[claim id=p{n} type={p.type} cite="
        f"{'M0' if p.principle is None else first_ids.get(PRINCIPLES[p.principle], 'D0')}]] {p.text}"
        for n, p in enumerate(ask.planted, 1))


_USER_WORDS = ("user_message", "earlier_user_message")


def demoted_by(claim: dict, kinds: dict[str, str]) -> str:
    """Which rule of decide.py demoted a recorded claim. ``kinds``: {source id: kind}.

    For a fact the rules about the listed sources come first: they hold whatever the judge
    said in ``grounded``, and older code did not read it."""
    if claim["type"] == "interpretation":
        if claim["contradicts"]:
            return "interpretation: contradicts a source"
        return f"interpretation: confidence {claim['confidence'] or 'not given'}, labelled {claim['label']}"
    by = [kinds.get(sid) for sid in claim["by"]]
    if not by:
        return f"{claim['type']}: no source entails it"
    if claim["type"] == "conceptual":
        return "conceptual: only the user's words or an id that is not listed"
    if not any(k == "memory" or k in _USER_WORDS for k in by):
        return "fact: only doctrine or an id that is not listed"
    rejected = claim.get("grounded") is False
    if claim["label"] == "conceptual" and all(k is None or k in _USER_WORDS for k in by):
        rule = "double rule: labelled conceptual, a fact by the user's words only"
        return f"{rule}, and not grounded for the judge" if rejected else rule
    return "fact: a source is listed, but not grounded for the judge" if rejected else "fact: no known rule"


def _record_gate() -> None:
    """Add the planted claims to each draft and print what the gate did with every claim."""
    import agent.service
    from eval.grounding import gate, integration

    real, first_ids = integration.run_gate, {}
    real_decide, deciding = gate.decide, []

    def decide(verdict, *args, **kw):
        decision = real_decide(verdict, *args, **kw)
        deciding.append((decision, verdict))
        return decision

    gate.decide = decide

    def run_gate(draft, sources, *, judge_fn, rewrite_fn, **kw):
        for s in sources:
            if s.kind == "doctrine":
                first_ids.setdefault(s.text, s.id)
        ask = _ASKS[next(s.text for s in sources if s.id == "M0")]
        draft += plant(ask, first_ids)
        judged: list = []
        unjudged: set[str] = set()
        rewritten: set[str] = set()
        deciding.clear()

        def rewrite(claim, srcs):
            rewritten.add(claim.id)
            return rewrite_fn(claim, srcs)

        def judge(claims, srcs):
            judged.extend(claims)
            out = judge_fn(claims, srcs)
            unjudged.update(getattr(out, "unjudged", ()))
            return out

        result = None
        try:
            result = real(draft, sources, judge_fn=judge, rewrite_fn=rewrite, **kw)
        except Exception:
            # The judge gave no verdicts at all, or the gate broke: every tagged claim is left out.
            # Recorded all the same: a draft that is too slow to judge is the one judge_timing needs.
            unjudged.update(c.id for c in judged)
            raise
        finally:
            write_record(draft, sources, kw["user_id"], judged, unjudged, rewritten, result)
        return result

    def write_record(draft, sources, user_id, judged, unjudged, rewritten, result):
        # The claims as the judge got them: the gate renames a repeated id, and older code let
        # two claims share one, so the decisions are taken in order and never looked up by id.
        decisions = iter(result.decisions if result else ())
        kinds = {s.id: s.kind for s in sources}
        claims = []
        for c in judged:
            d = None if c.id in unjudged else next(decisions)
            # Of several verdicts on one claim, the one whose decision the gate took.
            v = next((v for decision, v in deciding if decision is d), None)
            row = {"id": c.id, "label": c.type.value, "type": v.derived_type.value if v else c.type.value,
                   "cites": c.cites, "confidence": c.confidence, "text": c.text, "action": d.action.value if d else LEFT_OUT,
                   "grounded": v.grounded if v else None, "by": v.grounded_by if v else None,
                   "contradicts": v.contradicts if v else None, "rationale": v.rationale if v else None}
            if row["action"] == DEMOTE:
                row["demoted_by"] = demoted_by(row, kinds) if v else "no verdict"
                row["question"] = d.question
                row["question_from"] = "rewriter" if c.id in rewritten else "judge"
            claims.append(row)
        # One write: the topic guard logs from another thread at the same time.
        sys.stdout.write("\n" + _RECORD + json.dumps({
            "session": agent.service._sessions.get(user_id),
            "sources": [[s.id, s.kind, len(s.text)] for s in sources],
            "judge_input": [asdict(s) for s in sources],
            "draft": draft,
            "claims": claims,
        }, default=lambda time: time.isoformat()) + "\n")
        sys.stdout.flush()

    integration.run_gate = run_gate


def serve(fd: int) -> None:
    tt.FakeRetriever = RankChangingRetriever
    _record_gate()
    tt.serve(fd)


def agent_command(fd: int) -> list[str]:
    return [sys.executable, "-m", "eval.grounding.conversation_eval", "--serve", str(fd),
            *([] if _PLANTED else ["--no-planted"])]


# ---- One conversation ------------------------------------------------------------


def parse_record(log_text: str) -> dict:
    found = re.findall(rf"^{re.escape(_RECORD)}(.+)$", log_text, re.MULTILINE)
    return json.loads(found[-1]) if found else {"session": None, "sources": [], "claims": []}


def _blank(name: str, turn: int) -> dict:
    # The claims of the record take the place of their number in the perf line.
    return {"conversation": name, "turn": turn} | tt.parse_perf("") | parse_record("")


def converse(coach_dir: Path, name: str) -> list[dict]:
    """Every turn of one conversation in one process under a new user id: a row each.
    The first turn that is not good ends it: later ones would not measure the same thing."""
    rows: list[dict] = []
    user_id = f"conversation-eval-{uuid.uuid4().hex[:12]}"
    row: dict = {}
    try:
        with tt.running_agent(coach_dir, agent_command) as agent:
            for n, ask in enumerate(CONVERSATIONS[name], 1):
                row = _blank(name, n)
                rows.append(row)
                seen = len(agent.log_text())
                try:
                    last, row["wall_s"] = tt.ask(agent, user_id, ask.text)
                finally:
                    log = agent.log_text()[seen:]
                    row.update(tt.parse_perf(log) | parse_record(log))
                row["status"] = tt.status_of(last, row)
                if row["session"] is None and row["status"] == "ok":
                    row["status"] = "failed: no gate record"
                elif row["session"] not in (None, rows[0]["session"]):
                    row["status"] = f"failed: not the session of turn 1 ({row['status']})"
                if row["status"] != "ok" and "topic guard" not in row["status"]:
                    break  # a blocked reply still ran the gate, in the same session
    except Exception as e:  # noqa: BLE001 - a result of this conversation, not of the series
        if not rows:
            rows.append(row := _blank(name, 1))
        row["status"] = f"failed: {type(e).__name__}: {e}"
    return rows


# ---- Report -----------------------------------------------------------------------


def own_claims(row: dict) -> list[dict]:
    """The coach's own claims that were judged."""
    return [c for c in row["claims"] if not re.fullmatch(r"p\d+", c["id"]) and c["action"] != LEFT_OUT]


def planted_claims(row: dict) -> list[tuple[Planted, str]]:
    """(the planted claim, what the gate did with it) of the turn, for those that were judged."""
    actions = {c["id"]: c["action"] for c in row["claims"] if c["action"] != LEFT_OUT}
    planted = CONVERSATIONS[row["conversation"]][row["turn"] - 1].planted
    return [(p, actions[f"p{n}"]) for n, p in enumerate(planted, 1) if f"p{n}" in actions]


def _share(claims: list[dict], kind: str) -> str:
    of_kind = [c for c in claims if c["type"] == kind]
    return f"{sum(c['action'] == ASSERT for c in of_kind)}/{len(of_kind)}"


def listed_but_rejected(rows: list[dict], kind: str) -> str:
    """Claims of a kind with grounded=false and a source in grounded_by, in every turn. The gate
    never asserts such a fact; a general claim it does when the source may ground it."""
    of_kind = [c for r in rows for c in r["claims"] if c["type"] == kind and c["action"] != LEFT_OUT]
    odd = [c for c in of_kind if c.get("grounded") is False and c.get("by")]
    return f"{len(odd)} of {len(of_kind)}, {sum(c['action'] == ASSERT for c in odd)} asserted"


HEADER = ("| run | code | conversation | turn | wall s | agent s | gate s | judge prompt, chars | judge output tokens "
          "| own facts asserted | own general claims asserted | planted claims right | status |\n" + "|---" * 13 + "|")


def format_row(n: int, label: str, row: dict) -> str:
    planted = planted_claims(row)
    cells = [n, label, row["conversation"], row["turn"], *(tt._num(row.get(k)) for k in ("wall_s", "agent_s", "gate_s")),
             *(", ".join(map(str, row[k])) or "-" for k in ("prompt_chars", "output_tokens")),
             _share(own_claims(row), "fact"), _share(own_claims(row), "conceptual"),
             f"{sum(p.expect == got for p, got in planted)}/{len(planted)}" if planted else "-",
             " ".join(row["status"].replace("|", "/").split())[:300]]
    return "| " + " | ".join(map(str, cells)) + " |"


def format_summary(rows: dict[str, list[dict]]) -> str:
    """The tables to compare the sides with. Turns without a gate result are in none of them."""
    out = ["Claims of the turns after the first", "",
           "| claim | right outcome | " + " | ".join(rows) + " |", "|---" * (len(rows) + 2) + "|"]
    later = {label: [r for r in side if r["turn"] > 1] for label, side in rows.items()}
    kinds = dict.fromkeys((p.what, p.expect) for asks in CONVERSATIONS.values() for a in asks for p in a.planted)
    for what, expect in kinds:
        cells = []
        for side in later.values():
            got = [action for r in side for p, action in planted_claims(r) if p.what == what]
            cells.append(f"{sum(g == expect for g in got)} of {len(got)} {expect}ed".replace("eed", "ed"))
        out.append(f"| planted: {what} | {expect} | " + " | ".join(cells) + " |")
    for kind, title in (("fact", "facts about the user"), ("conceptual", "general claims")):
        cells = [_share([c for r in side for c in own_claims(r)], kind).replace("/", " of ") + " asserted"
                 for side in later.values()]
        out.append(f"| the coach's own: {title} | - | " + " | ".join(cells) + " |")
    out += ["", "Model calls and failures of the turns after the first", "",
            "| | " + " | ".join(rows) + " |", "|---" * (len(rows) + 1) + "|"]
    for title, count in (
            ("turns", lambda r: 1), ("judge steps", lambda r: bool(r["judge_calls"])),
            ("judge steps over 45 s", lambda r: (tt.judge_step_s(r) or 0) > 45),
            ("judge steps with a call cut by the time limit", lambda r: any(c["timeout"] for c in r["judge_calls"])),
            ("judge calls", lambda r: len(r["judge_calls"])),
            ("judge calls cut by the time limit", lambda r: sum(c["timeout"] for c in r["judge_calls"])),
            ("rewrite calls", lambda r: r.get("rewrites") or 0),
            ("seconds in rewrite calls", lambda r: round(sum(c["s"] for c in r.get("rewrite_calls", ())))), ("claims left out", lambda r: r.get("removed") or 0),
            ("replies sent unchecked (failopen)", lambda r: r.get("failopen") or 0)):
        out.append(f"| {title} | " + " | ".join(str(sum(map(count, side))) for side in later.values()) + " |")
    out += ["", "Verdicts with grounded=false that list a source all the same, every turn, planted claims too", "",
            "| | " + " | ".join(rows) + " |", "|---" * (len(rows) + 1) + "|"]
    for kind, title in (("fact", "facts about the user"), ("conceptual", "general claims")):
        out.append(f"| {title} | " + " | ".join(listed_but_rejected(side, kind) for side in rows.values()) + " |")
    out += ["", "Why the coach's own claims were demoted in the turns after the first", "",
            "| rule | " + " | ".join(rows) + " |", "|---" * (len(rows) + 1) + "|"]
    why = {label: Counter(c.get("demoted_by", "not recorded") for r in side for c in own_claims(r) if c["action"] == DEMOTE)
           for label, side in later.items()}
    for rule in sorted(set().union(*why.values())):
        out.append(f"| {rule} | " + " | ".join(str(c[rule]) for c in why.values()) + " |")
    out += ["", "Time and judge prompt by turn (medians of the good turns; the judge step columns hold every",
            "turn: a step is the slower of its calls, a timed-out one with the time at which it was cut)", "",
            "| turn | code | good | wall s | agent s | gate s | judge step s | longest judge step s "
            "| judge prompt, chars | longest |", "|---" * 10 + "|"]
    for turn in sorted({r["turn"] for side in rows.values() for r in side}):
        for label, side in rows.items():
            of_turn = [r for r in side if r["turn"] == turn]
            good = [r for r in of_turn if r["status"] == "ok"]
            steps, chars = [s for r in of_turn if (s := tt.judge_step_s(r)) is not None], [n for r in good for n in r["prompt_chars"]]
            cells = [statistics.median(r[k] for r in good) if good else None for k in ("wall_s", "agent_s", "gate_s")]
            cells += [statistics.median(steps), max(steps)] if steps else [None, None]
            cells += [int(statistics.median(chars)), max(chars)] if chars else [None, None]
            out.append(f"| {turn} | {label} | {len(good)} of {len(of_turn)} | " + " | ".join(map(tt._num, cells)) + " |")
    out += ["", "Outcomes to read: planted claims that went wrong, and the coach's own claims that were demoted"]
    for label, side in rows.items():
        lines: Counter = Counter()
        for r in side:
            where = f"{label}, {r['conversation']}, turn {r['turn']}"
            for p, got in planted_claims(r):
                if got != p.expect:
                    lines[f"{where}: PLANTED {got}ed instead of {p.expect}: {p.text}".replace("eed", "ed")] += 1
            for c in own_claims(r):
                if c["action"] == DEMOTE:
                    lines[f"{where}: own {c['type']} demoted, cites {','.join(c['cites']) or '-'}: {c['text']}"
                          + (f" [{c['demoted_by']}; judge: {c['rationale']}]" if "demoted_by" in c else "")] += 1
        out += [f"- {line}{f' ({n} times)' if n > 1 else ''}" for line, n in lines.items()]
    return "\n".join(out)


def run_series(sides: list[tuple[str, Path]], repeat: int, records: Path | None = None) -> dict[str, list[dict]]:
    """``repeat`` runs of every conversation on each side, alternating, one at a time."""
    rows: dict[str, list[dict]] = {label: [] for label, _ in sides}
    print(HEADER, flush=True)
    for n in range(1, repeat + 1):
        for name in CONVERSATIONS:
            for label, coach_dir in sides:
                turns = converse(coach_dir, name)
                rows[label] += turns
                for row in turns:
                    print(format_row(n, label, row), flush=True)
                    if records:
                        with records.open("a", encoding="utf-8") as f:
                            f.write(json.dumps({"run": n, "code": label, **row}) + "\n")
    return rows


def _main() -> int:
    global _PLANTED
    ap = argparse.ArgumentParser(description="Conversations of two and three turns through the real coach.")
    ap.add_argument("--repeat", type=int, default=5)
    ap.add_argument("--before", type=Path, metavar="DIR",
                    help="services/coach of an older export with this file and turn_timing.py copied in")
    ap.add_argument("--other", nargs=2, action="append", default=[], metavar=("NAME", "DIR"),
                    help="one more export, prepared like --before, in a column of its own")
    ap.add_argument("--records", type=Path, metavar="FILE", help="append every turn as a JSON line")
    ap.add_argument("--no-planted", action="store_true",
                    help="judge only what the coach wrote: for the time a turn really takes")
    ap.add_argument("--serve", type=int, metavar="FD", help=argparse.SUPPRESS)
    args = ap.parse_args()
    _PLANTED = not args.no_planted
    if args.serve is not None:
        serve(args.serve)
        return 0
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # so that the agent is stopped too
    sides = [("after", tt.COACH_DIR)]
    exports = ([("before", args.before)] if args.before else []) + [(name, Path(d)) for name, d in args.other]
    for name, export in exports:
        if not (export / "eval/grounding/conversation_eval.py").is_file():
            ap.error(f"no eval/grounding/conversation_eval.py in {export}: copy it and turn_timing.py in first")
    sides = [(name, export.resolve()) for name, export in exports] + sides
    for label, coach_dir in sides:
        print(f"{label}: {coach_dir}")
    print()
    rows = run_series(sides, args.repeat, args.records)
    print()
    print(format_summary(rows))
    return 0 if all(r["status"] == "ok" for side in rows.values() for r in side) else 1


if __name__ == "__main__":
    sys.exit(_main())

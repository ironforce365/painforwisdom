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
``turn_timing.py`` copied in, alternating. Both must run on commit bea79a4: import
nothing newer.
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
from dataclasses import dataclass
from pathlib import Path

from eval.grounding import turn_timing as tt

ASSERT, DEMOTE = "assert", "demote"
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


def _record_gate() -> None:
    """Add the planted claims to each draft and print what the gate did with every claim."""
    import agent.service
    from eval.grounding import integration
    from eval.grounding.segmenter import segment

    real, first_ids = integration.run_gate, {}

    def run_gate(draft, sources, *, judge_fn, **kw):
        for s in sources:
            if s.kind == "doctrine":
                first_ids.setdefault(s.text, s.id)
        ask = _ASKS[next(s.text for s in sources if s.id == "M0")]
        draft += plant(ask, first_ids)
        verdicts: dict = {}

        def judge(claims, srcs):
            out = judge_fn(claims, srcs)
            verdicts.update({v.claim_id: v for v in out})
            return out

        result = real(draft, sources, judge_fn=judge, **kw)
        actions = {d.claim_id: d.action.value for d in result.decisions}
        # One write: the topic guard logs from another thread at the same time.
        sys.stdout.write("\n" + _RECORD + json.dumps({
            "session": agent.service._sessions.get(kw["user_id"]),
            "sources": [[s.id, s.kind, len(s.text)] for s in sources],
            "claims": [{"id": c.id, "label": c.type.value,
                        "type": verdicts[c.id].derived_type.value if c.id in verdicts else c.type.value,
                        "cites": c.cites, "text": c.text, "action": actions.get(c.id),
                        "by": verdicts[c.id].grounded_by if c.id in verdicts else None}
                       for c in segment(draft)[0]],
        }) + "\n")
        sys.stdout.flush()
        return result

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
    return [c for c in row["claims"] if not re.fullmatch(r"p\d+", c["id"])]


def planted_claims(row: dict) -> list[tuple[Planted, str]]:
    """(the planted claim, what the gate did with it) of the turn."""
    actions = {c["id"]: c["action"] for c in row["claims"]}
    planted = CONVERSATIONS[row["conversation"]][row["turn"] - 1].planted
    return [(p, actions[f"p{n}"]) for n, p in enumerate(planted, 1) if f"p{n}" in actions]


def _share(claims: list[dict], kind: str) -> str:
    of_kind = [c for c in claims if c["type"] == kind]
    return f"{sum(c['action'] == ASSERT for c in of_kind)}/{len(of_kind)}"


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
    out += ["", "Time and judge prompt by turn (medians of the good turns; the judge call columns hold every call,",
            "a timed-out one with the time at which it was cut)", "",
            "| turn | code | good | wall s | agent s | gate s | judge call s | longest judge call s "
            "| judge prompt, chars | longest |", "|---" * 10 + "|"]
    for turn in sorted({r["turn"] for side in rows.values() for r in side}):
        for label, side in rows.items():
            of_turn = [r for r in side if r["turn"] == turn]
            good = [r for r in of_turn if r["status"] == "ok"]
            calls, chars = [c["s"] for r in of_turn for c in r["judge_calls"]], [n for r in good for n in r["prompt_chars"]]
            cells = [statistics.median(r[k] for r in good) if good else None for k in ("wall_s", "agent_s", "gate_s")]
            cells += [statistics.median(calls), max(calls)] if calls else [None, None]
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
                    lines[f"{where}: own {c['type']} demoted, cites {','.join(c['cites']) or '-'}: {c['text']}"] += 1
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
    if args.before:
        before = args.before.resolve()
        if not (before / "eval/grounding/conversation_eval.py").is_file():
            ap.error(f"no eval/grounding/conversation_eval.py in {before}: copy it and turn_timing.py in first")
        sides.insert(0, ("before", before))
    for label, coach_dir in sides:
        print(f"{label}: {coach_dir}")
    print()
    rows = run_series(sides, args.repeat, args.records)
    print()
    print(format_summary(rows))
    return 0 if all(r["status"] == "ok" for side in rows.values() for r in side) else 1


if __name__ == "__main__":
    sys.exit(_main())

"""Timing of one first turn with a run brief: the real agent, judge and topic guard.

Each run starts the coach API of a worktree as a local process on 127.0.0.1 (gate and
topic guard on, scratch directories, fake memory, fake doctrine), sends one synthetic
question with a run brief to /turn/stream as a new user, reads the coach.perf lines and
stops the process. Nothing of production is read or called.

    PYTHONPATH=services/coach python -m eval.grounding.turn_timing --repeat 5

``--before DIR`` also times the coach in DIR (the services/coach of an older export, with
this file copied in), alternating: before, after, before, after. This file must run on
commit e301d01: import nothing newer.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import secrets
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

COACH_DIR = Path(__file__).resolve().parents[2]
PRODUCTION_PORTS = frozenset({8787, 8791})
START_LIMIT_S = 120.0
STOP_LIMIT_S = 10.0
# Longest silence on the stream: the service repeats its stage line every 15 s. The turn
# as a whole is bounded by the service (generation budget, then 60 s per judge or rewrite).
READ_TIMEOUT_S = 60.0

# Synthetic. Question first, then a brief shaped as a client sends one: a summary and laps.
_LAPS = [
    (1, "5:52", 138, 12), (2, "5:44", 143, 18), (3, "5:41", 146, 9), (4, "5:39", 149, 14),
    (5, "5:38", 150, 21), (6, "5:40", 151, 16), (7, "5:42", 152, 11), (8, "5:43", 153, 8),
    (9, "5:47", 154, 19), (10, "5:49", 154, 13), (11, "5:53", 155, 10), (12, "5:57", 156, 17),
    (13, "6:04", 157, 15), (14, "6:09", 158, 12), (15, "6:12", 159, 7), (16, "6:03", 163, 8),
]
MESSAGE = "\n".join([
    "Hi, this is my first time here. I wanted this one to be easy and it did not end easy. "
    "Did I pace it well, and what should I change next Saturday?",
    "",
    "<activity_brief>",
    "Activity: long run, Saturday, start 07:10",
    "Distance: 16.2 km",
    "Moving time: 1:34:20",
    "Stopped time: 2:45",
    "Average pace: 5:49 /km",
    "First half pace: 5:42 /km",
    "Second half pace: 5:57 /km",
    "Average heart rate: 152 bpm",
    "Max heart rate: 172 bpm",
    "Elevation gain: 210 m",
    "Average cadence: 168 spm",
    "Temperature: 19 C at the start, 25 C at the end",
    "Last 7 days: 4 runs, 38 km",
    "Previous long run: 13 km, 7 days earlier, average pace 5:55 /km",
    "Fuel: one gel at km 9, 500 ml of water",
    "Runner's note: right calf felt tight from km 12 to the end. Planned pace was 6:00 /km.",
    "Laps (km, pace, average heart rate, climb):",
    *(f"Lap {n}: pace {pace} /km, heart rate {hr} bpm, climb {climb} m" for n, pace, hr, climb in _LAPS),
    "</activity_brief>",
])
DOCTRINE = [
    "An even effort early on protects the last third of a long run. Starting slower than feels "
    "necessary leaves something for the end.",
    "An easy day only does its work when it stays easy. The urge to push it is information, not an order.",
]


# ---- The process under test --------------------------------------------------


class _Node:
    def __init__(self, n: int, text: str) -> None:
        self.metadata = {"slug": f"synthetic-principle-{n}"}
        self.score = 1.0
        self._text = text

    def get_content(self) -> str:
        return self._text


class FakeRetriever:
    def retrieve(self, _query: str) -> list[_Node]:
        return [_Node(n, text) for n, text in enumerate(DOCTRINE, 1)]


class FakeMemory:
    """A new user: nothing remembered, nothing kept."""

    def search(self, _user_id: str, _query: str, _limit: int = 5) -> list:
        return []

    def add(self, _user_id: str, _text: str) -> dict:
        return {}

    def delete(self, _user_id: str) -> dict:
        return {}


def _log_judge_calls() -> None:
    """Put the length of each judge prompt, as ``call_llm`` joins it, and the output tokens
    the CLI reports for it in the perf log. A call that was cut reports no tokens."""
    from types import SimpleNamespace

    from eval import llm
    from eval.grounding import judge
    from shared.perf import perf_count

    real_call, real_subprocess, prompts = judge.call_llm, llm.subprocess, set()

    def call_llm(**kw):
        prompt = f"{kw['system']}\n\n---\n\n{kw['user']}"
        prompts.add(prompt)
        perf_count("judge_prompt", len(prompt))
        return real_call(**kw)

    def run(cmd, **kw):
        proc = real_subprocess.run(cmd, **kw)
        if cmd[2] in prompts:  # the topic guard's call runs at the same time
            with contextlib.suppress(ValueError, KeyError, TypeError, AttributeError):
                usage = json.loads(proc.stdout)["usage"]
                perf_count("judge_output_tokens", usage["output_tokens"])
                perf_count("judge_thinking_tokens", usage["output_tokens_details"]["thinking_tokens"])
        return proc

    judge.call_llm = call_llm
    llm.subprocess = SimpleNamespace(run=run, TimeoutExpired=real_subprocess.TimeoutExpired)


def serve(fd: int) -> None:
    """Run the coach API with fake memory and doctrine on the bound socket ``fd``."""
    import logging

    import uvicorn

    import agent.memory
    import agent.retrieval
    import agent.service

    logging.basicConfig(level=logging.WARNING, stream=sys.stdout)
    logging.getLogger("eval.topic_guard").setLevel(logging.INFO)  # says when it blocked a reply
    agent.memory.set_client_for_tests(FakeMemory())
    agent.retrieval.set_retriever_for_tests(FakeRetriever())
    agent.retrieval.set_doctrine_retriever_for_tests(FakeRetriever())
    _log_judge_calls()
    print(f"turn_timing code={Path(agent.service.__file__).resolve()}", flush=True)
    server = uvicorn.Server(uvicorn.Config(agent.service.app, log_level="warning"))
    server.run(sockets=[socket.socket(fileno=fd)])


def agent_command(fd: int) -> list[str]:
    return [sys.executable, "-m", "eval.grounding.turn_timing", "--serve", str(fd)]


def agent_env(coach_dir: Path, scratch: Path, token: str) -> dict[str, str]:
    """The caller's environment without any coach, memory or API key setting of the host."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("COACH_", "MEM0_")) and k != "ANTHROPIC_API_KEY"}
    env.update({
        "PYTHONPATH": str(coach_dir),
        "PYTHONUNBUFFERED": "1",
        "COACH_API_TOKEN": token,
        "COACH_GROUNDING_GATE": "1",
        "COACH_TOPIC_GUARD": "1",
        "COACH_INBOX_ROOT": str(scratch / "inbox"),
        "COACH_VAULT_PATH": str(scratch / "vault"),
        "COACH_INDEX_STORAGE_DIR": str(scratch / "index"),
        "COACH_DOCTRINE_INDEX_DIR": str(scratch / "doctrine"),
        "COACH_GROUNDING_CORPUS_DIR": str(scratch / "corpus"),
        "COACH_VALIDATIONS_DIR": str(scratch / "validations"),
        "COACH_USER_MEMORY_DIR": str(scratch / "memory"),
        "COACH_USAGE_LOG": str(scratch / "usage.jsonl"),
        "MEM0_API_URL": "http://127.0.0.1:9",  # never used; nothing listens there
    })
    return env


def _free_socket() -> socket.socket:
    while True:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        if sock.getsockname()[1] not in PRODUCTION_PORTS:
            return sock
        sock.close()


def _stop(proc: subprocess.Popen) -> None:
    """Stop the process and everything it started (it leads its own process group)."""
    for sig in (signal.SIGTERM, signal.SIGKILL):  # the second also reaches a CLI left behind
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, sig)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=STOP_LIMIT_S)


class Agent:
    def __init__(self, url: str, token: str, log: Path) -> None:
        self.url, self.token, self._log = url, token, log

    def log_text(self) -> str:
        return self._log.read_text(encoding="utf-8", errors="replace")


def _wait_ready(agent: Agent, proc: subprocess.Popen, coach_dir: Path) -> None:
    import httpx

    deadline = time.monotonic() + START_LIMIT_S
    while True:
        if proc.poll() is not None:
            raise RuntimeError(f"the agent exited at start ({proc.returncode}): {agent.log_text()[-500:]}")
        with contextlib.suppress(httpx.HTTPError):
            if httpx.get(f"{agent.url}/health", timeout=2, trust_env=False).status_code == 200:
                break
        if time.monotonic() > deadline:
            raise RuntimeError(f"the agent did not start: {agent.log_text()[-500:]}")
        time.sleep(0.1)
    code = re.search(r"^turn_timing code=(.+)$", agent.log_text(), re.MULTILINE)
    if not code or not Path(code.group(1)).is_relative_to(coach_dir):
        raise RuntimeError(f"the agent runs {code.group(1) if code else 'unknown code'}, not {coach_dir}")


@contextlib.contextmanager
def running_agent(coach_dir: Path, command=None):
    """The coach of ``coach_dir`` on a free local port; stopped on the way out, always.
    ``command`` replaces ``agent_command``."""
    with tempfile.TemporaryDirectory(prefix="coach-turn-timing-") as tmp:
        scratch = Path(tmp)
        cwd = scratch / "cwd"  # empty, so the CLI loads no project settings or CLAUDE.md
        cwd.mkdir()
        log, token = scratch / "agent.log", secrets.token_hex(16)
        with _free_socket() as sock, log.open("wb") as out:
            port = sock.getsockname()[1]
            proc = subprocess.Popen(
                (command or agent_command)(sock.fileno()), env=agent_env(coach_dir, scratch, token), cwd=cwd,
                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                pass_fds=(sock.fileno(),), start_new_session=True,
            )
        try:
            agent = Agent(f"http://127.0.0.1:{port}", token, log)
            _wait_ready(agent, proc, coach_dir)
            yield agent
        finally:
            _stop(proc)


# ---- One run -----------------------------------------------------------------


def ask(agent: Agent, user_id: str, text: str = MESSAGE) -> tuple[dict, float]:
    """Send the question as a message sent now, which is what the bot does; ``(last line of the stream, seconds until it came)``."""
    import httpx

    last: dict = {}
    started = time.monotonic()
    with httpx.stream(
        "POST", f"{agent.url}/turn/stream", timeout=READ_TIMEOUT_S, trust_env=False,
        headers={"Authorization": f"Bearer {agent.token}"},
        # An agent from before the field ignores it.
        json={"user_id": user_id, "text": text, "channel": "test",
              "sent_at": datetime.now(timezone.utc).isoformat()},
    ) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if line.strip():
                last = json.loads(line)
    return last, time.monotonic() - started


def parse_perf(log_text: str) -> dict:
    """The figures of one turn from the coach.perf lines of its log."""
    out: dict = {"judge_calls": [], "rewrite_calls": [], "prompt_chars": [], "output_tokens": [],
                 "thinking_tokens": [], "guard": "", "gate_lines": 0}
    for step, rest in re.findall(r"\bperf step=(\S+)(.*)", log_text):
        f = dict(re.findall(r"(\w+)=(\S+)", rest))
        if step == "llm_subprocess" and f.get("kind") in ("judge", "rewrite"):
            out[f["kind"] + "_calls"].append({"s": int(f["ms"]) / 1000, "timeout": f.get("error") == "TimeoutExpired"})
        elif step == "judge_prompt":
            out["prompt_chars"].append(int(f["n"]))
        elif step in ("judge_output_tokens", "judge_thinking_tokens"):
            out[step.removeprefix("judge_")].append(int(f["n"]))
        elif step == "agent_stream":
            out["agent_s"] = int(f["ms"]) / 1000
        elif step == "gate_judge":
            out["gate_lines"] += 1
            out["gate_s"] = int(f["ms"]) / 1000
            out.update({k: int(f[k]) for k in ("claims", "demoted", "rewrites", "removed", "failopen", "bad_tags",
                                              "store_failed") if k in f})
            out.update({"judge_error": k for k in f if k.startswith("judge_") or k == "gate_error"})
    if "topic guard classify failed" in log_text:
        out["guard"] = "fail-open (topic guard)"
    elif "topic guard blocked reply" in log_text:
        out["guard"] = "blocked by the topic guard"
    return out


def status_of(last: dict, perf: dict) -> str:
    """``ok``, or why the run is not a good one."""
    if not last.get("done"):
        return "failed: the stream ended without a done line"
    if last.get("error"):
        return f"failed: {last['error']}"
    if last.get("crisis"):
        return "failed: crisis reply, no turn ran"
    if perf.get("failopen"):
        return "FAIL-OPEN: reply sent ungated"
    if perf.get("judge_error"):
        return f"{perf['judge_error'].split('_')[0].upper()} FAILED: {perf.get('removed')} tagged claims left out"
    if perf["gate_lines"] != 1 or "failopen" not in perf:
        return "failed: no complete gate_judge line"
    return perf["guard"] or "ok"


def measure(coach_dir: Path) -> dict:
    """One run under a new user id. A failure is a result of the run, not of the series."""
    row: dict = {"user_id": f"turn-timing-{uuid.uuid4().hex[:12]}", **parse_perf("")}
    try:
        with running_agent(coach_dir) as agent:
            try:
                last, row["wall_s"] = ask(agent, row["user_id"])
            finally:
                row.update(parse_perf(agent.log_text()))
        row["status"] = status_of(last, row)
    except Exception as e:  # noqa: BLE001
        row["status"] = f"failed: {type(e).__name__}: {e}"
    return row


# ---- Report ------------------------------------------------------------------

COLUMNS = {
    "wall_s": "wall s", "agent_s": "agent s", "gate_s": "gate s", "claims": "claims",
    "demoted": "demoted", "rewrites": "rewrites", "n_judge": "judge calls", "failopen": "failopen",
}
HEADER = ("| run | code | " + " | ".join(COLUMNS.values()) + " | each judge call, s | judge prompt, chars "
          "| judge output tokens | of them thinking | status |\n" + "|---" * (len(COLUMNS) + 7) + "|")


def _num(value) -> str:
    return "-" if value is None else f"{value:.1f}" if isinstance(value, float) else str(value)


def judge_step_s(row: dict) -> float | None:
    """How long the user waited for the judge in this turn: the slower of its calls, which
    run at the same time. Code from before the split makes one call."""
    return max((c["s"] for c in row["judge_calls"]), default=None)


def _value(row: dict, key: str):
    return len(row["judge_calls"]) if key == "n_judge" else row.get(key)


def format_row(n: int, label: str, row: dict) -> str:
    calls = ", ".join(f"{c['s']:.1f}{' TIMEOUT' if c['timeout'] else ''}" for c in row["judge_calls"])
    status = " ".join(row["status"].replace("|", "/").split())[:400]
    cells = [n, label, *(_num(_value(row, k)) for k in COLUMNS), calls or "-",
             *(", ".join(map(str, row[k])) or "-" for k in ("prompt_chars", "output_tokens", "thinking_tokens")),
             status]
    return "| " + " | ".join(map(str, cells)) + " |"


def format_summary(label: str, rows: list[dict]) -> str:
    """Medians over the good runs; the judge calls of every run, cut ones included."""
    good = [r for r in rows if r["status"] == "ok"]
    out = [f"{label}: {len(good)} good of {len(rows)} runs"]
    if good:
        medians = (f"{title} {_num(statistics.median(_value(r, k) for r in good))}" for k, title in COLUMNS.items())
        out.append(f"  median of the good runs: {', '.join(medians)}")
    calls = [c for r in rows for c in r["judge_calls"]]
    if calls:
        times = [c["s"] for c in calls]
        out.append(f"  judge calls of all runs: {len(calls)}, median {statistics.median(times):.1f} s, "
                   f"longest {max(times):.1f} s, timeouts {sum(c['timeout'] for c in calls)} "
                   "(a timed-out call counts with the time at which it was cut)")
        steps = [s for r in rows if (s := judge_step_s(r)) is not None]
        out.append(f"  judge steps (the slower call of each run): {len(steps)}, median {statistics.median(steps):.1f} s, "
                   f"longest {max(steps):.1f} s")
    chars = [n for r in rows for n in r["prompt_chars"]]
    if chars:
        out.append(f"  judge prompt: median {statistics.median(chars):.0f} characters, longest {max(chars)}")
    tokens = [n for r in rows for n in r["output_tokens"]]
    if tokens:
        out.append(f"  judge output: median {statistics.median(tokens):.0f} tokens, most {max(tokens)} "
                   f"(the {len(tokens)} calls that were not cut)")
    return "\n".join(out)


def run_series(sides: list[tuple[str, Path]], repeat: int) -> dict[str, list[dict]]:
    """``repeat`` runs of each side, alternating, one at a time. Prints each as it ends."""
    rows: dict[str, list[dict]] = {label: [] for label, _ in sides}
    print(HEADER, flush=True)
    for n in range(1, repeat + 1):
        for label, coach_dir in sides:
            row = measure(coach_dir)
            rows[label].append(row)
            print(format_row(n, label, row), flush=True)
    return rows


def _main() -> int:
    ap = argparse.ArgumentParser(description="Time a first turn with a run brief (real agent, judge and guard).")
    ap.add_argument("--repeat", type=int, default=5)
    ap.add_argument("--before", type=Path, metavar="DIR",
                    help="services/coach of an older export with this file copied in; runs alternate with it")
    ap.add_argument("--serve", type=int, metavar="FD", help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.serve is not None:
        serve(args.serve)
        return 0
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # so that the agent is stopped too
    sides = [("after", COACH_DIR)]
    if args.before:
        before = args.before.resolve()
        if not (before / "eval/grounding/turn_timing.py").is_file():
            ap.error(f"no eval/grounding/turn_timing.py in {before}: copy this file in first")
        sides.insert(0, ("before", before))
    for label, coach_dir in sides:
        print(f"{label}: {coach_dir}")
    print(f"question with its brief: {len(MESSAGE)} characters\n")
    rows = run_series(sides, args.repeat)
    print()
    for label, side in rows.items():
        print(format_summary(label, side))
    return 0 if all(r["status"] == "ok" for side in rows.values() for r in side) else 1


if __name__ == "__main__":
    sys.exit(_main())

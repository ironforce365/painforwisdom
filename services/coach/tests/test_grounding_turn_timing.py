"""eval/grounding/turn_timing.py: what it sends, what it counts, and that it stops its process.

The process tests start the real coach API through ``turn_timing.serve`` as the tool does.
Only the agent's answer and the subprocess of ``call_llm`` are fakes, so the perf lines
are the ones the coach writes. No network beyond 127.0.0.1, no CLI, no model.
"""
from __future__ import annotations

import ast
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("claude_agent_sdk")
pytest.importorskip("uvicorn")

from crisis.filter import check_message
from eval.grounding import turn_timing as tt

pytestmark = pytest.mark.integration

# The stand-in process: argv = socket fd, a file for what it saw, JSON options.
FAKE_AGENT = r'''
import json, os, re, subprocess, sys, time, types
import agent.service as svc
import eval.llm as llm
from eval.grounding import turn_timing

fd, seen_path, opts = int(sys.argv[1]), sys.argv[2], json.loads(sys.argv[3])
seen = {"pid": os.getpid(), "env": {k: v for k, v in os.environ.items() if k.startswith("COACH_")}}

def save():
    with open(seen_path, "w") as f:
        json.dump(seen, f)

async def stream(user_id, text):
    seen["query"], _ = await svc._compose_turn_prompt(user_id, text)
    if opts.get("agent_fails"):
        raise RuntimeError("no agent")
    yield "[[claim id=c1 type=fact cite=M0]] You ran 16.2 km.\n[[claim id=c2 type=fact cite=M0]] You slept badly."

def run(cmd, **kw):
    prompt = cmd[2]
    if "\nCLAIMS:\n" in prompt:  # only the judge gets a claims block
        seen.setdefault("judge_prompt_chars", []).append(len(prompt))  # two calls, one claim each
        save()
        if opts.get("judge_times_out"):
            raise subprocess.TimeoutExpired("cli", 60)
        time.sleep(0.02)  # the perf line has whole milliseconds: an instant judge can log ms=0
        asked = re.findall(r"^(c\d) \| label=", prompt, re.M)
        v = lambda cid, ok: {"claim_id": cid, "derived_type": "fact", "grounded": ok,
                             "grounded_by": ["M0"] if ok else [], "contradicts": False, "rationale": ""}
        text = json.dumps({"verdicts": [v(c, c == "c1") for c in asked]})  # no question: one rewrite
    elif "content classifier" in prompt:
        text = "not json" if opts.get("guard_fails") else json.dumps(
            {"on_topic": not opts.get("guard_blocks"), "offers_file": False})
    else:
        text = "How did you sleep?"
    usage = {"output_tokens": 900, "output_tokens_details": {"thinking_tokens": 700}}
    if "content classifier" in prompt:
        usage = {"output_tokens": 5}
    return types.SimpleNamespace(returncode=0, stdout=json.dumps({"result": text, "usage": usage}), stderr="")

@svc.app.middleware("http")
async def record(request, call_next):
    if request.method == "POST":
        seen["path"], seen["body"] = request.url.path, json.loads(await request.body())
        save()
    return await call_next(request)

svc._stream_agent = stream
llm.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired)
save()
turn_timing.serve(fd)
'''


@pytest.fixture
def fake_agent(monkeypatch, tmp_path):
    """``fake_agent(**opts)`` makes the tool start the stand-in; returns a reader of what it saw."""
    script, seen = tmp_path / "fake_agent.py", tmp_path / "seen.json"
    script.write_text(FAKE_AGENT, encoding="utf-8")

    def use(**opts):
        monkeypatch.setattr(tt, "agent_command", lambda fd: [
            sys.executable, str(script), str(fd), str(seen), json.dumps(opts)])
        return lambda: json.loads(seen.read_text(encoding="utf-8"))

    return use


def _gone(pid: int) -> bool:
    for _ in range(100):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


# ---- A whole run ---------------------------------------------------------------


def test_a_run_sends_a_test_turn_to_the_stream_and_counts_its_perf_lines(fake_agent, monkeypatch):
    monkeypatch.setenv("COACH_LLM_EFFORT", "low")  # a setting of the host must not reach the run
    saw = fake_agent()
    row = tt.measure(tt.COACH_DIR)
    seen = saw()

    assert row["status"] == "ok", row
    assert (row["claims"], row["demoted"], row["rewrites"], row["failopen"]) == (2, 1, 1, 0)
    assert [c["timeout"] for c in row["judge_calls"]] == [False, False]  # one per claim
    assert sorted(row["prompt_chars"]) == sorted(seen["judge_prompt_chars"])
    assert (row["output_tokens"], row["thinking_tokens"]) == ([900] * 2, [700] * 2)  # not the guard's or the rewriter's
    assert 0.01 <= row["gate_s"] <= row["wall_s"]  # the stand-in judge takes 20 ms

    assert seen["path"] == "/turn/stream"
    sent = datetime.fromisoformat(seen["body"].pop("sent_at"))  # a message sent now, as from the bot
    assert abs(datetime.now(timezone.utc) - sent) < timedelta(minutes=1)
    assert seen["body"] == {"user_id": row["user_id"], "text": tt.MESSAGE, "channel": "test"}
    assert tt.DOCTRINE[0] in seen["query"] and "<about_this_user>" not in seen["query"]
    assert seen["env"]["COACH_GROUNDING_GATE"] == seen["env"]["COACH_TOPIC_GUARD"] == "1"
    assert "COACH_LLM_EFFORT" not in seen["env"]
    scratch = [v for k, v in seen["env"].items() if k.endswith(("_DIR", "_ROOT", "_PATH", "_LOG"))]
    assert len(scratch) == 8 and all("coach-turn-timing-" in v for v in scratch)
    assert not any(Path(v).exists() for v in scratch)
    assert _gone(seen["pid"])


@pytest.mark.parametrize("opts, status, failopen", [
    ({"judge_times_out": True}, "JUDGE FAILED: 2 tagged claims left out", 0),
    ({"agent_fails": True}, "failed: agent_failed", None),
    ({"guard_fails": True}, "fail-open (topic guard)", 0),
    ({"guard_blocks": True}, "blocked by the topic guard", 0),
])
def test_a_bad_run_is_flagged_and_left_out_of_the_medians(fake_agent, opts, status, failopen):
    saw = fake_agent(**opts)
    row = tt.measure(tt.COACH_DIR)
    assert row["status"] == status
    assert row.get("failopen") == failopen
    assert status in tt.format_row(1, "after", row)
    assert "0 good of 1 runs" in tt.format_summary("after", [row])
    assert [c["timeout"] for c in row["judge_calls"]] == ([] if "agent_fails" in opts else ["judge_times_out" in opts] * 2)
    assert _gone(saw()["pid"])


def test_the_process_is_stopped_after_an_exception(fake_agent):
    saw = fake_agent()
    with pytest.raises(KeyboardInterrupt):
        with tt.running_agent(tt.COACH_DIR):
            raise KeyboardInterrupt
    assert _gone(saw()["pid"])


def test_a_process_that_dies_at_start_is_a_failed_run(monkeypatch):
    monkeypatch.setattr(tt, "agent_command", lambda fd: [sys.executable, "-c", "raise SystemExit('no port')"])
    row = tt.measure(tt.COACH_DIR)
    assert row["status"].startswith("failed: RuntimeError") and "no port" in row["status"]
    assert "wall_s" not in row


def test_code_of_another_tree_is_refused(fake_agent, tmp_path):
    saw = fake_agent()
    # Same interpreter and code, but the run was asked to time a different directory.
    env = tt.agent_env
    tt_env = lambda _dir, scratch, token: env(tt.COACH_DIR, scratch, token)  # noqa: E731
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(tt, "agent_env", tt_env)
        row = tt.measure(tmp_path)
    assert row["status"].startswith("failed: RuntimeError: the agent runs ")
    assert _gone(saw()["pid"])


# ---- The series ------------------------------------------------------------------


def test_runs_alternate_and_each_has_its_own_user(monkeypatch, capsys):
    from contextlib import nullcontext

    asked, started = [], []
    monkeypatch.setattr(tt, "running_agent", lambda d: started.append(d) or nullcontext(
        type("A", (), {"log_text": staticmethod(lambda: "")})()))
    monkeypatch.setattr(tt, "ask", lambda agent, user: asked.append(user) or ({"done": True}, 1.0))
    tt.run_series([("before", Path("old")), ("after", Path("new"))], 2)
    assert started == [Path("old"), Path("new")] * 2
    assert len(set(asked)) == 4
    assert [ln.split(" | ")[1] for ln in capsys.readouterr().out.splitlines()[2:]] == ["before", "after"] * 2


def test_summary_medians_take_good_runs_and_judge_times_take_every_call():
    def row(status, wall, calls, chars, tokens=()):
        return {"status": status, "wall_s": wall, "agent_s": 1.0, "gate_s": 1.0, "claims": 4, "demoted": 0,
                "rewrites": 0, "failopen": 0, "prompt_chars": [chars], "output_tokens": list(tokens),
                "judge_calls": [{"s": s, "timeout": s >= 60} for s in calls]}

    text = tt.format_summary("after", [
        row("ok", 40.0, [20.0], 100, [1000]), row("ok", 50.0, [30.0], 120, [3000]),
        row("FAIL-OPEN: reply sent ungated", 500.0, [60.0], 140)])
    assert "2 good of 3 runs" in text
    assert "wall s 45.0" in text
    assert "judge calls of all runs: 3, median 30.0 s, longest 60.0 s, timeouts 1" in text
    assert "judge steps (the slower call of each run): 3, median 30.0 s, longest 60.0 s" in text
    assert "median 120 characters, longest 140" in text
    assert "median 2000 tokens, most 3000 (the 2 calls that were not cut)" in text


def test_the_judge_step_is_the_slower_of_its_two_calls():
    assert tt.judge_step_s({"judge_calls": [{"s": 12.0}, {"s": 31.5}]}) == 31.5
    assert tt.judge_step_s({"judge_calls": []}) is None


# ---- Parsing and the fixed text -----------------------------------------------------


def test_parse_perf_tells_judge_calls_from_rewrites_and_guard():
    perf = tt.parse_perf(
        "2026-12-31 10:00:00,000 coach.perf perf step=agent_stream ms=21500 gate=True agent_roundtrips=1\n"
        "x coach.perf perf step=judge_prompt n=5123\n"
        "x coach.perf perf step=llm_subprocess ms=7000 model=m kind=guard\n"
        "x coach.perf perf step=llm_subprocess ms=60050 model=m kind=judge error=TimeoutExpired\n"
        "x coach.perf perf step=llm_subprocess ms=6000 model=m kind=rewrite\n"
        "x coach.perf perf step=gate_judge ms=60100 judge_timeout=1 claims=5 demoted=0 rewrites=0 removed=5 failopen=0\n")
    assert perf["agent_s"] == 21.5 and perf["gate_s"] == 60.1
    assert perf["judge_calls"] == [{"s": 60.05, "timeout": True}]
    assert perf["prompt_chars"] == [5123]
    assert perf["rewrite_calls"] == [{"s": 6.0, "timeout": False}]
    assert (perf["claims"], perf["removed"], perf["failopen"], perf["judge_error"]) == (5, 5, 0, "judge_timeout")


@pytest.mark.parametrize("last, log, status", [
    ({}, "", "failed: the stream ended without a done line"),
    ({"done": True, "error": "budget_exceeded"}, "", "failed: budget_exceeded"),
    ({"done": True, "crisis": True}, "", "failed: crisis reply, no turn ran"),
    ({"done": True}, "", "failed: no complete gate_judge line"),
    ({"done": True}, "perf step=gate_judge ms=5", "failed: no complete gate_judge line"),
])
def test_status_of_a_turn_that_is_not_complete(last, log, status):
    assert tt.status_of(last, tt.parse_perf(log)) == status


def test_the_port_is_local_and_never_a_production_one(monkeypatch):
    with tt._free_socket() as sock:
        host, port = sock.getsockname()
    assert host == "127.0.0.1"
    monkeypatch.setattr(tt, "PRODUCTION_PORTS", {port})
    with tt._free_socket() as sock:
        assert sock.getsockname()[1] != port


def test_the_message_is_an_ordinary_first_question():
    assert check_message(tt.MESSAGE) is None
    assert 1500 < len(tt.MESSAGE) < 8000  # a long brief, below the judge's cut


def test_imports_exist_on_the_old_commit():
    """Before = commit e301d01: no name of the change itself may be imported."""
    tree = ast.parse(Path(tt.__file__).read_text(encoding="utf-8"))
    names = {f"{n.module}.{a.name}" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
    names |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    ours = {n for n in names if n.startswith(("agent", "eval", "shared", "crisis"))}
    assert ours == {"agent.memory", "agent.retrieval", "agent.service", "eval.llm", "eval.grounding.judge",
                    "shared.perf.perf_count"}

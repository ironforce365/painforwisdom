"""Coach turn latency (task t-95738b2e): early agent start, no built-in tools,
a bound on model round trips, the round-trip count on the timing lines.

Everything here runs the coach's own agent code (`_chat_with_agent`,
`_stream_agent`, `_build_agent_options`) and the real claude-agent-sdk client,
under a real uvicorn server. Only the agent CLI is a stand-in: a small Python
script (never the real CLI, never a model) that speaks the SDK's stream-json
control protocol, takes a set time to start and answers from a script. Retrieval
(`_compose_turn_prompt`), the gate, inbox and memory are fakes: no model, no
embeddings, no memory service, no credentials.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import sys
import threading
import time

import httpx
import pytest

pytest.importorskip("uvicorn")

import uvicorn

import agent.service as svc

pytestmark = pytest.mark.integration

RETRIEVING = {"stage": "retrieving"}
GENERATING = {"stage": "generating"}
CHECKING = {"stage": "checking"}

# The stand-in CLI. It logs its pid and argv, answers the SDK's initialize
# request after `start_delay` seconds (the CLI's start-up), then plays `script`
# for each user message: {"sleep": s} waits, anything else is sent as a line.
# It exits as soon as its stdin closes (the SDK's close), even mid-start or
# mid-answer, unless `ignore_eof` is set (then it runs on until its own end).
FAKE_CLI = r'''
import json, os, queue, sys, threading, time
cfg = json.load(open(CFG))
with open(cfg["log"], "a") as f:
    f.write(json.dumps({"pid": os.getpid(), "argv": sys.argv[1:]}) + "\n")
def out(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()
lines = queue.Queue()
def read():
    for line in sys.stdin:
        lines.put(line)
    if not cfg.get("ignore_eof"):
        os._exit(0)
    lines.put(None)
threading.Thread(target=read, daemon=True).start()
for line in iter(lines.get, None):
    try:
        msg = json.loads(line)
    except ValueError:
        continue
    if msg.get("type") == "control_request":
        if msg["request"].get("subtype") == "initialize":
            time.sleep(cfg["start_delay"])
        out({"type": "control_response", "response": {
            "subtype": "success", "request_id": msg["request_id"], "response": {}}})
    elif msg.get("type") == "user":
        for step in cfg["script"]:
            if "sleep" in step:
                time.sleep(step["sleep"])
            else:
                out(step)
'''

SID = "00000000-0000-4000-8000-000000000001"


def assistant(msg_id, *blocks):
    return {"type": "assistant", "session_id": SID,
            "message": {"id": msg_id, "model": "fake", "content": list(blocks)}}


def text(t):
    return {"type": "text", "text": t}


def result(subtype="success", terminal_reason=None):
    return {"type": "result", "subtype": subtype, "duration_ms": 1,
            "duration_api_ms": 1, "is_error": subtype != "success", "num_turns": 1,
            "session_id": SID, "terminal_reason": terminal_reason}


def answer_script(answer="Here is the answer.", *, model_s=0.2):
    return [{"sleep": model_s}, assistant("msg_1", text(answer)), result()]


class FakeCli:
    """Writes the stand-in CLI and points the coach's agent options at it."""

    def __init__(self, tmp_path, monkeypatch, *, start_delay=0.0, script=None, ignore_eof=False):
        self.dir = tmp_path / "cli"
        self.dir.mkdir()
        self.cfg_path = self.dir / "cfg.json"
        self.log_path = self.dir / "spawned.jsonl"
        self.cfg_path.write_text(json.dumps({
            "log": str(self.log_path), "start_delay": start_delay,
            "script": script or answer_script(), "ignore_eof": ignore_eof}))
        self.path = self.dir / "fake-agent-cli"
        self.path.write_text(f"#!{sys.executable}\nCFG = {str(self.cfg_path)!r}\n{FAKE_CLI}")
        self.path.chmod(0o755)
        real_build = svc._build_agent_options

        def build(user_id, **kw):
            options = real_build(user_id, **kw)
            options.cli_path = str(self.path)
            return options

        monkeypatch.setattr(svc, "_build_agent_options", build)

    def spawned(self) -> list[dict]:
        if not self.log_path.exists():
            return []
        return [json.loads(ln) for ln in self.log_path.read_text().splitlines()]

    def pids(self) -> list[int]:
        return [s["pid"] for s in self.spawned()]


def _process_gone(pid: int) -> bool:
    """Exited and reaped (a zombie still counts as left behind)."""
    if os.path.isdir("/proc"):
        return not os.path.exists(f"/proc/{pid}")
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


class Turns:
    """Fake retrieval, gate, inbox and memory. Retrieval takes ``compose_s``
    and raises ``compose_error`` if set. Records the server's event loop."""

    def __init__(self, monkeypatch, *, compose_s=0.0, compose_error=None):
        self.compose_s = compose_s
        self.compose_error = compose_error
        self.loop: asyncio.AbstractEventLoop | None = None
        self.inbox: list[str] = []
        self.memory: list[str] = []
        self.composed: list[str] = []
        monkeypatch.setattr(svc, "_compose_turn_prompt", self.compose)
        monkeypatch.setattr(svc, "_gate_and_guard", self.gate)
        monkeypatch.setattr(svc, "write_inbox_entry", lambda **k: self.inbox.append(k["user_text"]))
        monkeypatch.setattr(svc, "write_user_memory", lambda u, t: self.memory.append(t))
        monkeypatch.setattr(svc, "delete_user_memory", lambda u: None)

    async def compose(self, user_id, text):
        self.loop = asyncio.get_running_loop()
        await asyncio.sleep(self.compose_s)
        if self.compose_error:
            raise self.compose_error
        self.composed.append(text)
        return f"<doctrine>excerpt</doctrine>\n{text}", ["doctrine/slug-a"]

    async def gate(self, reply, **kw):
        return reply

    def leftover_tasks(self) -> list[str]:
        """Tasks of the agent client still alive in the server's loop: the
        start or close task, or any task the SDK runs for a client."""
        if self.loop is None:
            return []

        async def scan():
            out = []
            for task in asyncio.all_tasks():
                if task is asyncio.current_task():
                    continue
                code = getattr(task.get_coro(), "cr_code", None)
                where = code.co_filename if code else ""
                if task.get_name().startswith("agent_client") or "claude_agent_sdk" in where:
                    out.append(f"{task.get_name()} {where}")
            return out

        return asyncio.run_coroutine_threadsafe(scan(), self.loop).result(timeout=5)


@pytest.fixture
def server(monkeypatch, tmp_path):
    """The coach app in a real uvicorn server on a free local port."""
    monkeypatch.setenv("COACH_INBOX_ROOT", str(tmp_path / "inbox"))
    monkeypatch.setenv("COACH_DEBUG", "false")
    monkeypatch.setenv("COACH_GROUNDING_GATE", "1")
    monkeypatch.setenv("COACH_TOPIC_GUARD", "0")
    monkeypatch.delenv("COACH_STREAM_RATIONALE", raising=False)
    monkeypatch.delenv("COACH_STREAM_BUDGET_S", raising=False)
    monkeypatch.delenv("COACH_AGENT_MAX_TURNS", raising=False)
    monkeypatch.delenv("COACH_AGENT_MODEL", raising=False)
    monkeypatch.delenv("COACH_AGENT_EFFORT", raising=False)
    monkeypatch.setattr(svc, "STAGE_KEEPALIVE_S", 0.1)
    monkeypatch.setattr(svc, "detect_validation_signals", lambda *a, **k: [])

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    config = uvicorn.Config(svc.app, log_level="warning", lifespan="off")
    srv = uvicorn.Server(config)
    thread = threading.Thread(target=srv.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not srv.started:
        assert time.monotonic() < deadline, "uvicorn did not start"
        time.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        srv.should_exit = True
        thread.join(timeout=10)
        sock.close()


@pytest.fixture
def perf_lines():
    """coach.perf lines (that logger does not propagate to caplog)."""
    lines: list[str] = []

    class _Cap(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage())

    handler = _Cap()
    logger = logging.getLogger("coach.perf")
    logger.addHandler(handler)
    try:
        yield lines
    finally:
        logger.removeHandler(handler)


def _step(lines, step):
    return [ln for ln in lines if ln.startswith(f"perf step={step} ")]


def _wait_for(cond, timeout=5.0) -> None:
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, "condition not met in time"
        time.sleep(0.01)


def _idle() -> bool:
    return not (svc._turn_tasks or svc._bg_tasks or len(svc._user_turns))


def _open_clients() -> set:
    # getattr: the code before the change has no such set (and starts no
    # client early), so these tests fail there on their assertions.
    return getattr(svc, "_open_agent_clients", set())


def _stream(base, user, text_, *, leave_after=None, t0=None, timeout=20):
    """One /turn/stream turn; returns [(seconds since t0, line)]. With
    ``leave_after`` the client closes the connection once that many lines
    matched it."""
    t0 = t0 if t0 is not None else time.monotonic()
    seen = []
    with httpx.stream(
        "POST", f"{base}/turn/stream", timeout=timeout,
        json={"user_id": user, "text": text_, "channel": "live"},
    ) as r:
        assert r.status_code == 200
        for raw in r.iter_lines():
            if not raw.strip():
                continue
            line = json.loads(raw)
            seen.append((round(time.monotonic() - t0, 2), line))
            if leave_after and [ln for _, ln in seen].count(leave_after[0]) == leave_after[1]:
                break
    return seen


def _lines(timed):
    return [ln for _, ln in timed]


def _collapse(lines):
    """Consecutive repeats of a stage line (keep-alives) shown once."""
    out = []
    for ln in lines:
        if "stage" in ln and out and out[-1] == ln:
            continue
        out.append(ln)
    return out


def _print_timed(name, timed):
    print(f"\n{name}:")
    for t, ln in timed:
        print(f"  {t:5.2f}s  {json.dumps(ln)}")


def _answer(timed) -> str:
    return "".join(ln["delta"] for _, ln in timed if "delta" in ln)


def _first_at(timed, pred):
    return next(t for t, ln in timed if pred(ln))


def _assert_all_closed(cli: FakeCli, turns: Turns) -> None:
    """No agent client open, no client or SDK task alive, no CLI process."""
    _wait_for(lambda: not _open_clients(), timeout=10)
    _wait_for(lambda: all(_process_gone(p) for p in cli.pids()), timeout=10)
    _wait_for(lambda: not turns.leftover_tasks(), timeout=10)
    _wait_for(_idle, timeout=10)


# --- 1. The SDK finding: one client, three tasks ----------------------------


def test_sdk_client_opened_used_and_closed_in_different_tasks(tmp_path, monkeypatch):
    """claude-agent-sdk 0.2.189: a client connected in one task can send and
    receive in a second task and be closed in a third. Nothing is left: no
    task, no CLI process."""
    from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, ResultMessage

    cli = FakeCli(tmp_path, monkeypatch, start_delay=0.2)

    async def main():
        client = ClaudeSDKClient(options=ClaudeAgentOptions(cli_path=str(cli.path)))
        await asyncio.create_task(client.__aenter__(), name="opener")

        async def use():
            await client.query("hello")
            return [m async for m in client.receive_response()]

        msgs = await asyncio.create_task(use(), name="user")
        await asyncio.create_task(client.__aexit__(None, None, None), name="closer")
        left = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        return msgs, left

    msgs, left = asyncio.run(main())
    assert [type(m) for m in msgs if not type(m).__name__ == "SystemMessage"] == [
        AssistantMessage, ResultMessage]
    assert left == []
    assert len(cli.pids()) == 1
    _wait_for(lambda: _process_gone(cli.pids()[0]))


@pytest.mark.parametrize("ignore_eof", [False, True], ids=["cli-exits-on-eof", "cli-ignores-eof"])
def test_sdk_connect_cancelled_mid_start_leaves_nothing(tmp_path, monkeypatch, ignore_eof):
    """Cancelling the task that runs connect() while the CLI is still starting
    (the coach does this when retrieval fails or the budget runs out): the SDK
    closes what it opened; no task, no CLI process is left.

    The close sends EOF on the CLI's stdin and waits up to 5 s for it to exit
    (the SDK's grace for flushing the session file), then SIGTERMs it. A CLI
    that exits on EOF goes at once; one that ignores EOF while it starts
    (the worst case) is gone after about 5 s, never after its own 30 s."""
    from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

    cli = FakeCli(tmp_path, monkeypatch, start_delay=30.0, ignore_eof=ignore_eof)

    async def main():
        client = ClaudeSDKClient(options=ClaudeAgentOptions(cli_path=str(cli.path)))
        start = asyncio.create_task(client.__aenter__())
        while not cli.pids():
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.1)
        start.cancel()
        await asyncio.wait({start})
        assert start.cancelled()
        return [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]

    t0 = time.monotonic()
    left = asyncio.run(main())
    took = time.monotonic() - t0
    print(f"cancelled connect ended after {took:.2f}s")
    assert left == []
    assert took < (8.0 if ignore_eof else 2.0)
    _wait_for(lambda: _process_gone(cli.pids()[0]))


# --- 2. Early start: the timing, before and after ---------------------------

COMPOSE_S = 1.0  # fake retrieval: memory read + doctrine/vault retrieval
START_S = 1.0  # fake agent client start-up (CLI spawn, initialize)
MODEL_S = 0.2  # fake model: first output this long after the query


@pytest.mark.parametrize("endpoint", ["/turn/stream", "/turn"])
def test_agent_client_starts_while_retrieval_runs(server, monkeypatch, tmp_path, perf_lines, endpoint):
    """Retrieval takes 1.0 s, the client 1.0 s to start, the model 0.2 s to
    answer. Started after retrieval (before), the answer arrives at about
    2.2 s; started while retrieval runs (after), at about 1.2 s. The
    generating line still comes when retrieval ends: no new wait before it."""
    cli = FakeCli(tmp_path, monkeypatch, start_delay=START_S, script=answer_script(model_s=MODEL_S))
    turns = Turns(monkeypatch, compose_s=COMPOSE_S)
    user = f"early-start-{endpoint.strip('/').replace('/', '-')}"
    try:
        t0 = time.monotonic()
        if endpoint == "/turn/stream":
            timed = _stream(server, user, "A", t0=t0)
            _print_timed(endpoint, timed)
            gen_at = _first_at(timed, lambda ln: ln == GENERATING)
            answer_at = _first_at(timed, lambda ln: "delta" in ln or "done" in ln)
            done = _lines(timed)[-1]
            print(f"generating line at {gen_at:.2f}s, first answer line at {answer_at:.2f}s")
            assert done == {"done": True, "crisis": False}
            assert _answer(timed) == "Here is the answer."
            assert COMPOSE_S <= gen_at < COMPOSE_S + 0.4
        else:
            r = httpx.post(f"{server}/turn", timeout=20,
                           json={"user_id": user, "text": "A", "channel": "live"})
            answer_at = time.monotonic() - t0
            print(f"\n{endpoint}: reply at {answer_at:.2f}s: {r.json()}")
            assert r.status_code == 200 and r.json()["reply"] == "Here is the answer."
        # Before: COMPOSE_S + START_S + MODEL_S = 2.2 s and more.
        # After: max(COMPOSE_S, START_S) + MODEL_S = 1.2 s plus overheads.
        assert answer_at < COMPOSE_S + START_S, f"answer at {answer_at:.2f}s: client not started early"
        assert len(cli.pids()) == 1
        _assert_all_closed(cli, turns)
        assert turns.inbox == ["A"]
        print("\n".join(_step(perf_lines, "agent_stream") + _step(perf_lines, "agent_total")))
    finally:
        svc._sessions.reset(user)


# --- 3. Tools and round-trip bound in the options ---------------------------


def _flag(argv: list[str], name: str) -> str:
    """The value of CLI flag ``name``, given as ``--name value`` (SDK 0.2.189)
    or as ``--name=value`` (0.2.190 and later)."""
    for i, arg in enumerate(argv):
        if arg == name:
            return argv[i + 1]
        if arg.startswith(name + "="):
            return arg[len(name) + 1:]
    raise AssertionError(f"{name} not in the CLI's arguments: {argv}")


def test_cli_gets_no_builtin_tools_and_a_round_trip_bound(server, monkeypatch, tmp_path):
    """The agent CLI runs with an empty `--tools` (no built-in tool: no Bash,
    Read, ToolSearch...) and `--max-turns 3`. The coach's own search_vault tool
    is an MCP tool and stays allowed."""
    cli = FakeCli(tmp_path, monkeypatch)
    turns = Turns(monkeypatch)
    user = "options-check"
    try:
        timed = _stream(server, user, "A")
        assert _lines(timed)[-1].get("done") is True
        argv = cli.spawned()[0]["argv"]
        assert _flag(argv, "--tools") == ""
        assert _flag(argv, "--max-turns") == "3"
        assert _flag(argv, "--allowedTools") == "mcp__vault_rag"
        _assert_all_closed(cli, turns)
    finally:
        svc._sessions.reset(user)


@pytest.mark.parametrize("value,expected", [("", 3), ("5", 5), ("0", 3), ("x", 3), ("-2", 3)])
def test_max_turns_setting(monkeypatch, value, expected):
    monkeypatch.setenv("COACH_AGENT_MAX_TURNS", value)
    assert svc._agent_max_turns() == expected


def test_search_vault_description_does_not_ask_for_a_call_every_turn():
    """The tool text no longer tells the model to call search_vault before
    every reply: the excerpts retrieval already put in the message are usually
    enough, and the call costs a model round trip."""
    desc = svc._search_vault_tool.description
    assert "every turn" not in desc and "BEFORE" not in desc
    assert "already retrieved" in desc and "without calling this tool" in desc


# --- 4. max_turns: the answer is the text so far ----------------------------

TOOL_USE = {"type": "tool_use", "id": "tu_1", "name": "mcp__vault_rag__search_vault",
            "input": {"query": "more"}}
TOOL_RESULT = {"type": "user", "session_id": SID, "message": {"role": "user", "content": [
    {"type": "tool_result", "tool_use_id": "tu_1", "content": "[]"}]}}


def _max_turns_script(*first_text):
    """The model writes some text and calls a tool on its last allowed round
    trip; the CLI stops there with error_max_turns."""
    return [
        assistant("msg_1", *(text(t) for t in first_text)),
        assistant("msg_1", TOOL_USE),
        TOOL_RESULT,
        result("error_max_turns", "max_turns"),
    ]


def test_stream_turn_that_hits_max_turns_ends_with_the_text_so_far(server, monkeypatch, tmp_path, perf_lines):
    cli = FakeCli(tmp_path, monkeypatch, script=_max_turns_script("Here is what I have so far."))
    turns = Turns(monkeypatch)
    user = "max-turns-text"
    try:
        timed = _stream(server, user, "A")
        _print_timed("max_turns, text produced", timed)
        # A normal turn (README case 2): the text so far, gated, then done
        # without error.
        assert _collapse(_lines(timed)) == [
            RETRIEVING, GENERATING, CHECKING,
            {"delta": "Here is what I have so far."},
            {"done": True, "crisis": False},
        ]
        stream_line = _step(perf_lines, "agent_stream")[-1]
        print(stream_line)
        assert "max_turns_hit=1" in stream_line
        _assert_all_closed(cli, turns)
        assert turns.inbox == ["A"]
    finally:
        svc._sessions.reset(user)


def test_plain_turn_that_hits_max_turns_answers_with_the_text_so_far(server, monkeypatch, tmp_path, perf_lines):
    cli = FakeCli(tmp_path, monkeypatch, script=_max_turns_script("Here is what I have so far."))
    turns = Turns(monkeypatch)
    user = "max-turns-text-plain"
    try:
        r = httpx.post(f"{server}/turn", timeout=20, json={"user_id": user, "text": "A", "channel": "live"})
        assert r.status_code == 200 and r.json()["reply"] == "Here is what I have so far."
        total = _step(perf_lines, "turn_total")[-1]
        print(total)
        assert "max_turns_hit=1" in total
        _assert_all_closed(cli, turns)
    finally:
        svc._sessions.reset(user)


def test_turn_that_hits_max_turns_with_no_text_fails_as_max_turns(server, monkeypatch, tmp_path):
    """No text at all before the bound: nothing to answer with. The done line
    names the cause (`max_turns`) and carries the usual canned reply, as for
    the other failures; no inbox entry, as for them."""
    cli = FakeCli(tmp_path, monkeypatch, script=_max_turns_script())
    turns = Turns(monkeypatch)
    user = "max-turns-empty"
    try:
        timed = _stream(server, user, "A")
        _print_timed("max_turns, no text", timed)
        # README case 4 with cause max_turns: the canned reply, never empty.
        lines = _collapse(_lines(timed))
        assert lines[:2] == [RETRIEVING, GENERATING] and CHECKING not in lines
        assert lines[-1] == {"done": True, "crisis": False, "error": "max_turns"}
        assert lines[-2].get("delta")
        assert turns.inbox == []
        r = httpx.post(f"{server}/turn", timeout=20, json={"user_id": user + "-plain", "text": "A", "channel": "live"})
        assert r.status_code == 200 and r.json()["reply"]
        _assert_all_closed(cli, turns)
    finally:
        svc._sessions.reset(user)
        svc._sessions.reset(user + "-plain")


# --- 5. Round trips on the timing lines --------------------------------------


@pytest.mark.parametrize("endpoint", ["/turn/stream", "/turn"])
def test_round_trips_logged_on_the_timing_lines(server, monkeypatch, tmp_path, perf_lines, endpoint):
    """Two model round trips: the first answers in two blocks (text, then a
    tool call), sent by the CLI as two messages with one message id; the
    second gives the answer. agent_roundtrips=2, not 3."""
    script = [
        assistant("msg_1", text("Let me look. ")),
        assistant("msg_1", TOOL_USE),
        TOOL_RESULT,
        assistant("msg_2", text("Found it.")),
        result(),
    ]
    cli = FakeCli(tmp_path, monkeypatch, script=script)
    turns = Turns(monkeypatch)
    user = f"roundtrips-{endpoint.strip('/').replace('/', '-')}"
    try:
        if endpoint == "/turn/stream":
            assert _lines(_stream(server, user, "A"))[-1].get("done") is True
            steps = ["agent_stream"]
        else:
            r = httpx.post(f"{server}/turn", timeout=20, json={"user_id": user, "text": "A", "channel": "live"})
            assert r.status_code == 200
            steps = ["agent_total", "turn_total"]
        for step in steps:
            line = _step(perf_lines, step)[-1]
            print(line)
            assert " agent_roundtrips=2" in line and "max_turns_hit" not in line
        _assert_all_closed(cli, turns)
    finally:
        svc._sessions.reset(user)


# --- 6. A client started early is always closed -----------------------------


@pytest.mark.parametrize("start_delay", [3.0, 0.0], ids=["start-pending", "start-done"])
def test_retrieval_failure_closes_the_early_client(server, monkeypatch, tmp_path, start_delay):
    """Retrieval raises while the client is still starting, or after it
    started: the turn fails as before (agent_failed) and the client is closed."""
    cli = FakeCli(tmp_path, monkeypatch, start_delay=start_delay)
    turns = Turns(monkeypatch, compose_s=0.5, compose_error=RuntimeError("retrieval down"))
    user = "retrieval-fails"
    try:
        t0 = time.monotonic()
        timed = _stream(server, user, "A", t0=t0)
        _print_timed("retrieval fails", timed)
        assert _lines(timed)[-1].get("error") == "agent_failed"
        assert len(cli.pids()) == 1  # it was started, early
        assert time.monotonic() - t0 < 2.5  # a pending start does not hold the turn
        _assert_all_closed(cli, turns)
    finally:
        svc._sessions.reset(user)


def test_turn_dropped_while_waiting_for_the_lock_starts_no_client(server, monkeypatch, tmp_path):
    """A runs; B waits for the lock and its client leaves; B is dropped before
    it ever takes the lock, so it never starts an agent client (the start
    belongs to the lock holder: it resumes the session A stores)."""
    cli = FakeCli(tmp_path, monkeypatch, script=answer_script(model_s=1.5))
    turns = Turns(monkeypatch)
    user = "dropped-waiting"
    done = {}
    try:
        a = threading.Thread(target=lambda: done.update(a=_stream(server, user, "A")))
        a.start()
        _wait_for(lambda: len(cli.pids()) == 1)
        b = _stream(server, user, "B", leave_after=(RETRIEVING, 3))
        assert _lines(b) == [RETRIEVING] * 3
        _wait_for(lambda: svc._user_turns.waiting_or_running(user) == 1, timeout=2)
        a.join(timeout=10)
        assert _lines(done["a"])[-1].get("done") is True
        _assert_all_closed(cli, turns)
        assert len(cli.pids()) == 1  # A's only
        assert turns.composed == ["A"] and turns.inbox == ["A"]
    finally:
        svc._sessions.reset(user)


@pytest.mark.parametrize("phase", ["during-start", "during-answer"])
def test_client_disconnect_closes_the_early_client(server, monkeypatch, tmp_path, phase):
    """The client leaves at the generating line, while the agent client is
    still starting or while the model answers. The turn runs on to its end, as
    on main (session, inbox), and the agent client is closed."""
    if phase == "during-start":
        cli = FakeCli(tmp_path, monkeypatch, start_delay=1.0, script=answer_script(model_s=0.1))
    else:
        cli = FakeCli(tmp_path, monkeypatch, start_delay=0.0, script=answer_script(model_s=1.0))
    turns = Turns(monkeypatch, compose_s=0.1)
    user = f"leaves-{phase}"
    try:
        timed = _stream(server, user, "A", leave_after=(GENERATING, 1))
        assert _lines(timed)[-1] == GENERATING
        _wait_for(lambda: turns.inbox == ["A"], timeout=10)
        _assert_all_closed(cli, turns)
        assert svc._sessions.get(user) == SID
    finally:
        svc._sessions.reset(user)


@pytest.mark.parametrize("phase", ["during-start", "during-answer"])
@pytest.mark.parametrize("endpoint", ["/turn/stream", "/turn"])
def test_budget_expiry_closes_the_early_client(server, monkeypatch, tmp_path, phase, endpoint):
    """The turn's budget runs out while the agent client starts or while the
    model answers: the turn fails as before (budget_exceeded / canned reply)
    and the client is closed, its CLI process gone."""
    monkeypatch.setenv("COACH_STREAM_BUDGET_S", "1.0")
    if phase == "during-start":
        cli = FakeCli(tmp_path, monkeypatch, start_delay=5.0)
    else:
        cli = FakeCli(tmp_path, monkeypatch, script=answer_script(model_s=5.0))
    turns = Turns(monkeypatch, compose_s=0.2)
    user = f"budget-{phase}-{endpoint.strip('/').replace('/', '-')}"
    try:
        t0 = time.monotonic()
        if endpoint == "/turn/stream":
            timed = _stream(server, user, "A", t0=t0)
            _print_timed(f"budget expiry {phase}", timed)
            assert _lines(timed)[-1].get("error") == "budget_exceeded"
        else:
            r = httpx.post(f"{server}/turn", timeout=20, json={"user_id": user, "text": "A", "channel": "live"})
            assert r.status_code == 200 and r.json()["reply"]
        assert time.monotonic() - t0 < 3.0
        assert len(cli.pids()) == 1
        _assert_all_closed(cli, turns)
        assert turns.inbox == []
    finally:
        svc._sessions.reset(user)

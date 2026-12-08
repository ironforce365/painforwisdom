"""/turn/stream under a real uvicorn server: how a turn ends when the budget
fires while lines are flowing, when the agent CLI fails to start, and what
happens when the client goes away.

TestClient cannot show either: it reads the whole response in its own loop, so
the body never waits on a slow writer and a client disconnect never reaches the
app. Here the app runs in uvicorn on a local port and the test reads it over
HTTP. The agent, gate and side effects are fakes: no model, no credentials.

1. A budget expiry ends the turn as every caught failure does (canned delta,
   then done with error "budget_exceeded"), also when thinking or answer lines
   are being sent at the moment it fires. Regression: the keep-alive wrapper
   once parked the body outside its asyncio.timeout after each line, so the
   expiry cancelled the stream with no done line.
2. A CLI that rejects an option exits at start; the turn ends with the canned
   delta and a done line with error "agent_failed", never a cut stream.
3. A client that leaves during generation or the gate does not abandon the
   turn: the session store, the gate, the inbox entry and the memory write
   still happen; only the sending stops.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import socket
import threading
import time

import httpx
import pytest

pytest.importorskip("uvicorn")

import uvicorn

import agent.service as svc

pytestmark = pytest.mark.integration

TURNS = 40


@pytest.fixture
def server(monkeypatch, tmp_path):
    """The coach app in a real uvicorn server on a free local port."""
    monkeypatch.setenv("COACH_INBOX_ROOT", str(tmp_path / "inbox"))
    monkeypatch.setenv("COACH_DEBUG", "false")
    monkeypatch.delenv("COACH_STREAM_RATIONALE", raising=False)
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


def _turn_lines(base: str, user_id: str, channel: str = "test") -> list[dict]:
    """One whole /turn/stream turn; a cut stream raises or ends without done."""
    lines: list[dict] = []
    with httpx.stream(
        "POST", f"{base}/turn/stream", timeout=10,
        json={"user_id": user_id, "text": "hi", "channel": channel},
    ) as r:
        assert r.status_code == 200
        for raw in r.iter_lines():
            if raw.strip():
                lines.append(json.loads(raw))
    return lines


async def _streams_forever(user_id, text):
    """An agent that sends thinking and answer text without pause."""
    yield ("stage", "generating")
    while True:
        yield ("thinking", "Still weighing it. ")
        yield "word "
        await asyncio.sleep(0.001)


@pytest.mark.parametrize("gate", [True, False], ids=["gate_on", "gate_off"])
def test_budget_expiry_while_lines_flow_ends_with_done(server, monkeypatch, gate):
    monkeypatch.setenv("COACH_GROUNDING_GATE", "1" if gate else "0")
    monkeypatch.setenv("COACH_TOPIC_GUARD", "0")
    monkeypatch.setenv("COACH_STREAM_BUDGET_S", "0.05")
    monkeypatch.setattr(svc, "_stream_agent", _streams_forever)
    canned = svc.conn_trouble_reply(None)

    ok = 0
    endings = []
    for i in range(TURNS):
        try:
            lines = _turn_lines(server, f"budget-{i}")
        except httpx.HTTPError as e:  # the stream was cut
            endings.append(f"cut: {type(e).__name__}")
            continue
        if lines[-2:] == [
            {"delta": canned},
            {"done": True, "crisis": False, "error": "budget_exceeded"},
        ]:
            ok += 1
        else:
            endings.append(f"ended with {lines[-1:]}")
        # Thinking and answer lines really were flowing when it fired.
        assert any("thinking" in ln for ln in lines)
    print(f"\nbudget expiry while lines flow, gate {'on' if gate else 'off'}: "
          f"{ok} of {TURNS} turns end with canned delta + done budget_exceeded")
    assert ok == TURNS, endings[:5]


def test_cli_that_rejects_an_option_ends_with_done(server, monkeypatch, tmp_path):
    """Through the REAL `_stream_agent`, SDK client and transport, with a fake
    CLI that rejects --thinking-display the way a CLI older than 2.1.97 (bundled
    with claude-agent-sdk < 0.1.58) does: it exits at start. The turn ends like
    every caught failure and writes no inbox entry."""
    cli = tmp_path / "cli"
    cli.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do\n'
        '  if [ "$a" = "--thinking-display" ]; then\n'
        "    echo \"error: unknown option '--thinking-display'\" >&2; exit 1\n"
        "  fi\n"
        "done\n"
        "exit 2\n"
    )
    cli.chmod(0o755)
    real_build = svc._build_agent_options
    monkeypatch.setattr(
        svc, "_build_agent_options",
        lambda *a, **k: dataclasses.replace(real_build(*a, **k), cli_path=str(cli)),
    )

    async def fake_compose(user_id, text):
        return "q", []

    monkeypatch.setattr(svc, "_compose_turn_prompt", fake_compose)
    inbox = []
    monkeypatch.setattr(svc, "write_inbox_entry", lambda **k: inbox.append(k))
    monkeypatch.setenv("COACH_TOPIC_GUARD", "0")

    for gate in ("1", "0"):
        monkeypatch.setenv("COACH_GROUNDING_GATE", gate)
        assert _turn_lines(server, "cli-u", channel="live") == [
            {"stage": "retrieving"},
            {"stage": "generating"},
            {"delta": svc.conn_trouble_reply(None)},
            {"done": True, "crisis": False, "error": "agent_failed"},
        ]
    assert inbox == []


@pytest.mark.parametrize("phase", ["generating", "checking"])
def test_client_leaving_does_not_abandon_the_turn(
    server, monkeypatch, tmp_path, caplog, phase
):
    """The client reads two lines of ``phase`` (the stage line and one
    keep-alive) and closes the connection. The turn still runs to its end: the
    session id is stored, the gate finishes, the inbox entry and the memory write
    happen; nothing is logged as an error and nothing is left running."""
    monkeypatch.setenv("COACH_GROUNDING_GATE", "1")
    monkeypatch.setenv("COACH_TOPIC_GUARD", "0")
    monkeypatch.delenv("COACH_STREAM_BUDGET_S", raising=False)
    monkeypatch.setattr(svc, "STAGE_KEEPALIVE_S", 0.05)
    slow = 1.0
    user = f"leaver-{phase}"

    async def agent(user_id, text):
        yield ("stage", "generating")
        if phase == "generating":
            await asyncio.sleep(slow)
        # Where the real `_stream_agent` stores the SDK session id.
        svc._sessions.set(user_id, "sid-" + phase)
        yield "Draft answer."

    gate_done = threading.Event()

    async def gate(reply, **kw):
        if phase == "checking":
            await asyncio.sleep(slow)
        gate_done.set()
        return "GATED: " + reply

    memory = []
    inbox = []
    monkeypatch.setattr(svc, "_stream_agent", agent)
    monkeypatch.setattr(svc, "_gate_and_guard", gate)
    monkeypatch.setattr(svc, "write_user_memory", lambda uid, text: memory.append(uid))
    monkeypatch.setattr(svc, "write_inbox_entry", lambda **k: inbox.append(k))
    caplog.set_level(logging.WARNING)

    seen = []
    with httpx.stream(
        "POST", f"{server}/turn/stream", timeout=10,
        json={"user_id": user, "text": "hi", "channel": "live"},
    ) as r:
        for raw in r.iter_lines():
            seen.append(json.loads(raw))
            if seen.count({"stage": phase}) == 2:
                break  # mid-stage: leave now
    # Leaving the block closed the connection while the stage was running.
    assert seen[-2:] == [{"stage": phase}] * 2
    assert not gate_done.is_set()

    try:
        deadline = time.monotonic() + 5
        while not (memory and inbox) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert svc._sessions.get(user) == "sid-" + phase
        assert gate_done.is_set()
        assert [k["assistant_text"] for k in inbox] == ["GATED: Draft answer."]
        assert memory == [user]

        deadline = time.monotonic() + 5
        while (svc._bg_tasks or svc._turn_tasks) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not svc._bg_tasks and not svc._turn_tasks
        errors = [rec for rec in caplog.records if rec.levelno >= logging.ERROR]
        assert errors == [], [rec.getMessage() for rec in errors]
    finally:
        svc._sessions.reset(user)

"""/turn/stream line queue is bounded for a reader that stalls.

Decision 2026-12-07 (docs/os/decisions.md): the per-turn queue between the
stream body and the response (`_LineChannel`) holds at most
STREAM_QUEUE_MAX_LINES lines and STREAM_QUEUE_MAX_BYTES bytes of lines. Past
either bound the oldest queued thinking line is dropped first; answer deltas,
done and stage lines are never dropped (answer deltas are merged into the one
before them once only never-dropped lines fill the line bound). ``emit`` never
waits, so the turn body is never blocked by the reader: it finishes, stores the
session, writes the inbox entry and the memory, within its budget.

The reader here models the server: it takes a line, hands it on, and asks for
the next; a stalled reader stops asking. Fakes only: no model, no server.
"""
from __future__ import annotations

import asyncio
import json
import time

import pytest

import agent.service as svc

MAX_LINES = svc.STREAM_QUEUE_MAX_LINES
MAX_BYTES = svc.STREAM_QUEUE_MAX_BYTES


def _thinking(i: int) -> str:
    return json.dumps({"thinking": f"thought {i:05d} " + "x" * 80}) + "\n"


def _delta(text: str) -> str:
    return json.dumps({"delta": text}) + "\n"


async def _take_all(ch: svc._LineChannel) -> list:
    out = []
    while len(ch):
        out.append(await ch.get())
        ch.task_done()
    return out


# ------------------------------------------------------------ the channel


def test_thinking_alone_stays_within_the_bound_and_keeps_the_newest():
    async def run():
        ch = svc._LineChannel()
        for i in range(5000):
            ch.emit(_thinking(i))
            assert len(ch) <= MAX_LINES and ch.queued_bytes <= MAX_BYTES
        return ch, await _take_all(ch)

    ch, got = asyncio.run(run())
    assert ch.peak_lines <= MAX_LINES and ch.peak_bytes <= MAX_BYTES
    assert ch.dropped_thinking == 5000 - len(got)
    # The oldest went first: what is left is the newest, in order.
    assert got == [_thinking(i) for i in range(5000 - len(got), 5000)]


def test_never_dropped_lines_survive_a_full_queue_in_order():
    """Stage, answer delta, debug footer delta and done all survive a queue full
    of thinking; the answer delta and the footer stay two separate deltas."""
    async def run():
        ch = svc._LineChannel()
        ch.emit(svc._stage_line("generating"))
        for i in range(3000):
            ch.emit(_thinking(i))
        ch.emit(svc._stage_line("checking"))
        ch.emit(_delta("The answer."))
        ch.emit(_delta("\n\n- kb sources: a"))
        ch.emit(json.dumps({"done": True, "crisis": False}) + "\n")
        return ch, await _take_all(ch)

    ch, got = asyncio.run(run())
    kept = [ln for ln in got if "thinking" not in ln]
    assert kept == [
        svc._stage_line("generating"),
        svc._stage_line("checking"),
        _delta("The answer."),
        _delta("\n\n- kb sources: a"),
        json.dumps({"done": True, "crisis": False}) + "\n",
    ]
    assert ch.peak_lines <= MAX_LINES and ch.peak_bytes <= MAX_BYTES
    assert ch.dropped_thinking > 0


def test_deltas_beyond_the_line_bound_are_merged_never_dropped():
    async def run():
        ch = svc._LineChannel()
        ch.emit(svc._stage_line("generating"))
        words = [f"w{i} " for i in range(3 * MAX_LINES)]
        for i, w in enumerate(words):
            ch.emit(_thinking(i))
            ch.emit(_delta(w))
        ch.emit(json.dumps({"done": True, "crisis": False}) + "\n")
        return ch, words, await _take_all(ch)

    ch, words, got = asyncio.run(run())
    assert ch.peak_lines <= MAX_LINES + 1
    parsed = [json.loads(ln) for ln in got]
    assert parsed[0] == {"stage": "generating"}
    assert parsed[-1] == {"done": True, "crisis": False}
    # Every thinking line went before any answer text did.
    assert not any("thinking" in p for p in parsed)
    assert "".join(p["delta"] for p in parsed if "delta" in p) == "".join(words)
    assert all(set(p) <= {"stage", "delta", "done", "crisis"} for p in parsed)


def test_a_reader_that_keeps_up_sees_every_line_unchanged():
    async def run():
        ch = svc._LineChannel()
        out = []
        for i in range(2 * MAX_LINES):
            ch.emit(_thinking(i))
            ch.emit(_delta(f"w{i} "))
            out += await _take_all(ch)
        return ch, out

    ch, got = asyncio.run(run())
    assert ch.dropped_thinking == 0
    assert got == [ln for i in range(2 * MAX_LINES) for ln in (_thinking(i), _delta(f"w{i} "))]


def test_sent_waits_for_the_reader_and_not_after_it_left():
    async def run():
        ch = svc._LineChannel()
        ch.emit(_delta("a"))
        waiter = asyncio.ensure_future(ch.sent())
        await asyncio.sleep(0)
        assert not waiter.done()
        assert await ch.get() == _delta("a")
        await asyncio.sleep(0)
        assert not waiter.done()  # taken, not yet handed on
        ch.task_done()
        await asyncio.wait_for(waiter, 1)
        ch.emit(_delta("b"))
        ch.drop_reader()
        await asyncio.wait_for(ch.sent(), 1)
        ch.emit(_delta("c"))  # dropped: the reader is gone
        assert len(ch) == 0

    asyncio.run(run())


# --------------------------------------------- a whole turn, reader stalled


@pytest.fixture
def turn_env(monkeypatch, tmp_path):
    monkeypatch.setenv("COACH_INBOX_ROOT", str(tmp_path))
    monkeypatch.setenv("COACH_DEBUG", "false")
    monkeypatch.delenv("COACH_STREAM_RATIONALE", raising=False)
    monkeypatch.setenv("COACH_STREAM_BUDGET_S", "10")
    monkeypatch.setattr(svc, "detect_validation_signals", lambda *a, **k: [])
    channels: list[svc._LineChannel] = []

    class Recorded(svc._LineChannel):
        def __init__(self) -> None:
            super().__init__()
            channels.append(self)

    monkeypatch.setattr(svc, "_LineChannel", Recorded)
    env = {"channels": channels, "inbox": [], "memory": []}
    monkeypatch.setattr(svc, "write_inbox_entry", lambda **k: env["inbox"].append(k))
    monkeypatch.setattr(svc, "write_user_memory", lambda uid, text: env["memory"].append(uid))

    async def passthrough_gate(reply, **kw):
        return "GATED: " + reply

    monkeypatch.setattr(svc, "_gate_and_guard", passthrough_gate)
    return env


def _set_gate(monkeypatch, on: bool) -> None:
    monkeypatch.setenv("COACH_GROUNDING_GATE", "1" if on else "0")
    monkeypatch.setenv("COACH_TOPIC_GUARD", "0")


async def _stalled_turn(user: str, stall_after: int, timeout: float = 5.0):
    """Read ``stall_after`` lines, stop reading until the body has finished
    (session, inbox, memory included), then read the rest. Returns the lines
    and how long the body took while the reader was stalled."""
    resp = await svc.turn_stream(svc.Turn(user_id=user, text="hi", channel="live"))
    it = resp.body_iterator
    lines = [json.loads(await it.__anext__()) for _ in range(stall_after)]
    t0 = time.monotonic()
    while (svc._turn_tasks or svc._bg_tasks) and time.monotonic() - t0 < timeout:
        await asyncio.sleep(0.01)
    body_s = time.monotonic() - t0
    assert not svc._turn_tasks, "the turn body did not finish while the reader stalled"
    async for raw in it:
        lines.append(json.loads(raw))
    return lines, body_s


def test_stalled_reader_gate_on(turn_env, monkeypatch):
    """Gate on: thousands of thinking lines while the reader stalls. The body
    finishes on its own, the queue stays within the bound, thinking is dropped,
    and the gated answer delta and done arrive when the reader comes back."""
    _set_gate(monkeypatch, True)
    n = 5000
    user = "stall-gate-on"

    async def agent(user_id, text):
        yield ("stage", "generating")
        for i in range(n):
            yield ("thinking", f"thought {i:05d} " + "x" * 80)
        svc._sessions.set(user_id, "sid-stall")
        yield "Draft answer."

    monkeypatch.setattr(svc, "_stream_agent", agent)
    try:
        lines, body_s = asyncio.run(_stalled_turn(user, stall_after=2))
        assert svc._sessions.get(user) == "sid-stall"
    finally:
        svc._sessions.reset(user)

    ch = turn_env["channels"][0]
    assert ch.peak_lines <= MAX_LINES and ch.peak_bytes <= MAX_BYTES
    assert ch.dropped_thinking > 0
    assert body_s < float(svc.os.environ["COACH_STREAM_BUDGET_S"])
    assert lines[:2] == [{"stage": "retrieving"}, {"stage": "generating"}]
    assert lines[-3:] == [
        {"stage": "checking"},
        {"delta": "GATED: Draft answer."},
        {"done": True, "crisis": False},
    ]
    thinking = [ln["thinking"] for ln in lines if "thinking" in ln]
    assert len(thinking) + ch.dropped_thinking == n
    # The newest thinking survived: the last one sent is the last one queued.
    assert thinking[-1].startswith(f"thought {n - 1:05d}")
    assert [k["assistant_text"] for k in turn_env["inbox"]] == ["GATED: Draft answer."]
    assert turn_env["memory"] == [user]


def test_stalled_reader_gate_off_keeps_every_answer_token(turn_env, monkeypatch):
    """Gate and guard off: thinking and answer tokens interleave while the
    reader stalls. Every answer token arrives (some merged into one delta),
    then done; thinking went first; the inbox entry is written."""
    _set_gate(monkeypatch, False)
    n = 3000
    words = [f"w{i} " for i in range(n)]

    async def agent(user_id, text):
        yield ("stage", "generating")
        for i, w in enumerate(words):
            yield ("thinking", f"thought {i:05d} " + "x" * 80)
            yield w

    monkeypatch.setattr(svc, "_stream_agent", agent)
    lines, body_s = asyncio.run(_stalled_turn("stall-gate-off", stall_after=2))

    ch = turn_env["channels"][0]
    assert ch.peak_lines <= MAX_LINES + 1 and ch.peak_bytes <= MAX_BYTES
    assert ch.dropped_thinking > 0
    assert body_s < float(svc.os.environ["COACH_STREAM_BUDGET_S"])
    assert "".join(ln["delta"] for ln in lines if "delta" in ln) == "".join(words)
    assert lines[-1] == {"done": True, "crisis": False}
    assert [k["assistant_text"] for k in turn_env["inbox"]] == ["".join(words)]


def test_stalled_reader_budget_expiry_still_ends_with_done(turn_env, monkeypatch):
    """The budget fires while the reader is stalled and the agent keeps sending:
    the body is not held by the reader, so the expiry lands in its timeout and
    the turn ends with the canned delta and done budget_exceeded."""
    _set_gate(monkeypatch, True)
    monkeypatch.setenv("COACH_STREAM_BUDGET_S", "0.3")

    async def forever(user_id, text):
        yield ("stage", "generating")
        while True:
            yield ("thinking", "Still weighing it. " + "x" * 80)
            await asyncio.sleep(0)

    monkeypatch.setattr(svc, "_stream_agent", forever)
    lines, body_s = asyncio.run(_stalled_turn("stall-budget", stall_after=2))

    ch = turn_env["channels"][0]
    assert ch.peak_lines <= MAX_LINES and ch.peak_bytes <= MAX_BYTES
    assert ch.dropped_thinking > 0
    assert body_s < 2.0
    assert lines[-2:] == [
        {"delta": svc.conn_trouble_reply(None)},
        {"done": True, "crisis": False, "error": "budget_exceeded"},
    ]
    assert turn_env["inbox"] == []

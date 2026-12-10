"""What the per-user turn lock covers, under a real uvicorn server (same set-up
as test_agent_turn_serialization.py; TestClient cannot show a client leaving).

- The lock is released once a turn has stored its session and written its
  inbox entry; its memory write runs on without the lock, so the next turn of
  the user does not wait for it. Memory writes of one user still run in order.
- /outreach takes the lock; while a turn of the user runs or waits it is
  skipped (409), not queued. A turn or a reset of the user that arrives while
  an outreach runs cancels it (409) and does not wait for its generation.
- The wait for the lock does not draw on the turn's budget.
- /reset answers at once. With a turn or memory write of the user in flight
  it resets in the background under the lock, once they end (bounded by
  RESET_WAIT_S); with nothing in flight it resets before answering.
- A /turn/stream turn still waiting for the lock when its client leaves is
  dropped: no agent run, no inbox entry, no memory write; it leaves the queue.
  /turn (non-stream) keeps running in that case.

The agent, gate, inbox and memory are fakes: no model, no embeddings, no
memory service, no credentials.
"""
from __future__ import annotations

import asyncio
import json
import socket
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
DONE = {"done": True, "crisis": False}


@pytest.fixture
def server(monkeypatch, tmp_path):
    """The coach app in a real uvicorn server on a free local port."""
    monkeypatch.setenv("COACH_INBOX_ROOT", str(tmp_path / "inbox"))
    monkeypatch.setenv("COACH_DEBUG", "false")
    monkeypatch.setenv("COACH_GROUNDING_GATE", "1")
    monkeypatch.setenv("COACH_TOPIC_GUARD", "0")
    monkeypatch.delenv("COACH_STREAM_RATIONALE", raising=False)
    monkeypatch.delenv("COACH_STREAM_BUDGET_S", raising=False)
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


class Coach:
    """Fake agent, gate, inbox and memory that log every step. The text of a
    turn names it ("A", "B"; an outreach runs as "OUT"); ``slow_gen[text]`` is
    how long its generation takes, ``slow_memory[text]`` its memory write."""

    def __init__(self, monkeypatch, *, slow_gen=None, slow_memory=None):
        self.events: list[tuple[str, str]] = []
        self.resumed: dict[str, str | None] = {}
        self.active: dict[str, int] = {}
        self.peak: dict[str, int] = {}
        self.inbox: list[str] = []
        self.memory: list[str] = []
        self.slow_gen = slow_gen or {}
        self.slow_memory = slow_memory or {}
        self._lock = threading.Lock()
        monkeypatch.setattr(svc, "_stream_agent", self.stream_agent)
        monkeypatch.setattr(svc, "_chat_with_agent", self.chat_agent)
        monkeypatch.setattr(svc, "_gate_and_guard", self.gate)
        monkeypatch.setattr(svc, "write_inbox_entry", self.write_inbox)
        monkeypatch.setattr(svc, "write_user_memory", self.write_memory)
        monkeypatch.setattr(svc, "delete_user_memory", self.delete_memory)
        monkeypatch.setattr(svc, "_compose_outreach_directive", lambda *a: "OUT")

    def _log(self, what: str, text: str) -> None:
        with self._lock:
            self.events.append((what, text))

    def _enter(self, user_id: str, text: str) -> None:
        # What the real agent would resume, read when it starts.
        self.resumed[text] = svc._sessions.get(user_id)
        self.active[user_id] = self.active.get(user_id, 0) + 1
        self.peak[user_id] = max(self.peak.get(user_id, 0), self.active[user_id])
        self._log("agent start", text)

    def _leave(self, user_id: str, text: str) -> None:
        svc._sessions.set(user_id, "sid-" + text)  # where the real agent stores it
        self.active[user_id] -= 1
        self._log("agent end", text)

    async def stream_agent(self, user_id, text):
        self._enter(user_id, text)
        try:
            yield ("stage", "generating")
            await asyncio.sleep(self.slow_gen.get(text, 0.0))
        finally:
            self._leave(user_id, text)
        yield f"Answer {text}."

    async def chat_agent(self, user_id, text):
        self._enter(user_id, text)
        try:
            await asyncio.sleep(self.slow_gen.get(text, 0.0))
        finally:
            self._leave(user_id, text)
        return f"Answer {text}.", []

    async def gate(self, reply, **kw):
        return reply

    def write_inbox(self, **k):
        self.inbox.append(k["user_text"])
        self._log("inbox", k["user_text"])

    def write_memory(self, user_id, text):
        time.sleep(self.slow_memory.get(text, 0.0))
        self.memory.append(text)
        self._log("memory", text)

    def delete_memory(self, user_id):
        self._log("memory deleted", user_id)


def _wait_for(cond, timeout=5.0) -> None:
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, "condition not met in time"
        time.sleep(0.01)


def _idle() -> bool:
    return not (svc._turn_tasks or svc._bg_tasks or len(svc._user_turns))


def _stream(base, user, text, *, leave_after=None, t0=None):
    """One /turn/stream turn; returns [(seconds since t0, line)]. With
    ``leave_after`` the client closes the connection once that many lines
    matched it."""
    t0 = t0 if t0 is not None else time.monotonic()
    seen = []
    with httpx.stream(
        "POST", f"{base}/turn/stream", timeout=20,
        json={"user_id": user, "text": text, "channel": "live"},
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


def _first_at(timed, line):
    """Seconds at which ``line`` first arrived."""
    return next(t for t, ln in timed if ln == line)


# --- What the lock covers (task t-59640195) --------------------------------


def test_next_turn_not_blocked_by_the_memory_write(server, monkeypatch):
    """A has ended (done line read) and its memory write takes 6 s. B, sent
    right after, starts at once: the lock is released once A has stored its
    session and written its inbox entry. B resumes A's session, and the memory
    writes still land in turn order (B's waits for A's)."""
    user = "quick-second"
    coach = Coach(monkeypatch, slow_memory={"A": 6.0})
    try:
        a = _stream(server, user, "A")
        assert _lines(a)[-1] == DONE
        assert coach.memory == []  # A's write is still running
        b = _stream(server, user, "B")
        waited = _first_at(b, GENERATING)
        print(f"\nsecond message to its generating line: {waited:.2f}s "
              f"(previous turn's memory write: 6 s)")
        _print_timed("B (sent right after A's done line)", b)
        assert waited < 1.0, waited
        assert _collapse(_lines(b)) == [
            RETRIEVING, GENERATING, CHECKING,
            {"delta": "Answer B."}, DONE,
        ]
        assert coach.resumed["B"] == "sid-A"
        assert coach.inbox == ["A", "B"]
        _wait_for(_idle, timeout=15)
        assert coach.memory == ["A", "B"]
        assert svc._sessions.get(user) == "sid-B"
    finally:
        svc._sessions.reset(user)


def _post_outreach(base, user):
    return httpx.post(f"{base}/outreach", timeout=10, json={"user_id": user})


@pytest.mark.parametrize("other", ["running", "waiting"])
def test_outreach_skipped_while_a_turn_runs_or_waits(server, monkeypatch, other):
    """An outreach that arrives while a turn of its user runs (or runs and
    another waits) is skipped: 409, the agent never runs for it, and the turns
    end normally with their own sessions."""
    user = f"outreach-{other}"
    coach = Coach(monkeypatch, slow_gen={"A": 0.8})
    try:
        threads = [threading.Thread(target=_stream, args=(server, user, "A"))]
        threads[0].start()
        _wait_for(lambda: ("agent start", "A") in coach.events)
        if other == "waiting":
            threads.append(threading.Thread(target=_stream, args=(server, user, "B")))
            threads[1].start()
            _wait_for(lambda: svc._user_turns.waiting_or_running(user) == 2)
        r = _post_outreach(server, user)
        print(f"\noutreach while a turn is {other}: {r.status_code} {r.json()}")
        assert r.status_code == 409
        assert r.json() == {"detail": "a turn of this user is running; outreach skipped"}
        for th in threads:
            th.join(timeout=10)
        _wait_for(_idle)
        assert "OUT" not in coach.resumed
        expected = ["A"] if other == "running" else ["A", "B"]
        assert coach.inbox == expected
        assert svc._sessions.get(user) == "sid-" + expected[-1]
    finally:
        svc._sessions.reset(user)


def _outreach_in_thread(base, user, result):
    """POST /outreach in a thread; ``result`` gets the response and when it came."""

    def _go():
        r = _post_outreach(base, user)
        result.update(r=r, at=time.monotonic())

    th = threading.Thread(target=_go)
    th.start()
    return th


# --- Outreach yields to the user (task t-9d06ae15) --------------------------


def test_stream_turn_cancels_a_running_outreach(server, monkeypatch):
    """An outreach runs (3 s of generation); the user's message arrives. The
    turn does not wait for the outreach: it cancels it and reaches its
    generating line at once. The outreach answers 409, and nothing of it
    remains: B resumes the session the user had before the outreach, and
    there is no inbox entry or memory write of it."""
    user = "outreach-yields-stream"
    coach = Coach(monkeypatch, slow_gen={"OUT": 3.0})
    svc._sessions.set(user, "sid-before")
    result = {}
    try:
        o = _outreach_in_thread(server, user, result)
        _wait_for(lambda: ("agent start", "OUT") in coach.events)
        t0 = time.monotonic()
        b = _stream(server, user, "B", t0=t0)
        o.join(timeout=10)
        _wait_for(_idle, timeout=10)
        waited = _first_at(b, GENERATING)
        print(f"\nmessage during a running outreach (3 s of generation) "
              f"to its generating line: {waited:.2f}s")
        print(f"outreach answered {result['at'] - t0:.2f}s after the message: "
              f"{result['r'].status_code} {result['r'].json()}")
        _print_timed("B (sent while the outreach generates)", b)
        assert waited < 1.0, waited
        assert result["r"].status_code == 409
        assert result["r"].json() == {
            "detail": "a turn of this user arrived; outreach cancelled"}
        assert _collapse(_lines(b)) == [
            RETRIEVING, GENERATING, CHECKING, {"delta": "Answer B."}, DONE]
        assert coach.resumed["OUT"] == "sid-before"
        assert coach.resumed["B"] == "sid-before"  # not the outreach's session
        assert coach.peak[user] == 1  # never two agent runs of the user at once
        assert coach.inbox == ["B"] and coach.memory == ["B"]
        assert svc._sessions.get(user) == "sid-B"
        assert user not in svc._outreaches
    finally:
        svc._sessions.reset(user)


def test_plain_turn_cancels_a_running_outreach(server, monkeypatch):
    """/turn (not streaming): same as the stream turn. With no session before
    the outreach, the cancelled outreach leaves none: B starts a fresh one."""
    user = "outreach-yields-plain"
    coach = Coach(monkeypatch, slow_gen={"OUT": 3.0})
    result = {}
    try:
        o = _outreach_in_thread(server, user, result)
        _wait_for(lambda: ("agent start", "OUT") in coach.events)
        t0 = time.monotonic()
        r = httpx.post(f"{server}/turn", timeout=10,
                       json={"user_id": user, "text": "B", "channel": "live"})
        took = time.monotonic() - t0
        o.join(timeout=10)
        _wait_for(_idle, timeout=10)
        print(f"\n/turn during a running outreach answered in {took:.2f}s")
        assert took < 1.0, took
        assert r.json() == {"reply": "Answer B.", "crisis": False}
        assert result["r"].status_code == 409
        assert coach.resumed["B"] is None
        assert coach.inbox == ["B"]
        assert svc._sessions.get(user) == "sid-B"
    finally:
        svc._sessions.reset(user)


def test_outreach_with_no_turn_still_answers(server, monkeypatch):
    """With no turn arriving, the outreach runs to its end under the lock and
    stores the session it continued (the fork of the user's session)."""
    user = "outreach-free"
    coach = Coach(monkeypatch)
    try:
        r = _post_outreach(server, user)
        _wait_for(_idle)
        assert r.status_code == 200
        assert r.json() == {"reply": "Answer OUT.", "crisis": False}
        assert svc._sessions.get(user) == "sid-OUT"
        assert coach.inbox == [] and coach.memory == []  # outreach writes neither
        assert user not in svc._outreaches
    finally:
        svc._sessions.reset(user)


def test_reset_cancels_a_running_outreach(server, monkeypatch):
    """/reset during a running outreach: the outreach is cancelled (409, never
    delivered), the reset answers at once and lands as soon as the outreach
    has let go of the lock, and the user's session is gone."""
    user = "outreach-reset"
    coach = Coach(monkeypatch, slow_gen={"OUT": 3.0})
    svc._sessions.set(user, "sid-before")
    result = {}
    try:
        o = _outreach_in_thread(server, user, result)
        _wait_for(lambda: ("agent start", "OUT") in coach.events)
        t0 = time.monotonic()
        r = httpx.post(f"{server}/reset", timeout=10, json={"user_id": user})
        answered = time.monotonic() - t0
        _wait_for(lambda: ("memory deleted", user) in coach.events)
        landed = time.monotonic() - t0
        o.join(timeout=10)
        _wait_for(_idle, timeout=10)
        print(f"\nreset during a running outreach: answered after {answered:.2f}s, "
              f"reset landed after {landed:.2f}s; outreach: "
              f"{result['r'].status_code} {result['r'].json()}")
        assert r.json()["status"] == "reset"
        assert answered < 0.3, answered
        assert landed < 1.0, landed
        assert result["r"].status_code == 409
        assert result["r"].json() == {"detail": "this user was reset; outreach cancelled"}
        assert svc._sessions.get(user) is None
    finally:
        svc._sessions.reset(user)


# --- The lock wait is off the turn budget (task t-9d06ae15) -----------------


def test_stream_turn_that_waited_ends_without_error(server, monkeypatch):
    """Budget 1 s. A generates for 0.7 s; B arrives as A starts, waits for it,
    then generates for 0.6 s. B's own generation is within its budget, so it
    ends normally although wait and generation together pass 1 s."""
    user = "waited-within-budget"
    monkeypatch.setenv("COACH_STREAM_BUDGET_S", "1.0")
    coach = Coach(monkeypatch, slow_gen={"A": 0.7, "B": 0.6})
    done = {}
    try:
        t0 = time.monotonic()
        a = threading.Thread(target=lambda: done.update(a=_stream(server, user, "A", t0=t0)))
        a.start()
        _wait_for(lambda: ("agent start", "A") in coach.events)
        b = _stream(server, user, "B", t0=t0)
        a.join(timeout=10)
        _wait_for(_idle)
        _print_timed("B (waits for A, then generates 0.6 s; budget 1 s)", b)
        print(f"B total {b[-1][0] - b[0][0]:.2f}s")
        assert _collapse(_lines(b)) == [
            RETRIEVING, GENERATING, CHECKING, {"delta": "Answer B."}, DONE]
        assert b[-1][0] - b[0][0] > 1.0  # wait and generation together pass 1 s
        assert _lines(done["a"])[-1] == DONE
        assert coach.inbox == ["A", "B"] and coach.resumed["B"] == "sid-A"
    finally:
        svc._sessions.reset(user)


def test_plain_turn_that_waited_ends_without_error(server, monkeypatch):
    """/turn: same set-up; B gets its answer, not the connection-trouble reply."""
    user = "plain-waited-within-budget"
    monkeypatch.setenv("COACH_STREAM_BUDGET_S", "1.0")
    coach = Coach(monkeypatch, slow_gen={"A": 0.7, "B": 0.6})
    try:
        a = threading.Thread(target=_stream, args=(server, user, "A"))
        a.start()
        _wait_for(lambda: ("agent start", "A") in coach.events)
        t = time.monotonic()
        r = httpx.post(f"{server}/turn", timeout=10,
                       json={"user_id": user, "text": "B", "channel": "live"})
        took = time.monotonic() - t
        a.join(timeout=10)
        _wait_for(_idle)
        print(f"\n/turn that waited, then generated within budget: {took:.2f}s")
        assert took > 1.0
        assert r.json() == {"reply": "Answer B.", "crisis": False}
        assert coach.inbox == ["A", "B"]
    finally:
        svc._sessions.reset(user)


def test_reset_during_a_running_turn_answers_at_once_and_resets_after_it(server, monkeypatch):
    """/reset during a running turn answers at once (the bot awaits it inline
    and handles updates one at a time, so it must not wait) with pending true.
    The reset itself runs once the turn has stored its session, written its
    inbox entry and its memory: the session is gone and the memory delete comes
    after the turn's memory write. A message sent after the reply runs after the
    reset, on a fresh session."""
    user = "reset-pending"
    coach = Coach(monkeypatch, slow_gen={"A": 0.8}, slow_memory={"A": 0.5})
    try:
        a = threading.Thread(target=_stream, args=(server, user, "A"))
        a.start()
        _wait_for(lambda: ("agent start", "A") in coach.events)
        t = time.monotonic()
        r = httpx.post(f"{server}/reset", timeout=10, json={"user_id": user})
        answered = time.monotonic() - t
        b = _stream(server, user, "B")
        a.join(timeout=10)
        _wait_for(_idle)
        print(f"\nreset during a running turn answered after {answered:.2f}s; "
              f"events: {coach.events}")
        assert r.json() == {"status": "reset", "user_id": user, "pending": True}
        assert answered < 0.3, answered
        ev = coach.events
        deleted = ev.index(("memory deleted", user))
        assert deleted > ev.index(("memory", "A"))
        assert deleted > ev.index(("inbox", "A"))
        assert deleted < ev.index(("agent start", "B"))
        assert coach.resumed["B"] is None  # fresh thread after the reset
        assert _lines(b)[-1] == DONE
    finally:
        svc._sessions.reset(user)


def test_reset_with_nothing_running_resets_before_answering(server, monkeypatch):
    user = "reset-idle"
    coach = Coach(monkeypatch)
    svc._sessions.set(user, "sid-old")
    try:
        r = httpx.post(f"{server}/reset", timeout=10, json={"user_id": user})
        assert r.json() == {"status": "reset", "user_id": user}
        assert ("memory deleted", user) in coach.events
        assert svc._sessions.get(user) is None
        _wait_for(_idle)
    finally:
        svc._sessions.reset(user)


def test_background_reset_wait_is_bounded(server, monkeypatch):
    """A turn that runs past RESET_WAIT_S: the background reset stops waiting
    at the bound and resets anyway."""
    user = "reset-bounded"
    monkeypatch.setattr(svc, "RESET_WAIT_S", 0.3)
    coach = Coach(monkeypatch, slow_gen={"A": 1.5})
    try:
        a = threading.Thread(target=_stream, args=(server, user, "A"))
        a.start()
        _wait_for(lambda: ("agent start", "A") in coach.events)
        t = time.monotonic()
        r = httpx.post(f"{server}/reset", timeout=10, json={"user_id": user})
        assert r.json()["pending"] is True
        _wait_for(lambda: ("memory deleted", user) in coach.events)
        waited = time.monotonic() - t
        a.join(timeout=10)
        _wait_for(_idle)
        print(f"\nbackground reset bounded at 0.3 s ran after {waited:.2f}s")
        assert 0.25 <= waited < 1.0, waited
        ev = coach.events
        assert ev.index(("memory deleted", user)) < ev.index(("agent end", "A"))
    finally:
        svc._sessions.reset(user)


def test_waiting_turn_whose_client_left_is_dropped(server, monkeypatch):
    """A runs slowly; B waits for it and its client leaves; C arrives. B never
    runs (no agent run, no inbox entry, no memory write) and leaves the queue,
    so C starts right after A."""
    user = "drop-waiting"
    coach = Coach(monkeypatch, slow_gen={"A": 1.5})
    done = {}
    try:
        t0 = time.monotonic()
        a = threading.Thread(target=lambda: done.update(a=_stream(server, user, "A", t0=t0)))
        a.start()
        _wait_for(lambda: ("agent start", "A") in coach.events)
        b = _stream(server, user, "B", leave_after=(RETRIEVING, 3), t0=t0)
        assert _lines(b) == [RETRIEVING] * 3
        # B's client is gone: B leaves the queue while A still runs.
        _wait_for(lambda: svc._user_turns.waiting_or_running(user) == 1, timeout=2)
        assert coach.active[user] == 1 and ("agent end", "A") not in coach.events
        c = _stream(server, user, "C", t0=t0)
        a.join(timeout=10)
        _wait_for(_idle)
        _print_timed("A (slow)", done["a"])
        _print_timed("B (waits, client leaves)", b)
        _print_timed("C (arrives after B left)", c)
        a_done = _first_at(done["a"], DONE)
        c_gen = _first_at(c, GENERATING)
        print(f"C's generating line {c_gen - a_done:.2f}s after A's done line")
        assert "B" not in coach.resumed
        assert coach.inbox == ["A", "C"] and coach.memory == ["A", "C"]
        assert coach.resumed["C"] == "sid-A"
        assert c_gen - a_done < 0.5
        assert svc._sessions.get(user) == "sid-C"
    finally:
        svc._sessions.reset(user)


def test_turn_endpoint_client_that_leaves_while_waiting_still_runs(server, monkeypatch):
    """/turn (non-stream) keeps its behaviour: a turn whose client gives up
    while it waits still runs once the lock is free, to its end (session,
    inbox entry, memory)."""
    user = "plain-leaves"
    coach = Coach(monkeypatch, slow_gen={"A": 0.8})
    try:
        a = threading.Thread(target=_stream, args=(server, user, "A"))
        a.start()
        _wait_for(lambda: ("agent start", "A") in coach.events)
        with pytest.raises(httpx.ReadTimeout):
            httpx.post(f"{server}/turn", timeout=0.2,
                       json={"user_id": user, "text": "B", "channel": "live"})
        a.join(timeout=10)
        _wait_for(lambda: ("memory", "B") in coach.events)
        _wait_for(_idle)
        assert coach.resumed["B"] == "sid-A"
        assert coach.inbox == ["A", "B"] and coach.memory == ["A", "B"]
        assert svc._sessions.get(user) == "sid-B"
    finally:
        svc._sessions.reset(user)


# --- Races found in review of PR 245 ---------------------------------------


async def _settle(rounds: int = 20) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


def test_outreach_cancelled_before_its_run_starts_frees_the_lock(monkeypatch):
    """The outreach handler takes the lock, then runs the outreach as a task of
    its own and waits for it. A turn that cancels the run before the task has
    taken its first step (it is queued behind the handlers already ready in the
    same loop iteration) must still free the lock: a task cancelled before it
    starts never runs its body, so its `finally` cannot be what frees it."""
    user = "outreach-unstarted"
    coach = Coach(monkeypatch, slow_gen={"OUT": 3.0})

    async def go():
        handler = asyncio.create_task(svc.outreach(svc.OutreachRequest(user_id=user)))
        await asyncio.sleep(0)  # the handler runs to its wait; the run is queued
        run = svc._outreaches[user]
        assert not run.task.done() and "OUT" not in coach.resumed
        svc._yield_outreach(user, "a turn of this user arrived")
        with pytest.raises(svc.HTTPException) as exc:
            await handler
        assert exc.value.status_code == 409
        await _settle()
        assert svc._user_turns.waiting_or_running(user) == 0, "the lock is still held"
        assert user not in svc._outreaches
        hold = await asyncio.wait_for(svc._user_turns.acquire(user), 1.0)
        hold.release()

    asyncio.run(go())
    assert "OUT" not in coach.resumed  # the outreach never ran its agent


def test_outreach_handler_cancelled_frees_the_lock(monkeypatch):
    """The handler itself cancelled (shutdown) right after it took the lock:
    the run is cancelled and the lock freed. (Its run has taken its first step
    by the time the handler sees the cancellation, as it is ahead in the ready
    queue; the done callback frees the lock either way.)"""
    user = "outreach-unstarted-shutdown"
    coach = Coach(monkeypatch, slow_gen={"OUT": 3.0})

    async def go():
        handler = asyncio.create_task(svc.outreach(svc.OutreachRequest(user_id=user)))
        await asyncio.sleep(0)
        handler.cancel()
        with pytest.raises(asyncio.CancelledError):
            await handler
        await _settle()
        assert svc._user_turns.waiting_or_running(user) == 0, "the lock is still held"
        assert user not in svc._outreaches

    asyncio.run(go())
    assert coach.active.get(user, 0) == 0


def test_outreach_started_before_a_stream_turn_joins_the_queue_is_cancelled(
        server, monkeypatch):
    """A stream turn yields a running outreach when its request arrives, but it
    joins the lock queue only after its first line has been sent. An outreach
    that starts in that gap (it sees no turn waiting) is cancelled once the
    turn joins the queue; the turn does not wait for its generation. The gap
    is held open here by delaying the turn's queue join until the outreach
    generates."""
    user = "outreach-in-the-gap"
    coach = Coach(monkeypatch, slow_gen={"OUT": 3.0})
    in_gap = threading.Event()
    go_on = threading.Event()
    acquire = svc._acquire_unless_gone

    async def late_join(*a, **k):
        in_gap.set()
        while not go_on.is_set():
            await asyncio.sleep(0.01)
        return await acquire(*a, **k)

    monkeypatch.setattr(svc, "_acquire_unless_gone", late_join)
    result, done = {}, {}
    start = time.monotonic()
    try:
        b = threading.Thread(
            target=lambda: done.update(b=_stream(server, user, "B", t0=start)))
        b.start()
        assert in_gap.wait(5)
        o = _outreach_in_thread(server, user, result)
        _wait_for(lambda: ("agent start", "OUT") in coach.events)
        t0 = time.monotonic()
        go_on.set()
        b.join(timeout=10)
        o.join(timeout=10)
        _wait_for(_idle, timeout=10)
        took = _first_at(done["b"], GENERATING) - (t0 - start)
        print(f"\nstream turn joining the queue after an outreach started: generating "
              f"{took:.2f}s after it joined; outreach {result['r'].status_code}")
        assert result["r"].status_code == 409
        assert result["r"].json() == {
            "detail": "a turn of this user arrived; outreach cancelled"}
        assert ("agent end", "OUT") in coach.events
        assert coach.events.index(("agent end", "OUT")) < coach.events.index(
            ("agent start", "B"))
        assert coach.inbox == ["B"]
        assert took < 1.0, took
    finally:
        go_on.set()
        svc._sessions.reset(user)


def test_finished_outreach_keeps_the_users_grounding_thread(server, monkeypatch):
    """A finished outreach stores its fork's session id as the user's session
    (here "sid-OUT"; the fake stores "sid-<text>"). Grounding data is keyed by
    thread, so the thread stays the one the user's session had before the
    fork: the outreach's gate and the next turn's validation detector both get
    "sid-A", and the next turn's open validations are the ones its earlier
    turns opened. A reset drops the mapping."""
    user = "outreach-keeps-thread"
    coach = Coach(monkeypatch)
    gate_threads: list[tuple[str, str]] = []
    detect_threads: list[tuple[str, str]] = []

    async def gate(reply, **kw):
        gate_threads.append((reply, kw["thread_id"]))
        return reply

    def detect(text, **kw):
        detect_threads.append((text, kw["thread_id"]))
        return []

    monkeypatch.setattr(svc, "_gate_and_guard", gate)
    monkeypatch.setattr(svc, "detect_validation_signals", detect)
    try:
        _stream(server, user, "A")
        assert svc._sessions.get(user) == "sid-A"
        r = _post_outreach(server, user)
        assert r.status_code == 200
        assert svc._sessions.get(user) == "sid-OUT"  # the fork resumes from here
        assert coach.resumed["OUT"] == "sid-A"
        r = httpx.post(f"{server}/turn", timeout=10,
                       json={"user_id": user, "text": "B", "channel": "live"})
        assert r.status_code == 200
        assert coach.resumed["B"] == "sid-OUT"
        _wait_for(_idle, timeout=10)
        print(f"\ngate threads: {gate_threads}\ndetect threads: {detect_threads}")
        assert ("Answer OUT.", "sid-A") in gate_threads
        assert ("B", "sid-A") in detect_threads
        # A second outreach forks the fork; the thread is still the first one.
        svc._sessions.set(user, "sid-OUT-1")
        svc._fork_threads["sid-OUT-1"] = "sid-A"
        assert svc._grounding_thread(user) == "sid-A"
        r = httpx.post(f"{server}/reset", timeout=10, json={"user_id": user})
        assert r.status_code == 200
        _wait_for(lambda: svc._sessions.get(user) is None)
        assert "sid-OUT-1" not in svc._fork_threads
        assert svc._grounding_thread(user) == user
    finally:
        svc._sessions.reset(user)
        svc._fork_threads.clear()

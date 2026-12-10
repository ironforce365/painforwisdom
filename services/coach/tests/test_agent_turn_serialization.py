"""One turn of a user at a time, on /turn/stream and /turn, under a real uvicorn
server (same set-up as test_agent_stream_integration.py: TestClient cannot show
a client leaving mid-turn).

The case that broke: turn A's client leaves during generation (A keeps running,
on purpose), turn B of the same user arrives. Before, B started at once: both
resumed the same agent session, the inbox got B before A and A's session id was
stored last, so B's exchange dropped out of the conversation. Now B waits until
A has stored its session and written its inbox entry, then resumes A's session
(A's memory write runs on without the lock: test_agent_turn_lock_scope.py).

Also: turns of different users are not serialized; the wait for the lock has a
bound of its own (as long as the budget); a failed turn releases the lock. The
agent, gate and side effects are fakes: no model, no embeddings, no credentials.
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
    """Fake agent, gate, inbox and memory that log every step of every turn.
    The text of a turn names it ("A", "B"); ``slow[text]`` is how long its
    generation (or its gate) takes."""

    def __init__(self, monkeypatch, *, slow_gen=None, slow_gate=None, slow_memory=0.0):
        self.events: list[tuple[str, str]] = []
        self.resumed: dict[str, str | None] = {}
        self.active: dict[str, int] = {}
        self.peak: dict[str, int] = {}
        self.peak_all = 0
        self.inbox: list[str] = []
        self.memory: list[str] = []
        self.slow_gen = slow_gen or {}
        self.slow_gate = slow_gate or {}
        self.slow_memory = slow_memory
        self.fail_agent: set[str] = set()
        self.fail_inbox: set[str] = set()
        self._lock = threading.Lock()
        monkeypatch.setattr(svc, "_stream_agent", self.stream_agent)
        monkeypatch.setattr(svc, "_chat_with_agent", self.chat_agent)
        monkeypatch.setattr(svc, "_gate_and_guard", self.gate)
        monkeypatch.setattr(svc, "write_inbox_entry", self.write_inbox)
        monkeypatch.setattr(svc, "write_user_memory", self.write_memory)

    def _log(self, what: str, text: str) -> None:
        with self._lock:
            self.events.append((what, text))

    def _enter(self, user_id: str, text: str) -> None:
        # What the real agent would resume: read when it starts, as
        # `_build_agent_options` does.
        self.resumed[text] = svc._sessions.get(user_id)
        self.active[user_id] = self.active.get(user_id, 0) + 1
        self.peak[user_id] = max(self.peak.get(user_id, 0), self.active[user_id])
        self.peak_all = max(self.peak_all, sum(self.active.values()))
        self._log("agent start", text)

    def _leave(self, user_id: str, text: str, ok: bool) -> None:
        if ok:  # where the real agent stores the SDK session id
            svc._sessions.set(user_id, "sid-" + text)
        self.active[user_id] -= 1
        self._log("agent end", text)

    async def stream_agent(self, user_id, text):
        self._enter(user_id, text)
        ok = False
        try:
            yield ("stage", "generating")
            await asyncio.sleep(self.slow_gen.get(text, 0.0))
            if text in self.fail_agent:
                raise RuntimeError("agent fell over")
            ok = True
        finally:
            self._leave(user_id, text, ok)
        yield f"Answer {text}."

    async def chat_agent(self, user_id, text):
        self._enter(user_id, text)
        ok = False
        try:
            await asyncio.sleep(self.slow_gen.get(text, 0.0))
            if text in self.fail_agent:
                raise RuntimeError("agent fell over")
            ok = True
        finally:
            self._leave(user_id, text, ok)
        return f"Answer {text}.", []

    async def gate(self, reply, **kw):
        await asyncio.sleep(self.slow_gate.get(reply.split()[-1].rstrip("."), 0.0))
        return reply

    def write_inbox(self, **k):
        text = k["user_text"]
        if text in self.fail_inbox:
            raise OSError("inbox disk full")
        self.inbox.append(text)
        self._log("inbox", text)

    def write_memory(self, user_id, text):
        time.sleep(self.slow_memory)
        self.memory.append(text)
        self._log("memory", text)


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
        "POST", f"{base}/turn/stream", timeout=10,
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


def test_turn_b_waits_for_turn_a_whose_client_left(server, monkeypatch):
    """A's client leaves during generation; B of the same user arrives while A
    still generates. B waits (retrieving keep-alives), then resumes the session
    A stored; inbox and memory are A then B; the stored session is B's; the
    agent never runs twice at once for this user. B does not wait for A's
    memory write, which still lands before B's."""
    user = "same-user"
    coach = Coach(monkeypatch, slow_gen={"A": 0.8, "B": 0.1}, slow_memory=0.2)
    svc._sessions.set(user, "sid-before")
    try:
        t0 = time.monotonic()
        a = _stream(server, user, "A", leave_after=(GENERATING, 2), t0=t0)
        # A's client is gone mid-generation; A is still running.
        assert _lines(a) == [RETRIEVING, GENERATING, GENERATING]
        assert coach.active[user] == 1 and coach.inbox == []

        b = _stream(server, user, "B", t0=t0)
        _wait_for(_idle)

        _print_timed("A (client leaves during generation)", a)
        _print_timed("B (same user, arrives while A generates)", b)
        print("\nevents:", coach.events)

        b_lines = _lines(b)
        # B waited with retrieving keep-alives, then ran normally.
        assert b_lines[:2] == [RETRIEVING, RETRIEVING]
        assert _collapse(b_lines) == [
            RETRIEVING, GENERATING, CHECKING,
            {"delta": "Answer B."}, {"done": True, "crisis": False},
        ]
        assert coach.resumed == {"A": "sid-before", "B": "sid-A"}
        assert svc._sessions.get(user) == "sid-B"
        assert coach.inbox == ["A", "B"]
        assert coach.memory == ["A", "B"]
        assert coach.peak[user] == 1
        # B's work started only after A's session and inbox entry.
        assert coach.events.index(("inbox", "A")) < coach.events.index(("agent start", "B"))
        assert coach.events.index(("agent end", "A")) < coach.events.index(("agent start", "B"))
    finally:
        svc._sessions.reset(user)


def test_two_users_run_in_parallel(server, monkeypatch):
    """Turns of different users never wait on each other."""
    coach = Coach(monkeypatch, slow_gen={"U1": 0.6, "U2": 0.6})
    results = {}

    def run(user, text):
        results[text] = _lines(_stream(server, user, text))

    t0 = time.monotonic()
    threads = [threading.Thread(target=run, args=(u, x)) for u, x in (("u1", "U1"), ("u2", "U2"))]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=10)
    elapsed = time.monotonic() - t0
    _wait_for(_idle)
    try:
        print(f"\ntwo users, 0.6 s of generation each: both done in {elapsed:.2f}s")
        assert coach.peak_all == 2  # both agents ran at the same moment
        assert elapsed < 1.1, elapsed  # serialized would take >= 1.2 s
        for text in ("U1", "U2"):
            assert results[text][0] == RETRIEVING
            assert results[text][-2:] == [{"delta": f"Answer {text}."}, {"done": True, "crisis": False}]
            # Nobody waited, so no retrieving keep-alive.
            assert results[text].count(RETRIEVING) == 1
    finally:
        svc._sessions.reset("u1")
        svc._sessions.reset("u2")


def test_budget_runs_out_while_waiting(server, monkeypatch):
    """A holds the lock in its gate (outside its budget) longer than B may wait
    for the lock (a bound of its own, as long as the budget): B ends as a budget
    expiry does, its agent never runs, and A still finishes normally."""
    user = "waits-too-long"
    monkeypatch.setenv("COACH_STREAM_BUDGET_S", "0.4")
    coach = Coach(monkeypatch, slow_gate={"A": 1.2})
    try:
        t0 = time.monotonic()
        a = _stream(server, user, "A", leave_after=(CHECKING, 1), t0=t0)
        assert _lines(a)[-1] == CHECKING
        b = _stream(server, user, "B", t0=t0)
        _wait_for(_idle)
        _print_timed("B (budget 0.4 s runs out while A is in its gate)", b)

        b_lines = _lines(b)
        assert b_lines[0] == RETRIEVING
        assert set(map(json.dumps, b_lines[:-2])) == {json.dumps(RETRIEVING)}
        assert b_lines[-2:] == [
            {"delta": svc.conn_trouble_reply(None)},
            {"done": True, "crisis": False, "error": "budget_exceeded"},
        ]
        assert 0.35 <= b[-1][0] - b[0][0] < 1.0
        assert "B" not in coach.resumed
        assert coach.inbox == ["A"] and svc._sessions.get(user) == "sid-A"
    finally:
        svc._sessions.reset(user)


def test_turn_budget_runs_out_while_waiting(server, monkeypatch):
    """/turn: same wait bound; the reply is the canned connection-trouble reply."""
    user = "turn-waits-too-long"
    monkeypatch.setenv("COACH_STREAM_BUDGET_S", "0.4")
    coach = Coach(monkeypatch, slow_gate={"A": 1.2})
    try:
        a = threading.Thread(target=_stream, args=(server, user, "A"))
        a.start()
        _wait_for(lambda: ("agent end", "A") in coach.events)
        t = time.monotonic()
        r = httpx.post(f"{server}/turn", timeout=10,
                       json={"user_id": user, "text": "B", "channel": "live"})
        waited = time.monotonic() - t
        a.join(timeout=10)
        _wait_for(_idle)
        assert r.json() == {"reply": svc.conn_trouble_reply(None), "crisis": False}
        assert 0.35 <= waited < 1.0
        assert "B" not in coach.resumed and coach.inbox == ["A"]
    finally:
        svc._sessions.reset(user)


@pytest.mark.parametrize("failure", ["agent", "inbox"])
def test_a_failed_turn_releases_the_lock(server, monkeypatch, failure):
    """A fails, caught (agent raises: done with error agent_failed) or not
    (inbox write raises: stream cut without done). B of the same user then runs
    at once and normally, with nothing left locked."""
    user = f"fails-{failure}"
    coach = Coach(monkeypatch)
    if failure == "agent":
        coach.fail_agent.add("A")
    else:
        coach.fail_inbox.add("A")
    try:
        if failure == "agent":
            assert _lines(_stream(server, user, "A"))[-1] == {
                "done": True, "crisis": False, "error": "agent_failed",
            }
        else:
            with pytest.raises(httpx.HTTPError):
                _stream(server, user, "A")
        _wait_for(_idle)
        b = _lines(_stream(server, user, "B"))
        assert b == [
            RETRIEVING, GENERATING, CHECKING,
            {"delta": "Answer B."}, {"done": True, "crisis": False},
        ]
        assert coach.resumed["B"] == (None if failure == "agent" else "sid-A")
        assert coach.inbox == ["B"]
        _wait_for(_idle)
    finally:
        svc._sessions.reset(user)


@pytest.mark.parametrize("first", ["turn", "stream"])
def test_turn_endpoint_is_serialized_too(server, monkeypatch, first):
    """/turn takes the same lock as /turn/stream: B (/turn) arriving while A
    (``first``) generates waits for it and resumes A's session."""
    user = f"plain-{first}"
    coach = Coach(monkeypatch, slow_gen={"A": 0.6}, slow_memory=0.1)

    def run_a():
        if first == "turn":
            httpx.post(f"{server}/turn", timeout=10,
                       json={"user_id": user, "text": "A", "channel": "live"})
        else:
            _stream(server, user, "A")

    try:
        a = threading.Thread(target=run_a)
        a.start()
        _wait_for(lambda: ("agent start", "A") in coach.events)
        r = httpx.post(f"{server}/turn", timeout=10,
                       json={"user_id": user, "text": "B", "channel": "live"})
        a.join(timeout=10)
        _wait_for(_idle)
        assert r.json() == {"reply": "Answer B.", "crisis": False}
        assert coach.resumed["B"] == "sid-A"
        assert svc._sessions.get(user) == "sid-B"
        assert coach.inbox == ["A", "B"] and coach.memory == ["A", "B"]
        assert coach.peak[user] == 1
        assert coach.events.index(("agent start", "B")) > coach.events.index(("inbox", "A"))
    finally:
        svc._sessions.reset(user)

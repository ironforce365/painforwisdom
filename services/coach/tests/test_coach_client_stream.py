"""CoachClient.stream_turn: opens a streaming POST to /turn/stream, parses
NDJSON, and yields each delta string in order until the done line.

The pre-existing blocking turn() method is exercised by test_coach_client.py and
must stay untouched.
"""
from __future__ import annotations
import json
from datetime import datetime, timezone

import httpx
import respx

from telegram_bot.coach_client import CoachClient

BASE = "http://coach-agent:8800"


def _ndjson(*objs) -> bytes:
    return ("".join(json.dumps(o) + "\n" for o in objs)).encode("utf-8")


@respx.mock
def test_stream_turn_yields_deltas_in_order():
    body = _ndjson(
        {"delta": "Run "},
        {"delta": "in the "},
        {"delta": "rain."},
        {"done": True, "crisis": False},
    )
    respx.post(f"{BASE}/turn/stream").mock(
        return_value=httpx.Response(200, content=body)
    )

    cc = CoachClient(BASE)
    deltas = list(cc.stream_turn("1", "hi"))

    assert deltas == ["Run ", "in the ", "rain."]


@respx.mock
def test_stream_turn_stops_at_done():
    # Anything after the done line must not be yielded.
    body = _ndjson(
        {"delta": "hello"},
        {"done": True, "crisis": False},
        {"delta": "should-not-appear"},
    )
    respx.post(f"{BASE}/turn/stream").mock(
        return_value=httpx.Response(200, content=body)
    )

    cc = CoachClient(BASE)
    deltas = list(cc.stream_turn("1", "hi"))

    assert deltas == ["hello"]


@respx.mock
def test_stream_turn_sends_user_id_and_text():
    captured = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(200, content=_ndjson({"done": True, "crisis": False}))

    respx.post(f"{BASE}/turn/stream").mock(side_effect=_handler)

    cc = CoachClient(BASE)
    list(cc.stream_turn("42", "ping", "es"))

    assert captured == {"user_id": "42", "text": "ping", "language_code": "es"}


@respx.mock
def test_both_calls_send_the_send_time_with_its_zone_and_leave_it_out_when_there_is_none():
    bodies = []

    def _handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, content=_ndjson({"done": True, "crisis": False}))

    respx.post(f"{BASE}/turn/stream").mock(side_effect=_handler)
    respx.post(f"{BASE}/turn").mock(side_effect=_handler)
    cc = CoachClient(BASE)
    sent = datetime(2027, 1, 6, 22, tzinfo=timezone.utc)

    list(cc.stream_turn("42", "ping", sent_at=sent))
    cc.turn("42", "ping", sent_at=sent)
    list(cc.stream_turn("42", "ping"))
    cc.turn("42", "ping")

    assert [b.get("sent_at") for b in bodies[:2]] == ["2027-01-06T22:00:00+00:00"] * 2
    assert bodies[2] == {"user_id": "42", "text": "ping", "language_code": None}
    assert bodies[3] == {"user_id": "42", "text": "ping", "language_code": None, "channel": "live"}


@respx.mock
def test_stream_turn_ignores_stage_lines():
    """/turn/stream progress lines ({"stage": ...}, also repeated as keep-alive)
    are not rationale and not answer: the reader skips them."""
    body = _ndjson(
        {"stage": "retrieving"},
        {"stage": "generating"},
        {"thinking": "Weighing it."},
        {"stage": "generating"},
        {"stage": "checking"},
        {"stage": "checking"},
        {"delta": "The answer."},
        {"done": True, "crisis": False},
    )
    respx.post(f"{BASE}/turn/stream").mock(
        return_value=httpx.Response(200, content=body)
    )

    items = list(CoachClient(BASE).stream_turn("1", "hi"))

    assert items == [("thinking", "Weighing it."), "The answer."]


def test_stream_turn_against_the_real_endpoint_skips_stages(monkeypatch, tmp_path):
    """The bot's reader against the real /turn/stream (agent faked, gate on,
    keep-alives forced): it yields the same items as before the stage lines."""
    import asyncio

    from fastapi.testclient import TestClient

    import agent.service as svc

    monkeypatch.setenv("COACH_INBOX_ROOT", str(tmp_path))
    monkeypatch.setenv("COACH_DEBUG", "false")
    monkeypatch.setenv("COACH_GROUNDING_GATE", "1")
    monkeypatch.setenv("COACH_API_ALLOW_OPEN", "1")
    monkeypatch.delenv("COACH_API_TOKEN", raising=False)
    monkeypatch.setattr(svc, "STAGE_KEEPALIVE_S", 0.05)
    monkeypatch.setattr(svc, "write_user_memory", lambda *a, **k: None)
    monkeypatch.setattr(svc, "detect_validation_signals", lambda *a, **k: [])
    monkeypatch.setattr(svc, "write_inbox_entry", lambda **k: None)

    async def fake_stream(user_id, text):
        yield ("stage", "generating")
        yield ("thinking", "Weighing it.")
        yield "Draft."

    async def slow_gate(reply, **kw):
        await asyncio.sleep(0.2)
        return "Gated."

    monkeypatch.setattr(svc, "_stream_agent", fake_stream)
    monkeypatch.setattr(svc, "_gate_and_guard", slow_gate)

    cc = CoachClient(BASE, token="")
    cc._client = TestClient(svc.app, base_url=BASE)

    assert list(cc.stream_turn("1", "hi")) == [("thinking", "Weighing it."), "Gated."]


def _keepalive_only_client(turn_limit_s: float, interval_s: float = 0.02) -> CoachClient:
    """A real CoachClient whose /turn/stream never ends: it only sends
    {"stage": "checking"} keep-alives, each well inside the read timeout."""
    import time

    def _body():
        yield b'{"stage": "retrieving"}\n'
        while True:
            time.sleep(interval_s)
            yield b'{"stage": "checking"}\n'

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_body())

    cc = CoachClient(BASE, token="", turn_limit_s=turn_limit_s)
    cc._client = httpx.Client(base_url=BASE, transport=httpx.MockTransport(_handler))
    return cc


def test_turn_limit_fires_on_a_keepalive_only_stream(monkeypatch):
    """Keep-alives reset the per-read timeout, never the whole-turn limit: past
    turn_limit_s the reader raises a ReadTimeout (TurnTimeout), recorded as a
    timeout, and the user sees the same reply as on a read timeout."""
    import time

    import pytest

    from telegram_bot import metrics
    from telegram_bot.coach_client import TIMEOUT_REPLY, TurnTimeout, coach_error_reply

    monkeypatch.setattr(metrics.recorder, "_latencies", [])
    monkeypatch.setattr(metrics.recorder, "_outcomes", {"ok": 0, "timeout": 0, "down": 0})

    cc = _keepalive_only_client(turn_limit_s=0.2)
    items = []
    t0 = time.monotonic()
    with pytest.raises(httpx.ReadTimeout) as ei:
        for item in cc.stream_turn("1", "hi"):
            items.append(item)
    elapsed = time.monotonic() - t0

    assert isinstance(ei.value, TurnTimeout)
    assert coach_error_reply(ei.value) == TIMEOUT_REPLY
    assert items == []  # stage lines are never yielded as text
    assert 0.2 <= elapsed < 2.0
    assert metrics.recorder._outcomes == {"ok": 0, "timeout": 1, "down": 0}


def test_default_turn_limit_is_240s():
    from telegram_bot.coach_client import TURN_LIMIT_S

    assert TURN_LIMIT_S == 240.0
    assert CoachClient(BASE).turn_limit_s == 240.0


@respx.mock
def test_stream_under_the_turn_limit_is_unchanged():
    body = _ndjson(
        {"stage": "retrieving"},
        {"stage": "generating"},
        {"thinking": "Weighing it."},
        {"stage": "checking"},
        {"delta": "The answer."},
        {"done": True, "crisis": False},
    )
    respx.post(f"{BASE}/turn/stream").mock(
        return_value=httpx.Response(200, content=body)
    )

    items = list(CoachClient(BASE, turn_limit_s=5.0).stream_turn("1", "hi"))

    assert items == [("thinking", "Weighing it."), "The answer."]


class _StallingStream(httpx.SyncByteStream):
    """A response body that sends one keep-alive, then stalls: no next line ever
    comes. Its read blocks until close() is called (or a 10 s safety cap), the
    way a socket read wakes when its connection is shut down."""

    def __init__(self):
        import threading

        self._closed = threading.Event()
        self.closed_at: float | None = None

    def __iter__(self):
        yield b'{"stage": "retrieving"}\n'
        self._closed.wait(10.0)  # stalled until closed
        # A closed connection ends the body (EOF); no further line arrives.

    def close(self):
        import time

        if self.closed_at is None:
            self.closed_at = time.monotonic()
        self._closed.set()


def _stalling_client(turn_limit_s: float):
    stream = _StallingStream()
    cc = CoachClient(BASE, token="", turn_limit_s=turn_limit_s)
    cc._client = httpx.Client(
        base_url=BASE,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, stream=stream)),
    )
    return cc, stream


def _reset_metrics(monkeypatch):
    from telegram_bot import metrics

    monkeypatch.setattr(metrics.recorder, "_latencies", [])
    monkeypatch.setattr(metrics.recorder, "_outcomes", {"ok": 0, "timeout": 0, "down": 0})
    return metrics.recorder


def test_turn_limit_closes_a_stalled_stream_and_records_a_timeout(monkeypatch):
    """The coach sends one line, then nothing. At turn_limit_s the reader closes
    the stream itself, so the reading thread returns right after the limit (not
    at a next line, which never comes), with TurnTimeout, and the turn is
    recorded once as a timeout."""
    import threading
    import time

    from telegram_bot.coach_client import TurnTimeout

    recorder = _reset_metrics(monkeypatch)
    cc, stream = _stalling_client(turn_limit_s=0.2)
    result = {}

    def _read():
        try:
            result["items"] = list(cc.stream_turn("1", "hi"))
        except BaseException as exc:  # noqa: BLE001 - the test inspects it
            result["exc"] = exc
        result["returned_at"] = time.monotonic()

    t0 = time.monotonic()
    reader = threading.Thread(target=_read, daemon=True)
    reader.start()
    reader.join(timeout=5.0)

    assert not reader.is_alive(), "reader still blocked on the stalled stream"
    assert isinstance(result.get("exc"), TurnTimeout)
    assert 0.2 <= result["returned_at"] - t0 < 1.0  # the stall would last 10 s
    assert stream.closed_at is not None and stream.closed_at - t0 >= 0.2
    assert recorder._outcomes == {"ok": 0, "timeout": 1, "down": 0}
    assert len(recorder._latencies) == 1 and recorder._latencies[0] >= 0.2


def test_a_turn_abandoned_past_the_limit_is_recorded_once_as_timeout(monkeypatch):
    """A caller that stops reading after the limit (bot.py at its own deadline)
    throws TurnTimeout into, or closes, a generator suspended on a chunk: the
    turn is still recorded, once, as a timeout."""
    import time

    import pytest

    from telegram_bot.coach_client import TurnTimeout

    def _body():
        yield b'{"delta": "partial"}\n'
        time.sleep(0.3)
        yield b'{"done": true}\n'

    for end in ("throw", "close"):
        recorder = _reset_metrics(monkeypatch)
        cc = CoachClient(BASE, token="", turn_limit_s=0.1)
        cc._client = httpx.Client(
            base_url=BASE,
            transport=httpx.MockTransport(lambda req: httpx.Response(200, content=_body())),
        )
        it = cc.stream_turn("1", "hi")
        assert next(it) == "partial"
        time.sleep(0.15)  # past the limit, generator suspended at its yield
        if end == "throw":
            with pytest.raises(TurnTimeout):
                it.throw(TurnTimeout(0.1))
        else:
            it.close()
        assert recorder._outcomes == {"ok": 0, "timeout": 1, "down": 0}, end
        assert len(recorder._latencies) == 1, end


def test_a_turn_stopped_early_before_the_limit_is_not_recorded(monkeypatch):
    """Unchanged: a caller that stops reading before the limit records nothing."""
    recorder = _reset_metrics(monkeypatch)
    body = _ndjson({"delta": "a"}, {"delta": "b"}, {"done": True})
    cc = CoachClient(BASE, token="", turn_limit_s=5.0)
    cc._client = httpx.Client(
        base_url=BASE,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=body)),
    )
    it = cc.stream_turn("1", "hi")
    assert next(it) == "a"
    it.close()
    assert recorder._outcomes == {"ok": 0, "timeout": 0, "down": 0}


@respx.mock
def test_a_completed_turn_is_recorded_once_as_ok(monkeypatch):
    recorder = _reset_metrics(monkeypatch)
    respx.post(f"{BASE}/turn/stream").mock(
        return_value=httpx.Response(200, content=_ndjson({"delta": "x"}, {"done": True}))
    )
    assert list(CoachClient(BASE, turn_limit_s=5.0).stream_turn("1", "hi")) == ["x"]
    assert recorder._outcomes == {"ok": 1, "timeout": 0, "down": 0}

"""CoachClient.stream_turn: opens a streaming POST to /turn/stream, parses
NDJSON, and yields each delta string in order until the done line.

The pre-existing blocking turn() method is exercised by test_coach_client.py and
must stay untouched.
"""
from __future__ import annotations
import json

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

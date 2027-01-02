"""on_message streams the coaching turn: sends a placeholder message, then
edits it progressively as deltas arrive, ending with the full text.

Edits are throttled to respect Telegram rate limits, but the FINAL edit always
carries the complete concatenated reply.
"""
from __future__ import annotations
import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import telegram_bot.bot as bot


def _extract_on_message(app) -> "callable":
    """Pull the on_message callback out of the built Application's handlers."""
    from telegram.ext import MessageHandler

    for group in app.handlers.values():
        for h in group:
            if isinstance(h, MessageHandler):
                return h.callback
    raise AssertionError("on_message handler not found")


@pytest.fixture
def built(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_COACH_BOT_TOKEN", "123:abc")
    access = tmp_path / "access.json"
    access.write_text(
        json.dumps({"version": 1, "policy": "allowlist", "allowed_user_ids": [99]})
    )
    monkeypatch.setenv("COACH_ACCESS_JSON", str(access))
    welcomed = tmp_path / "welcomed.json"
    # Pre-mark user 99 as already welcomed so the first-contact welcome message
    # doesn't add an extra reply_text these streaming tests don't expect.
    welcomed.write_text(json.dumps({"version": 1, "welcomed_user_ids": [99]}))
    monkeypatch.setenv("COACH_WELCOME_JSON", str(welcomed))
    monkeypatch.setenv("COACH_QUOTA_JSON", str(tmp_path / "quota.json"))
    monkeypatch.setenv("COACH_CONVO_LOG_DIR", str(tmp_path / "conversations"))
    monkeypatch.setenv("COACH_OUTREACH_JSON", str(tmp_path / "outreach.json"))

    # Replace CoachClient with a stub whose stream_turn we can drive per-test.
    stub_coach = MagicMock()
    monkeypatch.setattr(bot, "CoachClient", lambda *a, **k: stub_coach)

    app = bot._build_app()
    on_message = _extract_on_message(app)
    return SimpleNamespace(on_message=on_message, coach=stub_coach)


def _make_update(text="hello", user_id=99):
    placeholder = SimpleNamespace(message_id=555, chat_id=user_id)
    msg = MagicMock()
    msg.text = text
    msg.voice = None
    msg.message_id = 1
    msg.chat_id = user_id
    msg.reply_text = AsyncMock(return_value=placeholder)
    user = SimpleNamespace(id=user_id, username="u", full_name="U")
    update = SimpleNamespace(effective_user=user, effective_message=msg)
    return update, msg, placeholder


def _make_ctx():
    ctx = SimpleNamespace()
    ctx.bot = SimpleNamespace(
        edit_message_text=AsyncMock(),
        send_message=AsyncMock(),
        send_chat_action=AsyncMock(),
    )
    return ctx


@pytest.mark.asyncio
async def test_streams_placeholder_then_progressive_edits(built):
    built.coach.stream_turn.return_value = iter(
        ["Run ", "in the ", "rain. ", "Lean ", "into it."]
    )
    update, msg, placeholder = _make_update()
    ctx = _make_ctx()

    await built.on_message(update, ctx)

    # A placeholder message was sent first.
    assert msg.reply_text.await_count == 1

    # Progressive edits happened against the placeholder message.
    assert ctx.bot.edit_message_text.await_count >= 1

    # The final edit carries the full concatenated reply.
    final_call = ctx.bot.edit_message_text.await_args_list[-1]
    final_text = final_call.kwargs.get("text") or final_call.args[0]
    assert final_text == "Run in the rain. Lean into it."


@pytest.mark.asyncio
async def test_story_renders_rationale_then_labeled_answer(built):
    """R7 story UX: thinking chunks stream into a live rationale bubble, then the
    answer arrives as a SEPARATE labeled message."""
    built.coach.stream_turn.return_value = iter(
        [("thinking", "Hmm, "), ("thinking", "let me think. "), "The real answer."]
    )
    update, msg, placeholder = _make_update()
    ctx = _make_ctx()

    await built.on_message(update, ctx)

    # Two messages: the placeholder (rationale bubble) + a new answer message.
    assert msg.reply_text.await_count == 2
    edits = [c.kwargs.get("text") or (c.args[0] if c.args else "") for c in ctx.bot.edit_message_text.await_args_list]
    # Rationale was shown live (under its thinking-out-loud header)...
    assert any("Hmm, let me think." in e for e in edits)
    # ...and the answer landed under the localized "Here's my answer:" label.
    assert any("Here's my answer:" in e and "The real answer." in e for e in edits)


@pytest.mark.asyncio
async def test_answer_only_stream_uses_single_bubble(built):
    """No rationale (legacy/gate-off) → the placeholder itself becomes the answer
    bubble with no label, exactly as before."""
    built.coach.stream_turn.return_value = iter(["Run ", "in the rain."])
    update, msg, placeholder = _make_update()
    ctx = _make_ctx()

    await built.on_message(update, ctx)

    assert msg.reply_text.await_count == 1  # only the placeholder
    final_call = ctx.bot.edit_message_text.await_args_list[-1]
    final_text = final_call.kwargs.get("text") or final_call.args[0]
    assert final_text == "Run in the rain."  # no "Here's my answer:" label


@pytest.mark.asyncio
async def test_stream_failure_falls_back_to_error_reply(built, monkeypatch):
    import httpx

    def _boom(*a, **k):
        raise httpx.ConnectError("refused")

    built.coach.stream_turn.side_effect = _boom
    update, msg, placeholder = _make_update()
    ctx = _make_ctx()

    await built.on_message(update, ctx)

    # The user is told the coach is down (DOWN_REPLY for a connect failure).
    from telegram_bot.coach_client import DOWN_REPLY

    # Fallback text shows up either as a fresh reply or as an edit of the placeholder.
    shown = []
    for c in msg.reply_text.await_args_list:
        shown.append((c.kwargs.get("text") or (c.args[0] if c.args else "")))
    for c in ctx.bot.edit_message_text.await_args_list:
        shown.append((c.kwargs.get("text") or (c.args[0] if c.args else "")))
    assert DOWN_REPLY in shown


# --- Whole-turn wall-clock limit (keep-alives must not extend a turn) ---------

_BASE = "http://coach-agent:8800"


def _shown(msg, ctx) -> list[str]:
    out = []
    for c in msg.reply_text.await_args_list:
        out.append(c.kwargs.get("text") or (c.args[0] if c.args else ""))
    for c in ctx.bot.edit_message_text.await_args_list:
        out.append(c.kwargs.get("text") or (c.args[0] if c.args else ""))
    return out


def _coach_lines(tmp_path, user_id=99) -> list[dict]:
    path = tmp_path / "conversations" / f"{user_id}.jsonl"
    if not path.exists():
        return []
    rows = [json.loads(l) for l in path.read_text().splitlines() if l.strip()]
    return [r for r in rows if r["role"] == "coach"]


def _real_client(handler, turn_limit_s: float):
    """A real CoachClient (NDJSON parsing included) over a fake transport."""
    import httpx

    from telegram_bot.coach_client import CoachClient

    cc = CoachClient(_BASE, token="", turn_limit_s=turn_limit_s)
    cc._client = httpx.Client(base_url=_BASE, transport=httpx.MockTransport(handler))
    return cc


@pytest.mark.asyncio
async def test_turn_limit_fires_on_a_keepalive_only_stream(built, monkeypatch, tmp_path):
    """The coach only ever sends keep-alives. Each one resets the per-read
    timeout, but the bot's wall-clock limit still ends the turn on time with the
    read-timeout reply, the typing indicator stopped and nothing stored."""
    import time as _time

    import httpx

    from telegram_bot.coach_client import TIMEOUT_REPLY

    def _body():
        yield b'{"stage": "retrieving"}\n'
        while True:
            _time.sleep(0.02)
            yield b'{"stage": "checking"}\n'

    # The client's own per-line limit is set well past the bot's, so it is the
    # caller's deadline (independent of lines) that fires here.
    cc = _real_client(lambda req: httpx.Response(200, content=_body()), turn_limit_s=1.0)
    built.coach.stream_turn = cc.stream_turn
    monkeypatch.setattr(bot, "_TURN_LIMIT_S", 0.2)
    update, msg, placeholder = _make_update()
    ctx = _make_ctx()
    replied_at: list[float] = []
    ctx.bot.edit_message_text.side_effect = lambda **kw: replied_at.append(_time.monotonic())

    t0 = _time.monotonic()
    await built.on_message(update, ctx)
    elapsed = _time.monotonic() - t0

    # The user gets the reply at the bot's deadline; the handler then waits for
    # the stream to end at the client's own limit (it closes the stream there).
    assert 0.2 <= replied_at[-1] - t0 < 0.9
    assert 1.0 <= elapsed < 2.0
    # Same as a read timeout: the placeholder is edited to the timeout reply.
    last = ctx.bot.edit_message_text.await_args_list[-1]
    assert last.kwargs["message_id"] == placeholder.message_id
    assert last.kwargs["text"] == TIMEOUT_REPLY
    # Stage lines never show up as text, and nothing is stored as the answer.
    assert not any("stage" in s or "checking" in s for s in _shown(msg, ctx))
    assert _coach_lines(tmp_path) == []
    # The typing indicator stopped with the turn.
    typing_calls = ctx.bot.send_chat_action.await_count
    await asyncio.sleep(0.1)
    assert ctx.bot.send_chat_action.await_count == typing_calls


@pytest.mark.asyncio
async def test_turn_limit_ignores_ongoing_chunks(built, monkeypatch, tmp_path):
    """Lines that do reach the bot (here rationale and answer chunks arriving
    steadily) do not extend the turn either; the partial answer is not stored."""
    import time as _time

    from telegram_bot.coach_client import TIMEOUT_REPLY

    def _chunks():
        for _ in range(100):  # ~3s if the limit did not fire
            _time.sleep(0.03)
            yield ("thinking", "still thinking ")
            yield "partial "

    built.coach.stream_turn.return_value = _chunks()
    monkeypatch.setattr(bot, "_TURN_LIMIT_S", 0.2)
    update, msg, placeholder = _make_update()
    ctx = _make_ctx()

    t0 = _time.monotonic()
    await built.on_message(update, ctx)

    assert _time.monotonic() - t0 < 1.0
    last = ctx.bot.edit_message_text.await_args_list[-1]
    assert last.kwargs["message_id"] == placeholder.message_id
    assert last.kwargs["text"] == TIMEOUT_REPLY
    assert _coach_lines(tmp_path) == []


@pytest.mark.asyncio
async def test_turn_limit_on_a_stalled_stream_frees_the_worker_and_records_it(
    built, monkeypatch, tmp_path
):
    """Production shape: bot and client share the limit. The coach sends one line
    then stalls (the next line would come only after 10 s). At the limit the
    client closes the stream, so the worker thread returns at once, the handler
    ends right after the limit, and the turn is recorded once as a timeout."""
    import threading
    import time as _time

    import httpx

    from telegram_bot import metrics
    from telegram_bot.coach_client import TIMEOUT_REPLY

    monkeypatch.setattr(metrics.recorder, "_latencies", [])
    monkeypatch.setattr(metrics.recorder, "_outcomes", {"ok": 0, "timeout": 0, "down": 0})

    class _Stalling(httpx.SyncByteStream):
        def __init__(self):
            self.closed = threading.Event()
            self.read_returned_at = None

        def __iter__(self):
            yield b'{"stage": "retrieving"}\n'
            self.closed.wait(10.0)
            self.read_returned_at = _time.monotonic()

        def close(self):
            self.closed.set()

    stream = _Stalling()
    cc = _real_client(lambda req: httpx.Response(200, stream=stream), turn_limit_s=0.2)
    built.coach.stream_turn = cc.stream_turn
    monkeypatch.setattr(bot, "_TURN_LIMIT_S", 0.2)
    update, msg, placeholder = _make_update()
    ctx = _make_ctx()

    t0 = _time.monotonic()
    await built.on_message(update, ctx)
    elapsed = _time.monotonic() - t0

    assert 0.2 <= elapsed < 1.0  # not 10 s: the stall ended with the close
    assert stream.closed.is_set()
    assert ctx.bot.edit_message_text.await_args_list[-1].kwargs["text"] == TIMEOUT_REPLY
    assert metrics.recorder._outcomes == {"ok": 0, "timeout": 1, "down": 0}
    assert len(metrics.recorder._latencies) == 1
    assert _coach_lines(tmp_path) == []
    # The worker thread's blocked read returned right after the limit.
    assert stream.read_returned_at is not None
    assert 0.2 <= stream.read_returned_at - t0 < 1.0


@pytest.mark.asyncio
async def test_stream_under_the_turn_limit_is_unchanged(built, tmp_path):
    """A normal turn (stage lines, keep-alives, rationale, answer, done) that
    finishes under the limit renders and stores exactly as before."""
    import httpx

    from telegram_bot.coach_client import TIMEOUT_REPLY

    body = "".join(
        json.dumps(o) + "\n"
        for o in (
            {"stage": "retrieving"},
            {"stage": "generating"},
            {"thinking": "Hmm, let me think. "},
            {"stage": "generating"},
            {"stage": "checking"},
            {"delta": "The real answer."},
            {"done": True, "crisis": False},
        )
    ).encode()
    cc = _real_client(lambda req: httpx.Response(200, content=body), turn_limit_s=240.0)
    built.coach.stream_turn = cc.stream_turn
    assert bot._TURN_LIMIT_S == 240.0
    update, msg, placeholder = _make_update()
    ctx = _make_ctx()

    await built.on_message(update, ctx)

    assert msg.reply_text.await_count == 2  # rationale bubble + answer message
    shown = _shown(msg, ctx)
    assert any("Hmm, let me think." in s for s in shown)
    assert any("Here's my answer:" in s and "The real answer." in s for s in shown)
    assert TIMEOUT_REPLY not in shown
    assert not any("stage" in s or "checking" in s for s in shown)
    assert [r["text"] for r in _coach_lines(tmp_path)] == ["The real answer."]


SENT = datetime(2027, 1, 6, 22, tzinfo=timezone.utc)


@pytest.mark.parametrize("kind", ["text", "voice"])
@pytest.mark.parametrize("edited, passed", [(None, SENT), (SENT + timedelta(hours=9), None)], ids=["sent", "edited"])
async def test_the_coach_gets_the_time_telegram_gives_the_message(built, monkeypatch, kind, edited, passed):
    """Also hours later, after a downtime. An edited text has no one time."""
    built.coach.stream_turn.return_value = iter(["Good."])
    update, msg, _ = _make_update()
    msg.date, msg.edit_date = SENT, edited
    if kind == "voice":
        msg.text, msg.voice = None, MagicMock()
        msg.voice.get_file = AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock()))
        monkeypatch.setattr(bot, "transcribe_voice", lambda _path: "hello")

    await built.on_message(update, _make_ctx())

    call = built.coach.stream_turn.call_args
    assert call.args[1] == "hello" and call.kwargs["sent_at"] == passed


def test_a_real_telegram_message_gives_an_aware_time():
    from telegram import Message

    data = {"message_id": 1, "date": int(SENT.timestamp()), "chat": {"id": 99, "type": "private"}, "text": "hi"}
    assert bot._sent_at(Message.de_json(data, None)) == SENT
    assert bot._sent_at(Message.de_json(data, None)).tzinfo is not None
    assert bot._sent_at(Message.de_json({**data, "edit_date": data["date"] + 60}, None)) is None

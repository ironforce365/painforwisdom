"""One metrics record per Telegram turn, whatever ends it.

The bot owns the record of a streamed turn (stream_turn runs with
record_metrics=False): "ok" only when the whole turn completed, "timeout" at the
240 s limit, "down" for any other failure, including Telegram failures (the
placeholder send, an edit) before or after the stream itself finished. A done
line with an error field records the mapped outcome (budget_exceeded ->
timeout, any other error -> down) while the user still sees the canned reply.

Fakes only: a real CoachClient over httpx.MockTransport, Telegram calls are
AsyncMocks. No network, no model, no memory service.
"""
from __future__ import annotations

import asyncio
import gc
import json

import httpx
import pytest
from telegram.error import NetworkError

import telegram_bot.bot as bot
from telegram_bot import metrics
from telegram_bot.coach_client import DOWN_REPLY, CoachClient

from tests.test_telegram_stream import _make_ctx, _make_update, _shown, built  # noqa: F401

_BASE = "http://coach-agent:8800"


@pytest.fixture
def recorder(monkeypatch):
    monkeypatch.setattr(metrics.recorder, "_latencies", [])
    monkeypatch.setattr(metrics.recorder, "_outcomes", {"ok": 0, "timeout": 0, "down": 0})
    return metrics.recorder


def _ndjson(*objs) -> bytes:
    return "".join(json.dumps(o) + "\n" for o in objs).encode()


def _client(handler) -> CoachClient:
    cc = CoachClient(_BASE, token="", turn_limit_s=240.0)
    cc._client = httpx.Client(base_url=_BASE, transport=httpx.MockTransport(handler))
    return cc


_FULL_TURN = _ndjson(
    {"stage": "retrieving"},
    {"stage": "generating"},
    {"delta": "Run "},
    {"delta": "in the rain."},
    {"done": True, "crisis": False},
)


def _records(recorder) -> tuple[dict, int]:
    gc.collect()  # an abandoned generator is closed here: it must not record
    return dict(recorder._outcomes), len(recorder._latencies)


@pytest.fixture
def fast_typing(monkeypatch):
    """Re-send the typing action every 10 ms (4 s in production), so a typing
    task left running shows up as more sends within _typing_stopped's window."""
    real = bot._keep_typing
    monkeypatch.setattr(bot, "_keep_typing", lambda b, chat_id: real(b, chat_id, interval=0.01))


async def _typing_stopped(ctx) -> bool:
    before = ctx.bot.send_chat_action.await_count
    await asyncio.sleep(0.1)  # ten intervals of fast_typing
    return ctx.bot.send_chat_action.await_count == before


@pytest.mark.asyncio
async def test_success_records_exactly_one_ok(built, recorder):  # noqa: F811
    built.coach.stream_turn = _client(lambda req: httpx.Response(200, content=_FULL_TURN)).stream_turn
    update, msg, _ = _make_update()
    ctx = _make_ctx()

    await built.on_message(update, ctx)

    assert ctx.bot.edit_message_text.await_args_list[-1].kwargs["text"] == "Run in the rain."
    assert _records(recorder) == ({"ok": 1, "timeout": 0, "down": 0}, 1)


@pytest.mark.asyncio
async def test_success_with_a_fake_iterator_records_exactly_one_ok(built, recorder):  # noqa: F811
    built.coach.stream_turn.return_value = iter(["Run ", "in the rain."])
    update, msg, _ = _make_update()
    ctx = _make_ctx()

    await built.on_message(update, ctx)

    assert _records(recorder) == ({"ok": 1, "timeout": 0, "down": 0}, 1)
    # The bot owns the record: the client is told not to write its own.
    assert built.coach.stream_turn.call_args.kwargs == {
        "sent_at": None, "record_metrics": False, "report_error": True,
    }


@pytest.mark.asyncio
async def test_placeholder_edit_raising_mid_turn_records_one_error(built, recorder, fast_typing):  # noqa: F811
    """The first edit of the placeholder raises while the stream is still open
    (generator suspended on a chunk). The turn ends with the down reply and is
    recorded once as an error, not zero times and not as ok."""
    built.coach.stream_turn = _client(lambda req: httpx.Response(200, content=_FULL_TURN)).stream_turn
    update, msg, _ = _make_update()
    ctx = _make_ctx()
    ctx.bot.edit_message_text.side_effect = NetworkError("edit failed")

    await built.on_message(update, ctx)

    # The error edit failed too, so the down reply came as a fresh message.
    assert msg.reply_text.await_args_list[-1].args[0] == DOWN_REPLY
    assert await _typing_stopped(ctx)
    assert _records(recorder) == ({"ok": 0, "timeout": 0, "down": 1}, 1)


@pytest.mark.asyncio
async def test_final_edit_raising_after_the_stream_ended_records_one_error(built, recorder):  # noqa: F811
    """The stream completed (the client would have said ok), then the final
    flush edit raises: one record, error, no ok."""
    built.coach.stream_turn = _client(lambda req: httpx.Response(200, content=_FULL_TURN)).stream_turn
    update, msg, _ = _make_update()
    ctx = _make_ctx()
    calls = {"n": 0}

    async def _edit(**kw):
        calls["n"] += 1
        if kw["text"] == "Run in the rain.":
            raise NetworkError("final edit failed")

    ctx.bot.edit_message_text.side_effect = _edit

    await built.on_message(update, ctx)

    assert DOWN_REPLY in _shown(msg, ctx)
    assert _records(recorder) == ({"ok": 0, "timeout": 0, "down": 1}, 1)


@pytest.mark.asyncio
async def test_placeholder_send_raising_records_one_error(built, recorder, fast_typing):  # noqa: F811
    """Sending the placeholder fails: the coach is never called, the failure
    propagates as before, the typing indicator stops, one error record."""
    built.coach.stream_turn.return_value = iter(["never read"])
    update, msg, _ = _make_update()
    msg.reply_text.side_effect = NetworkError("send failed")
    ctx = _make_ctx()

    with pytest.raises(NetworkError):
        await built.on_message(update, ctx)

    assert not built.coach.stream_turn.called
    assert await _typing_stopped(ctx)
    assert _records(recorder) == ({"ok": 0, "timeout": 0, "down": 1}, 1)


@pytest.mark.asyncio
async def test_coach_unreachable_records_one_error(built, recorder):  # noqa: F811
    def _refuse(req):
        raise httpx.ConnectError("refused")

    built.coach.stream_turn = _client(_refuse).stream_turn
    update, msg, placeholder = _make_update()
    ctx = _make_ctx()

    await built.on_message(update, ctx)

    last = ctx.bot.edit_message_text.await_args_list[-1].kwargs
    assert (last["message_id"], last["text"]) == (placeholder.message_id, DOWN_REPLY)
    assert _records(recorder) == ({"ok": 0, "timeout": 0, "down": 1}, 1)


@pytest.mark.asyncio
async def test_stream_parse_failure_records_one_error(built, recorder):  # noqa: F811
    body = _ndjson({"stage": "retrieving"}, {"delta": "Run "}) + b"{not json\n"
    built.coach.stream_turn = _client(lambda req: httpx.Response(200, content=body)).stream_turn
    update, msg, _ = _make_update()
    ctx = _make_ctx()

    await built.on_message(update, ctx)

    assert ctx.bot.edit_message_text.await_args_list[-1].kwargs["text"] == DOWN_REPLY
    assert _records(recorder) == ({"ok": 0, "timeout": 0, "down": 1}, 1)


@pytest.mark.asyncio
async def test_http_error_status_records_one_error(built, recorder):  # noqa: F811
    built.coach.stream_turn = _client(lambda req: httpx.Response(500)).stream_turn
    update, msg, _ = _make_update()
    ctx = _make_ctx()

    await built.on_message(update, ctx)

    assert ctx.bot.edit_message_text.await_args_list[-1].kwargs["text"] == DOWN_REPLY
    assert _records(recorder) == ({"ok": 0, "timeout": 0, "down": 1}, 1)


@pytest.mark.asyncio
async def test_conversation_log_raising_records_one_error(built, recorder, monkeypatch):  # noqa: F811
    from telegram_bot.conversation_log import ConversationLog

    real_append = ConversationLog.append

    def _append(self, user_id, role, text, **kw):
        if role == "coach":
            raise OSError("disk full")
        return real_append(self, user_id, role, text, **kw)

    monkeypatch.setattr(ConversationLog, "append", _append)
    built.coach.stream_turn = _client(lambda req: httpx.Response(200, content=_FULL_TURN)).stream_turn
    update, msg, _ = _make_update()
    ctx = _make_ctx()

    await built.on_message(update, ctx)

    assert _records(recorder) == ({"ok": 0, "timeout": 0, "down": 1}, 1)


@pytest.mark.asyncio
async def test_turn_limit_still_records_exactly_one_timeout(built, recorder, monkeypatch):  # noqa: F811
    """The 240 s limit path is unchanged: one record, timeout (limit shortened)."""
    import time as _time

    def _chunks():
        for _ in range(100):
            _time.sleep(0.03)
            yield "partial "

    built.coach.stream_turn.return_value = _chunks()
    monkeypatch.setattr(bot, "_TURN_LIMIT_S", 0.2)
    update, msg, _ = _make_update()
    ctx = _make_ctx()

    await built.on_message(update, ctx)

    assert _records(recorder) == ({"ok": 0, "timeout": 1, "down": 0}, 1)


def test_stream_turn_without_record_metrics_records_nothing(recorder):
    ok = _client(lambda req: httpx.Response(200, content=_FULL_TURN))
    assert list(ok.stream_turn("1", "hi", record_metrics=False)) == ["Run ", "in the rain."]

    def _refuse(req):
        raise httpx.ConnectError("refused")

    with pytest.raises(httpx.ConnectError):
        list(_client(_refuse).stream_turn("1", "hi", record_metrics=False))

    assert _records(recorder) == ({"ok": 0, "timeout": 0, "down": 0}, 0)


# --- A done line with an error field (README "Turn protocol") --------------------
# The coach caught a failure and streamed its canned reply as the answer. The user
# sees that reply as before; the turn is not recorded ok.

_CANNED = "Connection trouble on my side. Try again in a minute."


def _failed_turn(error) -> bytes:
    done = {"done": True, "crisis": False}
    if error is not None:
        done["error"] = error
    return _ndjson({"stage": "retrieving"}, {"stage": "generating"}, {"delta": _CANNED}, done)


_DONE_ERROR_CASES = [
    ("budget_exceeded", {"ok": 0, "timeout": 1, "down": 0}),
    ("api_unreachable", {"ok": 0, "timeout": 0, "down": 1}),
    ("agent_failed", {"ok": 0, "timeout": 0, "down": 1}),
    ("some_future_cause", {"ok": 0, "timeout": 0, "down": 1}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("error,expected", _DONE_ERROR_CASES)
async def test_done_error_records_the_mapped_outcome_and_keeps_the_reply(
    built, recorder, error, expected,  # noqa: F811
):
    built.coach.stream_turn = _client(
        lambda req: httpx.Response(200, content=_failed_turn(error))
    ).stream_turn
    update, msg, placeholder = _make_update()
    ctx = _make_ctx()

    await built.on_message(update, ctx)

    # Same reply as today: the canned text, in the placeholder, nothing else.
    last = ctx.bot.edit_message_text.await_args_list[-1].kwargs
    assert (last["message_id"], last["text"]) == (placeholder.message_id, _CANNED)
    assert _shown(msg, ctx)[-1] == _CANNED
    assert _records(recorder) == (expected, 1)


@pytest.mark.asyncio
async def test_done_error_from_a_fake_iterator_records_the_mapped_outcome(built, recorder):  # noqa: F811
    """The ("error", cause) item is never shown to the user."""
    built.coach.stream_turn.return_value = iter([_CANNED, ("error", "agent_failed")])
    update, msg, placeholder = _make_update()
    ctx = _make_ctx()

    await built.on_message(update, ctx)

    texts = [c.kwargs["text"] for c in ctx.bot.edit_message_text.await_args_list]
    assert texts == [_CANNED]
    assert _records(recorder) == ({"ok": 0, "timeout": 0, "down": 1}, 1)


@pytest.mark.parametrize(
    "error,outcome",
    [(None, "ok"), ("", "ok"), ("budget_exceeded", "timeout"), ("api_unreachable", "down"),
     ("agent_failed", "down"), ("some_future_cause", "down")],
)
def test_done_error_outcome_mapping(error, outcome):
    from telegram_bot.coach_client import done_error_outcome

    assert done_error_outcome(error) == outcome


@pytest.mark.parametrize("error,expected", _DONE_ERROR_CASES)
def test_stream_turn_own_record_uses_the_mapped_outcome(recorder, error, expected):
    """stream_turn recording itself (record_metrics=True): same mapping; the
    yielded items are unchanged unless report_error is asked for."""
    cc = _client(lambda req: httpx.Response(200, content=_failed_turn(error)))

    assert list(cc.stream_turn("1", "hi")) == [_CANNED]
    assert _records(recorder) == (expected, 1)


@pytest.mark.parametrize("error", [e for e, _ in _DONE_ERROR_CASES])
def test_stream_turn_report_error_yields_the_cause_last(recorder, error):
    cc = _client(lambda req: httpx.Response(200, content=_failed_turn(error)))

    items = list(cc.stream_turn("1", "hi", record_metrics=False, report_error=True))

    assert items == [_CANNED, ("error", error)]
    assert _records(recorder) == ({"ok": 0, "timeout": 0, "down": 0}, 0)


def test_stream_turn_report_error_without_error_yields_only_the_answer(recorder):
    cc = _client(lambda req: httpx.Response(200, content=_failed_turn(None)))

    assert list(cc.stream_turn("1", "hi", report_error=True)) == [_CANNED]
    assert _records(recorder) == ({"ok": 1, "timeout": 0, "down": 0}, 1)

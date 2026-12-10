"""The Telegram side of an outreach that yields to its user, against the coach
app in a real uvicorn server (task t-9d06ae15).

The bot's own /restart handler (`telegram_bot.bot._build_app`) and its outreach
scheduler (`scan_and_outreach`) run with the real `CoachClient`; the coach's
agent, gate, inbox and memory are the fakes of test_agent_turn_lock_scope.py.
No Telegram, model or memory service is called.
"""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("uvicorn")

import agent.service as svc
import telegram_bot.bot as bot
from telegram_bot.coach_client import CoachClient
from telegram_bot.outreach import OutreachConfig, OutreachStore
from tests.test_agent_turn_lock_scope import Coach, server  # noqa: F401 - fixture

pytestmark = pytest.mark.integration

NOON = datetime(2026, 6, 20, 12, 0, tzinfo=timezone.utc)
USER = 99


class _Allow:
    def allowed(self, uid):
        return True


class _Convo:
    def append(self, *a, **k):
        pass


def _restart_update():
    msg = MagicMock()
    msg.text = "/restart"
    msg.voice = None
    msg.message_id = 1
    msg.chat_id = USER
    msg.reply_text = AsyncMock()
    user = SimpleNamespace(id=USER, username="u", full_name="n", language_code="en")
    return SimpleNamespace(effective_user=user, effective_message=msg), msg


@pytest.fixture
def bot_app(monkeypatch, tmp_path, server):  # noqa: F811 - the imported fixture
    monkeypatch.setenv("TELEGRAM_COACH_BOT_TOKEN", "123:abc")
    access = tmp_path / "access.json"
    access.write_text(json.dumps(
        {"version": 1, "policy": "allowlist", "allowed_user_ids": [USER]}))
    monkeypatch.setenv("COACH_ACCESS_JSON", str(access))
    monkeypatch.setenv("COACH_WELCOME_JSON", str(tmp_path / "welcomed.json"))
    monkeypatch.setenv("COACH_QUOTA_JSON", str(tmp_path / "quota.json"))
    monkeypatch.setenv("COACH_CONVO_LOG_DIR", str(tmp_path / "conversations"))
    monkeypatch.setenv("COACH_AGENT_URL", server)
    monkeypatch.delenv("COACH_PROACTIVE_OUTREACH", raising=False)
    store = OutreachStore(tmp_path / "outreach.json")
    monkeypatch.setattr(bot, "OutreachStore", lambda *a, **k: store)  # shared with the scan
    app = bot._build_app()
    from telegram.ext import MessageHandler

    on_message = next(h.callback for group in app.handlers.values() for h in group
                      if isinstance(h, MessageHandler))
    return SimpleNamespace(on_message=on_message, store=store, base=server)


@pytest.mark.asyncio
async def test_restart_during_a_running_outreach_sends_no_nudge(bot_app, monkeypatch):
    """A quiet user is due; the scheduler asks the coach for a nudge (3 s of
    generation). The user sends /restart meanwhile. The welcome goes out and
    the nudge is never sent: the coach cancels the outreach (409) and the bot
    drops any outreach of a user it reset."""
    coach = Coach(monkeypatch, slow_gen={"OUT": 3.0})
    uid = str(USER)
    store = bot_app.store
    store.record_user_message(uid, NOON - timedelta(hours=40), language_code="en")
    store.set_due_at(uid, NOON - timedelta(hours=1))
    sent: list[tuple[str, str, float]] = []

    async def send(u, text):
        sent.append((u, text, time.monotonic()))

    try:
        scan = asyncio.create_task(bot.scan_and_outreach(
            store=store, allowlist=_Allow(), coach=CoachClient(bot_app.base),
            convo=_Convo(), send_message=send, now=NOON, config=OutreachConfig(),
            rng=lambda: 0.5, is_open_loop=lambda _t: False,
        ))
        deadline = time.monotonic() + 5
        while ("agent start", "OUT") not in coach.events:
            assert time.monotonic() < deadline, "the outreach did not start"
            await asyncio.sleep(0.01)
        update, msg = _restart_update()
        t0 = time.monotonic()
        await bot_app.on_message(update, SimpleNamespace(bot=MagicMock()))
        welcomed = time.monotonic() - t0
        n = await asyncio.wait_for(scan, timeout=10)
        ended = time.monotonic() - t0
        print(f"\n/restart during a running outreach: welcome after {welcomed:.2f}s, "
              f"scan ended {ended:.2f}s after /restart, nudges sent: {len(sent)}")
        assert msg.reply_text.await_count == 1  # the welcome
        assert n == 0 and sent == []
        assert uid not in store.all_users()
        assert svc._sessions.get(uid) is None
    finally:
        svc._sessions.reset(uid)

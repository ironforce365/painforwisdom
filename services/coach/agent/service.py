"""FastAPI service: POST /turn (user_id, text) → coach reply.

Wires together:
- crisis pre-filter
- claude-agent-sdk client with 3 MCP servers (vault_rag, user_memory, mem0)
- post-turn inbox hook
"""
from __future__ import annotations
import asyncio
import collections
import contextlib
import contextvars
import json
import logging
import os
import re
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import AsyncIterator, NamedTuple, Sequence, Tuple

from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    StreamEvent,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    create_sdk_mcp_server,
    tool,
)
from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, field_validator

from agent.auth import BearerAuthMiddleware, check_startup
from agent.failures import conn_trouble_reply, is_api_error_reply
from agent.hooks import write_inbox_entry
from agent.memory import delete_user_memory, read_user_memory, write_user_memory
from agent.prompts import compose_system_prompt
from agent.retrieval import (
    retrieve_doctrine_for_turn,
    retrieve_for_turn_rich,
    search_vault_warm,
    warm_start,
)
from agent.session_map import SessionMap
from crisis.filter import check_message
from shared.perf import perf_count, perf_step

# Per-turn slug -> retrieved chunk text, bound fresh by each endpoint and filled
# by `_compose_turn_prompt`, so the grounding judge can verify entailment against
# real source text (Stream 2 plumbing). ContextVar for the same reason as
# `_stream_sources`: per-task isolation; fakes that bypass composition simply
# leave it empty.
_turn_slug_text: contextvars.ContextVar[dict] = contextvars.ContextVar(
    "_turn_slug_text", default={}
)

# Doctrine + user-memory world (Stream 3): this turn's doctrine principles, as the
# (id, text) pairs the coach was shown (retrieval.doctrine_sources), and the text of its M1 (memory)
# grounding source, bound fresh per endpoint and filled by `_compose_turn_prompt`.
# ContextVar for per-task isolation, same as `_turn_slug_text`.
_turn_doctrine: contextvars.ContextVar[Sequence[Tuple[str, str]]] = contextvars.ContextVar(
    "_turn_doctrine", default=()
)
_turn_memory_text: contextvars.ContextVar[str] = contextvars.ContextVar(
    "_turn_memory_text", default=""
)


class _UserMessage(NamedTuple):
    """One message of the user as it is kept for the turns after it. Times are aware, UTC."""
    text: str
    received: datetime
    sent: datetime | None = None  # None: not known, and ``received`` can be hours later


def _now() -> datetime:
    return datetime.now(timezone.utc)


# Grounding gate (Stream 0) + validation loop (Stream 2), default OFF via
# COACH_GROUNDING_GATE. Import-guarded so a problem in the eval package can never
# break the coach's import or a live turn. With the flag OFF every hook here is a
# no-op and the coach behaves exactly as before.
try:
    from eval.grounding.integration import (
        detect_validation_signals,
        gate_enabled,
        maybe_gate,
    )
    from eval.grounding.judge import EARLIER_MESSAGES_MAX, cut_earlier_message
    from eval.grounding.types import (
        KIND_DOCTRINE,
        KIND_EARLIER_MESSAGE,
        KIND_MEMORY,
        KIND_USER_MESSAGE,
    )
    from eval.grounding.types import Source as _GroundingSource

    def _slugs_to_sources(
        slugs: list[str], user_text: str = "", earlier: Sequence[_UserMessage] = (),
        asked: _UserMessage | None = None,
    ) -> list["_GroundingSource"]:
        # Doctrine/memory world (Stream 3): one doctrine source per principle
        # (D + digits, tier 2), with the id the coach read in its <doctrine> block, and
        # a user-memory source (M1, tier 1), built from what was stashed this turn,
        # plus the message being answered (M0, tier 1; owner decision O1,
        # 2026-12-24). The gate then enforces: a FACT about the user needs M1 or
        # M0 — a doctrine source can never warrant biography.
        #
        # ``user_text`` is the user's own words, raw: the judge formatting cuts
        # and escapes them. It is a parameter so that only the user's turns pass
        # it: /outreach also runs through _compose_turn_prompt, with a directive
        # the service wrote, and must never turn that into a source.
        #
        # ``earlier``: the user's other messages in this session, oldest first
        # (`_take_message`; owner decision 2027-01-01). One source each, M11,
        # M12, ..., same role as M0: facts about the user only. The coach never sees
        # these ids. It cites M0 for anything the user said in the conversation, and
        # the judge counts every message of the user for a fact, cited or not.
        # ``asked`` holds the times of ``user_text``. A source says apart when its message
        # was sent and when it was received: only a send time says anything of a day. Every
        # age counts to now, as the reply goes to the judge, not to when ``user_text`` was
        # sent: after a downtime of the bot that can be hours ago.
        doctrine = _turn_doctrine.get()
        mt = _turn_memory_text.get()
        ut = user_text if gate_enabled() and user_text.strip() else ""
        before = earlier if gate_enabled() else ()
        if doctrine or mt or ut or before:
            out: list["_GroundingSource"] = [
                _GroundingSource(id=sid, tier=2, kind=KIND_DOCTRINE, text=text)
                for sid, text in doctrine
            ]
            if mt:
                out.append(_GroundingSource(id="M1", tier=1, kind=KIND_MEMORY, text=mt))
            out += [
                _GroundingSource(id=f"M{n}", tier=1, kind=KIND_EARLIER_MESSAGE,
                                 text=m.text, sent_at=m.sent, received_at=m.received)
                for n, m in enumerate(before, 11)
            ]
            if ut:
                times = {} if asked is None else {
                    "sent_at": asked.sent, "received_at": asked.received, "answered_at": _now()}
                out.append(_GroundingSource(id="M0", tier=1, kind=KIND_USER_MESSAGE,
                                            text=ut, **times))
            return out
        # Legacy (flag-off / nothing above captured): single S1 from vault
        # chunk text, or text-less per-slug sources for fakes / no retrieval.
        texts = _turn_slug_text.get()
        joined = "\n\n".join(texts[s] for s in slugs if s in texts)
        if joined:
            return [_GroundingSource(id="S1", tier=1, kind="vault_context", text=joined)]
        return [_GroundingSource(id=s, tier=1, kind="vault_entry", text="") for s in slugs]
except Exception:  # noqa: BLE001 - never let eval-package issues break the service

    def gate_enabled() -> bool:
        return False

    def maybe_gate(reply: str, **_kw) -> str:
        return reply

    def detect_validation_signals(user_text: str, **_kw) -> list:
        return []

    def _slugs_to_sources(
        slugs: list[str], user_text: str = "", earlier: Sequence[_UserMessage] = (),
        asked: _UserMessage | None = None,
    ) -> list:
        return []


# Coaching-topic + no-file guardrail (F4). Same import-guard + default-OFF
# contract as the grounding gate. Runs in parallel with maybe_gate so it adds no
# serial latency. A clean reply passes through untouched; a blocked reply is
# replaced by a localized coaching redirect.
try:
    from eval.topic_guard import guard_enabled, maybe_guard
except Exception:  # noqa: BLE001 - never let eval-package issues break the service

    def guard_enabled() -> bool:
        return False

    def maybe_guard(reply: str, **_kw) -> str:
        return reply


# Namespaced MCP tool name. The claude-agent-sdk MCP tool naming convention is
# `mcp__<server_key>__<tool>` where `<server_key>` is the key in the
# `mcp_servers` dict passed to ClaudeAgentOptions (NOT the FastMCP constructor
# name).
SEARCH_VAULT_TOOL = "mcp__vault_rag__search_vault"

@contextlib.asynccontextmanager
async def _lifespan(_app: "FastAPI"):
    """Build the retriever singletons (index + BM25 + cross-encoder) at boot so the
    ~12–15s cold build no longer lands on the first user after every deploy /
    watchdog restart (R4). Run in a worker thread so startup — and the shallow
    /health the watchdog polls — stays responsive while it builds; a first turn
    that beats the warm-up just blocks on the same lock instead of racing it.

    Auth first: without COACH_API_TOKEN (and no explicit COACH_API_ALLOW_OPEN=1)
    startup fails, so a missing token can never silently re-open the API."""
    check_startup()
    _detach(asyncio.to_thread(warm_start), "warm_start")
    yield


app = FastAPI(title="painforwisdom-coach", lifespan=_lifespan)
# Bearer token on every route except the liveness probes (agent/auth.py).
app.add_middleware(BearerAuthMiddleware)
_sessions = SessionMap()

# The user's own messages since their last reset, oldest first, each with its times, as
# grounding sources for facts about them (owner decisions 2027-01-01). In
# this process's memory only, like `_sessions`, and only with the gate on. The CLI's
# session file is no substitute: it holds the composed prompts and the coach's words.
# `_take_message` is the only one that adds. Bounded per user: each message is cut to what
# the judge can get of it, and one more than the judge can get is kept, so that its
# omission note stays true.
_user_messages: dict[str, collections.deque[_UserMessage]] = {}
_RESENT_WITHIN = timedelta(hours=6)
# What a send time may be. Ahead of this clock by up to _CLOCK_LEAD is the clock of
# Telegram: it counts as now. Telegram keeps an undelivered message for 24 hours; the same
# again is for one that then waits in the bot behind a backlog. Anything else is no send
# time, and the message is treated as one without.
_CLOCK_LEAD = timedelta(minutes=2)
_SENT_AT_MAX_AGE = timedelta(hours=48)


def _message(t: "Turn", received: datetime) -> _UserMessage:
    """The message of a turn with its times. A send time that cannot be is left out: it never
    fails the turn, and no day is ever read from it."""
    sent = t.sent_at
    if sent is not None and not received - _SENT_AT_MAX_AGE <= sent <= received + _CLOCK_LEAD:
        log.warning("turn of user %s: send time ignored, %.0fs before it was received",
                    t.user_id, (received - sent).total_seconds())
        sent = None
    return _UserMessage(t.text, received, sent and min(sent, received))


def _in_order(messages: Sequence[_UserMessage]) -> list[_UserMessage]:
    """Oldest first. By send time where it is known. An arrival says nothing next to a send
    time: with the bot busy or down, a message comes in long after the next one was sent. So
    a message without a send time stands by arrival: before all that came in after it."""
    def key(m: _UserMessage) -> tuple[datetime, datetime]:
        if m.sent:
            return m.sent, m.received
        return min([m.received, *(n.sent for n in messages if n.sent and n.received > m.received)]), m.received

    return sorted(messages, key=key)


def _apart(a: _UserMessage, b: _UserMessage) -> timedelta:
    """The time between two messages, both by send time or both by arrival."""
    return abs(a.sent - b.sent if a.sent and b.sent else a.received - b.received)


def _take_message(user_id: str, message: _UserMessage) -> tuple[_UserMessage, ...]:
    """Keep the message of a turn and return the user's other messages, oldest first.

    Called under the user's turn lock as the turn starts, so that the message stays
    whatever becomes of the turn: a correction sent in one that fails counts later. A
    reset takes the same lock, so it drops the message. A turn that gives up its wait for
    the lock calls it too, and then it may be kept before an older one whose turn still
    waits. So the order is that of `_in_order`, and what is returned can hold a message newer
    than this one: the judge is told.

    The same text again within _RESENT_WITHIN is the same message, sent again because the turn
    failed: it says nothing the first one did not. It is kept once, as the newer of the two,
    with its send time or without. Sent further apart, two copies are two messages, also when
    a backlog delivers them together."""
    if not gate_enabled() or not message.text.strip():
        return ()
    message = message._replace(text=cut_earlier_message(message.text))
    ordered = _in_order([*_user_messages.get(user_id, ()), message])
    same = [m for m in ordered if m.text == message.text and _apart(m, message) <= _RESENT_WITHIN]
    _user_messages[user_id] = collections.deque(
        (m for m in ordered if m not in same or m is same[-1]), maxlen=EARLIER_MESSAGES_MAX + 1)
    return tuple(m for m in ordered if m not in same)


def _store_session(user_id: str, sid: str) -> None:
    """``sid`` is the session the user's next turn resumes. A turn keeps the id it
    resumed, so another id is another session and only the message that came in last stays:
    the one it was made with, or one that came in after that. By arrival, not by send time:
    after a backlog the message it was made with can be older than one before it. Without an
    id before, all messages are of turns that failed since the last reset and stay. An
    outreach changes the id of the same conversation: its fork holds the user's earlier
    messages too."""
    before = _sessions.get(user_id)
    kept = _user_messages.get(user_id)
    if kept and before is not None and before != sid and not _outreach_fork.get():
        _user_messages[user_id] = collections.deque(
            [max(kept, key=lambda m: m.received)], maxlen=kept.maxlen)
    _sessions.set(user_id, sid)


def _drop_session(user_id: str) -> None:
    _sessions.reset(user_id)
    _user_messages.pop(user_id, None)


log = logging.getLogger("coach.service")


def _stream_budget_s() -> float:
    """Hard wall-clock budget for agent generation (2026-07-04 outage: the SDK
    retried an unreachable API for 191s, past every client deadline). Read
    per-call so ops can tune live; must stay below the bot's read timeout with
    room for gate/guard (≤ COACH_LLM_TIMEOUT_S) on top."""
    return float(os.environ.get("COACH_STREAM_BUDGET_S", "150"))


# Model + effort pinning (2026-07-04 turn-latency review, R1). Prod ran on the
# CLI's silent default (sonnet-4-6) with headless default effort=high; the A/B in
# docs/2026-07-04-turn-latency-review.md showed sonnet-5 @ effort=medium beats
# that baseline on every rubric dimension at ~half the generation latency. Both
# env-tunable so switching model (e.g. an Opus A/B week) or bumping effort back to
# high is a config change, never a deploy.
_EFFORTS = {"low", "medium", "high", "xhigh", "max"}


def _agent_model() -> str | None:
    """Model for the coaching agent. Empty/unset → CLI default (no pin)."""
    return os.environ.get("COACH_AGENT_MODEL", "claude-sonnet-5").strip() or None


def _agent_effort() -> str | None:
    """Reasoning effort for the coaching agent (low|medium|high|xhigh|max).

    Trims thinking depth in every round-trip — the reply-step latency lever the
    user was willing to pull. Invalid values fall back to the CLI default rather
    than crashing a turn."""
    v = os.environ.get("COACH_AGENT_EFFORT", "medium").strip().lower()
    if v in _EFFORTS:
        return v
    if v not in ("", "none", "default"):
        log.warning("ignoring invalid COACH_AGENT_EFFORT=%r (use one of %s)", v, sorted(_EFFORTS))
    return None


# Agent loop bound (decisions 2026-12-09, t-95738b2e). The CLI's --max-turns
# caps the model round trips of one query: with 3, one answer round trip plus at
# most two search_vault digs. Retrieval already puts the doctrine and memory for
# the message in the prompt, so a turn needs one round trip, a topic shift two;
# a third is the margin. At ~5-12 s per round trip that bounds the agent loop at
# ~15-36 s, where production turn A spent 53 s in it (2026-12-06). When the CLI
# stops at the bound, the turn answers with the text the agent produced so far
# (gated as usual); only with no text at all does it end as a failure
# ("max_turns", the canned reply). Env-tunable like model and effort.
AGENT_MAX_TURNS = 3


def _agent_max_turns() -> int:
    v = os.environ.get("COACH_AGENT_MAX_TURNS", "").strip()
    if not v:
        return AGENT_MAX_TURNS
    try:
        n = int(v)
    except ValueError:
        n = 0
    if n < 1:
        log.warning("ignoring invalid COACH_AGENT_MAX_TURNS=%r (use a whole number >= 1)", v)
        return AGENT_MAX_TURNS
    return n


def _rationale_enabled() -> bool:
    """Whether to stream the model's thinking as live 'rationale' to the client
    (the 'story' UX). Default ON; a kill-switch (COACH_STREAM_RATIONALE=0) reverts
    to answer-only streaming if the thinking channel ever misbehaves in prod."""
    return os.environ.get("COACH_STREAM_RATIONALE", "true").strip().lower() in _DEBUG_TRUTHY


# Fire-and-forget background work (memory write, validation bookkeeping) kept off
# the reply path (R3/R5). A module-level set holds a strong reference so the task
# isn't garbage-collected mid-flight (asyncio only holds a weak ref); the
# done-callback discards it. Every detached callable already swallows its own
# failures, so a dead task can never surface to a user.
_bg_tasks: set[asyncio.Task] = set()


def _detach(coro, label: str) -> asyncio.Task:
    task = asyncio.create_task(coro, name=label)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return task


# One turn of a user at a time (/turn, /turn/stream, /outreach and /reset).
# Every turn resumes the user's single agent session and ends by storing the new
# session id and writing the inbox entry; two turns of one user running at once
# resume the same session in two CLI processes and the later store wins, so one
# exchange drops out of the conversation. A turn takes its user's lock before
# any work (compose, retrieval, generation) and keeps it until its session and
# inbox entry are done or it failed. Its memory write runs on without the lock
# (decisions 2026-12-07, t-59640195): the next turn's memory read during that
# write can only miss the newest exchange, which the session it resumes already
# holds, and it never fails a turn (read_user_memory returns nothing on any
# error). Memory writes of one user still run in order (`_start_memory_write`).
# Turns of different users never wait on each other. The lock is FIFO
# (asyncio.Lock), so turns of one user run in arrival order. The wait for the
# lock has its own bound (as long as COACH_STREAM_BUDGET_S) and does not draw on
# the turn's budget: the budget starts once the turn holds the lock.
#
# /outreach yields to the user: it is skipped (409) while a turn of its user
# runs or waits, and a turn (or /reset) of the user that arrives while it runs
# cancels it (`_yield_outreach`: when the request arrives, and again once the
# turn has joined the lock queue, so an outreach that started in between is
# cancelled too); the cancelled outreach answers 409, puts the user's session
# back as it was and releases the lock as its cancellation lands (also when it
# was cancelled before its task had started: `_end_outreach_run`).
# /reset answers at once; when a turn or memory write of the user is in flight
# it resets in the background once they end (at most RESET_WAIT_S), under the
# lock.
RESET_WAIT_S = 180.0  # longest a background reset waits for the user's turn
MEMORY_CHAIN_WAIT_S = 30.0  # longest a memory write waits for the previous one


class _TurnHold:
    """A held per-user turn lock. Releasing twice is a no-op."""

    def __init__(self, release) -> None:
        self._release = release
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._release()


class _UserTurnLocks:
    """Per-user turn locks. A user's entry exists only while one of their turns
    holds or waits for the lock; the last one out drops it, so the map does not
    grow with the number of users ever seen."""

    def __init__(self) -> None:
        # user_id -> [lock, number of turns holding or waiting]
        self._entries: dict[str, list] = {}

    def __len__(self) -> int:
        return len(self._entries)

    def waiting_or_running(self, user_id: str) -> int:
        entry = self._entries.get(user_id)
        return entry[1] if entry else 0

    def _leave(self, user_id: str, entry: list) -> None:
        entry[1] -= 1
        if entry[1] == 0 and self._entries.get(user_id) is entry:
            del self._entries[user_id]

    async def acquire(self, user_id: str, on_join=None) -> _TurnHold:
        """Wait for ``user_id``'s lock. Cancelled or timed out while waiting, the
        turn leaves the queue and holds nothing. ``on_join`` is called once the
        turn counts as waiting (`waiting_or_running`), before it waits."""
        entry = self._entries.get(user_id)
        if entry is None:
            entry = self._entries[user_id] = [asyncio.Lock(), 0]
        entry[1] += 1
        if on_join is not None:
            on_join()
        try:
            await entry[0].acquire()
        except BaseException:
            self._leave(user_id, entry)
            raise

        def _release() -> None:
            entry[0].release()
            self._leave(user_id, entry)

        return _TurnHold(_release)


_user_turns = _UserTurnLocks()


def _lock_wait_s() -> float:
    """Longest a turn waits for its user's lock. Its own bound, as long as the
    generation budget, so the wait never draws on that budget."""
    return _stream_budget_s()


class _OutreachRun:
    """An /outreach running under its user's lock."""

    def __init__(self) -> None:
        self.task: asyncio.Task | None = None
        self.cancelled_by: str | None = None  # why a turn or a reset cancelled it


# The outreach running for each user (holding that user's lock).
_outreaches: dict[str, _OutreachRun] = {}

# Grounding thread of a forked session. A finished outreach stores its fork's
# session id as the user's session, but grounding data (pending validations,
# regression corpus) is keyed by thread, so the user's thread must not change
# with it: fork session id -> the thread the user's session had before the
# fork. At most one entry per user (the current fork); in memory, like
# `_sessions`. See `_grounding_thread`.
_fork_threads: dict[str, str] = {}


def _grounding_thread(user_id: str) -> str:
    """The thread id the grounding gate and the validation detector key the
    user's data by: the user's session id, or the session it was forked from
    by an outreach (`_fork_threads`); the user id before the first turn."""
    sid = _sessions.get(user_id)
    if not sid:
        return user_id
    return _fork_threads.get(sid, sid)


# Set while an outreach runs its agent: the outreach forks the user's session
# (`fork_session`), so the CLI writes its exchange to a new session file and the
# session the user's turns resume is never written by it. Only a finished
# outreach stores the fork's id; a cancelled one leaves no trace in the session.
_outreach_fork: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_outreach_fork", default=False
)


def _yield_outreach(user_id: str, why: str) -> None:
    """Cancel ``user_id``'s running outreach, if any: a turn or a reset of the
    user wins over it. The outreach releases the lock once the cancellation
    has landed (the agent client's teardown), so the caller then waits only
    for that, not for the generation to end."""
    run = _outreaches.get(user_id)
    if run is None or run.task is None or run.task.done() or run.cancelled_by:
        return
    run.cancelled_by = why
    run.task.cancel()
    log.info("outreach of user %s cancelled: %s", user_id, why)


def _yielding(user_id: str, why: str):
    """``on_join`` for `_UserTurnLocks.acquire`: once a turn (or a reset) of the
    user is in the lock queue, a running outreach of the user gives way. An
    outreach that starts after that sees the turn waiting and is skipped; one
    that started before (after the handler's own early `_yield_outreach`, while
    a stream turn was still sending its first line) is cancelled here."""
    return lambda: _yield_outreach(user_id, why)

# The latest memory write of each user, while it runs. A new write of the same
# user waits for it (at most MEMORY_CHAIN_WAIT_S), so writes land in turn order
# now that the lock no longer covers them; /reset waits for it before deleting.
_memory_writes: dict[str, asyncio.Task] = {}


def _start_memory_write(user_id: str, text: str) -> asyncio.Task:
    """Detach ``write_user_memory(user_id, text)`` after the user's previous
    write, if one still runs."""
    prev = _memory_writes.get(user_id)

    async def _write() -> None:
        if prev is not None and not prev.done():
            await asyncio.wait({prev}, timeout=MEMORY_CHAIN_WAIT_S)
        await asyncio.to_thread(write_user_memory, user_id, text)

    task = _detach(_write(), "memory_write")
    _memory_writes[user_id] = task

    def _forget(t: asyncio.Task) -> None:
        if _memory_writes.get(user_id) is t:
            del _memory_writes[user_id]

    task.add_done_callback(_forget)
    return task


async def _join_quietly(task: asyncio.Task) -> None:
    """Wait for ``task`` without cancelling it if the waiter is cancelled."""
    await asyncio.wait({task})


_GONE = object()


def _abandon(acquiring: asyncio.Task) -> None:
    """Stop waiting for a lock: the waiter leaves the queue, and a hold it won
    anyway (at the very moment it was abandoned) is given back."""

    def _give_back(t: asyncio.Task) -> None:
        if not t.cancelled() and t.exception() is None:
            t.result().release()

    acquiring.add_done_callback(_give_back)
    acquiring.cancel()


async def _acquire_unless_gone(user_id: str, ch: "_LineChannel", deadline: float,
                               on_join=None):
    """Wait for ``user_id``'s lock until ``deadline``, unless the stream's
    reader leaves first. Returns the hold; ``None`` when the deadline passed;
    ``_GONE`` when the reader left before the turn held the lock (it then holds
    nothing and has left the queue; a hold won at the moment the reader left is
    given back, as the turn has not started)."""
    acquiring = asyncio.ensure_future(_user_turns.acquire(user_id, on_join))
    gone = asyncio.ensure_future(ch.gone.wait())
    try:
        timeout = max(0.0, deadline - asyncio.get_running_loop().time())
        await asyncio.wait({acquiring, gone}, timeout=timeout,
                           return_when=asyncio.FIRST_COMPLETED)
    except BaseException:  # cancelled (shutdown): hold nothing
        _abandon(acquiring)
        raise
    finally:
        gone.cancel()
    if acquiring.done() and not ch.reader_gone:
        return acquiring.result()
    _abandon(acquiring)
    return _GONE if ch.reader_gone else None


# Rationale sanitizer: the streamed thinking is the model's reasoning, not its
# vetted reply, so it never passes the grounding gate. Two structural facts keep
# this safe: (1) source slugs are never in the model's context (retrieval blocks
# omit them), so thinking cannot leak a citation; (2) the only internal scaffolding
# that CAN appear is the [[claim ...]] tagging protocol and the <doctrine> /
# <about_this_user> / <vault_context> markers — which we strip here. Because
# thinking arrives token-by-token, a tag can split across chunks, so we hold back
# any trailing unclosed "[[" / "<" until it completes.
_CLAIM_TAG_RE = re.compile(r"\[\[[^\]]*\]\]")
_PROTOCOL_TAG_NAMES = (
    "doctrine", "about_this_user", "vault_context", "user_id", "proactive_outreach",
)
_PROTOCOL_TAG_RE = re.compile(
    r"</?(?:" + "|".join(_PROTOCOL_TAG_NAMES) + r")\b[^>]*>"
)
_OPEN_TAG_HEAD_RE = re.compile(r"</?(\w*)")


def _may_become_protocol_tag(tail: str) -> bool:
    """True when ``tail`` (starts with "<", no ">" yet) can still complete into a
    protocol tag. Plain reasoning such as "pace < 5:00" is not held back: holding
    back every unclosed "<" would delay all later thinking to the end of stream."""
    m = _OPEN_TAG_HEAD_RE.match(tail)
    name, rest = m.group(1), tail[m.end():]
    if not rest:
        return any(n.startswith(name) for n in _PROTOCOL_TAG_NAMES)
    return name in _PROTOCOL_TAG_NAMES


def _strip_protocol(text: str) -> str:
    return _PROTOCOL_TAG_RE.sub("", _CLAIM_TAG_RE.sub("", text))


class _RationaleSanitizer:
    """Rolling sanitizer for streamed thinking. ``feed`` returns the portion safe
    to emit now (holding back an incomplete trailing tag); ``flush`` returns the
    rest at stream end."""

    def __init__(self) -> None:
        self._buf = ""

    def _safe_cut(self) -> int:
        # Hold back from the last unclosed "[[" or "<" so a tag split across
        # chunks is never emitted half-stripped.
        cut = len(self._buf)
        i = self._buf.rfind("[[")
        if i != -1 and self._buf.find("]]", i) == -1:
            cut = min(cut, i)
        # Every "<" after the last ">" is unclosed; hold from the first one that
        # can still become a protocol tag.
        i = self._buf.find("<", self._buf.rfind(">") + 1)
        while i != -1:
            if _may_become_protocol_tag(self._buf[i:]):
                cut = min(cut, i)
                break
            i = self._buf.find("<", i + 1)
        return cut

    def feed(self, chunk: str) -> str:
        self._buf += chunk
        cut = self._safe_cut()
        emit, self._buf = self._buf[:cut], self._buf[cut:]
        return _strip_protocol(emit)

    def flush(self) -> str:
        out, self._buf = _strip_protocol(self._buf), ""
        return out

# Per-stream side channel for source slugs collected during `_stream_agent`.
# `_stream_agent` populates the list bound here; the endpoint reads it after the
# stream completes to write the inbox entry. ContextVar keeps it isolated per
# async task (concurrent streams don't clobber each other), and a monkeypatched
# fake streamer simply leaves the default empty list in place.
_stream_sources: contextvars.ContextVar[list[str]] = contextvars.ContextVar(
    "_stream_sources", default=[]
)

# Per-turn agent loop figures, bound fresh by /turn and /turn/stream and filled
# by `_chat_with_agent` / `_stream_agent` (through `_note_agent_message`):
# ``roundtrips`` (model round trips, for the agent_roundtrips= field of the
# turn's timing lines) and ``max_turns`` (True when the CLI stopped the loop at
# `_agent_max_turns`). Unbound (outreach, fakes) the agent fills a throwaway dict.
_turn_agent_stats: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "_turn_agent_stats", default=None
)


def _agent_stats() -> dict:
    stats = _turn_agent_stats.get()
    return stats if stats is not None else {}


def _note_agent_message(msg, stats: dict) -> None:
    """Count model round trips and note a max_turns stop.

    One round trip is one model response. The CLI can send one response as
    several AssistantMessages (one per content block, all with the same
    ``message_id``), so distinct ids are counted; a message without an id counts
    on its own."""
    if isinstance(msg, AssistantMessage):
        mid = getattr(msg, "message_id", None)
        seen = stats.setdefault("_message_ids", set())
        if mid is None or mid not in seen:
            stats["roundtrips"] = stats.get("roundtrips", 0) + 1
            if mid is not None:
                seen.add(mid)
    elif isinstance(msg, ResultMessage):
        if (
            getattr(msg, "subtype", None) == "error_max_turns"
            or getattr(msg, "terminal_reason", None) == "max_turns"
        ):
            stats["max_turns"] = True


def _stats_fields(stats: dict) -> dict:
    """The timing-line fields of a turn's agent loop (numbers only)."""
    fields = {"agent_roundtrips": stats.get("roundtrips", 0)}
    if stats.get("max_turns"):
        fields["max_turns_hit"] = 1
    return fields


# /turn/stream progress lines: {"stage": "<name>"} when a stage starts, in this
# order: retrieving, generating, checking (checking only when the grounding gate
# or the topic guard will run). Thinking text is not a reliable progress signal
# (the model may not think, or the CLI may withhold the text), so the stage lines
# are what tells a client the turn is alive. While generating or checking runs
# with nothing else sent for STAGE_KEEPALIVE_S seconds, the current stage line
# is repeated as a keep-alive; so is retrieving while the turn waits for the
# user's previous turn to finish (`_user_turns`). Stage lines are never answer
# text.
STAGE_RETRIEVING = "retrieving"
STAGE_GENERATING = "generating"
STAGE_CHECKING = "checking"
_KEEPALIVE_STAGES = frozenset({STAGE_GENERATING, STAGE_CHECKING})
STAGE_KEEPALIVE_S = 15.0  # module-level so tests can shorten it


def _stage_line(name: str) -> str:
    return json.dumps({"stage": name}) + "\n"


class _StageState:
    """The stage a /turn/stream turn is in; ``None`` outside a keep-alive stage
    window (before the first stage, after the last one ended). ``waiting`` is
    True while the turn waits for its user's previous turn; the current stage
    (retrieving) is then kept alive too."""

    def __init__(self) -> None:
        self.current: str | None = None
        self.sent: list[str] = []
        self.waiting = False

    def start(self, name: str) -> str | None:
        """Enter ``name``; return its line, or None if it was already sent."""
        if name in self.sent:
            return None
        self.sent.append(name)
        self.current = name
        return _stage_line(name)


# Bound on the lines a /turn/stream turn holds for a reader that does not keep
# up (decisions 2026-12-07). Over either bound, the oldest queued thinking line
# is dropped first; answer deltas, done and stage lines are never dropped. When
# only never-dropped lines are left and an answer delta would pass the line
# bound, it is merged into the queued delta before it (same text, fewer lines).
# Lines are json.dumps output (ASCII), so characters are bytes.
STREAM_QUEUE_MAX_LINES = 256
STREAM_QUEUE_MAX_BYTES = 64 * 1024
_DELTA_OVERHEAD = len(json.dumps({"delta": ""}) + "\n")


class _QueuedLine:
    __slots__ = ("kind", "line", "pieces", "size")

    def __init__(self, kind: str, line: object, pieces: list[str] | None) -> None:
        self.kind = kind  # "thinking", "delta" or "keep" (never dropped)
        self.line = line
        self.pieces = pieces  # delta text, when kind is "delta"
        self.size = len(line) if isinstance(line, str) else 0

    def render(self) -> object:
        if self.pieces is not None and len(self.pieces) > 1:
            return json.dumps({"delta": "".join(self.pieces)}) + "\n"
        return self.line


def _line_kind(line: object) -> tuple[str, list[str] | None]:
    if not isinstance(line, str):
        return "keep", None
    try:
        obj = json.loads(line)
    except ValueError:
        return "keep", None
    if isinstance(obj, dict) and len(obj) == 1:
        if isinstance(obj.get("thinking"), str):
            return "thinking", None
        if isinstance(obj.get("delta"), str) and line == json.dumps(obj) + "\n":
            return "delta", [obj["delta"]]
    return "keep", None


class _LineChannel:
    """Lines from a /turn/stream body to the response, bounded.

    ``emit`` never waits: the body is never parked outside its own awaits, so a
    cancellation from its asyncio.timeout always lands inside the timeout block
    and turns into TimeoutError there. A reader that stalls cannot make lines
    pile up without bound: past STREAM_QUEUE_MAX_LINES or STREAM_QUEUE_MAX_BYTES
    the oldest queued thinking lines are dropped; answer deltas, done and stage
    lines never are (answer deltas are merged once only they fill the line
    bound). Once the reader has left (client gone), lines are dropped and the
    body runs on to its end."""

    def __init__(self) -> None:
        self._items: collections.deque[_QueuedLine] = collections.deque()
        self._bytes = 0
        self._unfinished = 0  # queued, or taken and not yet acknowledged
        self._ready = asyncio.Event()  # set while a line is queued
        self._idle = asyncio.Event()  # set while nothing is unfinished
        self._idle.set()
        self.reader_gone = False
        self.gone = asyncio.Event()  # set once the reader has left
        self.dropped_thinking = 0
        self.peak_lines = 0
        self.peak_bytes = 0

    def __len__(self) -> int:
        return len(self._items)

    @property
    def queued_bytes(self) -> int:
        return self._bytes

    def _over(self) -> bool:
        return (
            len(self._items) > STREAM_QUEUE_MAX_LINES
            or self._bytes > STREAM_QUEUE_MAX_BYTES
        )

    def _remove(self, item: _QueuedLine) -> None:
        self._items.remove(item)
        self._bytes -= item.size
        self._finish()

    def _finish(self) -> None:
        self._unfinished -= 1
        if self._unfinished == 0:
            self._idle.set()

    def _put(self, item: _QueuedLine) -> None:
        self._items.append(item)
        self._bytes += item.size
        self._unfinished += 1
        self._idle.clear()
        self._ready.set()

    def emit(self, line: object) -> None:
        if line is None or self.reader_gone:
            return
        kind, pieces = _line_kind(line)
        self._put(_QueuedLine(kind, line, pieces))
        while self._over():
            oldest = next((i for i in self._items if i.kind == "thinking"), None)
            if oldest is None:
                break
            self._remove(oldest)
            self.dropped_thinking += 1
        if kind == "delta" and len(self._items) > STREAM_QUEUE_MAX_LINES:
            new = self._items[-1]
            prev = self._items[-2] if len(self._items) > 1 else None
            if prev is not None and prev.kind == "delta":
                self._items.pop()
                self._bytes -= new.size
                self._finish()
                prev.pieces.append(pieces[0])
                prev.size += new.size - _DELTA_OVERHEAD
                self._bytes += new.size - _DELTA_OVERHEAD
        self.peak_lines = max(self.peak_lines, len(self._items))
        self.peak_bytes = max(self.peak_bytes, self._bytes)

    def end(self, sentinel: object) -> None:
        """Queue the end marker; never dropped."""
        if not self.reader_gone:
            self._put(_QueuedLine("keep", sentinel, None))

    async def get(self) -> object:
        """Take the next line (acknowledge it with ``task_done``). Cancelling a
        waiting ``get`` takes nothing."""
        while not self._items:
            self._ready.clear()
            await self._ready.wait()
        item = self._items.popleft()
        self._bytes -= item.size
        if not self._items:
            self._ready.clear()
        return item.render()

    def task_done(self) -> None:
        self._finish()

    async def sent(self) -> None:
        """Wait until every line emitted so far was handed to the server, or the
        reader left."""
        await self._idle.wait()

    def drop_reader(self) -> None:
        self.reader_gone = True
        self.gone.set()
        while self._items:
            self._remove(self._items[0])


def _closing(items):
    """``contextlib.aclosing`` for an async generator; other iterables as is."""
    if hasattr(items, "aclose"):
        return contextlib.aclosing(items)
    return contextlib.nullcontext(items)


_BODY_END = object()
# /turn/stream bodies still running. A body is a task of its own, so a client
# that goes away does not cancel the turn; this set keeps it referenced.
_turn_tasks: set[asyncio.Task] = set()


async def _run_stream_body(body, state: _StageState) -> AsyncIterator[str]:
    """Run ``body(channel)`` as its own task and yield the lines it emits.

    When no line arrives for STAGE_KEEPALIVE_S while ``state.current`` is
    generating or checking, or while ``state.waiting``, that stage line is sent
    again.

    The body is never cancelled from here: if the client goes away the turn
    still runs to its end (gate, guard, session store, inbox, memory) and only
    the sending stops, as it did before stage lines. A failure the body does not
    catch ends the stream without a done line (re-raised here); if the reader has
    already left, it is logged instead."""
    ch = _LineChannel()
    reported = False

    def _report(task: asyncio.Task) -> None:
        nonlocal reported
        if reported or task.cancelled() or task.exception() is None:
            return
        reported = True
        log.error("stream turn failed after the client left", exc_info=task.exception())

    def _on_done(task: asyncio.Task) -> None:
        _turn_tasks.discard(task)
        if task.cancelled():
            return
        task.exception()  # retrieved here, so asyncio never warns about it
        if ch.reader_gone:
            _report(task)

    async def _body() -> None:
        try:
            await body(ch)
        finally:
            if not ch.reader_gone:
                ch.end(_BODY_END)

    task = asyncio.create_task(_body(), name="turn_stream_body")
    _turn_tasks.add(task)
    task.add_done_callback(_on_done)
    getter: asyncio.Future | None = None
    taken = False  # a line was taken from the queue and not yet acknowledged
    reraised = False
    try:
        while True:
            if getter is None:
                getter = asyncio.ensure_future(ch.get())
            done, _ = await asyncio.wait({getter}, timeout=STAGE_KEEPALIVE_S)
            if getter in done:
                item, getter, taken = getter.result(), None, True
                if item is _BODY_END:
                    ch.task_done()
                    taken = False
                    await asyncio.wait({task})  # unlike `await task`, never cancels it
                    reraised = True
                    task.result()  # an uncaught body failure ends the stream here
                    return
                yield item
                ch.task_done()
                taken = False
            elif state.current is not None and (
                state.waiting or state.current in _KEEPALIVE_STAGES
            ):
                yield _stage_line(state.current)
    finally:
        if taken:
            ch.task_done()
        if getter is not None and not getter.cancel() and not getter.cancelled():
            ch.task_done()  # it had already taken a line
        ch.drop_reader()
        if not reraised and task.done():
            _report(task)


class Turn(BaseModel):
    user_id: str
    text: str
    # Telegram client language (e.g. "es", "en-US"); drives the topic-guard
    # redirect language. Optional so older callers/tests keep working.
    language_code: str | None = None
    # "live" (real user) or "test" (synthetic harness). A test turn gets a real
    # coaching reply but writes NO vault inbox entry, so synthetic conversations
    # never feed the content pipeline / knowledge base.
    channel: str = "live"
    # When the user sent the message, ISO 8601 with its time zone (the bot passes Telegram's
    # date). Optional: without it the service knows only when the message came in, which
    # says nothing of its day. `_message` decides whether it can be true.
    sent_at: datetime | None = None

    @field_validator("sent_at", mode="before")
    @classmethod
    def _usable_time_or_none(cls, value: object) -> datetime | None:
        """Never an error: a turn is not lost for a bad time. No zone is no time."""
        try:
            at = datetime.fromisoformat(value) if isinstance(value, str) else value
            if isinstance(at, datetime) and at.tzinfo is not None:
                return at.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            pass
        if value is not None:
            log.warning("turn: send time ignored, it is not an ISO 8601 time with a zone")
        return None


class Reply(BaseModel):
    reply: str
    crisis: bool


class ResetRequest(BaseModel):
    user_id: str


class OutreachRequest(BaseModel):
    user_id: str
    # "inactivity" (1-day quiet check-in) or "followup" (circle back on an open
    # loop). Drives the directive; defaults to a plain inactivity check-in.
    kind: str = "inactivity"
    language_code: str | None = None
    # The coach's last message, included so a follow-up can name what was left open.
    last_coach_text: str | None = None


def _extract_source_slugs(content) -> list[str]:
    """Pull source slugs from a search_vault tool result.

    The SDK's ToolResultBlock.content can take several shapes depending on the
    FastMCP version that produced it:

    - A list of dicts (FastMCP structured return), e.g.
      `[{"text": ..., "source": <slug>, "score": ...}, ...]`
    - A list wrapping the structured payload as text, e.g.
      `[{"type": "text", "text": "<json>"}]`
    - A bare JSON-encoded string.
    """
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except (json.JSONDecodeError, ValueError):
            return []
    if not isinstance(content, list):
        return []
    slugs: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        if "source" in item:
            slugs.append(str(item["source"]))
            continue
        if item.get("type") == "text":
            try:
                inner = json.loads(item.get("text", ""))
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(inner, list):
                for sub in inner:
                    if isinstance(sub, dict) and "source" in sub:
                        slugs.append(str(sub["source"]))
    return slugs


async def _walk_messages(
    messages: AsyncIterator, sources: list[str], stats: dict | None = None
) -> AsyncIterator[str]:
    """Walk an async iterator of SDK messages, yielding assistant text chunks in
    order and appending source slugs (from search_vault tool results) into the
    caller-provided `sources` list as they are discovered.

    Shared by both the blocking `_extract_reply_and_sources` collector and the
    streaming `_stream_agent` so the SDK message-walking lives in one place.
    """
    search_vault_tool_use_ids: set[str] = set()

    async for msg in messages:
        if stats is not None:
            _note_agent_message(msg, stats)
        if not hasattr(msg, "content"):
            continue
        content = msg.content
        # UserMessage.content may be a bare string; only iterable block lists
        # carry tool-use / tool-result information we care about.
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, TextBlock):
                yield block.text
            elif isinstance(block, ToolUseBlock) and block.name == SEARCH_VAULT_TOOL:
                search_vault_tool_use_ids.add(block.id)
            elif isinstance(block, ToolResultBlock) and block.tool_use_id in search_vault_tool_use_ids:
                sources.extend(_extract_source_slugs(block.content))


async def _extract_reply_and_sources(
    messages: AsyncIterator, stats: dict | None = None
) -> Tuple[str, list[str]]:
    """Walk an async iterator of SDK messages, concatenating assistant text
    and collecting source slugs from search_vault tool results.

    Pulled out of `_chat_with_agent` so the parsing logic can be unit-tested
    without spinning up a real ClaudeSDKClient.
    """
    sources: list[str] = []
    reply_chunks: list[str] = []
    async for chunk in _walk_messages(messages, sources, stats):
        reply_chunks.append(chunk)
    return "".join(reply_chunks), sources


async def _walk_stream(
    messages: AsyncIterator, sources: list[str], counter: dict
) -> AsyncIterator:
    """Streaming walk for the 'story' UX (R7). Yields two kinds of item:

    - ``("thinking", <text>)`` — the model's reasoning, streamed live as it
      generates (from ``thinking_delta`` partial events, or a whole ThinkingBlock
      as a fallback if the CLI didn't emit deltas). This is the rationale the user
      watches while the answer is still forming.
    - ``<str>`` — assistant answer text, taken from the assembled TextBlock so the
      buffered gate always sees the authoritative reply (text_delta partials are
      ignored to avoid double-counting).

    Source slugs from search_vault tool results are appended into ``sources``;
    ``counter`` gets the round-trip count and a max_turns stop
    (`_note_agent_message`).
    """
    search_vault_tool_use_ids: set[str] = set()
    saw_thinking_delta = False

    async for msg in messages:
        _note_agent_message(msg, counter)
        if isinstance(msg, StreamEvent):
            ev = msg.event or {}
            if ev.get("type") == "content_block_delta":
                delta = ev.get("delta") or {}
                if delta.get("type") == "thinking_delta":
                    piece = delta.get("thinking") or ""
                    if piece:
                        saw_thinking_delta = True
                        yield ("thinking", piece)
            continue
        content = getattr(msg, "content", None)
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, TextBlock):
                yield block.text
            elif isinstance(block, ThinkingBlock):
                # Fallback path: no partial deltas were emitted, so surface the
                # whole thinking block once (arrives with the answer — no latency
                # win, but the story still renders).
                if not saw_thinking_delta and block.thinking:
                    yield ("thinking", block.thinking)
            elif isinstance(block, ToolUseBlock) and block.name == SEARCH_VAULT_TOOL:
                search_vault_tool_use_ids.add(block.id)
            elif isinstance(block, ToolResultBlock) and block.tool_use_id in search_vault_tool_use_ids:
                sources.extend(_extract_source_slugs(block.content))


def _retrieve_doctrine_timed(text: str):
    # The perf line carries chunks=<n> and, when retrieval failed (it never
    # raises, it degrades to no doctrine), error=<ExceptionClass>. The call itself
    # sits inside the try: a retrieval function that rejects the stats= argument,
    # or raises despite its contract, must degrade the turn to no doctrine, never
    # crash it.
    with perf_step("doctrine_retrieve") as fields:
        try:
            return retrieve_doctrine_for_turn(text, stats=fields)
        except Exception as exc:  # noqa: BLE001 - degrade, never break the turn
            fields["chunks"] = 0
            fields["error"] = type(exc).__name__
            log.exception("doctrine retrieval raised; proceeding without doctrine")
            return "", [], []


def _read_memory_timed(user_id: str, text: str):
    with perf_step("memory_read"):
        return read_user_memory(user_id, text)


async def _compose_turn_prompt(user_id: str, text: str) -> Tuple[str, list[str]]:
    """Build the agent query for a turn, injecting deterministically pre-retrieved
    context ahead of the user's message.

    Returns (query, pre_retrieved_slugs). The slugs seed the inbox source list so
    a turn is recorded as grounded even when the model never calls search_vault.
    The context block is placed before the user's text so the model reads its
    grounding first; it is omitted entirely when retrieval found nothing.

    Async so the two retrievals run in parallel worker threads (R6) and neither
    the OpenAI embedding round-trip nor the cross-encoder rerank blocks the event
    loop (R4). The ContextVar writes happen HERE, in the caller's task context —
    NOT inside the worker threads (a `to_thread` copy would swallow them, the same
    trap that forces `asyncio.timeout` over `wait_for` elsewhere in this file).
    """
    parts = [f"<user_id>{user_id}</user_id>"]
    if gate_enabled():
        # Doctrine + memory world: ground teaching on distilled doctrine (D ids) and
        # facts about the user ONLY on conversation-derived memory (M1) or the
        # user's messages of this session (see _slugs_to_sources). The raw vault is
        # never retrieved at coach-time here — it is only distillation input.
        # Slugs (doctrine principles) still feed the inbox + debug canary.
        # No doctrine, found or failed, is a normal turn: no block, no retry
        # (owner decision O2, 2026-12-24).
        (doctrine_block, slugs, doctrine), (memory_block, memory_text) = await asyncio.gather(
            asyncio.to_thread(_retrieve_doctrine_timed, text),
            asyncio.to_thread(_read_memory_timed, user_id, text),
        )
        _turn_doctrine.set(doctrine)
        _turn_memory_text.set(memory_text)
        if doctrine_block:
            parts.append(doctrine_block)
        if memory_block:
            parts.append(memory_block)
        parts.append(text)
        return "\n\n".join(parts), slugs
    # Legacy (flag OFF): raw vault context, byte-identical to before.
    context_block, slugs, slug_text = await asyncio.to_thread(retrieve_for_turn_rich, text)
    # Stash chunk text for the grounding judge (endpoint binds a fresh dict).
    _turn_slug_text.get().update(slug_text)
    if context_block:
        parts.append(context_block)
    parts.append(text)
    return "\n\n".join(parts), slugs


def _merge_sources(*groups: list[str]) -> list[str]:
    """Union source slugs across groups, preserving first-seen order."""
    seen: set[str] = set()
    out: list[str] = []
    for group in groups:
        for slug in group:
            if slug not in seen:
                seen.add(slug)
                out.append(slug)
    return out


# Debug canary. When COACH_DEBUG is enabled the coach reply carries a footer
# naming the vault slugs that grounded the turn — proof it is leaning on the
# knowledge base rather than generic model knowledge. An empty slug list renders
# "(none)", which is the alarm: a grounded turn that retrieved nothing.
_DEBUG_TRUTHY = {"1", "true", "yes", "on"}


def _debug_enabled() -> bool:
    """Whether the COACH_DEBUG canary footer is on. Default-on for now: an unset
    var counts as enabled (read per-call so tests/ops can toggle live)."""
    return os.environ.get("COACH_DEBUG", "true").strip().lower() in _DEBUG_TRUTHY


def _debug_sources_footer(sources: list[str]) -> str:
    """Footer listing the grounding slugs, or '' when the canary is off.

    Presentation-only: appended to what the client sees, never written to the
    inbox. '(none)' is intentional — it surfaces a turn that grounded on nothing.
    """
    if not _debug_enabled():
        return ""
    body = ", ".join(sources) if sources else "(none)"
    return f"\n\n— kb sources: {body}"


# What the model reads next to the tool. The excerpts for this message are
# already in the prompt (`_compose_turn_prompt`), so the tool is for what they do
# not cover; the old text ("Call this BEFORE composing a reply on every turn")
# asked for a round trip on every turn (decisions 2026-12-09, t-95738b2e).
SEARCH_VAULT_DESCRIPTION = (
    "Search Gonzalo's coaching knowledge base for more excerpts. Returns up to 5 "
    "chunks with source slugs. The excerpts at the top of the user's message "
    "(<doctrine> or <vault_context>) were already retrieved for this message and "
    "are usually enough: answer from them without calling this tool. Call it only "
    "when they do not cover what the user raised (a new thread or theme), with a "
    "focused query. Never call it to re-fetch what you were given. It holds no "
    "facts about the user."
)


@tool("search_vault", SEARCH_VAULT_DESCRIPTION, {"query": str})
async def _search_vault_tool(args: dict) -> dict:
    """In-process `search_vault`: reuse the warm retriever singleton instead of
    letting the SDK spawn a fresh `python -m vault_rag.mcp_server` stdio
    subprocess every turn — which reloaded the cross-encoder reranker from cold
    (~30s) on each dig-deeper call. Gate ON => doctrine index (de-personalised);
    OFF => raw vault (legacy). Run the (CPU-bound) rerank off the event loop so a
    mid-turn tool call never stalls token streaming. Return shape mirrors the old
    stdio tool: the JSON list of {text, source, score} chunks."""
    query = (args or {}).get("query", "") or ""
    results = await asyncio.to_thread(search_vault_warm, query, doctrine=gate_enabled())
    return {"content": [{"type": "text", "text": json.dumps(results)}]}


# Built once per process. Same server name (`vault_rag`) and tool name
# (`search_vault`) as the old stdio server, so `allowed_tools`, the system
# prompt, and the model-facing `mcp__vault_rag__search_vault` contract are all
# unchanged — only the transport (in-process vs subprocess) differs.
_vault_rag_server = create_sdk_mcp_server(name="vault_rag", tools=[_search_vault_tool])


def _build_agent_options(user_id: str, *, partial: bool = False):
    """Construct ClaudeAgentOptions for a turn (model + effort + resume + vault
    tool).

    Shared by `_chat_with_agent` and `_stream_agent` so both run with identical
    session-resume and tooling configuration. ``partial=True`` (streaming path)
    turns on SDKPartialAssistantMessage events so the thinking channel can stream
    live (R7).

    Round-trip collapse (R2): only the in-process ``vault_rag`` tool is exposed.
    The old per-turn stdio ``user_memory`` + ``mem0`` MCP servers are gone —
    their reads are already pre-injected by `_compose_turn_prompt` (`<doctrine>` +
    `<about_this_user>`) and their writes happen service-side (`write_user_memory`),
    so the only thing exposing them did was cost the model deferred-schema
    ToolSearch round-trips plus redundant mid-turn re-searches of context it
    already had (measured: 4 of the turn's 5 inference round-trips).
    """
    from claude_agent_sdk import ClaudeAgentOptions

    # Resume an existing CLI session only if we have a real id from a prior turn.
    # Passing a fabricated id makes `claude --resume <id>` fail ("No conversation
    # found"); first turn must run with resume=None so the SDK creates the session.
    session_id = _sessions.get(user_id)
    kwargs = dict(
        # Claim contract appended ONLY when the gate is on; flag off => prompt
        # byte-identical to before, no [[claim]] tags can ever leak.
        system_prompt=compose_system_prompt(claims=gate_enabled()),
        resume=session_id,
        # Headless service: auto-approve the coach's own vault tool (server-level
        # pattern covers every tool it exposes). Without this the SDK's permission
        # gate denies the call and the agent can't reach the vault. Built-in tools
        # stay un-allowlisted → denied.
        allowed_tools=["mcp__vault_rag"],
        # No built-in tools (Bash, Read, WebSearch, ToolSearch, ...): the coach
        # uses none, and offered ones cost the model round trips that end in a
        # permission denial. The CLI gets `--tools ""`; MCP tools are not
        # built-in, so search_vault stays.
        tools=[],
        # At most this many model round trips per turn (`_agent_max_turns`).
        max_turns=_agent_max_turns(),
        mcp_servers={
            # In-process server: no per-turn subprocess. The tool selects the
            # doctrine vs raw-vault index by gate state internally and reuses the
            # warm retriever singleton, so a dig-deeper never reloads the reranker
            # cold.
            "vault_rag": _vault_rag_server,
        },
        include_partial_messages=partial,
    )
    if session_id and _outreach_fork.get():
        # An outreach never writes the session the user's turns resume: it
        # continues a fork of it (see `_outreach_fork`).
        kwargs["fork_session"] = True
    if partial and _rationale_enabled():
        # The CLI bundled with the SDK (2.1.332 in claude-agent-sdk 0.2.189)
        # asks the API for thinking display "omitted" (signature only, no text)
        # on every request of a non-interactive session, unless the session was
        # started with an explicit --thinking-display. So without this flag the
        # thinking channel never carries text. Only the display is set: thinking
        # mode, model and effort stay the CLI's / ours.
        kwargs["extra_args"] = {"thinking-display": "summarized"}
    model = _agent_model()
    if model:
        kwargs["model"] = model
    effort = _agent_effort()
    if effort:
        kwargs["effort"] = effort
    return ClaudeAgentOptions(**kwargs)


def _sniff_session(msgs: AsyncIterator, captured: dict[str, str]) -> AsyncIterator:
    """Capture the SDK-assigned session_id (present on Assistant/Result messages)
    as messages stream past, so the next turn for this user can resume it."""
    async def _gen() -> AsyncIterator:
        async for m in msgs:
            sid = getattr(m, "session_id", None)
            if sid:
                captured["sid"] = sid
            yield m

    return _gen()


# Early agent start (decisions 2026-12-09, t-95738b2e). The agent client (CLI
# spawn, session resume, MCP connect: seconds) starts in a task of its own while
# `_compose_turn_prompt` (memory read, doctrine or vault retrieval) runs in the
# endpoint's task, instead of after it. Compose stays in the endpoint's task: its
# ContextVar writes feed the grounding judge. So the client is opened in one task,
# used in another and may be closed in a third; claude-agent-sdk 0.2.189 allows
# that (every task it runs for a client is detached with `spawn_detached`, no
# anyio task group or cancel scope spans connect and disconnect;
# test_agent_early_start.py runs it on the real SDK with a stand-in CLI). The
# start happens inside the turn's hold of its user's lock, never before: the
# client resumes the session id the user's previous turn stored. The client is
# closed before the agent function returns or raises, so before the lock is
# released.
_open_agent_clients: set = set()  # started and not yet closed


async def _close_agent_client(client, start: asyncio.Task) -> None:
    """Close a client started by `_agent_client_started_early`. A start still
    running is cancelled: the SDK's connect then closes what it opened (the
    CLI process, the read loop, the MCP bridge) before it ends."""
    try:
        if not start.done():
            start.cancel()
            await asyncio.wait({start})
        if start.cancelled() or start.exception() is not None:
            return  # the SDK's connect cleaned up after itself
        await client.__aexit__(None, None, None)
    except Exception:  # noqa: BLE001 - closing must not mask the turn's outcome
        log.exception("closing the agent client failed")
    finally:
        _open_agent_clients.discard(client)


@contextlib.asynccontextmanager
async def _agent_client_started_early(options):
    """Start the agent client now, in a task of its own; yield ``ready``, an
    awaitable that returns the connected client (or raises why it failed to
    start). The client is closed when the block exits, however it exits
    (retrieval failure, budget expiry, an error, normal end)."""
    from claude_agent_sdk import ClaudeSDKClient

    client = ClaudeSDKClient(options=options)
    _open_agent_clients.add(client)
    start = asyncio.create_task(client.__aenter__(), name="agent_client_start")

    async def ready():
        await asyncio.wait({start})  # a cancelled waiter leaves the start to the close
        return start.result()

    try:
        yield ready
    finally:
        # Its own task, waited for without cancelling it: a second cancellation
        # of the turn (shutdown) cannot stop the close half-way.
        closing = _detach(_close_agent_client(client, start), "agent_client_close")
        await asyncio.wait({closing})


async def _chat_with_agent(user_id: str, text: str) -> Tuple[str, list[str]]:
    """Real implementation: start ClaudeSDKClient while the prompt is composed,
    call query, collect assistant text + retrieved source slugs. Monkeypatched in
    tests."""
    options = _build_agent_options(user_id)
    captured: dict[str, str] = {}
    stats = _agent_stats()

    async with _agent_client_started_early(options) as client_ready:
        query, pre_slugs = await _compose_turn_prompt(user_id, text)
        # From here: the rest of the client start, if any, then the model.
        with perf_step("agent_query"):
            client = await client_ready()
            await client.query(query)
            reply, tool_slugs = await _extract_reply_and_sources(
                _sniff_session(client.receive_response(), captured), stats
            )
    if captured.get("sid"):
        _store_session(user_id, captured["sid"])
    # Inbox records the deterministic pre-retrieval plus any slugs the model
    # pulled itself via search_vault, deduped.
    return reply, _merge_sources(pre_slugs, tool_slugs)


async def _stream_agent(user_id: str, text: str) -> AsyncIterator:
    """Streaming counterpart of `_chat_with_agent`: spin up ClaudeSDKClient and
    yield items as they arrive — bare-`str` answer chunks and
    ``("thinking", text)`` rationale tuples (see `_walk_stream`), after one
    ``("stage", "generating")`` marker once retrieval is done.

    Source slugs collected from search_vault tool results are appended into the
    `_stream_sources` ContextVar list so the endpoint can write them to the
    inbox once the stream completes.

    Monkeypatched in tests (fakes yield bare strings → treated as answer chunks,
    so they stay valid without knowing about the thinking channel).

    The client starts while the prompt is composed (`_agent_client_started_early`).
    """
    options = _build_agent_options(user_id, partial=True)
    captured: dict[str, str] = {}
    sources: list[str] = _stream_sources.get()
    counter = _agent_stats()
    async with _agent_client_started_early(options) as client_ready:
        query, pre_slugs = await _compose_turn_prompt(user_id, text)
        # Seed the inbox source sink with the deterministic pre-retrieval so the
        # turn is recorded as grounded even if the model adds no search_vault
        # calls; the endpoint dedupes before writing.
        sources.extend(pre_slugs)
        # Retrieval is done; tell the endpoint generation starts (a progress
        # marker, never answer text). Same moment as before the early start.
        yield ("stage", STAGE_GENERATING)

        client = await client_ready()
        await client.query(query)
        async for item in _walk_stream(
            _sniff_session(client.receive_response(), captured), sources, counter
        ):
            yield item
    if captured.get("sid"):
        _store_session(user_id, captured["sid"])
    perf_count("agent_roundtrips", counter.get("roundtrips", 0))


async def _gate_and_guard(
    reply_text: str,
    *,
    sources: list,
    user_id: str,
    thread_id: str,
    language_code: str | None,
    persist: bool = True,
) -> str:
    """Run the grounding gate and the coaching-topic guard concurrently.

    The topic guard inspects the ORIGINAL drafted reply; if it blocks (off-topic
    or a file offer) its localized redirect wins and the grounding result is
    discarded — off-topic content must not be shown even if it were grounded.
    Otherwise the grounding-gated text is returned. Both are full `claude -p`
    calls, so running them concurrently keeps the added latency at
    max(gate, guard) rather than their sum. Both default OFF, in which case each
    returns its input unchanged and this collapses to prior behaviour.
    """
    gated, guarded = await asyncio.gather(
        asyncio.to_thread(
            maybe_gate, reply_text, sources=sources, user_id=user_id,
            thread_id=thread_id, persist=persist,
        ),
        asyncio.to_thread(maybe_guard, reply_text, language_code=language_code),
    )
    if guarded != reply_text:  # guard blocked → redirect supersedes the gate
        return guarded
    return gated


@app.post("/turn", response_model=Reply)
async def turn(t: Turn, background: BackgroundTasks) -> Reply:
    # The user is here: a running outreach of theirs gives way at once.
    _yield_outreach(t.user_id, "a turn of this user arrived")
    hit = check_message(t.text)
    if hit is not None:
        return Reply(reply=hit.canned_reply, crisis=True)
    message = _message(t, _now())

    # One turn of a user at a time (`_user_turns`). The wait for the lock has
    # its own bound; the turn's budget starts once it holds the lock.
    try:
        async with asyncio.timeout(_lock_wait_s()):
            hold = await _user_turns.acquire(
                t.user_id, _yielding(t.user_id, "a turn of this user arrived"))
    except TimeoutError:
        log.error("turn of user %s waited %.0fs for the previous turn; giving up",
                  t.user_id, _lock_wait_s())
        _take_message(t.user_id, message)
        return Reply(reply=conn_trouble_reply(t.language_code), crisis=False)
    deadline = asyncio.get_running_loop().time() + _stream_budget_s()
    try:
        reply, memory_task = await _turn_locked(t, deadline, message)
    finally:
        # Released once the session and the inbox entry are done (or the turn
        # failed); the memory write runs on without the lock.
        hold.release()
    if memory_task is not None:
        # The response waits for the write after it is sent, as before.
        background.add_task(_join_quietly, memory_task)
    return reply


async def _turn_locked(
    t: Turn, deadline: float, message: _UserMessage
) -> Tuple[Reply, asyncio.Task | None]:
    """/turn once it holds its user's lock. Returns the reply and the detached
    memory write, if one was started."""
    is_test = t.channel == "test"
    thread_id = _grounding_thread(t.user_id)
    earlier = _take_message(t.user_id, message)
    # Stream 2: match the incoming text against this thread's open validations
    # (questions the coach previously asked / reads it stated). Confirmations and
    # corrections are logged to the corpus and close their items. No-op when the
    # gate flag is off; failures are swallowed inside. Skipped entirely for
    # synthetic test turns — fabricated confirmations/corrections must never
    # enter the calibration corpus. R5: it's bookkeeping, so run it CONCURRENTLY
    # with generation (a worker thread) instead of serially before it, and join it
    # only just before the gate (which touches the same validations store).
    detect_task = None
    if not is_test:
        detect_task = asyncio.create_task(
            asyncio.to_thread(
                detect_validation_signals, t.text, thread_id=thread_id, user_id=t.user_id
            )
        )

    slug_text_token = _turn_slug_text.set({})
    doctrine_token = _turn_doctrine.set(())
    memory_token = _turn_memory_text.set("")
    stats: dict = {}
    stats_token = _turn_agent_stats.set(stats)
    try:
        with perf_step("turn_total", gate=gate_enabled()) as total_fields:
            try:
                with perf_step("agent_total") as agent_fields:
                    # asyncio.timeout_at, NOT wait_for: wait_for runs the
                    # coroutine in its own Task, whose context COPY would swallow
                    # the doctrine/memory ContextVars _compose_turn_prompt sets
                    # for the grounding gate. timeout_at() stays in this task's
                    # context. The deadline is the turn's budget, counted from
                    # when it took the user's lock.
                    try:
                        async with asyncio.timeout_at(deadline):
                            reply_text, sources = await _chat_with_agent(t.user_id, t.text)
                    finally:
                        agent_fields.update(_stats_fields(stats))
                        total_fields.update(_stats_fields(stats))
            except TimeoutError:
                # Generation blew the budget (unreachable API → SDK retry storm,
                # or a genuine hang). Answer honestly NOW, before the bot's read
                # deadline turns this into a "Still with you" mystery.
                log.error("turn budget exceeded (%.0fs); failing fast", _stream_budget_s())
                if detect_task:
                    detect_task.cancel()
                return Reply(reply=conn_trouble_reply(t.language_code), crisis=False), None
            if is_api_error_reply(reply_text):
                # The draft IS a CLI API error, not coaching content. It must not
                # reach the gate/guard (two more doomed LLM calls), the inbox, or
                # the user (2026-07-04 outage).
                log.error("agent draft is an API error; failing fast: %s", reply_text[:200])
                if detect_task:
                    detect_task.cancel()
                return Reply(reply=conn_trouble_reply(t.language_code), crisis=False), None
            if stats.get("max_turns"):
                if not reply_text.strip():
                    # Stopped at the round-trip bound with no text at all:
                    # nothing to answer with (the canned reply, as a failure).
                    log.error("agent hit max_turns (%d) with no text; failing fast",
                              _agent_max_turns())
                    if detect_task:
                        detect_task.cancel()
                    return Reply(reply=conn_trouble_reply(t.language_code), crisis=False), None
                # The text produced so far is the answer; it goes on as usual.
                log.warning("agent hit max_turns (%d); answering with the text so far",
                            _agent_max_turns())
            # Join validation-detect before the gate: both touch the pending
            # validations store for this thread, so they must not write it
            # concurrently. Generation dominates, so this await is effectively free.
            if detect_task:
                await detect_task
            # Gate before persisting: when ON the gated text IS the reply (demotions
            # change content), so inbox and client must both see it. Footer stays last.
            with perf_step("gate_judge"):
                reply_text = await _gate_and_guard(
                    reply_text,
                    sources=_slugs_to_sources(sources, t.text, earlier, message),
                    user_id=t.user_id,
                    thread_id=thread_id,
                    language_code=t.language_code,
                    persist=not is_test,  # gate runs; corpus/validation writes don't
                )
    finally:
        _turn_slug_text.reset(slug_text_token)
        _turn_doctrine.reset(doctrine_token)
        _turn_memory_text.reset(memory_token)
        _turn_agent_stats.reset(stats_token)
    # Synthetic test turns never touch the vault inbox (no KB / pipeline feed).
    if t.channel != "test":
        inbox_root = Path(os.environ.get("COACH_INBOX_ROOT", "/vault/_inbox"))
        write_inbox_entry(
            inbox_root=inbox_root,
            user_id=t.user_id,
            user_text=t.text,
            assistant_text=reply_text,
            retrieved_sources=sources,
        )
    # Conversation-only memory: persist the user's OWN words (mem0 extracts
    # durable facts). Gate-on only; swallows failures inside. R3: a worker thread
    # off the reply path, so it never sits on the user's critical path, and it
    # runs on after the caller releases the user's lock.
    memory_task = None
    if gate_enabled():
        memory_task = _start_memory_write(t.user_id, t.text)
    # Inbox keeps the clean reply; the client gets the debug canary appended.
    return Reply(reply=reply_text + _debug_sources_footer(sources), crisis=False), memory_task


@app.post("/turn/stream")
async def turn_stream(t: Turn) -> StreamingResponse:
    """Stream a coaching turn as newline-delimited JSON (NDJSON):

        {"stage": "<name>"}\n            (progress: retrieving, generating,
                                          checking; repeated as keep-alive)
        {"thinking": "<text chunk>"}\n   (zero or more — live rationale)
        {"delta": "<text chunk>"}\n      (zero or more — the answer)
        {"done": true, "crisis": <bool>[, "error": "<cause>"]}\n
                                         (last line of every turn that ends
                                          normally or with a caught failure)

    The protocol, per case and with an example stream, is in
    services/coach/README.md. The body runs as a task of its own
    (`_run_stream_body`): a client that goes away stops the sending, not the
    turn. One turn per user at a time (`_user_turns`): a turn waits, sending
    retrieving keep-alives, until the user's previous turn has finished. A
    running outreach of the user is cancelled instead of waited for.

    The 'story' UX (2026-07-04 review, R7): the model's reasoning streams live as
    ``thinking`` chunks within a few seconds, so the user watches the coach think
    instead of staring at silence for the whole turn; the vetted answer then
    arrives as ``delta`` — buffered and gated in prod, so what the user reads as
    "the answer" is never an un-gated draft that later gets swapped.

    A crisis pre-filter hit short-circuits to a single canned delta + the done
    line with crisis=true.
    """
    # The user is here: a running outreach of theirs gives way at once.
    _yield_outreach(t.user_id, "a turn of this user arrived")
    inbox_root = Path(os.environ.get("COACH_INBOX_ROOT", "/vault/_inbox"))
    stage = _StageState()

    def _fail(ch: _LineChannel, failure: str) -> None:
        # Every caught failure ends the same way: canned delta, done with error.
        stage.current = None
        log.error("stream turn failed fast (%s) for user %s", failure, t.user_id)
        ch.emit(json.dumps({"delta": conn_trouble_reply(t.language_code)}) + "\n")
        ch.emit(json.dumps({"done": True, "crisis": False, "error": failure}) + "\n")

    async def _body(ch: _LineChannel) -> None:
        hit = check_message(t.text)
        if hit is not None:
            ch.emit(json.dumps({"delta": hit.canned_reply}) + "\n")
            ch.emit(json.dumps({"done": True, "crisis": True}) + "\n")
            return

        message = _message(t, _now())
        # First line of every non-crisis turn, handed to the server before any
        # retrieval work starts, and before waiting for the user's previous turn.
        ch.emit(stage.start(STAGE_RETRIEVING))
        await ch.sent()
        # One turn of a user at a time (`_user_turns`). The wait has its own
        # bound and does not draw on the turn's budget, which starts once the
        # turn holds the lock; retrieving is kept alive while it lasts. A turn
        # whose client leaves before it holds the lock is dropped.
        wait_until = asyncio.get_running_loop().time() + _lock_wait_s()
        stage.waiting = True
        try:
            hold = await _acquire_unless_gone(
                t.user_id, ch, wait_until,
                _yielding(t.user_id, "a turn of this user arrived"))
        finally:
            stage.waiting = False
        if hold is None or hold is _GONE:
            _take_message(t.user_id, message)
        if hold is None:  # the wait for the lock ran out
            _fail(ch, "budget_exceeded")
            return
        if hold is _GONE:
            log.info("stream turn dropped: client of user %s left before it started", t.user_id)
            return
        deadline = asyncio.get_running_loop().time() + _stream_budget_s()
        try:
            await _locked(ch, deadline, message)
        finally:
            # Released once the session and the inbox entry are done (or the
            # turn failed); the memory write runs on without the lock.
            hold.release()

    async def _locked(ch: _LineChannel, deadline: float, message: _UserMessage) -> None:
        """The turn once it holds its user's lock."""
        is_test = t.channel == "test"
        thread_id = _grounding_thread(t.user_id)
        earlier = _take_message(t.user_id, message)
        # Stream 2: incoming text vs this thread's open validations (see /turn).
        # R5: bookkeeping → run concurrently with generation, join before the gate.
        detect_task = None
        if not is_test:
            detect_task = asyncio.create_task(
                asyncio.to_thread(
                    detect_validation_signals, t.text, thread_id=thread_id, user_id=t.user_id
                )
            )

        # Fresh per-stream source sink isolated to this task's context.
        sources: list[str] = []
        token = _stream_sources.set(sources)
        stats: dict = {}
        stats_token = _turn_agent_stats.set(stats)
        slug_text_token = _turn_slug_text.set({})
        doctrine_token = _turn_doctrine.set(())
        memory_token = _turn_memory_text.set("")
        chunks: list[str] = []
        failure: str | None = None
        rationale_on = _rationale_enabled()
        san = _RationaleSanitizer()
        # When the gate OR the topic guard is ON we cannot un-send streamed answer
        # tokens (either may rewrite/replace the reply), so we buffer the whole
        # draft, post-process it, then emit it as a single answer delta (draft ->
        # gate+guard -> send). The rationale (thinking) channel streams live in
        # BOTH modes — it is the model's reasoning, never the vetted reply, so it is
        # never gated and never buffered. When both gate+guard OFF, the answer also
        # streams live token by token (legacy behaviour).
        buffered = gate_enabled() or guard_enabled()
        try:
            try:
                # Generation time only: lines are queued for the response without
                # waiting for the client, so a slow reader never stretches it and
                # the budget's cancellation always lands inside this block. The
                # deadline is the turn's budget, counted from when it took the
                # user's lock.
                with perf_step("agent_stream", gate=buffered) as stream_fields:
                    try:
                        async with asyncio.timeout_at(deadline):
                            # Closed here when the loop ends early (break), so
                            # its agent client is closed in this task, at once.
                            async with _closing(_stream_agent(t.user_id, t.text)) as items:
                                async for item in items:
                                    if isinstance(item, tuple) and item and item[0] == "stage":
                                        if item[1] == STAGE_GENERATING:
                                            line = stage.start(STAGE_GENERATING)
                                            if line:
                                                ch.emit(line)
                                        continue
                                    # A streamer that sends no marker still gets the
                                    # generating line ahead of its first output.
                                    line = stage.start(STAGE_GENERATING)
                                    if line:
                                        ch.emit(line)
                                    if isinstance(item, tuple) and item and item[0] == "thinking":
                                        if rationale_on:
                                            safe = san.feed(item[1])
                                            if safe:
                                                ch.emit(json.dumps({"thinking": safe}) + "\n")
                                        continue
                                    delta = item  # bare str => answer text
                                    if is_api_error_reply(delta):
                                        # The CLI emitted its API-error text as the reply
                                        # (unreachable API). Never show or gate it.
                                        failure = "api_unreachable"
                                        break
                                    chunks.append(delta)
                                    if not buffered:
                                        ch.emit(json.dumps({"delta": delta}) + "\n")
                    finally:
                        stream_fields.update(_stats_fields(stats))
            except TimeoutError:
                # Generation blew COACH_STREAM_BUDGET_S (SDK retry storm against
                # a dead API, or a hang). Fail honestly before the bot's read
                # deadline turns this into a "Still with you" mystery.
                failure = "budget_exceeded"
            except Exception:  # the turn must still end with a done line
                # The agent failed: the CLI did not start (e.g. it rejected an
                # option such as --thinking-display: ClaudeSDKError), exited
                # with an error, sent bad JSON, or never answered the SDK's
                # initialize (a plain Exception from the SDK). End like every
                # other caught failure instead of cutting the stream without a
                # done line; the traceback goes to the log.
                log.exception("agent failed on stream turn")
                failure = "agent_failed"
            finally:
                _stream_sources.reset(token)
                _turn_agent_stats.reset(stats_token)

            # Belt & braces: a multi-chunk draft that assembles into an API error.
            if failure is None and is_api_error_reply("".join(chunks)):
                failure = "api_unreachable"

            if failure is None and stats.get("max_turns"):
                if not "".join(chunks).strip():
                    # Stopped at the round-trip bound with no text at all.
                    failure = "max_turns"
                else:
                    # The text produced so far is the answer; it goes on as usual.
                    log.warning("agent hit max_turns (%d) on stream turn; answering "
                                "with the text so far", _agent_max_turns())

            if failure is not None:
                if detect_task:
                    detect_task.cancel()
                # No gate/guard (doomed LLM calls on error text), no memory write,
                # no inbox entry — an error turn is not a coaching turn.
                _fail(ch, failure)
                return

            # Rationale done → flush any held-back tail before the answer arrives.
            if rationale_on:
                tail = san.flush()
                if tail:
                    ch.emit(json.dumps({"thinking": tail}) + "\n")

            if buffered:
                # Gate and/or guard will run. An agent that produced nothing still
                # passed through generating, so keep the order.
                for name in (STAGE_GENERATING, STAGE_CHECKING):
                    line = stage.start(name)
                    if line:
                        ch.emit(line)
            else:
                stage.current = None

            # Join validation-detect before touching the pending-validations store
            # in the gate (they must not write it concurrently). Always awaited —
            # even gate-off, where it's a fast no-op — so no task is left dangling.
            if detect_task:
                await detect_task

            merged = _merge_sources(sources)
            final_text = "".join(chunks)
            if buffered:
                with perf_step("gate_judge"):
                    final_text = await _gate_and_guard(
                        final_text,
                        sources=_slugs_to_sources(merged, t.text, earlier, message),
                        user_id=t.user_id,
                        thread_id=thread_id,
                        language_code=t.language_code,
                        persist=not is_test,  # gate runs; corpus writes don't
                    )
                stage.current = None
                ch.emit(json.dumps({"delta": final_text}) + "\n")
            # Conversation-only memory: persist the user's OWN words. R3: detached
            # off the reply path so the `done` line (and the bot's finalize) never
            # waits on the ~6s mem0 extraction, and it runs on after the lock is
            # released. Gate-on only; swallows failures.
            if gate_enabled() and not is_test:
                _start_memory_write(t.user_id, t.text)
        finally:
            _turn_slug_text.reset(slug_text_token)
            _turn_doctrine.reset(doctrine_token)
            _turn_memory_text.reset(memory_token)
        if t.channel != "test":  # synthetic turns never feed the inbox / KB
            write_inbox_entry(
                inbox_root=inbox_root,
                user_id=t.user_id,
                user_text=t.text,
                assistant_text=final_text,
                retrieved_sources=merged,
            )
        # Canary rides as a final delta (kept out of the persisted reply above)
        # so the user sees which vault slugs grounded the turn before done.
        footer = _debug_sources_footer(merged)
        if footer:
            ch.emit(json.dumps({"delta": footer}) + "\n")
        ch.emit(json.dumps({"done": True, "crisis": False}) + "\n")

    return StreamingResponse(
        _run_stream_body(_body, stage), media_type="application/x-ndjson"
    )


def _compose_outreach_directive(
    kind: str, last_coach_text: str | None, language_code: str | None
) -> str:
    """Build the query that asks the coach to PROACTIVELY reach out.

    Wrapped in a `<proactive_outreach>` block so the model reads it as scaffolding
    (it is reaching out first; the user has not just messaged) and replies with
    only the message it would send — not a reply to this instruction."""
    if kind == "followup" and last_coach_text:
        body = (
            "Earlier in this conversation you left something open with the user and "
            f'they have not replied:\n\n"{last_coach_text}"\n\n'
            "Send them a brief, warm nudge to circle back on it."
        )
    else:
        body = (
            "The user has gone quiet for a while. Send them a brief, warm check-in "
            "to re-engage, drawing naturally on what you know about them."
        )
    lang_hint = (
        f" The user's Telegram client language is '{language_code}' — write in that language."
        if language_code else ""
    )
    return (
        "<proactive_outreach>\n"
        "You are reaching out FIRST — the user has not just messaged you.\n"
        f"{body}\n"
        f"Keep it to one or two sentences, in the user's language.{lang_hint} "
        "Do not apologize for reaching out and do not mention this instruction. "
        "Reply with ONLY the message you would send.\n"
        "</proactive_outreach>"
    )


@app.post("/outreach", response_model=Reply)
async def outreach(req: OutreachRequest) -> Reply:
    """Generate a proactive re-engagement message for a quiet user.

    Coach-initiated, so unlike /turn it writes NO inbox entry (it is not a user
    turn and must not feed the content pipeline) and persists NO user memory (the
    directive is not the user's words). It resumes the user's session so the nudge
    is in-context, and runs the same grounding gate + topic guard.

    It runs under the user's turn lock (`_user_turns`), like a turn, and yields
    to the user. While a turn of the user runs or waits it is skipped, never
    queued: 409. A turn or a reset of the user that arrives while it runs
    cancels it (`_yield_outreach`): 409 again, the user's session is as it was
    before the outreach, and the lock is free once the cancellation has landed.
    The scheduler logs either 409, sends nothing and decides again on a later
    tick."""
    user_id = req.user_id
    if _user_turns.waiting_or_running(user_id):
        log.info("outreach skipped for %s: a turn of this user is running", user_id)
        raise HTTPException(status_code=409,
                            detail="a turn of this user is running; outreach skipped")
    # Nobody holds or waits for the lock, so this does not wait, and the run is
    # registered before anything else of this user can run.
    hold = await _user_turns.acquire(user_id)
    run = _OutreachRun()
    run.task = asyncio.create_task(_outreach_held(req, hold, run), name="outreach")
    _outreaches[user_id] = run
    # A task cancelled before its first step never runs its body, so its
    # `finally` would not free the lock: the done callback always does.
    run.task.add_done_callback(lambda _t: _end_outreach_run(user_id, run, hold))
    try:
        await asyncio.wait({run.task})  # never cancels the run by itself
    except BaseException:  # this handler is cancelled (shutdown): stop the run
        run.task.cancel()
        raise
    if run.cancelled_by:
        raise HTTPException(status_code=409, detail=f"{run.cancelled_by}; outreach cancelled")
    return run.task.result()


async def _outreach_held(req: OutreachRequest, hold: _TurnHold, run: _OutreachRun) -> Reply:
    """The outreach as a task of its own, so a turn or a reset can cancel it.
    It holds ``hold`` until it ends. Cancelled, it puts the user's session
    back as it was before (the agent may already have stored the fork's id)
    and only then releases the lock, so the next turn resumes the user's own
    session."""
    user_id = req.user_id
    session_before = _sessions.get(user_id)
    _outreach_fork.set(True)  # this task's own context
    try:
        return await _outreach_locked(req)
    except asyncio.CancelledError:
        run.cancelled_by = run.cancelled_by or "cancelled"
        raise
    finally:
        if run.cancelled_by and _sessions.get(user_id) != session_before:
            _fork_threads.pop(_sessions.get(user_id) or "", None)
            if session_before is None:
                _sessions.reset(user_id)  # what the user wrote before it stays
            else:
                _sessions.set(user_id, session_before)
        _end_outreach_run(user_id, run, hold)


def _end_outreach_run(user_id: str, run: _OutreachRun, hold: _TurnHold) -> None:
    """Unregister the outreach and free its user's lock. Called twice (end of
    the task body, then its done callback); the second call is a no-op."""
    if _outreaches.get(user_id) is run:
        del _outreaches[user_id]
    hold.release()


async def _outreach_locked(req: OutreachRequest) -> Reply:
    """/outreach once it holds its user's lock."""
    directive = _compose_outreach_directive(req.kind, req.last_coach_text, req.language_code)
    slug_text_token = _turn_slug_text.set({})
    doctrine_token = _turn_doctrine.set(())
    memory_token = _turn_memory_text.set("")
    session_before = _sessions.get(req.user_id)
    thread_before = _grounding_thread(req.user_id)
    try:
        try:
            # asyncio.timeout, not wait_for — same ContextVar reasoning as /turn.
            async with asyncio.timeout(_stream_budget_s()):
                reply_text, sources = await _chat_with_agent(req.user_id, directive)
        except TimeoutError:
            log.error("outreach budget exceeded (%.0fs); skipping outreach for %s",
                      _stream_budget_s(), req.user_id)
            raise HTTPException(status_code=503, detail="generation timed out; outreach skipped")
        fork = _sessions.get(req.user_id)
        if session_before and fork and fork != session_before:
            # The user's session is now the outreach's fork; their grounding
            # thread stays what it was (`_fork_threads`).
            _fork_threads[fork] = thread_before
            _fork_threads.pop(session_before, None)
        if is_api_error_reply(reply_text):
            # Proactive path: there is no user waiting, so the never-spam answer
            # to a dead API is to send NOTHING. 503 tells the scheduler to skip.
            log.error("outreach draft is an API error; skipping outreach for %s", req.user_id)
            raise HTTPException(status_code=503, detail="api unreachable; outreach skipped")
        reply_text = await _gate_and_guard(
            reply_text,
            # No user_text: the directive is service text and quotes the coach. No
            # earlier messages either: a known limit, see docs/os/decisions.md.
            sources=_slugs_to_sources(sources),
            user_id=req.user_id,
            thread_id=_grounding_thread(req.user_id),
            language_code=req.language_code,
        )
    finally:
        _turn_slug_text.reset(slug_text_token)
        _turn_doctrine.reset(doctrine_token)
        _turn_memory_text.reset(memory_token)
    return Reply(reply=reply_text, crisis=False)


@app.post("/reset")
async def reset(t: ResetRequest) -> dict:
    """Start a user over (the bot's /restart command): drop their agent session
    so the next turn is a fresh thread, and wipe their mem0 facts so the coach no
    longer remembers them. Conversation-log clearing happens bot-side. The vault
    inbox is intentionally NOT touched (it feeds the content pipeline).

    The reset runs under the user's turn lock, so it never lands mid-turn. It
    never makes the caller wait for a turn: the Telegram bot awaits this call
    inline and handles updates one at a time, so a wait here would stall every
    user. With nothing of the user running (no turn, outreach or memory write)
    it resets at once and answers ``{"status": "reset", ...}``, as before.
    Otherwise it answers at once with ``"pending": true`` and resets in the
    background (`_reset_when_free`); it has already joined the lock queue then,
    so a message sent after the reply runs after the reset. A running outreach
    of the user is cancelled first (`_yield_outreach`): it is never delivered
    after the reset."""
    user_id = t.user_id
    _yield_outreach(user_id, "this user was reset")
    if _user_turns.waiting_or_running(user_id) or user_id in _memory_writes:
        _detach(_reset_when_free(user_id), "reset")
        await asyncio.sleep(0)  # the reset takes its place in the lock queue
        return {"status": "reset", "user_id": user_id, "pending": True}
    # Nobody holds or waits for the lock, so this does not wait.
    hold = await _user_turns.acquire(user_id)
    try:
        await _reset_now(user_id)
    finally:
        hold.release()
    return {"status": "reset", "user_id": user_id}


async def _reset_now(user_id: str) -> None:
    _fork_threads.pop(_sessions.get(user_id) or "", None)
    _drop_session(user_id)
    await asyncio.to_thread(delete_user_memory, user_id)


async def _reset_when_free(user_id: str) -> None:
    """A reset requested while the user had a turn running or waiting, or a
    memory write in flight: wait for the lock (the turns queued before it) and
    for the memory write, at most RESET_WAIT_S in all, then reset under the lock.
    Past the bound it resets anyway, without the lock (logged)."""
    deadline = asyncio.get_running_loop().time() + RESET_WAIT_S
    hold: _TurnHold | None = None
    try:
        async with asyncio.timeout_at(deadline):
            hold = await _user_turns.acquire(
                user_id, _yielding(user_id, "this user was reset"))
            pending = _memory_writes.get(user_id)
            if pending is not None:
                await asyncio.wait({pending})  # never cancels the write
    except TimeoutError:
        log.warning("reset of user %s waited %.0fs for the running turn; resetting anyway",
                    user_id, RESET_WAIT_S)
    try:
        await _reset_now(user_id)
    except Exception:  # noqa: BLE001 - detached: log, never raise into the loop
        log.exception("background reset of user %s failed", user_id)
    finally:
        if hold is not None:
            hold.release()


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "version": os.environ.get("COACH_VERSION") or "dev"}


# Deep health (2026-07-01→04 outage): the container's pinned DNS upstream died
# while the shallow /health kept saying ok. These checks run from INSIDE the
# container — exactly where the failure lived — so the host watchdog heals on
# effect, not guesswork. Helpers never raise; any exception reads as False.
_API_HOST = "api.anthropic.com"


def _check_api_dns() -> bool:
    """Can this container resolve the Anthropic API host right now?"""
    try:
        socket.getaddrinfo(_API_HOST, 443)
        return True
    except OSError:
        return False


def _check_mem0() -> bool:
    """Is the mem0 shim answering its liveness endpoint?"""
    try:
        import httpx

        base = os.environ.get("MEM0_API_URL", "http://mem0-api:8000").rstrip("/")
        return httpx.get(f"{base}/health", timeout=5.0).status_code == 200
    except Exception:  # noqa: BLE001 - a health check must never raise
        return False


@app.get("/health/deep")
def health_deep() -> JSONResponse:
    checks = {"api_dns": _check_api_dns(), "mem0": _check_mem0()}
    ok = all(checks.values())
    return JSONResponse(
        status_code=200 if ok else 503,
        content={"status": "ok" if ok else "degraded", "checks": checks},
    )

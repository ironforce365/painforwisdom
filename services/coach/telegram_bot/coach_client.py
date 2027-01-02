"""HTTP client → coach agent service."""
from __future__ import annotations
import json
import os
import socket
import threading
import time
from datetime import datetime
from typing import Iterator

import httpx

from telegram_bot import metrics

# A full coaching turn (vault RAG + memory search + multi-step agent loop) runs
# ~56s on a healthy system. The previous 60s flat timeout left only ~4s of
# margin, so normal variance crossed it and the bot reported a false "down"
# (incident 2026-06-03). Split the budget: a generous *read* deadline that
# clears worst-case turn latency, but a tight *connect* deadline so a genuinely
# unreachable agent still fails fast instead of hanging for the full read window.
# Read = 240s: the agent now enforces its OWN budgets (COACH_STREAM_BUDGET_S=150
# generation + ≤60s gate/guard, 2026-07-04 outage) and answers honestly within
# ~215s worst-case, so this deadline is the last resort — every degraded turn
# used to cross the old 180s and read as "Still with you".
DEFAULT_TIMEOUT = httpx.Timeout(connect=10.0, read=240.0, write=10.0, pool=10.0)

# Wall-clock limit on a whole streamed turn. /turn/stream now sends {"stage": ...}
# lines, repeated every 15s as keep-alives while the coach generates or checks.
# Each line resets the per-read timeout above, so on its own that timeout no
# longer bounds a turn. This limit restores the old user-visible behaviour: past
# 240s from the start of the turn, whatever lines arrive, the turn ends as a read
# timeout ("Still with you"). Enforced by stream_turn (a timer that closes the
# stream at the limit, independent of lines) and by its caller in bot.py (strict
# deadline, independent of lines).
TURN_LIMIT_S = 240.0


class TurnTimeout(httpx.ReadTimeout):
    """The whole streamed turn ran past its wall-clock limit. A ReadTimeout
    subclass, so every caller treats it exactly like a read timeout."""

    def __init__(self, limit_s: float):
        super().__init__(f"coach turn exceeded the {limit_s:g}s wall-clock limit")

class OutreachSkipped(Exception):
    """The coach answered /outreach with 409: a turn or a reset of the user was
    running, waiting or arrived meanwhile, so no nudge was generated (or the
    one being generated was cancelled). Nothing is down; the scheduler decides
    again on a later tick."""


# User-facing replies for the two failure classes the bot must tell apart.
TIMEOUT_REPLY = "Still with you — this one's taking longer than usual. Give me a moment and resend if you don't hear back."
DOWN_REPLY = "Coach is down. Try again in a minute."


def coach_error_reply(exc: Exception) -> str:
    """Map a turn() failure to the message the user should see.

    A ReadTimeout means the agent received the request and is still working —
    not an outage. ConnectTimeout/ConnectError (and anything else) mean the
    agent was unreachable or genuinely broken → the real "down" message.
    """
    if isinstance(exc, (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout)):
        return TIMEOUT_REPLY
    return DOWN_REPLY


# The `error` field of the stream's done line (README "Turn protocol") mapped to a
# metrics outcome. The coach caught the failure and sent its canned reply, so the
# user got text, but the turn did not succeed. budget_exceeded is the coach's own
# 150s budget firing (slow, not broken) -> "timeout"; the rest are a coach that
# could not answer -> "down". An error value not listed here is also "down".
DONE_ERROR_OUTCOMES = {
    "budget_exceeded": "timeout",
    "api_unreachable": "down",
    "agent_failed": "down",
}


def done_error_outcome(error) -> str:
    """Metrics outcome of a turn whose done line carried `error`: "ok" when it
    carried none, else the mapping above ("down" for an unknown value)."""
    if not error:
        return "ok"
    return DONE_ERROR_OUTCOMES.get(error, "down")


def auth_headers(token: str | None = None) -> dict[str, str]:
    """`Authorization: Bearer <COACH_API_TOKEN>` for calls to the agent (agent/auth.py).
    Empty when no token is configured (the agent then only answers if it runs
    with COACH_API_ALLOW_OPEN=1)."""
    token = (os.environ.get("COACH_API_TOKEN", "") if token is None else token).strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


def _turn_body(user_id: str, text: str, language_code: str | None,
               sent_at: datetime | None, **more) -> dict:
    """The JSON body of a turn. ``sent_at``, when the user sent the message, is left out when
    it is not known: the agent then takes no day from the time the message came in."""
    body = {"user_id": user_id, "text": text, "language_code": language_code, **more}
    if sent_at is not None:
        body["sent_at"] = sent_at.isoformat()
    return body


class CoachClient:
    def __init__(self, base_url: str, timeout: httpx.Timeout | float | None = None,
                 token: str | None = None, turn_limit_s: float = TURN_LIMIT_S):
        self.timeout = DEFAULT_TIMEOUT if timeout is None else timeout
        self.turn_limit_s = turn_limit_s
        # Token defaults to COACH_API_TOKEN; sent on every request.
        self._client = httpx.Client(base_url=base_url, timeout=self.timeout,
                                    headers=auth_headers(token))

    def turn(self, user_id: str, text: str, language_code: str | None = None,
             channel: str = "live", *, sent_at: datetime | None = None) -> dict:
        # Time the turn for p95 monitoring. Classify the exit: "ok" on success,
        # "timeout" for httpx read/write/pool timeouts (agent alive but slow),
        # "down" for anything else (unreachable/broken), then re-raise so caller
        # behaviour is unchanged. channel="test" (synthetic harness) skips the inbox.
        start = time.monotonic()
        try:
            r = self._client.post(
                "/turn",
                json=_turn_body(user_id, text, language_code, sent_at, channel=channel),
            )
            r.raise_for_status()
            result = r.json()
        except (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout):
            metrics.record(time.monotonic() - start, "timeout")
            raise
        except Exception:
            metrics.record(time.monotonic() - start, "down")
            raise
        metrics.record(time.monotonic() - start, "ok")
        return result

    def reset(self, user_id: str) -> dict:
        """Ask the agent to start this user over: drop their session + mem0
        facts (the bot's /restart command). Short timeout — it's a cheap call."""
        r = self._client.post("/reset", json={"user_id": user_id})
        r.raise_for_status()
        return r.json()

    def outreach(
        self,
        user_id: str,
        *,
        kind: str = "inactivity",
        language_code: str | None = None,
        last_coach_text: str | None = None,
    ) -> dict:
        """Ask the agent to compose a proactive re-engagement message for a quiet
        user (the scheduler's outreach job). Coach-initiated — the agent writes no
        inbox entry and consumes no quota."""
        r = self._client.post(
            "/outreach",
            json={
                "user_id": user_id,
                "kind": kind,
                "language_code": language_code,
                "last_coach_text": last_coach_text,
            },
        )
        if r.status_code == 409:
            try:
                detail = r.json().get("detail", "")
            except ValueError:
                detail = r.text
            raise OutreachSkipped(detail)
        r.raise_for_status()
        return r.json()

    def stream_turn(
        self, user_id: str, text: str, language_code: str | None = None,
        *, sent_at: datetime | None = None,
        record_metrics: bool = True, report_error: bool = False,
    ) -> Iterator:
        """Stream a coaching turn from /turn/stream. Parses the NDJSON protocol —
        one JSON object per line — and yields, in order, until the terminal
        `{"done": true, ...}` line:

        - `("thinking", <text>)` for a live rationale chunk (`{"thinking": ...}`)
        - a bare `<str>` for an answer chunk (`{"delta": ...}`)

        Bare-str answers keep the pre-existing contract (and every test stub that
        yields plain strings) valid; the thinking tuples are additive. Any other
        line (`{"stage": ...}` progress and keep-alives) is skipped.

        Once `turn_limit_s` has passed since the turn started, the turn ends with
        TurnTimeout (a ReadTimeout): a timer closes the stream at the limit, so a
        read blocked on a stalled stream returns at once instead of waiting for
        the next line; a line read past the limit raises it too.

        No single ~56s request is held open beyond the read deadline because chunks
        flush incrementally; iteration ends at `done`.

        Instrumented for p95 monitoring the same way as turn(): the clock spans
        the whole stream, recording "ok" once the stream completes, "timeout" on
        httpx read/write/pool timeouts (the turn limit included), "down" on
        anything else, then re-raising. Exactly one record per turn: a caller that
        abandons the generator after the limit (closes it, or throws TurnTimeout
        into it) still gets the turn recorded as a timeout.

        A done line with an ``error`` field (the coach caught a failure and sent
        its canned reply as the answer) records ``done_error_outcome(error)``
        instead of "ok": "timeout" for budget_exceeded, "down" otherwise.

        ``record_metrics=False`` records nothing: the caller owns the turn's
        record. bot.py does that, because a turn can still fail after the stream
        ended (a Telegram edit raising, for example).

        ``report_error=True`` yields one last ``("error", <cause>)`` item when the
        done line carries an error, so a caller that owns the record can classify
        the turn. Off by default: the yielded items are otherwise unchanged.
        """
        start = time.monotonic()
        limit_hit = threading.Event()
        recorded = False
        done_error = None

        def _record(outcome: str) -> None:
            nonlocal recorded
            if record_metrics and not recorded:
                recorded = True
                metrics.record(time.monotonic() - start, outcome)

        timer: threading.Timer | None = None
        try:
            with self._client.stream(
                "POST",
                "/turn/stream",
                json=_turn_body(user_id, text, language_code, sent_at),
            ) as r:
                r.raise_for_status()
                remaining = max(0.0, self.turn_limit_s - (time.monotonic() - start))
                timer = threading.Timer(remaining, _abort_stream, args=(r, limit_hit))
                timer.daemon = True
                timer.start()
                done = False
                try:
                    for line in r.iter_lines():
                        if limit_hit.is_set() or time.monotonic() - start >= self.turn_limit_s:
                            raise TurnTimeout(self.turn_limit_s)
                        if not line.strip():
                            continue
                        obj = json.loads(line)
                        if obj.get("done"):
                            done = True
                            done_error = obj.get("error")
                            break
                        if "thinking" in obj:
                            yield ("thinking", obj["thinking"])
                        elif "delta" in obj:
                            yield obj["delta"]
                except TurnTimeout:
                    raise
                except Exception as exc:
                    # The timer closed the stream under the read: whatever the
                    # read raised, the turn ended at its limit.
                    if limit_hit.is_set():
                        raise TurnTimeout(self.turn_limit_s) from exc
                    raise
                if not done and limit_hit.is_set():
                    # The close ended the body as a clean EOF.
                    raise TurnTimeout(self.turn_limit_s)
                if done_error and report_error:
                    yield ("error", done_error)
        except (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout):
            _record("timeout")
            raise
        except GeneratorExit:
            # The caller stopped reading. Past the limit that is a timed-out turn
            # (bot.py gives up at its own deadline); before it, no outcome.
            if limit_hit.is_set() or time.monotonic() - start >= self.turn_limit_s:
                _record("timeout")
            raise
        except Exception:
            _record("down")
            raise
        finally:
            if timer is not None:
                timer.cancel()
        _record(done_error_outcome(done_error))


def _abort_stream(response: httpx.Response, limit_hit: threading.Event) -> None:
    """Turn-limit timer: mark the turn as over its limit and close the stream so
    a reader blocked on it returns now. Shut the socket down first: closing a
    socket does not wake a recv() blocked on it in another thread, a shutdown
    does. Never raises (it runs on the timer thread)."""
    limit_hit.set()
    try:
        network_stream = response.extensions.get("network_stream")
        sock = network_stream.get_extra_info("socket") if network_stream is not None else None
        if sock is not None:
            sock.shutdown(socket.SHUT_RDWR)
    except Exception:
        pass
    try:
        response.close()
    except Exception:
        pass

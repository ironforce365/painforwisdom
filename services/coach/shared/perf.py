"""Lightweight per-step timing for the coach turn pipeline.

Why: since the grounding gate went on (v0.1.5+), a `/turn` does several
synchronous LLM-bound steps (doctrine retrieve, mem0 read, agent answer, claim
judge, mem0 write). To know which one to optimise we measure each, rather than
guess. `perf_step` brackets a block and emits ONE structured line per step to
the `coach.perf` logger (stdout → `docker logs coach-coach-agent`):

    perf step=gate_judge ms=18342 gate=True

Design constraints:
- Zero external deps (stdlib only) — safe to import from both `agent` and `eval`.
- Always-on and cheap (a monotonic clock read + one log line per step).
- Never breaks a turn: the wrapped body's exception propagates, but only AFTER
  the timing line is emitted, and the logging itself can never raise.
"""
from __future__ import annotations

import logging
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar

_LOG = logging.getLogger("coach.perf")

# Fields that code running INSIDE an open step adds to that step's line (see
# perf_annotate). A tuple stack of dicts, one per open perf_step in this context.
# asyncio.to_thread copies the context, so a worker thread sees the same dict
# objects as the step that started it and its additions reach that step's line.
_OPEN_STEPS: ContextVar[tuple] = ContextVar("coach_perf_open_steps", default=())


def _ensure_handler() -> None:
    """Attach a stdout INFO handler once, so perf lines surface in container logs
    regardless of how uvicorn configured the root logger. Idempotent; own handler
    + propagate=False avoids double-emission through the root logger."""
    if _LOG.handlers:
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s %(name)s %(message)s"))
    _LOG.addHandler(handler)
    _LOG.setLevel(logging.INFO)
    _LOG.propagate = False


_ensure_handler()


@contextmanager
def perf_step(step: str, **fields):
    """Time a block and log ``perf step=<step> ms=<elapsed> [k=v ...]``.

    A sync context manager is intentional: it brackets `async with`/`await`
    bodies fine (the elapsed wall-clock includes awaited time), and stays usable
    from synchronous call sites like the gate's subprocess judge.

    Yields the ``fields`` dict so the body can add outcome fields known only at
    the end, e.g. ``chunks=<n>`` and ``error=<ExceptionClass>`` for a step that
    swallows its own failure (doctrine_retrieve). Values must be numbers or class
    names, never message content. An exception escaping the body sets ``error``
    to its class name, overriding a body-set one.
    """
    t0 = time.monotonic()
    err = ""
    added: dict = {}
    token = None
    try:
        token = _OPEN_STEPS.set(_OPEN_STEPS.get() + (added,))
    except Exception:  # bookkeeping must never break the wrapped operation
        token = None
    try:
        yield fields
    except BaseException as exc:  # record the failure, then re-raise unchanged
        err = type(exc).__name__
        raise
    finally:
        ms = int((time.monotonic() - t0) * 1000)
        if token is not None:
            try:
                _OPEN_STEPS.reset(token)
            except Exception:  # e.g. closed from another context
                pass
        line = {**fields, **added}
        if err:
            line["error"] = err
        extra = "".join(f" {k}={v}" for k, v in line.items())
        try:
            _LOG.info("perf step=%s ms=%d%s", step, ms, extra)
        except Exception:  # logging must never break the wrapped operation
            pass


def perf_annotate(**fields) -> None:
    """Add numeric fields to the innermost open ``perf_step`` line.

    Lets code deep inside a timed block (the grounding gate, inside the
    ``gate_judge`` step) put its counts on that existing line instead of a new
    one. Numbers and booleans only, never text; anything else is dropped. No
    open step → no-op. Never raises.
    """
    try:
        stack = _OPEN_STEPS.get()
        if not stack:
            return
        stack[-1].update(
            {k: v for k, v in fields.items() if isinstance(v, (int, float, bool))}
        )
    except Exception:
        pass


def perf_count(step: str, n: int, **fields) -> None:
    """Emit ``perf step=<step> n=<n> [k=v ...]`` for a non-timing metric.

    Used for the per-turn agent round-trip count (2026-07-04 review): a spike in
    ``agent_roundtrips`` is the single grep that surfaces the model re-searching
    pre-injected context or re-fetching deferred tool schemas.
    """
    extra = "".join(f" {k}={v}" for k, v in fields.items())
    try:
        _LOG.info("perf step=%s n=%s%s", step, n, extra)
    except Exception:
        pass

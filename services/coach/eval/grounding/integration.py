"""Adapter that plugs the grounding gate into the coach send-path.

Default OFF: with COACH_GROUNDING_GATE unset, the reply is returned untouched, so
the deployed coach behaves exactly as before. When ON, the gate runs, and no failure sends a
tagged claim unchecked or breaks the turn: when the judge gives no verdicts, or the gate
itself fails, the tagged claims are left out. When one of the two calls of the judge fails,
only the claims of that call are. A store that cannot be opened or written is
skipped and the reply is gated as usual.

``judge_claims`` and ``demote_to_question`` are imported as module globals so the
gate uses these references (and tests can monkeypatch them).
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
from datetime import datetime

from eval.llm import LLMError
from shared.perf import perf_annotate

from .config import load_config
from .corpus import RegressionCorpus
from .gate import run_gate, without_claims
from .judge import AllCallsFailed, judge_claims
from .rewriter import demote_to_question
from .types import Source
from .validation_detector import detect
from .validations import PendingValidations

_LOG = logging.getLogger(__name__)
_ON_VALUES = {"1", "true", "on", "yes"}

# detection outcome -> regression-corpus signal
_SIGNAL = {"confirmed": "validation", "corrected": "correction"}


def gate_enabled() -> bool:
    return os.environ.get("COACH_GROUNDING_GATE", "").strip().lower() in _ON_VALUES


def _corpus() -> RegressionCorpus:
    return RegressionCorpus(
        os.environ.get("COACH_GROUNDING_CORPUS_DIR", "/data/grounding_corpus")
    )


def _validations() -> PendingValidations:
    default = os.path.join(
        os.environ.get("COACH_GROUNDING_CORPUS_DIR", "/data/grounding_corpus"),
        "validations",
    )
    return PendingValidations(os.environ.get("COACH_VALIDATIONS_DIR", default))


def _opened(make):
    """The store, or None when it cannot be opened: bookkeeping must not stop the judge."""
    try:
        return make()
    except Exception as e:  # noqa: BLE001
        perf_annotate(store_failed=1)
        _LOG.error("cannot open a grounding store (%s)", type(e).__name__)
        return None


def _now() -> str:
    # the runtime boundary owns the clock; eval modules never invent timestamps
    return datetime.now().isoformat(timespec="seconds")


def _judge_error(e: Exception) -> str:
    """Why the judge gave no verdicts, as a fixed label. The gate_judge perf line takes only
    numbers, so it shows as ``judge_<label>=1``: a lasting failure must not look like one
    slow call. The CLI also exits with an error for an API error, so that is ``cli_exit``."""
    if isinstance(e, LLMError):
        if isinstance(e.__cause__, subprocess.TimeoutExpired):
            return "timeout"
        if isinstance(e.__cause__, OSError):
            return "cli_start"
        if isinstance(e.__cause__, json.JSONDecodeError):
            return "cli_output"
        return "cli_exit" if str(e).startswith("claude CLI exit") else "api_error"
    if isinstance(e, OSError):  # not caught by call_llm, e.g. an argument that is too long
        return "cli_start"
    return "bad_verdicts" if isinstance(e, (ValueError, LookupError, TypeError, AttributeError)) else "other"


class _JudgeFailed(Exception):
    """The judge gave no verdicts. Its text is the labels of ``_judge_error``."""


def _say_why(errors: list[Exception]) -> str:
    """Put the label of each error on the perf line; the labels for the log."""
    labels = list(dict.fromkeys(_judge_error(e) for e in errors))
    perf_annotate(**{f"judge_{why}": 1 for why in labels})
    return ", ".join(labels)


def _judge(claims, sources):
    try:
        verdicts = judge_claims(claims, sources)
    except Exception as e:
        raise _JudgeFailed(_say_why(e.errors if isinstance(e, AllCallsFailed) else [e])) from e
    failures = getattr(verdicts, "failures", ())
    if failures:  # only the label: the error of the CLI can quote the whole judge prompt
        why = _say_why([e for _, e in failures])
        _LOG.warning("one of two judge calls failed (%s); %d of %d tagged claims left out",
                     why, len(verdicts.unjudged), len(claims))
    return verdicts


def maybe_gate(
    reply: str, *, sources: list[Source], user_id: str, thread_id: str,
    persist: bool = True,
) -> str:
    """Run the grounding gate on a drafted reply.

    ``persist=False`` (synthetic test-channel turns) runs the gate identically —
    demotions and claim-tag handling included, so test replies stay
    representative — but writes nothing to the regression corpus or the pending
    validations: fabricated persona conversations must never feed the
    calibration data.

    The perf line of a failure has its own flag (``judge_<label>``, ``gate_error``,
    ``bad_tags``, ``store_failed``) and the claims left out in ``removed``. ``judge_<label>``
    is also there when only one of the two judge calls failed; ``removed`` is then smaller
    than ``claims``. ``failopen``, a
    draft sent unchecked, is always 0 now: log checks and the evaluation still read it."""
    if not gate_enabled():
        return reply
    try:
        cfg = load_config()
        result = run_gate(
            reply,
            sources,
            temperature=cfg.temperature,
            judge_fn=_judge,
            rewrite_fn=demote_to_question,
            corpus=_opened(_corpus) if persist else None,
            validations=_opened(_validations) if persist else None,
            ts=_now(),
            user_id=user_id,
            thread_id=thread_id,
        )
        perf_annotate(failopen=0)  # numbers only, on the enclosing gate_judge line
        return result.message
    except Exception as e:  # noqa: BLE001 - never let the gate break a live turn
        message, removed = without_claims(reply)
        perf_annotate(failopen=0, removed=removed)
        if isinstance(e, _JudgeFailed):
            # only the label: the error of the CLI can quote the whole judge prompt
            _LOG.warning("grounding judge failed (%s); %d tagged claims left out", e, removed)
        else:
            perf_annotate(gate_error=1)
            _LOG.exception("grounding gate failed; %d tagged claims left out", removed)
        return message


def detect_validation_signals(user_text: str, *, thread_id: str, user_id: str) -> list[dict]:
    """Match an INCOMING user turn against the thread's open validations.

    Runs before the agent (Stream 2): confirmed reads log a ``validation``
    signal, corrections log a ``correction`` signal (the lived-contradiction
    bucket, captured in the user's own words), and both close the open item.
    Unaddressed items stay open for the next turn.

    Same fail-safe contract as ``maybe_gate``: flag off or any failure → ``[]``,
    never a broken turn.
    """
    if not gate_enabled():
        return []
    try:
        store = _validations()
        opens = store.list_open(thread_id)
        if not opens:
            return []
        outcomes = detect(user_text, opens)
        by_id = {i["claim_id"]: i for i in opens}
        corpus = _corpus()
        ts = _now()
        for o in outcomes:
            if o["outcome"] not in _SIGNAL:
                continue
            item = by_id[o["claim_id"]]
            corpus.append({
                "ts": ts,
                "signal": _SIGNAL[o["outcome"]],
                "claim_id": o["claim_id"],
                "claim_text": item.get("claim_text", ""),
                "claim_type": item.get("claim_type"),
                "confidence": item.get("confidence"),
                "user_correction": o.get("correction_text", ""),
                "thread_id": thread_id,
                "user_id": user_id,
                "source": "live_validation",
            })
            store.resolve(thread_id, o["claim_id"], status=o["outcome"], ts=ts,
                          note=o.get("correction_text", ""))
        return outcomes
    except Exception:  # noqa: BLE001 - detection must never break a live turn
        _LOG.exception("validation-signal detection failed; skipping")
        return []

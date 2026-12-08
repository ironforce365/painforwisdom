"""Unit tests for shared.perf — the per-step turn timing helper.

Host-safe (stdlib only): no fastapi / claude_agent_sdk needed. We attach a
capture handler directly to the `coach.perf` logger so the assertions hold
regardless of root-logger / propagation config.
"""
import logging

import pytest

from shared.perf import perf_step


def _capture():
    """Attach a record-capturing handler to coach.perf; returns (records, detach)."""
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    log = logging.getLogger("coach.perf")
    log.addHandler(handler)
    return records, lambda: log.removeHandler(handler)


def test_perf_step_logs_step_and_ms_and_fields():
    records, detach = _capture()
    try:
        with perf_step("gate_judge", gate=True):
            pass
    finally:
        detach()
    msgs = [r.getMessage() for r in records]
    assert any("step=gate_judge" in m and "ms=" in m and "gate=True" in m for m in msgs)


def test_perf_step_emits_timing_then_reraises_on_error():
    records, detach = _capture()
    try:
        with pytest.raises(ValueError):
            with perf_step("boom"):
                raise ValueError("kaboom")
    finally:
        detach()
    msgs = [r.getMessage() for r in records]
    # The timing line is still emitted, and tagged with the exception type.
    assert any("step=boom" in m and "ms=" in m and "error=ValueError" in m for m in msgs)


def test_perf_step_logging_failure_never_breaks_body(monkeypatch):
    # Even if the logger itself raises, the wrapped body's result/exception flow
    # must be unaffected (logging is best-effort).
    import shared.perf as perf

    def _boom(*a, **k):
        raise RuntimeError("logger down")

    monkeypatch.setattr(perf._LOG, "info", _boom)
    ran = []
    with perf_step("safe"):
        ran.append(1)
    assert ran == [1]


def test_perf_step_body_can_add_outcome_fields():
    # A step that swallows its own failure (doctrine_retrieve) reports the
    # outcome through the yielded fields dict: chunks=<n> and error=<Class>.
    records, detach = _capture()
    try:
        with perf_step("doctrine_retrieve") as fields:
            fields["chunks"] = 0
            fields["error"] = "RuntimeError"
    finally:
        detach()
    msgs = [r.getMessage() for r in records]
    assert any(
        m.startswith("perf step=doctrine_retrieve ms=") and m.endswith(" chunks=0 error=RuntimeError")
        for m in msgs
    )


def test_perf_step_raised_error_overrides_body_error_once():
    records, detach = _capture()
    try:
        with pytest.raises(ValueError), perf_step("boom") as fields:
            fields["error"] = "Other"
            raise ValueError("kaboom")
    finally:
        detach()
    (msg,) = [r.getMessage() for r in records if "step=boom" in r.getMessage()]
    assert msg.count("error=") == 1 and "error=ValueError" in msg


def test_perf_annotate_adds_numbers_to_innermost_open_step_only():
    from shared.perf import perf_annotate

    records, detach = _capture()
    try:
        perf_annotate(n=1)  # no open step: no-op, no error
        with perf_step("outer", gate=True):
            with perf_step("inner"):
                pass
            perf_annotate(claims=2, ratio=0.5, ok=True, text="never logged", obj=[1])
    finally:
        detach()
    msgs = [r.getMessage() for r in records]
    outer = [m for m in msgs if "step=outer" in m][0]
    inner = [m for m in msgs if "step=inner" in m][0]
    assert outer.endswith(" gate=True claims=2 ratio=0.5 ok=True")
    assert "never logged" not in outer and "obj=" not in outer
    assert "claims=" not in inner

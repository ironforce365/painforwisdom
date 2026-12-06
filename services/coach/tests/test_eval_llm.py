"""call_llm shells out to the claude CLI and returns the .result text."""
from __future__ import annotations
import json

import pytest

import eval.llm as llm


def test_call_llm_parses_result(monkeypatch):
    captured = {}

    class FakeCompleted:
        returncode = 0
        stdout = json.dumps({"type": "result", "is_error": False, "result": "HELLO"})
        stderr = ""

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return FakeCompleted()

    monkeypatch.setattr(llm.subprocess, "run", fake_run)
    out = llm.call_llm(system="sys", user="usr", model="claude-sonnet-4-6")
    assert out == "HELLO"
    assert "claude" in captured["cmd"][0]
    assert "-p" in captured["cmd"]
    assert "--output-format" in captured["cmd"] and "json" in captured["cmd"]
    assert "claude-sonnet-4-6" in captured["cmd"]


def test_call_llm_raises_on_api_error(monkeypatch):
    class FakeCompleted:
        returncode = 0
        stdout = json.dumps(
            {"type": "result", "is_error": True, "result": "", "api_error_status": "overloaded"}
        )
        stderr = ""

    monkeypatch.setattr(llm.subprocess, "run", lambda cmd, **kw: FakeCompleted())
    with pytest.raises(llm.LLMError):
        llm.call_llm(system="s", user="u")


def test_call_llm_raises_on_nonzero_exit(monkeypatch):
    class FakeCompleted:
        returncode = 1
        stdout = ""
        stderr = "boom"

    monkeypatch.setattr(llm.subprocess, "run", lambda cmd, **kw: FakeCompleted())
    with pytest.raises(llm.LLMError):
        llm.call_llm(system="s", user="u")


class _FakeOk:
    returncode = 0
    stdout = json.dumps({"type": "result", "is_error": False, "result": "ok"})
    stderr = ""


def _capture_timeout(monkeypatch):
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["timeout"] = kwargs.get("timeout")
        return _FakeOk()

    monkeypatch.setattr(llm.subprocess, "run", fake_run)
    return captured


def test_call_llm_default_timeout_is_60s(monkeypatch):
    # 2026-07-04 outage: with the API unreachable, each gate/guard `claude -p`
    # call blocked for the full hardcoded 120s. Healthy classifier calls run
    # 5–10s; 60s is generous headroom at half the worst-case cost.
    monkeypatch.delenv("COACH_LLM_TIMEOUT_S", raising=False)
    captured = _capture_timeout(monkeypatch)
    llm.call_llm(system="s", user="u")
    assert captured["timeout"] == 60.0


def test_call_llm_timeout_env_override(monkeypatch):
    monkeypatch.setenv("COACH_LLM_TIMEOUT_S", "25")
    captured = _capture_timeout(monkeypatch)
    llm.call_llm(system="s", user="u")
    assert captured["timeout"] == 25.0


# ---- perf line: call kind (judge|rewrite|guard|detect) -------------------


def _perf_lines(monkeypatch):
    import logging

    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    log = logging.getLogger("coach.perf")
    log.addHandler(handler)
    monkeypatch.setattr(llm.subprocess, "run", lambda cmd, **kw: _FakeOk())
    return records, lambda: log.removeHandler(handler)


@pytest.mark.parametrize("kind", ["judge", "rewrite", "guard", "detect"])
def test_llm_subprocess_line_carries_kind(monkeypatch, kind):
    records, detach = _perf_lines(monkeypatch)
    try:
        llm.call_llm(system="s", user="u", kind=kind)
    finally:
        detach()
    msgs = [r.getMessage() for r in records if "step=llm_subprocess" in r.getMessage()]
    assert len(msgs) == 1 and f" kind={kind}" in msgs[0]


@pytest.mark.parametrize("kind", [None, "", "free text with spaces"])
def test_llm_subprocess_kind_defaults_to_other(monkeypatch, kind):
    records, detach = _perf_lines(monkeypatch)
    try:
        if kind is None:
            llm.call_llm(system="s", user="u")
        else:
            llm.call_llm(system="s", user="u", kind=kind)
    finally:
        detach()
    msgs = [r.getMessage() for r in records if "step=llm_subprocess" in r.getMessage()]
    assert len(msgs) == 1 and msgs[0].endswith(" kind=other")


def test_guard_and_detect_pass_their_kind(monkeypatch):
    import eval.grounding.rewriter as rw
    import eval.topic_guard as tg
    from eval.grounding.types import Claim, ClaimType
    from eval.grounding.validation_detector import detect

    seen: list[str] = []

    def fake_call(**kw):
        seen.append(kw.get("kind", "?"))
        return '{"on_topic": true, "offers_file": false, "outcomes": []}'

    monkeypatch.setattr(tg, "call_llm", fake_call)
    monkeypatch.setattr(rw, "call_llm", fake_call)
    tg.classify_topic("reply")
    rw.demote_to_question(Claim(id="c1", type=ClaimType.FACT, text="x"), [])
    # detect's default llm_fn is bound at import: check the bound kind directly.
    default = detect.__kwdefaults__["llm_fn"]
    assert default.func is llm.call_llm and default.keywords == {"kind": "detect"}
    assert seen == ["guard", "rewrite"]

"""call_llm through the REAL litellm against a local fake Anthropic server (tests/fake_anthropic.py),
API-key billing. Covers what fakes of litellm.completion cannot: litellm's own stream wrapper
(which invents finish_reason="stop" on an early EOF), error events, cost and the deadline."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path

import litellm
import pytest

os.environ.setdefault("CHECKPOINT_DB_PATH", str(Path(tempfile.mkdtemp()) / "checkpoints.db"))

import fake_anthropic  # noqa: E402  (tests/ is on sys.path under pytest's default import mode)
from pipeline import graph as pgraph  # noqa: E402
from pipeline import llm, usage  # noqa: E402

pytestmark = pytest.mark.integration

MODEL = "claude-sonnet-4-5"


@pytest.fixture(scope="module")
def base_url():
    server, url = fake_anthropic.start()
    yield url
    server.shutdown()


@pytest.fixture(autouse=True)
def _api_key_mode(monkeypatch, base_url):
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-fake")
    monkeypatch.setenv("ANTHROPIC_API_BASE", base_url)
    monkeypatch.setattr(llm, "read_oauth_token", lambda: None)


def _call(scenario: str, **kw):
    return llm.call_llm(MODEL, "sys", scenario, max_tokens=100, max_retries=0, **kw)


def _nonstreaming(scenario: str, **kw):
    """The pre-streaming path, for parity: same server, same request, no stream."""
    msgs = llm._build_messages("sys", scenario, "api-credits")
    return litellm.completion(model=f"anthropic/{MODEL}", messages=msgs, max_tokens=100, **kw)


def test_normal_completion_matches_nonstreaming():
    result = _call("plain")
    old = _nonstreaming("plain")
    assert result["text"] == "Hello world."
    assert result["stop_reason"] == "stop" == old.choices[0].finish_reason
    assert {k: result[k] for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")} \
        == llm._extract_usage(old)
    assert result["cost_usd"] == pytest.approx(litellm.completion_cost(completion_response=old)) and result["cost_usd"] > 0


def test_clean_early_eof_raises_and_is_transient():
    with pytest.raises(llm.IncompleteStreamError) as info:
        _call("TRUNC")
    assert pgraph._is_transient(info.value)


def test_error_event_raises_the_original_transient_error(tmp_path):
    with usage.bind(str(tmp_path), "kb_curator", 1), pytest.raises(litellm.InternalServerError) as info:
        _call("ERROR")
    assert "Overloaded" in str(info.value)
    assert pgraph._is_transient(info.value)
    # The failed attempt is in usage.jsonl with how far the stream got.
    err = [json.loads(ln) for ln in (tmp_path / "usage.jsonl").read_text().splitlines()][-1]
    assert err["event"] == "error" and err["stream_chars"] == len("half ") and err["stream_chunks"] >= 1


def test_mid_stream_rate_limit_event_becomes_internal_server_error(monkeypatch):
    # What litellm 1.83 really does: every mid-stream SSE `error` event, rate_limit_error
    # included, arrives as InternalServerError (500) with only the event's message. call_llm's
    # inner backoff does not see a rate limit, even when that message says rate_limit and 429;
    # the node RetryPolicy retries it as transient.
    calls, sleeps = [], []
    real = litellm.completion
    monkeypatch.setattr(llm.litellm, "completion", lambda **kw: calls.append(1) or real(**kw))
    monkeypatch.setattr(llm.time, "sleep", sleeps.append)
    with pytest.raises(litellm.InternalServerError) as info:
        llm.call_llm(MODEL, "sys", "RATELIMIT", max_tokens=100)  # default max_retries
    assert "rate_limit" in str(info.value) and "429" in str(info.value)
    assert info.value.status_code == 500 and len(calls) == 1 and sleeps == []
    assert not isinstance(info.value, litellm.RateLimitError) and not llm._is_rate_limit(info.value)
    assert pgraph._is_transient(info.value)


def test_rate_limit_before_the_stream_is_a_rate_limit():
    # A 429 answered before any SSE byte: litellm 1.83 raises RateLimitError with status 429.
    fake_anthropic.RATE_LIMITED.clear()
    msgs = [{"role": "user", "content": "PAUSE429"}, {"role": "assistant", "content": "x"}]  # a continuation
    with pytest.raises(litellm.RateLimitError) as info:
        for _ in litellm.completion(model=f"anthropic/{MODEL}", messages=msgs, max_tokens=100, stream=True):
            pass
    assert info.value.status_code == 429 and info.value.response.status_code == 429
    assert llm._is_rate_limit(info.value)
    fake_anthropic.RATE_LIMITED.clear()


def test_max_tokens_stop_is_length():
    result = _call("MAXTOK")
    assert result["stop_reason"] == "length" and result["text"] == "cut at the limit"


def test_web_search_cost_equals_nonstreaming(capsys):
    tools = [{"type": "web_search_20250305", "name": "web_search"}]
    result = _call("WEB", web_search=True)
    expected = litellm.completion_cost(completion_response=_nonstreaming("WEB", tools=tools))
    assert expected > 0
    assert result["cost_usd"] == pytest.approx(expected)
    assert "Found https://example.com." in result["text"]
    assert "cost not computed" not in capsys.readouterr().err


def test_cost_failure_is_logged_not_silent(monkeypatch, capsys):
    def broken(**_):
        raise AttributeError("no price")

    monkeypatch.setattr(llm.litellm, "completion_cost", broken)
    assert _call("plain")["cost_usd"] == 0.0
    assert "cost not computed" in capsys.readouterr().err


def test_stalled_stream_hits_the_deadline(monkeypatch):
    monkeypatch.setenv("PIPELINE_LLM_DEADLINE_S", "1")
    t0 = time.time()
    with pytest.raises(llm.LLMDeadlineError) as info:
        _call("STALL")
    assert time.time() - t0 < 5
    assert pgraph._is_transient(info.value)
    # Closing the client ends the worker's read: no thread left hanging on the socket.
    for _ in range(50):
        if not any(t.name == "llm-stream" for t in threading.enumerate()):
            break
        time.sleep(0.1)
    assert not any(t.name == "llm-stream" for t in threading.enumerate())


def test_deadline_default_and_override(monkeypatch):
    monkeypatch.delenv("PIPELINE_LLM_DEADLINE_S", raising=False)
    assert llm._deadline_s() == llm.DEFAULT_DEADLINE_S >= 5 * 101  # 5x the longest call seen
    monkeypatch.setenv("PIPELINE_LLM_DEADLINE_S", "42")
    assert llm._deadline_s() == 42.0


@pytest.mark.parametrize("raw", ["0", "-5", "inf", "nan", "junk"])
def test_bad_deadline_falls_back_with_a_warning(monkeypatch, capsys, raw):
    monkeypatch.setattr(llm, "_DEADLINE_WARNED", set())
    monkeypatch.setenv("PIPELINE_LLM_DEADLINE_S", raw)
    assert llm._deadline_s() == llm.DEFAULT_DEADLINE_S
    assert "PIPELINE_LLM_DEADLINE_S" in capsys.readouterr().err


@pytest.mark.parametrize("raw", ["0.001", "0.5", "0.999"])
def test_deadline_below_the_minimum_falls_back_with_a_warning(monkeypatch, capsys, raw):
    monkeypatch.setattr(llm, "_DEADLINE_WARNED", set())
    monkeypatch.setenv("PIPELINE_LLM_DEADLINE_S", raw)
    assert llm._deadline_s() == llm.DEFAULT_DEADLINE_S
    err = capsys.readouterr().err
    assert "PIPELINE_LLM_DEADLINE_S" in err and raw in err


def test_deadline_at_the_minimum_is_used(monkeypatch, capsys):
    monkeypatch.setattr(llm, "_DEADLINE_WARNED", set())
    monkeypatch.setenv("PIPELINE_LLM_DEADLINE_S", str(llm.MIN_DEADLINE_S))
    assert llm.MIN_DEADLINE_S == 1.0 and llm._deadline_s() == 1.0
    assert capsys.readouterr().err == ""


def test_bad_deadline_warns_once_per_value(monkeypatch, capsys):
    monkeypatch.setattr(llm, "_DEADLINE_WARNED", set())
    monkeypatch.setenv("PIPELINE_LLM_DEADLINE_S", "junk")
    assert [llm._deadline_s() for _ in range(3)] == [llm.DEFAULT_DEADLINE_S] * 3
    assert capsys.readouterr().err.count("PIPELINE_LLM_DEADLINE_S") == 1
    # A whole call reads it for the attempt and again for each request: still no new warning.
    assert _call("plain")["text"] == "Hello world."
    assert capsys.readouterr().err == ""
    # Another bad value is warned about once too.
    monkeypatch.setenv("PIPELINE_LLM_DEADLINE_S", "0.01")
    assert llm._deadline_s() == llm._deadline_s() == llm.DEFAULT_DEADLINE_S
    assert capsys.readouterr().err.count("'0.01'") == 1

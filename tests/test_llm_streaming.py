"""call_llm streams and rebuilds one response (decisions 2026-12-03: Anthropic cuts
non-streaming requests at ~60 s). Fake litellm streams; no network."""
from __future__ import annotations

from typing import Any, Dict, Iterator, List, Optional

import httpx
import litellm
import pytest
from litellm.types.utils import Delta, ModelResponseStream, StreamingChoices, Usage

from pipeline import llm


def chunk(text: Optional[str] = None, finish: Optional[str] = None, usage: Optional[Usage] = None) -> ModelResponseStream:
    c = ModelResponseStream(choices=[StreamingChoices(index=0, delta=Delta(content=text, role="assistant"),
                                                      finish_reason=finish)])
    if usage is not None:
        setattr(c, "usage", usage)
    return c


USAGE = Usage(prompt_tokens=50, completion_tokens=7, cache_read_input_tokens=30, cache_creation_input_tokens=4)


def stream(finish: str = "stop") -> List[ModelResponseStream]:
    return [chunk("Hel"), chunk("lo "), chunk("world. "), chunk(None, finish), chunk(None, None, USAGE)]


@pytest.fixture(autouse=True)
def _auth(monkeypatch):
    monkeypatch.setattr(llm, "_refresh_auth", lambda: "subscription")
    monkeypatch.setattr(llm.time, "sleep", lambda _: None)


def _fake(monkeypatch, *outcomes: Any) -> List[Dict[str, Any]]:
    """Each call to litellm.completion takes the next outcome: a chunk list, an exception,
    or a generator (to fail midway). Returns the kwargs of each call."""
    calls: List[Dict[str, Any]] = []
    queue = list(outcomes)

    def fake_completion(**kwargs: Any) -> Iterator[ModelResponseStream]:
        calls.append(kwargs)
        out = queue.pop(0)
        if isinstance(out, Exception):
            raise out
        return iter(out) if isinstance(out, list) else out

    monkeypatch.setattr(llm.litellm, "completion", fake_completion)
    return calls


def test_streams_and_rebuilds_text_usage_and_stop_reason(monkeypatch):
    calls = _fake(monkeypatch, stream())
    result = llm.call_llm("claude-x", "sys", "user", max_tokens=123)

    assert calls[0]["stream"] is True
    assert calls[0]["stream_options"] == {"include_usage": True}
    assert calls[0]["max_tokens"] == 123 and calls[0]["model"] == "anthropic/claude-x"
    assert result["text"] == "Hello world."
    assert result["stop_reason"] == "stop"
    assert (result["input_tokens"], result["output_tokens"]) == (50, 7)
    assert (result["cache_read_tokens"], result["cache_creation_tokens"]) == (30, 4)
    assert result["model"] == "claude-x" and result["attempts"] == 1
    assert result["billing_mode"] == "subscription" and result["cost_usd"] == 0.0
    # The dict callers read keeps its exact shape.
    assert set(result) == {"text", "duration_s", "input_tokens", "output_tokens", "cache_read_tokens",
                           "cache_creation_tokens", "cost_usd", "billing_mode", "model", "stop_reason", "attempts"}


def test_max_tokens_stop_reason_passes_through(monkeypatch):
    _fake(monkeypatch, stream(finish="length"))
    assert llm.call_llm("m", "sys", "user")["stop_reason"] == "length"


def test_stream_without_finish_reason_raises_never_returns_partial_text(monkeypatch):
    _fake(monkeypatch, [chunk("partial "), chunk("text")])
    with pytest.raises(llm.IncompleteStreamError):
        llm.call_llm("m", "sys", "user")


def test_empty_stream_raises(monkeypatch):
    _fake(monkeypatch, [])
    with pytest.raises(llm.IncompleteStreamError):
        llm.call_llm("m", "sys", "user")


def test_disconnect_midway_raises(monkeypatch):
    def broken() -> Iterator[ModelResponseStream]:
        yield chunk("half a ")
        raise litellm.InternalServerError(message="Server disconnected", llm_provider="anthropic", model="m")

    calls = _fake(monkeypatch, broken())
    with pytest.raises(litellm.InternalServerError):
        llm.call_llm("m", "sys", "user")
    assert len(calls) == 1  # not a transient class call_llm retries itself


def test_rate_limit_midway_is_retried_like_before(monkeypatch):
    def limited() -> Iterator[ModelResponseStream]:
        yield chunk("x")
        raise litellm.RateLimitError(message="rate_limit_error", llm_provider="anthropic", model="m")

    calls = _fake(monkeypatch, limited(), stream())
    result = llm.call_llm("m", "sys", "user")
    assert result["text"] == "Hello world." and result["attempts"] == 2 and len(calls) == 2


def test_auth_error_before_stream_is_retried_like_before(monkeypatch):
    calls = _fake(monkeypatch, Exception("invalid authentication credentials"), stream())
    assert llm.call_llm("m", "sys", "user")["attempts"] == 2 and len(calls) == 2


def test_plain_transport_error_midway_raises(monkeypatch):
    def cut() -> Iterator[ModelResponseStream]:
        yield chunk("x")
        raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")

    _fake(monkeypatch, cut())
    with pytest.raises(httpx.RemoteProtocolError):
        llm.call_llm("m", "sys", "user")

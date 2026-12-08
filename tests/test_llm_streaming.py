"""call_llm streams and rebuilds one response (decisions 2026-12-03: Anthropic cuts
non-streaming requests at ~60 s). Fake litellm streams; no network."""
from __future__ import annotations

from typing import Any, Dict, Iterator, List, Optional

import httpx
import litellm
import pytest
from litellm.exceptions import MidStreamFallbackError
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


class FakeStream:
    """Stands in for litellm's CustomStreamWrapper: iterable chunks, plus the provider's own
    stop reason (received_finish_reason), set only when a chunk carried one. The real wrapper,
    which invents a "stop" on an early EOF, is covered in test_llm_stream_real.py."""

    def __init__(self, chunks: List[ModelResponseStream]):
        self._chunks = chunks
        self.received_finish_reason = next(
            (c.choices[0].finish_reason for c in chunks if c.choices and c.choices[0].finish_reason), None)
        self.intermittent_finish_reason = None

    def __iter__(self) -> Iterator[ModelResponseStream]:
        return iter(self._chunks)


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
        return FakeStream(out) if isinstance(out, list) else out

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


def test_wrapper_invented_stop_without_provider_stop_raises(monkeypatch):
    # litellm's wrapper puts finish_reason="stop" on the last chunk of an early EOF; the
    # provider never sent one (received_finish_reason None). That is a cut reply.
    fake = FakeStream([chunk("partial "), chunk("text"), chunk(None, "stop")])
    fake.received_finish_reason = None
    _fake(monkeypatch, fake)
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


def test_wrapped_rate_limit_is_unwrapped_and_retried(monkeypatch):
    # Contract of _unwrap only: IF litellm hands a RateLimitError inside MidStreamFallbackError,
    # call_llm backs off and retries. litellm 1.83 does not do that for an SSE error event (it
    # sends InternalServerError: test_llm_stream_real.py::test_mid_stream_rate_limit_event_...).
    def limited() -> Iterator[ModelResponseStream]:
        yield chunk("x")
        raise MidStreamFallbackError(
            message="mid-stream", model="m", llm_provider="anthropic",
            original_exception=litellm.RateLimitError(message="rate_limit_error", llm_provider="anthropic", model="m"))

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


@pytest.mark.parametrize("error", [llm.IncompleteStreamError("LLM stream ended after 1429 chunks (reply cut)"),
                                   llm.LLMDeadlineError("LLM stream still running (1429 chunks received)")])
def test_own_stream_errors_with_429_in_the_message_are_not_rate_limits(monkeypatch, error):
    calls = _fake(monkeypatch, error, stream())
    with pytest.raises(type(error)):
        llm.call_llm("m", "sys", "user")
    assert len(calls) == 1  # no inner backoff retry


def test_client_is_closed_when_the_wait_is_interrupted(monkeypatch):
    closed = []

    class Client:
        def __init__(self, **_):
            pass

        def close(self):
            closed.append(True)

    def interrupted_join(self, timeout=None):
        raise KeyboardInterrupt

    monkeypatch.setattr(llm.httpx, "Client", Client)
    monkeypatch.setattr(llm.threading.Thread, "join", interrupted_join)
    _fake(monkeypatch, stream())
    with pytest.raises(KeyboardInterrupt):
        llm._stream_completion({"model": "m", "messages": []}, {"chunks": 0, "chars": 0})
    assert closed == [True]


_TRACEBACK_1429 = ('Traceback (most recent call last):\n  File ".../litellm/main.py", line 1429, in completion\n'
                   'httpx.ConnectError: [Errno 111] Connection refused')


def test_connection_error_with_1429_in_its_traceback_is_not_a_rate_limit(monkeypatch):
    # litellm puts a traceback into APIConnectionError's message; a line number like 1429
    # must not start call_llm's inner backoff (4 retries, ~60 s of sleep).
    error = litellm.APIConnectionError(message=_TRACEBACK_1429, llm_provider="anthropic", model="m")
    assert "1429" in str(error) and not llm._is_rate_limit(error)
    calls = _fake(monkeypatch, error, stream())
    with pytest.raises(litellm.APIConnectionError):
        llm.call_llm("m", "sys", "user")
    assert len(calls) == 1


def test_connection_error_with_1429_midway_is_not_a_rate_limit(monkeypatch):
    def cut() -> Iterator[ModelResponseStream]:
        yield chunk("x")
        raise MidStreamFallbackError(
            message="mid-stream", model="m", llm_provider="anthropic",
            original_exception=litellm.APIConnectionError(message=_TRACEBACK_1429, llm_provider="anthropic",
                                                          model="m"))

    calls = _fake(monkeypatch, cut(), stream())
    with pytest.raises(litellm.APIConnectionError):
        llm.call_llm("m", "sys", "user")
    assert len(calls) == 1


def test_rate_limit_is_decided_by_class_or_status_code_not_by_text():
    assert llm._is_rate_limit(litellm.RateLimitError(message="Slow down", llm_provider="anthropic", model="m"))
    status_429 = Exception("Too many requests")
    status_429.status_code = 429  # type: ignore[attr-defined]
    assert llm._is_rate_limit(status_429)
    response_429 = httpx.HTTPStatusError("x", request=httpx.Request("POST", "https://x"),
                                         response=httpx.Response(429))
    assert llm._is_rate_limit(response_429)
    for not_one in (Exception("429 rate_limit RateLimitError"),
                    litellm.InternalServerError(message="rate_limit_error 429", llm_provider="anthropic", model="m"),
                    litellm.APIConnectionError(message="rate_limit 429", llm_provider="anthropic", model="m")):
        assert not llm._is_rate_limit(not_one), not_one

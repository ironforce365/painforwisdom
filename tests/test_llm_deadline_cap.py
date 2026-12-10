"""Review of PR #231: a huge PIPELINE_LLM_DEADLINE_S is capped (the worker join raised
OverflowError past threading.TIMEOUT_MAX), and _is_rate_limit never raises (an error whose
`response` cannot be read keeps reaching the caller). Fake litellm streams; no network."""
from __future__ import annotations

import math
import threading
import time
from typing import Any, Iterator, List

import pytest
from litellm.types.utils import Delta, ModelResponseStream, StreamingChoices, Usage

from pipeline import llm


@pytest.fixture(autouse=True)
def _auth(monkeypatch):
    monkeypatch.setattr(llm, "_refresh_auth", lambda: "subscription")
    monkeypatch.setattr(llm.time, "sleep", lambda _: None)
    monkeypatch.setattr(llm, "_DEADLINE_WARNED", set())


def _chunk(text: Any = None, finish: Any = None) -> ModelResponseStream:
    return ModelResponseStream(choices=[StreamingChoices(index=0, delta=Delta(content=text, role="assistant"),
                                                         finish_reason=finish)])


class _SlowStream:
    """A finished reply whose first chunk takes a moment, so the worker thread is still
    running when the caller joins it with the deadline (where the overflow happened)."""

    received_finish_reason = "stop"
    intermittent_finish_reason = None

    def __iter__(self) -> Iterator[ModelResponseStream]:
        time.sleep(0.05)  # real time.sleep: llm.time.sleep is patched, this module's is not
        usage = _chunk()
        setattr(usage, "usage", Usage(prompt_tokens=5, completion_tokens=2))
        return iter([_chunk("Hello."), _chunk(None, "stop"), usage])


def _fake_completion(monkeypatch, *outcomes: Any) -> List[Any]:
    calls: List[Any] = []
    queue = list(outcomes)

    def fake(**kwargs: Any) -> Any:
        calls.append(kwargs)
        out = queue.pop(0)
        if isinstance(out, BaseException):
            raise out
        return out

    monkeypatch.setattr(llm.litellm, "completion", fake)
    return calls


HUGE = ["1e10", "1e300", repr(threading.TIMEOUT_MAX), repr(math.nextafter(threading.TIMEOUT_MAX, math.inf))]


@pytest.mark.parametrize("raw", HUGE)
def test_huge_deadline_falls_back_with_one_warning(monkeypatch, capsys, raw):
    monkeypatch.setenv("PIPELINE_LLM_DEADLINE_S", raw)
    assert [llm._deadline_s() for _ in range(3)] == [llm.DEFAULT_DEADLINE_S] * 3
    err = capsys.readouterr().err
    assert err.count("PIPELINE_LLM_DEADLINE_S") == 1 and raw in err


@pytest.mark.parametrize("raw", HUGE)
def test_call_with_huge_deadline_does_not_raise(monkeypatch, capsys, raw):
    monkeypatch.setenv("PIPELINE_LLM_DEADLINE_S", raw)
    calls = _fake_completion(monkeypatch, _SlowStream())
    result = llm.call_llm("claude-x", "sys", "user", max_tokens=10)
    assert result["text"] == "Hello." and result["attempts"] == 1 and len(calls) == 1
    assert capsys.readouterr().err.count("PIPELINE_LLM_DEADLINE_S") == 1


def test_deadline_at_the_maximum_is_used(monkeypatch, capsys):
    monkeypatch.setenv("PIPELINE_LLM_DEADLINE_S", str(llm.MAX_DEADLINE_S))
    assert llm.MAX_DEADLINE_S == 86400.0 and llm._deadline_s() == 86400.0
    assert llm.MAX_DEADLINE_S < threading.TIMEOUT_MAX
    assert capsys.readouterr().err == ""


class _UnreadableResponse(Exception):
    """An error whose `response` property itself fails (not with AttributeError)."""

    @property
    def response(self) -> Any:
        raise RuntimeError("response is not readable")


def test_rate_limit_check_never_raises():
    assert llm._is_rate_limit(_UnreadableResponse("boom")) is False


def test_error_with_unreadable_response_reaches_the_caller_unchanged(monkeypatch):
    original = _UnreadableResponse("boom")
    calls = _fake_completion(monkeypatch, original)
    with pytest.raises(_UnreadableResponse) as info:
        llm.call_llm("claude-x", "sys", "user", max_tokens=10)
    assert info.value is original and len(calls) == 1

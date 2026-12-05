"""call_llm on Anthropic's pause_turn (server tool loop, e.g. web_search, paused mid-turn),
through the REAL litellm against the local fake server (tests/fake_anthropic.py). litellm maps
pause_turn to finish_reason "stop"; call_llm reads the provider's own stop reason from the raw
events litellm's chunk parser receives, continues the turn, or fails. Never partial text."""
from __future__ import annotations

import json
import os
import tempfile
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
WEB_TOOLS = [{"type": "web_search_20250305", "name": "web_search"}]


@pytest.fixture(scope="module")
def base_url():
    server, url = fake_anthropic.start()
    yield url
    server.shutdown()


@pytest.fixture(autouse=True)
def _api_key_mode(monkeypatch, base_url):
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("PIPELINE_LLM_DEADLINE_S", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-fake")
    monkeypatch.setenv("ANTHROPIC_API_BASE", base_url)
    monkeypatch.setattr(llm, "read_oauth_token", lambda: None)
    fake_anthropic.REQUESTS.clear()


def _call(scenario: str, **kw):
    return llm.call_llm(MODEL, "sys", scenario, max_tokens=100, max_retries=0, **kw)


def _one_request(scenario: str):
    """One streamed request through the real litellm: (rebuilt response, raw provider events)."""
    events: list = []
    kwargs = {"model": f"anthropic/{MODEL}", "messages": llm._build_messages("sys", scenario, "api-credits"),
              "max_tokens": 100, "tools": WEB_TOOLS}
    resp = llm._stream_completion(kwargs, {"chunks": 0, "chars": 0}, None, events)
    return resp, events


def test_real_litellm_maps_pause_turn_to_stop_and_the_raw_events_keep_it():
    resp, events = _one_request("PAUSEALWAYS")
    # What litellm hands back: the pause is invisible in its finish_reason.
    assert resp.choices[0].finish_reason == "stop"
    # The event dicts litellm's own Anthropic chunk parser received still carry it.
    assert llm._provider_stop_reason(events) == "pause_turn"
    blocks = llm._content_blocks(events)
    assert [b["type"] for b in blocks] == ["text", "server_tool_use", "web_search_tool_result"]
    assert blocks[1]["input"] == {"query": "q0"} and blocks[2]["tool_use_id"] == blocks[1]["id"]


def test_paused_turn_completes_after_one_continuation():
    paused, _ = _one_request("PAUSEALWAYS")  # same usage as each PAUSE1 request
    one_request_cost = litellm.completion_cost(completion_response=paused)
    one_request_usage = llm._extract_usage(paused)
    fake_anthropic.REQUESTS.clear()

    result = _call("PAUSE1", web_search=True)

    assert len(fake_anthropic.REQUESTS) == 2
    assert result["text"] == "Let me search. Found https://example.com."
    assert result["provider_stop_reason"] == "end_turn" and result["stop_reason"] == "stop"
    assert result["continuations"] == 1 and result["web_search_requests"] == 2
    assert one_request_usage["output_tokens"] == 20 and one_request_usage["cache_read_tokens"] == 30
    assert {k: result[k] for k in one_request_usage} == {k: 2 * v for k, v in one_request_usage.items()}
    assert one_request_cost > 0 and result["cost_usd"] == pytest.approx(2 * one_request_cost)

    # The continuation sends the paused assistant content back, Anthropic-native blocks included.
    cont = fake_anthropic.REQUESTS[1]
    assert cont["tools"][0]["type"] == "web_search_20250305"
    assert [m["role"] for m in cont["messages"]] == ["user", "assistant"]
    sent = cont["messages"][-1]["content"]
    assert [b["type"] for b in sent] == ["text", "server_tool_use", "web_search_tool_result"]
    assert sent[0]["text"] == "Let me search."  # no trailing whitespace: the API rejects it
    assert sent[1] == {"type": "server_tool_use", "id": "srvtoolu_p0", "name": "web_search",
                       "input": {"query": "q0"}}
    assert sent[2]["tool_use_id"] == "srvtoolu_p0" and sent[2]["content"][0]["url"] == "https://example.com/0"


def test_turn_still_paused_at_the_bound_fails(tmp_path):
    with usage.bind(str(tmp_path), "research", 1), pytest.raises(llm.LLMPausedError) as info:
        _call("PAUSEALWAYS", web_search=True)
    assert len(fake_anthropic.REQUESTS) == 1 + llm.MAX_PAUSE_CONTINUATIONS
    assert info.value.provider_stop_reason == "pause_turn"
    # Fails like a cut stream: an IncompleteStreamError, transient for the node RetryPolicy.
    assert isinstance(info.value, llm.IncompleteStreamError) and pgraph._is_transient(info.value)
    # The last continuation carries every paused block so far, in order.
    sent = fake_anthropic.REQUESTS[-1]["messages"][-1]["content"]
    assert [b.get("id") for b in sent if b["type"] == "server_tool_use"] == \
        [f"srvtoolu_p{n}" for n in range(llm.MAX_PAUSE_CONTINUATIONS)]
    events = [json.loads(ln) for ln in (tmp_path / "usage.jsonl").read_text().splitlines()]
    assert [e["event"] for e in events] == ["start", "error"] and "pause_turn" in events[-1]["error"]


def test_normal_web_search_end_is_exactly_one_request():
    result = _call("WEB", web_search=True)
    assert len(fake_anthropic.REQUESTS) == 1
    assert result["provider_stop_reason"] == "end_turn" and result["stop_reason"] == "stop"
    assert result["continuations"] == 0 and result["web_search_requests"] == 1


def test_plain_call_is_one_request_with_its_provider_stop_reason():
    result = _call("MAXTOK")
    assert len(fake_anthropic.REQUESTS) == 1
    assert result["provider_stop_reason"] == "max_tokens" and result["stop_reason"] == "length"
    assert result["continuations"] == 0 and result["web_search_requests"] == 0


def test_one_deadline_covers_the_continuations(monkeypatch):
    monkeypatch.setenv("PIPELINE_LLM_DEADLINE_S", "1")
    real = llm._stream_completion
    seen = []

    def slow_first(kwargs, progress, deadline_at=None, events=None):
        seen.append(deadline_at)
        resp = real(kwargs, progress, deadline_at, events)
        time.sleep(1.1)  # the first request used up the whole call's deadline
        return resp

    monkeypatch.setattr(llm, "_stream_completion", slow_first)
    with pytest.raises(llm.LLMDeadlineError):
        _call("PAUSE1", web_search=True)
    assert len(seen) == 2 and seen[0] == seen[1] is not None
    assert len(fake_anthropic.REQUESTS) == 1  # the continuation never started


def test_web_search_fails_closed_when_the_provider_events_cannot_be_read(monkeypatch):
    monkeypatch.setattr(llm, "_hook_provider_events", lambda stream, events: False)
    with pytest.raises(RuntimeError, match="pause_turn"):
        _call("WEB", web_search=True)
    # Without web_search a call cannot pause: it behaves as before, without the new keys.
    result = _call("plain")
    assert result["text"] == "Hello world." and "provider_stop_reason" not in result

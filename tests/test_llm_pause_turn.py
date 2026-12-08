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
    fake_anthropic.RATE_LIMITED.clear()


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
    # The 4 paused requests were complete and billed: the error record carries their usage.
    one, _ = _one_request("PAUSEALWAYS")
    one_usage, one_cost = llm._extract_usage(one), litellm.completion_cost(completion_response=one)
    n = 1 + llm.MAX_PAUSE_CONTINUATIONS
    events = [json.loads(ln) for ln in (tmp_path / "usage.jsonl").read_text().splitlines()]
    assert [e["event"] for e in events] == ["start", "error"] and "pause_turn" in events[-1]["error"]
    err = events[-1]
    assert {k: err[k] for k in one_usage} == {k: n * v for k, v in one_usage.items()}
    assert one_cost > 0 and err["cost_usd"] == pytest.approx(n * one_cost)
    assert err["web_search_requests"] == n and err["completed_requests"] == n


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


def test_rate_limit_on_a_continuation_keeps_the_billed_first_request(monkeypatch, tmp_path):
    # Request 1 pauses (billed), its continuation gets a 429; call_llm backs off and starts the
    # turn over: request 3 pauses, request 4 ends it. All three completed requests were billed.
    monkeypatch.setattr(llm.time, "sleep", lambda _: None)
    one, _ = _one_request("PAUSEALWAYS")  # same usage as each completed PAUSE429 request
    one_usage, one_cost = llm._extract_usage(one), litellm.completion_cost(completion_response=one)
    fake_anthropic.REQUESTS.clear()

    with usage.bind(str(tmp_path), "research", 1):
        result = llm.call_llm(MODEL, "sys", "PAUSE429", max_tokens=100, max_retries=1, web_search=True)

    assert len(fake_anthropic.REQUESTS) == 4 and result["attempts"] == 2
    assert result["text"] == "Let me search. Found https://example.com."
    assert result["provider_stop_reason"] == "end_turn" and result["continuations"] == 1
    # The result covers the whole call: the discarded attempt's billed request included.
    assert {k: result[k] for k in one_usage} == {k: 3 * v for k, v in one_usage.items()}
    assert result["cost_usd"] == pytest.approx(3 * one_cost) and result["web_search_requests"] == 3
    # usage.jsonl: each record only its own attempt, so the log sums to the same total.
    events = [json.loads(ln) for ln in (tmp_path / "usage.jsonl").read_text().splitlines()]
    assert [e["event"] for e in events] == ["start", "error", "start", "end"]
    err, end = events[1], events[3]
    assert "RateLimitError" in err["error"] and err["completed_requests"] == 1
    assert {k: err[k] for k in one_usage} == one_usage and err["cost_usd"] == pytest.approx(one_cost)
    assert {k: end[k] for k in one_usage} == {k: 2 * v for k, v in one_usage.items()}
    assert end["cost_usd"] == pytest.approx(2 * one_cost)


def test_whitespace_only_text_block_is_not_sent_back_empty():
    # litellm rstrips every text block of a final assistant turn; "\n\n" would go out as an
    # empty text block, which the API rejects with a 400 (not retried).
    result = _call("PAUSEWS", web_search=True)
    assert len(fake_anthropic.REQUESTS) == 2 and result["provider_stop_reason"] == "end_turn"
    sent = fake_anthropic.REQUESTS[1]["messages"][-1]["content"]  # the body litellm built
    assert [b["type"] for b in sent] == ["text", "server_tool_use", "web_search_tool_result"]
    assert all(b["text"].strip() for b in sent if b["type"] == "text")


def test_unreadable_tool_input_fails_like_a_cut_stream(tmp_path):
    with usage.bind(str(tmp_path), "research", 1), pytest.raises(llm.IncompleteStreamError) as info:
        _call("PAUSEBADJSON", web_search=True)
    assert "server_tool_use" in str(info.value) and pgraph._is_transient(info.value)
    assert len(fake_anthropic.REQUESTS) == 1  # no continuation sent with a broken input
    err = [json.loads(ln) for ln in (tmp_path / "usage.jsonl").read_text().splitlines()][-1]
    assert err["event"] == "error" and err["completed_requests"] == 1


@pytest.mark.parametrize("partial", ["", "   ", "{\"query\": ", "[1]"])
def test_content_blocks_rejects_a_tool_input_that_is_not_a_json_object(partial):
    events = [{"type": "content_block_start", "index": 0,
               "content_block": {"type": "server_tool_use", "id": "srvtoolu_x", "name": "web_search", "input": {}}},
              {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": partial}},
              {"type": "content_block_stop", "index": 0}]
    with pytest.raises(llm.IncompleteStreamError):
        llm._content_blocks(events)


def test_text_block_with_null_citations_then_a_citations_delta_is_continued():
    # A text block can start with "citations": null; a citations_delta then must not raise
    # AttributeError (not transient: the research node would fail outright).
    result = _call("PAUSECITENULL", web_search=True)
    assert len(fake_anthropic.REQUESTS) == 2
    assert result["provider_stop_reason"] == "end_turn" and result["continuations"] == 1
    assert result["text"] == "Let me search. Found https://example.com."
    sent = fake_anthropic.REQUESTS[1]["messages"][-1]["content"]
    assert [b["type"] for b in sent] == ["text", "server_tool_use", "web_search_tool_result"]
    assert sent[0]["text"] == "Let me search."


def test_content_blocks_appends_a_citation_to_null_citations():
    citation = {"type": "web_search_result_location", "url": "https://example.com/c"}
    events = [{"type": "content_block_start", "index": 0,
               "content_block": {"type": "text", "text": "", "citations": None}},
              {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hi."}},
              {"type": "content_block_delta", "index": 0, "delta": {"type": "citations_delta", "citation": citation}},
              {"type": "content_block_stop", "index": 0}]
    assert llm._content_blocks(events) == [{"type": "text", "text": "Hi.", "citations": [citation]}]


@pytest.mark.parametrize("scenario", ["PAUSENOCONTENT", "PAUSEBLANKONLY"])
def test_paused_reply_with_nothing_to_send_back_fails_at_once(scenario, tmp_path):
    # litellm drops an empty assistant turn, so a continuation would resend the original
    # request: fail like a cut stream instead, with the billed request on the error record.
    one, _ = _one_request(scenario)
    one_usage, one_cost = llm._extract_usage(one), litellm.completion_cost(completion_response=one)
    fake_anthropic.REQUESTS.clear()
    with usage.bind(str(tmp_path), "research", 1), pytest.raises(llm.IncompleteStreamError) as info:
        _call(scenario, web_search=True)
    assert not isinstance(info.value, llm.LLMPausedError) and pgraph._is_transient(info.value)
    assert "pause_turn" in str(info.value)
    assert len(fake_anthropic.REQUESTS) == 1
    events = [json.loads(ln) for ln in (tmp_path / "usage.jsonl").read_text().splitlines()]
    assert [e["event"] for e in events] == ["start", "error"]
    err = events[-1]
    assert err["completed_requests"] == 1 and {k: err[k] for k in one_usage} == one_usage
    assert err["cost_usd"] == pytest.approx(one_cost)


@pytest.mark.parametrize("scenario", ["PAUSETHENNONE", "PAUSETHENBLANK"])
def test_continuation_that_pauses_and_adds_nothing_fails_at_once(scenario, tmp_path):
    # The first reply paused with content; its continuation pauses again with nothing new (no
    # block, or whitespace-only text). Re-sending the same continuation until the bound would
    # waste requests and end in LLMPausedError: fail at once like a cut stream instead, with
    # both billed requests on the error record, each counted once.
    first, _ = _one_request("PAUSEALWAYS")  # same usage as the first PAUSETHEN* request
    empty, _ = _one_request("PAUSENOCONTENT")  # same usage as its continuation
    first_usage, empty_usage = llm._extract_usage(first), llm._extract_usage(empty)
    cost = litellm.completion_cost(completion_response=first) + litellm.completion_cost(completion_response=empty)
    fake_anthropic.REQUESTS.clear()

    with usage.bind(str(tmp_path), "research", 1), pytest.raises(llm.IncompleteStreamError) as info:
        llm.call_llm(MODEL, "sys", scenario, max_tokens=100, web_search=True)  # default max_retries
    assert not isinstance(info.value, llm.LLMPausedError) and pgraph._is_transient(info.value)
    assert "pause_turn" in str(info.value)
    assert len(fake_anthropic.REQUESTS) == 2  # the first request and one continuation, no more
    assert fake_anthropic.REQUESTS[1]["messages"][-1]["role"] == "assistant"
    events = [json.loads(ln) for ln in (tmp_path / "usage.jsonl").read_text().splitlines()]
    assert [e["event"] for e in events] == ["start", "error"]
    err = events[-1]
    assert err["completed_requests"] == 2 and err["web_search_requests"] == 1
    assert {k: err[k] for k in first_usage} == {k: first_usage[k] + empty_usage[k] for k in first_usage}
    assert cost > 0 and err["cost_usd"] == pytest.approx(cost)


def test_web_search_fails_closed_when_no_message_delta_is_seen(monkeypatch):
    # Raw events are read, but a litellm that routes message_delta elsewhere must not turn a
    # paused turn into a success: same error as when no event can be read.
    real_hook = llm._hook_provider_events

    class _NoMessageDelta:
        def __init__(self, events):
            self.events = events

        def append(self, ev):
            if ev.get("type") != "message_delta":
                self.events.append(ev)

    monkeypatch.setattr(llm, "_hook_provider_events",
                        lambda stream, events: real_hook(stream, _NoMessageDelta(events)))
    with pytest.raises(RuntimeError, match="pause_turn"):
        _call("PAUSE1", web_search=True)
    assert len(fake_anthropic.REQUESTS) == 1

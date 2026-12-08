"""/turn/stream progress lines: {"stage": "<name>"}.

Contract (services/coach/README.md, "Turn protocol"): one stage line when each
stage starts, in the order retrieving, generating, checking; checking only when
the grounding gate or the topic guard will run; the first line goes out before
any retrieval work; while generating or checking runs with nothing else to send,
the current stage line is repeated every STAGE_KEEPALIVE_S seconds. Thinking,
delta and done lines keep their shape and order, and stage text is never answer
text.

Also pins why no thinking line arrived on the reported turn, at the level of the
SDK messages `_stream_agent` receives: the CLI asks for thinking display
"omitted" in an SDK session unless --thinking-display is passed, and an omitted
thinking block carries no text.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json

import pytest
from fastapi.testclient import TestClient

import agent.service as svc

RETRIEVING = {"stage": "retrieving"}
GENERATING = {"stage": "generating"}
CHECKING = {"stage": "checking"}


def _parse(body: str) -> list[dict]:
    return [json.loads(line) for line in body.splitlines() if line.strip()]


def _post(client, text="hi", user_id="1", channel="live") -> list[dict]:
    with client.stream(
        "POST", "/turn/stream", json={"user_id": user_id, "text": text, "channel": channel}
    ) as r:
        assert r.status_code == 200
        return _parse("".join(r.iter_text()))


def _stages(lines: list[dict]) -> list[str]:
    return [ln["stage"] for ln in lines if "stage" in ln]


def _without_stages(lines: list[dict]) -> list[dict]:
    return [ln for ln in lines if "stage" not in ln]


def _set_gate(monkeypatch, gate: bool, guard: bool) -> None:
    monkeypatch.setenv("COACH_GROUNDING_GATE", "1" if gate else "0")
    monkeypatch.setenv("COACH_TOPIC_GUARD", "1" if guard else "0")


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("COACH_INBOX_ROOT", str(tmp_path))
    monkeypatch.setenv("COACH_DEBUG", "false")
    monkeypatch.delenv("COACH_STREAM_RATIONALE", raising=False)
    monkeypatch.delenv("COACH_STREAM_BUDGET_S", raising=False)
    monkeypatch.setattr(svc, "write_user_memory", lambda *a, **k: None)
    monkeypatch.setattr(svc, "detect_validation_signals", lambda *a, **k: [])
    monkeypatch.setattr(svc, "write_inbox_entry", lambda **k: None)
    return TestClient(svc.app)


async def _fake_stream(user_id, text):
    yield ("stage", "generating")
    yield ("thinking", "Weighing your week. ")
    yield "Draft answer."


async def _passthrough_gate(reply, **kw):
    return "GATED: " + reply


# ------------------------------------------------------------------ order


@pytest.mark.parametrize("gate,guard", [(True, False), (False, True), (True, True)])
def test_stage_order_when_gate_or_guard_runs(client, monkeypatch, gate, guard):
    _set_gate(monkeypatch, gate, guard)
    monkeypatch.setattr(svc, "_stream_agent", _fake_stream)
    monkeypatch.setattr(svc, "_gate_and_guard", _passthrough_gate)

    lines = _post(client)

    assert lines == [
        RETRIEVING,
        GENERATING,
        {"thinking": "Weighing your week. "},
        CHECKING,
        {"delta": "GATED: Draft answer."},
        {"done": True, "crisis": False},
    ]


def test_no_checking_when_gate_and_guard_off(client, monkeypatch):
    _set_gate(monkeypatch, False, False)

    async def fake_stream(user_id, text):
        yield ("stage", "generating")
        yield "all "
        yield "good"

    monkeypatch.setattr(svc, "_stream_agent", fake_stream)

    lines = _post(client)

    assert _stages(lines) == ["retrieving", "generating"]
    # Unbuffered: the answer still streams token by token, then done.
    assert lines == [
        RETRIEVING, GENERATING, {"delta": "all "}, {"delta": "good"},
        {"done": True, "crisis": False},
    ]


def test_final_lines_unchanged_apart_from_stages(client, monkeypatch):
    """Dropping the stage lines gives exactly the pre-change stream."""
    _set_gate(monkeypatch, True, True)

    async def fake_stream(user_id, text):
        yield ("stage", "generating")
        yield ("thinking", "a ")
        yield ("thinking", "b")
        yield "One "
        yield "draft."

    monkeypatch.setattr(svc, "_stream_agent", fake_stream)
    monkeypatch.setattr(svc, "_gate_and_guard", _passthrough_gate)
    monkeypatch.setenv("COACH_DEBUG", "true")

    lines = _post(client)

    assert _without_stages(lines) == [
        {"thinking": "a "},
        {"thinking": "b"},
        {"delta": "GATED: One draft."},
        {"delta": "\n\n— kb sources: (none)"},
        {"done": True, "crisis": False},
    ]
    assert _stages(lines) == ["retrieving", "generating", "checking"]


def test_streamer_without_marker_still_gets_generating_first(client, monkeypatch):
    """A streamer that yields no ("stage", ...) marker (older fakes) still gets
    the generating line ahead of its first output, and an agent that produced
    nothing still passes generating before checking."""
    _set_gate(monkeypatch, True, False)

    async def no_marker(user_id, text):
        yield ("thinking", "x")
        yield "Answer."

    async def nothing(user_id, text):
        return
        yield  # pragma: no cover

    monkeypatch.setattr(svc, "_gate_and_guard", _passthrough_gate)
    monkeypatch.setattr(svc, "_stream_agent", no_marker)
    assert _post(client)[:3] == [RETRIEVING, GENERATING, {"thinking": "x"}]

    monkeypatch.setattr(svc, "_stream_agent", nothing)
    assert _stages(_post(client)) == ["retrieving", "generating", "checking"]


def test_crisis_turn_sends_no_stage_lines(client, monkeypatch):
    def _should_not_run(*a, **k):
        raise AssertionError("_stream_agent must not run for crisis input")

    monkeypatch.setattr(svc, "_stream_agent", _should_not_run)
    lines = _post(client, text="I want to die")
    assert _stages(lines) == []
    assert lines[-1] == {"done": True, "crisis": True}


def test_retrieving_is_received_before_any_retrieval_work(monkeypatch):
    """Drive the endpoint's body iterator with the REAL `_stream_agent`: the
    consumer has the retrieving line in hand before `_compose_turn_prompt` (the
    retrieval) starts, and generating only after it ends."""
    _set_gate(monkeypatch, False, False)
    monkeypatch.setattr(svc, "detect_validation_signals", lambda *a, **k: [])
    monkeypatch.setattr(svc, "write_inbox_entry", lambda **k: None)
    monkeypatch.setenv("COACH_DEBUG", "false")
    events: list = []

    async def fake_compose(user_id, text):
        events.append("retrieval-start")
        await asyncio.sleep(0.05)
        events.append("retrieval-end")
        return "q", []

    monkeypatch.setattr(svc, "_compose_turn_prompt", fake_compose)
    monkeypatch.setattr(
        "claude_agent_sdk.ClaudeSDKClient", _fake_sdk_client([_text_message("Hi.")])
    )

    async def run():
        resp = await svc.turn_stream(svc.Turn(user_id="order-u", text="hi", channel="test"))
        async for line in resp.body_iterator:
            events.append(json.loads(line))

    asyncio.run(run())
    svc._sessions.reset("order-u")

    assert events[0] == RETRIEVING
    assert events[1:4] == ["retrieval-start", "retrieval-end", GENERATING]
    assert events[-1] == {"done": True, "crisis": False}


# ------------------------------------------------------------------ keep-alive


def test_checking_keepalive_during_slow_gate(client, monkeypatch):
    _set_gate(monkeypatch, True, True)
    monkeypatch.setattr(svc, "STAGE_KEEPALIVE_S", 0.05)
    monkeypatch.setattr(svc, "_stream_agent", _fake_stream)

    async def slow_gate(reply, **kw):
        await asyncio.sleep(0.4)
        return "GATED: " + reply

    monkeypatch.setattr(svc, "_gate_and_guard", slow_gate)

    lines = _post(client)

    first = lines.index(CHECKING)
    answer = lines.index({"delta": "GATED: Draft answer."})
    between = lines[first:answer]
    # Only repeated checking lines while the gate runs; several of them.
    assert all(ln == CHECKING for ln in between)
    assert len(between) >= 3
    # Nothing after the answer but done (no keep-alive once checking ended).
    assert lines[answer + 1:] == [{"done": True, "crisis": False}]
    # Same final lines as without the keep-alive.
    assert _without_stages(lines) == [
        {"thinking": "Weighing your week. "},
        {"delta": "GATED: Draft answer."},
        {"done": True, "crisis": False},
    ]


def test_generating_keepalive_while_model_is_silent(client, monkeypatch):
    """The reported case: no thinking text, answer buffered for the gate. The
    client still sees generating lines while the model works."""
    _set_gate(monkeypatch, True, False)
    monkeypatch.setattr(svc, "STAGE_KEEPALIVE_S", 0.05)
    monkeypatch.setattr(svc, "_gate_and_guard", _passthrough_gate)

    async def silent_model(user_id, text):
        yield ("stage", "generating")
        await asyncio.sleep(0.4)
        yield "Draft."

    monkeypatch.setattr(svc, "_stream_agent", silent_model)

    lines = _post(client)

    checking = lines.index(CHECKING)
    assert lines[0] == RETRIEVING
    assert lines[1:checking] == [GENERATING] * (checking - 1)
    assert checking - 1 >= 3


def test_no_keepalive_while_retrieving(client, monkeypatch):
    _set_gate(monkeypatch, True, False)
    monkeypatch.setattr(svc, "STAGE_KEEPALIVE_S", 0.05)
    monkeypatch.setattr(svc, "_gate_and_guard", _passthrough_gate)

    async def slow_retrieval(user_id, text):
        await asyncio.sleep(0.3)
        yield ("stage", "generating")
        yield "Draft."

    monkeypatch.setattr(svc, "_stream_agent", slow_retrieval)

    lines = _post(client)
    assert lines[:2] == [RETRIEVING, GENERATING]
    assert lines.count(RETRIEVING) == 1


def test_default_keepalive_interval_is_15s():
    assert svc.STAGE_KEEPALIVE_S == 15.0


# ------------------------------------------------------------------ errors


def test_api_unreachable_still_ends_with_done(client, monkeypatch):
    _set_gate(monkeypatch, True, True)

    async def api_error(user_id, text):
        yield ("stage", "generating")
        yield "API Error: Unable to connect to API (ConnectionRefused)"

    async def gate_must_not_run(reply, **kw):
        raise AssertionError("no gate on an error turn")

    monkeypatch.setattr(svc, "_stream_agent", api_error)
    monkeypatch.setattr(svc, "_gate_and_guard", gate_must_not_run)

    lines = _post(client)

    assert _stages(lines) == ["retrieving", "generating"]  # no checking: gate never runs
    assert lines[-1] == {"done": True, "crisis": False, "error": "api_unreachable"}
    deltas = [ln["delta"] for ln in lines if "delta" in ln]
    assert len(deltas) == 1 and "API Error" not in deltas[0]
    assert all(set(ln) <= {"stage"} for ln in lines[:2])


def test_budget_exceeded_still_ends_with_done(client, monkeypatch):
    _set_gate(monkeypatch, True, True)
    monkeypatch.setenv("COACH_STREAM_BUDGET_S", "0.2")
    monkeypatch.setattr(svc, "STAGE_KEEPALIVE_S", 0.05)

    async def hang(user_id, text):
        yield ("stage", "generating")
        await asyncio.sleep(5)
        yield "never"

    monkeypatch.setattr(svc, "_stream_agent", hang)

    lines = _post(client)

    assert lines[-1] == {"done": True, "crisis": False, "error": "budget_exceeded"}
    assert "checking" not in _stages(lines)
    # generating keep-alives ran until the budget cut, none after the error.
    error_delta = next(i for i, ln in enumerate(lines) if "delta" in ln)
    assert set(_stages(lines[1:error_delta])) == {"generating"}
    assert lines[error_delta + 1:] == [lines[-1]]


def test_budget_exceeded_during_retrieval_sends_no_generating(client, monkeypatch):
    _set_gate(monkeypatch, True, False)
    monkeypatch.setenv("COACH_STREAM_BUDGET_S", "0.1")

    async def hang_in_retrieval(user_id, text):
        await asyncio.sleep(5)
        yield ("stage", "generating")

    monkeypatch.setattr(svc, "_stream_agent", hang_in_retrieval)

    lines = _post(client)
    assert _stages(lines) == ["retrieving"]
    assert lines[-1] == {"done": True, "crisis": False, "error": "budget_exceeded"}


# ------------------------------------------------------------------ never the answer


def test_stage_text_is_never_stored_or_sent_as_answer(client, monkeypatch):
    _set_gate(monkeypatch, True, False)
    monkeypatch.setattr(svc, "STAGE_KEEPALIVE_S", 0.05)
    stored: dict = {}
    monkeypatch.setattr(svc, "write_inbox_entry", lambda **k: stored.update(k))

    async def slow_gate(reply, **kw):
        await asyncio.sleep(0.2)
        return reply

    monkeypatch.setattr(svc, "_stream_agent", _fake_stream)
    monkeypatch.setattr(svc, "_gate_and_guard", slow_gate)

    lines = _post(client)

    assert [ln["delta"] for ln in lines if "delta" in ln] == ["Draft answer."]
    assert stored["assistant_text"] == "Draft answer."
    for name in ("retrieving", "generating", "checking"):
        assert name not in stored["assistant_text"]
    # Stage lines carry only the stage key.
    assert all(set(ln) == {"stage"} for ln in lines if "stage" in ln)


# ------------------------------------------------------------------ SDK level: thinking text


def _text_message(text):
    from claude_agent_sdk import AssistantMessage, TextBlock

    return AssistantMessage(content=[TextBlock(text=text)], model="claude-sonnet-5")


def _event(ev):
    from claude_agent_sdk import StreamEvent

    return StreamEvent(uuid="u", session_id="sess-fake", event=ev)


def _result():
    from claude_agent_sdk import ResultMessage

    return ResultMessage(
        subtype="success", duration_ms=0, duration_api_ms=0, is_error=False,
        num_turns=1, session_id="sess-fake", total_cost_usd=0.0, usage={}, result="",
    )


def _thinking_round(display: str) -> list:
    """The SDK messages of one model round trip with adaptive thinking, as the
    CLI forwards them with --include-partial-messages. With display "omitted"
    the API sends the thinking block with no text (signature only); with
    "summarized" it streams the summary as thinking_delta events."""
    from claude_agent_sdk import AssistantMessage, ThinkingBlock

    start = _event({"type": "content_block_start", "index": 0,
                    "content_block": {"type": "thinking", "thinking": "", "signature": ""}})
    sig = _event({"type": "content_block_delta", "index": 0,
                  "delta": {"type": "signature_delta", "signature": "c2ln"}})
    stop = _event({"type": "content_block_stop", "index": 0})
    if display == "omitted":
        msgs = [start, sig, stop]
        block = ThinkingBlock(thinking="", signature="c2ln")
    else:
        msgs = [
            start,
            _event({"type": "content_block_delta", "index": 0,
                    "delta": {"type": "thinking_delta", "thinking": "Their long run "}}),
            _event({"type": "content_block_delta", "index": 0,
                    "delta": {"type": "thinking_delta", "thinking": "went well."}}),
            sig, stop,
        ]
        block = ThinkingBlock(thinking="Their long run went well.", signature="c2ln")
    msgs.append(AssistantMessage(content=[block], model="claude-sonnet-5"))
    return msgs


def _fake_sdk_client(messages=None, seen: dict | None = None):
    """Stands in for ClaudeSDKClient. Without fixed ``messages`` it answers the
    way the bundled CLI (2.1.332) behaves: thinking display "omitted" unless the
    options carry an explicit thinking-display."""

    class FakeClient:
        def __init__(self, options=None):
            self.options = options
            if seen is not None:
                seen["options"] = options

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def query(self, q):
            self.q = q

        async def receive_response(self):
            if messages is not None:
                msgs = list(messages)
            else:
                display = (self.options.extra_args or {}).get("thinking-display", "omitted")
                msgs = _thinking_round(display) + [_text_message("Keep the easy days easy.")]
            for m in msgs + [_result()]:
                yield m

    return FakeClient


@pytest.fixture
def sdk_turn(client, monkeypatch):
    """/turn/stream through the REAL `_stream_agent` and `_walk_stream` over a
    fake SDK client; retrieval faked, gate on with a pass-through gate."""
    _set_gate(monkeypatch, True, False)
    monkeypatch.setattr(svc, "_gate_and_guard", _passthrough_gate)

    async def fake_compose(user_id, text):
        return "q", []

    monkeypatch.setattr(svc, "_compose_turn_prompt", fake_compose)
    seen: dict = {}

    def run(messages=None):
        monkeypatch.setattr(
            "claude_agent_sdk.ClaudeSDKClient", _fake_sdk_client(messages, seen)
        )
        lines = _post(client, user_id="sdk-u", channel="test")
        svc._sessions.reset("sdk-u")
        return lines, seen.get("options")

    return run


def test_omitted_thinking_display_yields_no_thinking_line(sdk_turn):
    """The reported turn: thinking blocks arrive with no text, so nothing reaches
    the thinking channel (the sanitiser is not involved; there is nothing to
    feed it). The stage lines still show progress."""
    msgs = _thinking_round("omitted") + [_text_message("Keep the easy days easy.")]
    lines, _ = sdk_turn(msgs)

    assert not any("thinking" in ln for ln in lines)
    assert lines == [
        RETRIEVING, GENERATING, CHECKING,
        {"delta": "GATED: Keep the easy days easy."},
        {"done": True, "crisis": False},
    ]


def test_stream_options_request_summarized_thinking(sdk_turn):
    """With the rationale on, the streaming turn asks the CLI for summarized
    thinking, so thinking_delta text arrives live, before the answer."""
    lines, options = sdk_turn()

    assert options.extra_args == {"thinking-display": "summarized"}
    assert _without_stages(lines) == [
        {"thinking": "Their long run "},
        {"thinking": "went well."},
        {"delta": "GATED: Keep the easy days easy."},
        {"done": True, "crisis": False},
    ]
    assert _stages(lines) == ["retrieving", "generating", "checking"]


def test_rationale_off_leaves_thinking_display_to_the_cli(sdk_turn, monkeypatch):
    monkeypatch.setenv("COACH_STREAM_RATIONALE", "0")
    lines, options = sdk_turn()
    assert options.extra_args == {}
    assert not any("thinking" in ln for ln in lines)


def test_only_the_display_flag_reaches_the_cli(monkeypatch):
    """At the SDK's own command builder: the streaming options add
    `--thinking-display summarized` and nothing about thinking mode, model or
    effort changes. The blocking /turn options are unchanged."""
    from claude_agent_sdk._internal.transport.subprocess_cli import (
        SubprocessCLITransport,
    )

    monkeypatch.delenv("COACH_STREAM_RATIONALE", raising=False)
    monkeypatch.delenv("COACH_AGENT_MODEL", raising=False)
    monkeypatch.delenv("COACH_AGENT_EFFORT", raising=False)

    def cmd(opts):
        opts = dataclasses.replace(opts, cli_path="/nonexistent/cli")
        return SubprocessCLITransport(prompt="x", options=opts)._build_command()

    stream_opts = svc._build_agent_options("cmd-u", partial=True)
    turn_opts = svc._build_agent_options("cmd-u")
    for o in (stream_opts, turn_opts):
        assert (o.model, o.effort, o.thinking, o.max_thinking_tokens) == (
            "claude-sonnet-5", "medium", None, None,
        )
    stream_cmd, turn_cmd = cmd(stream_opts), cmd(turn_opts)

    i = stream_cmd.index("--thinking-display")
    assert stream_cmd[i + 1] == "summarized"
    assert "--thinking" not in stream_cmd and "--max-thinking-tokens" not in stream_cmd
    # The streaming command is the /turn command plus partial messages and the
    # display flag, nothing else (how the SDK passes model and effort differs
    # between SDK versions, so compare instead of looking them up).
    rest = stream_cmd[:i] + stream_cmd[i + 2:]
    rest.remove("--include-partial-messages")
    assert rest == turn_cmd


# ------------------------------------------------------------------ sanitiser


def test_sanitiser_does_not_hold_back_a_plain_less_than():
    """An unclosed "<" that cannot become a protocol tag ("pace < 5:00") must
    not delay the rest of the thinking to the end of the stream."""
    san = svc._RationaleSanitizer()
    assert san.feed("Keep pace < 5:00 ") == "Keep pace < 5:00 "
    assert san.feed("on the long run.") == "on the long run."
    assert san.flush() == ""


def test_sanitiser_still_holds_a_split_protocol_tag():
    san = svc._RationaleSanitizer()
    a = san.feed("per <doc")
    b = san.feed("trine>the rule</doctrine> ok")
    assert "<" not in a + b + san.flush()
    assert san.feed("x < y and <about_this") == "x < y and "
    assert san.feed("_user>z") == "z"



@pytest.mark.parametrize("gate", [True, False], ids=["gate_on", "gate_off"])
def test_agent_failure_ends_with_done(client, monkeypatch, gate):
    """Any exception from the agent (the SDK raises plain Exception for e.g. an
    initialize timeout) ends like a caught failure: answer deltas already sent
    (gate off) stay, then the canned delta and done with error "agent_failed";
    no checking line and no debug footer."""
    _set_gate(monkeypatch, gate, False)
    monkeypatch.setenv("COACH_DEBUG", "true")

    async def failing(user_id, text):
        yield ("stage", "generating")
        yield "Partial "
        raise Exception("Control request timeout: initialize")  # noqa: TRY002 - as the SDK does

    monkeypatch.setattr(svc, "_stream_agent", failing)
    lines = _post(client)
    assert lines == [RETRIEVING, GENERATING] + ([] if gate else [{"delta": "Partial "}]) + [
        {"delta": svc.conn_trouble_reply(None)},
        {"done": True, "crisis": False, "error": "agent_failed"},
    ]

@pytest.mark.parametrize("gate", [True, False], ids=["gate_on", "gate_off"])
def test_compose_failure_ends_before_generating(client, monkeypatch, gate):
    """Composing the prompt raises (retrieval or memory read) inside the REAL
    `_stream_agent`, before any model call: the turn ends as a caught failure
    before generating (README case 5): retrieving, one canned delta, done with
    error "agent_failed"; no generating line, no inbox entry."""
    _set_gate(monkeypatch, gate, False)

    async def broken_compose(user_id, text):
        raise RuntimeError("memory store unreachable")

    monkeypatch.setattr(svc, "_compose_turn_prompt", broken_compose)
    inbox = []
    monkeypatch.setattr(svc, "write_inbox_entry", lambda **k: inbox.append(k))
    assert _post(client) == [
        RETRIEVING,
        {"delta": svc.conn_trouble_reply(None)},
        {"done": True, "crisis": False, "error": "agent_failed"},
    ]
    assert inbox == []


# ------------------------------------------------- the body runs as its own task


async def _drain(it, n=None):
    out = []
    async for line in it:
        out.append(line)
        if n is not None and len(out) == n:
            break
    return out


def test_uncaught_body_failure_ends_the_stream_without_done(caplog):
    """A failure the body does not catch reaches the server (which logs it and
    ends the response); no done line follows, and it is not logged twice."""
    async def body(ch):
        ch.emit("one\n")
        raise RuntimeError("boom")

    async def run():
        got = []
        with pytest.raises(RuntimeError, match="boom"):
            async for line in svc._run_stream_body(body, svc._StageState()):
                got.append(line)
        return got

    assert asyncio.run(run()) == ["one\n"]
    assert not svc._turn_tasks
    assert not [r for r in caplog.records if "client left" in r.getMessage()]


def test_reader_leaving_does_not_stop_the_body(caplog):
    """The reader closes after one line: the body is not cancelled, runs to its
    end, its later lines are dropped, and nothing is left running or logged."""
    finished = []

    async def body(ch):
        ch.emit("one\n")
        await asyncio.sleep(0.05)
        ch.emit("two\n")
        await ch.sent()  # returns at once: the reader is gone
        finished.append(True)

    async def run():
        it = svc._run_stream_body(body, svc._StageState())
        got = await _drain(it, n=1)
        await it.aclose()
        for _ in range(100):
            if not svc._turn_tasks:
                break
            await asyncio.sleep(0.01)
        return got

    assert asyncio.run(run()) == ["one\n"]
    assert finished == [True]
    assert not svc._turn_tasks
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_body_failure_after_the_reader_left_is_logged_once(caplog):
    async def body(ch):
        ch.emit("one\n")
        await asyncio.sleep(0.05)
        raise RuntimeError("late boom")

    async def run():
        it = svc._run_stream_body(body, svc._StageState())
        await _drain(it, n=1)
        await it.aclose()
        for _ in range(100):
            if not svc._turn_tasks:
                break
            await asyncio.sleep(0.01)

    asyncio.run(run())
    logged = [r for r in caplog.records if "client left" in r.getMessage()]
    assert len(logged) == 1 and "late boom" in str(logged[0].exc_info[1])

"""LiteLLM-backed Anthropic wrapper for the full pipeline.

LiteLLM 1.83+ accepts `ANTHROPIC_AUTH_TOKEN` directly via env var. Earlier
versions (e.g. 1.55 used in the PoC) required passing a pre-built Anthropic
client via `client=`. We dropped that pattern: in 1.83 it caused 401s
because LiteLLM's internal HTTP path no longer reads the SDK client's auth
state. The simpler env-var path works.

Auth path:
  - ANTHROPIC_AUTH_TOKEN -> Bearer (subscription, $0 marginal). Token
    rotation: read from ~/.claude/.credentials.json on every call (cheap,
    small JSON file) and re-export to env so a refresh by `claude` CLI is
    picked up automatically. Re-read again on auth-error retry.
  - ANTHROPIC_API_KEY    -> x-api-key (API credits).

Subscription path requires:
  - extra_headers={"anthropic-beta": "oauth-2025-04-20"}
  - first system block exactly: CLAUDE_CODE_IDENTITY
"""
from __future__ import annotations

import contextvars
import json
import math
import os
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

import httpx
import litellm
from litellm.llms.custom_httpx.http_handler import HTTPHandler
from litellm.types.utils import ServerToolUse

from pipeline.token_rotation import read_oauth_token
from pipeline.usage import record_end, record_error, record_start


CLAUDE_CODE_IDENTITY = "You are Claude Code, Anthropic's official CLI for Claude."

# Track which billing mode is active so the system-block builder knows
# whether to prepend the Claude Code identity (subscription only).
_BILLING_MODE: Optional[str] = None

# Optional replacement for the LiteLLM path (spec 2026-11-09-session-pipeline-v2 §2.1).
_BACKEND: contextvars.ContextVar[Optional[Callable[..., Dict[str, Any]]]] = contextvars.ContextVar(
    "pipeline_llm_backend", default=None)


@contextmanager
def backend(fn: Callable[..., Dict[str, Any]]) -> Iterator[None]:
    token = _BACKEND.set(fn)
    try:
        yield
    finally:
        _BACKEND.reset(token)


def billing_mode() -> Optional[str]:
    """The mode `_refresh_auth` would pick, without touching the env; None when no auth is set."""
    if read_oauth_token() or os.getenv("ANTHROPIC_AUTH_TOKEN"):
        return "subscription"
    return "api-credits" if os.getenv("ANTHROPIC_API_KEY") else None


def _refresh_auth() -> str:
    """Sync env with the freshest available token; return billing mode.

    Subscription path: read ~/.claude/.credentials.json each call. If the
    `claude` CLI rotated the token, the next API request uses the new value.
    API path: ANTHROPIC_API_KEY is left untouched.
    """
    global _BILLING_MODE
    fresh = read_oauth_token()
    if fresh:
        # Always overwrite — credentials.json is the source of truth when present.
        os.environ["ANTHROPIC_AUTH_TOKEN"] = fresh
        # Drop a stale x-api-key that would otherwise short-circuit LiteLLM auth.
        os.environ.pop("ANTHROPIC_API_KEY", None)
        _BILLING_MODE = "subscription"
        return "subscription"
    if os.getenv("ANTHROPIC_AUTH_TOKEN"):
        _BILLING_MODE = "subscription"
        return "subscription"
    if os.getenv("ANTHROPIC_API_KEY"):
        _BILLING_MODE = "api-credits"
        return "api-credits"
    raise RuntimeError(
        "No Anthropic auth available. Run `claude setup-token` for subscription, "
        "or set ANTHROPIC_API_KEY for API credits."
    )


def _build_messages(
    system_prompt: str, user_message: str, billing_mode: str
) -> List[Dict[str, Any]]:
    if billing_mode == "subscription":
        system_blocks: List[Dict[str, Any]] = [
            {"type": "text", "text": CLAUDE_CODE_IDENTITY},
            {"type": "text", "text": system_prompt, "cache_control": {"type": "ephemeral"}},
        ]
    else:
        system_blocks = [
            {"type": "text", "text": system_prompt, "cache_control": {"type": "ephemeral"}},
        ]
    return [
        {"role": "system", "content": system_blocks},
        {"role": "user", "content": user_message},
    ]


def _extract_usage(response: Any) -> Dict[str, int]:
    usage = getattr(response, "usage", None) or {}
    if hasattr(usage, "model_dump"):
        usage = usage.model_dump()
    elif not isinstance(usage, dict):
        usage = vars(usage)
    input_tokens = usage.get("prompt_tokens") or usage.get("input_tokens") or 0
    output_tokens = usage.get("completion_tokens") or usage.get("output_tokens") or 0
    cache_read = (
        usage.get("cache_read_input_tokens")
        or (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
        or 0
    )
    cache_creation = usage.get("cache_creation_input_tokens", 0) or 0
    return {
        "input_tokens": int(input_tokens),
        "output_tokens": int(output_tokens),
        "cache_read_tokens": int(cache_read),
        "cache_creation_tokens": int(cache_creation),
    }


def _is_auth_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return (
        "invalid authentication credentials" in msg
        or "authenticationerror" in msg
        or "unauthorized" in msg
    )


def _status_code(exc: BaseException) -> Optional[int]:
    """The HTTP status litellm put on the error (its own field, else its response's); None if none."""
    for code in (getattr(exc, "status_code", None),
                 getattr(getattr(exc, "response", None), "status_code", None)):
        if isinstance(code, int) and not isinstance(code, bool):
            return code
    return None


def _is_rate_limit(exc: Exception) -> bool:
    """A rate limit only by class or status code, never by the error text.

    litellm 1.83 maps a 429 answered before the stream to litellm.RateLimitError
    (status_code 429, response.status_code 429). Its text says nothing reliable:
    APIConnectionError (status_code 500) can carry a traceback whose line numbers hold
    "429" (e.g. 1429). A mid-stream SSE `error` event of type rate_limit_error arrives
    as InternalServerError (status_code 500, the event's type dropped, only its message
    kept): not a rate limit here, the node RetryPolicy retries it (docs/os/decisions.md).

    Never raises: it runs inside call_llm's except block, so an exception of its own would
    replace the error being handled. An error that cannot be inspected (a `response` or
    `status_code` property that raises) is not a rate limit, and the caller re-raises it.
    """
    try:
        return isinstance(exc, litellm.RateLimitError) or _status_code(exc) == 429
    except Exception:
        return False


# Longest legitimate call seen: kb_curator, ~101 s (2026-11-22). The deadline is a
# hang guard, not a budget: generous, overridable per environment.
DEFAULT_DEADLINE_S = 600.0
# Per network read. Anthropic sends a ping every few seconds while it works, so a
# read only waits this long when the connection is really dead.
READ_TIMEOUT_S = 120.0
CONNECT_TIMEOUT_S = 30.0
# Smallest PIPELINE_LLM_DEADLINE_S taken as meant. Below one second no request can get even
# its first byte back, so every call would fail on the deadline and burn all its retries: such
# a value (0.001, or a unit mixed up) is a mistake. 1 s still lets the tests run the deadline
# fast against the local fake server.
MIN_DEADLINE_S = 1.0
# Largest PIPELINE_LLM_DEADLINE_S taken as meant: one day. The deadline is a hang guard (longest
# call ~101 s), so no real value comes near it. Above threading.TIMEOUT_MAX (~9.2e9 s) the worker
# join raises OverflowError on every call, which is not transient, so the node fails without retry;
# a huge value (1e10, 1e300) is a mistake like a sub-second one and falls back to the default.
MAX_DEADLINE_S = 86400.0
# Bad PIPELINE_LLM_DEADLINE_S values already warned about: _deadline_s runs on every request.
_DEADLINE_WARNED: set = set()


def _deadline_s() -> float:
    raw = os.environ.get("PIPELINE_LLM_DEADLINE_S", "").strip()
    if not raw:
        return DEFAULT_DEADLINE_S
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not (MIN_DEADLINE_S <= value <= MAX_DEADLINE_S):  # also rejects nan and inf
        if raw not in _DEADLINE_WARNED:  # once per process for a given bad value
            _DEADLINE_WARNED.add(raw)
            print(f"[llm] WARNING: PIPELINE_LLM_DEADLINE_S={raw!r} is not a number from "
                  f"{MIN_DEADLINE_S:.0f} to {MAX_DEADLINE_S:.0f} s; using {DEFAULT_DEADLINE_S:.0f} s",
                  file=sys.stderr)
        return DEFAULT_DEADLINE_S
    return value


class IncompleteStreamError(ConnectionError):
    """The stream ended without the provider's stop reason (no message_delta): the reply
    was cut. Never a success. A ConnectionError, so the node RetryPolicy retries it."""


class LLMPausedError(IncompleteStreamError):
    """The provider still answered stop_reason="pause_turn" after MAX_PAUSE_CONTINUATIONS
    continuations: the reply is unfinished. Fails like a cut stream (never partial text)."""

    provider_stop_reason = "pause_turn"


class LLMDeadlineError(TimeoutError):
    """The stream ran past the wall-clock deadline (pings kept every read alive).
    A TimeoutError (= socket.timeout), so the node RetryPolicy retries it."""


def _provider_finished(stream: Any) -> bool:
    """True only when the provider itself sent a stop reason.

    litellm's CustomStreamWrapper invents finish_reason="stop" on the last chunk when
    the body ends early (litellm 1.83 finish_reason_handler), so the chunks cannot tell
    a finished reply from a cut one. Its received_finish_reason/intermittent_finish_reason
    are set only from the provider's message_delta. If a litellm upgrade drops those
    attributes this fails closed (every call raises) and tests/test_llm_stream_real.py
    shows it.
    """
    return bool(getattr(stream, "received_finish_reason", None)
                or getattr(stream, "intermittent_finish_reason", None))


# How many times call_llm continues a turn the provider paused (stop_reason "pause_turn":
# its server-side tool loop, e.g. web_search, hit its iteration limit). Small and fixed: each
# request already runs up to ~10 server tool iterations, and all of them share one deadline.
MAX_PAUSE_CONTINUATIONS = 3


def _hook_provider_events(stream: Any, events: List[Dict[str, Any]]) -> bool:
    """Record every raw provider SSE event (the JSON dict) before litellm parses it.

    litellm maps Anthropic's stop reasons to OpenAI finish reasons and maps the unknown
    "pause_turn" to "stop", so the parsed chunks cannot tell a paused turn from a finished
    one. CustomStreamWrapper.completion_stream is litellm's Anthropic ModelResponseIterator;
    its chunk_parser(chunk=...) receives each event dict as decoded from the SSE `data:`
    line, message_delta (delta.stop_reason) included. Shadowing that method on this one
    instance (no global patch) sees the events in order. False when the stream has no such
    parser (a fake, or a litellm upgrade that moved it); callers then cannot see a pause.
    """
    iterator = getattr(stream, "completion_stream", None)
    parse = getattr(iterator, "chunk_parser", None)
    if not callable(parse):
        return False

    def recording_parser(chunk: Dict[str, Any]) -> Any:
        if isinstance(chunk, dict):
            events.append(chunk)
        return parse(chunk=chunk)

    try:
        iterator.chunk_parser = recording_parser
    except (AttributeError, TypeError):
        return False
    return True


def _provider_stop_reason(events: List[Dict[str, Any]]) -> Optional[str]:
    """The stop reason the provider itself sent (last message_delta), unmapped."""
    for ev in reversed(events):
        if ev.get("type") == "message_delta":
            return (ev.get("delta") or {}).get("stop_reason")
    return None


def _content_blocks(events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The assistant content blocks of one streamed reply, in Anthropic's own shape
    (text, server_tool_use, web_search_tool_result, ...), rebuilt from the raw events:
    what Anthropic says to send back as the assistant turn to continue a pause_turn."""
    blocks: Dict[int, Dict[str, Any]] = {}
    partial_json: Dict[int, str] = {}
    for ev in events:
        kind, i = ev.get("type"), ev.get("index")
        if kind == "content_block_start" and isinstance(i, int):
            blocks[i] = json.loads(json.dumps(ev.get("content_block") or {}))
        elif kind == "content_block_delta" and i in blocks:
            delta, block = ev.get("delta") or {}, blocks[i]
            dtype = delta.get("type")
            if dtype == "text_delta":
                block["text"] = block.get("text", "") + delta.get("text", "")
            elif dtype == "input_json_delta":
                partial_json[i] = partial_json.get(i, "") + (delta.get("partial_json") or "")
            elif dtype == "citations_delta" and delta.get("citation") is not None:
                # A text block may start with "citations": null.
                block["citations"] = (block.get("citations") or []) + [delta["citation"]]
            elif dtype == "thinking_delta":
                block["thinking"] = block.get("thinking", "") + delta.get("thinking", "")
            elif dtype == "signature_delta":
                block["signature"] = delta.get("signature", "")
    for i, raw in partial_json.items():
        # The stream ended with the provider's stop reason, yet a tool input is not whole
        # JSON: treat it like a cut stream (transient, the node RetryPolicy retries it).
        try:
            value = json.loads(raw)
        except ValueError:
            value = None
        if not isinstance(value, dict):
            raise IncompleteStreamError(
                f"LLM stream gave an unreadable {blocks[i].get('type')} input ({len(raw)} chars): reply cut")
        blocks[i]["input"] = value
    # litellm rstrips every text block of a final assistant turn, so a whitespace-only
    # block (e.g. "\n\n" before a server_tool_use) would go out empty: a 400 from the API.
    return [blocks[i] for i in sorted(blocks)
            if not (blocks[i].get("type") == "text" and not blocks[i].get("text", "").strip())]


def _sum_responses(done: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Tokens, cost and web_search requests of completed responses (see _account)."""
    total: Dict[str, Any] = {}
    for d in done:
        for key, value in d["usage"].items():
            total[key] = total.get(key, 0) + value
    # One response whose price is unknown makes the whole cost unknown (0.0, as before).
    total["cost_usd"] = 0.0 if any(d["cost_usd"] is None for d in done) else sum(d["cost_usd"] for d in done)
    total["web_search_requests"] = sum(d["web_search_requests"] for d in done)
    return total


def _account(resp: Any, billing_mode: str, model: str) -> Dict[str, Any]:
    """What one completed (billed) response used. cost_usd None: not computable."""
    cost: Optional[float] = 0.0
    if billing_mode != "subscription":
        try:
            cost = float(litellm.completion_cost(completion_response=resp))
        except Exception as cost_exc:  # the call succeeded; only its price is unknown
            print(f"[llm] WARNING: cost not computed for {model}: {type(cost_exc).__name__}: {cost_exc}",
                  file=sys.stderr)
            cost = None
    return {"usage": _extract_usage(resp), "cost_usd": cost, "web_search_requests": _web_search_requests(resp)}


def _web_search_requests(resp: Any) -> int:
    stu = getattr(getattr(resp, "usage", None), "server_tool_use", None)
    if isinstance(stu, dict):
        return int(stu.get("web_search_requests") or 0)
    return int(getattr(stu, "web_search_requests", 0) or 0)


def _unwrap(exc: BaseException) -> BaseException:
    # litellm wraps errors raised after the first chunk in MidStreamFallbackError, a class
    # graph._is_transient does not know; the original is what it classifies. In litellm 1.83
    # every mid-stream SSE `error` event (rate_limit_error and invalid_request too) arrives
    # as InternalServerError (500), so the node RetryPolicy retries it, not the inner backoff
    # (_is_rate_limit decides by status code, whatever the event's message says).
    original = getattr(exc, "original_exception", None)
    if type(exc).__name__ == "MidStreamFallbackError" and isinstance(original, Exception):
        return original
    return exc


def _stream_completion(kwargs: Dict[str, Any], progress: Dict[str, int],
                       deadline_at: Optional[float] = None,
                       events: Optional[List[Dict[str, Any]]] = None) -> Any:
    """Run the request as a stream and rebuild one non-streaming response.

    Streaming, not a plain request: since 2026-12-03 Anthropic closes a non-streaming
    request that has sent no response bytes after ~60 s ("Server disconnected without
    sending a response"), and kb_curator's calls take 75-100 s (docs/os/decisions.md).

    The stream is read on a worker thread so a wall-clock deadline holds even when
    pings keep every read alive; past it, the HTTP client is closed and
    LLMDeadlineError raised. `progress` counts chunks and text chars received, for the
    usage log when the stream fails midway. `deadline_at` (time.monotonic()) is the end of
    the whole call when it spans several requests (pause_turn continuations); default: one
    full deadline from now. `events`, when given, receives the raw provider events
    (_hook_provider_events); it stays empty when they cannot be read.
    """
    http = httpx.Client(timeout=httpx.Timeout(READ_TIMEOUT_S, connect=CONNECT_TIMEOUT_S))
    box: Dict[str, Any] = {}

    def consume() -> None:
        try:
            stream = litellm.completion(**kwargs, stream=True, stream_options={"include_usage": True},
                                        timeout=READ_TIMEOUT_S, client=HTTPHandler(client=http))
            if events is not None:
                _hook_provider_events(stream, events)
            chunks = []
            for c in stream:
                chunks.append(c)
                progress["chunks"] += 1
                if c.choices and c.choices[0].delta and c.choices[0].delta.content:
                    progress["chars"] += len(c.choices[0].delta.content)
            box["stream"], box["chunks"] = stream, chunks
        except BaseException as exc:  # handed to the calling thread
            box["error"] = exc

    deadline = _deadline_s()
    if deadline_at is None:
        deadline_at = time.monotonic() + deadline
    remaining = deadline_at - time.monotonic()
    if remaining <= 0:
        http.close()
        raise LLMDeadlineError(f"LLM call still running after the {deadline:.0f} s deadline "
                               f"({progress['chunks']} chunks received)")
    worker = threading.Thread(target=consume, name="llm-stream", daemon=True)
    worker.start()
    try:
        worker.join(remaining)
    finally:
        # Always, also on KeyboardInterrupt. Past the deadline this ends the worker's
        # read when bytes (pings) still arrive; on a silent connection the daemon
        # thread lives until the 120 s read timeout.
        http.close()
    if worker.is_alive():
        raise LLMDeadlineError(f"LLM stream still running after the {deadline:.0f} s deadline "
                               f"({progress['chunks']} chunks received)")
    if "error" in box:
        raise _unwrap(box["error"])
    chunks = box["chunks"]
    if not chunks or not _provider_finished(box["stream"]):
        raise IncompleteStreamError(
            f"LLM stream ended without the provider's stop reason after {len(chunks)} chunks (reply cut)")
    resp = litellm.stream_chunk_builder(chunks, messages=kwargs.get("messages"))
    if resp is None:
        raise IncompleteStreamError("LLM stream produced no response")
    _fix_server_tool_use(resp)
    return resp


def _content_text(resp: Any) -> str:
    """The reply text of one response, unstripped (continuations are joined, then stripped)."""
    content = resp.choices[0].message.content
    if isinstance(content, list):
        parts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        return "\n".join(p for p in parts if p)
    return content or ""


def _fix_server_tool_use(resp: Any) -> None:
    # stream_chunk_builder leaves usage.server_tool_use a plain dict; completion_cost
    # then fails on `.web_search_requests` and web_search cost would read 0.
    usage = getattr(resp, "usage", None)
    stu = getattr(usage, "server_tool_use", None)
    if isinstance(stu, dict):
        usage.server_tool_use = ServerToolUse(**stu)


def call_llm(
    model: str,
    system_prompt: str,
    user_message: str,
    max_tokens: int = 2000,
    tools: Optional[List[Dict[str, Any]]] = None,
    web_search: bool = False,
    long_context: bool = False,
    max_retries: int = 4,
    base_backoff_s: float = 4.0,
) -> Dict[str, Any]:
    """One LiteLLM call. Auth via env (refreshed from credentials.json each call).

    On a transient auth error we re-read the token from disk and retry once
    immediately (claude CLI may have rotated it mid-run). On rate-limit we
    exponentially back off.

    ``long_context``: opt into Anthropic's 1M-token tier via
    ``context-1m-2025-08-07``. Set True only when input genuinely exceeds the
    default 200k cap. The tier is gated on subscription accounts; opting in
    without the "Extra usage" billing add-on returns a misleading
    ``rate_limit_error: "Extra usage is required for long context requests"``
    even on tiny requests — so we keep it off by default.
    """
    bound = _BACKEND.get()
    if bound is not None:
        return bound(model=model, system_prompt=system_prompt, user_message=user_message,
                     max_tokens=max_tokens, web_search=web_search, tools=tools)
    effective_tools: List[Dict[str, Any]] = list(tools or [])
    if web_search and not any(t.get("type", "").startswith("web_search") for t in effective_tools):
        effective_tools.append({"type": "web_search_20250305", "name": "web_search"})

    attempt = 0
    last_exc: Optional[Exception] = None
    # Completed (billed) responses of earlier attempts that failed later, e.g. a 429 on a
    # pause_turn continuation: the result's tokens and cost include them. Each usage.jsonl
    # record carries only its own attempt's responses, so the log sums without double counting.
    carried: List[Dict[str, Any]] = []

    while attempt <= max_retries:
        billing_mode = _refresh_auth()
        messages = _build_messages(system_prompt, user_message, billing_mode)
        kwargs: Dict[str, Any] = {
            "model": f"anthropic/{model}",
            "messages": messages,
            "max_tokens": max_tokens,
        }
        if billing_mode == "subscription":
            # `oauth-2025-04-20` is the subscription-billing opt-in. Always on.
            # `context-1m-2025-08-07` unlocks Sonnet 4 family's 1M-token
            # context window — only attached when the caller explicitly asks
            # for it. Sending it on small requests causes Anthropic to reject
            # with `rate_limit_error: "Extra usage is required for long
            # context requests"` unless the subscription has the long-context
            # billing add-on enabled.
            beta = ["oauth-2025-04-20"]
            if long_context:
                beta.append("context-1m-2025-08-07")
            kwargs["extra_headers"] = {"anthropic-beta": ",".join(beta)}
        if effective_tools:
            kwargs["tools"] = effective_tools

        call_id = record_start(model)
        t0 = time.time()
        progress = {"chunks": 0, "chars": 0}
        done: List[Dict[str, Any]] = []  # this attempt's completed responses (_account)
        try:
            # One deadline for the whole attempt: the first request and its continuations.
            deadline_at = time.monotonic() + _deadline_s()
            responses: List[Any] = []
            read_events = True  # all raw provider events seen, for every request
            provider_stop: Optional[str] = None
            assistant_blocks: List[Dict[str, Any]] = []
            while True:
                events: List[Dict[str, Any]] = []
                resp = _stream_completion(kwargs, progress, deadline_at, events)
                responses.append(resp)
                done.append(_account(resp, billing_mode, model))
                # Only a seen message_delta (the provider's stop reason) proves the events were
                # read; without it a paused turn would look finished.
                read_events = read_events and any(ev.get("type") == "message_delta" for ev in events)
                provider_stop = _provider_stop_reason(events) if events else None
                if provider_stop != "pause_turn":
                    break
                if len(responses) > MAX_PAUSE_CONTINUATIONS:
                    raise LLMPausedError(
                        f"LLM turn still paused (pause_turn) after {MAX_PAUSE_CONTINUATIONS} "
                        f"continuations (reply unfinished)")
                # Anthropic's documented continuation: send the paused assistant content
                # (server_tool_use / web_search_tool_result blocks included) back as the
                # assistant turn, same tools, and let the model go on.
                added = _content_blocks(events)
                if not added:
                    # This reply paused and added nothing (no blocks, or whitespace-only text).
                    # On the first request litellm drops the empty assistant turn and would resend
                    # the original request; on a continuation the same request would be re-sent
                    # until the bound. Either way: fail now, like a cut stream.
                    raise IncompleteStreamError(
                        f"LLM turn paused (pause_turn) with no new assistant content to continue from "
                        f"(request {len(responses)}, reply cut)")
                assistant_blocks = assistant_blocks + added
                if assistant_blocks and assistant_blocks[-1].get("type") == "text":
                    # The API rejects a final assistant turn that ends in whitespace.
                    assistant_blocks[-1]["text"] = assistant_blocks[-1].get("text", "").rstrip()
                kwargs = {**kwargs, "messages": messages + [{"role": "assistant", "content": assistant_blocks}]}
            if not read_events and any(str(t.get("type", "")).startswith("web_search")
                                       for t in effective_tools):
                # Without the raw events a paused web_search turn looks finished: fail closed.
                raise RuntimeError("LLM provider events not readable from the litellm stream "
                                   "(CustomStreamWrapper.completion_stream.chunk_parser); a pause_turn "
                                   "could not be told from a finished reply")
            duration = time.time() - t0
            choice = resp.choices[0]
            text = "".join(_content_text(r) for r in responses).strip()
            this_attempt = _sum_responses(done)
            record_end(call_id, {k: this_attempt[k] for k in done[0]["usage"]}, this_attempt["cost_usd"], duration)
            whole_call = _sum_responses(carried + done)
            usage = {k: whole_call[k] for k in done[0]["usage"]}
            cost_usd = whole_call["cost_usd"]
            result: Dict[str, Any] = {
                "text": text,
                "duration_s": duration,
                **usage,
                "cost_usd": cost_usd,
                "billing_mode": billing_mode,
                "model": model,
                # litellm's mapped value (stop/length/...), as before. The provider's own
                # value is provider_stop_reason, present only when its events were read.
                "stop_reason": getattr(choice, "finish_reason", None),
                "attempts": attempt + 1,
            }
            if read_events:
                result.update(provider_stop_reason=provider_stop,
                              continuations=len(responses) - 1,
                              web_search_requests=whole_call["web_search_requests"])
            return result
        except Exception as exc:
            # A stream that failed midway still cost tokens; the log says how far it got. Responses
            # this attempt completed before the failure (e.g. a paused turn at the bound, or the
            # first request before a 429 on its continuation) were billed: their usage is logged.
            billed = {**_sum_responses(done), "completed_requests": len(done)} if done else {}
            record_error(call_id, exc, stream_chunks=progress["chunks"], stream_chars=progress["chars"], **billed)
            carried.extend(done)
            last_exc = exc
            if _is_auth_error(exc) and attempt < max_retries:
                # Token may have rotated — re-read on next loop iteration.
                attempt += 1
                continue
            # Our own stream errors are never rate limits (they carry no status code either);
            # the node RetryPolicy handles them.
            if (not isinstance(exc, (IncompleteStreamError, LLMDeadlineError))
                    and _is_rate_limit(exc) and attempt < max_retries):
                wait = base_backoff_s * (2 ** attempt)
                time.sleep(wait)
                attempt += 1
                continue
            raise

    assert last_exc is not None
    raise last_exc


def append_metric(jsonl_path: Path, row: Dict[str, Any]) -> Dict[str, Any]:
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    with jsonl_path.open("a") as f:
        f.write(json.dumps(row) + "\n")
    return row

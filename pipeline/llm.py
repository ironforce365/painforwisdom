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


def _is_rate_limit(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "rate_limit" in msg or "ratelimiterror" in msg or "429" in msg


# Longest legitimate call seen: kb_curator, ~101 s (2026-11-22). The deadline is a
# hang guard, not a budget: generous, overridable per environment.
DEFAULT_DEADLINE_S = 600.0
# Per network read. Anthropic sends a ping every few seconds while it works, so a
# read only waits this long when the connection is really dead.
READ_TIMEOUT_S = 120.0
CONNECT_TIMEOUT_S = 30.0


def _deadline_s() -> float:
    raw = os.environ.get("PIPELINE_LLM_DEADLINE_S", "").strip()
    if not raw:
        return DEFAULT_DEADLINE_S
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not (0 < value < math.inf):  # also rejects nan
        print(f"[llm] WARNING: PIPELINE_LLM_DEADLINE_S={raw!r} is not a positive finite number; "
              f"using {DEFAULT_DEADLINE_S:.0f} s", file=sys.stderr)
        return DEFAULT_DEADLINE_S
    return value


class IncompleteStreamError(ConnectionError):
    """The stream ended without the provider's stop reason (no message_delta): the reply
    was cut. Never a success. A ConnectionError, so the node RetryPolicy retries it."""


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


def _unwrap(exc: BaseException) -> BaseException:
    # litellm wraps errors raised after the first chunk in MidStreamFallbackError, a class
    # graph._is_transient does not know; the original is what it classifies. In litellm 1.83
    # every mid-stream SSE `error` event (rate_limit_error and invalid_request too) arrives
    # as InternalServerError (500), so the node RetryPolicy retries it, not the inner backoff.
    original = getattr(exc, "original_exception", None)
    if type(exc).__name__ == "MidStreamFallbackError" and isinstance(original, Exception):
        return original
    return exc


def _stream_completion(kwargs: Dict[str, Any], progress: Dict[str, int]) -> Any:
    """Run the request as a stream and rebuild one non-streaming response.

    Streaming, not a plain request: since 2026-12-03 Anthropic closes a non-streaming
    request that has sent no response bytes after ~60 s ("Server disconnected without
    sending a response"), and kb_curator's calls take 75-100 s (docs/os/decisions.md).

    The stream is read on a worker thread so a wall-clock deadline holds even when
    pings keep every read alive; past it, the HTTP client is closed and
    LLMDeadlineError raised. `progress` counts chunks and text chars received, for the
    usage log when the stream fails midway.
    """
    http = httpx.Client(timeout=httpx.Timeout(READ_TIMEOUT_S, connect=CONNECT_TIMEOUT_S))
    box: Dict[str, Any] = {}

    def consume() -> None:
        try:
            stream = litellm.completion(**kwargs, stream=True, stream_options={"include_usage": True},
                                        timeout=READ_TIMEOUT_S, client=HTTPHandler(client=http))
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
    worker = threading.Thread(target=consume, name="llm-stream", daemon=True)
    worker.start()
    try:
        worker.join(deadline)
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
        try:
            resp = _stream_completion(kwargs, progress)
            duration = time.time() - t0
            choice = resp.choices[0]
            content = choice.message.content
            if isinstance(content, list):
                text_parts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
                text = "\n".join(p for p in text_parts if p).strip()
            else:
                text = (content or "").strip()
            usage = _extract_usage(resp)
            cost_usd = 0.0
            if billing_mode != "subscription":
                try:
                    cost_usd = float(litellm.completion_cost(completion_response=resp))
                except Exception as cost_exc:  # the call succeeded; only its price is unknown
                    print(f"[llm] WARNING: cost not computed for {model}: {type(cost_exc).__name__}: {cost_exc}",
                          file=sys.stderr)
                    cost_usd = 0.0
            record_end(call_id, usage, cost_usd, duration)
            return {
                "text": text,
                "duration_s": duration,
                **usage,
                "cost_usd": cost_usd,
                "billing_mode": billing_mode,
                "model": model,
                "stop_reason": getattr(choice, "finish_reason", None),
                "attempts": attempt + 1,
            }
        except Exception as exc:
            # A stream that failed midway still cost tokens; the log says how far it got.
            record_error(call_id, exc, stream_chunks=progress["chunks"], stream_chars=progress["chars"])
            last_exc = exc
            if _is_auth_error(exc) and attempt < max_retries:
                # Token may have rotated — re-read on next loop iteration.
                attempt += 1
                continue
            # Our own stream errors are never rate limits, though their message may hold
            # "429" (e.g. "after 1429 chunks"); the node RetryPolicy handles them.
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

"""A local fake of Anthropic's /v1/messages (SSE when stream=true), for driving the real
litellm in tests. The scenario is a word in the user message. Started by tests only."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Tuple

START_USAGE = {"input_tokens": 50, "output_tokens": 1, "cache_read_input_tokens": 30, "cache_creation_input_tokens": 4}
WEB_USAGE = {"input_tokens": 9000, "output_tokens": 70, "cache_read_input_tokens": 30, "cache_creation_input_tokens": 4,
             "server_tool_use": {"web_search_requests": 1}}
WEB_CONTENT = [
    {"type": "text", "text": "Let me search."},
    {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "x"}},
    {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_1",
     "content": [{"type": "web_search_result", "url": "https://example.com", "title": "t", "encrypted_content": "e",
                  "page_age": None}]},
    {"type": "text", "text": "Found https://example.com."},
]


def _ev(kind: str, data: Dict[str, Any]) -> bytes:
    return f"event: {kind}\ndata: {json.dumps(data)}\n\n".encode()


def _start() -> bytes:
    return _ev("message_start", {"type": "message_start", "message": {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-4-5", "content": [],
        "stop_reason": None, "stop_sequence": None, "usage": START_USAGE}})


def _block_start(i: int, block: Dict[str, Any]) -> bytes:
    return _ev("content_block_start", {"type": "content_block_start", "index": i, "content_block": block})


def _text_delta(i: int, s: str) -> bytes:
    return _ev("content_block_delta", {"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": s}})


def _block_stop(i: int) -> bytes:
    return _ev("content_block_stop", {"type": "content_block_stop", "index": i})


def _text_block(i: int, s: str) -> bytes:
    return _block_start(i, {"type": "text", "text": ""}) + _text_delta(i, s) + _block_stop(i)


def _end(stop: str, usage: Dict[str, Any]) -> bytes:
    return (_ev("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                                  "usage": usage})
            + _ev("message_stop", {"type": "message_stop"}))


def _web_stream() -> bytes:
    out = _start() + _text_block(0, "Let me search.")
    out += _block_start(1, {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {}})
    out += _ev("content_block_delta", {"type": "content_block_delta", "index": 1,
                                       "delta": {"type": "input_json_delta", "partial_json": "{\"query\": \"x\"}"}})
    out += _block_stop(1)
    out += _block_start(2, WEB_CONTENT[2]) + _block_stop(2)
    out += _text_block(3, "Found https://example.com.")
    return out + _end("end_turn", WEB_USAGE)


# Every request body received, in order (the pause_turn tests read the continuation).
REQUESTS: List[Dict[str, Any]] = []


def _search_blocks(i: int, n: int) -> bytes:
    """A server_tool_use (input streamed as input_json_delta) and its web_search_tool_result."""
    tool_id = f"srvtoolu_p{n}"
    out = _block_start(i, {"type": "server_tool_use", "id": tool_id, "name": "web_search", "input": {}})
    out += _ev("content_block_delta", {"type": "content_block_delta", "index": i,
                                       "delta": {"type": "input_json_delta", "partial_json": "{\"query\": "}})
    out += _ev("content_block_delta", {"type": "content_block_delta", "index": i,
                                       "delta": {"type": "input_json_delta", "partial_json": f"\"q{n}\"}}"}})
    out += _block_stop(i)
    result = {"type": "web_search_tool_result", "tool_use_id": tool_id,
              "content": [{"type": "web_search_result", "url": f"https://example.com/{n}", "title": "t",
                           "encrypted_content": "e", "page_age": None}]}
    return out + _block_start(i + 1, result) + _block_stop(i + 1)


def _pause_usage(searches: int) -> Dict[str, Any]:
    return {"input_tokens": 1000, "output_tokens": 20, "cache_read_input_tokens": 30,
            "cache_creation_input_tokens": 4, "server_tool_use": {"web_search_requests": searches}}


# Pause scenarios, matched in this order against the first user message.
PAUSE_SCENARIOS = ("PAUSE429", "PAUSEWS", "PAUSEBADJSON", "PAUSE1", "PAUSEALWAYS",
                   "PAUSECITENULL", "PAUSENOCONTENT", "PAUSEBLANKONLY", "PAUSETHENNONE", "PAUSETHENBLANK")
# Scenarios that already answered their one 429 (PAUSE429); tests clear it.
RATE_LIMITED: set = set()


def _pause_stream(scenario: str, assistant: Any) -> bytes:
    """PAUSE1: pauses once, then the continuation ends the turn. PAUSEALWAYS: never ends.
    PAUSE429: PAUSE1 whose first continuation gets a 429 (sent by the handler).
    PAUSEWS: PAUSE1 whose paused reply holds a whitespace-only text block before the search.
    PAUSEBADJSON: pauses with a server_tool_use whose streamed input is not whole JSON.
    `assistant` is the trailing assistant turn sent back (None on the first request)."""
    done = 0 if assistant is None else json.dumps(assistant).count('"server_tool_use"')
    extra = _extra_pause_stream(scenario, done)
    if extra is not None:
        return extra
    if scenario == "PAUSEBADJSON":
        out = _start() + _block_start(0, {"type": "server_tool_use", "id": "srvtoolu_bad", "name": "web_search",
                                          "input": {}})
        out += _ev("content_block_delta", {"type": "content_block_delta", "index": 0,
                                           "delta": {"type": "input_json_delta", "partial_json": "{\"query\": "}})
        return out + _block_stop(0) + _end("pause_turn", _pause_usage(0))
    if scenario in ("PAUSE1", "PAUSE429", "PAUSEWS") and done:
        out = _start() + _search_blocks(0, done) + _text_block(2, "Found https://example.com.")
        return out + _end("end_turn", _pause_usage(1))
    if scenario == "PAUSEWS":
        out = _start() + _text_block(0, "Let me search.") + _text_block(1, "\n\n")
        return out + _search_blocks(2, done) + _end("pause_turn", _pause_usage(1))
    out = _start() + (_text_block(0, "Let me search. ") if not done else _text_block(0, "More. "))
    return out + _search_blocks(1, done) + _end("pause_turn", _pause_usage(1))


def _extra_pause_stream(scenario: str, done: int) -> Any:
    """PAUSECITENULL: PAUSE1 whose paused text block starts with "citations": null and then
    gets a citations_delta. PAUSENOCONTENT: pauses with no content block at all.
    PAUSEBLANKONLY: pauses with only a whitespace-only text block. PAUSETHENNONE / PAUSETHENBLANK:
    the first reply pauses with content (as PAUSEALWAYS), every continuation pauses with no
    content block / only a whitespace-only text block. None for other scenarios."""
    if scenario in ("PAUSETHENNONE", "PAUSETHENBLANK") and done:
        blank = _text_block(0, "\n\n") if scenario == "PAUSETHENBLANK" else b""
        return _start() + blank + _end("pause_turn", _pause_usage(0))
    if scenario == "PAUSECITENULL" and done:
        out = _start() + _search_blocks(0, done) + _text_block(2, "Found https://example.com.")
        return out + _end("end_turn", _pause_usage(1))
    if scenario == "PAUSECITENULL":
        citation = {"type": "web_search_result_location", "url": "https://example.com/c", "title": "t",
                    "encrypted_index": "e", "cited_text": "c"}
        out = _start() + _block_start(0, {"type": "text", "text": "", "citations": None})
        out += _text_delta(0, "Let me search. ")
        out += _ev("content_block_delta", {"type": "content_block_delta", "index": 0,
                                           "delta": {"type": "citations_delta", "citation": citation}})
        out += _block_stop(0)
        return out + _search_blocks(1, done) + _end("pause_turn", _pause_usage(1))
    if scenario == "PAUSENOCONTENT":
        return _start() + _end("pause_turn", _pause_usage(0))
    if scenario == "PAUSEBLANKONLY":
        return _start() + _text_block(0, "\n\n") + _end("pause_turn", _pause_usage(0))
    return None


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_: Any) -> None:
        pass

    def do_POST(self) -> None:  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        REQUESTS.append(body)
        first_user = next(m for m in body["messages"] if m["role"] == "user")["content"]
        last = body["messages"][-1]
        assistant = last["content"] if last["role"] == "assistant" else None
        user = body["messages"][-1]["content"]
        user = user if isinstance(user, str) else json.dumps(user)
        first_user = first_user if isinstance(first_user, str) else json.dumps(first_user)
        scenario = next((sc for sc in PAUSE_SCENARIOS if sc in first_user), None)
        if body.get("stream") and scenario == "PAUSE429" and assistant is not None and scenario not in RATE_LIMITED:
            RATE_LIMITED.add(scenario)
            return self._json(429, {"type": "error", "error": {"type": "rate_limit_error", "message": "Slow down"}})
        if body.get("stream") and scenario:
            self._sse_headers()
            self.wfile.write(_pause_stream(scenario, assistant))
            self.wfile.flush()
            return None
        if not body.get("stream"):
            return self._nonstream(user)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self._stream(user)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, status: int, payload: Dict[str, Any]) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _sse_headers(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()

    def _stream(self, user: str) -> None:
        w = self.wfile
        if "TRUNC" in user:  # a clean EOF after half the text: no message_delta, no message_stop
            w.write(_start() + _block_start(0, {"type": "text", "text": ""}) + _text_delta(0, "Partial report, Themes:"))
        elif "WEB" in user:
            w.write(_web_stream())
        elif "ERROR" in user:  # Anthropic reports a failure after the 200 as an `error` event
            w.write(_start() + _block_start(0, {"type": "text", "text": ""}) + _text_delta(0, "half ")
                    + _ev("error", {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}))
        elif "RATELIMIT" in user:
            w.write(_start() + _block_start(0, {"type": "text", "text": ""}) + _text_delta(0, "half ")
                    + _ev("error", {"type": "error", "error": {
                        "type": "rate_limit_error",
                        "message": "rate_limit_error: 429 Too Many Requests, number of request tokens has "
                                   "exceeded your per-minute rate limit"}}))
        elif "MAXTOK" in user:
            w.write(_start() + _text_block(0, "cut at the limit") + _end("max_tokens", {"output_tokens": 100}))
        elif "STALL" in user:  # starts, then only pings: every read succeeds, the reply never comes
            w.write(_start() + _block_start(0, {"type": "text", "text": ""}) + _text_delta(0, "thinking"))
            w.flush()
            for _ in range(600):
                time.sleep(0.05)
                w.write(_ev("ping", {"type": "ping"}))
                w.flush()
        else:
            w.write(_start() + _text_block(0, "Hello world.") + _end("end_turn", {"output_tokens": 7}))
        w.flush()

    def _nonstream(self, user: str) -> None:
        if "WEB" in user:
            content, usage = WEB_CONTENT, WEB_USAGE
        else:
            content = [{"type": "text", "text": "Hello world."}]
            usage = {**START_USAGE, "output_tokens": 7}
        data = json.dumps({"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-4-5",
                           "content": content, "stop_reason": "end_turn", "stop_sequence": None,
                           "usage": usage}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def start() -> Tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"

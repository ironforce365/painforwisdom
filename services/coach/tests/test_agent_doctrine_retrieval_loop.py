"""Doctrine retrieval must work on EVERY turn, not every second one.

Bug (2026-12-05): a /turn/stream turn logged doctrine_retrieve in ~40 ms with
"RuntimeError: Event loop is closed" re-raised as "Detected nested async". Cause:
llama_index's PGRetriever defaulted to use_async=True, so each sync retrieve()
ran ``asyncio.run`` on a fresh loop inside the worker thread and closed it, while
the OpenAIEmbedding reused ONE AsyncOpenAI client whose pooled connection stayed
bound to that dead loop. The next retrieve on the same retriever failed before
any network I/O; ``retrieve_doctrine_for_turn`` swallowed it and the turn ran
without doctrine.

These tests use the real retriever stack (llama_index + openai + httpx) against
a local fake OpenAI embeddings endpoint: no real model, no credentials, no
network. Only the cross-encoder is replaced by a pass-through (no model download).
The service runs on one long-lived event loop (``with TestClient(app)``), the way
uvicorn runs it, and retrieval goes through the real ``asyncio.to_thread`` calls.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip("claude_agent_sdk")
pytest.importorskip("fastapi")
pytest.importorskip("llama_index.embeddings.openai")
pytest.importorskip("llama_index.retrievers.bm25")

import agent.retrieval as retrieval  # noqa: E402
# Import the service (and so shared.perf) BEFORE the perf_lines fixture attaches
# its handler: perf._ensure_handler only sets the INFO level when the logger has
# no handler yet, so a first import under the capture handler drops info lines.
import agent.service as svc  # noqa: E402

_DIM = 16


def _fake_vector(text: str) -> list[float]:
    digest = hashlib.sha256(text.encode()).digest()
    return [b / 255.0 for b in digest[:_DIM]]


class _FakeEmbeddings(BaseHTTPRequestHandler):
    """Minimal OpenAI ``POST /v1/embeddings``. HTTP/1.1 keep-alive, like the real
    API, so the client pools the connection (the condition the bug needs)."""

    protocol_version = "HTTP/1.1"

    def do_POST(self):  # noqa: N802 - http.server API
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        inputs = body["input"] if isinstance(body["input"], list) else [body["input"]]
        out = json.dumps({
            "object": "list",
            "model": body.get("model", "fake"),
            "data": [
                {"object": "embedding", "index": i, "embedding": _fake_vector(str(x))}
                for i, x in enumerate(inputs)
            ],
            "usage": {"prompt_tokens": 1, "total_tokens": 1},
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args):  # keep test output quiet
        pass


class _PassThroughRerank:
    """Stands in for SentenceTransformerRerank: keeps fusion order, cuts to top_n."""

    def __init__(self, *args, top_n: int = 5, **kwargs):
        self.top_n = top_n

    def postprocess_nodes(self, nodes, query_bundle=None):
        return nodes[: self.top_n]


@pytest.fixture
def doctrine_index(monkeypatch, tmp_path, fixture_vault_dir):
    """A real doctrine index on disk (fixture vault, fake embeddings), wired in as
    both index dirs, with the retriever singletons reset around the test."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeEmbeddings)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake-test-key")
    monkeypatch.setenv("OPENAI_API_BASE", f"http://127.0.0.1:{server.server_port}/v1")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)

    import vault_rag.retriever as vr
    from vault_rag.builder import build_index

    monkeypatch.setattr(vr, "SentenceTransformerRerank", _PassThroughRerank)
    index_dir = tmp_path / "doctrine_index"
    build_index(fixture_vault_dir, index_dir)
    monkeypatch.setenv("COACH_DOCTRINE_INDEX_DIR", str(index_dir))
    monkeypatch.setenv("COACH_INDEX_STORAGE_DIR", str(index_dir))
    retrieval.set_doctrine_retriever_for_tests(None)
    retrieval.set_retriever_for_tests(None)
    try:
        yield index_dir
    finally:
        retrieval.set_doctrine_retriever_for_tests(None)
        retrieval.set_retriever_for_tests(None)
        server.shutdown()
        server.server_close()


@pytest.fixture
def perf_lines():
    """Capture coach.perf lines (that logger does not propagate to caplog)."""
    lines: list[str] = []

    class _Cap(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage())

    handler = _Cap()
    logger = logging.getLogger("coach.perf")
    logger.addHandler(handler)
    try:
        yield lines
    finally:
        logger.removeHandler(handler)


def _doctrine_perf(lines: list[str]) -> list[str]:
    return [line for line in lines if line.startswith("perf step=doctrine_retrieve ")]


def _retrieval_failures(caplog) -> list[logging.LogRecord]:
    return [
        r for r in caplog.records
        if r.name == "coach.retrieval" and "retrieval failed" in r.getMessage()
    ]


def test_consecutive_doctrine_retrievals_on_one_running_loop(doctrine_index, perf_lines, caplog):
    """Reproduction. On main the SECOND retrieval fails with "Event loop is
    closed" -> "Detected nested async" and returns no doctrine."""
    async def three_turns():
        out = []
        for q in ("rain comfort", "showing up when tired", "rain comfort again"):
            out.append(await asyncio.to_thread(svc._retrieve_doctrine_timed, q))
        return out

    with caplog.at_level(logging.ERROR, logger="coach.retrieval"):
        results = asyncio.run(three_turns())

    assert _retrieval_failures(caplog) == []
    for block, slugs, joined in results:
        assert "<doctrine>" in block and slugs and joined
    lines = _doctrine_perf(perf_lines)
    assert len(lines) == 3
    for line in lines:
        assert " chunks=" in line and " chunks=0" not in line
        assert "error=" not in line


def _wire_service(monkeypatch, svc, prompts: list[str], tool_results: list[list]):
    """Fake only the model side. The fakes call the REAL _compose_turn_prompt
    (doctrine via asyncio.to_thread) and the REAL search_vault tool handler, the
    way the agent's mid-turn dig-deeper call does."""
    monkeypatch.setenv("COACH_GROUNDING_GATE", "1")
    monkeypatch.setenv("COACH_DEBUG", "0")
    monkeypatch.setattr(svc, "read_user_memory", lambda user_id, text, **kw: ("", ""))
    monkeypatch.setattr(svc, "write_user_memory", lambda *a, **kw: None)

    async def fake_gate_and_guard(reply_text, **kw):
        return reply_text

    monkeypatch.setattr(svc, "_gate_and_guard", fake_gate_and_guard)

    async def _tool_call(query: str) -> None:
        res = await svc._search_vault_tool.handler({"query": query})
        tool_results.append(json.loads(res["content"][0]["text"]))

    async def fake_chat(user_id, text):
        query, slugs = await svc._compose_turn_prompt(user_id, text)
        prompts.append(query)
        await _tool_call(text)
        return "ok", slugs

    async def fake_stream(user_id, text):
        query, slugs = await svc._compose_turn_prompt(user_id, text)
        prompts.append(query)
        svc._stream_sources.get().extend(slugs)
        await _tool_call(text)
        yield "ok"

    monkeypatch.setattr(svc, "_chat_with_agent", fake_chat)
    monkeypatch.setattr(svc, "_stream_agent", fake_stream)


def test_turn_and_turn_stream_get_doctrine_on_every_turn(
    doctrine_index, monkeypatch, perf_lines, caplog
):
    """/turn and /turn/stream (the Telegram path), one long-lived loop, each turn
    doing pre-retrieval plus one search_vault tool call on the doctrine index."""
    from fastapi.testclient import TestClient

    prompts: list[str] = []
    tool_results: list[list] = []
    _wire_service(monkeypatch, svc, prompts, tool_results)

    turns = [
        ("/turn", "how do I handle comfort in the rain?"),
        ("/turn", "I skipped my run again"),
        ("/turn/stream", "rain and comfort, again"),
        ("/turn/stream", "showing up when I do not feel like it"),
    ]
    with caplog.at_level(logging.ERROR, logger="coach.retrieval"), TestClient(svc.app) as client:
        for path, text in turns:
            r = client.post(path, json={"user_id": "u1", "text": text, "channel": "test"})
            assert r.status_code == 200
            if path == "/turn":
                assert r.json()["reply"] == "ok"
            else:
                lines = [json.loads(x) for x in r.text.splitlines() if x]
                assert {"delta": "ok"} in lines
                assert lines[-1] == {"done": True, "crisis": False}

    assert _retrieval_failures(caplog) == []
    assert len(prompts) == len(turns)
    for p in prompts:
        assert "<doctrine>" in p
    assert len(tool_results) == len(turns)
    for res in tool_results:
        assert res, "search_vault returned no doctrine"
    lines = _doctrine_perf(perf_lines)
    assert len(lines) == len(turns)
    for line in lines:
        assert " chunks=0" not in line and "error=" not in line


def test_doctrine_perf_line_carries_chunks_on_success(monkeypatch, perf_lines):
    class _Node:
        def __init__(self, text, slug):
            self.text, self.metadata, self.score = text, {"slug": slug}, 1.0

        def get_content(self):
            return self.text

    class _Fake:
        def retrieve(self, q):
            return [_Node("Principle one.", "p1"), _Node("Principle two.", "p2")]

    retrieval.set_doctrine_retriever_for_tests(_Fake())
    try:
        asyncio.run(asyncio.to_thread(svc._retrieve_doctrine_timed, "secret user words"))
    finally:
        retrieval.set_doctrine_retriever_for_tests(None)
    (line,) = _doctrine_perf(perf_lines)
    assert " chunks=2" in line
    assert "error=" not in line
    assert "secret" not in line and "Principle" not in line  # numbers only


def test_doctrine_perf_line_carries_error_class_on_failure(monkeypatch, perf_lines):
    class _Boom:
        def retrieve(self, q):
            raise RuntimeError("Event loop is closed")

    retrieval.set_doctrine_retriever_for_tests(_Boom())
    try:
        out = asyncio.run(asyncio.to_thread(svc._retrieve_doctrine_timed, "secret user words"))
    finally:
        retrieval.set_doctrine_retriever_for_tests(None)
    assert out == ("", [], [])  # behaviour unchanged: the turn goes on without doctrine
    (line,) = _doctrine_perf(perf_lines)
    assert " chunks=0" in line
    assert " error=RuntimeError" in line
    assert "secret" not in line and "loop is closed" not in line  # class name only


# --- Follow-up (review of PR 209, point 6) -----------------------------------


def _step_perf(lines: list[str], step: str) -> list[str]:
    return [line for line in lines if line.startswith(f"perf step={step} ")]


class _Node:
    def __init__(self, text, slug):
        self.text, self.metadata, self.score = text, {"slug": slug}, 1.0

    def get_content(self):
        return self.text


class _TwoChunks:
    def retrieve(self, q):
        return [_Node("Chunk one.", "c1"), _Node("Chunk two.", "c2")]


class _Boom:
    def retrieve(self, q):
        raise RuntimeError("Event loop is closed")


def _no_stats_retrieval(text):
    """A retrieval function without the stats= parameter (an old or swapped-in
    implementation): calling it with stats= raises TypeError."""
    return "<doctrine>\nnever injected\n</doctrine>", ["s1"], [("D1", "never injected")]


def test_doctrine_retrieval_without_stats_param_degrades(monkeypatch, perf_lines):
    monkeypatch.setattr(svc, "retrieve_doctrine_for_turn", _no_stats_retrieval)
    out = asyncio.run(asyncio.to_thread(svc._retrieve_doctrine_timed, "secret user words"))
    assert out == ("", [], [])
    (line,) = _doctrine_perf(perf_lines)
    assert " chunks=0" in line and " error=TypeError" in line
    assert "secret" not in line


@pytest.mark.parametrize("path", ["/turn", "/turn/stream"])
def test_turn_without_stats_param_answers_without_doctrine(monkeypatch, perf_lines, path):
    """The whole turn, on the service's own running loop: it answers, the prompt
    has no <doctrine> block, and the perf line names the error class."""
    from fastapi.testclient import TestClient

    monkeypatch.setattr(svc, "retrieve_doctrine_for_turn", _no_stats_retrieval)
    retrieval.set_doctrine_retriever_for_tests(_TwoChunks())  # for the tool call
    prompts: list[str] = []
    tool_results: list[list] = []
    _wire_service(monkeypatch, svc, prompts, tool_results)
    try:
        with TestClient(svc.app) as client:
            r = client.post(path, json={"user_id": "u1", "text": "my knee", "channel": "test"})
    finally:
        retrieval.set_doctrine_retriever_for_tests(None)
    assert r.status_code == 200
    if path == "/turn":
        assert r.json()["reply"] == "ok"
    else:
        lines = [json.loads(x) for x in r.text.splitlines() if x]
        assert {"delta": "ok"} in lines
        assert lines[-1] == {"done": True, "crisis": False}
    (prompt,) = prompts
    assert "<doctrine>" not in prompt and "my knee" in prompt
    (line,) = _doctrine_perf(perf_lines)
    assert " chunks=0" in line and " error=TypeError" in line


def test_vault_retrieve_perf_line_carries_chunks(perf_lines):
    retrieval.set_retriever_for_tests(_TwoChunks())
    try:
        block, slugs, _ = retrieval.retrieve_for_turn_rich("secret user words")
    finally:
        retrieval.set_retriever_for_tests(None)
    assert slugs == ["c1", "c2"] and "<vault_context>" in block
    (line,) = _step_perf(perf_lines, "vault_retrieve")
    assert " chunks=2" in line and "error=" not in line
    assert "secret" not in line and "Chunk" not in line


def test_vault_retrieve_perf_line_carries_error_class(perf_lines):
    retrieval.set_retriever_for_tests(_Boom())
    try:
        out = retrieval.retrieve_for_turn_rich("secret user words")
    finally:
        retrieval.set_retriever_for_tests(None)
    assert out == ("", [], {})  # unchanged: the turn goes on without context
    (line,) = _step_perf(perf_lines, "vault_retrieve")
    assert " chunks=0" in line and " error=RuntimeError" in line
    assert "secret" not in line and "loop is closed" not in line


def test_compose_gate_off_emits_vault_retrieve_line(monkeypatch, perf_lines):
    """Raw-vault pre-retrieval on the service path (gate off) carries the fields."""
    monkeypatch.setenv("COACH_GROUNDING_GATE", "0")
    retrieval.set_retriever_for_tests(_Boom())
    try:
        query, slugs = asyncio.run(svc._compose_turn_prompt("u1", "my knee"))
    finally:
        retrieval.set_retriever_for_tests(None)
    assert slugs == [] and "<vault_context>" not in query
    (line,) = _step_perf(perf_lines, "vault_retrieve")
    assert " chunks=0" in line and " error=RuntimeError" in line


@pytest.mark.parametrize("gate", ["1", "0"])
def test_search_vault_tool_perf_line_on_failure(monkeypatch, perf_lines, gate):
    monkeypatch.setenv("COACH_GROUNDING_GATE", gate)
    retrieval.set_doctrine_retriever_for_tests(_Boom())
    retrieval.set_retriever_for_tests(_Boom())
    try:
        res = asyncio.run(svc._search_vault_tool.handler({"query": "secret user words"}))
    finally:
        retrieval.set_doctrine_retriever_for_tests(None)
        retrieval.set_retriever_for_tests(None)
    assert json.loads(res["content"][0]["text"]) == []  # unchanged: no results
    (line,) = _step_perf(perf_lines, "search_vault")
    assert " chunks=0" in line and " error=RuntimeError" in line
    assert "secret" not in line and "loop is closed" not in line


def test_search_vault_tool_perf_line_on_success(monkeypatch, perf_lines):
    monkeypatch.setenv("COACH_GROUNDING_GATE", "1")
    retrieval.set_doctrine_retriever_for_tests(_TwoChunks())
    try:
        res = asyncio.run(svc._search_vault_tool.handler({"query": "secret user words"}))
    finally:
        retrieval.set_doctrine_retriever_for_tests(None)
    assert len(json.loads(res["content"][0]["text"])) == 2
    (line,) = _step_perf(perf_lines, "search_vault")
    assert " chunks=2" in line and "error=" not in line
    assert "secret" not in line and "Chunk" not in line

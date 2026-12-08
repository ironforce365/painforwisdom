"""CoachClient.stream_turn over a real loopback TCP connection that stalls.

The fakes in test_coach_client_stream.py prove the reader closes the stream at
the turn limit; this proves that closing it wakes a read blocked in recv() on a
real socket (httpx -> httpcore -> socket), which a plain close() from another
thread does not do.
"""
from __future__ import annotations

import socket
import threading
import time

import pytest

from telegram_bot import metrics
from telegram_bot.coach_client import CoachClient, TurnTimeout

pytestmark = pytest.mark.integration


def _stalling_server():
    """A one-shot HTTP server: answers /turn/stream with a chunked 200 and one
    stage line, then sends nothing more for 10 s (or until the client goes)."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    client_left = threading.Event()

    def _serve():
        conn, _ = srv.accept()
        with conn:
            buf = b""
            while b"\r\n\r\n" not in buf:
                buf += conn.recv(4096)
            head, _, body = buf.partition(b"\r\n\r\n")
            length = 0
            for line in head.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    length = int(line.split(b":", 1)[1])
            while len(body) < length:
                body += conn.recv(4096)
            line = b'{"stage": "retrieving"}\n'
            conn.sendall(
                b"HTTP/1.1 200 OK\r\ncontent-type: application/x-ndjson\r\n"
                b"transfer-encoding: chunked\r\n\r\n"
                + f"{len(line):x}\r\n".encode() + line + b"\r\n"
            )
            conn.settimeout(10.0)
            try:
                if conn.recv(1) == b"":
                    client_left.set()
            except OSError:
                client_left.set()
        srv.close()

    threading.Thread(target=_serve, daemon=True).start()
    return srv.getsockname()[1], client_left


def test_turn_limit_wakes_a_read_blocked_on_a_real_socket(monkeypatch):
    monkeypatch.setattr(metrics.recorder, "_latencies", [])
    monkeypatch.setattr(metrics.recorder, "_outcomes", {"ok": 0, "timeout": 0, "down": 0})
    port, client_left = _stalling_server()
    cc = CoachClient(f"http://127.0.0.1:{port}", token="", turn_limit_s=0.3)
    result = {}

    def _read():
        try:
            list(cc.stream_turn("1", "hi"))
        except BaseException as exc:  # noqa: BLE001 - the test inspects it
            result["exc"] = exc
        result["returned_at"] = time.monotonic()

    t0 = time.monotonic()
    reader = threading.Thread(target=_read, daemon=True)
    reader.start()
    reader.join(timeout=5.0)

    assert not reader.is_alive(), "reader still blocked in recv() on the stalled socket"
    assert isinstance(result.get("exc"), TurnTimeout)
    assert 0.3 <= result["returned_at"] - t0 < 1.5
    assert client_left.wait(2.0), "the client did not close the connection"
    assert metrics.recorder._outcomes == {"ok": 0, "timeout": 1, "down": 0}

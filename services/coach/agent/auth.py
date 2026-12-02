"""Shared-secret auth for the coach agent API (2026-12-01).

The agent drives the owner's Claude subscription, and its port is reachable
from the LAN / tailnet. Every request must carry ``Authorization: Bearer
<COACH_API_TOKEN>``; only the liveness probes in ``OPEN_PATHS`` stay open (the
host watchdog and deploy-live.sh poll them with plain urllib/curl, and they
never touch the model).

Fail closed: with no token configured the service refuses to start (see
``check_startup``) and, should it run anyway, answers 503 to every protected
route. ``COACH_API_ALLOW_OPEN=1`` is the explicit, logged escape hatch for local
development and the test suite.

Pure ASGI middleware (not ``BaseHTTPMiddleware``) so the NDJSON stream of
``/turn/stream`` is passed through untouched.
"""
from __future__ import annotations

import hmac
import json
import logging
import os

log = logging.getLogger("coach.auth")

TOKEN_ENV = "COACH_API_TOKEN"
ALLOW_OPEN_ENV = "COACH_API_ALLOW_OPEN"
# Liveness only: no model call, no user data. Everything else (including
# FastAPI's /docs and /openapi.json) needs the token.
OPEN_PATHS = frozenset({"/health", "/health/deep"})
_TRUTHY = {"1", "true", "yes", "on"}


def configured_token() -> str:
    return os.environ.get(TOKEN_ENV, "").strip()


def allow_open() -> bool:
    return os.environ.get(ALLOW_OPEN_ENV, "").strip().lower() in _TRUTHY


def check_startup() -> None:
    """Refuse to serve the API open unless the owner asked for it explicitly."""
    if configured_token():
        log.info("coach API auth: bearer token required on all routes except %s", sorted(OPEN_PATHS))
        return
    if allow_open():
        log.warning("!!! coach API auth DISABLED (%s=1, no %s): anyone who can reach this port "
                    "can drive the coach on the owner's subscription !!!", ALLOW_OPEN_ENV, TOKEN_ENV)
        return
    raise RuntimeError(
        f"{TOKEN_ENV} is not set: refusing to start the coach API without authentication. "
        f"Generate one with `openssl rand -hex 32` and put it in .env.coach "
        f"(or set {ALLOW_OPEN_ENV}=1 to run open, local development only)."
    )


def token_matches(header_value: str | None, token: str) -> bool:
    """Constant-time check of an ``Authorization`` header against the token."""
    if not header_value or not token:
        return False
    scheme, _, presented = header_value.partition(" ")
    if scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(presented.strip().encode(), token.encode())


async def _send_json(send, status: int, body: dict, headers: list[tuple[bytes, bytes]]) -> None:
    payload = json.dumps(body).encode()
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [(b"content-type", b"application/json"),
                    (b"content-length", str(len(payload)).encode()), *headers],
    })
    await send({"type": "http.response.body", "body": payload})


async def _close_websocket(send) -> None:
    # Closing before accept makes the server answer the handshake with 403.
    await send({"type": "websocket.close", "code": 1008})


class BearerAuthMiddleware:
    """Reject HTTP requests without the right bearer token (401 + WWW-Authenticate).

    Websocket handshakes need the same token (refused with close code 1008, i.e.
    HTTP 403, without it); there are no websocket routes today, so this only makes
    a future one fail closed. Only ``lifespan`` passes through unchecked; any other
    scope type is refused with an error.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        kind = scope["type"]
        if kind not in ("http", "websocket", "lifespan"):
            raise RuntimeError(f"coach API auth: refusing unknown ASGI scope type {kind!r}")
        if kind == "lifespan" or (kind == "http" and scope.get("path") in OPEN_PATHS):
            await self.app(scope, receive, send)
            return
        token = configured_token()
        if not token:
            if allow_open():
                await self.app(scope, receive, send)
                return
            if kind == "websocket":
                await _close_websocket(send)
            else:
                await _send_json(send, 503, {"detail": f"{TOKEN_ENV} is not configured"}, [])
            return
        header = None
        for name, value in scope.get("headers") or ():
            if name == b"authorization":
                header = value.decode("latin-1")
                break
        if not token_matches(header, token):
            if kind == "websocket":
                await _close_websocket(send)
            else:
                await _send_json(send, 401, {"detail": "missing or invalid bearer token"},
                                 [(b"www-authenticate", b'Bearer realm="coach"')])
            return
        await self.app(scope, receive, send)

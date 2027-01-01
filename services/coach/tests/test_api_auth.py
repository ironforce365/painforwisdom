"""Coach agent API auth (2026-12-01): one shared bearer token on every route
except the liveness probes; fail closed when it is missing."""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import respx
import yaml
from fastapi.testclient import TestClient
from httpx import Response
from starlette.websockets import WebSocketDisconnect

import agent.service as svc
from agent import auth
from telegram_bot.coach_client import CoachClient, auth_headers

TOKEN = "s3cret-token-for-tests"
COACH_DIR = Path(__file__).resolve().parent.parent
COMPOSE = COACH_DIR / "docker-compose.yml"
CHECK = COACH_DIR / "scripts" / "check-api-token.sh"


@pytest.fixture
def secured(monkeypatch):
    monkeypatch.setenv("COACH_API_TOKEN", TOKEN)
    monkeypatch.delenv("COACH_API_ALLOW_OPEN", raising=False)
    monkeypatch.setattr(svc, "delete_user_memory", lambda _uid: None)
    return TestClient(svc.app)


def _reset(client, headers=None):
    return client.post("/reset", json={"user_id": "u1"}, headers=headers or {})


def test_missing_token_is_401_with_www_authenticate(secured):
    r = _reset(secured)
    assert r.status_code == 401
    assert r.headers["www-authenticate"].startswith("Bearer")


def test_wrong_token_is_401(secured):
    assert _reset(secured, {"Authorization": "Bearer nope"}).status_code == 401


def test_wrong_scheme_is_401(secured):
    assert _reset(secured, {"Authorization": f"Basic {TOKEN}"}).status_code == 401


def test_right_token_passes(secured):
    r = _reset(secured, {"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200
    assert r.json() == {"status": "reset", "user_id": "u1"}


def test_scheme_is_case_insensitive(secured):
    assert _reset(secured, {"Authorization": f"bearer {TOKEN}"}).status_code == 200


@pytest.mark.parametrize("path", ["/turn", "/turn/stream", "/outreach"])
def test_model_routes_need_the_token(secured, path):
    # Rejected before the body is even parsed: never reaches the model.
    r = secured.post(path, json={"user_id": "1", "text": "hi"})
    assert r.status_code == 401


@pytest.mark.parametrize("path", ["/docs", "/openapi.json"])
def test_api_docs_need_the_token(secured, path):
    assert secured.get(path).status_code == 401


@pytest.mark.parametrize("built, answered", [("1.2.3", "1.2.3"), (None, "dev")])
def test_health_is_open_and_answers_the_version(secured, monkeypatch, built, answered):
    monkeypatch.delenv("COACH_VERSION", raising=False)
    if built:
        monkeypatch.setenv("COACH_VERSION", built)
    r = secured.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok", "version": answered}


def test_deep_health_is_open(secured, monkeypatch):
    # The host watchdog polls it with plain urllib and no token.
    monkeypatch.setattr(svc, "_check_api_dns", lambda: True)
    monkeypatch.setattr(svc, "_check_mem0", lambda: True)
    assert secured.get("/health/deep").status_code == 200


def test_no_token_and_not_open_fails_closed(monkeypatch):
    monkeypatch.delenv("COACH_API_TOKEN", raising=False)
    monkeypatch.delenv("COACH_API_ALLOW_OPEN", raising=False)
    client = TestClient(svc.app)
    assert _reset(client).status_code == 503
    assert client.get("/health").status_code == 200


def test_explicit_open_mode_lets_requests_through(monkeypatch):
    monkeypatch.delenv("COACH_API_TOKEN", raising=False)
    monkeypatch.setenv("COACH_API_ALLOW_OPEN", "1")
    monkeypatch.setattr(svc, "delete_user_memory", lambda _uid: None)
    assert _reset(TestClient(svc.app)).status_code == 200


def test_startup_refuses_without_token(monkeypatch):
    monkeypatch.delenv("COACH_API_TOKEN", raising=False)
    monkeypatch.delenv("COACH_API_ALLOW_OPEN", raising=False)
    with pytest.raises(RuntimeError, match="COACH_API_TOKEN"):
        auth.check_startup()
    # The real lifespan runs the same check, so uvicorn exits instead of serving.
    with pytest.raises(RuntimeError, match="COACH_API_TOKEN"):
        with TestClient(svc.app):
            pass


def test_startup_ok_with_token_or_explicit_open(monkeypatch, caplog):
    monkeypatch.setenv("COACH_API_TOKEN", TOKEN)
    auth.check_startup()
    monkeypatch.delenv("COACH_API_TOKEN")
    monkeypatch.setenv("COACH_API_ALLOW_OPEN", "1")
    with caplog.at_level("WARNING", logger="coach.auth"):
        auth.check_startup()
    assert "DISABLED" in caplog.text


def test_token_matches_is_strict():
    assert auth.token_matches(f"Bearer {TOKEN}", TOKEN)
    assert not auth.token_matches(f"Bearer {TOKEN}x", TOKEN)
    assert not auth.token_matches("Bearer ", TOKEN)
    assert not auth.token_matches(None, TOKEN)
    assert not auth.token_matches(f"Bearer {TOKEN}", "")


# ---- callers send it -------------------------------------------------------

@respx.mock
def test_coach_client_sends_the_token_from_env(monkeypatch):
    monkeypatch.setenv("COACH_API_TOKEN", TOKEN)
    turn = respx.post("http://coach-agent:8800/turn").mock(
        return_value=Response(200, json={"reply": "hi", "crisis": False}))
    reset = respx.post("http://coach-agent:8800/reset").mock(
        return_value=Response(200, json={"status": "reset"}))
    cc = CoachClient("http://coach-agent:8800")
    cc.turn(user_id="1", text="hello")
    cc.reset("1")
    for route in (turn, reset):
        assert route.calls.last.request.headers["authorization"] == f"Bearer {TOKEN}"


@respx.mock
def test_coach_client_stream_sends_the_explicit_token():
    route = respx.post("http://coach-agent:8800/turn/stream").mock(
        return_value=Response(200, text='{"delta": "a"}\n{"done": true}\n'))
    list(CoachClient("http://coach-agent:8800", token="explicit").stream_turn("1", "hi"))
    assert route.calls.last.request.headers["authorization"] == "Bearer explicit"


def test_no_token_no_header(monkeypatch):
    monkeypatch.delenv("COACH_API_TOKEN", raising=False)
    assert auth_headers() == {}


def test_client_and_server_agree_end_to_end(monkeypatch):
    """CoachClient against the real app (in-process): the token round-trips."""
    monkeypatch.setenv("COACH_API_TOKEN", TOKEN)
    monkeypatch.delenv("COACH_API_ALLOW_OPEN", raising=False)
    monkeypatch.setattr(svc, "delete_user_memory", lambda _uid: None)
    cc = CoachClient("http://testserver")
    cc._client = TestClient(svc.app, headers=auth_headers())
    assert cc.reset("u1")["status"] == "reset"


# ---- compose: callers get the token, the port leaves the LAN -------------------

def _services() -> dict:
    return yaml.safe_load(COMPOSE.read_text())["services"]


def test_compose_passes_the_token_to_the_agent_and_every_caller():
    services = _services()
    assert "COACH_API_TOKEN" in services["coach-agent"]["environment"]
    callers = [n for n, s in services.items() if "COACH_AGENT_URL" in (s.get("environment") or {})]
    assert set(callers) >= {"telegram-bot", "coach-eval", "synthetic"}
    for name in callers:
        assert "COACH_API_TOKEN" in services[name]["environment"], name


def test_host_ports_can_move_and_the_monitor_stays_on_loopback():
    services = _services()
    assert "127.0.0.1:${COACH_AGENT_PORT:-8800}:8800" in services["coach-agent"]["ports"]
    assert services["monitor"]["ports"] == ["127.0.0.1:${COACH_MONITOR_PORT:-8810}:8810"]


def test_agent_port_is_not_published_on_all_interfaces():
    # Resolve compose's ${VAR:-default} the way an unset .env.coach would.
    ports = [re.sub(r"\$\{[A-Z_]+:-([^}]*)\}", r"\1", p) for p in _services()["coach-agent"]["ports"]]
    assert "127.0.0.1:8800:8800" in ports
    for p in ports:
        assert p.count(":") == 2, f"{p} must name a host address"
        host = p.split(":")[0]
        assert host and host not in ("0.0.0.0", "::"), p
    assert "172.17.0.1:8800:8800" in ports, \
        "the follow-along container reaches the coach via host.docker.internal (docker0 gateway)"


# ---- deploy preflight ------------------------------------------------------------

def _check(tmp_path, env_text: str, compose_text: str = "COACH_API_TOKEN: x\n", **env):
    env_file = tmp_path / ".env.coach"
    env_file.write_text(env_text)
    compose = tmp_path / "docker-compose.yml"
    compose.write_text(compose_text)
    run_env = {k: v for k, v in os.environ.items() if not k.startswith("COACH_API_")}
    run_env.update(env)
    return subprocess.run(["bash", str(CHECK), str(env_file), str(compose)],
                          capture_output=True, text=True, env=run_env)


def test_preflight_fails_without_token(tmp_path):
    r = _check(tmp_path, "OTHER=1\nCOACH_API_TOKEN=\n")
    assert r.returncode == 1 and "COACH_API_TOKEN is not set" in r.stderr


def test_preflight_passes_with_token_and_never_prints_it(tmp_path):
    r = _check(tmp_path, f'COACH_API_TOKEN="{TOKEN}"\n')
    assert r.returncode == 0 and TOKEN not in r.stdout + r.stderr


def test_preflight_passes_with_token_in_shell_env(tmp_path):
    assert _check(tmp_path, "", COACH_API_TOKEN=TOKEN).returncode == 0


def test_preflight_passes_with_explicit_open(tmp_path):
    r = _check(tmp_path, "COACH_API_ALLOW_OPEN=1\n")
    assert r.returncode == 0 and "WITHOUT authentication" in r.stderr


def test_preflight_ignores_releases_without_auth(tmp_path):
    assert _check(tmp_path, "", compose_text="services: {}\n").returncode == 0


# ---- non-HTTP scopes (2026-12-02) ------------------------------------------------
# No websocket routes exist today; a tiny inner app that would accept one proves the
# middleware itself refuses the handshake (the router alone would also close an
# unknown path, which would hide a missing check).

async def _ws_echo_app(scope, receive, send):
    if scope["type"] == "lifespan":
        while True:
            msg = await receive()
            if msg["type"] == "lifespan.startup":
                _ws_echo_app.started = True
                await send({"type": "lifespan.startup.complete"})
            elif msg["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return
    assert scope["type"] == "websocket"
    await receive()  # websocket.connect
    await send({"type": "websocket.accept"})
    await send({"type": "websocket.send", "text": "in"})
    await send({"type": "websocket.close", "code": 1000})


@pytest.fixture
def ws_client(monkeypatch):
    monkeypatch.setenv("COACH_API_TOKEN", TOKEN)
    monkeypatch.delenv("COACH_API_ALLOW_OPEN", raising=False)
    _ws_echo_app.started = False
    return TestClient(auth.BearerAuthMiddleware(_ws_echo_app))


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer nope"}])
def test_websocket_without_valid_token_is_refused(ws_client, headers):
    with pytest.raises(WebSocketDisconnect) as exc:
        with ws_client.websocket_connect("/ws", headers=headers):
            pass
    assert exc.value.code == 1008


def test_websocket_with_token_passes(ws_client):
    with ws_client.websocket_connect("/ws", headers={"Authorization": f"Bearer {TOKEN}"}) as ws:
        assert ws.receive_text() == "in"


def test_websocket_fails_closed_without_configured_token(ws_client, monkeypatch):
    monkeypatch.delenv("COACH_API_TOKEN")
    with pytest.raises(WebSocketDisconnect):
        with ws_client.websocket_connect("/ws", headers={"Authorization": f"Bearer {TOKEN}"}):
            pass


def test_lifespan_still_passes_through(ws_client):
    with ws_client:
        assert _ws_echo_app.started is True


def test_unknown_scope_type_is_refused():
    async def never(*_a):
        raise AssertionError("inner app must not run")

    with pytest.raises(RuntimeError, match="unknown ASGI scope"):
        asyncio.run(auth.BearerAuthMiddleware(never)({"type": "webtransport"}, None, None))


# ---- deploy preflight: bridge address (2026-12-02) -------------------------------

BRIDGE_CHECK = COACH_DIR / "scripts" / "check-bridge-ip.sh"
BRIDGE_COMPOSE = '    ports:\n      - "${COACH_AGENT_BRIDGE_IP:-172.17.0.1}:${COACH_AGENT_PORT:-8800}:8800"\n'
IP_LO = "1: lo    inet 127.0.0.1/8 scope host lo\\n"
IP_OUTPUT = IP_LO + "3: docker0    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0\\n"


def _bridge(tmp_path, env_text: str = "", compose_text: str = BRIDGE_COMPOSE,
            ip_output: str | None = IP_OUTPUT, **env):
    """Run check-bridge-ip.sh with `ip` stubbed (printf of ip_output), or absent if None."""
    env_file = tmp_path / ".env.coach"
    env_file.write_text(env_text)
    compose = tmp_path / "docker-compose.yml"
    compose.write_text(compose_text)
    bin_dir = tmp_path / "bin"
    shutil.rmtree(bin_dir, ignore_errors=True)
    bin_dir.mkdir()
    run_env = {k: v for k, v in os.environ.items() if not k.startswith("COACH_")}
    if ip_output is None:
        # Only the tools the script uses, so a host `ip` cannot leak in.
        for tool in ("grep", "sed", "head", "tail", "tr", "awk", "cut"):
            (bin_dir / tool).symlink_to(shutil.which(tool))
        run_env["PATH"] = str(bin_dir)
    else:
        stub = bin_dir / "ip"
        stub.write_text(f'#!/bin/sh\nprintf "{ip_output}"\n')
        stub.chmod(0o755)
        run_env["PATH"] = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"
    run_env.update(env)
    return subprocess.run([shutil.which("bash"), str(BRIDGE_CHECK), str(env_file), str(compose)],
                          capture_output=True, text=True, env=run_env)


def test_bridge_check_passes_on_the_default_docker0_address(tmp_path):
    r = _bridge(tmp_path)
    assert r.returncode == 0, r.stderr


def _not_assigned(r) -> bool:
    """Refused for the address, which the message does not show."""
    assert not re.search(r"\d+\.\d+\.\d+\.\d+", r.stdout + r.stderr), r.stderr
    return r.returncode == 1 and "COACH_AGENT_BRIDGE_IP" in r.stderr and "not assigned" in r.stderr


def _ip_with(address: str) -> str:
    return IP_LO + f"4: br-x    inet {address}/16 scope global br-x\\n"


def test_bridge_check_fails_when_default_address_is_missing(tmp_path):
    assert _not_assigned(_bridge(tmp_path, ip_output=IP_LO))


def test_bridge_check_uses_env_file_override(tmp_path):
    line = "COACH_AGENT_BRIDGE_IP=172.18.0.1\n"
    assert _not_assigned(_bridge(tmp_path, line))
    assert _bridge(tmp_path, line, ip_output=_ip_with("172.18.0.1")).returncode == 0


def test_bridge_check_shell_env_wins_over_env_file(tmp_path):
    both = {"env_text": "COACH_AGENT_BRIDGE_IP=172.17.0.1\n", "COACH_AGENT_BRIDGE_IP": "10.9.9.9"}
    assert _not_assigned(_bridge(tmp_path, **both))
    assert _bridge(tmp_path, ip_output=_ip_with("10.9.9.9"), **both).returncode == 0


# Env-file lines and the address `docker compose --env-file ... config` (v5.1.0)
# resolved for ${COACH_AGENT_BRIDGE_IP:-172.17.0.1}; None = compose used the default.
COMPOSE_READS = [
    ("COACH_AGENT_BRIDGE_IP = 10.255.255.1", "10.255.255.1"),
    ("COACH_AGENT_BRIDGE_IP =10.255.255.2", "10.255.255.2"),
    ("COACH_AGENT_BRIDGE_IP= 10.255.255.3", "10.255.255.3"),
    ("COACH_AGENT_BRIDGE_IP\t=10.6.6.6", "10.6.6.6"),
    ("COACH_AGENT_BRIDGE_IP: 10.7.7.7", "10.7.7.7"),
    ("  export COACH_AGENT_BRIDGE_IP=10.3.3.3", "10.3.3.3"),
    ('COACH_AGENT_BRIDGE_IP="10.2.2.2" # c', "10.2.2.2"),
    ('COACH_AGENT_BRIDGE_IP="10.15.0.1"#c', "10.15.0.1"),
    ("COACH_AGENT_BRIDGE_IP='10.10.0.1'", "10.10.0.1"),
    ("COACH_AGENT_BRIDGE_IP=10.4.4.4 # c", "10.4.4.4"),
    ("COACH_AGENT_BRIDGE_IP=10.8.8.8\nCOACH_AGENT_BRIDGE_IP=10.9.9.9", "10.9.9.9"),
    ("COACH_AGENT_BRIDGE_IP=10.9.9.9\nCOACH_AGENT_BRIDGE_IP=172.17.0.1", None),
    ("COACH_AGENT_BRIDGE_IP=", None),
    ("COACH_AGENT_BRIDGE_IP_OLD=10.16.0.1", None),
]


@pytest.mark.parametrize("line, compose_addr", COMPOSE_READS)
def test_bridge_check_reads_the_env_file_like_compose(tmp_path, line, compose_addr):
    r = _bridge(tmp_path, line + "\n")
    if compose_addr is None:
        assert r.returncode == 0, r.stderr
    else:
        assert _not_assigned(r)
        assert _bridge(tmp_path, line + "\n", ip_output=_ip_with(compose_addr)).returncode == 0


# Lines compose rejects ("invalid IP address") or that need interpolation or the
# shell: the check refuses them instead of guessing.
@pytest.mark.parametrize("line", [
    "COACH_AGENT_BRIDGE_IP=172.17.0.1#c",
    "COACH_AGENT_BRIDGE_IP= # c",
    "COACH_AGENT_BRIDGE_IP=#c",
    "COACH_AGENT_BRIDGE_IP=172.17.0.1 junk",
    "COACH_AGENT_BRIDGE_IP=${X:-172.17.0.1}",
    "COACH_AGENT_BRIDGE_IP",
])
def test_bridge_check_fails_closed_on_lines_it_cannot_interpret(tmp_path, line):
    r = _bridge(tmp_path, line + "\n")
    assert r.returncode == 1 and "cannot interpret the COACH_AGENT_BRIDGE_IP line" in r.stderr
    value = line.removeprefix("COACH_AGENT_BRIDGE_IP").lstrip("= ")
    assert not value or value not in r.stdout + r.stderr


def test_bridge_check_empty_shell_value_means_default_not_env_file(tmp_path):
    # compose: a variable set but empty in the shell beats the env file, and the
    # empty value makes ${VAR:-default} take the default.
    r = _bridge(tmp_path, "COACH_AGENT_BRIDGE_IP=10.255.255.1\n", COACH_AGENT_BRIDGE_IP="")
    assert r.returncode == 0, r.stderr
    r = _bridge(tmp_path, "COACH_AGENT_BRIDGE_IP=172.17.0.1\n", ip_output=IP_LO, COACH_AGENT_BRIDGE_IP="")
    assert _not_assigned(r)


def test_bridge_check_does_not_match_a_prefix(tmp_path):
    assert _bridge(tmp_path, "COACH_AGENT_BRIDGE_IP=172.17.0.10\n").returncode == 1


def test_bridge_check_fails_without_ip_tool(tmp_path):
    r = _bridge(tmp_path, ip_output=None)
    assert r.returncode == 1 and "'ip' not found" in r.stderr and "172.17.0.1" not in r.stderr


def test_bridge_check_ignores_releases_without_the_bridge_publish(tmp_path):
    assert _bridge(tmp_path, compose_text="services: {}\n", ip_output="").returncode == 0


def test_bridge_check_reads_the_real_compose_default(tmp_path):
    r = _bridge(tmp_path, compose_text=COMPOSE.read_text())
    assert r.returncode == 0, r.stderr
    r = _bridge(tmp_path, compose_text=COMPOSE.read_text(), ip_output="")
    assert _not_assigned(r)

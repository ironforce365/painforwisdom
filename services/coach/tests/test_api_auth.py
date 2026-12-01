"""Coach agent API auth (2026-12-01): one shared bearer token on every route
except the liveness probes; fail closed when it is missing."""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
import respx
import yaml
from fastapi.testclient import TestClient
from httpx import Response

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


def test_health_is_open(secured):
    r = secured.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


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


def test_agent_port_is_not_published_on_all_interfaces():
    ports = _services()["coach-agent"]["ports"]
    assert "127.0.0.1:8800:8800" in ports
    for p in ports:
        # Resolve compose's ${VAR:-default} the way an unset .env.coach would.
        p = re.sub(r"\$\{[A-Z_]+:-([^}]*)\}", r"\1", p)
        assert p.count(":") == 2, f"{p} must name a host address"
        host = p.split(":")[0]
        assert host and host not in ("0.0.0.0", "::"), p
    assert "172.17.0.1:8800:8800" in [re.sub(r"\$\{[A-Z_]+:-([^}]*)\}", r"\1", p) for p in ports], \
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

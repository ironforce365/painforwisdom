"""The watchdog and the coach env file: compose reads it, for the heals and for the watchdog itself.

Real `docker compose config`, which needs no daemon, or a stub docker that fails or hangs. No
test can reach a daemon: DOCKER_HOST names a socket that does not exist, and the project is not
the production one. No alert leaves the process: urlopen is a recorder.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.fixtures import env_forms
from watchdog import runner
from watchdog.logic import Action, WatchdogState

pytestmark = pytest.mark.integration

COACH = Path(__file__).resolve().parents[1]
PROJECT = "watchdog-env-file-test"
TOKEN, CHAT, PORT = "TELEGRAM_COACH_BOT_TOKEN", "TELEGRAM_COACH_ALERT_CHAT_ID", "COACH_AGENT_PORT"
ALERTS = f"{TOKEN}=tok\n{CHAT}=42\n"


@pytest.fixture(autouse=True)
def no_daemon(tmp_path, monkeypatch) -> str:
    """These tests run real heals of a dead agent. On a host with the real coach, a heal that
    reached the daemon would restart it."""
    address = f"unix://{tmp_path}/no-daemon.sock"
    monkeypatch.setenv("DOCKER_HOST", address)
    monkeypatch.setattr(runner, "COMPOSE_PROJECT", PROJECT)
    return address


@pytest.fixture
def compose_installed() -> None:
    if not shutil.which("docker") or subprocess.run(["docker", "compose", "version"], capture_output=True).returncode:
        pytest.skip("docker compose is not installed")


@pytest.fixture
def host(tmp_path, monkeypatch) -> Path:
    """A watchdog that has just started, with a current release and an env file of its own."""
    release = tmp_path / "releases/v0.0.1"
    release.mkdir(parents=True)
    (tmp_path / "releases/current").symlink_to("v0.0.1")
    shutil.copy(COACH / "docker-compose.yml", release)
    (release / "images.env").write_text("COACH_IMAGE=a\nCOACH_MEM0_IMAGE=b\n")
    for name in [x for x in os.environ if x.startswith(("COACH_", "TELEGRAM_COACH_", "COMPOSE_"))]:
        monkeypatch.delenv(name)
    for name, value in {"RELEASES_DIR": tmp_path / "releases", "ENV_FILE": tmp_path / "env.coach",
                        "_settings": None, "_settings_alerted": False, "_no_release_alerted": False}.items():
        monkeypatch.setattr(runner, name, value)
    (tmp_path / "env.coach").write_text(ALERTS)
    return tmp_path


@pytest.fixture
def sent(monkeypatch) -> list[tuple[str, str, str]]:
    """Every alert as (token, chat id, text)."""
    out: list[tuple[str, str, str]] = []

    def urlopen(url, data=None, timeout=None):
        fields = urllib.parse.parse_qs(data.decode())
        out.append((url.split("/bot")[1].split("/")[0], fields["chat_id"][0], fields["text"][0]))

    monkeypatch.setattr(runner.urllib.request, "urlopen", urlopen)
    return out


@pytest.fixture
def probes(monkeypatch) -> list[str]:
    """URLs probed; the agent is always down and the bot always fine."""
    seen: list[str] = []
    monkeypatch.setattr(runner, "probe_agent", lambda url: (seen.append(url), (False, None, None))[1])
    monkeypatch.setattr(runner, "probe_bot", lambda *_: True)
    return seen


def _docker(host: Path, monkeypatch, body: str) -> None:
    """A docker stub first on PATH; "" takes it away again."""
    stub = host / "bin/docker"
    stub.parent.mkdir(exist_ok=True)
    stub.unlink(missing_ok=True)
    if body:
        stub.write_text(f"#!/bin/sh\n{body}\n")
        stub.chmod(0o755)
    if str(stub.parent) not in os.environ["PATH"]:
        monkeypatch.setenv("PATH", f"{stub.parent}{os.pathsep}{os.environ['PATH']}")


# --- every variable, in every form --------------------------------------------


@pytest.mark.parametrize("form", env_forms.FORMS)
def test_a_heal_resolves_every_variable_as_the_deploy_does(compose_installed, tmp_path, form):
    assert env_forms.differences(COACH, form, tmp_path) == []


def test_the_comparison_sees_a_heal_that_gets_what_systemd_reads(compose_installed, tmp_path):
    """The environment function of v0.1.20 in an otherwise unchanged runner: each variable shows."""
    old = tmp_path / "coach"
    for folder in ("watchdog", "scripts"):
        shutil.copytree(COACH / folder, old / folder, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(COACH / "docker-compose.yml", old)
    with (old / "watchdog/runner.py").open("a") as f:
        f.write('\ndef _compose_env():\n'
                '    return {k: v for k, v in os.environ.items() if k not in ("COACH_IMAGE", "COACH_MEM0_IMAGE")}\n')
    names = set(env_forms.values((COACH / "docker-compose.yml").read_text())) - set(env_forms.IMAGES)
    assert len(names) > 20
    for form in ("comment", "home"):
        found = env_forms.differences(old, form, tmp_path / "work")
        assert {x.split("/")[-1].rsplit("__", 1)[0] for x in found if "strings file" in x} == names
        assert f"{form}, real file: the compose call of the heal fails" in found


# --- the watchdog's own settings ----------------------------------------------


@pytest.mark.parametrize("line, port", [
    ("", 8800), (f"{PORT}=", 8800), (f"{PORT}=9901", 9901), (f"{PORT}='9901'", 9901),
    (f"export {PORT}=9901", 9901), (f"{PORT}: 9901", 9901), (f"{PORT}=9901 # moved", 9901),
    (f"OTHER=9901\n{PORT}=$OTHER", 9901),
])
def test_the_agent_is_probed_on_the_port_the_deploy_publishes(
        compose_installed, host, sent, probes, monkeypatch, line, port):
    runner.ENV_FILE.write_text(f"VAULT_HOST_PATH=/v\nCOACH_CORPUS_HOST_PATH=/c\nCOACH_ACCESS_HOST_PATH=/a\n{line}\n")
    monkeypatch.setenv(PORT, "1")  # not what compose gets, so not what is probed
    runner.run_once(WatchdogState())
    assert probes == [f"http://localhost:{port}/health/deep"]
    env = {k: v for k, v in os.environ.items() if k != PORT}
    env |= {"COACH_RELEASES_DIR": str(runner.RELEASES_DIR), "COACH_ENV_FILE": str(runner.ENV_FILE),
            "COACH_COMPOSE_PROJECT": PROJECT}
    deployed = subprocess.run(["bash", str(COACH / "scripts/coach-compose.sh"), "config"],
                              env=env, capture_output=True, text=True, check=True).stdout
    assert f'published: "{port}"' in deployed


def test_every_setting_comes_from_the_file_as_compose_reads_it(compose_installed, host):
    runner.ENV_FILE.write_text(
        f"export {TOKEN}=tok # rotated\n{CHAT}: -42\nCOACH_BOT_CONTAINER=other-bot # x\n"
        "COACH_BOT_LOG_STALE_S=120 # x\nCOACH_WATCHDOG_INTERVAL_S=5 # x\nCOACH_AGENT_DEEP_URL=http://h:1/deep # x\n")
    assert runner._read_settings() == runner.Settings("http://h:1/deep", "other-bot", 120, 5.0, "tok", "-42")
    runner.ENV_FILE.write_text("")
    assert runner._read_settings() == runner.Settings(
        "http://localhost:8800/health/deep", "coach-telegram-bot-1", 300, 60.0, "", "")


def test_the_watchdogs_own_variables_win_from_the_process_environment(compose_installed, host, monkeypatch):
    runner.ENV_FILE.write_text(f"{ALERTS}{PORT}=9901\nCOACH_BOT_CONTAINER=in-file\n")
    for name, value in {"COACH_AGENT_DEEP_URL": "http://127.0.0.1:1/health/deep", "COACH_BOT_CONTAINER": "rehearsal-bot",
                        "COACH_BOT_LOG_STALE_S": "7", "COACH_WATCHDOG_INTERVAL_S": "0.5"}.items():
        monkeypatch.setenv(name, value)
    assert runner._read_settings() == runner.Settings(
        "http://127.0.0.1:1/health/deep", "rehearsal-bot", 7, 0.5, "tok", "42")


def test_it_runs_as_the_unit_starts_it(compose_installed, host, no_daemon):
    """A plain script with no PYTHONPATH and nothing of the env file in its environment. The bad
    port keeps it from probing or healing anything."""
    release = host / "releases/v0.0.1"
    for folder in ("scripts", "watchdog"):
        shutil.copytree(COACH / folder, release / folder, ignore=shutil.ignore_patterns("__pycache__"))
    live = host / "home/workspace/painforwisdom-live/services/coach"
    live.mkdir(parents=True)
    (live / ".env.coach").write_text(f"{PORT}=MARKER\n")
    (host / "home/.coach-releases").symlink_to(host / "releases")
    (host / "empty").mkdir()
    docker_config = os.environ.get("DOCKER_CONFIG", str(Path.home() / ".docker"))  # compose can be a plugin there
    process = subprocess.Popen(
        [sys.executable, str(host / "home/.coach-releases/current/watchdog/runner.py")], cwd=host / "empty",
        env={"PATH": os.environ["PATH"], "HOME": str(host / "home"), "DOCKER_CONFIG": docker_config,
             "DOCKER_HOST": no_daemon, "COACH_COMPOSE_PROJECT": PROJECT},
        stderr=subprocess.PIPE, text=True)
    try:
        lines = [process.stderr.readline() for _ in range(2)]
    finally:
        process.kill()
        process.communicate()
    assert "coach watchdog up" in lines[0]
    assert "COACH_AGENT_PORT is not one port number" in lines[1] and "MARKER" not in lines[1]


# --- when they are read -------------------------------------------------------


def test_an_edit_that_is_not_deployed_moves_the_heals_but_not_the_probe(compose_installed, host, sent, probes):
    runner.ENV_FILE.write_text(f"{ALERTS}{PORT}=9901\n")
    state = WatchdogState()
    runner.run_once(state)
    runner.ENV_FILE.write_text(f"{TOKEN}=new\n{CHAT}=7\n{PORT}=9902\n"
                               "VAULT_HOST_PATH=/v\nCOACH_CORPUS_HOST_PATH=/c\nCOACH_ACCESS_HOST_PATH=/a\n")
    runner.run_once(state)
    assert probes == ["http://localhost:9901/health/deep"] * 2
    assert sent and {x[:2] for x in sent} == {("tok", "42")}
    resolved = subprocess.run(runner._compose_cmd("config"), env=runner._compose_env(),
                              capture_output=True, text=True, check=True).stdout
    assert 'published: "9902"' in resolved and "TELEGRAM_COACH_BOT_TOKEN: new" in resolved


# --- a docker CLI that fails or hangs -----------------------------------------

BROKEN = {
    "fails": "echo 'MARKER: a line of the file' >&2; exit 1",
    "hangs": "echo MARKER >&2; exec sleep 30",
    "prints something else": "echo MARKER",
}


@pytest.mark.parametrize("body", BROKEN.values(), ids=BROKEN)
def test_without_a_reading_nothing_is_probed_or_healed_and_one_alert_goes_out(
        host, sent, probes, monkeypatch, caplog, body):
    monkeypatch.setattr(runner, "ENV_READ_TIMEOUT_S", 0.2)
    runner.ENV_FILE.write_text(f"{ALERTS}{PORT}=9901 # MARKER\n")
    _docker(host, monkeypatch, body)
    state = WatchdogState()
    began = time.monotonic()
    for _ in range(3):
        runner.run_once(state)
    assert time.monotonic() - began < 15
    assert (probes, state.fail_counts) == ([], {})
    [(token, chat, text)] = sent
    assert (token, chat) == ("tok", "42") and "auto-heal is OFF" in text
    assert "MARKER" not in text + caplog.text


def test_it_goes_on_by_itself_once_docker_answers(compose_installed, host, sent, probes, monkeypatch):
    runner.ENV_FILE.write_text(f"{ALERTS}{PORT}=9901\n")
    _docker(host, monkeypatch, "exit 1")
    state = WatchdogState()
    runner.run_once(state)
    _docker(host, monkeypatch, "")
    runner.run_once(state)
    assert probes == ["http://localhost:9901/health/deep"]


@pytest.mark.parametrize("line, reason", [
    (f'X="MARKER\n{PORT}=9901', "docker compose cannot read"),
    (f"{PORT}=MARKER", "COACH_AGENT_PORT is not one port number"),
    (f"{PORT}=99999 # MARKER", "COACH_AGENT_PORT is not one port number"),
    (f"{PORT}=8800-8801 # MARKER", "COACH_AGENT_PORT is not one port number"),
    ("COACH_BOT_LOG_STALE_S=MARKER", "COACH_BOT_LOG_STALE_S is not a positive number"),
    ("COACH_WATCHDOG_INTERVAL_S=nan # MARKER", "COACH_WATCHDOG_INTERVAL_S is not a positive number"),
])
def test_a_file_without_usable_settings_is_reported_without_its_values(
        compose_installed, host, sent, probes, caplog, line, reason):
    runner.ENV_FILE.write_text(f"{ALERTS}{line}\n")
    runner.run_once(WatchdogState())
    assert probes == [] and len(sent) == 1 and reason in sent[0][2]
    assert "MARKER" not in sent[0][2] + caplog.text


def test_no_release_and_no_docker_still_alerts(host, sent, probes, monkeypatch):
    (runner.RELEASES_DIR / "current").unlink()
    _docker(host, monkeypatch, "exit 1")
    for _ in range(3):
        runner.run_once(WatchdogState())
    assert [x[:2] for x in sent] == [("tok", "42")] * 2
    assert "no current coach release" in sent[1][2] and probes == []


def test_no_release_alerts_with_what_compose_reads(compose_installed, host, sent, probes):
    (runner.RELEASES_DIR / "current").unlink()
    runner.ENV_FILE.write_text(f"export {TOKEN}=tok # rotated\n{CHAT}: 42\n")
    runner.run_once(WatchdogState())
    assert [x[:2] for x in sent] == [("tok", "42")] and "no current coach release" in sent[0][2]


class _LoopEnd(BaseException):
    """Not an Exception, so the loop cannot survive it."""


def _run_loop(monkeypatch, cycles: int) -> list[float]:
    """main() for some cycles; the seconds it slept after each."""
    slept: list[float] = []

    def sleep(seconds):
        slept.append(seconds)
        if len(slept) == cycles:
            raise _LoopEnd

    # Only the runner's name: subprocess waits for a slow child with the global time.sleep.
    monkeypatch.setattr(runner, "time", SimpleNamespace(sleep=sleep))
    with pytest.raises(_LoopEnd):
        runner.main()
    return slept


@pytest.mark.parametrize("env_file", ["missing", "not text", "good"])
def test_the_loop_survives_docker_and_the_file_failing_together(host, sent, probes, monkeypatch, caplog, env_file):
    _docker(host, monkeypatch, "exit 1")
    if env_file == "missing":
        runner.ENV_FILE.unlink()
    elif env_file == "not text":
        runner.ENV_FILE.write_bytes(f"{TOKEN}=MARKER\0\n".encode())
    assert _run_loop(monkeypatch, 3) == [60.0] * 3 and probes == []
    assert len(sent) == (env_file == "good")
    assert "watchdog cycle failed" not in caplog.text and "MARKER" not in caplog.text


# --- nothing of the file in the log -------------------------------------------


@pytest.mark.parametrize("body, reason", [("echo 'MARKER of the file' >&2; exit 3", "rc=3"), ("", "FileNotFoundError")])
def test_a_failed_heal_alerts_without_the_message_of_compose(host, sent, monkeypatch, caplog, body, reason):
    monkeypatch.setattr(runner, "_settings", runner.Settings("http://x:1/", "bot", 300, 60.0, "tok", "42"))
    if body:
        _docker(host, monkeypatch, body)
    else:
        monkeypatch.setenv("PATH", str(host / "nowhere"))
    runner.execute(Action(kind="recreate", services=["telegram-bot"]))
    assert len(sent) == 1 and f"heal command FAILED ({reason})" in sent[0][2] and "telegram-bot" in sent[0][2]
    assert "heal command failed" in caplog.text and "MARKER" not in caplog.text + sent[0][2]


def test_neither_a_start_nor_a_failed_alert_logs_a_value(compose_installed, host, probes, monkeypatch, caplog):
    """A token with a blank makes an invalid URL, and the error about it quotes the URL."""
    caplog.set_level(logging.INFO)
    runner.ENV_FILE.write_text(f'{TOKEN}="tok MARKER"\n{CHAT}=MARKER\nCOACH_AGENT_DEEP_URL=http://MARKER:1/\n')
    _run_loop(monkeypatch, 1)
    runner.send_alert("hello")
    assert "failed to send telegram alert: InvalidURL" in caplog.text
    assert probes == ["http://MARKER:1/"] and "MARKER" not in caplog.text

"""The watchdog heals the release `current` points at, and never during a deploy.

Temporary release folders; docker, systemctl and sleep are stubs that log their calls.
"""
from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import check_env_file
from watchdog import runner
from watchdog.logic import Action, WatchdogState

pytestmark = pytest.mark.integration

COACH = Path(__file__).resolve().parents[1]
UNIT = "painforwisdom-coach-watchdog.service"


def _stub(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


def _make_release(releases: Path, tag: str) -> Path:
    """A release folder as the deploy lays it out, with the repo's real files."""
    release = releases / tag
    for folder in ("scripts", "systemd", "watchdog"):
        shutil.copytree(COACH / folder, release / folder,
                        ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(COACH / "docker-compose.yml", release)
    (release / "images.env").write_text(f"COACH_IMAGE=coach-{tag}\nCOACH_MEM0_IMAGE=mem0-{tag}\n")
    return release


def _point_current(releases: Path, tag: str) -> None:
    new = releases / "current.new"
    new.symlink_to(tag)
    new.replace(releases / "current")


@pytest.fixture
def releases(tmp_path, monkeypatch) -> Path:
    """COACH_RELEASES_DIR with v0.0.1 current; no probe or alert leaves the process."""
    folder = tmp_path / "releases"
    _make_release(folder, "v0.0.1")
    _point_current(folder, "v0.0.1")
    monkeypatch.setattr(runner, "RELEASES_DIR", folder)
    monkeypatch.setattr(runner, "ENV_FILE", tmp_path / "coach.env")
    monkeypatch.setattr(runner, "COMPOSE_PROJECT", "coach")
    monkeypatch.setattr(runner, "_no_release_alerted", False)
    return folder


@pytest.fixture
def alerts(monkeypatch) -> list[str]:
    sent: list[str] = []
    monkeypatch.setattr(runner, "send_alert", sent.append)
    return sent


@pytest.fixture
def probes(monkeypatch) -> list[str]:
    """Every probe is counted and answers "agent down, bot fine"."""
    seen: list[str] = []
    monkeypatch.setattr(runner, "probe_agent", lambda: (seen.append("agent"), (False, None, None))[1])
    monkeypatch.setattr(runner, "probe_bot", lambda: (seen.append("bot"), True)[1])
    return seen


@pytest.fixture
def docker_log(tmp_path, monkeypatch, releases) -> Path:
    """Stub docker: logs arguments, the image variables it sees, and the lock's state."""
    log = tmp_path / "docker.log"
    _stub(tmp_path / "bin/docker",
          f'echo "args: $*" >> {log}\n'
          f'echo "image: [$COACH_IMAGE] [$COACH_MEM0_IMAGE]" >> {log}\n'
          f"if flock -n {releases}/deploy.lock true; then echo lock: free; "
          f"else echo lock: held; fi >> {log}")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    return log


def _lock_is_free(releases: Path) -> bool:
    return subprocess.run(["flock", "-n", str(releases / "deploy.lock"), "true"]).returncode == 0


# --- the compose call ---------------------------------------------------------


def test_compose_cmd_names_project_both_env_files_and_the_current_release(releases, tmp_path):
    release = releases / "v0.0.1"
    assert runner._compose_cmd("restart", "coach-agent") == [
        "docker", "compose", "-p", "coach",
        "--env-file", str(tmp_path / "coach.env"),
        "--env-file", str(release / "images.env"),
        "-f", str(release / "docker-compose.yml"),
        "restart", "coach-agent",
    ]


def test_repointing_current_changes_the_command_without_a_reimport(releases):
    before = runner._compose_cmd("restart")
    _make_release(releases, "v0.0.2")
    _point_current(releases, "v0.0.2")
    after = runner._compose_cmd("restart")
    assert after == [arg.replace("v0.0.1", "v0.0.2") for arg in before]
    assert after != before


@pytest.mark.parametrize("overrides", [False, True])
def test_settings_come_from_the_environment_with_the_shared_defaults(tmp_path, overrides):
    home = tmp_path / "home"
    folder = tmp_path / "elsewhere" if overrides else home / ".coach-releases"
    release = _make_release(folder, "v0.0.1")
    _point_current(folder, "v0.0.1")
    env = {k: v for k, v in os.environ.items() if not k.startswith("COACH_")}
    env |= {"HOME": str(home), "PYTHONPATH": str(COACH),
            "COACH_COMPOSE_DIR": "/not/used/any/more"}
    env_file, project = home / "workspace/painforwisdom-live/services/coach/.env.coach", "coach"
    if overrides:
        env_file, project = tmp_path / "other.env", "coach-rehearsal-x"
        env |= {"COACH_RELEASES_DIR": str(folder), "COACH_ENV_FILE": str(env_file),
                "COACH_COMPOSE_PROJECT": project}
    out = subprocess.run(
        [sys.executable, "-c", "from watchdog import runner; print(*runner._compose_cmd('ps'))"],
        env=env, capture_output=True, text=True, check=True).stdout.split()
    assert out == ["docker", "compose", "-p", project, "--env-file", str(env_file),
                   "--env-file", str(release / "images.env"),
                   "-f", str(release / "docker-compose.yml"), "ps"]


def test_recreate_never_builds_and_exported_images_never_reach_compose(
        releases, docker_log, alerts, monkeypatch):
    monkeypatch.setenv("COACH_IMAGE", "coach:dev")
    monkeypatch.setenv("COACH_MEM0_IMAGE", "coach-mem0:dev")
    runner.execute(Action(kind="recreate", services=["telegram-bot"]))
    runner.execute(Action(kind="restart", services=["mem0-api"]))
    recreate, restart = [x for x in docker_log.read_text().splitlines() if x.startswith("args")]
    assert recreate.endswith("up -d --no-build --force-recreate --no-deps telegram-bot")
    assert restart.endswith("restart mem0-api")
    assert docker_log.read_text().count("image: [] []") == 2
    assert alerts == []


# --- deploys and heals exclude each other -------------------------------------


def test_a_held_deploy_lock_skips_probe_heal_and_failure_count(releases, docker_log, alerts, probes):
    state = WatchdogState()
    with open(releases / "deploy.lock", "w") as deploy:
        fcntl.flock(deploy, fcntl.LOCK_EX)
        for _ in range(4):
            runner.run_once(state)
    assert (probes, alerts, state.fail_counts) == ([], [], {})
    assert not docker_log.exists()
    # The deploy is over: the first failure is a first strike, not a fifth.
    runner.run_once(state)
    assert state.fail_counts["agent_http"] == 1
    assert not docker_log.exists()


def test_the_lock_is_held_during_a_heal_and_free_after_it(releases, docker_log, alerts, probes):
    state = WatchdogState()
    assert not (releases / "deploy.lock").exists()  # the first cycle creates it
    runner.run_once(state)
    runner.run_once(state)
    log = docker_log.read_text()
    assert "restart coach-agent" in log and "lock: held" in log and "lock: free" not in log
    assert _lock_is_free(releases)


def test_the_lock_is_released_after_a_cycle_that_raises(releases, monkeypatch):
    def broken_probe():
        assert not _lock_is_free(releases)
        raise OSError("boom")

    monkeypatch.setattr(runner, "probe_agent", broken_probe)
    with pytest.raises(OSError, match="boom"):
        runner.run_once(WatchdogState())
    assert _lock_is_free(releases)


class _LoopEnd(Exception):
    pass


def _run_loop(monkeypatch, cycles: int) -> None:
    """main() for some cycles; a crash inside the loop would surface as another error."""
    left = iter(range(cycles - 1))

    def fake_sleep(_seconds):
        if next(left, None) is None:
            raise _LoopEnd

    monkeypatch.setattr(runner.time, "sleep", fake_sleep)
    with pytest.raises(_LoopEnd):
        runner.main()


def test_the_loop_survives_a_missing_directory_and_a_missing_lock_file(
        releases, docker_log, alerts, probes, monkeypatch):
    monkeypatch.setattr(runner, "RELEASES_DIR", releases.parent / "nowhere")
    _run_loop(monkeypatch, 3)
    assert (len(alerts), probes) == (1, [])
    assert not (releases.parent / "nowhere").exists()

    monkeypatch.setattr(runner, "RELEASES_DIR", releases)
    _run_loop(monkeypatch, 1)
    assert probes == ["agent", "bot"]


# --- no current ---------------------------------------------------------------


@pytest.mark.parametrize("broken", ["missing", "dangling", "no images.env", "no compose file"])
def test_no_usable_current_alerts_once_and_never_heals(
        releases, docker_log, alerts, probes, monkeypatch, tmp_path, broken):
    # A live checkout is there to fall back to; it must not be used.
    live = tmp_path / "home/workspace/painforwisdom-live/services/coach"
    live.mkdir(parents=True)
    shutil.copy(COACH / "docker-compose.yml", live)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    if broken == "missing":
        (releases / "current").unlink()
    elif broken == "dangling":
        shutil.rmtree(releases / "v0.0.1")
    elif broken == "no images.env":
        (releases / "v0.0.1/images.env").unlink()
    else:
        (releases / "v0.0.1/docker-compose.yml").unlink()

    state = WatchdogState()
    for _ in range(5):
        runner.run_once(state)
    assert len(alerts) == 1 and "no current coach release" in alerts[0]
    assert (probes, state.fail_counts) == ([], {})
    with pytest.raises(RuntimeError, match="no usable coach release"):
        runner._compose_cmd("restart")
    assert not docker_log.exists()

    # A deploy brings one back, and losing it again is a new alert.
    _make_release(releases, "v0.0.2")
    _point_current(releases, "v0.0.2")
    runner.run_once(state)
    assert probes == ["agent", "bot"] and len(alerts) == 1
    (releases / "current").unlink()
    runner.run_once(state)
    assert len(alerts) == 2


@pytest.mark.parametrize("env, want", [
    ({"COACH_AGENT_PORT": "9901"}, "http://localhost:9901/health/deep"),
    ({"COACH_AGENT_PORT": ""}, "http://localhost:8800/health/deep"),
    ({}, "http://localhost:8800/health/deep"),
    ({"COACH_AGENT_PORT": "9901", "COACH_AGENT_DEEP_URL": "http://x:1/deep"}, "http://x:1/deep"),
])
def test_the_agent_is_probed_on_the_port_of_the_env_file(env, want):
    base = {k: v for k, v in os.environ.items() if not k.startswith("COACH_")}
    out = subprocess.run(
        [sys.executable, "-c", "from watchdog import runner; print(runner.AGENT_DEEP_URL)"],
        env=base | {"PYTHONPATH": str(COACH)} | env, capture_output=True, text=True, check=True).stdout
    assert out.strip() == want


@pytest.mark.parametrize("line, port", [
    ("", "8800"), ("COACH_AGENT_PORT=", "8800"), ("COACH_AGENT_PORT=9901", "9901"), ("COACH_AGENT_PORT='9901'", "9901"),
    ("export COACH_AGENT_PORT=9901", None), ("COACH_AGENT_PORT: 9901", None), ("COACH_AGENT_PORT=9901 # moved", None),
])
def test_one_env_file_gives_the_probe_and_every_heal_the_deployed_port(tmp_path, line, port):
    """The unit's environment is what systemd reads from the file, not what a test sets."""
    if not shutil.which("docker") or subprocess.run(["docker", "compose", "version"], capture_output=True).returncode:
        pytest.skip("docker compose is not installed")
    env_file = tmp_path / "coach.env"
    env_file.write_text(f"VAULT_HOST_PATH=/v\nCOACH_CORPUS_HOST_PATH=/c\nCOACH_ACCESS_HOST_PATH=/a\n{line}\n")
    release = _make_release(tmp_path / "releases", "v0.0.1")
    accepted = subprocess.run([sys.executable, "-I", str(COACH / "scripts/check_env_file.py"), str(env_file)],
                              capture_output=True).returncode == 0
    assert accepted is (port is not None)

    host = {k: v for k, v in os.environ.items() if not k.startswith(("COACH_", "COMPOSE_"))}
    host |= {"COACH_ENV_FILE": str(env_file), "COACH_RELEASES_DIR": str(tmp_path / "releases")}
    unit = host | check_env_file.systemd_reads(env_file.read_bytes())

    def compose_port(env: dict[str, str]) -> set[str]:
        r = subprocess.run(["bash", str(COACH / "scripts/coach-compose.sh"), "--release", str(release),
                            "config", "--format", "json"], env=env, capture_output=True, text=True)
        return {p["published"] for p in json.loads(r.stdout)["services"]["coach-agent"]["ports"]} if r.stdout else set()

    deployed = compose_port(host)
    probe = subprocess.run([sys.executable, "-c", "from watchdog import runner; print(runner.AGENT_DEEP_URL)"],
                           env=unit | {"PYTHONPATH": str(COACH)}, capture_output=True, text=True, check=True).stdout.strip()
    same = deployed == compose_port(unit) and probe == f"http://localhost:{''.join(deployed)}/health/deep"
    assert same is accepted  # the refused lines do break it
    assert not accepted or deployed == {port}


# --- the unit and its installer -----------------------------------------------


def test_the_unit_runs_the_current_release_and_carries_no_image_digests():
    unit = (COACH / "systemd" / UNIT).read_text()
    assert "COACH_COMPOSE_DIR" not in unit and "images.env" not in unit
    lines = unit.splitlines()
    assert [x for x in lines if x.startswith("ExecStart=")] == [
        "ExecStart=/usr/bin/python3 %h/.coach-releases/current/watchdog/runner.py"]
    assert [x for x in lines if x.startswith("EnvironmentFile=")] == [
        "EnvironmentFile=%h/workspace/painforwisdom-live/services/coach/.env.coach"]


@pytest.fixture
def host(tmp_path) -> Path:
    """A scratch HOME with a deployed release, its env file, and stubbed commands."""
    home = tmp_path / "home"
    release = _make_release(home / ".coach-releases", "v0.0.1")
    _point_current(home / ".coach-releases", "v0.0.1")
    with (release / "systemd" / UNIT).open("a") as unit:
        unit.write("# from this release folder\n")
    env_file = home / "workspace/painforwisdom-live/services/coach/.env.coach"
    env_file.parent.mkdir(parents=True)
    env_file.write_text("")
    _stub(home / "bin/systemctl",
          f'echo "$*" >> {home}/systemctl.log\n'
          f'case "$*" in *is-active*) [ ! -e {home}/crashes ];; esac')
    _stub(home / "bin/sleep", ":")
    return home


def _install(home: Path, **extra: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("COACH_")}
    env |= {"HOME": str(home), "PATH": f"{home / 'bin'}{os.pathsep}{os.environ['PATH']}", **extra}
    return subprocess.run(
        ["bash", str(home / ".coach-releases/current/scripts/install-watchdog.sh")],
        env=env, capture_output=True, text=True)


def test_install_copies_the_sibling_unit_then_reloads_enables_restarts(host):
    r = _install(host)
    assert r.returncode == 0, r.stdout + r.stderr
    installed = host / ".config/systemd/user" / UNIT
    assert installed.read_bytes() == (
        host / ".coach-releases/v0.0.1/systemd" / UNIT).read_bytes()
    assert "# from this release folder" in installed.read_text()
    assert (host / "systemctl.log").read_text().splitlines()[:3] == [
        "--user daemon-reload", f"--user enable {UNIT}", f"--user restart {UNIT}"]


@pytest.mark.parametrize("missing", [
    ".coach-releases/v0.0.1/watchdog/runner.py",
    "workspace/painforwisdom-live/services/coach/.env.coach",
    f".coach-releases/v0.0.1/systemd/{UNIT}",
])
def test_install_refuses_before_installing_anything(host, missing):
    (host / missing).unlink()
    r = _install(host)
    assert r.returncode != 0 and Path(missing).name in r.stderr
    assert not (host / ".config").exists()
    assert not (host / "systemctl.log").exists()


def test_install_checks_the_folder_and_env_file_it_is_given(host, tmp_path):
    r = _install(host, COACH_RELEASES_DIR=str(tmp_path / "empty"))
    assert r.returncode != 0 and str(tmp_path / "empty") in r.stderr
    r = _install(host, COACH_ENV_FILE=str(tmp_path / "none.env"))
    assert r.returncode != 0 and "none.env" in r.stderr
    assert not (host / "systemctl.log").exists()


def test_install_fails_when_the_service_does_not_stay_up(host):
    (host / "crashes").write_text("")
    r = _install(host)
    assert r.returncode != 0 and "is not running" in r.stderr

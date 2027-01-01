"""The safety refusals of rehearse-deploy.sh, with docker stubbed. The rehearsal itself needs a
Docker daemon and is its own CI job ("coach deploy rehearsal")."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

COACH = Path(__file__).resolve().parents[1]
REHEARSE = COACH / "scripts/rehearse-deploy.sh"
WRAPPER = COACH / "tests/fixtures/rehearsal/bin/docker"


@pytest.fixture
def stub(tmp_path: Path):
    """run(command, **env) with a docker that logs its arguments and finds one container."""
    log = tmp_path / "docker.log"
    docker = tmp_path / "bin/docker"
    docker.parent.mkdir()
    docker.write_text(f'#!/bin/sh\necho "$*" >> "{log}"\necho some-container\n')
    docker.chmod(0o755)

    def run(*command: str, **env: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        base = {k: v for k, v in os.environ.items() if not k.startswith(("COACH_", "COMPOSE_", "DOCKER_"))}
        r = subprocess.run(
            command, capture_output=True, text=True, timeout=30,
            env={**base, "HOME": str(tmp_path), "TMPDIR": str(tmp_path),
                 "PATH": f"{docker.parent}{os.pathsep}{os.environ['PATH']}", **env})
        return r, log.read_text().splitlines() if log.exists() else []

    return run


@pytest.mark.parametrize("name", [
    "coach",
    "coach-prod", "painforwisdom", "rehearsal-1", "xcoach-rehearsal-1",  # no prefix
    "", "coach-rehearsal", "coach-rehearsal-", "coach-rehearsal-1 -p coach", "coach-rehearsal-1\ncoach",
    "coach-rehearsal-*",
])
def test_a_wrong_project_name_is_refused_before_any_docker_call(stub, name: str) -> None:
    r, calls = stub("bash", str(REHEARSE), COACH_COMPOSE_PROJECT=name)
    assert r.returncode != 0 and "REFUSED: project name" in r.stderr
    assert calls == []


@pytest.mark.parametrize("env", [{}, {"COACH_COMPOSE_PROJECT": "coach-rehearsal-mine"}])
def test_an_existing_project_is_left_alone(stub, env: dict[str, str]) -> None:
    """Also shows that a good name does reach the stub, so the test above can fail."""
    r, calls = stub("bash", str(REHEARSE), **env)
    assert r.returncode != 0 and "already exists" in r.stderr
    assert calls and all(c.startswith(("ps -aq --filter", "volume ls -q --filter")) for c in calls)
    assert all(env.get("COACH_COMPOSE_PROJECT", "coach-rehearsal-") in c for c in calls)


@pytest.mark.parametrize("args, allowed", [
    ("compose -p coach-rehearsal-1 up -d", True),
    ("image ls", True),
    ("compose -p coach up -d", False),
    ("compose up -d", False),
    ("system prune", False),
    ("image prune --filter label=x", False),
])
def test_the_docker_wrapper_refuses_prune_and_other_projects(stub, tmp_path: Path, args: str, allowed: bool) -> None:
    r, calls = stub("bash", str(WRAPPER), *args.split(), DOCKER_REHEARSAL_PROJECT="coach-rehearsal-1",
                    DOCKER_REHEARSAL_DOCKER=str(tmp_path / "bin/docker"), DOCKER_REHEARSAL_CALLS=str(tmp_path / "calls"))
    assert calls == ([args] if allowed else [])
    assert (r.returncode == 0) is allowed

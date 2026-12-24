"""Guard: requirements.txt pins every pyproject dependency at the uv.lock version.

The image and CI install requirements.txt with --no-deps, so it must hold the
locked versions. This test sees the direct dependencies only and needs no uv; the
drift step of the coach job in .github/workflows/ci.yml regenerates the file and
catches a changed transitive pin.
"""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

_COACH = Path(__file__).resolve().parent.parent
_PYPROJECT = tomllib.loads((_COACH / "pyproject.toml").read_text())


def _canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _direct_dependencies() -> set[str]:
    project = _PYPROJECT["project"]
    deps = project["dependencies"] + project["optional-dependencies"]["test"]
    return {_canonical(re.match(r"[A-Za-z0-9._-]+", dep).group()) for dep in deps}


def _pins() -> dict[str, str]:
    pins = {}
    for line in (_COACH / "requirements.txt").read_text().splitlines():
        match = re.match(r"([A-Za-z0-9._-]+)(?:\[[^\]]*\])?==([^\s;]+)", line)
        if match:
            pins[_canonical(match[1])] = match[2]
    return pins


def _locked() -> dict[str, str]:
    lock = tomllib.loads((_COACH / "uv.lock").read_text())
    return {_canonical(package["name"]): package["version"] for package in lock["package"]}


def test_every_pyproject_dependency_is_pinned_at_the_locked_version():
    pins, locked = _pins(), _locked()
    wrong = {
        name: {"requirements.txt": pins.get(name), "uv.lock": locked.get(name)}
        for name in sorted(_direct_dependencies())
        if name not in pins or pins[name] != locked.get(name)
    }
    assert not wrong, f"regenerate requirements.txt from uv.lock (command in its header): {wrong}"


def test_project_version_is_the_placeholder():
    # The version comes from the release tag; only a release branch carries a real one.
    assert _PYPROJECT["project"]["version"] == "0.0.0"

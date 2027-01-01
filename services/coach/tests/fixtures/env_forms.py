#!/usr/bin/env python3
"""Does a heal resolve every variable of docker-compose.yml as the deploy does?

The names come from the compose file itself. Each variable gets, in turn, each form of an env
file line that docker compose and systemd read differently (FORMS). The file is then resolved as
the deploy calls compose (the real coach-compose.sh) and as a heal calls it (the real _compose_cmd
and _compose_env of watchdog/runner.py), in a process that has in its environment what systemd
reads from the file. The unit no longer loads the file; the heal must not depend on that.

Two compose files per form: the real one, and a generated one with every ${...} expression of it
as a plain string, because not every form is valid in every field (`$HOME/x` is no port).

Used by tests/test_watchdog_env_forms.py, and by scripts/rehearse-deploy.sh as a program:

  env_forms.py compare <release folder> <scratch folder> [--real-systemd]   exit 0: no difference
  env_forms.py unit-env <env file> [--real-systemd]      what systemd reads, NUL-separated

--real-systemd (CI only, needs sudo) lets a transient unit of the running systemd read the file,
and also compares that with the port of its parser. All values are made up. Standard library only.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

COACH = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(COACH / "scripts"))

from check_env_file import systemd_reads  # noqa: E402

FORMS = ("comment", "export", "colon", "home")
EXPRESSION = re.compile(r"\$(?:\{(?P<braced>\w+)(?P<rest>[^{}]*)\}|(?P<bare>[A-Za-z_]\w*))")
IMAGES = {"COACH_IMAGE": "the-release/coach:1", "COACH_MEM0_IMAGE": "the-release/mem0:1"}
# The folder is put first here: with -c, the current folder comes before PYTHONPATH.
CALL = ("import json, sys; sys.path.insert(0, sys.argv[1]); from watchdog import runner; "
        "json.dump([runner._compose_cmd(*sys.argv[2:]), runner._compose_env()], sys.stdout)")
CONFIG = ("--profile", "*", "config", "--format", "json")


def expressions(compose: str) -> dict[str, str]:
    """{expression: variable name} of a compose file. One in a comment does no harm."""
    found = {m[0]: m["braced"] or m["bare"] for m in EXPRESSION.finditer(compose)}
    left = EXPRESSION.sub("", compose)
    if "${" in left:
        raise ValueError("docker-compose.yml has an expression this check does not understand")
    return found


def values(compose: str) -> dict[str, str]:
    """{variable: a value that is valid wherever the file uses it and is not its default}."""
    got: dict[str, str] = {}
    for expression, name in expressions(compose).items():
        number = re.search(r":?-(.*?)(\d+)\}$", expression)  # a default that ends in a number
        if number:
            got[name] = f"{number[1]}{int(number[2]) + 1}"
        else:
            got.setdefault(name, f"/srv/{name}")
    return got


def env_line(form: str, name: str, value: str, strings: bool) -> tuple[str, str]:
    """(line, what compose makes of it)."""
    if form == "comment":
        return f"{name}={value} # a comment", value
    if form == "export":
        return f"export {name}={value}", value
    if form == "colon":
        return f"{name}: {value}", value
    if strings:
        return f"{name}=$HOME/{name}", f"{os.environ['HOME']}/{name}"
    return f"{name}=${{HOME:+{value}}}", value


def unit_env(env_file: Path) -> dict[str, str]:
    return systemd_reads(env_file.read_bytes())


def real_unit_env(env_file: Path) -> dict[str, str]:
    """The same from the systemd of this machine, in a transient unit that only runs `env`."""
    out = subprocess.run(
        ["sudo", "-n", "systemd-run", "--quiet", "--pipe", "--wait", "--collect",
         "-p", f"EnvironmentFile={env_file}", "/usr/bin/env", "-0"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, check=True).stdout.decode()
    # Without what systemd sets for every unit (PATH, INVOCATION_ID).
    in_file = set(re.findall(r"^\s*(?:export\s+)?(\w+)", env_file.read_text(), re.M))
    got = {name: value for name, _, value in (pair.partition("=") for pair in out.split("\0")) if name in in_file}
    if got != unit_env(env_file):
        raise SystemExit(f"FAIL: systemd_reads is not what systemd reads from {env_file}")
    return got


def _leaves(node: object, path: str = "") -> dict[str, object]:
    if isinstance(node, dict):
        return {k: v for key, child in node.items() for k, v in _leaves(child, f"{path}/{key}").items()}
    if isinstance(node, list):
        return {k: v for i, child in enumerate(node) for k, v in _leaves(child, f"{path}/{i}").items()}
    return {path: node}


def differences(coach: Path, form: str, work: Path,
                read_unit: Callable[[Path], dict[str, str]] = unit_env) -> list[str]:
    """What a heal resolves otherwise than the deploy, for the release files in `coach`."""
    compose = (coach / "docker-compose.yml").read_text()
    sample, refs = values(compose), expressions(compose)
    strings = {"services": {"strings": {"image": "none", "environment": {
        f"{name}__{i}": ref for i, (ref, name) in enumerate(refs.items())}}}}
    wrong: list[str] = []
    for kind, content in (("strings", json.dumps(strings)), ("real", compose)):
        folder = work / f"{form}-{kind}"
        shutil.rmtree(folder, ignore_errors=True)
        release = folder / "releases/v0.0.1"
        release.mkdir(parents=True)
        (folder / "releases/current").symlink_to("v0.0.1")
        (release / "docker-compose.yml").write_text(content)
        (release / "images.env").write_text("".join(f"{k}={v}\n" for k, v in IMAGES.items()))
        lines = {name: env_line(form, name, value, kind == "strings") for name, value in sample.items()}
        env_file = folder / "env.coach"
        env_file.write_text("".join(f"{line}\n" for line, _ in lines.values()))

        shell = {k: v for k, v in os.environ.items()
                 if k not in sample and not k.startswith(("COACH_", "COMPOSE_"))}
        shell |= {"COACH_RELEASES_DIR": str(folder / "releases"), "COACH_ENV_FILE": str(env_file),
                  "COACH_COMPOSE_PROJECT": os.environ.get("COACH_COMPOSE_PROJECT") or "env-forms-check"}
        deploy = json.loads(subprocess.run(["bash", str(coach / "scripts/coach-compose.sh"), *CONFIG],
                                           env=shell, capture_output=True, check=True).stdout)
        command, environ = json.loads(subprocess.run(
            [sys.executable, "-B", "-c", CALL, str(coach), *CONFIG],
            env=shell | read_unit(env_file),
            stdout=subprocess.PIPE, check=True).stdout)
        healed = subprocess.run(command, env=environ, capture_output=True)
        if healed.returncode:
            wrong.append(f"{form}, {kind} file: the compose call of the heal fails")
            continue
        a, b = _leaves(deploy), _leaves(json.loads(healed.stdout))
        wrong += [f"{form}, {kind} file: {k}" for k in sorted(a | b) if a.get(k) != b.get(k)]
        if kind == "strings":
            # Not only the same: what the line says, and the release's image whatever it says.
            want = {name: value for name, (_, value) in lines.items()} | IMAGES
            got = deploy["services"]["strings"]["environment"]
            wrong += [f"{form}: the deploy does not read {name}" for i, name in enumerate(refs.values())
                      if got[f"{name}__{i}"] != want[name]]
    return wrong


def main(args: list[str]) -> int:
    real = "--real-systemd" in args
    what, *paths = [x for x in args if x != "--real-systemd"]
    read_unit = real_unit_env if real else unit_env
    if what == "unit-env":
        sys.stdout.write("".join(f"{k}={v}\0" for k, v in read_unit(Path(paths[0])).items()))
        return 0
    coach, work = map(Path, paths)
    wrong = [line for form in FORMS for line in differences(coach, form, work, read_unit)]
    for line in wrong:
        print(f"DIFFERENT: {line}")
    count = len(values((coach / "docker-compose.yml").read_text()))
    print(f"{count} variables, forms {', '.join(FORMS)}, read by "
          f"{'the real systemd' if real else 'the port of the systemd parser'}: "
          f"{len(wrong)} differences between deploy and heal")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

#!/usr/bin/env python3
"""Refuse coach env file lines that docker compose and systemd read differently.

  Usage: check_env_file.py [<env file>]      exit 0: no such line; 1: refused; 2: bad call

The deploy and coach-compose.sh read the env file through docker compose. Up to v0.1.20 the host
watchdog gets the same file through systemd (EnvironmentFile= in its unit), probes the agent's port
from that reading, and passes it to docker compose, where it beats --env-file. When the two readings
of a variable differ, a deploy passes and a later heal mounts another path or breaks.

From the first release after v0.1.20 the watchdog has no systemd reading: compose reads every
variable of the file for it too. The check stays, because a rollback can bring an older watchdog
back, and because it names the line. It also gives that watchdog its readers: compose_reads for its
own settings, and systemd_reads for the alert token when docker fails.

Guarded variables: COACH_AGENT_PORT, COACH_AGENT_BRIDGE_IP and every *_HOST_PATH.

Rule: a line is accepted exactly when both programs read the same from it, in its place in the
file. The form that always is:

  NAME=value     nothing else on the line, not even a comment, and no `export`. The value is
                 bare (no quotes, backslash or `$`, no `#` at its start or after a blank), or whole
                 in one pair of double quotes (no `"`, backslash or `$` inside) or of single
                 quotes (no `'` or backslash inside).

An absent variable is accepted, and so is an empty value (`NAME=`). Two lines are refused though
both programs may read the same: a name without `=`, which gives nothing, and a value that starts
with `#`, which is a comment taken for the value.

How: compose is asked itself, with a one-service probe file. systemd's side is a port of its
parser (systemd_reads). The whole file is compared, because a quote or a backslash left open
above changes a line. For a variable that differs, or has several lines, the file is compared
again up to each of its lines, which finds the line at fault.
The calling shell's variables are kept out of it: they would hide what the file says.

Prints line numbers and variable names, never a value or a message of docker compose, which can
quote the file. Reads only. Standard library only and no imports from this repository, so it
also runs from a pipe:  git show origin/main:<this file> | python3 -I - <env file>
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

DEFAULT_ENV_FILE = "~/workspace/painforwisdom-live/services/coach/.env.coach"
ALWAYS = ("COACH_AGENT_PORT", "COACH_AGENT_BRIDGE_IP")
# A name cannot start with a digit: neither compose nor a unit can use such a variable.
GUARDED = rf"(?:{'|'.join(ALWAYS)}|(?![0-9])[A-Za-z0-9_]*_HOST_PATH)"
ANYWHERE = re.compile(rf"(?<![A-Za-z0-9_]){GUARDED}(?![A-Za-z0-9_])")
AT_LINE_START = re.compile(rf"\s*(?:export\s+)?({GUARDED})(?![A-Za-z0-9_])")
ASSIGNMENT = re.compile(rf"({ANYWHERE.pattern})\s*[=:]")
NO_VALUE = re.compile(r"\s*(?:$|=\s*['\"]?#)")  # after the name

FORM = """\
      Accepted: NAME=value, with nothing else on the line: no `export`, no colon, no comment.
      The value is bare, without quotes, backslash, $ or a # after a blank, or whole in one pair
      of quotes. If the line looks right, look for a quote or a backslash left open above it.
      See "Lines of the env file" in services/coach/RELEASE.md. No value is shown here."""


class Unreadable(Exception):
    """One of the two programs refuses the whole file."""

    def __init__(self, program: str, line: int | None = None) -> None:
        super().__init__(program)
        self.program, self.line = program, line


def systemd_reads(data: bytes, before_v254: bool = False) -> dict[str, str]:
    """The environment a unit gets from EnvironmentFile= with this content.

    A state by state port of parse_env_file_internal() in systemd's src/basic/env-file.c, with
    the checks around it: a NUL or invalid UTF-8 refuses the file, a name that is no valid
    variable name is dropped, the last assignment wins. Read in v253, v254, v255, v257 and main,
    which differ in one point: before v254 a backslash at the end of a comment continued it.
    """
    if b"\0" in data:
        raise Unreadable("systemd", data[:data.index(b"\0")].count(b"\n") + 1)
    env: dict[str, str] = {}
    # Bytes as characters: every character the parser knows is ASCII.
    text, state, line = data.decode("latin-1"), "pre_key", 1
    key, value = "", ""
    key_end: int | None = None  # where trailing whitespace starts, as last_*_whitespace there
    value_end: int | None = None

    def push() -> None:
        name = key if key_end is None else key[:key_end]
        try:
            got = [part.encode("latin-1").decode() for part in (name, value)]
        except UnicodeDecodeError:
            raise Unreadable("systemd", line) from None
        if any(0xFDD0 <= ord(c) <= 0xFDEF or ord(c) & 0xFFFE == 0xFFFE for c in "".join(got)):
            raise Unreadable("systemd", line)  # noncharacters are invalid there too
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", got[0]):
            env[got[0]] = got[1]

    for c in text:
        newline, blank = c in "\n\r", c in " \t\n\r"
        if state == "pre_key":
            if c in "#;":
                state = "comment"
            elif not blank:
                state, key, key_end = "key", c, None
        elif state == "key":
            if newline:
                state = "pre_key"
            elif c == "=":
                state, value, value_end = "pre_value", "", None
            else:
                key_end = None if not blank else len(key) if key_end is None else key_end
                key += c
        elif state == "pre_value":
            if newline:
                push()
                state = "pre_key"
            elif c == "'":
                state = "single"
            elif c == '"':
                state = "double"
            elif c == "\\":
                state = "value_escape"
            elif not blank:
                state = "value"
                value += c
        elif state == "value":
            if newline:
                value = value if value_end is None else value[:value_end]
                push()
                state = "pre_key"
            elif c == "\\":
                state, value_end = "value_escape", None
            else:
                value_end = None if not blank else len(value) if value_end is None else value_end
                value += c
        elif state == "value_escape":
            state = "value"
            value += "" if newline else c
        elif state == "single":
            if c == "'":
                state = "pre_value"
            else:
                value += c
        elif state == "double":
            if c == '"':
                state = "pre_value"
            elif c == "\\":
                state = "double_escape"
            else:
                value += c
        elif state == "double_escape":
            state = "double"
            value += c if c in '"\\`$' else "" if c == "\n" else "\\" + c
        elif state == "comment":
            state = "comment_escape" if c == "\\" else "pre_key" if newline else state
        elif state == "comment_escape":
            state = "pre_key" if newline and not before_v254 else "comment"
        line += c == "\n"
    if state not in ("pre_key", "key", "comment", "comment_escape"):  # no newline at the end
        if state == "value" and value_end is not None:
            value = value[:value_end]
        push()
    return env


def compose_reads(data: bytes, names: list[str], environ: dict[str, str] | None = None,
                  timeout: float | None = None) -> dict[str, str]:
    """What the installed docker compose takes for `names` from an --env-file with this content.

    `environ`: the environment of the compose call, by default the one of this process.
    """
    probe = {"services": {"env-check": {"image": "none", "environment": {
        key: ref for name in names
        for key, ref in ((f"SET_{name}", f"${{{name}+1}}"), (f"GOT_{name}", f"${{{name}-}}"))}}}}
    # The shell beats the file, so its value of a guarded variable must not reach compose.
    env = {k: v for k, v in (os.environ if environ is None else environ).items()
           if k not in names and not ANYWHERE.fullmatch(k) and not k.startswith("COMPOSE_")}
    # In memory: the env file holds secrets, and a copy on disk could outlive a killed run.
    fds = [os.memfd_create(name) for name in ("env", "compose")]
    try:
        for fd, content in zip(fds, (data, json.dumps(probe).encode())):
            with open(fd, "wb", closefd=False) as f:
                f.write(content)
        env_path, probe_path = (f"/proc/{os.getpid()}/fd/{fd}" for fd in fds)
        r = subprocess.run(
            # `config` only reads. The project name is the one of every other compose call.
            ["docker", "compose", "-p", os.environ.get("COACH_COMPOSE_PROJECT") or "coach",
             "--project-directory", "/", "--env-file", env_path, "-f", probe_path,
             "config", "--format", "json"], env=env, stdin=subprocess.DEVNULL, capture_output=True,
            timeout=timeout)
    finally:
        for fd in fds:
            os.close(fd)
    if r.returncode:
        found = re.search(rb"\bline (\d+):", r.stderr)
        raise Unreadable("docker compose", int(found[1]) if found else None)
    got = json.loads(r.stdout)["services"]["env-check"]["environment"]
    # `config` writes $ as $$, so that its output can be read again.
    return {n: got[f"GOT_{n}"].replace("$$", "$") for n in names if got[f"SET_{n}"]}


def assigned(text: str) -> set[str]:
    """The guarded names that stand before a `=` or a `:` in `text`, comment lines left out.

    Anywhere on a line, because compose goes on reading after a quoted value: A="1" B=2. A
    carriage return ends a line too, because it does for systemd.
    """
    return {name for line in re.split(r"[\r\n]", text) if not line.lstrip().startswith("#")
            for name in ASSIGNMENT.findall(line)}


def differing(data: bytes, names: list[str]) -> list[str]:
    """The names whose value is not the same for compose and for systemd, any version."""
    old, new = systemd_reads(data, before_v254=True), systemd_reads(data)
    compose = compose_reads(data, names)
    return [n for n in names if not old.get(n) == new.get(n) == compose.get(n)]


def readable(data: bytes) -> bool:
    try:
        differing(data, list(ALWAYS))
    except Unreadable:
        return False
    return True


def refused_lines(data: bytes) -> list[tuple[int, str]]:
    """(line number, variable) of every refused line. Raises Unreadable when one of the programs
    cannot read the file and no guarded line is the cause."""
    text = data.decode("utf-8", "replace")
    names = {*ALWAYS, *assigned(text)}
    only_mentioned = sorted({*ANYWHERE.findall(text)} - names)
    lines = data.split(b"\n")
    guarded = [(number, start) for number, raw in enumerate(lines, 1)
               if (start := AT_LINE_START.match(raw.decode("utf-8", "replace")))]

    def up_to(number: int) -> bytes:
        return b"".join(raw + b"\n" for raw in lines[:number])

    def differs_up_to(number: int, name: str) -> bool:
        try:
            return bool(differing(up_to(number), [name]))
        except Unreadable:  # inside a quote that a later line closes
            return False

    try:
        # Below an open quote a line can look like a comment and still hold an assignment. Only
        # compose can take one from there, so it is asked; a mention in a comment gives nothing.
        if only_mentioned:
            names |= compose_reads(data, only_mentioned).keys()
        whole = differing(data, sorted(names))
    except Unreadable:
        # An open quote is reported at the end of the file, so look for the line that broke it.
        for number, start in guarded:
            if not readable(up_to(number)):
                if readable(up_to(number - 1)):
                    return [(number, start[1])]
                break
        raise

    refused: list[tuple[int, str]] = []
    repeated = Counter(start[1] for _, start in guarded)
    for number, start in guarded:
        name = start[1]
        if not NO_VALUE.match(start.string, start.end()):
            if name not in whole and repeated[name] == 1:
                continue
            try:
                if not differing(up_to(number), [name]):
                    continue
            except Unreadable:  # it opens a quote that a later line closes, or stands inside one
                pass
        refused.append((number, name))
    # A line that gets another meaning from what follows, or hides behind a stray character.
    for name in set(whole) - {n for _, n in refused}:
        mentions = [i for i, raw in enumerate(lines, 1) if name in ANYWHERE.findall(raw.decode("utf-8", "replace"))]
        refused.append((next((i for i in mentions if differs_up_to(i, name)), mentions[-1]), name))
    return sorted(refused)


def main(args: list[str]) -> int:
    if len(args) > 1 or args[:1] in (["-h"], ["--help"]):
        print("usage: check_env_file.py [<env file>]", file=sys.stderr)
        return 2
    path = Path(args[0] if args else DEFAULT_ENV_FILE).expanduser()
    try:
        data = path.read_bytes()
    except OSError as e:
        print(f"FAIL: cannot read {path}: {e.strerror}", file=sys.stderr)
        return 1
    try:
        refused = refused_lines(data)
    except Unreadable as e:
        where = f"line {e.line} of {path}" if e.line else str(path)
        print(f"FAIL: {e.program} cannot read {where}. Its message is not shown, because it can"
              " quote the file.\n      A quote left open is reported at the end of the file.",
              file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError) as e:
        print(f"FAIL: cannot check {path}: {type(e).__name__}. Is docker compose installed?",
              file=sys.stderr)
        return 1
    if not refused:
        print("env file: docker compose and systemd read the guarded variables the same")
        return 0
    for number, name in refused:
        print(f"FAIL: line {number} of {path}: docker compose and systemd (the watchdog) do"
              f" not read the same usable value for {name}.", file=sys.stderr)
    print(FORM, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""check_env_file.py: the real docker compose against the port of systemd's parser.

`docker compose config` only parses files: no daemon, nothing started. What systemd reads is
written out here, from its source and systemd.exec(5); no systemd runs in these tests.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import check_env_file as check

pytestmark = pytest.mark.integration

SCRIPT = Path(check.__file__)
PORT, IP, ACCESS = "COACH_AGENT_PORT", "COACH_AGENT_BRIDGE_IP", "COACH_ACCESS_HOST_PATH"


@pytest.fixture(autouse=True)
def compose_installed() -> None:
    if not shutil.which("docker") or subprocess.run(["docker", "compose", "version"], capture_output=True).returncode:
        pytest.skip("docker compose is not installed")


def _check(tmp_path: Path, text: str | bytes, **env: str) -> subprocess.CompletedProcess[str]:
    path = tmp_path / "env.coach"
    path.write_bytes(text if isinstance(text, bytes) else text.encode())
    base = {k: v for k, v in os.environ.items() if not k.startswith(("COACH_", "COMPOSE_"))}
    return subprocess.run([sys.executable, "-I", str(SCRIPT), str(path)], env=base | env,
                          capture_output=True, text=True)


# (text, what both read)
ACCEPTED = [
    (f"{PORT}=9000", "9000"),
    (f"{PORT}=9000\r", "9000"),
    (f"  {PORT} = 9000\t", "9000"),
    (f'{PORT}="9000"', "9000"),
    (f"{PORT}='9000' ", "9000"),
    (f"{PORT}=", ""),
    (f"{PORT}=''", ""),
    ("X=1", None),
    (f"{PORT}=8800\n{PORT}=9000", "9000"),
    (f"# {PORT}=9 # old\n{PORT}=9000", "9000"),
    (f"X='a\nb'\n{PORT}=9000", "9000"),
    (f"X=it's\n# don't\n{PORT}=9000", "9000"),
    (f"X=1 # c\nexport Y=2\n{PORT}=9000", "9000"),  # other variables are not guarded
    (f"{PORT}_OLD=1 # c\n{PORT}=9000", "9000"),
    (f"{ACCESS}=/srv/my dir/access.json", "/srv/my dir/access.json"),
    (f"{ACCESS}=/srv/a#b.json", "/srv/a#b.json"),
    (f"{ACCESS}='/srv/a $b #c.json'", "/srv/a $b #c.json"),
    (f'{ACCESS}="/srv/a #c.json"', "/srv/a #c.json"),
    (f"{ACCESS}=~/access.json", "~/access.json"),
]


@pytest.mark.parametrize("text, value", ACCEPTED)
def test_a_line_both_programs_read_the_same_is_accepted(tmp_path: Path, text: str, value: str | None) -> None:
    name = ACCESS if ACCESS in text else PORT
    data = (text + "\n").encode()
    assert check.compose_reads(data, [name]).get(name) == value
    assert check.systemd_reads(data).get(name) == value
    r = _check(tmp_path, data)
    assert (r.returncode, r.stderr) == (0, "")


# (text, line at fault, what compose reads, what systemd reads); "-" where the file is unreadable
REFUSED = [
    # a comment after the value
    (f"{ACCESS}=/srv/MARKER # allowlist", 1, "/srv/MARKER", "/srv/MARKER # allowlist"),
    (f"{PORT}=9000 # moved", 1, "9000", "9000 # moved"),
    (f'{PORT}="9000" # moved', 1, "9000", "9000# moved"),
    (f"{PORT}='9000'#moved", 1, "9000", "9000#moved"),
    # forms only compose knows
    (f"export {PORT}=9000", 1, "9000", None),
    (f"{PORT}: 9000", 1, "9000", None),
    (f"{IP}: 172.17.0.1", 1, "172.17.0.1", None),
    (f"\ufeff{PORT}=9000", 1, "9000", None),
    # expansion
    (f"{ACCESS}=${{UNSET_IN_TESTS:-/srv/MARKER}}", 1, "/srv/MARKER", "${UNSET_IN_TESTS:-/srv/MARKER}"),
    (f"{ACCESS}=/srv/a$UNSET_IN_TESTS", 1, "/srv/a", "/srv/a$UNSET_IN_TESTS"),
    (f'{ACCESS}="/srv/a$UNSET_IN_TESTS"', 1, "/srv/a", "/srv/a$UNSET_IN_TESTS"),
    # quotes and backslashes only one of them strips
    (f'{PORT}="90"00', 1, "90", "9000"),
    (f"{ACCESS}='/srv/it\\'s'", 1, "/srv/it's", "/srv/it\\s'"),
    (f"{ACCESS}=/srv/a\\ b", 1, "/srv/a\\ b", "/srv/a b"),
    (f"{ACCESS}='/srv/'\"MARKER\"", 1, "-", "/srv/MARKER"),
    # what another line does
    (f"X=1\n{PORT}=9000\\\nY=2", 2, "9000\\", "9000Y=2"),
    (f"X=a\\\n{PORT}=9000", 2, "9000", None),
    (f"X=1\r{PORT}=9000", 1, None, "9000"),
    (f'X=1\n{ACCESS}="/srv/MARKER\nY=2', 2, "-", "/srv/MARKER\nY=2\n"),
    # repeated lines: the last one wins, and a bad earlier one is still named
    (f"{PORT}=9000\nexport {PORT}=9001", 2, "9001", "9000"),
    (f"{PORT}=9000 # a\n{PORT}=9000", 1, "9000", "9000"),
    # both read the same, and it is not what the line means
    (f"{PORT}", 1, None, None),
    (f"{PORT}= # default", 1, "# default", "# default"),
]


@pytest.mark.parametrize("text, line, compose, systemd", REFUSED)
def test_a_line_the_two_read_differently_is_refused(
        tmp_path: Path, text: str, line: int, compose: str | None, systemd: str | None) -> None:
    name = next(n for n in (ACCESS, IP, PORT) if n in text)
    data = (text + "\n").encode()
    if compose == "-":
        with pytest.raises(check.Unreadable):
            check.compose_reads(data, [name])
    else:
        assert check.compose_reads(data, [name]).get(name) == compose
    assert check.systemd_reads(data).get(name) == systemd
    # A good value in the calling shell hides nothing.
    for env in ({}, {name: compose or "", "COMPOSE_FILE": "/nowhere"}):
        r = _check(tmp_path, data, **env)
        assert r.returncode == 1 and r.stdout == ""
        assert f"FAIL: line {line} of {tmp_path}/env.coach: " in r.stderr and f"for {name}." in r.stderr
        assert "Accepted: NAME=value" in r.stderr
        assert r.stderr.count("FAIL") == 1
        assert not any(v in r.stderr for v in ("MARKER", "/srv", "9000", "172.17"))


def test_a_comment_that_ends_in_a_backslash_is_judged_for_old_and_new_systemd(tmp_path: Path) -> None:
    data = f"# X=1 \\\n{PORT}=9000\n".encode()
    assert check.systemd_reads(data) == {PORT: "9000"}  # since v254
    assert check.systemd_reads(data, before_v254=True) == {}
    r = _check(tmp_path, data)
    assert r.returncode == 1 and "line 2 of " in r.stderr


def test_every_refused_line_is_named_at_once(tmp_path: Path) -> None:
    r = _check(tmp_path, f"X=1\nexport {PORT}=1\n{IP}=10.0.0.1 # c\nNEW_HOST_PATH=/a$b\nVAULT_HOST_PATH=/v\n")
    assert r.returncode == 1
    assert [(x.split()[2], x.split()[-1]) for x in r.stderr.splitlines() if x.startswith("FAIL")] == [
        ("2", f"{PORT}."), ("3", f"{IP}."), ("4", "NEW_HOST_PATH.")]


COMMENTS = [
    "# was 2_HOST_PATH=/srv/old", "# 2_HOST_PATH", "  # $2_HOST_PATH and 2FOO_HOST_PATH: old", "#FOO_HOST_PATH=/a # b",
    "# FOO_HOST_PATH: the owner's \"folder\"", "# it's FOO_HOST_PATH=\"/open",
]


@pytest.mark.parametrize("comment", COMMENTS)
def test_a_name_in_a_comment_never_counts(tmp_path: Path, comment: str) -> None:
    r = _check(tmp_path, f"X=1\n{comment}\n{PORT}=9000\nVAULT_HOST_PATH=/v\n{comment}\n")
    assert (r.returncode, r.stderr) == (0, "")


@pytest.mark.parametrize("comment", COMMENTS)
@pytest.mark.parametrize("line, name", [
    ("export FOO_HOST_PATH=/MARKER", "FOO_HOST_PATH"), (f"{PORT}=9000 # moved", PORT),
    ('FOO_HOST_PATH="/MARKER', "FOO_HOST_PATH"), ("X=1\rFOO_HOST_PATH=/MARKER", "FOO_HOST_PATH"),
])
def test_a_bad_line_between_such_comments_is_named_by_its_number(
        tmp_path: Path, comment: str, line: str, name: str) -> None:
    r = _check(tmp_path, f"{comment}\n{comment}\n{line}\n# FOO_HOST_PATH is new\n")
    assert r.returncode == 1 and r.stderr.count("FAIL") == 1 and "MARKER" not in r.stderr
    assert f"FAIL: line 3 of {tmp_path}/env.coach: " in r.stderr and f"for {name}." in r.stderr


@pytest.mark.parametrize("line", ["2_HOST_PATH=/a # b", "2_HOST_PATH", "export 2_HOST_PATH=$X\n2_HOST_PATH=/b"])
def test_a_name_that_starts_with_a_digit_is_no_variable(tmp_path: Path, line: str) -> None:
    r = _check(tmp_path, f"{line}\nVAULT_HOST_PATH=/v\n")
    assert "env-check" not in r.stderr and "HOST_PATH" not in r.stderr and "open" not in r.stderr
    assert r.returncode == 0


# A guarded name outside ALWAYS, which is only compared when the collection finds it.
# (text, line, set by compose, set by systemd)
@pytest.mark.parametrize("text, line, compose, systemd", [
    ("X=1\nexport NEW_HOST_PATH=/a", 2, True, False),
    ("X=1\n \texport\tNEW_HOST_PATH = /a", 2, True, False),
    ("X=1\nNEW_HOST_PATH: /a", 2, True, False),
    ("X=1\n  NEW_HOST_PATH : /a", 2, True, False),
    ("X=1\n  NEW_HOST_PATH=/a # b", 2, True, True),
    # several assignments on one line
    ('Y=1\nX="1" NEW_HOST_PATH=/a', 2, True, False),
    ("Y=1\nX='1'NEW_HOST_PATH=/a", 2, True, False),
    ("Y=1\nexport X='1' export NEW_HOST_PATH=/a", 2, True, False),
    ('Y=1\nX: "1" NEW_HOST_PATH: /a', 2, True, False),
    ('X="1\n2" NEW_HOST_PATH=/a', 2, True, False),
    # what starts a line for one of them only
    ("Y=1\nX=1\rNEW_HOST_PATH=/a", 2, False, True),
    ("Y=1\n# c\rNEW_HOST_PATH=/a", 2, False, True),
    ("\ufeffNEW_HOST_PATH=/a", 1, True, False),
    # looks like a comment, but a quote is open above it
    ('X="1\n# 2" NEW_HOST_PATH=/a', 2, True, False),
    ("X=1\\\nNEW_HOST_PATH=/a", 2, True, False),
])
def test_a_name_one_of_them_sets_is_always_noticed(
        tmp_path: Path, text: str, line: int, compose: bool, systemd: bool) -> None:
    data = (text + "\n").encode()
    name = "NEW_HOST_PATH"
    assert (name in check.compose_reads(data, [name]), name in check.systemd_reads(data)) == (compose, systemd)
    for after in ("", "# NEW_HOST_PATH is new\n"):
        r = _check(tmp_path, data + after.encode())
        assert r.returncode == 1 and r.stderr.count("FAIL") == 1
        assert f"FAIL: line {line} of " in r.stderr and f"for {name}." in r.stderr


@pytest.mark.parametrize("data, message", [
    (f'{PORT}=9000\nTOKEN="MARKER\n'.encode(), "docker compose cannot read line"),
    (f"{PORT}=9000\nMARKER a secret\n".encode(), "docker compose cannot read line 2"),
    (f"{PORT}=9000\nTOKEN=MARKER\xff\n".encode("latin-1"), "systemd cannot read line"),
    (f"{PORT}=9000\nTOKEN=MARKER\0\n".encode(), "systemd cannot read line 2"),
])
def test_a_file_one_of_them_cannot_read_is_refused_without_quoting_it(
        tmp_path: Path, data: bytes, message: str) -> None:
    r = _check(tmp_path, data)
    assert r.returncode == 1 and message in r.stderr
    assert "MARKER" not in r.stdout + r.stderr and "Traceback" not in r.stderr


@pytest.mark.parametrize("text, want", [
    # The state machine beyond the cases above, by hand from src/basic/env-file.c.
    ('A="x\\"y\\\\z\\$\\`\\n"', {"A": 'x"y\\z$`\\n'}),
    ('A="one \\\ntwo"', {"A": "one two"}),
    ("A='one\\\ntwo'", {"A": "one\\\ntwo"}),
    ('A=\'x\' "y"', {"A": "xy"}),
    ("A=x\\  ", {"A": "x "}),
    ("A=x 'y'", {"A": "x 'y'"}),
    ("A=1\n;B=2\nno assignment\n2C=3\nD E=4\nF =5", {"A": "1", "F": "5"}),
    ("A=1\nA=", {"A": ""}),
])
def test_the_systemd_reading(text: str, want: dict[str, str]) -> None:
    assert check.systemd_reads((text + "\n").encode()) == want
    if not text.endswith(" "):
        assert check.systemd_reads(text.encode()) == want  # no newline at the end


def test_it_runs_from_a_pipe_as_release_md_says(tmp_path: Path) -> None:
    """The owner's command, before the live checkout and the releases have the script."""
    doc = (SCRIPT.parents[1] / "RELEASE.md").read_text()
    assert ("git show origin/main:services/coach/scripts/check_env_file.py"
            " | python3 -I - ~/workspace/painforwisdom-live/services/coach/.env.coach") in doc
    live = tmp_path / "workspace/painforwisdom-live/services/coach"
    live.mkdir(parents=True)
    for text, code in ((f"{ACCESS}=/srv/MARKER\n", 0), (f"{ACCESS}=/srv/MARKER # c\n", 1)):
        (live / ".env.coach").write_text(text)
        for path in (["~/workspace/painforwisdom-live/services/coach/.env.coach"], []):
            r = subprocess.run([sys.executable, "-I", "-", *path], input=SCRIPT.read_text(), cwd=tmp_path,
                               env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)}, capture_output=True, text=True)
            assert r.returncode == code, r.stderr
            assert "MARKER" not in r.stdout + r.stderr


@pytest.mark.parametrize("path_env", ["", "/nowhere"])
def test_it_fails_closed_without_docker_compose(tmp_path: Path, path_env: str) -> None:
    r = _check(tmp_path, f"{PORT}=9000\n", PATH=path_env)
    assert r.returncode == 1 and "FAIL: cannot check" in r.stderr and "9000" not in r.stderr


def test_a_missing_file_is_refused(tmp_path: Path) -> None:
    r = subprocess.run([sys.executable, "-I", str(SCRIPT), str(tmp_path / "none")], capture_output=True, text=True)
    assert r.returncode == 1 and "cannot read" in r.stderr

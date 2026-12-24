"""ship-it.sh against a throwaway repo with a bare origin; deploy, notify, gh and sleep stubbed."""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration  # runs bash, git and jq

SHIP_IT = Path(__file__).resolve().parents[1] / "scripts" / "ship-it.sh"
PYPROJECT = "services/coach/pyproject.toml"
WORKFLOW = ".github/workflows/coach-images.yml"
RUN_URL = "https://github.com/example/repo/actions/runs/4711"

# Logs its arguments, then answers `run list` and `run view` from gh.json: one entry per
# call, the last one repeating; null is a failed call. The script's own --jq filter runs in
# the real jq, as it would inside gh.
GH_STUB = """#!{python}
import json, subprocess, sys
from pathlib import Path
root, args = Path({root!r}), sys.argv[1:]
with (root / "gh.log").open("a") as log:
    log.write(" ".join(args) + "\\n")
plan = json.loads((root / "gh.json").read_text())
if args[:2] == ["auth", "status"]:
    sys.exit(0 if plan["logged_in"] else 1)
if args[0] == "run":
    answers = plan[args[1]]
    answer = answers.pop(0) if len(answers) > 1 else answers[0]
    (root / "gh.json").write_text(json.dumps(plan))
    if answer is None:
        sys.exit("gh: HTTP 502")
    subprocess.run(["jq", "-r", args[args.index("--jq") + 1]],
                   input=json.dumps(answer), text=True, check=True)
"""

# Everything the script calls except gh, for the PATH of a host without it.
TOOLS = ("awk bash cat cut date dirname env flock git grep head mktemp mv rm sed sh sort "
         "tail timeout").split()


def _view(status: str, conclusion: str = "") -> dict[str, str]:
    return {"status": status, "conclusion": conclusion, "url": RUN_URL}


RUN = [{"databaseId": 4711, "status": "queued", "conclusion": ""}]
SUCCESS = _view("completed", "success")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def _recorder(path: Path, log: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'#!/bin/sh\necho "$*" >> {log}\n')
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _make_repo(tmp_path: Path) -> Path:
    """Two commits on main; only the second has the publish workflow."""
    repo = tmp_path / "dev"
    (repo / "services/coach/scripts").mkdir(parents=True)
    shutil.copy(SHIP_IT, repo / "services/coach/scripts/ship-it.sh")
    (repo / PYPROJECT).write_text('[project]\nname = "painforwisdom-coach"\nversion = "0.1.15"\n')
    (repo / "ASSUMPTIONS.md").write_text("# ASSUMPTIONS\n")
    _git(repo.parent, "init", "-q", "-b", "main", str(repo))
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "tag", "-a", "v0.1.15", "-m", "old")
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "-u", "origin", "main", "--tags")
    (repo / "notes.txt").write_text("feature\n")
    (repo / WORKFLOW).parent.mkdir(parents=True)
    (repo / WORKFLOW).write_text("name: coach-images\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "Add feature (#90)")
    _git(repo, "push", "-q", "origin", "main")
    return repo


def _ship(repo: Path, *args: str, runs=(RUN,), views=(SUCCESS,), logged_in: bool = True,
          has_gh: bool = True, **env_extra: str | None) -> subprocess.CompletedProcess[str]:
    root = repo.parent
    stubs = root / "stubs"
    _recorder(stubs / "deploy.sh", root / "deploy.log")
    _recorder(stubs / "notify.sh", root / "notify.log")
    _recorder(stubs / "bin" / "sleep", root / "sleep.log")  # no test ever sleeps
    path = f"{stubs / 'bin'}{os.pathsep}{os.environ['PATH']}"
    if has_gh:
        gh = stubs / "bin" / "gh"
        gh.write_text(GH_STUB.format(python=sys.executable, root=str(root)))
        gh.chmod(0o755)
        (root / "gh.json").write_text(json.dumps(
            {"logged_in": logged_in, "list": list(runs), "view": list(views)}))
    else:
        for tool in TOOLS:
            (stubs / "bin" / tool).symlink_to(shutil.which(tool))
        path = str(stubs / "bin")
    env = {k: v for k, v in os.environ.items() if not k.startswith("COACH_SHIPIT_")}
    env |= {"COACH_SHIPIT_DEPLOY_OVERRIDE": str(stubs / "deploy.sh"),
            "COACH_SHIPIT_NOTIFY_OVERRIDE": str(stubs / "notify.sh"),
            "COACH_SHIPIT_LOCK_PATH": str(root / "ship.lock"),
            "PATH": path}
    env = {k: v for k, v in (env | env_extra).items() if v is not None}
    return subprocess.run([shutil.which("bash"), str(repo / "services/coach/scripts/ship-it.sh"), *args],
                          cwd=str(repo), env=env, capture_output=True, text=True, timeout=60)


def _nothing_cut(repo: Path) -> bool:
    return all(_git(r, "tag", "-l", "v0.1.16") == "" and _git(r, "branch", "--list", "release/*") == ""
               for r in (repo, repo.parent / "origin.git"))


def _refs(repo: Path) -> list[str]:
    return [_git(r, "for-each-ref", "refs/heads", "refs/tags") for r in (repo, repo.parent / "origin.git")]


def test_ships_next_patch_on_its_own_release_branch(tmp_path):
    repo = _make_repo(tmp_path)
    (repo / "ASSUMPTIONS.md").write_text("drift\n")  # OS-managed: must not block
    r = _ship(repo)
    assert r.returncode == 0, r.stdout + r.stderr
    origin = tmp_path / "origin.git"
    assert _git(origin, "rev-parse", "release/0.1.16") == _git(origin, "rev-parse", "v0.1.16^{commit}")
    assert 'version = "0.1.16"' in _git(origin, "show", f"v0.1.16:{PYPROJECT}")
    assert 'version = "0.1.15"' in _git(origin, "show", f"main:{PYPROJECT}")
    assert (tmp_path / "deploy.log").read_text().strip() == "v0.1.16"
    gh = (tmp_path / "gh.log").read_text()
    assert "release create v0.1.16" in gh
    assert "COMPLETE" in (tmp_path / "notify.log").read_text()


def test_refuses_when_head_is_not_origin_main(tmp_path):
    repo = _make_repo(tmp_path)
    (repo / "local.txt").write_text("x\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "unpushed")
    r = _ship(repo)
    assert r.returncode != 0 and "HEAD is not origin/main" in r.stderr
    assert not (tmp_path / "deploy.log").exists()


@pytest.mark.parametrize("dry_run", [(), ("--dry-run",)], ids=["ship", "dry-run"])
@pytest.mark.parametrize("pinned", [True, False], ids=["base", "head"])
def test_refuses_a_commit_without_the_publish_workflow(tmp_path, pinned, dry_run):
    repo = _make_repo(tmp_path)
    if pinned:  # the checkout has the file, the commit to ship does not
        sha = _git(repo, "rev-parse", "HEAD~1")
        args = ("--base", sha)
    else:
        _git(repo, "rm", "-q", WORKFLOW)
        _git(repo, "commit", "-q", "-m", "Remove the workflow")
        _git(repo, "push", "-q", "origin", "main")
        sha, args = _git(repo, "rev-parse", "HEAD"), ()
    before = _refs(repo)
    r = _ship(repo, *args, *dry_run)
    assert r.returncode != 0, r.stdout
    assert sha in r.stderr and WORKFLOW in r.stderr
    assert "pass a later commit of origin/main" in r.stderr
    assert _refs(repo) == before
    assert len(_git(repo, "worktree", "list").splitlines()) == 1
    assert not (tmp_path / "deploy.log").exists()


def test_ships_a_base_that_has_the_publish_workflow(tmp_path):
    repo = _make_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    # Removed again on main: what counts is the commit to ship, not the checkout.
    _git(repo, "rm", "-q", WORKFLOW)
    _git(repo, "commit", "-q", "-m", "Remove the workflow")
    _git(repo, "push", "-q", "origin", "main")
    r = _ship(repo, "--base", base)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _git(tmp_path / "origin.git", "rev-parse", "v0.1.16^{commit}^") == base
    assert (tmp_path / "deploy.log").read_text() == "v0.1.16\n"


def test_authored_edit_blocks(tmp_path):
    repo = _make_repo(tmp_path)
    (repo / "notes.txt").write_text("edited\n")
    r = _ship(repo)
    assert r.returncode != 0 and "notes.txt" in r.stderr


def test_dry_run_changes_nothing(tmp_path):
    repo = _make_repo(tmp_path)
    r = _ship(repo, "--dry-run", "minor")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "v0.2.0" in r.stdout
    assert _git(tmp_path / "origin.git", "tag", "-l", "v0.2.0") == ""
    assert not (tmp_path / "deploy.log").exists()


def test_pipeline_tags_do_not_move_the_coach_version(tmp_path):
    repo = _make_repo(tmp_path)
    _git(repo, "tag", "-a", "pipeline-v9.9.9", "-m", "pipeline")
    r = _ship(repo)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (tmp_path / "deploy.log").read_text().strip() == "v0.1.16"


def test_default_lock_is_the_coachs_own(tmp_path):
    repo = _make_repo(tmp_path)
    # A flock that always refuses: the message names the default path, and the real lock,
    # which a ship on this host may hold, is never taken.
    flock = tmp_path / "stubs" / "bin" / "flock"
    flock.parent.mkdir(parents=True)
    flock.write_text("#!/bin/sh\nexit 1\n")
    flock.chmod(0o755)
    r = _ship(repo, COACH_SHIPIT_LOCK_PATH=None)
    assert r.returncode != 0
    assert "another ship-it holds /tmp/coach-release.lock\x1b" in r.stderr


@pytest.mark.parametrize("kwargs, why", [
    ({"has_gh": False}, "gh is not installed"),
    ({"logged_in": False}, "gh is not logged in"),
], ids=["missing", "logged-out"])
def test_unusable_gh_stops_before_anything_is_cut(tmp_path, kwargs, why):
    repo = _make_repo(tmp_path)
    r = _ship(repo, **kwargs)
    assert r.returncode != 0 and why in r.stderr
    assert _nothing_cut(repo)
    assert not (tmp_path / "deploy.log").exists()


@pytest.mark.parametrize("kwargs, why", [
    ({"has_gh": False}, "gh is not installed"),
    ({"logged_in": False}, "gh is not logged in"),
    ({}, None),
], ids=["missing", "logged-out", "usable"])
def test_dry_run_only_warns_about_gh_and_never_polls(tmp_path, kwargs, why):
    repo = _make_repo(tmp_path)
    r = _ship(repo, "--dry-run", **kwargs)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "[dry-run] wait for the coach-images.yml run of v0.1.16" in r.stdout
    assert (f"WARNING: {why}" in r.stdout) if why else ("WARNING" not in r.stdout)
    assert _nothing_cut(repo)
    if kwargs.get("has_gh", True):
        assert "run " not in (tmp_path / "gh.log").read_text()
    for log in ("sleep.log", "deploy.log", "notify.log"):
        assert not (tmp_path / log).exists()


def test_a_limit_that_is_not_a_number_stops_before_anything_is_cut(tmp_path):
    repo = _make_repo(tmp_path)
    r = _ship(repo, COACH_SHIPIT_PUBLISH_TIMEOUT_S="90m")
    assert r.returncode != 0 and "'90m'" in r.stderr
    assert _nothing_cut(repo)


def test_looks_for_the_run_of_the_tagged_commit(tmp_path):
    repo = _make_repo(tmp_path)
    r = _ship(repo)
    assert r.returncode == 0, r.stdout + r.stderr
    origin = tmp_path / "origin.git"
    commit = _git(origin, "rev-parse", "v0.1.16^{commit}")
    assert commit != _git(origin, "rev-parse", "v0.1.16")  # the tag object
    calls = [c for c in (tmp_path / "gh.log").read_text().splitlines() if c.startswith("run list")]
    assert len(calls) == 1
    assert calls[0].startswith(f"run list --workflow coach-images.yml --commit {commit} "
                               "--event push --json databaseId,status,conclusion ")


def test_a_run_that_appears_late_and_succeeds_deploys_once(tmp_path):
    repo = _make_repo(tmp_path)
    r = _ship(repo, runs=([], [], RUN), views=(_view("queued"), _view("in_progress"), SUCCESS),
              COACH_SHIPIT_POLL_INTERVAL_S="7")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (tmp_path / "sleep.log").read_text().split() == ["7"] * 4
    assert (tmp_path / "deploy.log").read_text() == "v0.1.16\n"
    notes = (tmp_path / "notify.log").read_text()
    assert "COMPLETE" in notes and "FAILED" not in notes


def test_a_failing_gh_call_is_only_a_missed_poll(tmp_path):
    repo = _make_repo(tmp_path)
    r = _ship(repo, runs=(None, RUN), views=(None, SUCCESS))
    assert r.returncode == 0, r.stdout + r.stderr
    assert (tmp_path / "deploy.log").read_text() == "v0.1.16\n"


@pytest.mark.parametrize("kwargs, why, has_run", [
    ({"views": (_view("in_progress"), _view("completed", "failure"))}, "ended in 'failure'", True),
    ({"views": (_view("completed", "cancelled"),)}, "ended in 'cancelled'", True),
    ({"views": (_view("in_progress"),), "COACH_SHIPIT_PUBLISH_TIMEOUT_S": "0"},
     "not published within 0s", True),
    ({"runs": ([],), "COACH_SHIPIT_RUN_APPEAR_TIMEOUT_S": "0"}, "no coach-images.yml run appeared", False),
], ids=["failed", "cancelled", "timeout", "never-appears"])
def test_unpublished_images_are_not_deployed(tmp_path, kwargs, why, has_run):
    repo = _make_repo(tmp_path)
    r = _ship(repo, **kwargs)
    assert r.returncode != 0 and why in r.stderr
    assert not (tmp_path / "deploy.log").exists()
    notes = (tmp_path / "notify.log").read_text()
    assert "FAILED" in notes and "deploy-live.sh v0.1.16" in notes and "COMPLETE" not in notes
    assert "deploy-live.sh v0.1.16" in r.stderr
    assert (RUN_URL in r.stderr) is has_run
    assert ("gh run rerun 4711" in r.stderr) is has_run
    # The release stays on origin: the way on is the deploy, not another ship.
    assert _git(tmp_path / "origin.git", "tag", "-l", "v0.1.16") == "v0.1.16"


@pytest.mark.parametrize("tagged, version", [(True, "0.1.16"), (False, "0.0.1")],
                         ids=["after-a-tag", "no-tag-yet"])
def test_bump_writes_the_real_version_over_the_placeholder(tmp_path, tagged, version):
    repo = _make_repo(tmp_path)
    line = 'version = "0.0.0"  # the release tag gives the "real" version'
    (repo / PYPROJECT).write_text(f'[project]\nname = "painforwisdom-coach"\n{line}\n')
    _git(repo, "commit", "-q", "-am", "Placeholder version")
    _git(repo, "push", "-q", "origin", "main")
    if not tagged:
        _git(repo, "push", "-q", "origin", ":refs/tags/v0.1.15")
        _git(repo, "tag", "-d", "v0.1.15")
    r = _ship(repo)
    assert r.returncode == 0, r.stdout + r.stderr
    origin = tmp_path / "origin.git"
    assert f'version = "{version}"' in _git(origin, "show", f"v{version}:{PYPROJECT}")
    assert line in _git(origin, "show", f"main:{PYPROJECT}")

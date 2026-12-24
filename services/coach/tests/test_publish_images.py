"""publish-images.sh against a throwaway repo with a bare origin and a stubbed docker."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration  # runs bash and git

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "publish-images.sh"
COACH = "ghcr.io/ironforce365/painforwisdom-coach"
MEM0 = f"{COACH}-mem0"
TAG = "v0.1.20"
OTHER = "0" * 40

# registry.json: what the registry holds, {ref: {digest, revision}}, plus the faults of a test:
# `errors` {ref: inspect failure}, `read_back` {ref: digest it answers}, `push_output` {ref: text},
# `push_fails` [ref].
DOCKER_STUB = """#!{python}
import hashlib, json, sys
from pathlib import Path
root, args = Path({root!r}), sys.argv[1:]
with (root / "docker.log").open("a") as log:
    log.write(" ".join(args) + "\\n")
state = json.loads((root / "registry.json").read_text())
ref = args[-1]
if args[:3] == ["buildx", "imagetools", "inspect"]:
    if ref in state["errors"]:
        sys.exit("ERROR: " + state["errors"][ref])
    if ref not in state["images"]:
        sys.exit(f"ERROR: {{ref}}: not found")
    image, wanted = state["images"][ref], args[args.index("--format") + 1]
    print(image["revision"] if "image.revision" in wanted
          else state["read_back"].get(ref, image["digest"]))
elif args[0] == "push":
    if ref in state["push_fails"]:
        sys.exit("denied: permission_denied: write_package")
    digest = "sha256:" + hashlib.sha256(ref.encode()).hexdigest()
    state["images"][ref] = {{"digest": digest, "revision": state["built_from"]}}
    (root / "registry.json").write_text(json.dumps(state))
    print("The push refers to repository [x]")
    print(state["push_output"].get(ref, f"{{ref.rsplit(':', 1)[1]}}: digest: {{digest}} size: 1234"))
elif args[0] != "tag":
    sys.exit("unexpected docker call: " + " ".join(args))
"""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


class Release:
    """A clone checked out at TAG, as actions/checkout leaves it, and the stub registry."""

    def __init__(self, root: Path) -> None:
        self.root = root
        dev, origin, self.repo = root / "dev", root / "origin.git", root / "runner"
        _git(root, "init", "-q", "-b", "main", str(dev))
        _git(dev, "config", "user.email", "t@example.com")
        _git(dev, "config", "user.name", "Test")
        _git(dev, "commit", "-q", "--allow-empty", "-m", "init")
        _git(dev, "tag", "-a", "v0.1.19", "-m", "on main only")
        _git(dev, "switch", "-q", "-c", "release/0.1.20")
        _git(dev, "commit", "-q", "--allow-empty", "-m", "Release")
        _git(dev, "tag", "-a", TAG, "-m", "Coach")
        _git(root, "clone", "-q", "--bare", str(dev), str(origin))
        _git(root, "clone", "-q", str(origin), str(self.repo))
        _git(self.repo, "checkout", "-q", "--detach", TAG)
        self.commit = _git(self.repo, "rev-parse", "HEAD")
        self.state = {"images": {}, "errors": {}, "read_back": {}, "push_output": {},
                      "push_fails": [], "built_from": self.commit}

    def published(self, repo: str, revision: str) -> str:
        digest = "sha256:" + ("a" if repo == COACH else "b") * 64
        self.state["images"][f"{repo}:{TAG}"] = {"digest": digest, "revision": revision}
        return digest

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        bin_dir = self.root / "bin"
        bin_dir.mkdir(exist_ok=True)
        stub = bin_dir / "docker"
        stub.write_text(DOCKER_STUB.format(python=sys.executable, root=str(self.root)))
        stub.chmod(0o755)
        for name in ("docker.log", "summary.md"):
            (self.root / name).write_text("")
        (self.root / "registry.json").write_text(json.dumps(self.state))
        env = {k: v for k, v in os.environ.items() if not k.startswith("COACH_")}
        env |= {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "GITHUB_STEP_SUMMARY": str(self.root / "summary.md")}
        result = subprocess.run([shutil.which("bash"), str(SCRIPT), *(args or (TAG,))], cwd=self.repo,
                                env=env, capture_output=True, text=True, timeout=60)
        self.state = json.loads((self.root / "registry.json").read_text())
        return result

    @property
    def pushes(self) -> list[str]:
        calls = (self.root / "docker.log").read_text().splitlines()
        return [c.split()[-1] for c in calls if c.startswith("push")]

    @property
    def summary(self) -> list[str]:
        return [line.strip("- `") for line in (self.root / "summary.md").read_text().splitlines()]

    def digest(self, repo: str) -> str:
        return self.state["images"][f"{repo}:{TAG}"]["digest"]


@pytest.fixture
def release(tmp_path: Path) -> Release:
    return Release(tmp_path)


def test_absent_images_are_published_and_their_digests_recorded(release):
    r = release.run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert release.pushes == [f"{COACH}:{TAG}", f"{COACH}:cache", f"{MEM0}:{TAG}", f"{MEM0}:cache"]
    assert release.summary == [f"{repo}:{TAG}@{release.digest(repo)}" for repo in (COACH, MEM0)]


def test_images_of_the_same_commit_are_skipped_but_still_recorded(release):
    coach, mem0 = (release.published(repo, release.commit) for repo in (COACH, MEM0))
    r = release.run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert release.pushes == []
    assert release.summary == [f"{COACH}:{TAG}@{coach}", f"{MEM0}:{TAG}@{mem0}"]


def test_a_run_that_published_one_image_and_died_is_resumed(release):
    release.state["push_fails"] = [f"{MEM0}:{TAG}"]
    assert release.run().returncode != 0
    assert release.pushes == [f"{COACH}:{TAG}", f"{COACH}:cache", f"{MEM0}:{TAG}"]
    release.state["push_fails"] = []
    r = release.run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert release.pushes == [f"{MEM0}:{TAG}", f"{MEM0}:cache"]
    assert release.summary == [f"{repo}:{TAG}@{release.digest(repo)}" for repo in (COACH, MEM0)]


@pytest.mark.parametrize("repo", [COACH, MEM0])
def test_a_version_of_another_commit_is_never_overwritten(release, repo):
    release.published(repo, OTHER)
    r = release.run()
    assert r.returncode != 0 and "never overwritten" in r.stderr
    assert release.pushes == []  # not even the other image, which is absent


@pytest.mark.parametrize("error", [
    "failed to authorize: failed to fetch oauth token: 403 Forbidden",
    "failed to do request: dial tcp: lookup ghcr.io: no such host",
    "docker: command not found",
])
def test_a_registry_that_cannot_be_read_is_not_an_absent_image(release, error):
    release.state["errors"] = {f"{MEM0}:{TAG}": error}
    r = release.run()
    assert r.returncode != 0 and "cannot tell" in r.stderr and error in r.stderr
    assert release.pushes == []


def test_a_tag_off_the_release_branches_is_refused(release):
    _git(release.repo, "switch", "-q", "-c", "release/9.9.9", "origin/main")  # a local branch is no proof
    _git(release.repo, "-c", "user.name=T", "-c", "user.email=t@example.com",
         "commit", "-q", "--allow-empty", "-m", "stray")
    _git(release.repo, "tag", "v9.9.9")
    r = release.run("v9.9.9")
    assert r.returncode != 0 and "no origin/release/* branch" in r.stderr
    assert (release.root / "docker.log").read_text() == ""


def test_the_checkout_must_be_the_tag(release):
    _git(release.repo, "checkout", "-q", "--detach", "origin/main")
    r = release.run()
    assert r.returncode != 0 and f"not at {TAG}" in r.stderr
    assert (release.root / "docker.log").read_text() == ""


@pytest.mark.parametrize("fault, why", [
    ({"read_back": {f"{COACH}:{TAG}": ""}}, "no digest"),
    ({"read_back": {f"{COACH}:{TAG}": "sha256:" + "c" * 64}}, "but the push reported"),
    ({"push_output": {f"{COACH}:{TAG}": "done"}}, "reported no digest"),
], ids=["none-read-back", "differs", "none-reported"])
def test_a_missing_or_different_digest_fails(release, fault, why):
    release.state |= fault
    r = release.run()
    assert r.returncode != 0 and why in r.stderr
    assert release.summary == [] and release.pushes == [f"{COACH}:{TAG}"]


def test_a_skipped_image_without_a_digest_fails(release):
    release.published(COACH, release.commit)
    release.state["read_back"] = {f"{COACH}:{TAG}": ""}
    r = release.run()
    assert r.returncode != 0 and "no digest" in r.stderr
    assert release.pushes == []


def test_a_cache_tag_that_cannot_move_does_not_fail_the_release(release):
    release.state["push_fails"] = [f"{COACH}:cache"]
    r = release.run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert "::warning::" in r.stdout and len(release.summary) == 2


def test_check_refuses_the_same_and_publishes_nothing(release):
    r = release.run("--check", TAG)
    assert r.returncode == 0, r.stdout + r.stderr
    assert release.pushes == [] and release.summary == []
    release.published(MEM0, OTHER)
    assert release.run("--check", TAG).returncode != 0


@pytest.mark.parametrize("args", [("pipeline-v1.2.3",), ("0.1.20",), ("--check",), (TAG, "more")])
def test_bad_arguments_are_refused(release, args):
    assert release.run(*args).returncode == 2
    assert (release.root / "docker.log").read_text() == ""

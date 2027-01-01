"""deploy-live.sh and coach-compose.sh with docker, curl, systemctl, ip and sleep stubbed.

The docker stub keeps a registry, the host's images, the volumes, what runs and the ports it
publishes in one JSON file, so a test asserts on the outcome (what runs, `current`, folders) and
on the logged calls. The ss stub lists those ports and the `listeners` a test adds. With
`real_docker` set, `docker compose config` is the real one, which only parses files.
"""
from __future__ import annotations

import fcntl
import hashlib
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.integration

COACH = Path(__file__).resolve().parents[1]
DEPLOY = COACH / "scripts/deploy-live.sh"
COMPOSE_SH = COACH / "scripts/coach-compose.sh"
REPO = "registry.test:5000/team/coach"
MEM0 = f"{REPO}-mem0"
VOLUMES = ["coach_coach_data", "coach_coach_state", "coach_mem0_pg_data", "coach_whisper_cache"]
OLD_SCHEME = ["coach-coach-agent", "coach-telegram-bot", "coach-monitor", "coach-mem0-api"]
FORBIDDEN = re.compile(
    r"(?<!--no-)\bbuild\b|\bbuilder\b|\bdown\b|\bprune\b|compose .*\bpull\b|--pull always|\blogin\b"
    r"|volume (?!inspect)|\bstop\b|\bkill\b|rm -f|--force|^git ")

DOCKER = r'''
import json, os, re, shutil, sys
from pathlib import Path

state_path, args = Path(os.environ["STUB_STATE"]), sys.argv[1:]
s = json.loads(state_path.read_text())
with open(os.environ["STUB_LOG"], "a") as f:
    f.write("docker " + " ".join(args) + "\n")

def end(rc=0, out="", err=""):
    state_path.write_text(json.dumps(s))
    write_health(state_path, s)
    if out: print(out)
    if err: print(err, file=sys.stderr)
    sys.exit(rc)

def find(ref):
    for i in s["images"]:
        if ref in (f"{i['repo']}:{i['tag']}", f"{i['repo']}@{i['digest']}"):
            return i

if args[0] == "pull":
    got = s["registry"].get(args[1])
    if not got:
        end(1, err="manifest unknown")
    repo, tag = args[1].rsplit(":", 1)
    for i in s["images"]:
        if (i["repo"], i["tag"]) == (repo, tag) and i["digest"] != got["digest"]:
            i["tag"] = "<none>"
    if not find(f"{repo}@{got['digest']}"):
        s["images"].append({"repo": repo, "tag": tag, **got})
    end(0, f"{tag}: Pulling from x\nDigest: {got['digest']}\nStatus: Downloaded")
if args[:2] == ["image", "inspect"]:
    i = find(args[-1])
    if not i:
        end(1, err="No such image")
    end(0, i["version"] if "Labels" in " ".join(args) else i["id"])
if args[:2] == ["image", "ls"]:
    end(0, "\n".join(f"{i['repo']} {i['tag']} {i['digest']} {i['id']}" for i in s["images"]))
if args[:2] == ["image", "rm"]:
    i = find(args[2])
    if not i or s.get("rm_fails"):
        end(1, err="cannot remove")
    if "@" in args[2] and i["tag"] != "<none>":
        end(0)  # as docker: the tag still holds the image
    s["images"].remove(i)
    end(0)
if args[:2] == ["volume", "inspect"]:
    end(0 if args[2] in s["volumes"] else 1)
if args[0] == "create":
    s["containers"].append(find(args[1])["version"])
    end(0, "cid-" + find(args[1])["version"])
if args[0] == "cp":
    cid, src = args[1].split(":", 1)
    part = Path(os.environ["STUB_APP"]) / Path(src).name
    if s.get("cp_fails") == part.name:
        end(1, err="no such path")
    (shutil.copytree if part.is_dir() else shutil.copy)(part, args[2])
    end(0)
if args[0] == "rm":
    s["containers"].remove(args[1].removeprefix("cid-"))
    end(0)
if args[:2] == ["ps", "--quiet"]:
    wanted = []  # several filters: any of them
    for text in args[args.index("--filter") + 1::2]:
        ports, protocol = text.removeprefix("publish=").split("/")
        first, _, last = ports.partition("-")
        wanted.append((protocol, int(first), int(last or first)))
    end(0, "\n".join(n for n, c in s["published"].items() if any(
        protocol == c["protocol"] and first <= int(p) <= last for protocol, first, last in wanted for _, p in c["ports"])))
if args[0] == "inspect":
    end(0, json.dumps([{
        "Name": "/" + name,
        "Config": {"Labels": {"com.docker.compose." + k: v for k, v in s["published"][name]["labels"].items()}},
        "NetworkSettings": {"Ports": {"9999/tcp": None, "8800/" + s["published"][name]["protocol"]: [
            {"HostIp": ip, "HostPort": port} for ip, port in s["published"][name]["ports"]]}},
    } for name in args[1:]]))
if args[0] == "compose":
    env_files = [Path(args[i + 1]) for i, a in enumerate(args) if a == "--env-file"]
    release = Path(args[args.index("-f") + 1])
    env = {}
    for path in [*env_files]:
        env.update(l.split("=", 1) for l in path.read_text().splitlines() if "=" in l)
    env.update({k: os.environ[k] for k in ("COACH_IMAGE", "COACH_MEM0_IMAGE") if k in os.environ})
    rest = args[args.index("-f") + 2:]
    services = ["mem0-postgres", "mem0-api", "coach-agent", "telegram-bot", "monitor"]
    if rest[0] == "config" and s.get("real_docker"):
        os.execv(s["real_docker"], ["docker", *args])
    if rest[0] == "config":
        if "--services" in rest:
            end(0, "\n".join(services))
        if "json" in rest:  # shell before env file, empty means the default
            value = lambda key, default="": os.environ.get(key, env.get(key)) or default
            bind = lambda key, target: {"type": "bind", "source": value(key), "target": target}
            port = {"target": 8800, "published": value("COACH_AGENT_PORT", "8800"), "protocol": "tcp"}
            ports = [port | {"host_ip": ip} for ip in ("127.0.0.1", value("COACH_AGENT_BRIDGE_IP", "172.17.0.1"))]
            if "--project-directory" in args:  # check_env_file.py; plain lines read the same
                names = [k.removeprefix("SET_") for k in json.loads(release.read_text())
                         ["services"]["env-check"]["environment"] if k.startswith("SET_")]
                end(0, json.dumps({"services": {"env-check": {"environment": {
                    k: v for n in names for k, v in ((f"SET_{n}", "1" * (n in env)), (f"GOT_{n}", env.get(n, "")))}}}}))
            end(0, json.dumps({"secret": "hunter2", "services": {
                "coach-agent": {"ports": [] if s.get("no_ports") else ports, "volumes": [
                    bind("VAULT_HOST_PATH", "/vault"), bind("COACH_CORPUS_HOST_PATH", "/corpus"),
                    {"type": "volume", "source": "coach_data", "target": "/data"}]},
                "monitor": {"ports": [{"target": 8810, "published": value("COACH_MONITOR_PORT", "8810"),
                                       "protocol": "tcp", "host_ip": "127.0.0.1"}]},
                "telegram-bot": {"volumes": [bind("COACH_ACCESS_HOST_PATH", "/app/access.json")]}}}))
        source = env.get("COACH_ACCESS_HOST_PATH", "/state/access.json")
        if "--no-path-resolution" not in rest:
            source = os.path.normpath(release.parent / source)
        end(0, f"        source: {source}\n  secret: hunter2")
    if rest[0] == "up":
        s["ups"].append(env["COACH_IMAGE"])
        image = find(env["COACH_IMAGE"])
        version = image["version"] if image else "?"
        if version in s["up_fails"]:
            end(1, err="port is already allocated")
        if version not in s["stale"]:
            s["running"] = version
            port = os.environ.get("COACH_AGENT_PORT", env.get("COACH_AGENT_PORT")) or "8800"
            project = args[args.index("-p") + 1]
            s["published"]["agent-1"] = agent(project, port)
            port = os.environ.get("COACH_MONITOR_PORT", env.get("COACH_MONITOR_PORT")) or "8810"
            s["published"]["monitor-1"] = agent(project, port, ("127.0.0.1",), service="monitor")
        end(0)
    if rest[0] == "ps":
        dead = s["dead"].get(s["running"], {})
        end(0, "\n".join(f"{x} {dead.get(x, 'running')}" for x in services if dead.get(x) != "exited"))
    if rest[0] == "logs":
        end(0, "agent log line")
end(99, err=f"docker stub: unexpected {args}")
'''

SS = r'''
import json, os, sys
s = json.load(open(os.environ["STUB_STATE"]))
if s.get("ss_fails"): sys.exit(1)
protocol = {"-Hltn": "tcp", "-Hlun": "udp"}[sys.argv[1]]
for a in s["listeners" if protocol == "tcp" else "udp_listeners"] + [
        ":".join(p) for c in s["published"].values() if c["protocol"] == protocol for p in c["ports"]]:
    print(f"LISTEN 0      4096   {a:>30}      0.0.0.0:*")
'''

CURL = """#!/bin/sh
echo "curl $*" >> "$STUB_LOG"
cat "$STUB_STATE.health" 2>/dev/null || exit 22
"""


def write_health(state_path: Path, state: dict) -> None:
    """What /health answers now, as a file the curl stub prints; no file means no answer."""
    answer = Path(f"{state_path}.health")
    running = state["running"]
    if running in state["unhealthy"]:
        answer.unlink(missing_ok=True)
    else:
        answer.write_text(json.dumps({"status": "ok"} | ({"version": running} if running != "old" else {})))


def agent(project: str, port: str, ips: tuple = ("127.0.0.1", "172.17.0.1"), protocol: str = "tcp",
          **labels: str) -> dict:
    """A container of the docker stub that publishes `port`: the coach agent unless told otherwise."""
    return {"labels": {"project": project, "service": "coach-agent", "oneoff": "False", **labels},
            "ports": [[ip, port] for ip in ips], "protocol": protocol}


def digest(name: str, version: str, salt: str = "") -> str:
    return "sha256:" + hashlib.sha256(f"{name}{version}{salt}".encode()).hexdigest()


class Host:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.releases = tmp / "releases"
        self.env_file = tmp / "env.coach"
        self.paths = {"VAULT_HOST_PATH": tmp / "vault", "COACH_CORPUS_HOST_PATH": tmp / "corpus",
                      "COACH_ACCESS_HOST_PATH": tmp / "access.json"}
        self.paths["VAULT_HOST_PATH"].mkdir()
        self.paths["COACH_CORPUS_HOST_PATH"].mkdir()
        self.paths["COACH_ACCESS_HOST_PATH"].write_text("{}")
        self.write_env()
        self.log = tmp / "calls.log"
        self.state_path = tmp / "state.json"
        self.app = tmp / "app"
        (self.app / "watchdog").mkdir(parents=True)
        (self.app / "watchdog/runner.py").write_text("")
        (self.app / "systemd").mkdir()
        (self.app / "systemd/w.service").write_text("")
        shutil.copytree(COACH / "scripts", self.app / "scripts",
                        ignore=shutil.ignore_patterns("install-watchdog.sh", "__pycache__"))
        (self.app / "scripts/install-watchdog.sh").write_text(
            'systemctl "installed from $(readlink "$COACH_RELEASES_DIR/current")"\nexit "${WATCHDOG_RC:-0}"\n')
        shutil.copy(COACH / "docker-compose.yml", self.app / "docker-compose.yml")

        self.bin = tmp / "bin"
        self.bin.mkdir()
        self._stub("docker", f"#!{sys.executable} -S\n{DOCKER}".replace(
            "def end(", inspect.getsource(write_health) + inspect.getsource(agent) + "\ndef end(", 1))
        self._stub("ss", f"#!{sys.executable} -S\n{SS}")
        self._stub("curl", CURL)
        self._stub("systemctl", '#!/bin/sh\necho "systemctl $*" >> "$STUB_LOG"\n')
        self._stub("git", '#!/bin/sh\necho "git $*" >> "$STUB_LOG"\nexit 1\n')
        self._stub("sleep", '#!/bin/sh\necho "sleep $*" >> "$STUB_LOG"\n')
        self._stub("ip", '#!/bin/sh\necho "3: docker0    inet ${STUB_IP:-172.17.0.1}/16 scope global docker0"\n')

        self.set(registry={}, volumes=VOLUMES, running="old", ups=[], listeners=[], udp_listeners=[],
                 published={"agent-1": agent("coach", "8800")}, up_fails=[], unhealthy=[],
                 stale=[], dead={}, containers=[],
                 images=[{"repo": r, "tag": "latest", "digest": digest(r, ""), "id": digest(r, "id"),
                          "version": "old"} for r in OLD_SCHEME])
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("COACH_", "COMPOSE_"))}
        self.env |= {"HOME": str(tmp / "home"), "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                     "STUB_STATE": str(self.state_path), "STUB_LOG": str(self.log), "STUB_APP": str(self.app),
                     "COACH_RELEASES_DIR": str(self.releases), "COACH_ENV_FILE": str(self.env_file),
                     "COACH_IMAGE_REPO": REPO, "COACH_DEPLOY_LOCK_TIMEOUT_S": "1"}

    def write_env(self, *lines: str, **paths: object) -> None:
        """The env file: a token, the three host paths (or `paths` instead), and `lines`."""
        self.env_file.write_text("\n".join([
            "COACH_API_TOKEN=fake-test-token",
            *(f"{k}={v}" for k, v in ({**self.paths, **paths}).items()), *lines, ""]))

    def _stub(self, name: str, text: str) -> None:
        (self.bin / name).write_text(text)
        (self.bin / name).chmod(0o755)

    @property
    def state(self) -> dict:
        return json.loads(self.state_path.read_text())

    def set(self, **changes: object) -> None:
        state = (self.state if self.state_path.exists() else {}) | changes
        self.state_path.write_text(json.dumps(state))
        write_health(self.state_path, state)

    def publish(self, version: str, label: str | None = None, salt: str = "", only: str | None = None) -> None:
        registry = self.state["registry"]
        for repo in (REPO, MEM0):
            if only in (None, repo):
                registry[f"{repo}:v{version}"] = {"digest": digest(repo, version, salt), "version": label or version,
                                                  "id": digest(repo, version, salt + "id")}
        self.set(registry=registry)

    def deploy(self, *args: str, script: Path = DEPLOY, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(script), *args], env={**self.env, **env},
                              capture_output=True, text=True)

    def ship(self, *versions: str) -> None:
        for v in versions:
            self.publish(v)
            r = self.deploy(f"v{v}")
            assert r.returncode == 0, r.stdout + r.stderr

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def clear(self) -> None:
        """Forget earlier calls and starts."""
        self.log.unlink(missing_ok=True)
        self.set(ups=[])

    @property
    def current(self) -> str | None:
        link = self.releases / "current"
        return os.readlink(link) if link.is_symlink() else None

    @property
    def folders(self) -> set[str]:
        return {p.name for p in self.releases.iterdir() if p.is_dir() and not p.is_symlink()}

    @property
    def history(self) -> list[str]:
        path = self.releases / "history"
        return path.read_text().splitlines() if path.exists() else []

    @property
    def watchdog_installs(self) -> list[str]:
        return [c.split()[-1] for c in self.calls() if c.startswith("systemctl installed from")]

    @property
    def health_urls(self) -> set[str]:
        return {c.split()[-1] for c in self.calls() if c.startswith("curl")}

    def ref(self, version: str, repo: str = REPO, salt: str = "") -> str:
        return f"{repo}@{digest(repo, version, salt)}"


@pytest.fixture
def host(tmp_path: Path):
    h = Host(tmp_path)
    yield h
    # Whatever a test did, no forbidden command ran and no stray container was left.
    assert [c for c in h.calls() if FORBIDDEN.search(c)] == []
    assert h.state["containers"] == []


def _refused_before_up(host: Host, r: subprocess.CompletedProcess[str], current: str | None) -> None:
    assert r.returncode != 0, r.stdout + r.stderr
    assert host.state["ups"] == []
    assert host.current == current
    assert not any(c.startswith("systemctl") for c in host.calls())
    assert not list(host.releases.glob(".tmp.*"))


# ---- a good deploy ---------------------------------------------------------------

def test_deploy_pulls_by_tag_and_starts_the_recorded_digests(host: Host) -> None:
    host.publish("1.2.3")
    r = host.deploy("v1.2.3")
    assert r.returncode == 0, r.stdout + r.stderr
    release = host.releases / "v1.2.3"
    assert (release / "images.env").read_text() == (
        f"COACH_IMAGE={host.ref('1.2.3')}\nCOACH_MEM0_IMAGE={host.ref('1.2.3', MEM0)}\n")
    compose = (f"docker compose -p coach --env-file {host.env_file} --env-file {release}/images.env"
               f" -f {release}/docker-compose.yml")
    calls = host.calls()
    order = [calls.index(c) for c in (
        f"docker pull {REPO}:v1.2.3", f"docker pull {MEM0}:v1.2.3", f"docker volume inspect {VOLUMES[0]}",
        f"{compose} up -d --no-build", "curl -fsS -m 5 http://127.0.0.1:8800/health", "sleep 10",
        "systemctl installed from v1.2.3")]
    assert order == sorted(order)
    assert host.state["ups"] == [host.ref("1.2.3")]
    assert host.current == "v1.2.3" and host.history == ["v1.2.3"]
    assert all((release / p).exists() for p in ("scripts/coach-compose.sh", "watchdog/runner.py", "systemd"))
    assert "hunter2" not in r.stdout + r.stderr and "fake-test-token" not in r.stdout + r.stderr


def test_settings_reach_every_command(host: Host) -> None:
    host.publish("1.2.3")
    host.set(volumes=[v.replace("coach_", "coach-rehearsal-1_", 1) for v in VOLUMES])
    r = host.deploy("v1.2.3", COACH_COMPOSE_PROJECT="coach-rehearsal-1", COACH_AGENT_PORT="9901",
                    COACH_SKIP_WATCHDOG="1")
    assert r.returncode == 0, r.stdout + r.stderr
    calls = host.calls()
    assert all("-p coach-rehearsal-1 " in c for c in calls if c.startswith("docker compose"))
    assert "curl -fsS -m 5 http://127.0.0.1:9901/health" in calls
    assert not any(c.startswith("systemctl") for c in calls)


@pytest.mark.parametrize("in_file, in_shell, want", [
    ("9901", None, "9901"), (None, "9902", "9902"), ("9901", "9902", "9902"),
    (None, None, "8800"), ("", None, "8800"), ("9901", "", "8800")])
@pytest.mark.parametrize("real", [False, True])
def test_health_is_asked_on_the_port_compose_publishes(
        host: Host, in_file: str | None, in_shell: str | None, want: str, real: bool) -> None:
    if real:
        host.set(real_docker=_real_compose())
    if in_file is not None:
        host.write_env(f"COACH_AGENT_PORT={in_file}")
    host.publish("1.2.3")
    r = host.deploy("v1.2.3", **({} if in_shell is None else {"COACH_AGENT_PORT": in_shell}))
    assert r.returncode == 0, r.stdout + r.stderr
    assert host.health_urls == {f"http://127.0.0.1:{want}/health"}


def test_health_url_setting_beats_the_port(host: Host) -> None:
    host.write_env("COACH_AGENT_PORT=9901")
    host.publish("1.2.3")
    assert host.deploy("v1.2.3", COACH_HEALTH_URL="http://127.0.0.1:7/health").returncode == 0
    assert host.health_urls == {"http://127.0.0.1:7/health"}


def test_exported_image_does_not_beat_images_env(host: Host) -> None:
    host.publish("1.2.3")
    r = host.deploy("v1.2.3", COACH_IMAGE="coach:dev", COACH_MEM0_IMAGE="coach-mem0:dev")
    assert r.returncode == 0, r.stdout + r.stderr
    assert host.state["ups"] == [host.ref("1.2.3")]


def test_redeploy_uses_the_host_images_without_a_pull(host: Host) -> None:
    host.ship("1.2.3")
    host.clear()
    host.set(registry={})
    assert host.deploy("v1.2.3").returncode == 0
    assert not any(c.startswith("docker pull") for c in host.calls())


def test_watchdog_failure_is_loud_and_keeps_the_deploy(host: Host) -> None:
    host.publish("1.2.3")
    r = host.deploy("v1.2.3", WATCHDOG_RC="1")
    assert r.returncode != 0 and "WATCHDOG WAS NOT INSTALLED" in r.stderr
    assert host.current == "v1.2.3" and host.history == ["v1.2.3"]
    assert host.state["ups"] == [host.ref("1.2.3")] and host.state["running"] == "1.2.3"


# ---- refused before anything starts --------------------------------------------------

@pytest.mark.parametrize("args", [[], ["1.2.3"], ["v1.2"], ["pipeline-v1.2.3"], ["v1.2.3", "v1.2.4"],
                                  ["v1.2.3", "--rollback"], ["--rollback", "--init"], ["--nope"]])
def test_bad_arguments_do_nothing(host: Host, args: list[str]) -> None:
    assert host.deploy(*args).returncode != 0
    assert host.calls() == [] and not host.releases.exists()


@pytest.mark.parametrize("published, missing", [(MEM0, REPO), (REPO, MEM0)])
def test_missing_image_is_named(host: Host, published: str, missing: str) -> None:
    host.ship("1.2.2")
    host.clear()
    host.publish("1.2.3", only=published)
    r = host.deploy("v1.2.3")
    _refused_before_up(host, r, "v1.2.2")
    assert f"cannot pull {missing}:v1.2.3" in r.stderr
    assert "unpublished" in r.stderr and "public" in r.stderr
    assert host.folders == {"v1.2.2"}


def test_wrong_label_is_refused(host: Host) -> None:
    host.ship("1.2.2")
    host.clear()
    host.publish("1.2.3", label="0.0.0")
    r = host.deploy("v1.2.3")
    _refused_before_up(host, r, "v1.2.2")
    assert "labelled version '0.0.0'" in r.stderr
    assert host.folders == {"v1.2.2"}


@pytest.mark.parametrize("changed", [REPO, MEM0])
def test_changed_digest_is_refused(host: Host, changed: str) -> None:
    host.ship("1.2.3")
    host.clear()
    recorded = (host.releases / "v1.2.3/images.env").read_text()
    host.publish("1.2.3", salt="again", only=changed)
    host.set(images=[])
    r = host.deploy("v1.2.3")
    _refused_before_up(host, r, "v1.2.3")
    assert "must not change" in r.stderr
    assert (host.releases / "v1.2.3/images.env").read_text() == recorded


@pytest.mark.parametrize("volume", VOLUMES)
def test_missing_volume_is_refused(host: Host, volume: str) -> None:
    host.ship("1.2.2")
    host.clear()
    host.publish("1.2.3")
    host.set(volumes=[v for v in VOLUMES if v != volume])
    r = host.deploy("v1.2.3")
    _refused_before_up(host, r, "v1.2.2")
    assert f"missing volumes: {volume}." in r.stderr
    assert host.folders == {"v1.2.2"}


def test_init_allows_missing_volumes(host: Host) -> None:
    host.publish("1.2.3")
    host.set(volumes=[])
    assert host.deploy("v1.2.3").returncode != 0
    r = host.deploy("v1.2.3", "--init")
    assert r.returncode == 0, r.stdout + r.stderr
    assert host.current == "v1.2.3"


@pytest.mark.parametrize("env_text, env, message", [
    (None, {}, "missing env file"),
    ("X=1\n", {}, "COACH_API_TOKEN is not set"),
    ("COACH_API_TOKEN=t\n", {"STUB_IP": "10.0.0.1"}, "not assigned to any local interface"),
    ("COACH_API_TOKEN=t\nCOACH_ACCESS_HOST_PATH=./access.json\n", {}, "is a relative path"),
    ("COACH_API_TOKEN=t\nCOACH_ACCESS_HOST_PATH=../../access.json\n", {}, "is a relative path"),
])
def test_failed_preflight_is_refused(host: Host, env_text: str | None, env: dict, message: str) -> None:
    host.ship("1.2.2")
    host.clear()
    host.publish("1.2.3")
    host.env_file.unlink() if env_text is None else host.env_file.write_text(env_text)
    r = host.deploy("v1.2.3", **env)
    _refused_before_up(host, r, "v1.2.2")
    assert message in r.stderr
    assert host.folders == {"v1.2.2"}


@pytest.mark.parametrize("init", [[], ["--init"]])
@pytest.mark.parametrize("wrong", ["missing", "wrong kind"])
@pytest.mark.parametrize("key, kind", [
    ("VAULT_HOST_PATH", "directory"), ("COACH_CORPUS_HOST_PATH", "directory"),
    ("COACH_ACCESS_HOST_PATH", "regular file")])
def test_bind_mount_target_must_exist_and_be_the_right_kind(
        host: Host, key: str, kind: str, wrong: str, init: list[str]) -> None:
    host.ship("1.2.2")
    host.clear()
    host.publish("1.2.3")
    target = host.paths[key]
    target.rmdir() if target.is_dir() else target.unlink()
    if wrong == "wrong kind":
        target.write_text("") if kind == "directory" else target.mkdir()
    r = host.deploy("v1.2.3", *init)
    _refused_before_up(host, r, "v1.2.2")
    assert f"{key} does not name an existing {kind}" in r.stderr
    assert "hunter2" not in r.stdout + r.stderr and str(target) not in r.stdout + r.stderr
    assert host.folders == {"v1.2.2"} and host.history == ["v1.2.2"]
    assert target.exists() is (wrong == "wrong kind")


def test_a_symlink_to_the_right_kind_is_accepted(host: Host) -> None:
    links = {}
    for key, target in host.paths.items():
        links[key] = host.tmp / f"link-{key}"
        links[key].symlink_to(target)
    host.write_env(**links)
    host.ship("1.2.3")


@pytest.mark.parametrize("port", ["9901-9905", "0"])
def test_no_single_agent_port_is_refused(host: Host, port: str) -> None:
    host.publish("1.2.3")
    host.write_env(f"COACH_AGENT_PORT={port}")
    r = host.deploy("v1.2.3")
    _refused_before_up(host, r, None)
    assert "cannot tell the one host port of coach-agent" in r.stderr


def test_an_unpublished_agent_port_is_refused_unless_the_health_url_is_given(host: Host) -> None:
    host.publish("1.2.3")
    host.set(no_ports=True)
    r = host.deploy("v1.2.3")
    _refused_before_up(host, r, None)
    assert "cannot tell the one host port of coach-agent" in r.stderr
    r = host.deploy("v1.2.3", COACH_HEALTH_URL="http://127.0.0.1:7/health")
    assert r.returncode == 0, r.stdout + r.stderr
    assert host.health_urls == {"http://127.0.0.1:7/health"}


def test_half_copied_release_never_exists(host: Host) -> None:
    host.publish("1.2.3")
    host.set(cp_fails="watchdog")
    _refused_before_up(host, host.deploy("v1.2.3"), None)
    assert host.folders == set()


def test_lock_held_past_the_timeout_is_refused(host: Host) -> None:
    host.publish("1.2.3")
    host.releases.mkdir()
    with (host.releases / "deploy.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        r = host.deploy("v1.2.3")
    assert r.returncode != 0 and "still held after 1s" in r.stderr
    assert host.calls() == [] and host.current is None
    assert host.deploy("v1.2.3").returncode == 0


# ---- failures after the start --------------------------------------------------------

def _break(host: Host, version: str, how: str) -> None:
    if how == "dead":
        host.set(dead={version: {"telegram-bot": "exited"}})
    elif how == "restarting":
        host.set(dead={version: {"mem0-api": "restarting"}})
    else:
        host.set(**{how: [version]})


@pytest.mark.parametrize("how", ["unhealthy", "stale", "up_fails", "dead", "restarting"])
def test_failed_new_version_puts_the_previous_one_back(host: Host, how: str) -> None:
    host.ship("1.2.1", "1.2.2")
    host.clear()
    host.publish("1.2.3")
    _break(host, "1.2.3", how)  # "stale": the old container keeps answering ok
    r = host.deploy("v1.2.3")
    assert r.returncode != 0
    assert host.state["ups"] == [host.ref("1.2.3"), host.ref("1.2.2")]
    assert host.state["running"] == "1.2.2"
    assert host.current == "v1.2.2" and host.history == ["v1.2.1", "v1.2.2"]
    assert host.folders == {"v1.2.1", "v1.2.2"}
    assert "agent log line" in r.stderr and "v1.2.2 runs again" in r.stderr
    assert host.watchdog_installs == ["v1.2.2"]


def test_put_back_asks_on_the_moved_port(host: Host) -> None:
    host.write_env("COACH_AGENT_PORT=9901")
    host.ship("1.2.2")
    host.clear()
    host.publish("1.2.3")
    host.set(unhealthy=["1.2.3"])
    r = host.deploy("v1.2.3")
    assert r.returncode != 0 and "v1.2.2 runs again" in r.stderr
    assert host.state["ups"] == [host.ref("1.2.3"), host.ref("1.2.2")]
    assert host.health_urls == {"http://127.0.0.1:9901/health"}


@pytest.mark.parametrize("version", ["1.2.3", "1.2.2"])  # a new version, and current itself
def test_failed_deploy_that_moves_the_port_restarts_the_watchdog(host: Host, version: str) -> None:
    """The running watchdog has the environment of its last start, with the old port."""
    host.ship("1.2.2")
    host.clear()
    host.write_env("COACH_AGENT_PORT=9901")
    host.publish(version)
    host.set(unhealthy=[version])
    r = host.deploy(f"v{version}")
    assert r.returncode != 0
    assert host.health_urls == {"http://127.0.0.1:9901/health"}
    calls = host.calls()
    assert host.watchdog_installs == ["v1.2.2"]
    last_up = max(i for i, c in enumerate(calls) if c.endswith("up -d --no-build"))
    assert calls.index("systemctl installed from v1.2.2") > last_up


def test_failed_watchdog_restart_after_a_put_back_is_loud(host: Host) -> None:
    host.ship("1.2.2")
    host.publish("1.2.3")
    host.set(unhealthy=["1.2.3"])
    r = host.deploy("v1.2.3", WATCHDOG_RC="1")
    assert r.returncode != 0 and "v1.2.2 runs again" in r.stderr
    assert "WATCHDOG WAS NOT RESTARTED" in r.stderr


def test_put_back_leaves_the_watchdog_alone_when_told_to_or_without_a_release(host: Host) -> None:
    host.publish("1.2.2")
    host.set(unhealthy=["1.2.2", "1.2.3"])
    assert host.deploy("v1.2.2").returncode != 0  # first deploy: the installed one is not ours
    host.set(unhealthy=["1.2.3"])
    assert host.deploy("v1.2.2", COACH_SKIP_WATCHDOG="1").returncode == 0
    host.publish("1.2.3")
    r = host.deploy("v1.2.3", COACH_SKIP_WATCHDOG="1")
    assert r.returncode != 0 and "NOT RESTARTED" not in r.stderr
    assert not any(c.startswith("systemctl") for c in host.calls())


def test_old_health_answer_is_waited_out(host: Host) -> None:
    host.publish("1.2.3")
    host.set(stale=["1.2.3"])  # what runs answers ok, with no version
    r = host.deploy("v1.2.3")
    assert r.returncode != 0 and "an answer without a version" in r.stderr
    assert sum(c.startswith("curl") for c in host.calls()) == 45
    assert host.calls().count("sleep 2") == 44


def test_failed_put_back_says_so(host: Host) -> None:
    host.ship("1.2.2")
    host.publish("1.2.3")
    host.set(unhealthy=["1.2.2", "1.2.3"])
    r = host.deploy("v1.2.3")
    assert r.returncode != 0 and "THE COACH MAY BE DOWN" in r.stderr
    assert "runs again" not in r.stderr
    assert host.current == "v1.2.2"


def test_failed_redeploy_of_current_leaves_it_and_rollback_works(host: Host) -> None:
    host.ship("1.2.2", "1.2.3")
    host.clear()
    host.set(unhealthy=["1.2.3"])
    r = host.deploy("v1.2.3")
    assert r.returncode != 0
    assert host.state["ups"] == [host.ref("1.2.3")]
    assert host.current == "v1.2.3" and host.folders == {"v1.2.2", "v1.2.3"}
    assert (host.releases / "current/docker-compose.yml").is_file()
    assert (host.releases / "current/images.env").is_file()
    assert "deploy-live.sh --rollback" in r.stderr
    assert host.deploy("--rollback").returncode == 0
    assert host.current == "v1.2.2" and host.state["running"] == "1.2.2"


def test_failed_redeploy_never_removes_the_folder_current_names(host: Host) -> None:
    host.ship("1.2.3")
    shutil.rmtree(host.releases / "v1.2.3")  # lost, so the redeploy creates it again
    host.set(unhealthy=["1.2.3"])
    assert host.deploy("v1.2.3").returncode != 0
    assert (host.releases / "current/images.env").is_file()


def test_failed_rollback_puts_current_back_and_keeps_the_target(host: Host) -> None:
    host.ship("1.2.2", "1.2.3")
    host.clear()
    host.set(unhealthy=["1.2.2"])
    r = host.deploy("--rollback")
    assert r.returncode != 0
    assert host.state["ups"] == [host.ref("1.2.2"), host.ref("1.2.3")]
    assert host.current == "v1.2.3" and host.state["running"] == "1.2.3"
    assert host.folders == {"v1.2.2", "v1.2.3"}
    assert (host.releases / "v1.2.2/images.env").is_file()


def test_failed_first_deploy_names_the_way_back(host: Host) -> None:
    host.publish("1.2.3")
    host.set(unhealthy=["1.2.3"])
    r = host.deploy("v1.2.3")
    assert r.returncode != 0
    assert "first-ship section of services/coach/RELEASE.md" in r.stderr
    assert host.state["ups"] == [host.ref("1.2.3")]
    assert host.current is None and host.history == [] and host.folders == set()


def test_interrupted_deploy_puts_the_previous_version_back(host: Host) -> None:
    host.ship("1.2.2")
    host.clear()
    host.publish("1.2.3")
    host.set(unhealthy=["1.2.3"])
    # The first wait between health tries stops the deploy script, like a closed terminal.
    host._stub("sleep", '#!/bin/sh\n[ -e "$STUB_LOG.once" ] || { touch "$STUB_LOG.once"; kill -HUP "$PPID"; }\n')
    r = host.deploy("v1.2.3")
    assert r.returncode == 129
    assert host.state["ups"] == [host.ref("1.2.3"), host.ref("1.2.2")]
    assert host.current == "v1.2.2" and host.folders == {"v1.2.2"}


# ---- rollback ------------------------------------------------------------------------

def test_rollback_twice_without_a_pull_returns_to_the_start(host: Host) -> None:
    host.ship("1.2.1", "1.2.2", "1.2.3")
    host.clear()
    host.set(registry={})
    for target, start in (("v1.2.2", "v1.2.3"), ("v1.2.3", "v1.2.2")):
        # As an operator would: with the script of the running release.
        r = host.deploy("--rollback", script=host.releases / "current/scripts/deploy-live.sh")
        assert r.returncode == 0, r.stdout + r.stderr
        assert r.stdout.splitlines()[0] == f"==> roll back from {start} to {target}"
        assert host.current == target
    assert not any(c.startswith("docker pull") for c in host.calls())
    assert host.history == ["v1.2.1", "v1.2.2", "v1.2.3", "v1.2.2", "v1.2.3"]
    assert host.folders == {"v1.2.1", "v1.2.2", "v1.2.3"}


def test_rollback_without_a_target_or_current_is_refused(host: Host) -> None:
    r = host.deploy("--rollback")
    assert r.returncode != 0 and "no current release" in r.stderr
    host.ship("1.2.3")
    host.clear()
    r = host.deploy("--rollback")
    assert "no version other than v1.2.3" in r.stderr
    _refused_before_up(host, r, "v1.2.3")


def _documented_way_back() -> list[str]:
    section = (COACH / "RELEASE.md").read_text().split("### Way back from the first ship\n")[1]
    return section.split("```bash\n")[1].split("```")[0].splitlines()


def _way_back(host: Host) -> None:
    """The lines of RELEASE.md that touch the release folder, as an operator pastes them."""
    home = Path(host.env["HOME"])
    home.mkdir(exist_ok=True)
    if not (home / ".coach-releases").exists():
        (home / ".coach-releases").symlink_to(host.releases)
    lines = [x for x in _documented_way_back() if ".coach-releases" in x]
    assert len(lines) == 2
    r = subprocess.run(["bash", "-e", "-c", "\n".join(lines)], env=host.env, capture_output=True, text=True)
    assert (r.returncode, r.stdout, r.stderr) == (0, "", "")


def _refused_rollback(host: Host, current: str) -> None:
    before = (host.state["running"], host.history, host.folders)
    host.clear()
    r = host.deploy("--rollback")
    _refused_before_up(host, r, current)
    assert f"no version other than {current}" in r.stderr and "abandoned" in r.stderr
    assert (host.state["running"], host.history, host.folders) == before
    assert host.calls() == []


def test_the_rehearsal_runs_the_documented_way_back() -> None:
    script = (COACH / "scripts/rehearse-deploy.sh").read_text()
    body = script.split("\nway_back() {\n")[1].split("\n}\n")[0]
    for name, value in (('"$PROJECT"', "coach"), ("$UNIT", "painforwisdom-coach-watchdog.service"),
                        ('"$COACH_ENV_FILE"', "~/workspace/painforwisdom-live/services/coach/.env.coach"),
                        ("$HOME", "~"), ('"', "")):
        body = body.replace(name, value)
    assert [x.strip() for x in body.splitlines()] == _documented_way_back()


def test_rollback_never_goes_to_a_release_abandoned_by_the_way_back(host: Host) -> None:
    host.ship("0.1.20")
    _way_back(host)
    assert host.current is None and host.history == ["v0.1.20 abandoned"]
    host.ship("0.1.21")
    assert host.history == ["v0.1.20 abandoned", "v0.1.21"]
    _refused_rollback(host, "v0.1.21")
    host.ship("0.1.22")  # from here on there is a good release to go back to
    assert host.deploy("--rollback").returncode == 0
    assert host.current == "v0.1.21"


def test_way_back_marks_every_line_once_and_needs_no_history(host: Host) -> None:
    host.releases.mkdir()
    _way_back(host)
    assert host.history == [] and not (host.releases / "history").exists()
    host.ship("1.2.1", "1.2.2")
    _way_back(host)
    _way_back(host)
    assert host.history == ["v1.2.1 abandoned", "v1.2.2 abandoned"]


def test_a_mark_hides_the_older_unmarked_lines_of_that_version(host: Host) -> None:
    host.ship("1.2.1", "1.2.2", "1.2.3")
    history = host.releases / "history"
    history.write_text("v1.2.1\nv1.2.2\nv1.2.2 abandoned\nv1.2.3\n")
    r = host.deploy("--rollback")
    assert r.returncode == 0, r.stdout + r.stderr
    assert host.current == "v1.2.1"
    history.write_text("v1.2.2\nv1.2.2 abandoned\nv1.2.1\n")
    _refused_rollback(host, "v1.2.1")


def test_a_redeploy_makes_an_abandoned_version_eligible_again(host: Host) -> None:
    host.ship("1.2.1")
    _way_back(host)
    host.ship("1.2.1")
    _refused_rollback(host, "v1.2.1")
    host.ship("1.2.2")
    assert host.history == ["v1.2.1 abandoned", "v1.2.1", "v1.2.2"]
    r = host.deploy("--rollback")
    assert r.returncode == 0, r.stdout + r.stderr
    assert host.current == "v1.2.1" and host.state["running"] == "1.2.1"


# ---- clean-up ------------------------------------------------------------------------

def test_abandoned_versions_do_not_count_among_the_three_kept(host: Host) -> None:
    host.ship("1.0.1", "1.0.2")
    _way_back(host)
    host.ship("1.0.3")
    assert host.folders == {"v1.0.3"}
    host.ship("1.0.4", "1.0.5")
    assert host.folders == {"v1.0.3", "v1.0.4", "v1.0.5"}


def test_three_versions_are_kept_and_other_images_never_touched(host: Host) -> None:
    other = {"repo": "pgvector/pgvector", "tag": "pg16", "digest": digest("pg", ""), "id": "pg", "version": ""}
    near = {**other, "repo": f"{REPO}-other", "id": "near"}
    host.set(images=[*host.state["images"], other, near])
    (host.releases / "vnotes").mkdir(parents=True)
    host.ship("1.0.1", "1.0.2", "1.0.3", "1.0.4", "1.0.5")
    assert host.folders == {"v1.0.3", "v1.0.4", "v1.0.5", "vnotes"}
    kept = {(i["repo"], i["tag"]) for i in host.state["images"]}
    assert kept == {(r, f"v1.0.{n}") for r in (REPO, MEM0) for n in (3, 4, 5)} | {
        (r, "latest") for r in OLD_SCHEME} | {("pgvector/pgvector", "pg16"), (f"{REPO}-other", "pg16")}


def test_clean_up_failure_does_not_fail_the_deploy(host: Host) -> None:
    host.ship("1.0.1", "1.0.2", "1.0.3")
    host.publish("1.0.4")
    host.set(rm_fails=True)
    r = host.deploy("v1.0.4")
    assert r.returncode == 0 and "WARN: clean-up did not finish" in r.stderr
    assert host.current == "v1.0.4"


def test_clean_up_removes_no_image_when_a_kept_release_is_unreadable(host: Host) -> None:
    host.ship("1.0.1", "1.0.2", "1.0.3")
    (host.releases / "v1.0.2/images.env").write_text("COACH_IMAGE=\n")
    host.publish("1.0.4")
    r = host.deploy("v1.0.4")
    assert r.returncode == 0 and "no image removed" in r.stderr
    assert not any(c.startswith("docker image rm") for c in host.calls())


# ---- compose files and coach-compose.sh ----------------------------------------------

def test_compose_file_builds_nothing_and_names_the_project() -> None:
    compose = yaml.safe_load((COACH / "docker-compose.yml").read_text())
    assert compose["name"] == "coach"
    assert [f"coach_{v}" for v in sorted(compose["volumes"])] == VOLUMES
    services = compose["services"]
    assert not any("build" in s for s in services.values())
    assert services["mem0-postgres"]["image"] == "pgvector/pgvector:pg16"
    builds = yaml.safe_load((COACH / "docker-compose.build.yml").read_text())["services"]
    assert set(builds) == set(services) - {"mem0-postgres"}


def test_coach_compose_defaults_to_current_and_takes_a_release(host: Host) -> None:
    host.ship("1.2.2", "1.2.3")
    host.clear()
    assert host.deploy("logs", script=COMPOSE_SH).returncode == 0
    assert host.deploy("--release", str(host.releases / "v1.2.2"), "logs", script=COMPOSE_SH).returncode == 0
    assert [re.search(r"-f \S+/(v[\d.]+)/", c)[1] for c in host.calls()] == ["v1.2.3", "v1.2.2"]


def test_coach_compose_without_a_release_never_calls_docker(host: Host) -> None:
    r = host.deploy("ps", script=COMPOSE_SH)
    assert r.returncode != 0 and "missing" in r.stderr
    assert host.calls() == []


def _real_compose() -> str:
    docker = shutil.which("docker")
    if not docker or subprocess.run([docker, "compose", "version"], capture_output=True).returncode:
        pytest.skip("docker compose is not installed")
    return docker


def _dummy_env(tmp_path: Path) -> dict[str, str]:
    return {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "VAULT_HOST_PATH": "/v",
            "COACH_CORPUS_HOST_PATH": "/c", "COACH_ACCESS_HOST_PATH": "/a"}


def test_real_compose_config_refuses_without_images(tmp_path: Path) -> None:
    """`config` only parses files: no daemon, nothing started."""
    cmd = [_real_compose(), "compose", "-p", "coach-test", "-f", str(COACH / "docker-compose.yml"), "config", "-q"]
    env = _dummy_env(tmp_path)
    r = subprocess.run(cmd, env=env, capture_output=True, text=True)
    assert r.returncode != 0 and "set by deploy-live.sh" in r.stderr
    images = {"COACH_IMAGE": "a:1", "COACH_MEM0_IMAGE": "b:1"}
    r = subprocess.run(cmd, env=env | images, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_real_compose_reads_images_env_over_the_environment(tmp_path: Path) -> None:
    _real_compose()
    release = tmp_path / "v1.2.3"
    release.mkdir()
    shutil.copy(COACH / "docker-compose.yml", release)
    (release / "images.env").write_text(f"COACH_IMAGE=r/c@{digest('c', '')}\nCOACH_MEM0_IMAGE=r/m@{digest('m', '')}\n")
    (tmp_path / "env").write_text("COACH_IMAGE=env-file:1\n")
    env = _dummy_env(tmp_path) | {"COACH_IMAGE": "exported:1", "COACH_ENV_FILE": str(tmp_path / "env"),
                                  "COACH_AGENT_PORT": "9901"}
    r = subprocess.run(["bash", str(COMPOSE_SH), "--release", str(release), "config"],
                       env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    config = yaml.safe_load(r.stdout)
    assert config["name"] == "coach"
    assert config["services"]["coach-agent"]["image"] == f"r/c@{digest('c', '')}"
    assert {p["published"] for p in config["services"]["coach-agent"]["ports"]} == {"9901"}


HOST_PATHS = ("VAULT_HOST_PATH", "COACH_CORPUS_HOST_PATH", "COACH_ACCESS_HOST_PATH")


@pytest.mark.parametrize("key, value", [
    *((key, "../../obsidian-vault") for key in HOST_PATHS),
    *(("VAULT_HOST_PATH", v) for v in (".", "./v", "../v", "../../../v", "'../../my vault #1'")),
])
def test_real_compose_config_exposes_a_relative_host_path(host: Host, key: str, value: str) -> None:
    host.set(real_docker=_real_compose())
    host.publish("1.2.3")
    paths = {k: "/srv/my dir" for k in HOST_PATHS} | {key: value}
    host.env_file.write_text("COACH_API_TOKEN=t\n" + "".join(f"{k}={v}\n" for k, v in paths.items()))
    r = host.deploy("v1.2.3")
    _refused_before_up(host, r, None)
    assert "is a relative path" in r.stderr


def test_real_compose_config_accepts_absolute_host_paths(host: Host) -> None:
    host.set(real_docker=_real_compose())
    host.publish("1.2.3")
    home = Path(host.env["HOME"])
    for folder in (home, host.tmp / "my vault #1", host.tmp / ".corpus"):
        folder.mkdir()
    (home / "access.json").write_text("{}")
    host.write_env(VAULT_HOST_PATH=f"'{host.tmp}/my vault #1'", COACH_CORPUS_HOST_PATH=host.tmp / ".corpus",
                   COACH_ACCESS_HOST_PATH="~/access.json")
    r = host.deploy("v1.2.3")
    assert r.returncode == 0, r.stdout + r.stderr
    assert host.current == "v1.2.3"


def test_real_compose_config_gives_the_paths_that_are_checked(host: Host) -> None:
    """Quotes, `~` and a shell value are resolved by compose, and that result is checked."""
    host.set(real_docker=_real_compose())
    host.publish("1.2.3")
    host.write_env(VAULT_HOST_PATH=f"'{host.tmp}/no vault #1'")
    r = host.deploy("v1.2.3")
    _refused_before_up(host, r, None)
    assert "VAULT_HOST_PATH does not name an existing directory" in r.stderr and "no vault" not in r.stderr
    host.write_env(COACH_ACCESS_HOST_PATH="~/access.json")
    r = host.deploy("v1.2.3")
    _refused_before_up(host, r, None)
    assert "COACH_ACCESS_HOST_PATH does not name an existing regular file" in r.stderr
    (home := Path(host.env["HOME"])).mkdir()
    (home / "access.json").write_text("{}")
    assert host.deploy("v1.2.3").returncode == 0  # so `~` was the home
    host.clear()
    host.write_env()
    r = host.deploy("v1.2.3", COACH_CORPUS_HOST_PATH="/nowhere/corpus")
    assert r.returncode != 0 and host.state["ups"] == []
    assert "COACH_CORPUS_HOST_PATH does not name an existing directory" in r.stderr
    assert "nowhere" not in r.stderr


# ---- the env file as systemd reads it ------------------------------------------------

@pytest.mark.parametrize("line, name", [
    ("COACH_ACCESS_HOST_PATH={path} # MARKER", "COACH_ACCESS_HOST_PATH"),
    ("COACH_ACCESS_HOST_PATH=$HOME/MARKER.json", "COACH_ACCESS_HOST_PATH"),
    ("COACH_AGENT_PORT=9000 # MARKER", "COACH_AGENT_PORT"),
    ("export COACH_AGENT_PORT=9000", "COACH_AGENT_PORT"),
    ("COACH_AGENT_PORT: 9000", "COACH_AGENT_PORT"),
    ("COACH_AGENT_BRIDGE_IP: 172.17.0.1", "COACH_AGENT_BRIDGE_IP"),
])
@pytest.mark.parametrize("in_shell", [False, True])
def test_a_line_the_watchdog_would_read_differently_is_refused(
        host: Host, line: str, name: str, in_shell: bool) -> None:
    host.set(real_docker=_real_compose())
    host.ship("1.2.2")
    host.clear()
    host.publish("1.2.3")
    host.write_env(line.format(path=host.paths["COACH_ACCESS_HOST_PATH"]))
    good = {"COACH_AGENT_PORT": "8800", "COACH_AGENT_BRIDGE_IP": "172.17.0.1",
            "COACH_ACCESS_HOST_PATH": str(host.paths["COACH_ACCESS_HOST_PATH"])}
    r = host.deploy("v1.2.3", **({name: good[name]} if in_shell else {}))
    _refused_before_up(host, r, "v1.2.2")
    assert f"line 5 of {host.env_file}" in r.stderr and f"for {name}." in r.stderr
    assert "Accepted: NAME=value" in r.stderr
    assert "MARKER" not in r.stdout + r.stderr and "9000" not in r.stdout + r.stderr


@pytest.mark.parametrize("line", [
    'OPENAI_API_KEY="MARKER',                       # compose cannot parse the file
    "MARKER is not an assignment",
    "COACH_AGENT_PORT=MARKER",                      # both read it; compose refuses the port
    "COACH_MONITOR_PORT=MARKER",
    "COACH_AGENT_BRIDGE_IP=MARKER",
    "VAULT_HOST_PATH=/MARKER",
    "VAULT_HOST_PATH=./MARKER",
    "VAULT_HOST_PATH=/a:/MARKER:/c:/d",
    "VAULT_HOST_PATH=MARKER",                       # a named volume
])
def test_no_refusal_shows_a_value_of_the_env_file(host: Host, line: str) -> None:
    host.set(real_docker=_real_compose())
    host.publish("1.2.3")
    host.write_env(line)
    r = host.deploy("v1.2.3")
    _refused_before_up(host, r, None)
    assert "FAIL: " in r.stderr
    assert "MARKER" not in r.stdout + r.stderr and "fake-test-token" not in r.stdout + r.stderr


# ---- a published port is in use ------------------------------------------------------

HEALTH_SETTINGS = [{}, {"COACH_HEALTH_URL": "http://127.0.0.1:7/health"}]


@pytest.mark.parametrize("env", HEALTH_SETTINGS)
@pytest.mark.parametrize("real", [False, True])
@pytest.mark.parametrize("lines", [
    ["COACH_AGENT_PORT=8810"], ["COACH_AGENT_PORT=9901", "COACH_MONITOR_PORT=9901"],
    ["COACH_AGENT_PORT=9901", "COACH_MONITOR_PORT=9900-9902"]])
def test_the_port_of_another_service_is_refused(host: Host, lines: list[str], real: bool, env: dict) -> None:
    if real:
        host.set(real_docker=_real_compose())
    host.ship("1.2.2")
    host.clear()
    host.publish("1.2.3")
    host.write_env(*lines)
    r = host.deploy("v1.2.3", **env)
    _refused_before_up(host, r, "v1.2.2")
    assert "COACH_AGENT_PORT is also the port of the service monitor (COACH_MONITOR_PORT)" in r.stderr
    message = r.stderr.split("FAIL: ")[1]
    assert "99" not in message and "8810" not in message


@pytest.mark.parametrize("env", HEALTH_SETTINGS)
@pytest.mark.parametrize("address, conflict", [
    ("127.0.0.1", True), ("172.17.0.1", True), ("0.0.0.0", True), ("*", True), ("[::]", True),
    ("0.0.0.0%docker0", True), ("[::ffff:127.0.0.1]", True),
    ("192.0.2.7", False), ("127.0.0.2", False), ("[::1]", False), ("[fe80::1]%eth0", False),
])
def test_a_port_with_a_foreign_listener_is_refused(host: Host, address: str, conflict: bool, env: dict) -> None:
    host.ship("1.2.2")
    host.clear()
    host.publish("1.2.3")
    host.write_env("COACH_AGENT_PORT=9901")
    host.set(listeners=[f"{address}:9901", "0.0.0.0:99010", "127.0.0.1:19901"])
    r = host.deploy("v1.2.3", **env)
    if conflict:
        _refused_before_up(host, r, "v1.2.2")
        assert "already listens on the port in COACH_AGENT_PORT" in r.stderr.replace("\n     ", "")
        assert "9901" not in r.stdout + r.stderr
    else:
        assert r.returncode == 0, r.stdout + r.stderr


def test_a_foreign_listener_on_the_bridge_address_of_the_env_file_is_refused(host: Host) -> None:
    host.publish("1.2.3")
    host.write_env("COACH_AGENT_BRIDGE_IP=172.18.0.1", "COACH_AGENT_PORT=9901")
    host.set(listeners=["172.18.0.1:9901"])
    _refused_before_up(host, host.deploy("v1.2.3", STUB_IP="172.18.0.1"), None)
    host.set(listeners=["172.17.0.1:9901"])
    assert host.deploy("v1.2.3", STUB_IP="172.18.0.1").returncode == 0


@pytest.mark.parametrize("ips", [("127.0.0.1", "172.17.0.1"), ("127.0.0.1",), ("0.0.0.0", "::")])
def test_the_port_the_current_agent_holds_is_accepted(host: Host, ips: tuple) -> None:
    host.write_env("COACH_AGENT_PORT=9901")
    host.set(published={"agent-1": agent("coach", "9901", ips)})
    host.ship("1.2.3")


@pytest.mark.parametrize("labels", [{"service": "monitor"}, {"project": "other"}, {"oneoff": "True"}])
def test_a_port_published_by_another_container_is_refused(host: Host, labels: dict) -> None:
    stray = {"project": "coach", "port": "9901"} | labels
    host.publish("1.2.3")
    host.write_env("COACH_AGENT_PORT=9901")
    host.set(published={"agent-1": agent("coach", "8800"), "stray-1": agent(**stray)})
    r = host.deploy("v1.2.3")
    _refused_before_up(host, r, None)
    assert "already published by the container stray-1" in r.stderr
    host.set(published={"stray-1": agent(**stray, ips=("192.0.2.7",))})
    assert host.deploy("v1.2.3").returncode == 0


def test_the_agent_does_not_excuse_a_listener_on_an_address_it_does_not_hold(host: Host) -> None:
    host.publish("1.2.3")
    host.set(published={"agent-1": agent("coach", "8800", ("127.0.0.1",))}, listeners=["172.17.0.1:8800"])
    _refused_before_up(host, host.deploy("v1.2.3"), None)


@pytest.mark.parametrize("env", HEALTH_SETTINGS)
@pytest.mark.parametrize("how", ["missing", "fails"])
def test_the_port_check_fails_closed_without_ss(host: Host, how: str, env: dict) -> None:
    host.publish("1.2.3")
    if how == "fails":
        host.set(ss_fails=True)
    else:  # every other tool of the host, so that its own ss cannot be found
        (host.bin / "ss").unlink()
        for folder in filter(os.path.isdir, os.environ["PATH"].split(os.pathsep)):
            for tool in os.listdir(folder):
                if tool != "ss" and not os.path.lexists(host.bin / tool):
                    (host.bin / tool).symlink_to(Path(folder) / tool)
        env = {**env, "PATH": str(host.bin)}
    r = host.deploy("v1.2.3", **env)
    _refused_before_up(host, r, None)
    assert "cannot check that the ports of the coach are free" in r.stderr


@pytest.mark.parametrize("real", [False, True])
@pytest.mark.parametrize("address, conflict", [
    ("127.0.0.1", True), ("0.0.0.0", True), ("*", True), ("172.17.0.1", False), ("192.0.2.7", False)])
def test_a_monitor_port_with_a_foreign_listener_is_refused(
        host: Host, address: str, conflict: bool, real: bool) -> None:
    if real:
        host.set(real_docker=_real_compose())
    host.ship("1.2.2")
    host.clear()
    host.publish("1.2.3")
    host.write_env("COACH_MONITOR_PORT=9901")
    host.set(listeners=[f"{address}:9901"])
    r = host.deploy("v1.2.3")
    if conflict:
        _refused_before_up(host, r, "v1.2.2")
        assert ("something other than the current monitor already listens on the port in COACH_MONITOR_PORT"
                in r.stderr)
        assert "9901" not in r.stdout + r.stderr and "127.0.0.1" not in r.stderr
    else:
        assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.parametrize("labels", [{"service": "coach-agent"}, {"project": "other"}, {"oneoff": "True"}])
def test_a_monitor_port_published_by_another_container_is_refused(host: Host, labels: dict) -> None:
    stray = {"project": "coach", "port": "9901", "service": "monitor"} | labels
    host.publish("1.2.3")
    host.write_env("COACH_MONITOR_PORT=9901")
    host.set(published={"stray-1": agent(**stray)})
    r = host.deploy("v1.2.3")
    _refused_before_up(host, r, None)
    assert "the port in COACH_MONITOR_PORT is already published by the container stray-1" in r.stderr
    assert "The service monitor needs it" in r.stderr and "9901" not in r.stderr
    host.set(published={"stray-1": agent(**stray, ips=("192.0.2.7",))})
    assert host.deploy("v1.2.3").returncode == 0


def test_the_port_the_current_monitor_holds_is_accepted(host: Host) -> None:
    host.write_env("COACH_MONITOR_PORT=9901")
    host.set(published={"monitor-1": agent("coach", "9901", ("127.0.0.1",), service="monitor")})
    host.ship("1.2.3")
    assert host.state["published"]["monitor-1"]["ports"] == [["127.0.0.1", "9901"]]
    host.ship("1.2.4")  # and what that deploy started


def test_two_services_cannot_swap_their_ports(host: Host) -> None:
    """Whichever starts first finds the container of the other still on its new port."""
    host.ship("1.2.2")
    host.clear()
    host.publish("1.2.3")
    host.write_env("COACH_AGENT_PORT=8810", "COACH_MONITOR_PORT=8800")
    r = host.deploy("v1.2.3")
    _refused_before_up(host, r, "v1.2.2")
    assert "the port in COACH_AGENT_PORT is already published by the container monitor-1" in r.stderr


@pytest.mark.parametrize("profiles, refused", [((), False), (("COMPOSE_PROFILES=eval",), True)])
def test_only_a_service_the_deploy_starts_can_be_in_the_way(host: Host, profiles: tuple, refused: bool) -> None:
    """`up` starts a service with a profile only when COMPOSE_PROFILES names it, here in the env file."""
    host.set(real_docker=_real_compose())
    compose_file = host.app / "docker-compose.yml"
    text = compose_file.read_text().replace('    profiles: ["eval"]\n', '    profiles: ["eval"]\n    ports: ["8800:1"]\n')
    assert '"8800:1"' in text
    compose_file.write_text(text)
    host.publish("1.2.3")
    host.write_env(*profiles)
    r = host.deploy("v1.2.3")
    if refused:
        _refused_before_up(host, r, None)
        assert "COACH_AGENT_PORT is also the port of the service coach-eval." in r.stderr
    else:
        assert r.returncode == 0, r.stdout + r.stderr


def _check_ports(host: Host, **services: list[dict]) -> str:
    """The message of check_agent_port.py for these `ports:` entries; empty when it accepts them."""
    config = {"services": {"coach-agent": {}} | {name: {"ports": ports} for name, ports in services.items()}}
    r = subprocess.run([sys.executable, "-I", str(COACH / "scripts/check_agent_port.py"), "coach"],
                       input=json.dumps(config), env=host.env, capture_output=True, text=True)
    assert r.returncode == (1 if r.stderr else 0) and "Traceback" not in r.stderr and r.stdout == ""
    return r.stderr


def test_a_service_the_script_does_not_know_is_checked_too(host: Host) -> None:
    host.set(published={}, listeners=["127.0.0.1:9901"])
    port = {"target": 1, "published": "9901"}
    message = _check_ports(host, new=[port])
    assert "the current new already listens on a port of the service new" in message and "9901" not in message
    assert _check_ports(host, new=[port | {"host_ip": "192.0.2.7"}]) == ""
    assert _check_ports(host, new=[port | {"protocol": "udp"}]) == ""
    host.set(udp_listeners=["0.0.0.0:9901"])
    assert "already listens" in _check_ports(host, new=[port | {"protocol": "udp"}])
    host.set(listeners=[], udp_listeners=[], published={"x-1": agent("x", "9901", protocol="udp")})
    assert _check_ports(host, new=[port]) == ""
    assert "by the container x-1" in _check_ports(host, new=[port | {"protocol": "udp"}])


@pytest.mark.parametrize("a, b, refused", [
    ({}, {}, True), ({}, {"host_ip": "127.0.0.1"}, True), ({"host_ip": "0.0.0.0"}, {"host_ip": "192.0.2.7"}, True),
    ({"host_ip": "127.0.0.1"}, {"host_ip": "127.0.0.1"}, True),
    ({"host_ip": "127.0.0.1"}, {"host_ip": "192.0.2.7"}, False), ({}, {"protocol": "udp"}, False),
    ({}, {"published": "9900-9902"}, True), ({}, {"published": "9902-9903"}, False),
    ({"published": "0"}, {"published": "0"}, False), ({"published": None}, {"published": None}, False),
])
def test_two_services_on_one_port_are_refused_when_their_addresses_overlap(
        host: Host, a: dict, b: dict, refused: bool) -> None:
    host.set(published={})
    port = {"target": 1, "published": "9901"}
    message = _check_ports(host, one=[port | a], two=[port | b])
    assert ("a port of the service one is also the port of the service two" in message) is refused
    assert bool(message) is refused


def test_a_range_is_refused_only_when_all_of_it_is_taken(host: Host) -> None:
    ports = [{"target": 1, "published": "9901-9902"}]
    host.set(published={"x-1": agent("x", "9901")}, listeners=[])
    assert _check_ports(host, new=ports) == ""
    host.set(listeners=["127.0.0.1:9902"])
    assert "already published by the container x-1" in _check_ports(host, new=ports)


def test_the_messages_name_the_variable_of_the_compose_file() -> None:
    from scripts.check_agent_port import VARIABLES
    services = yaml.safe_load((COACH / "docker-compose.yml").read_text())["services"]
    used = {name: set(re.findall(r"\$\{(\w+_PORT)\b", " ".join(service["ports"])))
            for name, service in services.items() if service.get("ports")}
    assert used == {name: {variable} for name, variable in VARIABLES.items()}

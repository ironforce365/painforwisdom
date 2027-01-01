#!/usr/bin/env python3
"""Coach watchdog loop — HOST-side prober + healer + alerter.

Runs as a systemd --user service (see systemd/painforwisdom-coach-watchdog.service)
so it survives any container/stack failure — the exact blind spot of 2026-07-01→04,
when the in-stack "monitor" (a read-only conversation viewer) watched a 3-day DNS
outage without a peep. STDLIB ONLY: the host has no project venv; urllib +
subprocess is the whole dependency surface.

It heals the release the deploy made `current` in COACH_RELEASES_DIR, never a
checkout: a pipeline ship moves the live checkout's compose file. Each cycle holds
the deploy lock, so a deploy and a heal never overlap; while a deploy holds it the
whole cycle is skipped. Without a usable `current` it alerts once and does nothing.

The coach env file (COACH_ENV_FILE) is read by docker compose only, here as in a deploy:
  - A heal gives compose the file with --env-file and a child environment without any of
    its variables (_compose_env), so compose resolves each one as a deploy would, from
    the file as it is at that moment.
  - The watchdog's own settings (Settings) are compose's reading too (check_env_file.py),
    taken once, at start: a deploy restarts the watchdog, so they are the deployed ones. A
    later edit must not move the probe to a port nobody listens on yet. While the file
    cannot be read, nothing is probed or healed, every cycle tries again, and alerts take
    the token and the chat id from a simpler reading without docker.
No value of the file and no message of compose, which can quote it, is ever logged.

Every cycle (COACH_WATCHDOG_INTERVAL_S, default 60s):
  1. GET agent /health/deep on localhost, port COACH_AGENT_PORT of the env file
     (default 8800) — carries api_dns + mem0 checks run from INSIDE the container,
     where the outage lived.
  2. Check the telegram-bot container is running AND has produced log output
     recently — the bot polls Telegram every ~10s, so a quiet log means a hung
     process or the post-host-crash docker log black hole.
  3. Feed results into watchdog.logic.decide(); execute its actions:
     restart/recreate via `docker compose` on the current release, alerts via the
     Telegram bot API (TELEGRAM_COACH_ALERT_CHAT_ID).

Self-heal target: failure → detected ≤60s → healed at the 2nd failing cycle
(~2min) → verified next cycle. Well under the 5-minute ceiling.
"""
from __future__ import annotations

import fcntl
import json
import logging
import math
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

# Allow running as a plain script (systemd ExecStart=…/watchdog/runner.py). scripts/ is no
# package, and its folder is in every release beside this one.
_COACH = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(_COACH), str(_COACH / "scripts")]

import check_env_file  # noqa: E402
from watchdog.logic import Action, Probe, WatchdogState, decide  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("coach.watchdog")

# These say where the env file and the release are, so they come from the environment only,
# as for coach-compose.sh. The unit sets none of them.
RELEASES_DIR = Path(os.environ.get("COACH_RELEASES_DIR") or Path.home() / ".coach-releases")
ENV_FILE = Path(
    os.environ.get("COACH_ENV_FILE")
    or Path.home() / "workspace/painforwisdom-live/services/coach/.env.coach"
)
# The project name decides the volume names: another name means empty volumes.
COMPOSE_PROJECT = os.environ.get("COACH_COMPOSE_PROJECT") or "coach"

# Long enough for a busy host: compose only parses a file here.
ENV_READ_TIMEOUT_S = 20
DEFAULT_INTERVAL_S = 60.0


@dataclass(frozen=True)
class Settings:
    """What the watchdog itself needs from the env file."""

    agent_deep_url: str
    bot_container: str
    bot_log_stale_s: int
    interval_s: float
    alert_token: str
    alert_chat_id: str


class SettingsUnknown(Exception):
    """The env file gave no usable settings. Its text holds no value: it is logged and sent."""


# Set by the first good reading and kept until the process ends.
_settings: Settings | None = None
_settings_alerted = False

# True once the missing release was alerted; cleared when a release is back.
_no_release_alerted = False


def _read_settings() -> Settings:
    """The settings as docker compose reads the env file. For the watchdog's own four, a
    value in the process environment wins (tests, the rehearsal)."""
    own = ("COACH_AGENT_DEEP_URL", "COACH_BOT_CONTAINER", "COACH_BOT_LOG_STALE_S", "COACH_WATCHDOG_INTERVAL_S")
    shared = ("COACH_AGENT_PORT", "TELEGRAM_COACH_BOT_TOKEN", "TELEGRAM_COACH_ALERT_CHAT_ID")
    try:
        data = ENV_FILE.read_bytes()
    except OSError as e:
        raise SettingsUnknown(f"cannot read {ENV_FILE}: {e.strerror}") from None
    try:
        got = check_env_file.compose_reads(
            data, [*own, *shared], environ=_compose_env(), timeout=ENV_READ_TIMEOUT_S)
    except check_env_file.Unreadable as e:
        raise SettingsUnknown(f"docker compose cannot read {f'line {e.line} of ' if e.line else ''}{ENV_FILE}") from None
    except subprocess.TimeoutExpired:
        raise SettingsUnknown(f"docker compose did not answer in {ENV_READ_TIMEOUT_S} s") from None
    except OSError as e:
        raise SettingsUnknown(f"cannot run docker compose: {e.strerror}") from None
    except Exception as e:  # noqa: BLE001 - its text could quote the file
        raise SettingsUnknown(f"cannot read {ENV_FILE} with docker compose: {type(e).__name__}") from None
    got |= {name: os.environ[name] for name in own if os.environ.get(name)}

    def number(name: str, default: str) -> float:
        try:
            value = float(got.get(name) or default)
        except ValueError:
            value = math.nan
        if not 0 < value < math.inf:
            raise SettingsUnknown(f"{name} is not a positive number")
        return value

    url = got.get("COACH_AGENT_DEEP_URL")
    if not url:
        # The default is the one of docker-compose.yml; empty counts as unset there too.
        port = got.get("COACH_AGENT_PORT") or "8800"
        if not (port.isascii() and port.isdigit() and 0 < int(port) < 65536):
            raise SettingsUnknown("COACH_AGENT_PORT is not one port number")
        url = f"http://localhost:{port}/health/deep"
    return Settings(
        agent_deep_url=url,
        bot_container=got.get("COACH_BOT_CONTAINER") or "coach-telegram-bot-1",
        # The bot logs a getUpdates line every ~10s; 5 minutes of silence is unambiguous.
        bot_log_stale_s=math.ceil(number("COACH_BOT_LOG_STALE_S", "300")),
        interval_s=number("COACH_WATCHDOG_INTERVAL_S", str(DEFAULT_INTERVAL_S)),
        alert_token=got.get("TELEGRAM_COACH_BOT_TOKEN", ""),
        alert_chat_id=got.get("TELEGRAM_COACH_ALERT_CHAT_ID", ""),
    )


def _load_settings() -> SettingsUnknown | None:
    """Read the settings unless they are known; the reason when that fails."""
    global _settings
    if _settings is None:
        try:
            _settings = _read_settings()
        except SettingsUnknown as e:
            log.error("settings unknown: %s", e)
            return e
        log.info("settings read from %s", ENV_FILE)
    return None


@contextmanager
def _deploy_lock() -> Iterator[bool]:
    """Hold deploy.lock for the block; yields False when a deploy has it.

    A missing lock file is created, so a deploy that starts mid-cycle waits. A
    missing directory yields True: there is no deploy and no `current` either.
    """
    try:
        fd = os.open(RELEASES_DIR / "deploy.lock", os.O_RDWR | os.O_CREAT, 0o644)
    except FileNotFoundError:
        yield True
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)  # releases the lock


def _current_release() -> Path | None:
    """The folder `current` points at right now, or None when there is nothing
    compose could start from (no symlink, dangling, or files missing)."""
    release = (RELEASES_DIR / "current").resolve()
    if all((release / name).is_file() for name in ("docker-compose.yml", "images.env")):
        return release
    return None


def _compose_cmd(*args: str) -> list[str]:
    release = _current_release()
    if release is None:
        raise RuntimeError(f"no usable coach release at {RELEASES_DIR / 'current'}")
    return [
        "docker", "compose",
        "-p", COMPOSE_PROJECT,
        "--env-file", str(ENV_FILE),
        "--env-file", str(release / "images.env"),
        "-f", str(release / "docker-compose.yml"),
        *args,
    ]


def _compose_env() -> dict[str, str]:
    """What docker and compose need themselves, and nothing else. The process environment
    beats --env-file, so any other variable could change what compose resolves."""
    return {k: v for k, v in os.environ.items() if k in ("PATH", "HOME") or k.startswith("DOCKER_")}


def probe_agent(url: str) -> tuple[bool, bool | None, bool | None]:
    """(agent_http, api_dns, mem0). 200 and 503 both carry a checks body; an
    unreachable/timeout agent yields (False, None, None) — unknown deep state."""
    try:
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310 - localhost
            body = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        if e.code == 503:
            try:
                body = json.loads(e.read().decode())
            except Exception:  # noqa: BLE001
                return False, None, None
        else:
            return False, None, None
    except Exception:  # noqa: BLE001 - conn refused, timeout, bad json…
        return False, None, None
    checks = body.get("checks", {})
    return True, checks.get("api_dns"), checks.get("mem0")


def probe_bot(container: str, log_stale_s: int) -> bool:
    """Bot container running AND its docker log has fresh output."""
    try:
        state = subprocess.run(
            ["docker", "inspect", container, "--format", "{{.State.Running}}"],
            capture_output=True, text=True, timeout=15,
        )
        if state.returncode != 0 or state.stdout.strip() != "true":
            return False
        logs = subprocess.run(
            ["docker", "logs", container, "--since", f"{log_stale_s}s"],
            capture_output=True, text=True, timeout=15,
        )
        return bool(logs.stdout.strip() or logs.stderr.strip())
    except Exception:  # noqa: BLE001
        return False


def _alert_target() -> tuple[str, str]:
    """(token, chat id). Before the first good reading they come from the port of systemd's
    parser, which needs no docker: right for plain NAME=value lines, and better than silence."""
    if _settings is not None:
        return _settings.alert_token, _settings.alert_chat_id
    try:
        env = check_env_file.systemd_reads(ENV_FILE.read_bytes())
    except Exception as e:  # noqa: BLE001 - its text could quote the file
        log.error("cannot read %s without docker either: %s", ENV_FILE, type(e).__name__)
        return "", ""
    return env.get("TELEGRAM_COACH_BOT_TOKEN", ""), env.get("TELEGRAM_COACH_ALERT_CHAT_ID", "")


def send_alert(message: str) -> None:
    """Best-effort Telegram DM to the admin chat. The watchdog runs on the host
    (working DNS even when containers are broken), so this path stays alive
    during exactly the outages it reports."""
    token, chat_id = _alert_target()
    if not token or not chat_id:
        log.warning("alert not sent (no token/chat configured): %s", message)
        return
    try:
        data = urllib.parse.urlencode({"chat_id": chat_id, "text": f"🩺 {message}"}).encode()
        urllib.request.urlopen(  # noqa: S310 - fixed https host
            f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=15
        )
    except Exception as e:  # noqa: BLE001 - alerting must never kill the loop
        # Not the message: one about the URL quotes the token.
        log.error("failed to send telegram alert: %s %s", type(e).__name__, getattr(e, "code", ""))


def execute(action: Action) -> None:
    if action.kind == "alert":
        log.warning("ALERT: %s", action.message)
        send_alert(action.message)
        return
    if action.kind == "restart":
        cmd = _compose_cmd("restart", *action.services)
    elif action.kind == "recreate":
        cmd = _compose_cmd(
            "up", "-d", "--no-build", "--force-recreate", "--no-deps", *action.services
        )
    else:
        log.error("unknown action kind %r", action.kind)
        return
    log.warning("healing: %s", " ".join(cmd))
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True, timeout=300, env=_compose_env()
        )
        failure = f"rc={out.returncode}" if out.returncode else ""
    except Exception as e:  # noqa: BLE001
        failure = type(e).__name__
    if failure:
        log.error("heal command failed (%s). Its message is not shown, because it can quote the env"
                  " file. To see it: %s/scripts/coach-compose.sh config -q", failure, RELEASES_DIR / "current")
        send_alert(f"coach watchdog: heal command FAILED ({failure}) — {' '.join(action.services)}")


def _settings_ready() -> bool:
    """Are the settings known? If not, log every cycle and alert once."""
    global _settings_alerted
    unknown = _load_settings()
    if unknown is not None and not _settings_alerted:
        _settings_alerted = True
        send_alert(f"coach watchdog: cannot read its settings, auto-heal is OFF until it can: {unknown}")
    return unknown is None


def _release_ready() -> bool:
    """Is there a release to heal? If not, log every cycle and alert once."""
    global _no_release_alerted
    if _current_release() is not None:
        _no_release_alerted = False
        return True
    log.error("no usable coach release at %s: not probing, not healing", RELEASES_DIR / "current")
    if not _no_release_alerted:
        _no_release_alerted = True
        send_alert(
            "coach watchdog: no current coach release found, auto-heal is OFF "
            "until a deploy succeeds"
        )
    return False


def run_once(state: WatchdogState) -> None:
    with _deploy_lock() as free:
        if not free:
            log.info("a deploy is running: cycle skipped")
            return
        settings_ready = _settings_ready()  # first: the other alert needs the token
        if _release_ready() and settings_ready:
            _probe_and_heal(state)


def _probe_and_heal(state: WatchdogState) -> None:
    agent_http, api_dns, mem0 = probe_agent(_settings.agent_deep_url)
    bot_alive = probe_bot(_settings.bot_container, _settings.bot_log_stale_s)
    probe = Probe(agent_http=agent_http, api_dns=api_dns, mem0=mem0, bot_alive=bot_alive)
    decision = decide(state, probe)
    if decision.actions:
        log.info("probe=%s -> %d action(s)", probe, len(decision.actions))
    for action in decision.actions:
        execute(action)


def main() -> None:
    log.info(
        "coach watchdog up: releases_dir=%s project=%s env_file=%s",
        RELEASES_DIR, COMPOSE_PROJECT, ENV_FILE,
    )
    _load_settings()  # at once, as close to the deploy as possible; a failure is tried again
    state = WatchdogState()
    while True:
        try:
            run_once(state)
        except Exception:  # noqa: BLE001 - the loop must survive anything
            log.exception("watchdog cycle failed")
        time.sleep(_settings.interval_s if _settings else DEFAULT_INTERVAL_S)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Refuse a COACH_AGENT_PORT that coach-agent could not bind, before the deploy starts anything.

  Usage: docker compose ... config --format json | check_agent_port.py <compose project>

`up` replaces the running agent first. If the new one cannot bind its port, the release that is
put back has the same env file and the same conflict, and the coach stays down. Refused:

  - a port that another service of the project publishes;
  - a port that something else already listens on, or that another running container publishes, on
    one of the addresses coach-agent publishes. A wildcard listener conflicts with every address.

The current agent may hold the port: `up` replaces it. Without root the owner of docker's
listening socket is not visible, so the agent is recognised by the compose labels of its
container, and its listeners by the addresses that container publishes.

Fails closed when `ss` or docker gives no answer. The config holds secrets and arrives on stdin.
Messages name variables, services and containers, never the port or the addresses.
"""
from __future__ import annotations

import ipaddress
import json
import subprocess
import sys

ANY = "any"  # a wildcard address, IPv4 or IPv6


def die(message: str) -> None:
    sys.exit(f"FAIL: {message}\n      Nothing was started. See services/coach/RELEASE.md.")


def run(*command: str) -> str:
    try:
        r = subprocess.run(command, capture_output=True, text=True)
    except OSError:
        die(f"'{command[0]}' not found; cannot check that the port of coach-agent is free.")
    if r.returncode:
        die(f"'{command[0]} {command[1]}' failed; cannot check that the port of coach-agent is free.")
    return r.stdout


def address(text: str | None) -> str:
    """One spelling per address: no brackets, no %interface, IPv4 inside IPv6 as IPv4."""
    text = (text or "").split("%")[0].strip("[]")
    if text in ("", "*"):
        return ANY
    ip = ipaddress.ip_address(text)
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ANY if ip.is_unspecified else str(ip)


def overlap(a: str, b: str) -> bool:
    return a == b or ANY in (a, b)


def includes(published: object, port: int) -> bool:
    first, _, last = str(published or "0").partition("-")
    return int(first) <= port <= int(last or first)


def main(project: str) -> None:
    services = json.load(sys.stdin)["services"]
    own = [p for p in services["coach-agent"].get("ports") or [] if p.get("target") == 8800]
    if not own:
        return  # nothing is published; the deploy decides whether it can go on without a port
    ports = {str(p.get("published") or "") for p in own}
    # A range or 0 leaves the choice to docker: neither this check nor the watchdog could know it.
    text = ports.pop() if len(ports) == 1 else ""
    if not (text.isascii() and text.isdigit() and text[0] != "0"):
        die("cannot tell the one host port of coach-agent; set COACH_AGENT_PORT to a single port number.")
    port = int(text)

    for name, service in services.items():
        if name != "coach-agent" and any(
                p.get("protocol", "tcp") == "tcp" and includes(p.get("published"), port)
                for p in service.get("ports") or []):
            die(f"COACH_AGENT_PORT is also the port of the service {name}. Choose another one.")

    wanted = {address(p.get("host_ip")) for p in own}
    held: set[str] = set()  # by the current agent, on this port
    found = run("docker", "ps", "--quiet", "--no-trunc", "--filter", f"publish={port}/tcp").split()
    for container in json.loads(run("docker", "inspect", *found)) if found else []:
        labels = container["Config"].get("Labels") or {}
        published = {address(b.get("HostIp"))
                     for inner, bindings in (container["NetworkSettings"].get("Ports") or {}).items()
                     for b in bindings or [] if inner.endswith("/tcp") and b.get("HostPort") == str(port)}
        if (labels.get("com.docker.compose.project"), labels.get("com.docker.compose.service"),
                labels.get("com.docker.compose.oneoff", "False")) == (project, "coach-agent", "False"):
            held |= published
        elif any(overlap(a, w) for a in published for w in wanted):
            die(f"the port in COACH_AGENT_PORT is already published by the container"
                f" {container['Name'].strip('/')}. Choose another one, or stop that container.")

    for line in run("ss", "-Hltn").splitlines():
        local, _, number = line.split()[3].rpartition(":")
        if number != str(port) or address(local) in held:
            continue
        if any(overlap(address(local), w) for w in wanted):
            die("something other than the current coach-agent already listens on the port in"
                " COACH_AGENT_PORT.\n      `sudo ss -ltnp` shows what it is. Choose another port, or"
                " stop that program.")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: check_agent_port.py <compose project> < config.json")
    try:
        main(sys.argv[1])
    except (ValueError, LookupError, TypeError, AttributeError) as error:
        die(f"cannot check that the port of coach-agent is free ({type(error).__name__}).")

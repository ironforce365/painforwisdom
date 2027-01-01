#!/usr/bin/env python3
"""Refuse a host port that a coach service could not bind, before the deploy starts anything.

  Usage: docker compose ... config --format json | check_agent_port.py <compose project>

`up` replaces the running containers first. If a new one cannot bind its port, the release that is
put back has the same env file and the same conflict, and the coach stays down. So every port that
a service in the config publishes is checked. Give it the config `up` will use, without
`--profile`: a service that is not started binds nothing. Refused:

  - a port of coach-agent that is not one single number: the health check and the watchdog need it;
  - a port that two services publish on overlapping addresses;
  - a port that something else already listens on, or that another running container publishes, on
    one of the addresses the service publishes. A wildcard listener conflicts with every address.

The current container of the same service may hold the port: `up` replaces it. One of another
service may not, because it can still be there when the new one starts. Without root the owner of
docker's listening socket is not visible, so a container is recognised by its compose labels, and
its listeners by the addresses it publishes.

A range is refused when all of its ports are taken, and no port or 0 never is: docker chooses.

Fails closed when `ss` or docker gives no answer. The config holds secrets and arrives on stdin.
Messages name variables, services and containers, never a port or an address.
"""
from __future__ import annotations

import ipaddress
import json
import subprocess
import sys
from itertools import combinations
from typing import NamedTuple

ANY = "any"  # a wildcard address, IPv4 or IPv6
# For the messages only: the resolved config no longer says which variable gave a port.
VARIABLES = {"coach-agent": "COACH_AGENT_PORT", "monitor": "COACH_MONITOR_PORT"}
LISTENERS = {"tcp": "-Hltn", "udp": "-Hlun"}  # options of ss


class Published(NamedTuple):
    """One `ports:` entry of a service."""
    service: str
    protocol: str
    address: str
    ports: range


class Holder(NamedTuple):
    """What has a port now. `service` is set for a current container of this project."""
    protocol: str
    address: str
    port: int
    service: str | None
    container: str | None


def die(message: str) -> None:
    sys.exit(f"FAIL: {message}\n      Nothing was started. See services/coach/RELEASE.md.")


def run(*command: str) -> str:
    try:
        r = subprocess.run(command, capture_output=True, text=True)
    except OSError:
        die(f"'{command[0]}' not found; cannot check that the ports of the coach are free.")
    if r.returncode:
        die(f"'{command[0]} {command[1]}' failed; cannot check that the ports of the coach are free.")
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


def host_ports(published: object) -> range:
    """"8800" or "9900-9902"; empty when docker takes any free port."""
    first, _, last = str(published or "0").partition("-")
    return range(int(first), int(last or first) + 1) if int(first) else range(0)


def port_of(service: str) -> str:
    return f"the port in {VARIABLES[service]}" if service in VARIABLES else f"a port of the service {service}"


def check_single_agent_port(services: dict) -> None:
    own = [p for p in services["coach-agent"].get("ports") or [] if p.get("target") == 8800]
    if not own:
        return  # nothing is published; the deploy decides whether it can go on without a port
    ports = {str(p.get("published") or "") for p in own}
    # A range or 0 leaves the choice to docker: neither this check nor the watchdog could know it.
    text = ports.pop() if len(ports) == 1 else ""
    if not (text.isascii() and text.isdigit() and text[0] != "0"):
        die("cannot tell the one host port of coach-agent; set COACH_AGENT_PORT to a single port number.")


def check_between_services(wanted: list[Published]) -> None:
    for a, b in combinations(wanted, 2):
        if (a.service != b.service and a.protocol == b.protocol and overlap(a.address, b.address)
                and range(max(a.ports.start, b.ports.start), min(a.ports.stop, b.ports.stop))):
            one = VARIABLES.get(a.service, f"a port of the service {a.service}")
            other = f" ({VARIABLES[b.service]})" if b.service in VARIABLES else ""
            die(f"{one} is also the port of the service {b.service}{other}."
                f"\n      {a.service} and {b.service} need different ports.")


def current_holders(project: str, wanted: list[Published]) -> list[Holder]:
    """Containers first, then listeners; a listener of a container appears as both."""
    needed = {(w.protocol, str(port)) for w in wanted for port in w.ports}
    holders = []
    filters = [f"publish={w.ports[0]}-{w.ports[-1]}/{w.protocol}" for w in wanted]
    found = run("docker", "ps", "--quiet", "--no-trunc",
                *(part for text in dict.fromkeys(filters) for part in ("--filter", text))).split()
    for container in json.loads(run("docker", "inspect", *found)) if found else []:
        labels = container["Config"].get("Labels") or {}
        ours = (labels.get("com.docker.compose.project"),
                labels.get("com.docker.compose.oneoff", "False")) == (project, "False")
        for inner, bindings in (container["NetworkSettings"].get("Ports") or {}).items():
            protocol = inner.rpartition("/")[2]
            holders += [Holder(protocol, address(b.get("HostIp")), int(b["HostPort"]),
                               labels.get("com.docker.compose.service") if ours else None,
                               container["Name"].strip("/"))
                        for b in bindings or [] if (protocol, b.get("HostPort")) in needed]
    for protocol in sorted({w.protocol for w in wanted}):
        for line in run("ss", LISTENERS[protocol]).splitlines():
            local, _, port = line.split()[3].rpartition(":")
            if (protocol, port) in needed:
                holders.append(Holder(protocol, address(local), int(port), None, None))
    return holders


def conflict(want: Published, port: int, holders: list[Holder]) -> str | None:
    """Why `want` cannot have this port, or None."""
    here = [h for h in holders if (h.protocol, h.port) == (want.protocol, port)]
    replaced = {h.address for h in here if h.container and h.service == want.service}
    for h in here:
        if not overlap(h.address, want.address):
            continue
        if h.container and h.service != want.service:
            return (f"{port_of(want.service)} is already published by the container {h.container}."
                    f"\n      The service {want.service} needs it. Choose another port, or stop that container.")
        if not h.container and h.address not in replaced:
            return (f"something other than the current {want.service} already listens on {port_of(want.service)}."
                    "\n      `sudo ss -ltnp` shows what it is. Choose another port, or stop that program.")
    return None


def main(project: str) -> None:
    services = json.load(sys.stdin)["services"]
    check_single_agent_port(services)
    wanted = [Published(name, p.get("protocol", "tcp"), address(p.get("host_ip")), ports)
              for name, service in services.items() for p in service.get("ports") or []
              if (ports := host_ports(p.get("published")))]
    if not wanted:
        return
    check_between_services(wanted)
    holders = current_holders(project, wanted)
    for want in wanted:
        conflicts = [conflict(want, port, holders) for port in want.ports]
        if all(conflicts):
            die(conflicts[0])


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: check_agent_port.py <compose project> < config.json")
    try:
        main(sys.argv[1])
    except (ValueError, LookupError, TypeError, AttributeError) as error:
        die(f"cannot check that the ports of the coach are free ({type(error).__name__}).")

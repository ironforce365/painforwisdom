"""Where the owner's navigation service is, and the token for it (spec 2027-01-01-activity-source 2.2).

Each variable comes from the process environment, else from the profile's env file, read on each use: a change needs
no restart. Only these two keys are taken from the file and nothing is put into the environment, so the console server
can import this without loading a secret. The token is in no ``repr``, message or log; neither is the URL.
"""
from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlsplit

from pipeline.runtime import STATE_ROOT

URL_KEY = "NAVIGATION_API_URL"
TOKEN_KEY = "NAVIGATION_API_TOKEN"


@dataclass(frozen=True)
class Config:
    url: str
    token: str = field(repr=False)


@dataclass(frozen=True)
class NotConfigured:
    reason: str  # names the variable, never its value


def _value(profile: str, key: str) -> str:
    value = os.environ.get(key, "").strip()
    if value:
        return value
    from dotenv import dotenv_values  # noqa: PLC0415 - as in ui/actions.py: only when the environment lacks it

    try:
        return (dotenv_values(STATE_ROOT / (".env.sandbox" if profile == "sandbox" else ".env")).get(key) or "").strip()
    except (OSError, ValueError):  # unreadable: nothing is configured there
        return ""


def _host(url: str) -> Optional[str]:
    try:
        return urlsplit(url).hostname or None
    except ValueError:
        return None


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def load(profile: str) -> Config | NotConfigured:
    url, token = _value(profile, URL_KEY), _value(profile, TOKEN_KEY)
    missing = [key for key, value in ((URL_KEY, url), (TOKEN_KEY, token)) if not value]
    if missing:
        return NotConfigured(f"{' and '.join(missing)} {'is' if len(missing) == 1 else 'are'} not set")
    host = _host(url)
    scheme = url.partition(":")[0].lower()
    if scheme not in ("http", "https") or host is None:
        return NotConfigured(f"{URL_KEY} is not an http or https address")
    if scheme == "http" and not _loopback(host):
        return NotConfigured(f"{URL_KEY} must use https: plain http is for this machine only")
    return Config(url=url, token=token)


def service_host(profile: str) -> Optional[str]:
    """The service's host, for the block on links to it: known as soon as the URL is, usable or not, token or not."""
    url = _value(profile, URL_KEY)
    return _host(url if "://" in url else f"//{url}") if url else None

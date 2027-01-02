"""Where the navigation service is (spec 2027-01-01-activity-source 2.2). Every address and token is invented."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from pipeline.activity import config
from pipeline.activity.config import Config, NotConfigured

URL = "https://navigation.invalid"
TOKEN = "invented-token-1234"


def _file(tmp_path: Path, name: str = ".env", url: str = URL, token: str = TOKEN) -> None:
    (tmp_path / name).write_text(f"NAVIGATION_API_URL={url}\nNAVIGATION_API_TOKEN={token}\nINVENTED_OTHER=1\n")


def test_from_the_environment(monkeypatch):
    monkeypatch.setenv("NAVIGATION_API_URL", URL)
    monkeypatch.setenv("NAVIGATION_API_TOKEN", TOKEN)
    assert config.load("prod") == Config(URL, TOKEN)


def test_each_variable_falls_back_to_the_file_alone(monkeypatch, tmp_path):
    _file(tmp_path, url="https://file.invalid")
    monkeypatch.setenv("NAVIGATION_API_URL", URL)
    assert config.load("prod") == Config(URL, TOKEN)
    assert "NAVIGATION_API_TOKEN" not in os.environ and "INVENTED_OTHER" not in os.environ


def test_the_profile_picks_the_file(tmp_path):
    _file(tmp_path, ".env.sandbox", url="https://sandbox.invalid")
    assert isinstance(config.load("prod"), NotConfigured)
    assert config.load("sandbox") == Config("https://sandbox.invalid", TOKEN)


def test_read_on_each_use(tmp_path):
    assert isinstance(config.load("prod"), NotConfigured)
    _file(tmp_path)
    assert isinstance(config.load("prod"), Config)
    _file(tmp_path, url="https://moved.invalid")
    assert config.load("prod").url == "https://moved.invalid"


def test_what_is_missing_is_named(monkeypatch):
    assert config.load("prod") == NotConfigured("NAVIGATION_API_URL and NAVIGATION_API_TOKEN are not set")
    monkeypatch.setenv("NAVIGATION_API_URL", URL)
    assert config.load("prod") == NotConfigured("NAVIGATION_API_TOKEN is not set")


def test_an_unreadable_file_is_not_configured(tmp_path):
    (tmp_path / ".env").write_bytes(b"NAVIGATION_API_URL=\xff\xfe\n")
    assert isinstance(config.load("prod"), NotConfigured)


@pytest.mark.parametrize("url", ["ftp://navigation.invalid", "navigation.invalid", "https://", "file:///etc/hosts",
                                 "https://[broken", "http://navigation.invalid", "http://10.0.0.7:8000",
                                 "http://localhost.navigation.invalid", "http://127.0.0.1.navigation.invalid"])
def test_refused_addresses(monkeypatch, url):
    monkeypatch.setenv("NAVIGATION_API_URL", url)
    monkeypatch.setenv("NAVIGATION_API_TOKEN", TOKEN)
    got = config.load("prod")
    assert isinstance(got, NotConfigured)
    assert url not in got.reason and TOKEN not in got.reason


@pytest.mark.parametrize("url", ["http://localhost:8000", "http://127.0.0.1:8000", "http://127.9.9.9", "http://[::1]:8000",
                                 "HTTPS://navigation.invalid/base"])
def test_accepted_addresses(monkeypatch, url):
    monkeypatch.setenv("NAVIGATION_API_URL", url)
    monkeypatch.setenv("NAVIGATION_API_TOKEN", TOKEN)
    assert config.load("prod") == Config(url, TOKEN)


def test_the_token_is_in_no_repr(monkeypatch, capsys, caplog):
    monkeypatch.setenv("NAVIGATION_API_URL", URL)
    monkeypatch.setenv("NAVIGATION_API_TOKEN", TOKEN)
    got = config.load("prod")
    assert TOKEN not in repr(got) + str(got) + f"{got}"
    monkeypatch.delenv("NAVIGATION_API_URL")
    assert TOKEN not in repr(config.load("prod"))
    out = capsys.readouterr()
    assert TOKEN not in out.out + out.err + caplog.text


@pytest.mark.parametrize(("url", "host"), [(URL, "navigation.invalid"), ("https://Navigation.invalid:8443/x", "navigation.invalid"),
                                           ("http://navigation.invalid", "navigation.invalid"),
                                           ("navigation.invalid/base", "navigation.invalid"), ("https://[broken", None)])
def test_the_host_is_known_without_a_token_or_a_usable_address(monkeypatch, url, host):
    monkeypatch.setenv("NAVIGATION_API_URL", url)
    assert config.service_host("prod") == host


def test_no_host_when_nothing_is_set():
    assert config.service_host("prod") is None


@pytest.mark.integration
def test_importing_it_loads_no_env_file(tmp_path):
    """The console server imports this package: no secret may come in with it."""
    code = "import sys, pipeline.activity.config, pipeline.activity.privacy; sys.exit('dotenv' in sys.modules)"
    root = Path(config.__file__).resolve().parents[2]
    assert subprocess.run([sys.executable, "-c", code], cwd=root, check=False).returncode == 0

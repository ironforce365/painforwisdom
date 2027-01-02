"""No test reads the developer's navigation service settings: neither the environment nor an env file."""
import pytest

from pipeline.activity import config


@pytest.fixture(autouse=True)
def _no_navigation_service(monkeypatch, tmp_path):
    for key in (config.URL_KEY, config.TOKEN_KEY):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(config, "STATE_ROOT", tmp_path)

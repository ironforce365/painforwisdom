"""A publish form's save carries the version of the package it was loaded from; an older one is refused (409).

No server: publish.save directly, and the route through FastAPI's in-process TestClient."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pipeline import publishing_config
from pipeline.publish import package
from pipeline.ui import publish
from pipeline.ui.app import create_app
from pipeline.ui.settings import Settings

FIX = Path(__file__).parent / "fixtures" / "ui"
RUN, TARGET = "fx-done", "wordpress"


@pytest.fixture
def root(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(publishing_config, "CONFIG_PATH", FIX / "publishing.json")
    monkeypatch.setenv("CHECKPOINT_DB_PATH", str(tmp_path / "ck.db"))
    shutil.copytree(FIX / "processed", tmp_path / "processed")
    return tmp_path / "processed"


@pytest.fixture
def settings(root) -> Settings:
    return Settings(processed_root=root, inbox=FIX / "inbox", runner="fake", books_root=FIX / "books")


@pytest.fixture
def client(settings) -> TestClient:
    return TestClient(create_app(settings), base_url="http://127.0.0.1")


def _rd(root: Path) -> Path:
    return root / RUN / "langgraph"


def _raw(root: Path) -> bytes:
    return package.package_path(_rd(root), TARGET).read_bytes()


def _loaded(settings: Settings) -> dict:
    """The package as a form loads it."""
    return publish.overview(settings, _rd(settings.processed_root))["targets"][TARGET]


def test_every_package_handed_out_has_a_version_that_is_never_stored(settings, root):
    pkg = _loaded(settings)
    assert pkg["version"] == publish.version(package.read(_rd(root), TARGET))
    saved = publish.save(settings, RUN, TARGET, {"title": "T2"}, pkg["version"])
    assert saved["version"] != pkg["version"] and saved["version"] == _loaded(settings)["version"]
    assert "version" not in json.loads(_raw(root))


def test_a_save_from_an_older_version_is_refused_and_changes_nothing(settings, root):
    stale = _loaded(settings)["version"]
    publish.save(settings, RUN, TARGET, {"title": "Saved in the other tab"}, stale)
    before = _raw(root)
    with pytest.raises(publish.PublishError) as refused:
        publish.save(settings, RUN, TARGET, {"title": "Stale tab", "excerpt": "stale"}, stale)
    assert refused.value.status == 409
    assert refused.value.body == {"detail": publish.CHANGED_ELSEWHERE, "conflict": "version"}
    assert _raw(root) == before  # byte for byte: not even updated_at moved
    assert not package.lock_path(_rd(root), TARGET).exists()


def test_two_quick_saves_from_the_same_stale_version_are_both_refused(settings, root):
    stale = _loaded(settings)["version"]
    publish.save(settings, RUN, TARGET, {"title": "Newer"}, stale)
    before = _raw(root)
    for title in ("First stale", "Second stale"):
        with pytest.raises(publish.PublishError) as refused:
            publish.save(settings, RUN, TARGET, {"title": title}, stale)
        assert refused.value.status == 409
    assert _raw(root) == before and package.read(_rd(root), TARGET)["fields"]["title"] == "Newer"


def test_two_writes_with_the_same_clock_still_change_the_version(settings, root, monkeypatch):
    """updated_at alone would miss this: two writes in the same clock tick, or a clock set back."""
    monkeypatch.setattr(package.time, "time", lambda: 1.0)
    first = publish.save(settings, RUN, TARGET, {"title": "A"}, _loaded(settings)["version"])
    second = publish.save(settings, RUN, TARGET, {"title": "B"}, first["version"])
    assert first["updated_at"] == second["updated_at"] and first["version"] != second["version"]
    with pytest.raises(publish.PublishError) as refused:
        publish.save(settings, RUN, TARGET, {"title": "C"}, first["version"])
    assert refused.value.status == 409


def test_a_write_by_hand_or_by_a_node_changes_the_version(settings, root):
    """A change that did not go through package.write (no new updated_at) is still a change."""
    loaded = _loaded(settings)["version"]
    path = package.package_path(_rd(root), TARGET)
    path.write_text(json.dumps({**json.loads(path.read_text()), "status": "failed", "error": "boom"}))
    with pytest.raises(publish.PublishError) as refused:
        publish.save(settings, RUN, TARGET, {"title": "T"}, loaded)
    assert refused.value.status == 409


def test_a_save_from_the_current_version_after_a_prepare_succeeds(settings, root):
    prepared = publish.prepare(settings, "fx-unpackaged", "blog")
    assert prepared["version"] == publish.overview(settings, root / "fx-unpackaged" / "langgraph")["targets"]["blog"]["version"]
    saved = publish.save(settings, "fx-unpackaged", "blog", {"title": "Better"}, prepared["version"])
    assert saved["fields"]["title"] == "Better"


def test_the_route_answers_409_with_the_reason_and_writes_nothing(client, root):
    stale = client.get(f"/api/runs/{RUN}/publish").json()["targets"][TARGET]["version"]
    assert client.put(f"/api/runs/{RUN}/publish/{TARGET}", json={"fields": {"title": "Tab A"}, "version": stale}).status_code == 200
    before = _raw(root)
    r = client.put(f"/api/runs/{RUN}/publish/{TARGET}", json={"fields": {"title": "Tab B"}, "version": stale})
    assert r.status_code == 409 and r.json() == {"detail": publish.CHANGED_ELSEWHERE, "conflict": "version"}
    assert _raw(root) == before


def test_a_save_without_a_version_is_refused(client, root):
    before = _raw(root)
    for body in ({"fields": {"title": "T"}}, {"fields": {"title": "T"}, "version": ""}, {"fields": {"title": "T"}, "version": None}):
        r = client.put(f"/api/runs/{RUN}/publish/{TARGET}", json=body)
        assert r.status_code == 400 and r.json()["detail"].startswith("version: required")
    assert _raw(root) == before


def test_a_refused_save_does_not_take_the_lock_from_a_publisher(settings, root):
    """The version is compared under the lock; a held lock still answers `publishing`, whatever the version."""
    loaded = _loaded(settings)["version"]
    package.lock_path(_rd(root), TARGET).write_text(str(os.getpid()))
    with pytest.raises(publish.PublishError) as refused:
        publish.save(settings, RUN, TARGET, {"title": "T"}, loaded)
    assert refused.value.status == 409 and refused.value.body == {"detail": "publishing"}
    assert package.lock_path(_rd(root), TARGET).exists()


# --- Publish (POST confirm) writes the form's fields too: the same check -----------------------------------


@pytest.fixture
def spawned(monkeypatch) -> list:
    calls: list = []
    monkeypatch.setattr(publish.launcher, "spawn", lambda argv, log: calls.append(argv) or os.getpid())
    return calls


def test_a_publish_from_an_older_version_is_refused_and_nothing_is_written_or_published(settings, root, spawned):
    loaded = _loaded(settings)
    stale_fields = {**loaded["fields"], "title": "Stale tab"}
    publish.save(settings, RUN, TARGET, {"title": "Saved in the other tab"}, loaded["version"])
    before = _raw(root)
    with pytest.raises(publish.PublishError) as refused:
        publish.confirm(settings, RUN, TARGET, stale_fields, loaded["version"])
    assert refused.value.status == 409
    assert refused.value.body == {"detail": publish.CHANGED_ELSEWHERE, "conflict": "version"}
    assert _raw(root) == before  # neither the stale fields nor `publishing` were written
    assert spawned == []  # no publisher started
    assert not package.lock_path(_rd(root), TARGET).exists()
    assert not package.package_path(_rd(root), TARGET).with_name("publish.log").exists()


def test_a_publish_from_the_current_version_publishes(settings, root, spawned):
    loaded = _loaded(settings)
    got = publish.confirm(settings, RUN, TARGET, {**loaded["fields"], "title": "Current"}, loaded["version"])
    assert got["status"] == "publishing" and got["version"] == _loaded(settings)["version"]
    assert package.read(_rd(root), TARGET)["fields"]["title"] == "Current" and len(spawned) == 1


def test_the_publish_route_answers_409_for_an_older_version_and_400_without_one(client, root, spawned):
    pkg = client.get(f"/api/runs/{RUN}/publish").json()["targets"][TARGET]
    assert client.put(f"/api/runs/{RUN}/publish/{TARGET}",
                      json={"fields": {"title": "Tab A"}, "version": pkg["version"]}).status_code == 200
    before = _raw(root)
    r = client.post(f"/api/runs/{RUN}/publish/{TARGET}", json={"fields": pkg["fields"], "version": pkg["version"]})
    assert r.status_code == 409 and r.json() == {"detail": publish.CHANGED_ELSEWHERE, "conflict": "version"}
    for body in ({"fields": pkg["fields"]}, {"fields": pkg["fields"], "version": ""}, {"fields": pkg["fields"], "version": None}):
        r = client.post(f"/api/runs/{RUN}/publish/{TARGET}", json=body)
        assert r.status_code == 400 and r.json()["detail"].startswith("version: required")
    assert _raw(root) == before and spawned == []

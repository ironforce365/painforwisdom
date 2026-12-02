"""Engine choice through POST /api/runs and a real fake-runner child (bl-04b935fd)."""
from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pipeline.ui import launcher
from pipeline.ui.app import create_app
from pipeline.ui.settings import Settings

pytestmark = pytest.mark.integration

FIX = Path(__file__).parent / "fixtures" / "ui"
INPUT = "transcript_2026-10-30.txt"


@pytest.fixture
def processed(tmp_path) -> Path:
    shutil.copytree(FIX / "processed", tmp_path / "processed")
    return tmp_path / "processed"


@pytest.fixture
def spawned(monkeypatch) -> list:
    calls: list = []

    def fake_spawn(argv, log_path):
        calls.append(argv)
        return os.getpid()

    monkeypatch.setattr(launcher, "spawn", fake_spawn)
    return calls


def _client(processed: Path, runner: str = "real") -> TestClient:
    return TestClient(create_app(Settings(processed_root=processed, inbox=FIX / "inbox", runner=runner)),
                      base_url="http://127.0.0.1")


def _record(processed: Path, run_id: str) -> dict:
    return json.loads((processed / run_id / "langgraph" / "run.json").read_text())


def test_DT_S10_a_v2_launch_spawns_the_v2_runner_and_is_marked(processed, spawned):
    """[DT-S10]"""
    client = _client(processed)
    r = client.post("/api/runs", json={"input": INPUT, "engine": "sessions"})
    assert r.status_code == 201
    assert spawned[0][1:3] == ["-m", "pipeline.v2.run"]
    run_id = r.json()["run_id"]
    assert _record(processed, run_id)["engine"] == "sessions"
    assert client.get(f"/api/runs/{run_id}").json()["engine"] == "sessions"


def test_DT_S10_without_an_engine_the_launch_is_v1_as_before(processed, spawned):
    """[DT-S10]"""
    for body in ({"input": INPUT}, {"input": INPUT, "engine": "langgraph"}):
        r = _client(processed).post("/api/runs", json=body)
        assert r.status_code == 201
        assert spawned[-1][1:3] == ["-m", "pipeline.run"]
        assert "engine" not in _record(processed, r.json()["run_id"])
        launcher.runs.update_record(processed / r.json()["run_id"] / "langgraph", status="done")


def test_DT_S10_an_unknown_engine_is_422(processed, spawned):
    """[DT-S10]"""
    r = _client(processed).post("/api/runs", json={"input": INPUT, "engine": "v2"})
    assert r.status_code == 422
    assert spawned == []


def test_DT_S10_a_v2_run_cannot_be_retried_or_restarted_and_says_why(processed, spawned):
    """[DT-S10] Restart would relaunch through v1."""
    client = _client(processed)
    run_id = client.post("/api/runs", json={"input": INPUT, "engine": "sessions"}).json()["run_id"]
    launcher.runs.update_record(processed / run_id / "langgraph", status="stopped")
    run = client.get(f"/api/runs/{run_id}").json()
    assert "retry" not in run["actions"] and "restart" not in run["actions"]
    assert "not supported for v2 yet" in run["action_blockers"]["restart"]
    r = client.post(f"/api/runs/{run_id}/restart", json={})
    assert r.status_code == 404 and "not supported for v2 yet" in r.json()["detail"]
    assert len(spawned) == 1


def test_DT_S10_the_fake_runner_child_records_a_v2_run(processed):
    """[DT-S10] The real spawn, so browser tests can cover a v2 launch without LLM calls."""
    client = _client(processed, runner="fake")
    r = client.post("/api/runs", json={"input": INPUT, "engine": "sessions", "fake": {"step_ms": 0}})
    assert r.status_code == 201
    run_id = r.json()["run_id"]
    deadline = time.time() + 30
    while client.get(f"/api/runs/{run_id}").json()["status"] != "done":
        assert time.time() < deadline
        time.sleep(0.1)
    assert _record(processed, run_id)["engine"] == "sessions"
    assert next(x for x in client.get("/api/runs").json()["runs"] if x["run_id"] == run_id)["engine"] == "sessions"

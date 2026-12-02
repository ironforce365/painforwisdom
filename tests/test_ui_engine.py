"""Choose the engine at launch: v1 (LangGraph) or v2 (sessions) (spec 2026-11-09-session-pipeline-v2 section 6, bl-04b935fd)."""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from pipeline.ui import actions, fake_runner, launcher, runs
from pipeline.ui.routes_launch import LaunchBody
from pipeline.ui.settings import Settings

FIX = Path(__file__).parent / "fixtures" / "ui"


def _settings(runner="real", profile="sandbox") -> Settings:
    return Settings(processed_root=Path("/p"), inbox=Path("/in"), runner=runner, profile=profile)


def _argv(engine, kind="transcript", auto=False, dry=False, runner="real"):
    path = Path("/in/v.mp4" if kind == "video" else "/in/t.txt")
    return launcher.build_argv(_settings(runner), "r1", path, kind, auto, None, "en", dry, engine)


@pytest.mark.parametrize("kind,flag,path", [("video", "--video", "/in/v.mp4"), ("transcript", "--from-transcript", "/in/t.txt")])
@pytest.mark.parametrize("engine,module", [("langgraph", "pipeline.run"), ("sessions", "pipeline.v2.run")])
def test_DT_S10_the_engine_picks_the_module_and_nothing_else(kind, flag, path, engine, module):
    """[DT-S10]"""
    assert _argv(engine, kind) == [sys.executable, "-m", module, "--profile", "sandbox", "--run-id", "r1",
                                   "--processed-root", "/p", "--language", "en", flag, path]
    assert _argv(engine, kind, auto=True, dry=True)[-2:] == ["--dry-run", "--auto-approve"]


def test_DT_S10_v1_is_the_default_engine():
    """[DT-S10]"""
    s = _settings()
    assert launcher.build_argv(s, "r1", Path("/in/t.txt"), "transcript", False, None, "en") == _argv("langgraph")
    assert LaunchBody(input="t.txt").engine == "langgraph"


@pytest.mark.parametrize("bad", ["v2", "v1", "", "Sessions", "pipeline.v2.run"])
def test_DT_S10_any_other_engine_is_refused(bad):
    """[DT-S10]"""
    with pytest.raises(ValidationError):
        LaunchBody(input="t.txt", engine=bad)


def test_DT_S10_the_fake_runner_is_told_the_engine_only_for_v2():
    """[DT-S10] v1 writes no engine into run.json, so the fake does not either."""
    assert _argv("sessions", runner="fake")[-2:] == ["--engine", "sessions"]
    assert "--engine" not in _argv("langgraph", runner="fake")


def test_DT_S10_the_fake_runner_writes_the_engine(tmp_path):
    """[DT-S10]"""
    src = tmp_path / "t.txt"
    src.write_text("words")
    for run_id, extra in (("v1", []), ("v2", ["--engine", "sessions"])):
        assert fake_runner.main(["--run-id", run_id, "--processed-root", str(tmp_path), "--input", str(src),
                                 "--step-ms", "0", *extra]) == 0
    assert "engine" not in json.loads((tmp_path / "v1" / "langgraph" / "run.json").read_text())
    assert json.loads((tmp_path / "v2" / "langgraph" / "run.json").read_text())["engine"] == "sessions"


def test_DT_S10_a_run_says_which_engine_it_used(tmp_path):
    """[DT-S10] Runs without an engine field are v1: null, and the console shows no badge."""
    root = tmp_path / "processed"
    shutil.copytree(FIX / "processed", root)
    runs.update_record(root / "fx-done" / "langgraph", engine="sessions")
    assert runs.load_run(root, "fx-done", [])["engine"] == "sessions"
    assert runs.load_run(root, "fx-stopped", [])["engine"] is None
    listed = {r["run_id"]: r["engine"] for r in runs.list_runs(root)}
    assert listed["fx-done"] == "sessions" and listed["fx-stopped"] is None


def test_DT_S10_retry_and_restart_say_v2_does_not_support_them_yet():
    """[DT-S10]"""
    assert "not supported" in actions.V2_RELAUNCH and "v2" in actions.V2_RELAUNCH

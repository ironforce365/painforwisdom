"""Prepare of an activity run's Short (spec 2027-01-01-activity-source 5.3): short.mp4 or a reason, never the raw video."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from activity_run import clip, inputs_json, write_run
from pipeline import publishing_config
from pipeline.activity import decisions, short
from pipeline.publish import video_meta
from pipeline.ui.app import create_app
from pipeline.ui.settings import Settings

FIX = Path(__file__).parent / "fixtures" / "ui"
URL = "/api/runs/act/publish"


@pytest.fixture
def rd(tmp_path, monkeypatch) -> Path:
    """A run on the owner's video with an activity beside it, its metadata written."""
    monkeypatch.setattr(publishing_config, "CONFIG_PATH", FIX / "publishing.json")
    monkeypatch.setenv("CHECKPOINT_DB_PATH", str(tmp_path / "ck.db"))
    monkeypatch.setattr(video_meta, "recorded", lambda _: {"recording_date": "2026-02-03", "location": "-1.03, -4.09"})
    run_dir = tmp_path / "processed" / "act" / "langgraph"
    write_run(run_dir, inputs_json([clip(1)]))
    raw = run_dir / "PXL_20260203_100000.mp4"
    raw.write_bytes(b"raw")
    recorded = json.loads((run_dir / "run.json").read_text())
    (run_dir / "run.json").write_text(json.dumps({**recorded, "profile": "sandbox", "input": {"kind": "video", "path": str(raw)}}))
    (run_dir / "youtube-upload").mkdir()
    (run_dir / "youtube-upload" / "metadata.json").write_text(json.dumps({"title": "keep walking", "description": "d", "tags": []}))
    return run_dir


@pytest.fixture
def client(rd, tmp_path) -> TestClient:
    return TestClient(create_app(Settings(processed_root=rd.parents[1], inbox=tmp_path, runner="fake", books_root=tmp_path)),
                      base_url="http://127.0.0.1")


def _offer(client: TestClient) -> dict[str, Any]:
    return client.get(URL).json()["prepare"]["youtube"]


def test_it_refuses_without_a_short_though_the_raw_video_is_there(client, rd):
    assert _offer(client)["can"] is False and _offer(client)["reason"] == "this run made no Short"
    decisions.record_skip(rd, "youtube_metadata", decisions.CONTENT["youtube_metadata"], "no clear thought", inputs_json([clip(1)]))
    answer = client.post(f"{URL}/youtube/prepare")
    assert answer.status_code == 422 and answer.json()["detail"] == "this run made no Short: no clear thought"
    assert not (rd / "youtube-upload" / "package.json").exists()


def test_it_packages_the_short_without_day_or_place(client, rd):
    short.file_for(rd).write_bytes(b"short")
    assert _offer(client)["can"] is True
    pkg = client.post(f"{URL}/youtube/prepare").json()
    assert pkg["assets"] == [{"role": "video", "path": str(short.file_for(rd))}] and pkg["mode"] == "manual"
    assert pkg["fields"]["recording_date"] == pkg["fields"]["location"] == "" and pkg["fields"]["title"] == "keep walking"


def test_a_run_without_an_activity_still_takes_its_video(client, rd):
    (rd / "activity" / "selection.json").unlink(missing_ok=True)
    (rd / "activity" / "inputs.json").unlink()
    recorded = json.loads((rd / "run.json").read_text())
    (rd / "run.json").write_text(json.dumps({**recorded, "activity": None}))
    pkg = client.post(f"{URL}/youtube/prepare").json()
    assert Path(pkg["assets"][0]["path"]).name == "PXL_20260203_100000.mp4"
    assert pkg["fields"]["location"] == "-1.03, -4.09" and pkg["fields"]["recording_date"] == "2026-02-03"

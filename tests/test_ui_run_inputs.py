"""Where a run got its inputs, and the privacy check in the console and the publisher
(spec 2027-01-01-activity-source section 7). The runs in tests/fixtures/runs/*_activity* are invented."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from pipeline import publish as publisher
from pipeline import publishing_config
from pipeline.activity import privacy
from pipeline.publish import package
from pipeline.ui import launcher, publish, run_inputs, runs
from pipeline.ui.app import create_app
from pipeline.ui.settings import Settings

FIX = Path(__file__).parent / "fixtures"
ALONE, BESIDE = "2026-02-04_090000_activity", "2026-02-04_100000_activity_video"
PAGE = "https://example.invalid/a/invented-1"
PHOTO = "The picture comes from a photo: check what the photo shows."
TITLE = "body: contains the activity's title, “Ridge of Ash Loop”."
BRANNOC = "body: contains a private name, “Brannoc”."


@pytest.fixture
def processed(tmp_path, monkeypatch) -> Path:
    for run in (ALONE, BESIDE):
        shutil.copytree(FIX / "runs" / run, tmp_path / "processed" / run)
    monkeypatch.setattr(launcher, "spawn", lambda argv, log: os.getpid())
    monkeypatch.setattr(publishing_config, "CONFIG_PATH", FIX / "ui" / "publishing.json")
    return tmp_path / "processed"


@pytest.fixture
def rd(processed) -> Path:
    return processed / ALONE / "langgraph"


@pytest.fixture
def settings(processed) -> Settings:
    return Settings(processed_root=processed, inbox=FIX / "ui" / "inbox")


@pytest.fixture
def client(settings) -> TestClient:
    return TestClient(create_app(settings), base_url="http://127.0.0.1")


def _record(rd: Path, **changes: Any) -> None:
    path = rd / "run.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **changes}))


# --- the inputs of a run -----------------------------------------------------------------------------------------


def test_every_input_and_what_each_content_type_made_of_it(rd):  # [DT-D12]
    got = run_inputs.view(rd)
    assert [i["id"] for i in got["inputs"]] == ["C1", "C2", "K1", "N1", "S1", "S2", "G1", "P1"]
    assert next(i for i in got["inputs"] if i["id"] == "C2")["missing"] == "download failed: 404"
    writer = next(d for d in got["decisions"] if d["stage"] == "writer")
    assert writer["content"] == "blog post" and writer["complete"] is True
    assert {i["id"]: i["used"] for i in writer["inputs"]} == {"C1": True, "C2": False, "K1": False, "N1": True, "S1": False,
                                                             "S2": True, "G1": False, "P1": False}
    vault = next(d for d in got["decisions"] if d["stage"] == "kb_curator")
    assert vault["complete"] is False
    assert {"id": "G1", "used": False, "reason": "the stage did not say"} in vault["inputs"]
    assert got["problem"] is None


def test_skipped_outputs_come_first_with_their_reason(rd):  # [DT-D13]
    got = run_inputs.view(rd)["decisions"]
    assert [(d["content"], d["decision"]) for d in got] == [
        ("Notion research pages", "skip"), ("YouTube Short", "skip"), ("coaching thought", "use"), ("vault entry", "use"),
        ("blog post", "use"), ("post picture", "use")]
    assert got[1]["reason"] == "no clip holds one clear thought in one piece"
    assert got[1]["rejected"][0] == {"id": "M1", "reason": "the thought starts before the clip does"}


def test_the_source_of_each_kind_of_run(processed, tmp_path):  # [DT-D14]
    alone = run_inputs.view(processed / ALONE / "langgraph")["source"]
    assert (alone["kind"], alone["name"]) == ("activity", "selection.json")
    assert alone["activity"]["title"] == "Ridge of Ash Loop" and [w["id"] for w in alone["activity"]["windows"]] == ["w1", "w2"]
    beside = run_inputs.view(processed / BESIDE / "langgraph")["source"]
    assert (beside["kind"], beside["name"]) == ("video", "invented_morning.mp4")
    assert beside["activity"]["whole"] is True and beside["video"]["timing"] == "none" and beside["video"]["reason"]
    for kind, name in (("video", "v.mp4"), ("transcript", "t.txt")):
        rd = tmp_path / kind / "langgraph"
        rd.mkdir(parents=True)
        (rd / "run.json").write_text(json.dumps({"status": "done", "input": {"kind": kind, "path": f"/in/{name}"}}))
        assert run_inputs.view(rd) == {"source": {"kind": kind, "name": name, "activity": None, "video": None},
                                       "inputs": [], "media": [], "decisions": [], "problem": None}


def test_no_page_address_and_no_private_list_leaves_the_server(rd):
    text = json.dumps(run_inputs.view(rd))
    assert "example.invalid" not in text and "private_terms" not in text and "Mount Lantern\"" not in text


def test_an_activity_run_without_its_files_says_so(rd):  # [DT-D12]
    (rd / "activity" / "inputs.json").write_text("{broken")
    got = run_inputs.view(rd)
    assert got["problem"] == run_inputs.UNREADABLE and got["inputs"] == []
    (rd / "activity" / "inputs.json").unlink()
    shutil.rmtree(rd / "decisions")
    got = run_inputs.view(rd)
    assert got["problem"] == run_inputs.NOT_COLLECTED and got["decisions"] == []
    assert [w["label"] for w in got["source"]["activity"]["windows"]] == ["Mount Lantern climb", "Lap 2"]


def test_the_chosen_parts_before_the_inputs_are_collected(rd):
    (rd / "activity" / "inputs.json").unlink()
    chosen = json.loads((rd / "run.json").read_text())["activity"]
    _record(rd, activity={**chosen, "segments": [], "window": {"start_s": 5.0, "end_s": 65.0}})
    assert run_inputs.view(rd)["source"]["activity"]["windows"] == [
        {"id": "custom", "kind": "custom", "label": "Custom window", "start_s": 5.0, "end_s": 65.0}]
    _record(rd, activity={**chosen, "segments": [], "whole": True})
    assert [w["id"] for w in run_inputs.view(rd)["source"]["activity"]["windows"]] == ["whole"]
    (rd / "run.json").write_text("{broken")  # the selection is still there to say what was chosen
    assert run_inputs.view(rd)["source"]["activity"]["title"] == "Ridge of Ash Loop"


@pytest.mark.parametrize("text", ["{broken", "[]", '{"content": "blog post"}', '{"content": "x", "decision": "use", "reason": "", '
                                  '"complete": true, "source": null, "inputs": [7], "rejected": []}'])
def test_a_broken_decision_record_is_shown_as_broken(rd, text):
    (rd / "decisions" / "writer.json").write_text(text)
    writer = next(d for d in run_inputs.view(rd)["decisions"] if d["stage"] == "writer")
    assert writer["decision"] is None and writer["reason"] == "its record cannot be read" and writer["content"] == "blog post"


@pytest.mark.integration
def test_the_inputs_route(client):  # [DT-D12] [DT-D13] [DT-D14]
    got = client.get(f"/api/runs/{ALONE}/inputs").json()
    assert set(got) == {"source", "inputs", "media", "decisions", "problem"}
    assert got["source"]["kind"] == "activity" and got["decisions"][0]["decision"] == "skip" and len(got["media"]) == 3
    assert client.get("/api/runs/nothing/inputs").status_code == 404


def test_the_activity_reaches_the_run_but_not_its_row(processed):
    assert runs.load_run(processed, ALONE, [])["activity"]["activity_id"] == "invented-1"
    assert all("activity" not in row for row in runs.list_runs(processed))
    _record(processed / BESIDE / "langgraph", activity=None)
    assert runs.load_run(processed, BESIDE, [])["activity"] is None


# --- publishing what an activity run made ------------------------------------------------------------------------


@pytest.fixture
def post(settings) -> dict:
    return publish.prepare(settings, ALONE, "blog")


def _confirm(settings: Settings, post: dict, acknowledged: Any = (), **fields: Any) -> dict:
    return publish.confirm(settings, ALONE, "blog", {**post["fields"], "date": "2026-02-04", **fields}, post["version"], True, acknowledged)


def _refused(settings: Settings, post: dict, acknowledged: Any = (), **fields: Any) -> tuple[int, dict]:
    with pytest.raises(publish.PublishError) as e:
        _confirm(settings, post, acknowledged, **fields)
    return e.value.status, e.value.body


def test_the_overview_has_the_warnings_of_each_package(settings, rd, post):  # [DT-P15]
    publish.save(settings, ALONE, "blog", {**post["fields"], "body": "Brannoc waited."}, post["version"])
    publish.prepare(settings, ALONE, "wordpress")
    got = publish.overview(settings, rd)
    assert got["warnings"] == []
    assert got["target_warnings"] == {"blog": [BRANNOC, PHOTO], "wordpress": [PHOTO]}


def test_the_runs_own_warnings_come_with_the_privacy_ones(settings, rd, post):
    _record(rd, verdict="PARTIAL")
    got = publish.overview(settings, rd)
    assert got["warnings"] == ["The validator verdict is PARTIAL, not PASS."]
    assert got["target_warnings"]["blog"] == [*got["warnings"], PHOTO]


def test_a_name_added_after_the_form_loaded_asks_again(settings, post):  # [DT-P15]
    """The fields being published are checked, not the stored ones, and the boolean alone acknowledges nothing."""
    unread = {"detail": "unacknowledged warnings", "warnings": [BRANNOC, PHOTO]}
    assert _refused(settings, post, [PHOTO], body="Brannoc waited.") == (409, unread)
    assert _refused(settings, post, [], body="Brannoc waited.") == (409, unread)
    assert _refused(settings, post, [PHOTO, TITLE], body="Brannoc waited.") == (409, unread)
    assert _confirm(settings, post, [BRANNOC, PHOTO], body="Brannoc waited.")["status"] == "publishing"


def test_the_list_without_the_box_acknowledges_nothing(settings, post):
    with pytest.raises(publish.PublishError) as e:
        publish.confirm(settings, ALONE, "blog", post["fields"], post["version"], False, [PHOTO])
    assert e.value.status == 409


@pytest.mark.parametrize("profile_host", [False, True])
def test_a_link_is_refused_whatever_was_acknowledged(settings, rd, post, monkeypatch, profile_host):  # [DT-P16]
    monkeypatch.setenv("NAVIGATION_API_URL", "https://navigation.invalid" if profile_host else "")
    link, what = ("https://navigation.invalid/x", "the activity service") if profile_host else (PAGE, "the activity's page")
    detail = [f"body: has a link to {what}: remove it"]
    assert _refused(settings, post, [PHOTO, *detail], body=f"See {link}") == (400, {"detail": detail})
    assert package.read(rd, "blog")["status"] == "pending"


@pytest.mark.parametrize(("change", "why"), [
    ({"fields": {"body": f"See {PAGE}"}}, "body: has a link to the activity's page: remove it"),
    ({"assets": [{"role": "featured_image", "path": "/etc/hostname"}]}, "featured_image: is not one of this run's own files"),
])
def test_the_command_line_cannot_pass_a_block(rd, post, monkeypatch, change, why):  # [DT-P16]
    monkeypatch.setitem(publisher.TARGETS, "blog", lambda *_: pytest.fail("published"))
    stored = package.read(rd, "blog")
    package.write(rd, {**stored, **change, "fields": {**stored["fields"], **change.get("fields", {})}})
    got = publisher.run_target(rd, "blog")
    assert got["status"] == "failed" and why in got["error"] and not package.lock_path(rd, "blog").exists()


def test_the_command_line_publishes_the_rest(rd, post, monkeypatch):
    monkeypatch.setitem(publisher.TARGETS, "blog", lambda *_: {"url": "https://example.invalid/blog"})
    assert publisher.run_target(rd, "blog")["status"] == "published"


def test_a_package_without_an_activity_is_published_as_before(rd, post, monkeypatch, settings):
    shutil.rmtree(rd / "activity")
    _record(rd, activity=None)
    assert set(publish.overview(settings, rd)) == {"targets", "prepare", "warnings"}
    monkeypatch.setitem(publisher.TARGETS, "blog", lambda *_: {"url": "https://example.invalid/blog"})
    stored = {k: v for k, v in package.read(rd, "blog").items() if k != "assets"}  # an old package may lack it
    package.write(rd, {**stored, "fields": {**stored["fields"], "body": f"See {PAGE}"}})
    assert publisher.run_target(rd, "blog")["status"] == "published"


@pytest.mark.integration
def test_confirming_through_the_route(client):  # [DT-P15] [DT-P16]
    url = f"/api/runs/{ALONE}/publish"
    pkg = client.post(f"{url}/blog/prepare").json()
    shown = client.get(url).json()["target_warnings"]["blog"]
    assert shown == [PHOTO]
    body = {"version": pkg["version"], "acknowledge_warnings": True, "acknowledged": shown}

    def send(text: str, **more: Any):
        return client.post(f"{url}/blog", json={**body, **more, "fields": {**pkg["fields"], "date": "2026-02-04", "body": text}})

    assert send(f"See {PAGE}").status_code == 400
    refused = send("On the Ridge of Ash Loop.")
    assert refused.status_code == 409 and refused.json() == {"detail": "unacknowledged warnings", "warnings": [TITLE, PHOTO]}
    assert send("On the Ridge of Ash Loop.", acknowledged=[TITLE]).status_code == 409
    answer = send("On the Ridge of Ash Loop.", acknowledged=refused.json()["warnings"])
    assert answer.status_code == 202 and answer.json()["status"] == "publishing"


@pytest.mark.integration
def test_names_that_could_not_be_listed_show_a_warning(client, rd):  # [DT-P15]
    url = f"/api/runs/{ALONE}/publish"
    client.post(f"{url}/blog/prepare")
    record = json.loads((rd / "decisions" / "extract.json").read_text())
    (rd / "decisions" / "extract.json").write_text(json.dumps({**record, "private_terms": None}))
    assert privacy.NO_TERMS in client.get(url).json()["target_warnings"]["blog"]
    (rd / "decisions" / "extract.json").unlink()
    assert privacy.NO_TERMS in client.get(url).json()["target_warnings"]["blog"]

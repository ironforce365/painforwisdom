"""The blog post's picture: the candidate frames route, and an edit carried by the publish form's save
(spec 2026-12-20-post-picture-editor section 4).

No server and no ffmpeg: `ensure_candidates` is replaced by a stand-in that keeps its contract, and every frame is
synthetic."""
from __future__ import annotations

import json
import shutil
import threading
import time
from pathlib import Path

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from pipeline import framing, image_extractor, publishing_config
from pipeline.publish import blog, package
from pipeline.ui import actions, fake_runner, picture, publish, runs
from pipeline.ui.app import create_app
from pipeline.ui.settings import Settings

FIX = Path(__file__).parent / "fixtures" / "ui"
RUN = "fx-unpackaged"  # a finished run with a post, a video and a featured.png, and no frames
FRAMES = f"/api/runs/{RUN}/publish/blog/frames"
BLOG = f"/api/runs/{RUN}/publish/blog"
W, H = 540, 960
RECT = {"x": 20, "y": 100, "w": 480, "h": 252}


def write_frames(rd: Path, source: str = "pipeline") -> dict:
    """Two frames, the top half of each one colour and the bottom half another, so a crop shows where it was cut."""
    folder = picture.frames_dir(rd)
    folder.mkdir(parents=True, exist_ok=True)
    frames = []
    for i in range(2):
        image = np.zeros((H, W, 3), np.uint8)
        image[: H // 2], image[H // 2:] = (200, 40 * i, 0), (0, 40 * i, 200)
        assert cv2.imwrite(str(folder / f"frame_{i:02d}.jpg"), image)
        frames.append({"file": f"frame_{i:02d}.jpg", "timestamp_s": 10.0 + i, "score": 1.0 + i, "focus": 1.0 + i,
                       "brightness_term": 1.0, "width": W, "height": H, "face": None,
                       "auto_rect": framing.auto_rect(W, H, None)})
    data = {"schema": 1, "source": source, "detector": "haar-opencv", "chosen": "frame_01.jpg", "frames": frames}
    (folder / "frames.json").write_text(json.dumps(data))
    return data


class Extractor:
    """Keeps the contract of image_extractor.ensure_candidates, without ffmpeg."""

    def __init__(self) -> None:
        self.calls: list = []
        self.gate = threading.Event()
        self.gate.set()
        self.error: object = None

    def __call__(self, run_dir: Path, video):
        self.calls.append(video)
        if video is None:
            return "this run has no video"
        if not video.is_file():
            return f"the run's video {video.name} no longer exists"
        assert self.gate.wait(10)
        if isinstance(self.error, Exception):
            raise self.error
        return self.error or write_frames(run_dir, "reextracted")


@pytest.fixture
def root(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(publishing_config, "CONFIG_PATH", FIX / "publishing.json")
    monkeypatch.setenv("CHECKPOINT_DB_PATH", str(tmp_path / "ck.db"))
    shutil.copytree(FIX / "processed", tmp_path / "processed")
    return tmp_path / "processed"


@pytest.fixture
def rd(root) -> Path:
    return root / RUN / "langgraph"


@pytest.fixture
def settings(root) -> Settings:
    return Settings(processed_root=root, inbox=FIX / "inbox", runner="fake", books_root=FIX / "books")


@pytest.fixture
def extractor(monkeypatch) -> Extractor:
    stub = Extractor()
    monkeypatch.setattr(image_extractor, "ensure_candidates", stub, raising=False)
    return stub


@pytest.fixture
def client(settings, extractor) -> TestClient:
    return TestClient(create_app(settings), base_url="http://127.0.0.1")


@pytest.fixture
def pkg(client, rd) -> dict:
    """The blog package as a form loads it, on a run that has frames."""
    write_frames(rd)
    return client.post(f"{BLOG}/prepare").json()


def _put(client: TestClient, version: str, image=None, **fields):
    return client.put(BLOG, json={"fields": fields, "version": version, "image": image})


def _edit(client: TestClient, version: str, frame: str = "frame_00.jpg", rect: dict = RECT, **fields):
    return _put(client, version, {"frame": frame, "rect": rect}, **fields)


def _edited(rd: Path) -> Path:
    return rd / "wordpress-draft" / "featured-edited.jpg"


def _bytes(rd: Path) -> tuple:
    """Everything a refused save must leave alone."""
    return (package.package_path(rd, "blog").read_bytes(), _edited(rd).read_bytes() if _edited(rd).exists() else None,
            sorted(p.name for p in (rd / "wordpress-draft").iterdir()), package.lock_path(rd, "blog").exists())


def _picture(p: dict) -> dict:
    (asset,) = [a for a in p["assets"] if a["role"] == "featured_image"]
    return asset


def _set_run(rd: Path, **changes) -> None:
    path = rd / "run.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **changes}))


def _settled(client: TestClient) -> dict:
    deadline = time.time() + 10
    while time.time() < deadline:
        got = client.get(FRAMES).json()
        if got["state"] != "extracting":
            return got
        time.sleep(0.01)
    raise AssertionError("the extraction never finished")


# --- reading the frames --------------------------------------------------------------


def test_ready_gives_the_manifest_with_a_url_per_frame_and_extracts_nothing(client, rd, extractor):
    data = write_frames(rd)
    got = client.get(FRAMES).json()
    assert got["state"] == "ready" and got["current"] is None
    assert got["frames"] == {**data, "frames": [{**f, "url": f"{FRAMES}/{f['file']}"} for f in data["frames"]]}
    r = client.get(got["frames"]["frames"][1]["url"])
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert r.content == (picture.frames_dir(rd) / "frame_01.jpg").read_bytes()
    assert extractor.calls == []


def test_an_old_run_extracts_once_in_the_background_then_is_ready(client, rd, extractor):
    extractor.gate.clear()
    assert client.get(FRAMES).json() == {"state": "extracting"}
    assert client.get(FRAMES).json() == {"state": "extracting"}
    extractor.gate.set()
    got = _settled(client)
    assert got["state"] == "ready" and got["frames"]["source"] == "reextracted"
    assert [v.name for v in extractor.calls] == ["PXL_20261030_070000000.mp4"]


def test_a_listed_frame_that_is_gone_is_extracted_again(client, rd):
    write_frames(rd)
    (picture.frames_dir(rd) / "frame_00.jpg").unlink()
    assert client.get(FRAMES).json() == {"state": "extracting"}
    assert _settled(client)["state"] == "ready"


@pytest.mark.parametrize("error,reason", [
    ("frames could not be extracted: ffmpeg not found", "frames could not be extracted: ffmpeg not found"),
    (OSError("disk full"), "frames could not be extracted: disk full"),
])
def test_a_failed_extraction_is_reported_and_asking_again_retries(client, extractor, error, reason):
    extractor.error = error
    assert client.get(FRAMES).json() == {"state": "extracting"}
    assert _settled(client) == {"state": "unavailable", "reason": reason}
    extractor.error = None
    assert client.get(FRAMES).json() == {"state": "extracting"}
    assert _settled(client)["state"] == "ready"


def test_an_extraction_that_leaves_no_usable_frames_ends_as_unavailable(client, monkeypatch):
    """Or the client would poll `extracting` for ever."""
    monkeypatch.setattr(image_extractor, "ensure_candidates", lambda rd, video: {"frames": []}, raising=False)
    assert client.get(FRAMES).json() == {"state": "extracting"}
    got = _settled(client)
    assert got["state"] == "unavailable" and got["reason"].startswith("frames could not be extracted: ")


def test_a_run_without_a_video_is_unavailable_at_once(client, rd):
    _set_run(rd, input={"kind": "transcript", "path": "tests/fixtures/ui/inbox/transcript_2026-10-30.txt"})
    assert client.get(FRAMES).json() == {"state": "unavailable", "reason": "this run has no video"}


def test_a_run_whose_video_is_gone_names_it(client, rd):
    _set_run(rd, input={"kind": "video", "path": "somewhere/gone.mp4"})
    assert client.get(FRAMES).json() == {"state": "unavailable", "reason": "the run's video gone.mp4 no longer exists"}


def test_an_active_run_starts_no_extraction(client, rd, extractor, monkeypatch):
    monkeypatch.setattr(runs, "pid_alive", lambda pid: True)
    _set_run(rd, status="running", ended_at=None)
    assert client.get(FRAMES).json() == {"state": "unavailable", "reason": "the run is still active"}
    assert extractor.calls == []
    write_frames(rd)  # its own extract_image node is done
    assert client.get(FRAMES).json()["state"] == "ready" and extractor.calls == []


def test_a_run_whose_frames_are_being_extracted_is_neither_deleted_nor_retried(client, settings, rd, extractor):
    extractor.gate.clear()
    client.get(FRAMES)
    reason = "the candidate frames are being extracted: wait for it to finish"
    assert actions.delete_blocker(settings, rd, runs._record(rd, None)) == reason
    with pytest.raises(actions.ActionError) as refused:
        actions.retry(settings, RUN, False)
    assert refused.value.status == 409 and refused.value.body["detail"] == reason
    extractor.gate.set()
    _settled(client)
    assert actions.delete_blocker(settings, rd, runs._record(rd, None)) is None


def test_an_unknown_run_is_404(client):
    assert client.get("/api/runs/nope/publish/blog/frames").status_code == 404
    assert client.get("/api/runs/nope/publish/blog/frames/frame_00.jpg").status_code == 404


def test_only_a_name_in_the_manifest_is_served(client, rd):
    data = write_frames(rd)
    shutil.copy(picture.frames_dir(rd) / "frame_00.jpg", picture.frames_dir(rd) / "frame_09.jpg")
    for name in ("frame_09.jpg", "frames.json", "%2e%2e%2ffeatured.png", "..%2f..%2frun.json", "%2fetc%2fpasswd"):
        assert client.get(f"{FRAMES}/{name}").status_code == 404, name
    # A manifest that lists a path is not trusted either.
    data["frames"][0]["file"] = "../featured.png"
    (picture.frames_dir(rd) / "frames.json").write_text(json.dumps(data))
    assert picture.frame_file(rd, "../featured.png") is None


# --- saving an edit ------------------------------------------------------------------


def test_an_edit_is_rendered_recorded_and_makes_one_new_version(client, rd, pkg, monkeypatch):
    writes: list = []
    write = package.write
    monkeypatch.setattr(package, "write", lambda *a: writes.append(a) or write(*a))
    r = _edit(client, pkg["version"], title="Better")
    assert r.status_code == 200 and len(writes) == 1
    saved = r.json()
    edit = {"frame": "frame_00.jpg", "timestamp_s": 10.0, "rect": RECT}
    assert saved["version"] != pkg["version"] and saved["fields"]["title"] == "Better"
    assert saved["assets"] == [{"role": "featured_image", "path": str(_edited(rd).resolve()), "edit": edit}]
    image = cv2.imread(str(_edited(rd)))
    assert image.shape == (630, 1200, 3)
    assert image[:, :, 0].mean() > 150 > 50 > image[:, :, 2].mean()  # the crop is from the frame's top half
    assert client.get(FRAMES).json()["current"] == edit
    assert client.get(f"{BLOG}/asset/featured_image").content == _edited(rd).read_bytes()


def test_a_second_edit_replaces_the_first(client, rd, pkg):
    first = _edit(client, pkg["version"]).json()
    before = _edited(rd).read_bytes()
    second = _edit(client, first["version"], "frame_01.jpg", {**RECT, "y": 600}).json()
    assert second["version"] != first["version"] and _edited(rd).read_bytes() != before
    assert _picture(second)["edit"] == {"frame": "frame_01.jpg", "timestamp_s": 11.0, "rect": {**RECT, "y": 600}}


def test_automatic_goes_back_to_the_picture_the_run_chose(client, rd, pkg):
    edited = _edit(client, pkg["version"]).json()
    back = _put(client, edited["version"], {"automatic": True}).json()
    assert back["assets"] == pkg["assets"] and back["version"] != edited["version"]
    assert _picture(back)["path"].endswith("featured.png")
    assert client.get(FRAMES).json()["current"] is None


def test_automatic_on_a_run_that_chose_no_picture_leaves_none(client, rd):
    write_frames(rd)
    (rd / "wordpress-draft" / "featured.png").unlink()
    pkg = client.post(f"{BLOG}/prepare").json()
    assert pkg["assets"] == []
    edited = _edit(client, pkg["version"]).json()
    assert _picture(edited)["edit"]["frame"] == "frame_00.jpg"
    assert _put(client, edited["version"], {"automatic": True}).json()["assets"] == []


def test_a_save_without_an_image_keeps_the_edit(client, rd, pkg):
    edited = _edit(client, pkg["version"]).json()
    r = client.put(BLOG, json={"fields": {"title": "Only text"}, "version": edited["version"]})
    assert r.json()["assets"] == edited["assets"] and r.json()["fields"]["title"] == "Only text"


def test_the_automatic_crop_of_a_frame_can_be_saved(client, rd, pkg):
    """540x960 is a size whose automatic crop is one row off the height rule."""
    auto = framing.auto_rect(W, H, None)
    assert auto["h"] != round(auto["w"] * 630 / 1200)
    assert _edit(client, pkg["version"], rect=auto).status_code == 200


# --- refusals: nothing is written ------------------------------------------------------


@pytest.mark.parametrize("image", [
    {"frame": "frame_01.jpg", "rect": {**RECT, "y": 600}},
    {"automatic": True},
    {"frame": "nope.jpg", "rect": {}},
])
def test_a_stale_save_changes_neither_the_picture_nor_the_package(client, rd, pkg, image):
    """The version is compared before the image is even looked at: a bad one gets the 409 too."""
    assert _edit(client, pkg["version"]).status_code == 200
    before = _bytes(rd)
    r = _put(client, pkg["version"], image, title="Stale tab")
    assert r.status_code == 409 and r.json() == {"detail": publish.CHANGED_ELSEWHERE, "conflict": "version"}
    assert _bytes(rd) == before and before[1] is not None


def test_a_published_package_refuses_any_picture(client, rd, pkg, monkeypatch):
    called: list = []
    monkeypatch.setattr(blog, "publish", lambda *a: called.append(a))
    edited = _edit(client, pkg["version"]).json()
    url = "https://example.invalid/post"
    written = package.write(rd, {**package.read(rd, "blog"), "status": "published", "result": {"id": "1", "url": url}})
    before = _bytes(rd)
    for image in ({"frame": "frame_01.jpg", "rect": RECT}, {"automatic": True}):
        for version in (publish.version(written), edited["version"]):
            r = _put(client, version, image)
            assert r.status_code == 409 and r.json() == {"detail": "already published", "url": url}
    assert _bytes(rd) == before and before[1] is not None and called == []


def test_an_unpublished_package_accepts_an_edit(client, rd, pkg, monkeypatch):
    called: list = []
    monkeypatch.setattr(blog, "publish", lambda *a: called.append(a))
    written = package.write(rd, {**package.read(rd, "blog"), "status": "unpublished"})
    saved = _edit(client, publish.version(written)).json()
    assert saved["status"] == "unpublished" and _picture(saved)["edit"]["rect"] == RECT and called == []


@pytest.mark.parametrize("image", [
    {"frame": "frame_00.jpg", "rect": {**RECT, "x": 61}},  # one pixel outside
    {"frame": "frame_00.jpg", "rect": {**RECT, "h": 253}},  # another aspect
    {"frame": "frame_00.jpg", "rect": {"x": 0, "y": 0, "w": 200, "h": 105}},  # under the minimum width
    {"frame": "frame_00.jpg", "rect": {**RECT, "x": 20.0}},
    {"frame": "frame_00.jpg", "rect": None},
    {"frame": "frame_07.jpg", "rect": RECT},
    {"frame": "../featured.png", "rect": RECT},
    {"frame": ["frame_00.jpg"], "rect": RECT},
    {"frame": "frame_00.jpg"},
    {"frame": "frame_00.jpg", "rect": RECT, "automatic": True},
    {"automatic": False},
    {"automatic": 1},
    {},
    "frame_00.jpg",
    False,
])
def test_an_edit_that_is_not_allowed_is_refused_and_nothing_is_written(client, rd, pkg, image):
    edited = _edit(client, pkg["version"]).json()
    before = _bytes(rd)
    r = _put(client, edited["version"], image, title="Not written")
    assert r.status_code == 400 and r.json()["detail"].startswith("image: ")
    assert _bytes(rd) == before


def test_a_frame_file_that_is_not_what_the_manifest_says_is_refused(client, rd, pkg):
    (picture.frames_dir(rd) / "frame_00.jpg").write_bytes(b"not a picture")
    before = _bytes(rd)
    assert _edit(client, pkg["version"]).status_code == 400
    assert _bytes(rd) == before


def test_a_run_without_frames_refuses_an_edit_and_starts_no_extraction(client, rd, extractor):
    pkg = client.post(f"{BLOG}/prepare").json()
    assert _edit(client, pkg["version"]).status_code == 400
    assert extractor.calls == [] and not _edited(rd).exists()


def test_only_the_blog_picture_can_be_edited(client, rd):
    write_frames(rd)
    url = f"/api/runs/{RUN}/publish/wordpress"
    pkg = client.post(f"{url}/prepare").json()
    before = package.package_path(rd, "wordpress").read_bytes()
    for image in ({"frame": "frame_00.jpg", "rect": RECT}, {"automatic": True}):
        r = client.put(url, json={"fields": {}, "version": pkg["version"], "image": image})
        assert r.status_code == 400 and r.json()["detail"].startswith("image: only the blog")
    assert package.package_path(rd, "wordpress").read_bytes() == before and not _edited(rd).exists()


def test_the_older_refusals_still_come_first(client, rd, pkg, monkeypatch):
    bad = {"frame": "nope.jpg", "rect": {}}
    r = client.put(BLOG, json={"fields": {}, "image": bad})
    assert r.status_code == 400 and r.json()["detail"].startswith("version: required")
    r = _put(client, pkg["version"], bad, nope="x")
    assert r.status_code == 400 and r.json()["detail"] == ["nope: unknown field"]
    package.lock_path(rd, "blog").write_text("")  # a publisher that has not named its pid
    r = _put(client, pkg["version"], bad)
    assert r.status_code == 409 and r.json() == {"detail": "publishing"}
    package.release_lock(rd, "blog")
    monkeypatch.setattr(runs, "pid_alive", lambda pid: True)
    _set_run(rd, status="running", ended_at=None)
    r = _put(client, pkg["version"], bad)
    assert r.status_code == 409 and r.json() == {"detail": "run active"}


def test_publish_does_not_drop_an_unsaved_picture_in_silence(client, rd, pkg, monkeypatch):
    spawned: list = []
    monkeypatch.setattr(publish.launcher, "spawn", lambda *a: spawned.append(a))
    before = _bytes(rd)
    r = client.post(BLOG, json={"fields": pkg["fields"], "version": pkg["version"], "acknowledge_warnings": True,
                                "image": {"frame": "frame_00.jpg", "rect": RECT}})
    assert r.status_code == 400 and r.json() == {"detail": "image: save the picture before publishing"}
    assert _bytes(rd) == before and spawned == []


# --- a replay of the run's nodes -------------------------------------------------------


def _package(assets: list, **changes) -> dict:
    return {**package.new_package("blog", "auto", {"title": "Fresh", "body": "New"}, {}, readonly={"r": "fresh"},
                                  assets=assets), **changes}


def test_a_replay_keeps_an_edit_while_its_file_exists(tmp_path):
    file = tmp_path / "featured-edited.jpg"
    file.write_bytes(b"x")
    edited = {"role": "featured_image", "path": str(file), "edit": {"frame": "frame_00.jpg", "timestamp_s": 1.0, "rect": RECT}}
    automatic, video = {"role": "featured_image", "path": "/new/featured.jpg"}, {"role": "video", "path": "/v.mp4"}
    existing = _package([edited], mode="manual", status="failed", error="boom", fields={"title": "Mine"})
    fresh = _package([automatic, video])
    kept = package.kept_on_replay(existing, fresh)
    assert kept["assets"] == [edited, video]
    # The rest of the merge is what it was.
    assert kept["fields"] == {"title": "Mine", "body": "New"} and kept["readonly"] == {"r": "fresh"}
    assert (kept["mode"], kept["status"], kept["error"]) == ("manual", "failed", "boom")
    assert package.kept_on_replay(existing, _package([]))["assets"] == [edited]
    file.unlink()
    assert package.kept_on_replay(existing, fresh) == {**kept, "assets": [automatic, video]}


def test_a_replay_rebuilds_a_picture_that_was_not_edited(tmp_path):
    old = tmp_path / "featured.jpg"
    old.write_bytes(b"x")
    fresh = _package([{"role": "featured_image", "path": "/new/featured.jpg"}])
    existing = _package([{"role": "featured_image", "path": str(old)}])
    assert package.kept_on_replay(existing, fresh)["assets"] == fresh["assets"]
    assert package.kept_on_replay(None, fresh) is fresh


# --- the fake runner ---------------------------------------------------------------------


def test_the_fake_runner_writes_frames_the_editor_can_use(tmp_path):
    run = fake_runner.FakeRun("r", tmp_path, tmp_path / "v.mp4", "ok", 0)
    run.run_node("extract_image")
    data = picture.manifest(run.rd)
    assert set(data) == {"schema", "source", "detector", "chosen", "frames"} and data["schema"] == 1
    assert 1 < len(data["frames"]) <= 10 and data["chosen"] in {f["file"] for f in data["frames"]}
    pictures = set()
    for frame in data["frames"]:
        assert set(frame) == {"file", "timestamp_s", "score", "focus", "brightness_term", "width", "height", "face", "auto_rect"}
        image = cv2.imread(str(picture.frames_dir(run.rd) / frame["file"]))
        assert image.shape[:2] == (frame["height"], frame["width"]) and min(image.shape[:2]) <= 1080
        assert framing.valid_rect(frame["width"], frame["height"], frame["auto_rect"])
        assert frame["face"] is None and framing.detect_face(image) is None
        pictures.add(image.tobytes())
    assert len(pictures) == len(data["frames"])
    assert [e["event"] for e in runs.read_jsonl(run.rd / "events.jsonl")] == ["start", "end"]

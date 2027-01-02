"""What the Short of an activity run may be made of, the choice, and what the two YouTube nodes do with it
(spec 2027-01-01-activity-source 5.1 to 5.3). No ffmpeg: the files are in test_activity_short_files.py."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from activity_run import clip, inputs_json, photo, video, write_run
from pipeline import publishing_config
from pipeline.activity import decisions, short
from pipeline.nodes import wordpress_draft, youtube_metadata, youtube_upload
from pipeline.publish import package, video_meta


def _ids(found: List[short.Candidate]) -> List[str]:
    return [c.id for c in found]


def _reasons(rejected: List[Dict[str, str]]) -> Dict[str, str]:
    return {r["id"]: r["reason"] for r in rejected}


# --- candidates (5.1) ---


def test_the_whole_activity_offers_the_full_video_and_every_clip():
    data = inputs_json([clip(1), clip(2), photo(3)], video(start=None, length=100), whole=True)
    found, rejected = short.candidates(data, "short", 99.5)
    assert _ids(found) == ["V0", "M1", "M2"] and rejected == []
    assert (found[0].start_s, found[0].length_s, found[0].window, found[0].speech) == (None, 99.5, "the whole activity", "input T1")


def test_chosen_windows_offer_one_cut_per_overlap_never_the_full_video():
    found, rejected = short.candidates(inputs_json([clip(1)], video(cuts=[(60, 90), (200, 320)])), "short", 900.0)
    assert [(c.id, c.start_s, c.length_s) for c in found] == [("V1", 60, 30), ("V2", 200, 120), ("M1", None, 20)]
    assert rejected == []


@pytest.mark.parametrize("owner,reason", [
    (video(start=None), "the video's place in the activity is unknown"),
    (video(), "the video does not cover the chosen segments")])
@pytest.mark.parametrize("kind", ["short", "video"])
def test_a_video_without_cuts_is_rejected_and_the_clips_stay(owner, reason, kind):
    found, rejected = short.candidates(inputs_json([clip(1)], owner), kind, 30.0)
    assert _ids(found) == ["M1"] and rejected == [{"id": "V0", "reason": reason}]


def test_a_cut_ends_with_the_video():
    found, rejected = short.candidates(inputs_json(owner=video(cuts=[(60, 120), (130, 160)])), "short", 100.0)
    assert [(c.id, c.length_s) for c in found] == [("V1", 40)]
    assert _reasons(rejected) == {"V2": short.NOT_COVERED}


def test_over_the_limit_is_rejected_with_its_length_only_for_a_short():
    data = inputs_json([clip(1, 180.0), clip(2, 180.5)], video(cuts=[(0, 600)]))
    found, rejected = short.candidates(data, "short", 900.0)
    assert _ids(found) == ["M1"]
    assert _reasons(rejected) == {"V1": "600 s long, over the limit of 180 s", "M2": "180.5 s long, over the limit of 180 s"}
    assert _ids(short.candidates(data, "video", 900.0)[0]) == ["V1", "M1", "M2"]


def test_the_measured_length_decides_and_without_one_the_recorded():
    data = inputs_json(owner=video(length=170), whole=True)
    assert _ids(short.candidates(data, "short", None)[0]) == ["V0"]
    assert _reasons(short.candidates(data, "short", 181.0)[1]) == {"V0": "181 s long, over the limit of 180 s"}


def test_a_clip_that_is_not_there_says_why():
    data = inputs_json([clip(1, path=None), clip(2, path=None), clip(3, None), clip(4)], missing={"M1": "download failed: 404"})
    found, rejected = short.candidates(data, "short", None)
    assert _ids(found) == ["M4"]
    assert _reasons(rejected) == {"M1": "download failed: 404", "M2": "the clip could not be downloaded",
                                  "M3": "its length could not be read"}


def test_nothing_to_make_it_from():
    assert short.candidates(inputs_json([photo(1)]), "short", None) == ([], [])


def test_the_list_shows_source_length_window_and_speech_but_no_label():
    data = inputs_json([clip(1), clip(2)], video(cuts=[(60, 90)]), missing={"M2": "no clear speech"})
    text = short.render(short.candidates(data, "short", 900.0)[0], "short")
    assert text == (
        "## VIDEO CANDIDATES\nLimit: 180 s, joined clips together.\n"
        "- V1 | part of his own video | 30 s | window: climb from 0:10:00 to 0:20:00 | speech: input T1 (of the full video, not only this part)\n"
        "- M1 | clip | 20 s | window: climb from 0:10:00 to 0:20:00 | speech: input C1\n"
        "- M2 | clip | 20 s | window: climb from 0:10:00 to 0:20:00 | speech: none (no clear speech)\n")
    assert "Lantern" not in text and "w1" not in text
    assert "Limit" not in short.render([], "video")


# --- the choice (5.2) ---

FOUND, REJECTED = short.candidates(
    inputs_json([clip(1, 100.0, 900.0), clip(2, 70.0, 700.0), clip(3, 90.0), clip(4, 5.0, 650.0), clip(5, path=None)],
                video(cuts=[(0, 30), (40, 60), (0, 600)])), "short", 900.0)


@pytest.mark.parametrize("source,ids", [
    ("V1", ["V1"]), (["V2"], ["V2"]), ("M1", ["M1"]), (["M3"], ["M3"]), ([" M3 ", "M3"], ["M3"]),
    (["M1", "M2"], ["M2", "M1"]), (["M1", "M4", "M2"], ["M4", "M2", "M1"])])
def test_a_usable_choice_comes_back_in_recorded_order(source, ids):
    assert _ids(short.choose(source, FOUND, REJECTED, "short")) == ids


def test_a_clip_without_a_time_comes_last():
    found = short.candidates({**inputs_json(), "media": [{**clip(1), "offset_s": None}, clip(2)]}, "short", None)[0]
    assert _ids(short.choose(["M1", "M2"], found, [], "short")) == ["M2", "M1"]


@pytest.mark.parametrize("source,problem", [
    ("V9", "not in the list"), (["M1", "X"], "not in the list"), (["V1", "M1"], "mixes"), (["V1", "V2"], "mixes"),
    (["M1", "M3"], "the joined clips are 190 s long, over the limit of 180 s"), ("V3", "V3 cannot be used: 600 s long"),
    (["M5"], "M5 cannot be used: the clip could not be downloaded"), (7, "one V id"), ([1], "one V id"), ({}, "one V id")])
def test_an_unusable_choice_says_what_is_wrong(source, problem):
    with pytest.raises(ValueError, match=problem):
        short.choose(source, FOUND, REJECTED, "short")


def test_a_video_kind_joins_without_a_limit():
    assert len(short.choose(["M1", "M3"], FOUND, REJECTED, "video")) == 2


# --- the nodes ---


def _reply(source: Any = "omit", title: str = "keep walking", decision: str = "use", reason: str = "one clear thought", **extra: Any) -> str:
    body = {"title": title, "description": "start anyway", "tags_extra": ["hills"], **({} if source == "omit" else {"source": source}), **extra}
    block = {"decision": decision, "reason": reason, "inputs": [{"id": "C1", "used": True, "reason": "the thought"}]}
    return f"{json.dumps(body)}\n\n{decisions.MARKER}\n{json.dumps(block)}\n{decisions.MARKER}\n"


class Llm:
    def __init__(self) -> None:
        self.replies: List[Any] = []
        self.calls: List[Dict[str, Any]] = []

    def __call__(self, model: str, system: str, user: str, max_tokens: int) -> Dict[str, Any]:
        self.calls.append({"system": system, "user": user, "max_tokens": max_tokens})
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return {"text": reply, "model": model, "stop_reason": "stop", "input_tokens": 1, "output_tokens": 1,
                "cache_read_tokens": 0, "cache_creation_tokens": 0, "cost_usd": 0.01}


@pytest.fixture
def llm(monkeypatch) -> Llm:
    fake = Llm()
    monkeypatch.setattr(youtube_metadata, "call_llm", fake)
    monkeypatch.delenv("PIPELINE_MODEL", raising=False)
    return fake


@pytest.fixture
def modes(tmp_path, monkeypatch):
    original = json.loads(publishing_config.CONFIG_PATH.read_text())

    def write(**by_target: str) -> None:
        for target, mode in by_target.items():
            original[target]["mode"] = mode
        (tmp_path / "publishing.json").write_text(json.dumps(original))

    monkeypatch.setattr(publishing_config, "CONFIG_PATH", tmp_path / "publishing.json")
    monkeypatch.setenv("PIPELINE_PROFILE", "prod")
    monkeypatch.delenv("PIPELINE_DRY_RUN", raising=False)
    write(youtube="manual", wordpress="manual", blog="manual")
    return write


@pytest.fixture
def built(monkeypatch) -> List[List[str]]:
    """Stands in for ffmpeg: what was built, in order."""
    made: List[List[str]] = []

    def build(run_dir: Path, chosen: List[short.Candidate]) -> Path:
        made.append(_ids(chosen))
        out = short.file_for(run_dir)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"short")
        return out

    monkeypatch.setattr(short, "build", build)
    monkeypatch.setattr(short, "_length", lambda _: None)
    monkeypatch.setattr(youtube_upload, "get_duration_seconds", lambda _: 20.0)
    monkeypatch.setattr(youtube_upload.video_preview, "start_in_background", lambda *a: False)
    monkeypatch.setattr(video_meta, "recorded", lambda _: {"recording_date": "2026-02-03", "location": "-1.03, -4.09"})
    return made


@pytest.fixture
def run(tmp_path, modes, built):
    """A run with two clips and the owner's video, its place in the activity unknown."""
    owner = tmp_path / "PXL_20260203_100000.mp4"
    owner.write_bytes(b"raw")

    def make(**state: Any) -> Dict[str, Any]:
        data = inputs_json([clip(1), clip(2, path=None), clip(3)], video(str(owner), start=None), missing={"M2": "download failed: 404"})
        made = write_run(tmp_path / "run", data, video_path=str(owner), **state)
        for n in (1, 3):
            (tmp_path / "run" / "activity" / "media" / f"M{n}.mp4").write_bytes(b"clip")
        return made

    return make


def _decision(state: Dict[str, Any]) -> Dict[str, Any]:
    return json.loads(decisions.path_for(state["run_dir"], "youtube_metadata").read_text())


def _both(state: Dict[str, Any]) -> Dict[str, Any]:
    state.update(youtube_metadata.node_youtube_metadata(state))  # type: ignore[arg-type]
    state.update(youtube_upload.node_youtube_upload(state))  # type: ignore[arg-type]
    return state


REJECTIONS = [{"id": "V0", "reason": short.UNKNOWN_PLACE}, {"id": "M2", "reason": "download failed: 404"}]


def test_a_choice_becomes_the_file_the_record_and_a_manual_package(run, llm, built):
    llm.replies = [_reply(["M3", "M1"])]
    state = _both(run())
    run_dir = Path(state["run_dir"])
    assert built == [["M1", "M3"]] and len(llm.calls) == 1
    record = _decision(state)
    assert (record["decision"], record["source"], record["rejected"]) == ("use", ["M1", "M3"], REJECTIONS)
    assert record["content"] == "YouTube Short" and record["reason"] == "one clear thought"
    pkg = package.read(run_dir, "youtube")
    assert pkg["assets"] == [{"role": "video", "path": str(short.file_for(run_dir))}] and pkg["mode"] == "manual"
    assert pkg["fields"]["title"] == "keep walking" and pkg["fields"]["location"] == pkg["fields"]["recording_date"] == ""
    assert state["short_video_path"] == str(short.file_for(run_dir)) and state["youtube_skip_reason"] == "manual"


def test_the_message_ends_with_the_inputs_and_asks_for_the_source(run, llm):
    llm.replies = [_reply("M1")]
    youtube_metadata.node_youtube_metadata(run())
    call = llm.calls[0]
    assert call["max_tokens"] == youtube_metadata.MAX_TOKENS + decisions.BLOCK_TOKENS
    at = [call["user"].index(t) for t in ("## BLOG POST\n", "## VIDEO CANDIDATES", "- M1 |", "## ACTIVITY INPUTS", "### C1 |")]
    assert at == sorted(at) and "Lantern" not in call["user"] and "Ridge of Ash" not in call["user"]
    assert "him speaking one clear thought, in one piece" in call["system"] and call["system"].index("THE SOURCE OF THE SHORT") < call["system"].index(decisions.MARKER)


def test_it_works_without_an_owner_video_and_after_a_declined_post(run, llm, built, tmp_path):
    state = run(writer_declined=True)
    for key in ("video_path", "blog_post_title", "blog_post_text"):
        state.pop(key)
    llm.replies = [_reply("M1")]
    _both(state)
    assert built == [["M1"]] and package.read(Path(state["run_dir"]), "youtube") is not None


@pytest.mark.parametrize("bad,problem", [
    ("V9", "not in the list"), (["V0", "M1"], "V0 cannot be used"), ("omit", "missing or incomplete"), (["M2"], "download failed: 404")])
def test_one_corrected_retry_then_the_answer_counts(run, llm, built, bad, problem):
    llm.replies = [_reply(bad), _reply("M3")]
    state = _both(run())
    assert built == [["M3"]] and _decision(state)["source"] == ["M3"]
    assert "COULD NOT BE USED" not in llm.calls[0]["user"] and problem in llm.calls[1]["user"]
    assert llm.calls[1]["user"].rstrip().splitlines()[-1].startswith(">")  # the input block still comes last


def _no_short(state: Dict[str, Any]) -> None:
    folder = Path(state["run_dir"]) / "youtube-upload"
    assert sorted(p.name for p in folder.glob("*")) == ["SKIPPED.md"]
    assert state["youtube_skipped"] is True


def test_a_second_unusable_answer_is_a_skip_with_the_reason(run, llm, built):
    llm.replies = [_reply("V9"), _reply(["V0"])]
    state = _both(run())
    assert len(llm.calls) == 2 and built == []
    record = _decision(state)
    assert record["decision"] == "skip" and short.UNKNOWN_PLACE in record["reason"] and record["rejected"] == REJECTIONS
    assert state["youtube_skip_reason"] == record["reason"] and record["source"] is None
    _no_short(state)


@pytest.mark.parametrize("reply", [
    _reply(None, title="", decision="skip", reason="no clear thought"), _reply("M1", decision="skip", reason="no clear thought"),
    json.dumps({"title": "", "source": None, "reason": "no clear thought"}), _reply([], reason="no clear thought")])
def test_a_declined_short_is_not_asked_for_again_and_leaves_no_package(run, llm, built, reply):
    llm.replies = [reply]
    state = run()
    assert Path(state["video_path"]).is_file()  # the trap: this file alone used to be enough for a package
    _both(state)
    assert len(llm.calls) == 1 and built == [] and state["youtube_skip_reason"] == "no clear thought"
    assert _decision(state)["decision"] == "skip"
    _no_short(state)


def test_a_dead_model_is_a_skip_that_shows_no_provider_text(run, llm):
    llm.replies = [RuntimeError("secret detail"), RuntimeError("secret detail")]
    state = _both(run())
    assert state["youtube_skip_reason"] == "no usable source after 2 attempts: the model gave no answer (RuntimeError)"
    _no_short(state)


def test_a_source_without_a_title_is_asked_once_more_then_left_to_the_owner(run, llm, built):
    llm.replies = [_reply("M1", title=""), _reply("V9", title="")]
    state = _both(run())
    pkg = package.read(Path(state["run_dir"]), "youtube")
    assert built == [["M1"]] and pkg["fields"]["title"] == "" and "empty title" in pkg["readonly"]["warning"]


def test_without_candidates_nobody_is_asked(tmp_path, modes, built, llm):
    state = _both(write_run(tmp_path / "run", inputs_json([photo(1)])))
    assert llm.calls == [] and state["youtube_skip_reason"] == short.NOTHING
    state = _both(write_run(tmp_path / "other", inputs_json(owner=video(start=None)), video_path=str(tmp_path)))
    assert llm.calls == [] and state["youtube_skip_reason"] == f"V0: {short.UNKNOWN_PLACE}"
    assert _decision(state)["complete"] is True and _decision(state)["rejected"] == REJECTIONS[:1]


def test_a_clip_whose_file_is_gone_is_no_candidate(run, llm):
    state = run()
    for path in (Path(state["run_dir"]) / "activity" / "media").glob("*"):
        path.unlink()
    _both(state)
    assert llm.calls == [] and "M1: its file is no longer there" in state["youtube_skip_reason"]


def test_a_failed_build_is_a_skip_and_takes_an_earlier_attempt_with_it(run, llm, monkeypatch):
    llm.replies = [_reply("M1"), _reply("M3")]
    state = _both(run())
    assert package.read(Path(state["run_dir"]), "youtube")

    def broken(*_: Any) -> Path:
        raise short.ShortError("ffmpeg could not make the file: bad stream")

    monkeypatch.setattr(short, "build", broken)
    _both(state)
    assert state["youtube_skip_reason"] == "ffmpeg could not make the file: bad stream" and _decision(state)["decision"] == "skip"
    _no_short(state)


def test_a_rerun_with_another_source_takes_its_own_text(run, llm, built):
    llm.replies = [_reply("M1", title="first thought"), _reply("M3", title="second thought", description="another clip")]
    state = _both(run())
    run_dir = Path(state["run_dir"])
    edited = package.read(run_dir, "youtube")
    package.write(run_dir, {**edited, "fields": {**edited["fields"], "title": "edited for M1"}})
    _both(state)
    pkg = package.read(run_dir, "youtube")
    assert built == [["M1"], ["M3"]] and _decision(state)["source"] == ["M3"]
    assert pkg["fields"]["title"] == "second thought" and pkg["fields"]["description"].startswith("another clip")


@pytest.mark.parametrize("status", ["published", "publishing"])
@pytest.mark.parametrize("verdict", ["PASS", "FAIL"])
def test_a_rerun_leaves_a_held_short_with_its_own_clip_and_text(run, llm, built, status, verdict):
    llm.replies = [_reply("M1"), _reply("M3", title="another thought")]
    state = _both(run())
    run_dir = Path(state["run_dir"])
    package.write(run_dir, {**package.read(run_dir, "youtube"), "status": status, "result": {"id": "7", "url": "u"}})
    files = [package.package_path(run_dir, "youtube"), short.file_for(run_dir), run_dir / "youtube-upload" / "metadata.json"]
    before = [p.read_bytes() for p in files]
    _both({**state, "validator_verdict": verdict})
    assert [p.read_bytes() for p in files] == before and built == [["M1"]] and len(llm.calls) == 1
    assert verdict == "FAIL" or _decision(state)["source"] == ["M1"]


def test_a_rerun_after_publishing_still_reports_the_link(run, llm):
    llm.replies = [_reply("M1")]
    state = _both(run())
    run_dir = Path(state["run_dir"])
    package.write(run_dir, {**package.read(run_dir, "youtube"), "status": "published", "result": {"id": "7", "url": "u"}})
    _both(state)
    assert (state["youtube_video_id"], state["youtube_url"], state["youtube_skipped"]) == ("7", "u", False)


def test_a_failed_verdict_skips_both_nodes(run, llm):
    state = _both(run(validator_verdict="FAIL"))
    assert llm.calls == [] and state["youtube_skip_reason"] == "validator FAIL"
    _no_short(state)


def test_the_upload_never_falls_back_to_the_raw_video(run):
    state = run()
    state.update(youtube_upload.node_youtube_upload(state))  # type: ignore[arg-type]
    assert state["youtube_skip_reason"] == "the Short's file is not there"
    _no_short(state)


def test_nothing_private_is_printed(run, llm, capsys):
    llm.replies = [_reply("M1", title="Mount Lantern"), _reply(None, reason="Brannoc says no")]
    _both(run())
    _both(run())
    out = capsys.readouterr().out
    assert "[youtube-upload] manual" in out  # the first one did make a package
    assert not [name for name in ("Lantern", "Brannoc", "Ridge") if name in out]


# --- package modes ---


def _packages(state: Dict[str, Any], monkeypatch) -> Dict[str, Any]:
    def run_target(*_: Any) -> Dict[str, Any]:
        raise AssertionError("an activity run published")

    monkeypatch.setattr(youtube_upload, "run_target", run_target)
    monkeypatch.setattr(wordpress_draft, "run_target", run_target)
    _both(state)
    wordpress_draft.node_wordpress_draft(state)  # type: ignore[arg-type]
    return {t: package.read(Path(state["run_dir"]), t) for t in package.NODE_DIRS}


def test_auto_counts_as_manual(run, llm, modes, monkeypatch):
    modes(youtube="auto", wordpress="auto", blog="auto")
    llm.replies = [_reply("M1"), _reply("M1")]
    state = run()
    assert {t: p["mode"] for t, p in _packages(state, monkeypatch).items()} == dict.fromkeys(package.NODE_DIRS, "manual")
    for target in package.NODE_DIRS:  # also one that says auto already: a replay keeps the mode it finds
        found = package.read(Path(state["run_dir"]), target)
        package.write(Path(state["run_dir"]), {**found, "mode": "auto", "fields": {**found["fields"], **(
            {"location": "-1.03, -4.09"} if target == "youtube" else {})}})
    again = _packages(state, monkeypatch)
    assert {p["mode"] for p in again.values()} == {"manual"} and again["youtube"]["fields"]["location"] == ""


def test_off_stays_off(run, llm, modes, monkeypatch):
    modes(youtube="off", wordpress="off", blog="off")
    llm.replies = [_reply("M1")]
    assert set(_packages(run(), monkeypatch).values()) == {None}

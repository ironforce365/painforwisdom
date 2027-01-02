"""What is refused and what is warned about before anything from an activity is published
(spec 2027-01-01-activity-source 7.2). Every name, address and coordinate is invented."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from activity_run import clip, inputs_json, photo, video, write_run
from pipeline import runtime
from pipeline.activity import privacy

PAGE = "https://example.invalid/a/invented-1"
PLAIN = {"title": "keep walking", "body": "I kept walking.", "tags": ["walking"]}


def _run(tmp_path: Path, media: Any = (), owner: Any = None, terms: Any = (), pages: Any = (), label: str = "",
         picture: Any = None) -> Path:
    """An activity run whose extraction listed ``terms`` (None: could not list them)."""
    data = inputs_json(media, owner)
    data["activity"]["page_urls"] = list(pages)
    if label:
        data["selection"]["windows"][0]["label"] = label
    rd = tmp_path / "processed" / "invented-run" / "langgraph"
    write_run(rd, data)
    (rd / "decisions").mkdir()
    (rd / "decisions" / "extract.json").write_text(json.dumps({"private_terms": None if terms is None else list(terms)}))
    if picture:
        (rd / "decisions" / "extract_image.json").write_text(json.dumps({"source": picture}))
    (rd / "wordpress-draft").mkdir()
    return rd


def _check(rd: Path, assets: Any = (), **fields: Any):
    return privacy.check(rd, "blog", {**PLAIN, **fields}, assets)


def _picture(rd: Path, **extra: Any) -> list[dict]:
    return [{"role": "featured_image", "path": str(rd / "wordpress-draft" / "featured.jpg"), **extra}]


def test_a_run_without_an_activity_is_never_checked(tmp_path):  # [DT-P15]
    (tmp_path / "run.json").write_text('{"status": "done"}')
    fields = {"body": f"{PAGE} 12.34567, -67.89012", "location": "Invented Bay"}
    assert privacy.check(tmp_path, "blog", fields, [{"role": "video", "path": "/etc/hosts"}]) == ([], [])


def test_nothing_to_say_about_a_clean_text(tmp_path):  # [DT-P15]
    assert _check(_run(tmp_path)) == ([], [])


# --- names -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["On the Ridge of Ash Loop I slept.", "RIDGE OF ASH LOOP", "Ridgé  of\nAsh Loop.",
                                  "ridge-of-ash-loop", "#RidgeOfAshLoop", "ridge_of_ash_loop", "Ridge\u00ad of Ash Lo\u200bop",
                                  "**Ridge** of *Ash* Loop", "Ridge of&nbsp;Ash Loop", "Ridge&#32;of&amp;nbsp;Ash Loop",
                                  "https://example.invalid/?q=Ridge%20of%20Ash%20Loop", "R&#105;dge of Ash L%6Fop"])
def test_the_title_in_a_field(tmp_path, text):  # [DT-P15]
    assert _check(_run(tmp_path), body=text) == ([], ["body: contains the activity's title, “Ridge of Ash Loop”."])


def test_the_name_of_a_chosen_part(tmp_path):  # [DT-P15]
    assert _check(_run(tmp_path), title="A Mount Lantern climb")[1] == [
        "title: contains the name of a chosen part, “Mount Lantern climb”."]


def test_each_field_that_holds_a_private_name_is_named(tmp_path):  # [DT-P15]
    rd = _run(tmp_path, terms=["Brannoc", "Väl d'Ombre"])
    assert _check(rd, body="brannoc waited", tags=["hills", "Brannoc"], slug="to-val-d-ombre")[1] == [
        "body: contains a private name, “Brannoc”.", "tags: contains a private name, “Brannoc”.",
        "slug: contains a private name, “Väl d'Ombre”."]


@pytest.mark.parametrize("text", ["V&auml;l waited", "V&#xE4;l waited", "V&amp;auml;l waited", "Va&#776;l waited",
                                  "[there](https://example.invalid/V%C3%A4l)", "https://example.invalid/V%25C3%25A4l"])
def test_a_private_name_written_with_escapes(tmp_path, text):  # [DT-P15]
    assert _check(_run(tmp_path, terms=["Väl"]), body=text) == ([], ["body: contains a private name, “Väl”."])


def test_a_name_that_holds_an_escape_is_found_as_written(tmp_path):
    rd = _run(tmp_path, terms=["Brannoc &amp; Väl"])
    assert _check(rd, body="Brannoc &amp; Väl waited")[1] == ["body: contains a private name, “Brannoc &amp; Väl”."]


@pytest.mark.parametrize("text", ["Brannocs", "subBrannoc", "brannoc2"])
def test_only_whole_words_count(tmp_path, text):
    assert _check(_run(tmp_path, terms=["Brannoc"]), body=text) == ([], [])


@pytest.mark.parametrize("label", ["Climb 3", "lap 2", "STRETCH", "12", "Climb - lap 4"])
def test_a_label_that_names_no_place_does_not_count(tmp_path, label):
    assert _check(_run(tmp_path, label=label), body=f"The {label} was hard.") == ([], [])


def test_a_label_with_one_other_word_counts(tmp_path):
    assert len(_check(_run(tmp_path, label="Lantern climb 2"), body="Lantern climb 2")[1]) == 1


def test_a_name_known_twice_is_said_once(tmp_path):
    rd = _run(tmp_path, terms=["ridge of ash loop", "Brannoc", "BRANNOC", " ", "…"])
    assert _check(rd, body="Ridge of Ash Loop, Brannoc and Brannoc")[1] == [
        "body: contains the activity's title, “Ridge of Ash Loop”.", "body: contains a private name, “Brannoc”."]


def test_a_name_with_pattern_characters_is_only_text(tmp_path):
    rd = _run(tmp_path, terms=["(a+)+$", "C.*"])
    assert _check(rd, body="anything else")[1] == []


# --- places ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("text", [
    "12.34567, -67.89012", "12.345 -67.890", "(−12.345; 67.890)", "12.345° N, 67.890° W", "geo:12.34567,-67.89012",
    "@12.34567,-67.89012,15z", "?lat=12.34567&lon=-67.89012", "12.34567%2C-67.89012", "lat 12.3456 and lon 67.8901",
    "12,34567; 67,89012", "12°34'56\"N 67°08'09\"W", "12° 34′ 5.6″ S, 67° 8′ 9″ O", "N 12° 34.5' W 67° 8.9'",
])
def test_coordinates(tmp_path, text):  # [DT-P15]
    blocks, warnings = _check(_run(tmp_path), body=f"Here: {text} .")
    assert blocks == [] and warnings and all("body: contains what looks like coordinates" in w for w in warnings)


@pytest.mark.parametrize("text", ["12.4 km in 1:31:00", "1,200 m up and 1,400 m down", "3.14159 is pi", "from 12.5 to 13.5 km",
                                  "between 5° and 10°C", "2026-02-03, 10.15", "version 1.2.3, 4.5.6"])
def test_other_numbers_are_not_coordinates(tmp_path, text):
    assert _check(_run(tmp_path), body=text) == ([], [])


def test_a_place_in_the_location_field(tmp_path):  # [DT-P15]
    rd = _run(tmp_path)
    assert _check(rd, location="Invented Bay")[1] == ["location: names a place, “Invented Bay”."]
    assert _check(rd, location="  ")[1] == []


@pytest.mark.parametrize("record", [None, "{broken", '{"private_terms": null}', "{}", "[]"])
def test_names_that_could_not_be_listed(tmp_path, record):  # [DT-P15]
    rd = _run(tmp_path)
    path = rd / "decisions" / "extract.json"
    path.unlink()
    if record is not None:
        path.write_text(record)
    assert _check(rd) == ([], [privacy.NO_TERMS])


# --- the picture -------------------------------------------------------------------------------------------------


def test_a_picture_from_a_photo(tmp_path):  # [DT-P15]
    rd = _run(tmp_path, [clip(1), photo(2)], picture="M2")
    assert _check(rd, _picture(rd)) == ([], ["The picture comes from a photo: check what the photo shows."])


def test_a_picture_from_a_video_frame(tmp_path):
    rd = _run(tmp_path, [clip(1), photo(2)], picture="M1")
    assert _check(rd, _picture(rd)) == ([], [])


def test_no_picture_or_no_photo_is_nothing_to_look_at(tmp_path):
    rd = _run(tmp_path, [clip(1), photo(2)], picture="M2")
    assert _check(rd) == ([], [])
    assert _check(rd, [{"role": "video", "path": str(rd / "youtube-upload" / "short.mp4")}]) == ([], [])
    other = _run(tmp_path / "other", [clip(1)])
    assert _check(other, _picture(other)) == ([], [])


def test_a_picture_of_unknown_origin_may_be_a_photo(tmp_path):
    rd = _run(tmp_path, [clip(1), photo(2)])
    assert _check(rd, _picture(rd))[1] == ["The picture may come from a photo: check what the photo shows."]


def test_an_edited_picture_names_its_frame(tmp_path):
    """The frame the owner took is not the run's choice, and another frame is another warning."""
    rd = _run(tmp_path, [clip(1), photo(2)], picture="M1")
    assert _check(rd, _picture(rd, edit={"frame": "frame_01.jpg"}))[1] == [
        "The picture (frame_01.jpg) may come from a photo: check what the photo shows."]
    only = _run(tmp_path / "only", [photo(1), photo(2)], picture="M1")
    assert _check(only, _picture(only, edit={"frame": "frame_01.jpg"}))[1] == [
        "The picture (frame_01.jpg) comes from a photo: check what the photo shows."]


def test_photos_beside_the_owners_video(tmp_path):
    rd = _run(tmp_path, [photo(1)], video(), picture="V0")
    assert _check(rd, _picture(rd)) == ([], [])
    assert "may come from a photo" in _check(rd, _picture(rd, edit={"frame": "frame_01.jpg"}))[1][0]


# --- links: refused ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("text", [PAGE, f"[here]({PAGE})", "example.invalid/a/invented-1", f"{PAGE}/", f"{PAGE}?from=x", f"{PAGE}#top",
                                  "HTTP://EXAMPLE.INVALID/A/INVENTED-1", "https://example.invalid:443//a/invented%2D1",
                                  "https%3A%2F%2Fexample.invalid%2Fa%2Finvented-1", "example&#46;invalid/a/invented-1",
                                  r"example\.invalid/a/invented\-1", "exam\u200bple.invalid/a/invented-1"])
def test_a_link_to_the_activity_page(tmp_path, text):  # [DT-P16]
    assert _check(_run(tmp_path, pages=[PAGE]), body=text) == (["body: has a link to the activity's page: remove it"], [])


@pytest.mark.parametrize("text", ["https://example.invalid/a/invented-12", "https://example.invalid/a", "https://notexample.invalid/a/invented-1"])
def test_another_page_is_not_the_activity_page(tmp_path, text):
    assert _check(_run(tmp_path, pages=[PAGE]), body=text) == ([], [])


def test_page_addresses_of_every_shape(tmp_path):
    rd = _run(tmp_path, pages=["https://example.invalid/show?id=7", "/a/relative", " ", "https://[broken", "https://münze.invalid/p"])
    for text in ("https://example.invalid/show?id=7", "https://example.invalid/show/?id=7", "see /a/relative", "https://[broken",
                 "xn--mnze-0ra.invalid/p", "https://MÜNZE.invalid/p"):
        assert _check(rd, body=text)[0] == ["body: has a link to the activity's page: remove it"], text
    assert _check(rd, body="https://example.invalid/show?id=71") == ([], [])


@pytest.mark.parametrize("text", ["https://navigation.invalid/x", "navigation.invalid", "https://www.Navigation.invalid:8443",
                                  "https://someone@navigation.invalid/"])
def test_a_link_to_the_service(tmp_path, monkeypatch, text):  # [DT-P16]
    rd = _run(tmp_path)
    assert _check(rd, tags=["a", text]) == ([], [])  # not configured: there is no host to look for
    monkeypatch.setenv("NAVIGATION_API_URL", "https://navigation.invalid:8443/base")
    blocks, _ = _check(rd, tags=["a", text])
    assert blocks == ["tags: has a link to the activity service: remove it"]
    assert _check(rd, body="mynavigation.invalid") == ([], [])


def test_the_service_of_the_runs_own_profile(tmp_path):  # [DT-P16]
    rd = _run(tmp_path)
    record = json.loads((rd / "run.json").read_text())
    (tmp_path / ".env.sandbox").write_text("NAVIGATION_API_URL=https://sandbox.invalid\n")
    assert _check(rd, body="sandbox.invalid")[0] == []
    (rd / "run.json").write_text(json.dumps({**record, "profile": "sandbox"}))
    assert _check(rd, body="sandbox.invalid")[0] == ["body: has a link to the activity service: remove it"]


def test_links_that_cannot_be_checked_are_refused(tmp_path):  # [DT-P16]
    rd = _run(tmp_path)
    (rd / "activity" / "inputs.json").write_text("{broken")
    assert _check(rd) == ([privacy.UNREADABLE], [])


# --- files: refused ----------------------------------------------------------------------------------------------


def _asset(path: Any, role: str = "video") -> list[dict]:
    return [{"role": role, "path": path}]


def test_files_outside_the_run(tmp_path):  # [DT-P16]
    rd = _run(tmp_path)
    (rd / "wordpress-draft" / "link.jpg").symlink_to(tmp_path / "elsewhere.jpg")
    refused = ["video: is not one of this run's own files, so it is not published"]
    for path in (tmp_path / "elsewhere.mp4", rd / "activity" / "media" / "M1.mp4", rd / "activity" / "selection.json",
                 rd / "wordpress-draft" / ".." / "run.json", rd / "wordpress-draft" / "link.jpg", rd.parent / "wordpress-draft-2"):
        assert _check(rd, _asset(str(path)))[0] == refused, path
    for path in (None, "", 7):
        assert _check(rd, _asset(path))[0] == refused
    assert _check(rd, ["text"])[0] == ["a file: is not one of this run's own files, so it is not published"]


def test_the_runs_own_files(tmp_path, monkeypatch):
    rd = _run(tmp_path)
    assert _check(rd, _asset(str(rd / "youtube-upload" / "short.mp4")) + _asset(str(rd / "wordpress-draft" / "a" / "b.jpg"))) == ([], [])
    monkeypatch.setattr(runtime, "PROJECT_ROOT", tmp_path)
    record = json.loads((rd / "run.json").read_text())
    (rd / "run.json").write_text(json.dumps({**record, "input": {"kind": "video", "path": "in/v.mp4"}}))
    assert _check(rd, _asset(str(tmp_path / "in" / "v.mp4"))) == ([], [])
    assert _check(rd, _asset(str(rd.parent / "source" / "v.mp4"))) == ([], [])
    assert _check(rd, _asset(str(tmp_path / "in" / "w.mp4")))[0] != []
    for source in (None, {"kind": "video", "path": None}):
        (rd / "run.json").write_text(json.dumps({**record, "input": source}))
        assert _check(rd, _asset(str(tmp_path / "in" / "v.mp4")))[0] != []


def test_odd_field_values_are_read_or_ignored(tmp_path):
    rd = _run(tmp_path, terms=["Brannoc"])
    assert _check(rd, body=None, count=7, more={"deep": ["Brannoc"]})[1] == ["more: contains a private name, “Brannoc”."]

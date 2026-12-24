"""Unfetchable research rows: the real error is logged, the run goes on, and the row is retired on the third day."""
from __future__ import annotations

import ast
import json
import re
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from daily_brief_harness import DAY1, DAY2, DAY3, DAY4, World  # noqa: E402
from pipeline.summarize_daily import brief_writer, fetcher  # noqa: E402
from pipeline.summarize_daily.clusterer import Cluster  # noqa: E402
from pipeline.summarize_daily.fetch_attempts import FetchAttempts  # noqa: E402
from pipeline.summarize_daily.fetcher import FetchError  # noqa: E402

BAD = "https://bad.invalid/paper"
GOOD = "https://example.com/good"


@pytest.fixture
def world(monkeypatch, tmp_path):
    w = World(monkeypatch, tmp_path)
    w.sources[BAD] = FetchError("html http-status 403")
    return w


def test_a_row_is_retired_on_the_third_day_and_not_before(world, capsys):
    world.add("bad", BAD)
    for day, count in ((DAY1, 1), (DAY1, 1), (DAY1, 1), (DAY2, 2), (DAY2, 2)):
        assert world.run(day) == 0
        assert world.pages["bad"]["Reachable"] == "yes"
        assert f"attempt {count} of 3" in capsys.readouterr().out

    assert world.run(DAY3) == 0
    row = world.pages["bad"]
    assert row["Reachable"] == "no" and row["Status"] == "To Read/Listen"
    reason = row["Reachability Reason"]
    assert "2026-01-03" in reason and "3 failed attempts" in reason and "html http-status 403" in reason
    assert "retired after 3 failed attempts" in capsys.readouterr().out
    assert "ABORTED" in world.messages[-1]
    assert "html http-status 403" in world.messages[-1] and "retired after 3 failed attempts" in world.messages[-1]
    assert json.loads(world.attempts_file.read_text()) == {}

    fetches = len(world.fetched)
    assert world.run(DAY4) == 0
    assert len(world.fetched) == fetches

    row["Reachable"] = "yes"  # the owner requeues it: a fresh count
    assert world.run(DAY4) == 0
    assert row["Reachable"] == "yes" and "attempt 1 of 3" in capsys.readouterr().out


def test_unfetchable_rows_use_up_neither_a_brief_nor_their_theme(world, capsys):
    for i in range(3):
        world.add(f"bad{i}", BAD)
    world.add("same-theme", GOOD)
    assert world.run(DAY1, "--count", "1") == 0
    assert world.pages["same-theme"]["Status"] == "Summarized"
    assert all(world.pages[f"bad{i}"]["Status"] == "To Read/Listen" for i in range(3))
    assert "Done — 1/1 brief(s)" in capsys.readouterr().out


def test_failing_alternative_falls_back_to_the_source_url(world):
    world.add("row", GOOD, alt=BAD)
    assert world.run(DAY1) == 0
    assert world.fetched == [BAD, GOOD]
    assert world.pages["row"]["Status"] == "Summarized"
    deep_dive = next((world.root / "briefs" / "theme-a").glob("*/deep-dive.md")).read_text()
    assert GOOD in deep_dive and BAD not in deep_dive
    assert not world.attempts_file.exists()


def test_a_row_fails_only_with_every_source_and_keeps_every_error(world):
    other = "https://other.invalid/x"
    world.sources[other] = httpx.ConnectError("name not known")
    world.add("row", BAD, alt=other)
    world.run(DAY1)
    error = json.loads(world.attempts_file.read_text())["row"]["error"]
    assert "ConnectError: name not known" in error and "FetchError: html http-status 403" in error


def test_failed_row_next_to_a_good_one_is_counted_and_only_the_good_one_is_summarized(world):
    world.add("bad", BAD)
    world.add("good", GOOD)
    for day in (DAY1, DAY2, DAY3):
        world.pages["good"]["Status"] = "To Read/Listen"
        assert world.run(day) == 0
        assert world.pages["good"]["Status"] == "Summarized"
    assert world.pages["bad"]["Status"] == "To Read/Listen"
    assert world.pages["bad"]["Reachable"] == "no"
    assert "retired after 3 failed attempts" in world.messages[-1]


def test_rows_with_the_same_url_as_a_failed_row_are_matched_by_page_id(world):
    # Two rows share the failing URL; one has another source that works.
    world.add("only-bad", BAD)
    world.add("has-other", GOOD, alt=BAD)
    world.run(DAY1)
    assert world.pages["has-other"]["Status"] == "Summarized"
    assert world.pages["only-bad"]["Status"] == "To Read/Listen"


def test_a_success_clears_the_count(world):
    world.add("row", BAD)
    world.run(DAY1)
    world.run(DAY2)
    text = world.sources.pop(BAD)
    world.llm = lambda **kw: (_ for _ in ()).throw(RuntimeError("overloaded"))  # fetched, so cleared even now
    world.run(DAY3)
    world.sources[BAD] = text
    (world.root / "briefs" / ".cache" / f"{brief_writer._slug_for_source(BAD)}.txt").unlink()
    world.run(DAY4)
    assert json.loads(world.attempts_file.read_text())["row"]["days"] == ["2026-01-04"]


def test_failed_retirement_write_keeps_the_count_and_is_retried_without_a_fetch(world, capsys):
    world.add("bad", BAD)
    world.run(DAY1)
    world.run(DAY2)
    world.notion_error = RuntimeError("notion is down")
    assert world.run(DAY3) == 0
    assert "notion is down" in capsys.readouterr().out
    assert "the next run retries" in world.messages[-1]
    fetches = len(world.fetched)
    assert world.run(DAY3) == 0  # still down
    assert world.pages["bad"]["Reachable"] == "yes"
    world.notion_error = None
    assert world.run(DAY4) == 0
    assert len(world.fetched) == fetches
    assert world.pages["bad"]["Reachable"] == "no"
    assert "html http-status 403" in world.pages["bad"]["Reachability Reason"]


def test_a_retirement_that_reached_notion_despite_an_error_leaves_no_old_count(world):
    world.add("bad", BAD)
    world.run(DAY1)
    world.run(DAY2)
    world.notion_error = httpx.ReadTimeout("no answer")
    world.run(DAY3)
    world.notion_error = None
    world.pages["bad"]["Reachable"] = "no"
    world.run(DAY4)
    world.pages["bad"]["Reachable"] = "yes"
    world.run(DAY4)
    assert world.pages["bad"]["Reachable"] == "yes"


@pytest.mark.parametrize("content", ["{not json", "[]", '{"bad": 3}', '{"bad": {"days": ["yesterday"]}}'])
def test_a_corrupt_count_file_counts_from_zero(world, capsys, content):
    world.attempts_file.parent.mkdir(parents=True)
    world.attempts_file.write_text(content)
    world.add("bad", BAD)
    assert world.run(DAY1) == 0
    out = capsys.readouterr().out
    assert "daily-brief-fetch-attempts.json unreadable" in out and "attempt 1 of 3" in out


def test_an_unwritable_count_file_does_not_fail_the_run(tmp_path, capsys):
    (tmp_path / "file").write_text("")
    attempts = FetchAttempts(tmp_path / "file" / "counts.json", date(2026, 1, 1))
    assert attempts.record_failure("row", "error") == 1
    assert "not saved" in capsys.readouterr().out


@pytest.mark.parametrize("url, fetcher_name", [
    ("https://example.com/page", "html"), ("https://example.com/a.PDF", "pdf"), ("https://arxiv.org/pdf/1", "pdf"),
    ("https://www.youtube.com/watch?v=x", "youtube"), ("file:///no/such/file.txt", "local"), ("books/x.txt", "local"),
    ("https://[malformed", "html"),
])
def test_the_log_line_has_error_type_message_fetcher_kind_and_url(world, capsys, url, fetcher_name):
    world.sources[url] = httpx.ConnectTimeout("timed out\nafter 30 s")
    world.add("row", url)
    assert world.run(DAY1) == 0
    line = next(x for x in capsys.readouterr().out.splitlines() if x.startswith("!! Fetch failed"))
    assert line == f"!! Fetch failed: ConnectTimeout: timed out after 30 s | fetcher={fetcher_name} | kind=Paper | {url}"


def test_the_log_carries_no_credentials(world, capsys):
    url = "https://user:hunter2@example.com/a?id=7&access_token=s3cret"
    world.sources[url] = httpx.HTTPError(f"cannot open {url}")
    world.add("row", url)
    world.run(DAY1)
    out = capsys.readouterr().out
    assert "hunter2" not in out and "s3cret" not in out and "id=7" in out
    assert "s3cret" not in world.attempts_file.read_text()


def test_a_row_without_any_url_is_a_failed_row(world, capsys):
    world.add("row")
    assert world.run(DAY1) == 0
    assert "the row has no source URL" in capsys.readouterr().out


def test_zero_briefs_with_an_llm_crash_exits_non_zero(world):
    world.add("bad", BAD, theme="theme-b")
    world.add("good", GOOD)
    world.llm = lambda **kw: (_ for _ in ()).throw(RuntimeError("overloaded"))
    assert world.run(DAY1) == 1
    assert "RuntimeError: overloaded" in world.messages[-1]


def test_one_brief_next_to_a_crash_exits_zero(world):
    def llm(**kw):
        if "crash me" in kw["user_message"]:
            raise RuntimeError("overloaded")
        return {"text": "stub", "cost_usd": 0.01}

    world.llm = llm
    world.sources["https://example.com/crash"] = "crash me"
    world.add("crash", "https://example.com/crash", theme="theme-b")
    world.add("good", GOOD)
    assert world.run(DAY1) == 0


def test_a_queue_that_cannot_be_loaded_fails_the_run(world, monkeypatch):
    monkeypatch.setattr("pipeline.summarize_daily.clusterer.query_research_tasks",
                        lambda **_: (_ for _ in ()).throw(httpx.ConnectError("no network")))
    with pytest.raises(httpx.ConnectError):
        world.run(DAY1)


@pytest.mark.parametrize("attribute, url, package", [
    ("PdfReader", "https://example.com/a.pdf", "pypdf"),
    ("YouTubeTranscriptApi", "https://youtu.be/abc", "youtube-transcript-api"),
    ("trafilatura", "https://example.com/a", "trafilatura"),
])
def test_missing_package_is_named_and_ends_in_the_retirement_reason(
        world, monkeypatch, tmp_path, capsys, attribute, url, package):
    monkeypatch.setattr(fetcher, attribute, None)
    monkeypatch.setattr(fetcher, "CACHE_DIR", tmp_path / "fetch-cache")
    monkeypatch.setattr(brief_writer, "fetch_url", fetcher.fetch)
    world.add("row", url)
    for day in (DAY1, DAY2, DAY3):
        assert world.run(day) == 0
    assert f"FetchError: package {package} is not installed | " in capsys.readouterr().out
    assert f"package {package} is not installed" in world.pages["row"]["Reachability Reason"]


@pytest.mark.parametrize("attribute, magic, binary", [
    ("_PDFTOTEXT", b"%PDF-1.7", "pdftotext"), ("_EBOOK_CONVERT", b"PK\x03\x04", "ebook-convert"),
])
def test_missing_binary_is_named(monkeypatch, tmp_path, attribute, magic, binary):
    monkeypatch.setattr(fetcher, attribute, None)
    (tmp_path / "book").write_bytes(magic)
    with pytest.raises(FetchError, match=f"binary {binary} is not installed"):
        fetcher._fetch_local(str(tmp_path / "book"))


def test_pdf_parse_error_is_a_failed_source(monkeypatch, tmp_path):
    class PdfReadError(Exception):
        pass

    def reader(_):
        raise PdfReadError("EOF marker not found")

    monkeypatch.setattr(fetcher, "PdfReader", reader)
    monkeypatch.setattr(fetcher, "CACHE_DIR", tmp_path / "a")
    monkeypatch.setattr(brief_writer, "CACHE_DIR", tmp_path / "b")
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=b"<html>"))
    client = httpx.Client(transport=transport)
    monkeypatch.setattr(brief_writer, "fetch_url", lambda url: fetcher.fetch(url, client=client))
    row = {"page_id": "p", "source_url": "https://example.com/a.pdf"}
    _, skipped = brief_writer.cluster_to_v2_dict(Cluster("t", "a", "v", [row]))
    assert skipped[0]["error"] == "PdfReadError: EOF marker not found"


@pytest.mark.parametrize("pages", [[], ["", None, ""], ["\n"] * 300, ["page 1"]])
def test_a_scanned_pdf_falls_back_to_the_source_url_and_is_counted_without_one(
        world, monkeypatch, tmp_path, capsys, pages):
    scanned = "https://example.com/scanned.pdf"
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b"%PDF")))
    monkeypatch.setattr(fetcher, "PdfReader", lambda _: SimpleNamespace(
        pages=[SimpleNamespace(extract_text=lambda text=text: text) for text in pages]))
    monkeypatch.setattr(fetcher, "CACHE_DIR", tmp_path / "fetch-cache")
    monkeypatch.setattr(brief_writer, "fetch_url",
                        lambda url: fetcher.fetch(url, client=client) if url == scanned else world._fetch(url))
    world.add("fallback", GOOD, alt=scanned)
    world.add("scan-only", scanned)
    for day in (DAY1, DAY2, DAY3):
        world.pages["fallback"]["Status"] = "To Read/Listen"
        assert world.run(day) == 0
        assert world.pages["fallback"]["Status"] == "Summarized"
    assert "FetchError: pypdf thin-extract: " in capsys.readouterr().out
    assert world.pages["scan-only"]["Status"] == "To Read/Listen"
    assert world.pages["scan-only"]["Reachable"] == "no"
    assert not list((tmp_path / "fetch-cache").iterdir())


def test_blank_local_text_fails_and_short_text_is_kept(monkeypatch, tmp_path):
    monkeypatch.setattr(fetcher, "CACHE_DIR", tmp_path / "cache")
    (tmp_path / "blank.txt").write_text(" \n\f\n")
    (tmp_path / "short.txt").write_text("a short poem")
    with pytest.raises(FetchError, match="no text"):
        fetcher.fetch(str(tmp_path / "blank.txt"))
    assert fetcher.fetch(str(tmp_path / "short.txt")) == "a short poem"


def test_blank_cache_entries_of_older_runs_are_fetched_again(monkeypatch, tmp_path):
    monkeypatch.setattr(fetcher, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(brief_writer, "CACHE_DIR", tmp_path / "cache")
    (tmp_path / "cache").mkdir()
    source = tmp_path / "source.txt"
    source.write_text("real text")
    slug = brief_writer._slug_for_source(str(source))
    for blank in (tmp_path / "cache" / f"{slug}.txt", fetcher._cache_path(str(source))):
        blank.write_text("\n\n\n")
    brief_writer._ensure_source_cached(str(source))
    assert (tmp_path / "cache" / f"{slug}.txt").read_text() == "real text"


# Import names whose pip name differs by more than case; every other import is its own pip name.
PIP_NAMES = {"youtube_transcript_api": "youtube-transcript-api", "dotenv": "python-dotenv"}


def test_every_third_party_import_of_the_daily_brief_is_in_the_requirements():
    imported = set()
    for path in (ROOT / "pipeline" / "summarize_daily").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                imported |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and not node.level:
                imported.add(node.module.split(".")[0])
    third_party = imported - set(sys.stdlib_module_names) - {"pipeline"}
    assert {"httpx", "pypdf", "trafilatura", "youtube_transcript_api"} <= third_party
    requirements = {re.split(r"[^\w.-]", line)[0].lower()
                    for line in (ROOT / "pipeline" / "requirements.txt").read_text().splitlines()}
    assert {PIP_NAMES.get(name, name).lower() for name in third_party} <= requirements

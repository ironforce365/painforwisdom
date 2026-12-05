"""`python -m pipeline.post_override`: accept a writer output the non-post guard rejected, after a false positive.

Per run, explicit, logged, and honoured only for the exact accepted text by every later non-post check: the writer
on Retry, bv_wordpress, the blog and WordPress package build, validate_fields and run_target. Synthetic text only;
call_llm is stubbed, no LLM call.
"""
from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

# pipeline.graph reads CHECKPOINT_DB_PATH at import time.
os.environ.setdefault("CHECKPOINT_DB_PATH", str(Path(tempfile.mkdtemp()) / "checkpoints.db"))

from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402

import pipeline.publish as publish  # noqa: E402
from pipeline import graph as pgraph  # noqa: E402
from pipeline import post_override, publishing_config, retry, run  # noqa: E402
from pipeline.nodes.validators import summarizer  # noqa: E402
from pipeline.nodes.validators.branch_wordpress import POST_CHECK, node_bv_wordpress  # noqa: E402
from pipeline.nodes.validators.summarizer import node_summarizer  # noqa: E402
from pipeline.nodes.wordpress_draft import node_wordpress_draft  # noqa: E402
from pipeline.nodes.writer import WriterOutputError, node_writer  # noqa: E402
from pipeline.publish import package, run_target  # noqa: E402
from pipeline.state import State  # noqa: E402

AI_REFUSAL = "As an AI language model, I am sorry, but I cannot write this post."
POST_BODY = (
    "The alarm went off at five and the street was still dark. I tied my shoes on the porch and felt the cold in "
    "my fingers before I felt it in my legs. The first mile was stiff, the second loosened, and by the third I "
    "had stopped arguing with myself. That is the whole trick most mornings: **start before the debate does.** "
    "My knee complained on the hill near the school, the same complaint it makes every week. I listened, eased "
    "off, and kept going. Some days the win is not the pace. **It is that I showed up.**"
)
REASON = "synthetic false positive: the opener quotes a chatbot, the rest is the post"


def _post(body: str, shape: str = "reflection") -> str:
    return (
        f"---\n**Title:** mile nineteen\n\n**Shape:** {shape}\n\n*11/18/26*\n*[YOUTUBE_SHORT_URL]*\n\n"
        f"{body}\n\n**Excerpt:** Showing up before the excuses wake up.\n\n---\n"
    )


FLAGGED = _post(f"{AI_REFUSAL} {POST_BODY}")  # a post the guard flags, every other writer check passes


def _llm(text):
    return {"text": text, "model": "m", "input_tokens": 1, "output_tokens": 1,
            "cache_read_tokens": 0, "cache_creation_tokens": 0, "cost_usd": 0.0}


def _state(rd: Path) -> dict:
    return {"extraction_report": "r", "transcript_text": "t", "video_date": "2026-11-18", "run_dir": str(rd)}


def _write(rd: Path, text: str) -> dict:
    with patch("pipeline.nodes.writer.call_llm", return_value=_llm(text)), \
         patch("pipeline.nodes.writer._build_cross_post_context", return_value=""):
        return node_writer(_state(rd))


def _rejected_run(tmp_path: Path, text: str = FLAGGED) -> Path:
    """A run whose writer rejected `text` (the real node), keeping rejected_output.md."""
    rd = tmp_path / "processed" / "rid" / "langgraph"
    rd.mkdir(parents=True)
    with pytest.raises(WriterOutputError):
        _write(rd, text)
    assert (rd / post_override.REJECTED).is_file() and not (rd / post_override.BLOG_POST).exists()
    return rd


def _override(rd: Path, *extra: str) -> int:
    return post_override.main(["--run-dir", str(rd), "--reason", REASON, *extra])


# --- the command ------------------------------------------------------------------------------------------------

def test_flagged_output_is_rejected_as_a_non_post(tmp_path):
    rd = tmp_path / "rd"
    rd.mkdir()
    with pytest.raises(WriterOutputError, match="writer: output is not a post: "):
        _write(rd, FLAGGED)


def test_override_writes_blog_post_the_record_and_a_log_line(tmp_path, capsys):
    rd = _rejected_run(tmp_path)
    capsys.readouterr()
    assert _override(rd, "--by", "operator-a") == 0
    out = capsys.readouterr().out
    assert out.startswith("[post-override] run rid: accepted painforwisdom-writer/rejected_output.md as the post")
    assert "non-post guard overridden by operator-a" in out and REASON in out and "pipeline.retry" in out

    blog_md = (rd / post_override.BLOG_POST).read_text()
    assert blog_md.startswith("---\n**Title:** mile nineteen") and "**Shape:**" not in blog_md and POST_BODY in blog_md
    record = json.loads((rd / post_override.RECORD).read_text())
    raw = (rd / post_override.REJECTED).read_text()
    assert record["kind"] == "non_post_override" and record["run_id"] == "rid"
    assert record["accepted_by"] == "operator-a" and record["accepted_at"] and record["reason"] == REASON
    assert record["detector_reason"].startswith("not a post: ")
    assert record["accepted_sha256"] == post_override.sha256(raw)
    assert record["blog_post_sha256"] == post_override.sha256(blog_md)
    assert record["shape"] == "reflection" and record["fingerprints"]


def test_override_defaults_to_the_login_user(tmp_path, monkeypatch):
    rd = _rejected_run(tmp_path)
    monkeypatch.setattr(post_override.getpass, "getuser", lambda: "login-user")
    assert _override(rd) == 0
    assert post_override.load(rd)["accepted_by"] == "login-user"


def test_refused_without_a_rejected_output(tmp_path, capsys):
    rd = tmp_path / "processed" / "rid" / "langgraph"
    rd.mkdir(parents=True)
    assert _override(rd) == 1
    assert "[post-override] refused: no rejected writer output" in capsys.readouterr().err
    assert not (rd / post_override.RECORD).exists() and not (rd / post_override.BLOG_POST).exists()


@pytest.mark.parametrize("text, why", [
    pytest.param(_post(f"{POST_BODY} I wrote about this in [[link:old-post]]."), "marker", id="link_marker"),
    pytest.param(_post(POST_BODY).replace("**Shape:** reflection\n\n", ""), "not flagged as a non-post",
                 id="no_shape"),
    pytest.param(_post("A short real post about the hill. **Keep walking.**"), "not flagged as a non-post",
                 id="too_short"),
])
def test_refused_when_the_rejection_was_not_a_non_post(tmp_path, capsys, text, why):
    rd = _rejected_run(tmp_path, text)
    capsys.readouterr()
    assert _override(rd) == 1
    err = capsys.readouterr().err
    assert err.startswith("[post-override] refused: ") and why in err
    assert not (rd / post_override.RECORD).exists() and not (rd / post_override.BLOG_POST).exists()


@pytest.mark.parametrize("text, why", [
    pytest.param(_post(f"{AI_REFUSAL} {POST_BODY}", shape="poem"), "no **Shape:** line", id="unknown_shape"),
    pytest.param(_post(" ".join([AI_REFUSAL] + [POST_BODY] * 5)), "outside the reflection limits", id="too_long"),
])
def test_refused_when_the_non_post_also_fails_another_check(tmp_path, capsys, text, why):
    rd = _rejected_run(tmp_path, text)
    assert _override(rd) == 1
    err = capsys.readouterr().err
    assert "also fails another writer check" in err and why in err
    assert not (rd / post_override.RECORD).exists()


def test_refused_without_a_reason(tmp_path, capsys):
    rd = _rejected_run(tmp_path)
    assert post_override.main(["--run-dir", str(rd), "--reason", "  "]) == 1
    assert "--reason is required" in capsys.readouterr().err


def test_refused_when_the_writer_already_wrote_a_post(tmp_path, capsys):
    rd = _rejected_run(tmp_path)
    _write(rd, _post(POST_BODY))  # a later attempt succeeded; the old rejected_output.md stays
    good = (rd / post_override.BLOG_POST).read_text()
    assert _override(rd) == 1
    assert "already exists and no override wrote it" in capsys.readouterr().err
    assert (rd / post_override.BLOG_POST).read_text() == good


def test_rerun_on_the_same_text_is_idempotent(tmp_path):
    rd = _rejected_run(tmp_path)
    assert _override(rd) == 0 and _override(rd) == 0
    assert post_override.load(rd)["accepted_sha256"] == post_override.sha256(FLAGGED.strip() + "\n")


# --- the run continues: Retry reruns the writer, which takes the accepted text --------------------------------

def test_writer_retry_takes_the_accepted_text_without_the_model(tmp_path, capsys):
    rd = _rejected_run(tmp_path)
    assert _override(rd) == 0
    with patch("pipeline.nodes.writer.call_llm", side_effect=AssertionError("no model call")):
        out = node_writer(_state(rd))
    assert out["blog_post_title"] == "mile nineteen" and out["blog_post_shape"] == "reflection"
    assert out["blog_post_text"] == (rd / post_override.BLOG_POST).read_text()
    assert "[writer] non-post guard overridden by " in capsys.readouterr().out
    row = json.loads((rd / "runs.jsonl").read_text().splitlines()[-1])
    assert row["stage"] == "writer" and row["non_post_override"] == post_override.RECORD
    assert row["overridden"].startswith("not a post: ")


def test_writer_ignores_the_override_when_the_kept_output_was_edited(tmp_path):
    rd = _rejected_run(tmp_path)
    assert _override(rd) == 0
    kept = rd / post_override.REJECTED
    kept.write_text(kept.read_text().replace("the street was still dark", "the street was dark"))
    with pytest.raises(WriterOutputError, match="not a post"):
        _write(rd, FLAGGED)  # the model runs again, and the guard applies again


class _Saver:
    class conn:  # noqa: N801
        @staticmethod
        def close():
            pass


def _graph():
    """extract (stub) -> writer (real, LLM stubbed) -> notion (stub) -> bv_wordpress (real) -> summarizer."""
    g = StateGraph(State)
    g.add_node("extract", pgraph._instrumented("extract", lambda s: {"extraction_report": "r"}))
    g.add_node("writer", pgraph._instrumented("writer", node_writer))
    g.add_node("notion_blog", lambda s: {"notion_blog_url": "https://www.notion.so/foo-abc123",
                                         "wordpress_skipped": True, "wordpress_skip_reason": "manual",
                                         "image_extraction_failed": True})
    g.add_node("bv_wordpress", node_bv_wordpress)
    g.add_node("summarizer", lambda s: {"validator_verdict": s["branch_verdict_wordpress"]})
    for a, b in [(START, "extract"), ("extract", "writer"), ("writer", "notion_blog"), ("notion_blog", "bv_wordpress"),
                 ("bv_wordpress", "summarizer"), ("summarizer", END)]:
        g.add_edge(a, b)
    return g.compile(checkpointer=InMemorySaver())


def test_failed_run_continues_to_pass_with_retry_after_the_override(tmp_path, monkeypatch):
    graph = _graph()
    monkeypatch.setattr(run, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(run, "telegram_send", lambda msg: 0)
    monkeypatch.setattr(retry, "telegram_send", lambda msg: 0)
    monkeypatch.setattr(run, "build_graph", lambda start_at: (graph, _Saver))
    transcript = tmp_path / "transcript_2026-11-18.txt"
    transcript.write_text("synthetic transcript")
    args = argparse.Namespace(
        from_transcript=str(transcript), language=None, profile="sandbox", run_suffix="langgraph",
        auto_approve=True, telegram_on_error=False, reminder_interval=1, target_seconds=600,
        processed_root=tmp_path / "processed", dry_run=False, no_archive=True,
    )
    rd = tmp_path / "processed" / "rid" / "langgraph"
    with patch("pipeline.nodes.writer.call_llm", return_value=_llm(FLAGGED)), \
         patch("pipeline.nodes.writer._build_cross_post_context", return_value=""), \
         pytest.raises(WriterOutputError):
        run._process_one_video(args, "rid")
    assert json.loads((rd / "run.json").read_text())["status"] == "failed"

    assert _override(rd) == 0
    with patch("pipeline.nodes.writer.call_llm", side_effect=AssertionError("no model call")), \
         patch("pipeline.nodes.validators.branch_wordpress.fetch_page_blocks", return_value=[{"x": 1}]):
        assert retry._retry_one(graph, "rid", video=None, args=args) == 0
    rec = json.loads((rd / "run.json").read_text())
    assert rec["status"] == "done" and rec["verdict"] == "PASS"
    findings = graph.get_state({"configurable": {"thread_id": "rid"}}).values["branch_findings_wordpress"]
    post_check = next(f for f in findings if f["name"] == "blog_post.md is a post")
    assert post_check["ok"] and post_check["detail"].startswith("non-post guard overridden by ")


# --- bv_wordpress ------------------------------------------------------------------------------------------------

def _bv(rd: Path) -> dict:
    with patch("pipeline.nodes.validators.branch_wordpress.fetch_page_blocks", return_value=[{"x": 1}]):
        return node_bv_wordpress({
            "run_dir": str(rd), "blog_post_path": str(rd / post_override.BLOG_POST),
            "notion_blog_url": "https://www.notion.so/foo-abc123",
            "wordpress_skipped": True, "wordpress_skip_reason": "manual", "image_extraction_failed": True,
        })


def test_bv_wordpress_honours_the_override_only_for_the_accepted_text(tmp_path):
    rd = _rejected_run(tmp_path)
    assert _override(rd) == 0
    assert _bv(rd)["branch_verdict_wordpress"] == "PASS"
    bp = rd / post_override.BLOG_POST
    bp.write_text(bp.read_text().replace("I tied my shoes", "I laced my shoes"))
    out = _bv(rd)
    assert out["branch_verdict_wordpress"] == "FAIL"
    failed = [f for f in out["branch_findings_wordpress"] if not f["ok"]]
    assert [f["name"] for f in failed] == ["blog_post.md is a post"] and failed[0]["detail"].startswith("not a post: ")


def test_bv_wordpress_without_a_record_still_fails(tmp_path):
    rd = tmp_path / "rd"
    (rd / "painforwisdom-writer").mkdir(parents=True)
    (rd / post_override.BLOG_POST).write_text(FLAGGED.replace("**Shape:** reflection\n\n", ""))
    assert _bv(rd)["branch_verdict_wordpress"] == "FAIL"


# --- run summary and notification ------------------------------------------------------------------------------

def _summary_state(rd: Path, wp_findings: list, wp_verdict: str) -> dict:
    return {
        "run_id": "rid", "run_dir": str(rd), "transcript_path": "/x/transcript_2026-11-18.txt",
        "video_date": "2026-11-18", "content_quality": "Strong", "vault_entry_slug": "mile-nineteen",
        "blog_post_title": "mile nineteen", "blog_post_path": str(rd / post_override.BLOG_POST),
        "notion_blog_url": "https://www.notion.so/foo-abc123", "notion_task_count": 0, "research_csv_path": "",
        "wordpress_skipped": True, "wordpress_skip_reason": "manual", "image_extraction_failed": True,
        "youtube_skipped": True, "youtube_skip_reason": "dormant",
        "branch_validations_done": ["research", "wordpress", "youtube"],
        "pre_findings": [], "pre_verdict": "PASS", "branch_findings_research": [], "branch_verdict_research": "PASS",
        "branch_findings_youtube": [], "branch_verdict_youtube": "PASS",
        "branch_findings_wordpress": wp_findings, "branch_verdict_wordpress": wp_verdict,
    }


def _run_summarizer(state: dict, sent: list) -> dict:
    with patch("pipeline.nodes.validators.summarizer.telegram_send", side_effect=lambda text: sent.append(text) or 0):
        return node_summarizer(state)


def _summarize(rd: Path, sent: list) -> str:
    """bv_wordpress (real) on the run, the other branches passing, then the summarizer (Telegram stubbed)."""
    bv = _bv(rd)
    out = _run_summarizer(_summary_state(rd, bv["branch_findings_wordpress"], bv["branch_verdict_wordpress"]), sent)
    assert out["validator_verdict"] == "PASS"
    return Path(out["pipeline_summary_path"]).read_text()


def _writer_line(text: str) -> str:
    return next(line for line in text.splitlines() if line.startswith("Stage 3 — blog writer:"))


def test_the_override_shows_in_the_run_summary_and_the_notification(tmp_path):
    rd = _rejected_run(tmp_path)
    assert _override(rd, "--by", "operator") == 0
    sent: list = []
    summary = _summarize(rd, sent)
    record = post_override.load(rd)
    expected = f"Stage 3 — blog writer:       ✓ blog_post.md ('mile nineteen') — {post_override.note(record)}"
    assert _writer_line(summary) == expected
    assert len(sent) == 1 and _writer_line(sent[0]) == expected
    assert summary.startswith("🎉 Pipeline PASS") and sent[0].startswith("🎉 Pipeline PASS")
    assert "Audit findings" not in sent[0]  # a passing finding, not a failure: no new status
    assert "non-post guard overridden by operator at " in expected and f"reason: {REASON}" in expected


def test_a_run_without_an_override_has_the_same_summary_as_before(tmp_path):
    rd = tmp_path / "rd"
    (rd / "painforwisdom-writer").mkdir(parents=True)
    (rd / post_override.BLOG_POST).write_text(_post(POST_BODY))
    sent: list = []
    summary = _summarize(rd, sent)
    expected = "Stage 3 — blog writer:       ✓ blog_post.md ('mile nineteen')"
    assert _writer_line(summary) == expected and _writer_line(sent[0]) == expected
    assert "overridden" not in summary and "overridden" not in sent[0]


def test_the_headline_marks_an_override(tmp_path):
    rd = _rejected_run(tmp_path)
    assert _override(rd, "--by", "operator") == 0
    sent: list = []
    summary = _summarize(rd, sent)
    headline = "🎉 Pipeline PASS (override) — transcript_2026-11-18"
    assert summary.splitlines()[0] == headline and sent[0].splitlines()[0] == headline


def test_the_headline_without_an_override_is_unchanged(tmp_path):
    rd = tmp_path / "rd"
    (rd / "painforwisdom-writer").mkdir(parents=True)
    (rd / post_override.BLOG_POST).write_text(_post(POST_BODY))
    sent: list = []
    summary = _summarize(rd, sent)
    headline = "🎉 Pipeline PASS — transcript_2026-11-18"
    assert summary.splitlines()[0] == headline and sent[0].splitlines()[0] == headline


LONG_REASON = "synthetic false positive: " + "the opener quotes a chatbot and the rest is the post, " * 6


def test_a_long_override_reason_is_capped_in_the_summary_and_the_notification(tmp_path):
    rd = _rejected_run(tmp_path)
    assert post_override.main(["--run-dir", str(rd), "--reason", LONG_REASON, "--by", "operator"]) == 0
    sent: list = []
    summary = _summarize(rd, sent)
    record = post_override.load(rd)
    full = " ".join(LONG_REASON.split())
    assert record["reason"] == full and len(full) > summarizer.REASON_LIMIT  # the record keeps it all
    capped = full[: summarizer.REASON_LIMIT - 1].rstrip() + "…"
    for text in (summary, sent[0]):
        line = _writer_line(text)
        assert line.endswith(f"; reason: {capped}") and full not in line
    audit = (rd / "validator" / "audit_report.md").read_text()
    assert f"reason: {full}" in audit  # the run record keeps the full reason


def _failed_post_check(rd: Path, detail: str, sent: list) -> dict:
    findings = [{"name": POST_CHECK, "ok": False, "detail": detail, "severity": "core"}]
    out = _run_summarizer(_summary_state(rd, findings, "FAIL"), sent)
    assert out["validator_verdict"] == "FAIL"
    return out


def test_a_long_non_post_reason_is_capped_in_the_notification(tmp_path):
    rd = tmp_path / "rd"
    rd.mkdir()
    detail = "not a post: refusal at the start of the body (" + repr("i cannot write this " * 12) + ")"
    assert len(detail) > summarizer.REASON_LIMIT
    sent: list = []
    _failed_post_check(rd, detail, sent)
    capped = detail[: summarizer.REASON_LIMIT - 1].rstrip() + "…"
    assert f"  ✗ {POST_CHECK} — {capped}" in sent[0].splitlines() and detail not in sent[0]
    assert len(capped) == summarizer.REASON_LIMIT
    assert detail in (rd / "validator" / "audit_report.md").read_text()  # the run record keeps it all


def test_a_short_non_post_reason_is_shown_unchanged(tmp_path):
    rd = tmp_path / "rd"
    rd.mkdir()
    detail = "not a post: empty body"
    sent: list = []
    _failed_post_check(rd, detail, sent)
    assert f"  ✗ {POST_CHECK} — {detail}" in sent[0].splitlines()


def test_a_short_override_reason_is_shown_unchanged(tmp_path):
    rd = _rejected_run(tmp_path)
    assert _override(rd, "--by", "operator") == 0
    sent: list = []
    line = _writer_line(_summarize(rd, sent))
    record = post_override.load(rd)
    assert line.endswith(f"{record['detector_reason']}; reason: {REASON}") and "…" not in line


@pytest.mark.parametrize("text, limit, expected", [
    pytest.param("short", 160, "short", id="fits"),
    pytest.param("x" * 160, 160, "x" * 160, id="exactly_the_limit"),
    pytest.param("x" * 161, 160, "x" * 159 + "…", id="one_over"),
    pytest.param("ab cd", 4, "ab…", id="no_space_before_the_ellipsis"),
    pytest.param("x" * 500, None, "x" * 500, id="no_limit"),
])
def test_clip(text, limit, expected):
    assert post_override.clip(text, limit) == expected


# --- package build, validate_fields, run_target ------------------------------------------------------------------

@pytest.fixture
def manual(tmp_path, monkeypatch):
    cfg = json.loads(publishing_config.CONFIG_PATH.read_text())
    cfg["blog"]["mode"], cfg["wordpress"]["mode"] = "manual", "manual"  # manual: no WordPress API call
    path = tmp_path / "publishing.json"
    path.write_text(json.dumps(cfg))
    monkeypatch.setattr(publishing_config, "CONFIG_PATH", path)
    monkeypatch.setenv("PIPELINE_PROFILE", "prod")


def _packaged(tmp_path: Path, *, override: bool = True) -> Path:
    """A rejected run, overridden (or not), continued through the writer and wordpress_draft."""
    rd = _rejected_run(tmp_path)
    if override:
        assert _override(rd) == 0
        out = node_writer(_state(rd))
    else:  # the same text as blog_post.md, reached without an override
        from pipeline.nodes.writer import _parse_title_and_body, _strip_shape_line  # noqa: PLC0415
        title, body = _parse_title_and_body(_strip_shape_line(FLAGGED))
        out = {"blog_post_title": title, "blog_post_text": body, "blog_post_excerpt": "Showing up."}
    node_wordpress_draft({**out, "run_dir": str(rd), "video_date": "2026-11-18", "featured_image_path": "",
                          "youtube_url": ""})
    return rd


def test_without_an_override_the_flagged_text_gets_no_blog_package(tmp_path, manual, capsys):
    rd = _packaged(tmp_path, override=False)
    assert package.read(rd, "blog") is None
    assert "[wordpress-draft] blog package refused: body: not a post: " in capsys.readouterr().out
    assert package.non_post_errors(package.read(rd, "wordpress")["fields"])


@pytest.mark.parametrize("target", ["blog", "wordpress"])
def test_packages_of_the_accepted_text_pass_every_non_post_check(tmp_path, manual, monkeypatch, capsys, target):
    rd = _packaged(tmp_path)
    assert "[wordpress-draft] blog package: non-post guard overridden by " in capsys.readouterr().out
    pkg = package.read(rd, target)
    assert pkg["non_post_override"]["record"] == post_override.RECORD
    assert package.non_post_errors(pkg["fields"])  # the detector still flags the text itself
    assert package.non_post_errors(pkg["fields"], post_override.fingerprints(rd)) == []
    assert package.validate_fields(pkg, pkg["fields"]) == []
    monkeypatch.setitem(publish.TARGETS, target, lambda rd_, p: {"id": "1", "url": f"https://{target}.test/x/"})
    done = run_target(rd, target)
    assert done["status"] == "published" and done["error"] is None
    assert f"[publish] {target}: non-post guard overridden by " in capsys.readouterr().out


@pytest.mark.parametrize("target", ["blog", "wordpress"])
def test_an_edited_body_is_refused_again(tmp_path, manual, monkeypatch, target):
    rd = _packaged(tmp_path)
    pkg = package.read(rd, target)
    fields = {**pkg["fields"], "body": pkg["fields"]["body"].replace("I tied my shoes", "I laced my shoes")}
    errors = package.validate_fields(pkg, fields)
    assert len(errors) == 1 and errors[0].startswith("body: not a post: ")
    called = []
    monkeypatch.setitem(publish.TARGETS, target, lambda rd_, p: called.append(1) or {})
    package.write(rd, {**pkg, "fields": fields})
    done = run_target(rd, target)
    assert done["status"] == "failed" and done["error"].startswith("ValueError: body: not a post: ")
    assert called == []


def test_run_target_ignores_an_override_copy_without_the_run_record(tmp_path, manual, monkeypatch):
    """The package's copy serves the console confirm only: publishing needs the run's own record."""
    rd = _packaged(tmp_path)
    (rd / post_override.RECORD).unlink()
    pkg = package.read(rd, "blog")
    assert package.validate_fields(pkg, pkg["fields"]) == []
    monkeypatch.setitem(publish.TARGETS, "blog", lambda rd_, p: {"id": "1", "url": "https://blog.test/x/"})
    done = run_target(rd, "blog")
    assert done["status"] == "failed" and done["error"].startswith("ValueError: body: not a post: ")

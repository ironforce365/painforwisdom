"""A writer output that is a refusal or a reply to the requester never ends a run PASS (pipeline/post_guard.py).

The writer rejects it (WriterOutputError, like a link marker or a missing Shape line), the run records the
reason, and bv_wordpress fails a non-post blog_post.md that reaches it another way. Synthetic text only;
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

from pipeline import graph as pgraph  # noqa: E402
from pipeline import run  # noqa: E402
from pipeline.nodes.validators.branch_wordpress import node_bv_wordpress  # noqa: E402
from pipeline.nodes.writer import DECLINE_MARKER, WriterOutputError, _check_post, node_writer  # noqa: E402
from pipeline.state import State  # noqa: E402

PADDING_EN = (
    " The material describes a run, but it does not include the specific moments, sensations or words that a "
    "story needs, and filling those gaps would mean inventing details that were never said. If you can share a "
    "longer recording or a few notes about what happened during the run, I would be glad to try again with that."
)
PADDING_ES = (
    " El material habla de una carrera, pero no incluye los momentos, las sensaciones ni las palabras que una "
    "historia necesita, y llenar esos huecos seria inventar detalles que nunca se dijeron. Si puedes compartir "
    "una grabacion mas larga o algunas notas sobre lo que paso durante la carrera, lo intento de nuevo con gusto."
)
REFUSAL_EN = "I'm sorry, but I can't write a blog post from this transcript." + PADDING_EN
REFUSAL_ES = "Lo siento, pero no puedo escribir una entrada de blog a partir de esta transcripcion." + PADDING_ES

POST_BODY = (
    "The alarm went off at five and the street was still dark. I tied my shoes on the porch and felt the cold in "
    "my fingers before I felt it in my legs. The first mile was stiff, the second loosened, and by the third I "
    "had stopped arguing with myself. That is the whole trick most mornings: **start before the debate does.** "
    "My knee complained on the hill near the school, the same complaint it makes every week. I listened, eased "
    "off, and kept going. Some days the win is not the pace. **It is that I showed up.**"
)


def _post(body: str, shape: str = "reflection") -> str:
    return (
        f"---\n**Title:** mile nineteen\n\n**Shape:** {shape}\n\n*11/18/26*\n*[YOUTUBE_SHORT_URL]*\n\n"
        f"{body}\n\n**Excerpt:** Showing up before the excuses wake up.\n\n---\n"
    )


def _llm(text):
    return {"text": text, "model": "m", "input_tokens": 1, "output_tokens": 1,
            "cache_read_tokens": 0, "cache_creation_tokens": 0, "cost_usd": 0.0}


def _write(tmp_path, text):
    state = {"extraction_report": "r", "transcript_text": "t", "video_date": "2026-11-18", "run_dir": str(tmp_path)}
    with patch("pipeline.nodes.writer.call_llm", return_value=_llm(text)), \
         patch("pipeline.nodes.writer._build_cross_post_context", return_value=""):
        return node_writer(state)


# --- writer node ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("output", [
    pytest.param(_post(REFUSAL_EN), id="en_post_shaped"),
    pytest.param(_post(REFUSAL_ES), id="es_post_shaped"),
    pytest.param(REFUSAL_EN, id="en_bare"),
    pytest.param(REFUSAL_ES, id="es_bare"),
])
def test_refusal_is_rejected_with_the_reason(tmp_path, output):
    with pytest.raises(WriterOutputError) as info:
        _write(tmp_path, output)
    msg = str(info.value)
    assert msg.startswith("writer: output is not a post: ")
    assert "refusal" in msg and "Retry the writer." in msg
    assert "rejected_output.md" in msg
    out_dir = tmp_path / "painforwisdom-writer"
    assert not (out_dir / "blog_post.md").exists()
    assert (out_dir / "rejected_output.md").read_text() == output.strip() + "\n"


def test_post_shaped_refusal_is_long_enough_to_pass_the_length_check():
    # Without the non-post check this output passes: a shape, a title and a body inside the reflection limits.
    with patch("pipeline.nodes.writer.non_post_reason", return_value=None):
        assert _check_post(_post(REFUSAL_EN))[0] == "reflection"
        assert _check_post(_post(REFUSAL_ES))[0] == "reflection"


def test_real_post_passes_unchanged(tmp_path):
    out = _write(tmp_path, _post(POST_BODY))
    assert out["blog_post_title"] == "mile nineteen"
    assert out["blog_post_shape"] == "reflection"
    saved = (tmp_path / "painforwisdom-writer" / "blog_post.md").read_text()
    assert saved == out["blog_post_text"] and POST_BODY in saved
    assert not (tmp_path / "painforwisdom-writer" / "rejected_output.md").exists()


def test_decline_path_is_unchanged(tmp_path):
    out = _write(tmp_path, f"{DECLINE_MARKER} too thin\n{REFUSAL_EN}")
    assert out == {"writer_declined": True, "writer_decline_reason": "too thin", "writer_decline_needed": REFUSAL_EN}
    assert (tmp_path / "painforwisdom-writer" / "DECLINED.md").is_file()


# --- run result (run.json, events.jsonl) ------------------------------------------------------------------------

class _Saver:
    class conn:  # noqa: N801
        @staticmethod
        def close():
            pass


def _graph():
    """extract (stub) -> writer (real node, LLM stubbed) -> summarizer (stub that would say PASS)."""
    g = StateGraph(State)
    g.add_node("extract", pgraph._instrumented("extract", lambda s: {"extraction_report": "r"}))
    g.add_node("writer", pgraph._instrumented("writer", node_writer))
    g.add_node("summarizer", pgraph._instrumented("summarizer", lambda s: {"validator_verdict": "PASS"}))
    g.add_edge(START, "extract")
    g.add_edge("extract", "writer")
    g.add_edge("writer", "summarizer")
    g.add_edge("summarizer", END)
    return g.compile(checkpointer=InMemorySaver())


def _run(tmp_path, monkeypatch, writer_text):
    monkeypatch.setattr(run, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(run, "telegram_send", lambda msg: 0)
    monkeypatch.setattr(run, "build_graph", lambda start_at: (_graph(), _Saver))
    transcript = tmp_path / "transcript_2026-11-18.txt"
    transcript.write_text("synthetic transcript")
    args = argparse.Namespace(
        from_transcript=str(transcript), language=None, profile="sandbox", run_suffix="langgraph",
        auto_approve=True, telegram_on_error=False, reminder_interval=1, target_seconds=600,
        processed_root=tmp_path / "processed",
    )
    with patch("pipeline.nodes.writer.call_llm", return_value=_llm(writer_text)), \
         patch("pipeline.nodes.writer._build_cross_post_context", return_value=""):
        return run._process_one_video(args, "rid")


def _run_dir(tmp_path) -> Path:
    return tmp_path / "processed" / "rid" / "langgraph"


@pytest.mark.parametrize("refusal", [REFUSAL_EN, REFUSAL_ES], ids=["en", "es"])
def test_refusal_run_fails_and_records_the_reason(tmp_path, monkeypatch, refusal):
    with pytest.raises(WriterOutputError):
        _run(tmp_path, monkeypatch, _post(refusal))
    rec = json.loads((_run_dir(tmp_path) / "run.json").read_text())
    assert rec["status"] == "failed" and rec["verdict"] is None
    assert rec["error"].startswith("WriterOutputError: writer: output is not a post: ")
    events = [json.loads(line) for line in (_run_dir(tmp_path) / "events.jsonl").read_text().splitlines()]
    errors = [e for e in events if e["event"] == "error"]
    assert [e["node"] for e in errors] == ["writer"]
    assert "not a post: " in errors[0]["error"]
    assert not any(e["node"] == "summarizer" for e in events)


def test_real_post_run_still_ends_pass(tmp_path, monkeypatch):
    assert _run(tmp_path, monkeypatch, _post(POST_BODY)) == 0
    rec = json.loads((_run_dir(tmp_path) / "run.json").read_text())
    assert rec["status"] == "done" and rec["verdict"] == "PASS" and rec["error"] is None


# --- bv_wordpress: a non-post blog_post.md that reached the branch another way ----------------------------------

def _bv(tmp_path, blog_text):
    bp = tmp_path / "blog_post.md"
    bp.write_text(blog_text)
    with patch("pipeline.nodes.validators.branch_wordpress.fetch_page_blocks", return_value=[{"x": 1}]):
        return node_bv_wordpress({
            "blog_post_path": str(bp), "notion_blog_url": "https://www.notion.so/foo-abc123",
            "wordpress_skipped": True, "wordpress_skip_reason": "manual", "image_extraction_failed": True,
        })


@pytest.mark.parametrize("refusal", [REFUSAL_EN, REFUSAL_ES], ids=["en", "es"])
def test_bv_wordpress_fails_a_non_post_blog_post(tmp_path, refusal):
    out = _bv(tmp_path, _post(refusal).replace("**Shape:** reflection\n\n", ""))
    assert out["branch_verdict_wordpress"] == "FAIL"
    failed = [f for f in out["branch_findings_wordpress"] if not f["ok"]]
    assert [f["name"] for f in failed] == ["blog_post.md is a post"]
    assert failed[0]["severity"] == "core" and failed[0]["detail"].startswith("not a post: ")


def test_bv_wordpress_passes_a_real_post(tmp_path):
    out = _bv(tmp_path, _post(POST_BODY).replace("**Shape:** reflection\n\n", ""))
    assert out["branch_verdict_wordpress"] == "PASS"

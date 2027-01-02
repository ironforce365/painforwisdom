"""Stage 4a — painforwisdom-writer (blog post generator).

Loads the writer agent prompt, supplies the extraction report + transcript
context, and asks Sonnet for the full blog post in Gonzalo's voice.
The writer picks a post shape (story, reflection, lesson, technical) and names
it on a ``**Shape:**`` line, which is removed before blog_post.md is written.
Body length is checked against per-shape limits (SHAPE_LIMITS); output that reads
as a refusal rather than a post (pipeline.post_guard), a missing shape or an
out-of-range length raises WriterOutputError and keeps the raw output. After a non-post false positive an operator
can accept that kept output (``python -m pipeline.post_override``); a retry of this node then uses it, no model call.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict

from pipeline.activity import decisions, inputs
from pipeline.blog_context import get_backend
from pipeline.contracts import assert_inputs
from pipeline.llm import call_llm
from pipeline.runtime import (
    DEFAULT_MODEL,
    append_metric,
    load_agent_prompt,
    run_telemetry_path,
)
from pipeline import post_override
from pipeline.post_guard import non_post_reason
from pipeline.state import State
from pipeline.publish.post_text import SHAPE_LINE, post_excerpt, split_post


DECLINE_MARKER = "WRITER_DECLINED:"
MAX_TOKENS = 3000
REJECTED_DECISION = "rejected_decision.json"  # activity run: the decision block of rejected_output.md

# Post shapes (queue item 113): the writer picks one from the material.
POST_SHAPES = ("story", "reflection", "lesson", "technical")
MIN_BODY_WORDS = 60  # one floor, stated in the prompt too: below it the writer declines rather than pads
LINK_MARKER = "[[link:"  # nothing resolves it: it must never reach blog_post.md (review of PR #164)
# Body words (between the URL line and the Excerpt), per shape. Guards against a
# broken output, not style targets: the prompt carries the target lengths.
SHAPE_LIMITS = {
    "story": (MIN_BODY_WORDS, 1000),
    "reflection": (MIN_BODY_WORDS, 450),
    "lesson": (MIN_BODY_WORDS, 600),
    "technical": (MIN_BODY_WORDS, 800),
}


class WriterOutputError(RuntimeError):
    """The writer replied with something that is neither a usable post nor a decline."""


_WRITER_OUTPUT_SPEC = """\

## OUTPUT SPEC (STRICT)

Reply with the full blog post in this exact structure, NOTHING ELSE:

---
**Title:** <blog post title — short, lowercase OK, no quotes>

**Shape:** <one word: story | reflection | lesson | technical>

*<MM/DD/YY>*
*[YOUTUBE_SHORT_URL]*

<blog post body — paragraphs, **bold** for impact, no bullet points or headers>

**Excerpt:** <summary in the same voice as the body: roughly one sentence for a post
under ~150 body words, otherwise 30-50 words. Complete thought, not mid-sentence.
States nothing the body does not. Used as the excerpt + home-page preview.>

---

Every shape, however short, ends with the `**Excerpt:**` line and the closing ---.

If you used a footnote [1], add a footnotes section after the closing ---
(no footnotes: no section, not "None"):

*Footnotes:*
1. <footnote text>

Hard rules:
- NEVER INVENT. The post is published under his name, so every statement in it
  (body and Excerpt) must be something he said in the RAW TRANSCRIPT. You may
  select, order, tighten and rephrase what he said, and draw a connection he
  himself draws. You must not add an event, place, time, person, quote, number or
  physical sensation, and you must not add a claim, opinion, motive, admission,
  conclusion or answer that is not in the transcript. Leave his open questions
  open. An example or hypothetical he gives stays hypothetical. If there is no
  scene in the transcript, do not write one: choose reflection, lesson or technical.
  The extraction report and the CROSS-POST CONTEXT are not sources of statements.
- Do not mention, cite or link earlier posts or "what I wrote before", and never
  write `[[` link markers: the pipeline rejects any post that contains one.
- The `**Shape:**` line is required and names the shape you chose (see POST SHAPES).
  The pipeline removes it before publishing.
- Length follows the material, not a quota. Body words by shape: story 400-600
  when the transcript holds a full scene, 120-350 when the scene is brief;
  reflection 120-300; lesson 150-400; technical 150-500; a short transcript may
  give less. The floor is """ + str(MIN_BODY_WORDS) + """ words in the body for every shape.
  If you cannot reach """ + str(MIN_BODY_WORDS) + """ words without padding or adding what he did not
  say, decline rather than pad. Never pad.
- Date stamp uses the input's video_date converted from YYYY-MM-DD to MM/DD/YY.
  Never use today's date.
- The second italic line MUST be literally `*[YOUTUBE_SHORT_URL]*`: it is a fixed
  marker of the post template. Nothing replaces it inside the post: the blog body
  drops it (the site shows the video from the post's own YouTube link), and Notion
  stores the post as written. Never put a URL there.
- 2-6 **bold** phrases (fewer in a short post) — they should hit like punches.
- The last sentence of the BODY (not the Excerpt) must feel like closing a fist.
  No "thanks for reading."
- For an external reference he makes (Goggins, Jocko, aMCC, cookie jar, …) check the
  CROSS-POST CONTEXT block if provided; if a concept listed there was explained
  before, explain it in one short clause in place instead of at length.

DECLINE only when the input is unusable:
- the transcript has no claim, feeling or observation of his to build on;
- the transcript is under about 40 words, or too thin for """ + str(MIN_BODY_WORDS) + """ honest body words;
- it is not him speaking in first person; or
- it is unrelated noise (an accidental recording, background talk, gibberish).
Having no story or scene is not a reason to decline: write a reflection, lesson or
technical note. The extraction report rating the content Weak, or a Story Anchor of
"None", is not a reason to decline either. Not inventing means writing a shorter,
honest post from what he said, not refusing.

To decline, reply with NOTHING but this, the first line exactly as shown:

""" + DECLINE_MARKER + """ <one-line reason>
<numbered list of what is needed to write the post>
"""


def _yyyymmdd_to_mmddyy(date_iso: str) -> str:
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", date_iso)
    if not m:
        return date_iso
    return f"{m.group(2)}/{m.group(3)}/{m.group(1)[2:]}"


def _build_system_prompt() -> str:
    return load_agent_prompt("painforwisdom-writer.md") + _WRITER_OUTPUT_SPEC


def _parse_title_and_body(text: str) -> tuple[str, str]:
    # Title is on a "**Title:** ..." line. Body is everything after the date stamp.
    title_match = re.search(r"\*\*Title:\*\*\s*(.+)", text)
    title = title_match.group(1).strip() if title_match else ""
    if not title:
        # fallback: first non-empty line, stripped of markdown decoration
        for line in text.splitlines():
            stripped = re.sub(r"^[#*_\s]+", "", line).strip()
            if stripped and not stripped.startswith("---"):
                title = stripped
                break
    return title or "untitled", text.strip()


def _parse_decline(text: str) -> tuple[str, str] | None:
    """(reason, what is needed) if the writer declined, else None."""
    m = re.search(rf"^\s*{re.escape(DECLINE_MARKER)}\s*(.*)$", text, re.MULTILINE)
    if not m:
        return None
    return m.group(1).strip() or "no reason given", text[m.end():].strip()


def _parse_shape(text: str) -> str | None:
    """The shape on the header's Shape line (after the title, before the stamp), normalised; None if
    missing or unknown. Lenient on case, bold placement and punctuation (post_text.SHAPE_LINE)."""
    line = split_post(text).shape_line
    m = SHAPE_LINE.match(line) if line else None
    words = re.sub(r"[^a-z]+", " ", m.group(1).lower()).split() if m else []
    return words[0] if words and words[0] in POST_SHAPES else None


def _strip_shape_line(text: str) -> str:
    """Drop the header's Shape line (and one blank line after it) so blog_post.md keeps its old format.
    Body lines that happen to start with "Shape:" stay."""
    post = split_post(text)
    if not post.shape_line:
        return text
    lines = text.splitlines(keepends=True)
    i = next(i for i in range(post.header_lines) if lines[i].strip() == post.shape_line)
    end = i + 1 + (1 if i + 1 < len(lines) and not lines[i + 1].strip() else 0)
    return "".join(lines[:i] + lines[end:])


def _body_word_count(text: str) -> int:
    """Words of the post body proper: no header, Excerpt block or footnotes (pipeline.publish.post_text)."""
    return len(re.findall(r"\b\w+\b", split_post(text).body))


def _non_post_reason(text: str) -> str | None:
    """``pipeline.post_guard.non_post_reason`` for raw writer output: the body proper from ``split_post``, the
    title the node would use (header title, else the first line), so a headerless refusal is reported as the
    refusal it is rather than as a missing title."""
    post = split_post(text)
    return non_post_reason(post.title or _parse_title_and_body(text)[0], post.body)


def _check_post(text: str) -> tuple[str, int]:
    """(shape, body words) of a writer post; WriterOutputError if a ``[[link:`` marker is present, the output
    reads as a refusal or a reply to the requester rather than a post (``pipeline.post_guard``), the shape is
    missing or the length is off."""
    if LINK_MARKER in text:
        # Fail, not repair: the marker sits inside a sentence about an earlier post ("I wrote about
        # this in [[link:x]]"); cutting it out deterministically leaves a broken or false sentence.
        raise WriterOutputError(
            f"writer: output contains a {LINK_MARKER}...]] marker; nothing resolves it and the prompt forbids "
            "mentioning earlier posts. Retry the writer."
        )
    # Before the shape and length checks: a refusal dressed as a post must name the refusal, not a word count.
    reason = _non_post_reason(text)
    if reason:
        raise WriterOutputError(
            f"writer: output is {reason}; it is neither a post nor a {DECLINE_MARKER} decline. Retry the writer."
        )
    return _check_shape_and_length(text)


def _check_shape_and_length(text: str) -> tuple[str, int]:
    """(shape, body words); WriterOutputError if the shape is missing or the length is off. Also what
    ``pipeline.post_override`` requires of an output it accepts past the non-post guard."""
    shape = _parse_shape(text)
    if shape is None:
        raise WriterOutputError(
            "writer: output has no **Shape:** line naming one of "
            f"{', '.join(POST_SHAPES)}; it is neither a post nor a {DECLINE_MARKER} decline."
        )
    words = _body_word_count(text)
    lo, hi = SHAPE_LIMITS[shape]
    if not lo <= words <= hi:
        raise WriterOutputError(
            f"writer: {shape} post body has {words} words, outside the {shape} limits [{lo}, {hi}]."
        )
    return shape, words


def _build_cross_post_context(themes: list[str], *, max_themes: int = 5) -> str:
    """Render a CROSS-POST CONTEXT block for injection into the user message.

    Returns "" when the backend produces nothing useful so the writer prompt
    stays clean rather than padded with empty headers.
    """
    try:
        backend = get_backend()
    except Exception as exc:  # noqa: BLE001
        print(f"[writer] WARN cross-post backend init failed: {exc}")
        return ""

    try:
        topics = backend.recent_topics(limit=15)
    except Exception as exc:  # noqa: BLE001
        print(f"[writer] WARN recent_topics failed: {exc}")
        topics = []

    references: list[str] = []
    for theme in (themes or [])[:max_themes]:
        if not isinstance(theme, str) or not theme.strip():
            continue
        try:
            refs = backend.find_references(theme, limit=3)
        except Exception as exc:  # noqa: BLE001
            print(f"[writer] WARN find_references({theme!r}) failed: {exc}")
            continue
        if not refs:
            continue
        references.append(f"- theme `{theme}`:")
        for ref in refs:
            snippet = _no_wikilinks(ref.snippet.replace("`", "'"))[:160]
            references.append(f"    - ({ref.date}) {_no_wikilinks(ref.title)} — {snippet}")

    if not topics and not references:
        return ""

    lines: list[str] = ["## CROSS-POST CONTEXT"]
    if topics:
        lines.append("Recent themes (slug — count — last_seen):")
        for t in topics:
            lines.append(f"- {t.name} — {t.count} mention(s) — {t.last_seen}")
    if references:
        lines.append("")
        lines.append("Prior references for this post's themes:")
        lines.extend(references)
    lines.append("")
    lines.append(
        "Reference only, to avoid re-explaining a concept at length: if a concept he uses was explained "
        "before, explain it in one short clause in place. Do not mention, cite or link earlier posts, and "
        "do not take any statement about him or his past writing from this block."
    )
    return "\n".join(lines)


def _no_wikilinks(text: str) -> str:
    """``[[target|label]]`` / ``[[target]]`` -> label / target, so no ``[[`` reaches the writer's input."""
    return re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]", r"\1", text).replace("[[", "").replace("]]", "")


def node_writer(state: State) -> Dict[str, Any]:
    assert_inputs("writer", state)
    t0 = time.time()
    print("[writer] start")

    run_dir = Path(state["run_dir"])
    accepted = post_override.accepted_output(run_dir)
    if accepted is not None:
        return _accepted_post(state, accepted, t0)

    activity = inputs.for_run(state)
    system_prompt = _build_system_prompt()
    max_tokens = MAX_TOKENS
    if activity:
        system_prompt += inputs.system_appendix()
        max_tokens += decisions.BLOCK_TOKENS
    date_mmddyy = _yyyymmdd_to_mmddyy(state.get("video_date", ""))
    cross_post_context = _build_cross_post_context(
        list(state.get("themes_attached") or state.get("themes") or [])
    )
    sections = [
        f"Video date (use this for the date stamp): {state.get('video_date','')}",
        f"Required MM/DD/YY format: {date_mmddyy}",
    ]
    if cross_post_context:
        sections.append("")
        sections.append(cross_post_context)
    sections.append("")
    sections.append("## EXTRACTION REPORT")
    sections.append("```")
    sections.append(state.get("extraction_report", ""))
    sections.append("```")
    sections.append("")
    if activity:
        sections.append(inputs.render(activity))
    else:
        sections.append("## RAW TRANSCRIPT (for sensory detail and authentic phrasing)")
        sections.append("```")
        sections.append(state.get("transcript_text", ""))
        sections.append("```")
    user_msg = "\n".join(sections)
    model = os.environ.get("PIPELINE_MODEL", DEFAULT_MODEL)
    result = call_llm(model, system_prompt, user_msg, max_tokens=max_tokens)
    text = result["text"]
    block = None
    if activity:
        text, block = decisions.split(text)
    out_dir = run_dir / "painforwisdom-writer"
    out_dir.mkdir(parents=True, exist_ok=True)
    usage = {
        "model": result["model"],
        "input_tokens": result["input_tokens"],
        "output_tokens": result["output_tokens"],
        "cache_read_tokens": result["cache_read_tokens"],
        "cache_creation_tokens": result["cache_creation_tokens"],
        "cost_usd": round(result["cost_usd"], 6),
    }

    declined = _parse_decline(text)
    if declined:
        reason, needed = declined
        skipped: Dict[str, Any] = {}
        if activity:
            if reason == decisions.NO_REASON and block:
                reason = decisions.one_line(block.get("reason")) or reason
            decisions.record(run_dir, "writer", decisions.CONTENT["writer"], block, activity,
                             decision="skip", reason=reason)
            skipped = {"skipped": True}
        (out_dir / "DECLINED.md").write_text(text.strip() + "\n")
        append_metric(run_telemetry_path(state["run_dir"]), "writer",
                      duration_s=round(time.time() - t0, 2), **usage, declined=True, reason=reason, **skipped)
        print(f"[writer] declined: {reason}")
        return {"writer_declined": True, "writer_decline_reason": reason, "writer_decline_needed": needed}

    try:
        shape, word_count = _check_post(text)
    except WriterOutputError as exc:
        rejected = out_dir / "rejected_output.md"
        rejected.write_text(text.strip() + "\n")
        if activity:  # an operator may still accept this output (pipeline.post_override): its decision goes with it
            inputs.write_json(out_dir / REJECTED_DECISION, block)
        append_metric(run_telemetry_path(state["run_dir"]), "writer",
                      duration_s=round(time.time() - t0, 2), **usage, rejected=str(exc))
        raise WriterOutputError(f"{exc} Raw output: {rejected}") from None

    out = _post_result(state, out_dir, text, shape, word_count, t0, usage)
    if activity:
        decisions.record(run_dir, "writer", decisions.CONTENT["writer"], block, activity, decision="use")
    return out


def _accepted_post(state: State, text: str, t0: float) -> Dict[str, Any]:
    """The kept output an operator accepted with ``python -m pipeline.post_override`` (a non-post false positive):
    no model call; every writer check but the non-post guard still applies."""
    record = post_override.load(Path(state["run_dir"])) or {}
    print(f"[writer] {post_override.note(record)}")
    if LINK_MARKER in text:  # the override never accepted one; kept in case the checks ever change order
        raise WriterOutputError(f"writer: the accepted output contains a {LINK_MARKER}...]] marker. Retry the writer.")
    shape, word_count = _check_shape_and_length(text)
    out_dir = Path(state["run_dir"]) / "painforwisdom-writer"
    out = _post_result(state, out_dir, text, shape, word_count, t0,
                       {"non_post_override": post_override.RECORD, "overridden": record.get("detector_reason")})
    activity = inputs.for_run(state)
    if activity:
        decisions.record(state["run_dir"], "writer", decisions.CONTENT["writer"],
                         _rejected_decision(out_dir / REJECTED_DECISION), activity, decision="use")
    return out


def _rejected_decision(path: Path) -> Dict[str, Any] | None:
    try:
        block = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return block if isinstance(block, dict) else None


def _post_result(state: State, out_dir: Path, text: str, shape: str, word_count: int, t0: float,
                 usage: Dict[str, Any]) -> Dict[str, Any]:
    date_mmddyy = _yyyymmdd_to_mmddyy(state.get("video_date", ""))
    title, body = _parse_title_and_body(_strip_shape_line(text))
    # Same reading as both blog package builders: the Excerpt block, else the body's opening words.
    excerpt = post_excerpt(body)
    if not split_post(body).excerpt:
        print("[writer] WARN no **Excerpt:** line in the post; using its opening words")
    if date_mmddyy not in body:
        # Soft check — warn rather than fail; writer is creative, may rephrase.
        print(f"[writer] WARN date stamp {date_mmddyy} not found verbatim in body")

    blog_path = out_dir / "blog_post.md"
    blog_path.write_text(body)

    duration = time.time() - t0
    append_metric(
        run_telemetry_path(state["run_dir"]),
        "writer",
        duration_s=round(duration, 2),
        **usage,
        word_count=word_count,
        shape=shape,
        title=title,
    )
    print(
        f"[writer] done {duration:.1f}s shape={shape} words={word_count} title={title!r} "
        f"excerpt_words={len(excerpt.split()) if excerpt else 0}"
    )
    return {
        "blog_post_path": str(blog_path),
        "blog_post_title": title,
        "blog_post_text": body,
        "blog_post_excerpt": excerpt,
        "blog_post_shape": shape,
        "blog_post_word_count": word_count,
    }

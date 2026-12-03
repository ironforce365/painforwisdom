"""Stage 4a — painforwisdom-writer (blog post generator).

Loads the writer agent prompt, supplies the extraction report + transcript
context, and asks Sonnet for the full blog post in Gonzalo's voice.
The writer picks a post shape (story, reflection, lesson, technical) and names
it on a ``**Shape:**`` line, which is removed before blog_post.md is written.
Body length is checked against per-shape limits (SHAPE_LIMITS); a missing shape
or an out-of-range length raises WriterOutputError and keeps the raw output.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any, Dict

from pipeline.blog_context import get_backend
from pipeline.contracts import assert_inputs
from pipeline.llm import call_llm
from pipeline.runtime import (
    DEFAULT_MODEL,
    append_metric,
    load_agent_prompt,
    run_telemetry_path,
)
from pipeline.state import State
from pipeline.wordpress_client import first_50_words


DECLINE_MARKER = "WRITER_DECLINED:"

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

**Excerpt:** <40-50 word summary in the same voice as the body. Complete thought,
ends on a hook, not mid-sentence. Used as the WordPress excerpt + home-page preview.>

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
- The second italic line MUST be literally `*[YOUTUBE_SHORT_URL]*` so the
  pipeline can substitute the real YouTube short URL post-hoc.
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


# "**Shape:** x", "**shape:** x", "**Shape**: x", "Shape: x": any case, bold or not.
_SHAPE_LINE_PATTERN = r"^[ \t]*\**[ \t]*shape[ \t]*\**[ \t]*:[ \t]*(.*)$"
_SHAPE_LINE = re.compile(_SHAPE_LINE_PATTERN, re.MULTILINE | re.IGNORECASE)
_NON_BODY_LINE = re.compile(
    r"^\s*(\*\*Title:\*\*.*|\*\d{1,2}/\d{1,2}/\d{2,4}\.?\*|\*\[YOUTUBE_SHORT_URL\]\*|-{3,})\s*$"
)


def _parse_shape(text: str) -> str | None:
    """The shape named on the ``**Shape:**`` line, normalised; None if missing or unknown."""
    m = _SHAPE_LINE.search(text)
    if not m:
        return None
    words = re.sub(r"[^a-z]+", " ", m.group(1).lower()).split()
    return words[0] if words and words[0] in POST_SHAPES else None


def _strip_shape_line(text: str) -> str:
    """Drop every ``**Shape:**`` line (and a blank line after it) so blog_post.md keeps its old format."""
    return re.sub(_SHAPE_LINE_PATTERN + r"\n?(?:[ \t]*\n)?", "", text, flags=re.MULTILINE | re.IGNORECASE)


def _is_non_body(line: str) -> bool:
    return bool(_NON_BODY_LINE.match(line) or _SHAPE_LINE.match(line))


def publishable_body(text: str) -> str:
    """The post as readers see it: no title, shape, rules, date stamp, URL line or Excerpt; footnotes kept.

    The blog site shows the date, the video and the excerpt from front matter (pipeline/publish/blog.py).
    """
    text = re.sub(r"\*\*Excerpt:\*\*.*?(?=\n[ \t]*\n|\n-{3,}|\Z)", "", text, flags=re.DOTALL)
    lines = [ln for ln in text.splitlines() if not _is_non_body(ln)]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip() + "\n"


def _body_word_count(text: str) -> int:
    """Words of the post body proper: no title, shape, date stamp, URL line, Excerpt or footnotes."""
    before_excerpt = re.split(r"\*\*Excerpt:\*\*", text, maxsplit=1)[0]
    lines = [ln for ln in before_excerpt.splitlines() if not _is_non_body(ln)]
    return len(re.findall(r"\b\w+\b", "\n".join(lines)))


def _check_post(text: str) -> tuple[str, int]:
    """(shape, body words) of a writer post; WriterOutputError if the shape is missing, the length is off
    or a ``[[link:`` marker is present."""
    if LINK_MARKER in text:
        # Fail, not repair: the marker sits inside a sentence about an earlier post ("I wrote about
        # this in [[link:x]]"); cutting it out deterministically leaves a broken or false sentence.
        raise WriterOutputError(
            f"writer: output contains a {LINK_MARKER}...]] marker; nothing resolves it and the prompt forbids "
            "mentioning earlier posts. Retry the writer."
        )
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


def _parse_excerpt(text: str) -> str:
    """Pull the ``**Excerpt:** ...`` line out of the writer response."""
    m = re.search(r"\*\*Excerpt:\*\*\s*(.+?)(?:\n\n|\n---|\Z)", text, re.DOTALL)
    if not m:
        return ""
    excerpt = m.group(1).strip()
    # Collapse internal whitespace; bold/italic markers stripped for the
    # plain-text excerpt that WordPress + Notion will display.
    excerpt = re.sub(r"\s+", " ", excerpt)
    excerpt = re.sub(r"\*\*([^*]+)\*\*", r"\1", excerpt)
    excerpt = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"\1", excerpt)
    return excerpt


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

    system_prompt = _build_system_prompt()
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
    sections.append("## RAW TRANSCRIPT (for sensory detail and authentic phrasing)")
    sections.append("```")
    sections.append(state.get("transcript_text", ""))
    sections.append("```")
    user_msg = "\n".join(sections)
    model = os.environ.get("PIPELINE_MODEL", DEFAULT_MODEL)
    result = call_llm(model, system_prompt, user_msg, max_tokens=3000)
    text = result["text"]
    run_dir = Path(state["run_dir"])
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
        (out_dir / "DECLINED.md").write_text(text.strip() + "\n")
        append_metric(run_telemetry_path(state["run_dir"]), "writer",
                      duration_s=round(time.time() - t0, 2), **usage, declined=True, reason=reason)
        print(f"[writer] declined: {reason}")
        return {"writer_declined": True, "writer_decline_reason": reason, "writer_decline_needed": needed}

    try:
        shape, word_count = _check_post(text)
    except WriterOutputError as exc:
        rejected = out_dir / "rejected_output.md"
        rejected.write_text(text.strip() + "\n")
        append_metric(run_telemetry_path(state["run_dir"]), "writer",
                      duration_s=round(time.time() - t0, 2), **usage, rejected=str(exc))
        raise WriterOutputError(f"{exc} Raw output: {rejected}") from None

    title, body = _parse_title_and_body(_strip_shape_line(text))
    excerpt = _parse_excerpt(body)
    if not excerpt:
        # Soft: the post's opening words, from the body proper (not the rule, stamp or URL line).
        print("[writer] WARN no **Excerpt:** line in the post; using its opening words")
        excerpt = first_50_words(publishable_body(body))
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

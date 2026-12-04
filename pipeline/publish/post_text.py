"""One reading of a writer post (``blog_post.md`` / ``wordpress-draft/post.md``) for every consumer.

The writer's template is: an optional leading rule, ``**Title:**``, ``**Shape:**`` (since PR #164), the
italic ``*MM/DD/YY*`` stamp, the ``*[YOUTUBE_SHORT_URL]*`` line, the body, a trailing ``**Excerpt:**``
block, a closing rule and optional footnotes. The blog shows date, video and excerpt from front matter,
so its body is the post alone. Works on files written before PR #164 too. Standard library only: the UI
server imports this.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_RULE = re.compile(r"^\s*-{3,}\s*$")
_TITLE = re.compile(r"^\s*(?:\*\*Title:\*\*|#)\s+(.+?)\s*$")
SHAPE_LINE = re.compile(r"^[ \t]*\**[ \t]*shape[ \t]*\**[ \t]*:[ \t]*(.*)$", re.IGNORECASE)
_STAMP = re.compile(r"^\s*\*\s*\d{1,2}/\d{1,2}/\d{2,4}\.?\s*\*\s*$")
_URL = re.compile(r"^\s*\*\[YOUTUBE_SHORT_URL\]\*\s*$")
_EXCERPT = re.compile(r"^\s*\*\*Excerpt:\*\*")
_FOOTNOTES = re.compile(r"^\s*(?:\*?\s*Footnotes\b|\*?\d+\.\s)", re.IGNORECASE)


@dataclass
class Post:
    title: str
    shape_line: str  # the raw **Shape:** header line, "" if none
    header_lines: int  # how many leading lines are template header
    body: str  # the post itself, no header, no Excerpt block, no footnotes
    excerpt: str  # the trailing **Excerpt:** block, cleaned; "" if none
    footnotes: str


def _blank_or_rule(line: str) -> bool:
    return not line.strip() or bool(_RULE.match(line))


def _trim(lines: list[str]) -> list[str]:
    """Drop leading and trailing blank and rule lines."""
    while lines and _blank_or_rule(lines[0]):
        lines = lines[1:]
    while lines and _blank_or_rule(lines[-1]):
        lines = lines[:-1]
    return lines


def _plain(text: str) -> str:
    text = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", text)
    text = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"\1", text)
    return " ".join(text.split())


def _header_end(lines: list[str]) -> tuple[int, str, str]:
    """(index of the first body line, title, shape line). Shape counts only between title and stamp/URL."""
    title = shape = ""
    seen_title = seen_stamp = False
    i = 0
    for i, line in enumerate(lines):
        if _blank_or_rule(line):
            continue
        m = _TITLE.match(line)
        if m and not seen_title and not seen_stamp:
            title, seen_title = m.group(1).strip(), True
        elif seen_title and not seen_stamp and not shape and SHAPE_LINE.match(line):
            shape = line.strip()
        elif _STAMP.match(line) or _URL.match(line):
            seen_stamp = True
        else:
            return i, title, shape
    return len(lines), title, shape


def split_post(text: str) -> Post:
    lines = text.splitlines()
    start, title, shape = _header_end(lines)
    rest = lines[start:]
    body_lines, excerpt_lines, foot_lines = rest, [], []
    last = max((i for i, ln in enumerate(rest) if _EXCERPT.match(ln)), default=None)
    if last is not None:
        end = last + 1
        while end < len(rest) and not _blank_or_rule(rest[end]):
            end += 1
        tail = _trim(rest[end:])
        if not tail or _FOOTNOTES.match(tail[0]):  # trailing block: nothing but footnotes after it
            body_lines, excerpt_lines, foot_lines = rest[:last], rest[last:end], tail
    excerpt = _plain(re.sub(r"^\s*\*\*Excerpt:\*\*", "", "\n".join(excerpt_lines))) if excerpt_lines else ""
    return Post(title=title, shape_line=shape, header_lines=start, body="\n".join(_trim(body_lines)),
                excerpt=excerpt, footnotes="\n".join(foot_lines))


def post_body(text: str) -> str:
    """The post as readers see it: body, then footnotes after one rule."""
    post = split_post(text)
    parts = [p for p in (post.body, post.footnotes) if p]
    return "\n\n---\n\n".join(parts) + "\n" if parts else ""


def post_excerpt(text: str, *, max_words: int = 50) -> str:
    """The trailing Excerpt block, else the body's opening words (to a sentence end when one is close)."""
    post = split_post(text)
    if post.excerpt:
        return post.excerpt
    words = _plain(post.body).split()
    if len(words) <= max_words:
        return " ".join(words)
    cut = " ".join(words[:max_words])
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return cut[:end + 1] if end > len(cut) - 80 and end > 0 else cut

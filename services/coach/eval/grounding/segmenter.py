"""Parse a tagged coach draft into claims (citation-first: parse, don't discover).

Tag format, one claim per line:
    [[claim id=c1 type=fact cite=S1,S2]] free text of the claim
    [[claim id=c2 type=interpretation conf=7]] the coach's read
Untagged non-empty lines are returned as passthrough (greetings, questions). A tag may run
over a line break, and its claim may stand on the next line. A tag that is not such a one
(unknown type, no closing brackets, no claim) cannot be judged: it is left out with its
claim, like a line with the remains of a tag, and ``parse_draft`` counts it.
"""
from __future__ import annotations

import collections
import re

from .types import Claim, ClaimType

_TAG = re.compile(r"^\s*\[\[claim\s+([^\]]*)\]\]\s*(.*)$")
# Non-anchored variant for the gate's fail-safe: strip a claim marker wherever it
# appears (even mid-line, even if the coach violated the one-per-line contract),
# keeping the surrounding text. Last line of defence before a reply reaches the user.
_TAG_ANYWHERE = re.compile(r"\[\[claim\s+[^\]]*\]\]\s*")
# Opening of a claim marker, anywhere: each begins a piece of its own (``_pieces``). One
# that does not match _TAG is a broken tag.
_TAG_ANYWHERE_PREFIX = re.compile(r"\[\[\s*claim\b", re.IGNORECASE)
# The opening and the inside of a closed marker, over line breaks too.
_WHOLE_TAG = re.compile(r"(\[\[\s*claim\b)((?:(?!\[\[)[^\]])*)\]\]", re.IGNORECASE)
# One word of the inside of a tag: key=value, the rest of a cite list, a bare id, brackets.
_TAG_TOKEN = re.compile(r"[\[\],]*(?:\w+=\S*|[A-Za-z]{1,4}\d+[\],]*(?:,?[A-Za-z]{1,4}\d+[\],]*)*)?", re.ASCII)
# What is left of a tag in a text that has no opening: its attributes (not those of a
# web address), or closing brackets that nothing opened.
_TAG_REMAINS = re.compile(r"(?<![\w?&/])(?:id|type|cite|conf)=\w|^(?:(?!\[\[).)*\]\]")


def strip_claim_tags(draft: str) -> str:
    """Remove every ``[[claim ...]]`` marker, preserving the claim text and order.

    Used on the gate's exception path AND as the gate's final belt-and-suspenders
    pass: if the judge errors, or the coach buries a tag mid-line where the
    parser can't lift it into a judged claim, we must still never leak the
    internal protocol tags to the user. On tag-free text (flag off) this is a
    no-op.
    """
    return _TAG_ANYWHERE.sub("", draft)


def _on_one_line(draft: str) -> str:
    """Closes up the tags: one that runs over a line break is put on one line, and a space
    within a cite list is taken out. What follows an empty ``cite=`` is the next attribute,
    not its value. A tag over a line break that holds anything but ``key=value`` stays as it
    is: its brackets may belong to other text."""
    def close_up(m: re.Match) -> str:
        opening, body = m.group(1), re.sub(r"\s*,\s*(?!\w+\s*=)", ",", m.group(2))
        body = re.sub(r"=\s+(?!\w+\s*=)", "=", body)
        if len(m.group().splitlines()) > 1 and not all("=" in tok for tok in body.split()):
            return m.group()
        return " ".join(f"{opening} {body}".split()) + "]]"

    return _WHOLE_TAG.sub(close_up, draft)


def _pieces(draft: str) -> collections.deque[tuple[int, str]]:
    """(line number, text) of each tag with what follows it on its line, and of each text
    without a tag. A tag in the middle of a line begins a piece of its own, so that it is
    read and judged like any other. Blank ones are left out."""
    out: collections.deque[tuple[int, str]] = collections.deque()
    for n, line in enumerate(_on_one_line(draft).splitlines()):
        cuts = [0, *(m.start() for m in _TAG_ANYWHERE_PREFIX.finditer(line)), len(line)]
        out.extend((n, line[i:j]) for i, j in zip(cuts, cuts[1:]) if line[i:j].strip())
    return out


def _has_words(text: str, *, in_tag: bool) -> bool:
    """Whether it has words; with ``in_tag``, other ones than the inside of a tag."""
    return any(any(ch.isalnum() for ch in tok) and not (in_tag and _TAG_TOKEN.fullmatch(tok))
               for tok in text.split())


def _attrs(blob: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for tok in blob.split():
        if "=" in tok:
            k, v = tok.split("=", 1)
            out[k] = v
    return out


def segment(draft: str) -> tuple[list[Claim], str]:
    """The claims of a draft and its untagged lines."""
    return parse_draft(draft)[:2]


def parse_draft(draft: str) -> tuple[list[Claim], str, int]:
    """``segment``, and how many broken claim tags were left out, each with its claim.

    A tag with no words after it on its line has its claim around it: the words it touches,
    before it on that line or on the line above (the coach writes it below a paragraph now
    and then), and on the line below. When it touches none, the nearest text above and the
    nearest below, up to another tag. Both sides are taken when both are there: which one is
    meant cannot be told, and a claim that is not judged must not go out."""
    claims: list[Claim] = []
    passthrough: list[tuple[int, str]] = []
    broken = 0
    types = {t.value for t in ClaimType}
    pieces = _pieces(draft)

    tagged: set[int] = set()  # the lines with a tag

    def take_before(n: int, lines: int, in_tag: bool) -> str:
        """The untagged text above line ``n`` or before its tag: back to the first words,
        over steps of at most ``lines``, never past another tag."""
        text, top = "", max(tagged - {n}, default=-1)
        while not _has_words(text, in_tag=in_tag) and passthrough and passthrough[-1][0] >= max(n - lines, top + 1):
            n, line = passthrough.pop()
            text = f"{line.strip()} {text}".strip()
        return text

    def take_after(n: int, lines: int, in_tag: bool) -> str:
        """The same below line ``n``."""
        text = ""
        while not _has_words(text, in_tag=in_tag) and pieces and pieces[0][0] <= n + lines:
            line = pieces[0][0]
            if _TAG_ANYWHERE_PREFIX.match(pieces[0][1]) or (len(pieces) > 1 and pieces[1][0] == line):
                break  # the words of another tag
            n = line
            text = f"{text} {pieces.popleft()[1].strip()}".strip()
        return text

    while pieces:
        n, piece = pieces.popleft()
        opening = _TAG_ANYWHERE_PREFIX.match(piece)
        if not opening:
            if _TAG_REMAINS.search(piece):
                broken += 1
            else:
                passthrough.append((n, piece))
            continue
        m = _TAG.match(piece)
        a = _attrs(m.group(1)) if m else {}
        text = m.group(2).strip() if m else piece[opening.end():]
        tagged.add(n)
        for lines in (1, len(draft)):  # what it touches, else the nearest
            if not _has_words(text, in_tag=not m):
                around = take_before(n, lines, not m), text, take_after(n, lines, not m)
                text = " ".join(t.strip() for t in around if t.strip())
        if (not m or a.get("type", "interpretation") not in types or not _has_words(text, in_tag=not m)
                or _TAG_REMAINS.search(text)):
            broken += 1
            continue
        cites = [c for c in a.get("cite", "").split(",") if c]
        conf = int(a["conf"]) if a.get("conf", "").isdecimal() else None
        claims.append(
            Claim(
                id=a.get("id", f"auto{len(claims)}"),
                type=ClaimType(a.get("type", "interpretation")),
                text=text,
                cites=cites,
                confidence=conf,
            )
        )
    return claims, "\n".join(piece for _, piece in passthrough), broken

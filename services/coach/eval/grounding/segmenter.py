"""Parse a tagged coach draft into claims (citation-first: parse, don't discover).

Tag format, one claim per line:
    [[claim id=c1 type=fact cite=S1,S2]] free text of the claim
    [[claim id=c2 type=interpretation conf=7]] the coach's read
Untagged non-empty lines are returned as passthrough (greetings, questions). A tag may run
over a line break, and its claim may stand on the next line. A tag that is not such a one
(unknown type, no closing brackets, no claim) cannot be judged: it is left out with its
claim, like a line with the remains of a tag, and ``parse_draft`` counts it.

A tag in the middle of a sentence is for the whole sentence, in its order. Where it cannot
be told whether a sentence ends before the tag, it does not: the text is judged with the
claim. Nothing that may be part of a claim is returned as passthrough. The sentence is
looked for on the line of the tag only.
"""
from __future__ import annotations

import collections
import re
from typing import NamedTuple, Optional

from .types import Claim, ClaimType

# Every pattern here is linear on any input: no two neighbours that repeat match the same
# character, and what cannot be given back is possessive (``*+``).
_TAG = re.compile(r"\[{2,}claim\s((?:(?!\[\[)[^\]])*+)\]{2,}")
# Non-anchored variant for the gate's fail-safe: strip a claim marker wherever it
# appears (even mid-line, even if the coach violated the one-per-line contract),
# keeping the surrounding text. Last line of defence before a reply reaches the user.
# An opening whose next "]" closes nothing is matched up to there without the group: no
# other opening in between can be closed, so the search goes on behind it.
_TAG_ANYWHERE = re.compile(r"\[\[claim\s[^\]]*+(\]\]\s*)?")
# Opening of a claim marker, anywhere: each begins a tag of its own (``_pieces``). One
# that does not match _TAG is a broken tag.
_TAG_ANYWHERE_PREFIX = re.compile(r"(?<!\[)\[{2,}+\s*claim\b", re.IGNORECASE)
# The opening and the inside of a closed marker, over line breaks too.
_WHOLE_TAG = re.compile(r"(\[\[\s*claim\b)((?:(?!\[\[|\]\]).)*)\]\]", re.IGNORECASE | re.DOTALL)
# One word of the inside of a tag: key=value, the rest of a cite list, a bare id, brackets.
_TAG_TOKEN = re.compile(r"[\[\],]*(?:\w+=\S*|[A-Za-z]{1,4}\d+(?:[\],]*[A-Za-z]{1,4}\d+)*[\],]*)?", re.ASCII)
# A word that begins with an attribute of a tag, and one with a value only a tag has.
_ATTRIBUTE = re.compile(r"\[*(?:id|type|cite|conf)=", re.IGNORECASE)
_OWN_VALUE = re.compile(r"(?<![\w?&/#])(?:type=(?:fact|interpretation|conceptual)|cite=[a-z]{1,4}\d+)\b", re.IGNORECASE)

# Where a sentence ends (``_sentence_ends``). Abbreviations end none; behind a title comes a
# name, so a capital letter says nothing there. A list cannot be complete: see ``strict``.
_TITLES = frozenset(
    "mr mrs ms dr dra drs prof profa sr sra srta sres st sta sto lic ing arq capt cmdr col cnel gen gral lt tte "
    "sgt sgto cpl cmdte rev hon gov avda av pza plza".split())
_ABBREVIATIONS = _TITLES | frozenset(
    "approx appx aprox avg max min máx mín est incl excl esp etc eg ie e.g i.e p.ej ej ca cf vs no nos nº núm num "
    "vol ch sec seg fig pp pg pgs pág págs art dept tel temp elev alt dist resp misc orig ref tot wk wks yr yrs mo "
    "hr hrs mins secs inc ltd co corp jr ext int al viz asst bros univ intl natl blvd rd ud uds vd vds hno hna izq "
    "dcha jan feb mar apr jun jul aug sep sept oct nov dec ene abr dic mon tue tues wed thu thur thurs fri "
    "sat sun lun mié jue vie sáb dom".split())
_VOWELS = frozenset("aeiouyáéíóúü")
_EMPHASIS = "*_~"
_CLOSERS = _EMPHASIS + "\"'”’»)]"
_AROUND_A_WORD = _CLOSERS + "“‘«([¿¡-–—#>•`"
_OPEN_CLOSE = {"“": 1, "«": 1, "(": 1, "”": -1, "»": -1, ")": -1}


def strip_claim_tags(draft: str) -> str:
    """Remove every ``[[claim ...]]`` marker, preserving the claim text and order.

    Used on the gate's exception path AND as the gate's final belt-and-suspenders
    pass: if the judge errors, or the coach buries a tag mid-line where the
    parser can't lift it into a judged claim, we must still never leak the
    internal protocol tags to the user. On tag-free text (flag off) this is a
    no-op.
    """
    return _TAG_ANYWHERE.sub(lambda m: "" if m.group(1) is not None else m.group(), draft)


def _on_one_line(draft: str) -> str:
    """Closes up the tags: one that runs over a line break is put on one line, and a space
    within a cite list is taken out. What follows an empty ``cite=`` is the next attribute,
    not its value. A tag over a line break that holds anything but ``key=value`` cannot be
    read: it becomes an empty one, which is a broken tag, and its inside is not sent."""
    def close_up(m: re.Match) -> str:
        opening, body = m.group(1), " ".join(m.group(2).split())
        body = re.sub(r" ?, ?(?!\w+ ?=)", ",", body)
        body = re.sub(r"= (?!\w+ ?=)", "=", body)
        if len(m.group().splitlines()) > 1 and not all("=" in tok for tok in body.split()):
            return "[[claim]]"
        return " ".join(f"{opening} {body}".split()) + "]]"

    draft = _TAG_ANYWHERE_PREFIX.sub(lambda m: " ".join(m.group().split()), draft)
    return _WHOLE_TAG.sub(close_up, draft)


def _has_words(text: str, *, in_tag: bool = False) -> bool:
    """Whether it has words; with ``in_tag``, other ones than the inside of a tag."""
    return any(any(ch.isalnum() for ch in tok) and not (in_tag and _TAG_TOKEN.fullmatch(tok))
               for tok in text.split())


def _has_tag_remains(text: str) -> bool:
    """Whether a text without an opening holds a piece of a tag, by what only a tag has:

    - an attribute with a value of the protocol (``type=fact``, ``cite=M0``), or any
      attribute right behind the word ``claim``;
    - any attribute (``id=``, ``type=``, ``cite=``, ``conf=``) that "]]" closes, with nothing
      but other words of a tag in between.

    So ``type=easy``, ``pace=5:30``, a web address and a stray "]]" are prose."""
    attributes, last = False, ""
    for word in text.split():
        if "://" in word:
            attributes = False
        elif _OWN_VALUE.search(word):
            return True
        elif _ATTRIBUTE.match(word):
            attributes = True
            if last.strip("[").casefold() == "claim":
                return True
        elif not _TAG_TOKEN.fullmatch(word):
            attributes = False
        if attributes and "]]" in word:
            return True
        last = word
    return False


def _closes_a_tag(text: str) -> bool:
    """Whether "]]" stands in it that nothing opened."""
    return "]]" in text.split("[[", 1)[0]


def _may_be_abbreviation(word: str, first: bool) -> bool:
    """Whether a full stop behind ``word`` may stand within a sentence, by its form alone: no
    word, one letter, a dot in it ("a.m"), no vowel ("km"), or a short one with a capital
    that does not begin the sentence and ends in a consonant ("Capt")."""
    if not word.isalpha():
        return not word or "." in word
    low = word.casefold()
    return len(word) == 1 or not _VOWELS & set(low) or (
        not first and len(word) <= 5 and word[0].isupper() and low[-1] not in _VOWELS)


def _sentence_ends(text: str, *, strict: bool) -> list[int]:
    """The offsets at which a sentence of ``text`` ends. A sentence ends at ".", "!" or "?"
    before a space, but not at "...", behind an abbreviation of the list or behind the number
    of a list item.

    ``strict`` is for a text that goes out unjudged when it is a sentence of its own: there
    every doubt counts. It also asks for a capital letter (or "¿", "¡") next, and takes no end
    within quotes or brackets, right before the closing one, or behind a word that may be an
    abbreviation."""
    words = list(re.finditer(r"\S+", text))
    capital_next, capital = [], False  # whether the first letter or digit behind each word is one
    for m in reversed(words):
        capital_next.append(capital)
        begin = next((ch for ch in m.group() if ch.isalnum() or ch in "¿¡"), None)
        capital = capital if begin is None else begin.isupper() or begin in "¿¡"
    ends: list[int] = []
    first, depth, quoted = True, 0, False  # within the sentence
    for m, capital in zip(words, reversed(capital_next)):
        core = m.group().rstrip(_CLOSERS)
        bare = core.rstrip(".!?…")
        marks, closers = core[len(bare):], m.group()[len(core):]
        # An opening single quote counts as never closed: the closing one is an apostrophe too.
        depth += m.group().startswith(("'", "‘"))
        for ch in m.group():
            depth = max(0, depth + _OPEN_CLOSE.get(ch, 0))
            quoted ^= ch == '"'
        word = bare.strip(_AROUND_A_WORD)
        low = word.casefold()
        end = bool(marks) and "…" not in marks and ".." not in marks
        if marks == ".":
            end = not (first and word.isdigit() or low in _TITLES or low in _ABBREVIATIONS and (strict or not capital)
                       or strict and _may_be_abbreviation(word, first))
        if strict:
            end = end and capital and not depth and not quoted and not closers.strip(_EMPHASIS)
        if end:
            ends.append(m.end())
            first, depth, quoted = True, 0, False
        elif word:
            first = False
    return ends


def _attrs(blob: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for tok in blob.split():
        if "=" in tok:
            k, v = tok.split("=", 1)
            out[k] = v
    return out


def _join(before: str, after: str) -> str:
    """Two parts of a sentence, without the tag that stood between them."""
    left, right = before.rstrip(), after.lstrip()
    space = (left != before or right != after) and not right.startswith((",", ".", ";", ":", "!", "?", ")"))
    return left + (" " if left and space else "") + right


class _Piece(NamedTuple):
    """A text without a tag, or the tags of one sentence with the text they are for."""
    line: int
    text: str
    tags: tuple[Optional[dict[str, str]], ...] = ()  # the attributes of each; None: not closed


def _read_tag(tag: str) -> tuple[Optional[dict[str, str]], str]:
    """The attributes of a tag and the text behind it. One that is closed but cannot be read
    gets a type that does not exist. One that is not closed has no attributes (None), and its
    text begins at the first word that cannot stand in a tag."""
    m = _TAG.match(tag)
    if m:
        return _attrs(m.group(1)), tag[m.end():]
    m = _WHOLE_TAG.match(tag)
    if m:
        return {"type": ""}, tag[m.end():].lstrip("]")
    inside = tag[_TAG_ANYWHERE_PREFIX.match(tag).end():]
    words = (w for w in re.finditer(r"\S+", inside) if not _TAG_TOKEN.fullmatch(w.group()))
    return None, inside[next((w.start() for w in words), len(inside)):]


def _pieces(draft: str) -> collections.deque[_Piece]:
    """The lines of a draft, blank ones left out. On a line with tags, each tag is for the
    text behind it, up to the next one, and a sentence around a tag is taken whole and in
    its order: the tag also gets the part before it, back to where the sentence before ends
    for certain. Two tags in one sentence stay together. A tag with no words behind it up
    to the end of the line gets no text here (see ``parse_draft``)."""
    out: collections.deque[_Piece] = collections.deque()
    for n, line in enumerate(_on_one_line(draft).splitlines()):
        if not line.strip():
            continue
        cuts = [m.start() for m in _TAG_ANYWHERE_PREFIX.finditer(line)] + [len(line)]
        tags = [_read_tag(line[i:j]) for i, j in zip(cuts, cuts[1:])]
        texts = [line[:cuts[0]], *(text for _, text in tags)]
        whole = "".join(texts)
        last = max((i for i, text in enumerate(texts) if _has_words(text)), default=0)
        ends = collections.deque(_sentence_ends(whole, strict=True) if tags else ())
        group: list[Optional[dict[str, str]]] = []
        text, start, end = texts[0], 0, 0  # of the piece so far; offsets in ``whole``
        for i, (tag, behind) in enumerate(tags):
            here = start + len(texts[i])
            while ends and ends[0] <= here:
                end = ends.popleft()
            within = i < last and bool(whole[end:here].strip())  # a sentence has begun
            if not (group and within and end <= start):
                rest = whole[end:here] if within else ""
                text = text[:len(text) - len(rest)]
                if group or text.strip():
                    out.append(_Piece(n, text, tuple(group)))
                text, group = rest, []
            if not i:  # behind the first tag all is judged: no need to doubt so much
                ends = collections.deque(_sentence_ends(whole, strict=False))
            text, start = _join(text, behind), here
            group.append(tag)
        if group or text.strip():
            out.append(_Piece(n, text, tuple(group)))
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
    meant cannot be told, and a claim that is not judged must not go out.

    Two tags in one sentence are one claim when their type is the same, with the sources of
    both and the lower confidence. Of two types, or when one tag is broken, the sentence is
    left out: under one label a part of it would be judged by the wrong rule."""
    claims: list[Claim] = []
    passthrough: list[tuple[int, str]] = []
    broken = 0
    types = {t.value for t in ClaimType}
    pieces = _pieces(draft)
    above = -1  # the line of the tag before
    unclosed = False  # a tag further up has no closing brackets: they may still come

    def take_before(n: int, lines: int, in_tag: bool) -> str:
        """The untagged text above line ``n`` or before its tag: back to the first words,
        over steps of at most ``lines``, never past another tag."""
        taken: list[str] = []
        while passthrough and passthrough[-1][0] >= max(n - lines, above + 1):
            n, line = passthrough.pop()
            taken.append(line.strip())
            if _has_words(line, in_tag=in_tag):
                break
        return " ".join(reversed(taken))

    def take_after(n: int, lines: int, in_tag: bool) -> str:
        """The same below line ``n``."""
        taken: list[str] = []
        while pieces and not pieces[0].tags and pieces[0].line <= n + lines:
            n = pieces[0].line
            if len(pieces) > 1 and pieces[1].line == n and not _has_words(pieces[1].text):
                break  # the words of another tag
            line = pieces.popleft().text
            taken.append(line.strip())
            if _has_words(line, in_tag=in_tag):
                break
        return " ".join(taken)

    while pieces:
        n, text, tags = pieces.popleft()
        if not tags:
            # Below an unclosed tag, a line that goes on with what can stand in one is its rest.
            if _has_tag_remains(text) or unclosed and (
                    _closes_a_tag(text) or _TAG_TOKEN.fullmatch(text.split(maxsplit=1)[0])):
                broken += 1
            else:
                passthrough.append((n, text))
            continue
        in_tag = None in tags  # then the next lines may begin with the rest of it
        text = text.strip()
        for lines in (1, len(draft)):  # what it touches, else the nearest
            if not _has_words(text):
                around = take_before(n, lines, in_tag), text, take_after(n, lines, in_tag)
                text = " ".join(t for t in around if t)
        above = n
        labels = {None if a is None else a.get("type", "interpretation") for a in tags}
        if (len(labels) > 1 or not labels <= types or not _has_words(text)
                or _has_tag_remains(text) or unclosed and _closes_a_tag(text)):
            broken += len(tags)
            unclosed = unclosed or in_tag
            continue
        confs = [int(a["conf"]) if a.get("conf", "").isdecimal() else None for a in tags]
        claims.append(
            Claim(
                id=tags[0].get("id", f"auto{len(claims)}"),
                type=ClaimType(labels.pop()),
                text=text,
                cites=[c for a in tags for c in a.get("cite", "").split(",") if c],
                confidence=None if None in confs else min(confs),
            )
        )
    return claims, "\n".join(text for _, text in passthrough), broken

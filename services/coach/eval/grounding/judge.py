"""Grounding judge: re-derives each claim's type and checks it against the source
set. One batched LLM call per turn (the seam ``call_llm``, monkeypatched in tests).

Reply format: the verdict JSON first, then a plain-text ``QUESTIONS:`` block with
one demotion question (``<claim_id>: <question>``) per claim the judge marks not
grounded, contradicted or interpretation; none for a grounded fact/conceptual
claim, to keep the reply (and the judge call, 60 s timeout) short. The questions sit
OUTSIDE the JSON on purpose: a question with a stray quote or brace can never
break the verdict parse (a parse error fails the whole gate open, see
integration.maybe_gate). The block is parsed leniently and never raises; a claim
without a usable question falls back to one rewrite call in the gate.

A question line is filed under a claim only when the whole id written on the line
is exactly one of the draft's claim ids and that id uses only ``[A-Za-z0-9_.-]``.
Claim ids come from the coach model and may hold ``:`` or ``|``: with ids ``c1:a``
and ``c1``, the line ``c1:a: q`` must never give ``c1`` the question ``a: q``.
"""
from __future__ import annotations

import json
import re

from eval.llm import call_llm

from .types import Claim, ClaimType, Source, Verdict

_SYSTEM = (
    "You are a grounding judge. For each claim, INDEPENDENTLY re-derive its type "
    "(fact = stated as fact about the user; interpretation = the coach's read; "
    "conceptual = general theory). Do NOT trust the coach's own label.\n"
    "Then judge:\n"
    "- fact/conceptual: is it ENTAILED by at least one cited source listed below? "
    "set grounded true/false. An uncited fact/conceptual claim is grounded=false. "
    "An uncited conceptual claim should be re-derived as 'interpretation'.\n"
    "- interpretation: does it CONTRADICT any source? set contradicts true/false.\n"
    "Also set grounded_by: the list of source ids (e.g. [\"M1\"]) that actually "
    "ENTAIL the claim — a subset of the cited sources. Empty list if none.\n"
    'Return the JSON first, nothing before it: {"verdicts":[{"claim_id","derived_type","grounded",'
    '"grounded_by","contradicts","rationale"}]} with one entry per claim, in order.\n'
    "Then, AFTER the JSON, write a line containing only QUESTIONS: and below it one "
    "line, in order, as <claim_id>: <question>, ONLY for each claim you set "
    "grounded=false, contradicts=true, or derived_type interpretation. Write NO line "
    "for a grounded fact or grounded conceptual claim. The question is what the "
    "coach would ask the user instead: ONE short, open question that surfaces the "
    "coach's read WITHOUT asserting it as the user's reality. Keep the hypothesis, "
    "strip the certainty. Address it to the user, in the language of the claim. "
    "Never mention sources, source ids, claims or this judging. It does not change "
    "the verdict. Plain text, not JSON, one line each."
)

# The marker on its own line, or followed on the same line by the first question
# line ("QUESTIONS: c1: q"); the inline form needs the colon. Stars after the
# colon are eaten only when they close the marker's own opening stars
# ("**QUESTIONS:** c1: q", "*QUESTIONS:* c1: q"), so "QUESTIONS: **c1**: q"
# leaves the bold id to the line parser; an unclosed opening ("**QUESTIONS: c1:
# q", "*QUESTIONS: c1: q") is accepted as before.
_MARKER_RE = re.compile(
    r"^[ \t]*(?:"
    r"\**[ \t]*QUESTIONS:?[ \t]*\**[ \t]*$"
    r"|(?:"
    r"\*\*[ \t]*QUESTIONS:[ \t]*\*\*"
    r"|\*\*[ \t]*QUESTIONS[ \t]*\*\*:"
    r"|\*(?!\*)[ \t]*QUESTIONS:[ \t]*\*(?!\*)"
    r"|\*(?!\*)[ \t]*QUESTIONS[ \t]*\*:"
    r"|\**[ \t]*QUESTIONS:"
    r")[ \t]*(?=\S)"
    r")",
    re.MULTILINE | re.IGNORECASE,
)
# The only characters a claim id may have to take a judge question.
SAFE_CLAIM_ID_RE = re.compile(r"[A-Za-z0-9_.\-]+")
# Wrapper characters a line shape strips around an id (**c1**, <c1>, [c1]).
_ID_WRAP_CHARS = "*<>[]"
# A separator left in front of the question text ("[c1] - q", "c1: — q").
_LEAD_SEP_RE = re.compile(r"^(?:[:|—–][ \t]*|-[ \t]+)+")


def claim_id_core(cid: str) -> str:
    """The id with any wrapper characters stripped from both ends: ``<c1>``,
    ``**c1**`` and ``[c1`` all have the core ``c1``."""
    return str(cid).strip().strip(_ID_WRAP_CHARS).strip()


def ambiguous_claim_ids(claim_ids) -> set[str]:
    """Draft ids that share a core with another, different draft id.

    A line shape strips the wrapper before the id is compared, so with draft ids
    ``c1`` and ``<c1>`` the line ``<c1>: q`` is filed under ``c1``. No question
    can be told apart between such ids: none of them takes a judge question.
    """
    by_core: dict[str, set[str]] = {}
    for cid in claim_ids:
        by_core.setdefault(claim_id_core(cid), set()).add(str(cid))
    return {cid for ids in by_core.values() if len(ids) > 1 for cid in ids}


def strip_leading_separator(q: str) -> str:
    return _LEAD_SEP_RE.sub("", q.strip(), count=1).strip()
# An optional list marker: "- ", "* ", "• ", "1. ", "1) ".
_LIST_RE = re.compile(r"^(?:[-*•][ \t]+|\d+[.)][ \t]+)")
# Between id and question: ":" or "|" (spaces optional before, required after),
# or an em/en dash with spaces around it.
_SEP = r"(?:[ \t]*[:|]|[ \t]+[—–])[ \t]+"
# Shapes of the id at the start of a line. Every shape captures the WHOLE id as
# written (any non-space characters), so an id holding ":" or "|" is read whole
# and then compared with the draft ids, never cut at its first separator.
_QLINE_RES = (
    re.compile(r"^\*\*([^\s*]+)\*\*" + _SEP + r"(.*)$"),                  # **c1**: q
    re.compile(r"^\*\*([^\s*]+?)[ \t]*[:|]\*\*[ \t]+(.*)$"),              # **c1:** q
    re.compile(r"^<([^\s<>]+)>" + _SEP + r"(.*)$"),                       # <c1>: q
    re.compile(r"^\[([^\s\[\]]+)\](?:" + _SEP + r"|[ \t]+)(.*)$"),       # [c1] q, [c1]: q
    re.compile(r"^(\S+?)" + _SEP + r"(.*)$"),                              # c1: q, c1 | q, c1 — q
)

def _fmt_sources(sources: list[Source]) -> str:
    if not sources:
        return "(none)"
    return "\n".join(f"[{s.id}] (tier{s.tier},{s.kind}) {s.text[:400]}" for s in sources)


def _fmt_claims(claims: list[Claim]) -> str:
    return "\n".join(
        f'{c.id} | label={c.type.value} | cites={",".join(c.cites) or "-"} | text="{c.text}"'
        for c in claims
    )


def judge_claims(
    claims: list[Claim], sources: list[Source], *, model: str = "claude-sonnet-4-6"
) -> list[Verdict]:
    if not claims:
        return []
    user = f"SOURCES:\n{_fmt_sources(sources)}\n\nCLAIMS:\n{_fmt_claims(claims)}"
    raw = call_llm(system=_SYSTEM, user=user, model=model, kind="judge")
    verdict_part, question_part = split_reply(raw)
    data = _parse_verdict_json(verdict_part)
    questions = parse_questions(question_part, [c.id for c in claims])
    verdicts: list[Verdict] = []
    for v in data["verdicts"]:
        gb = v.get("grounded_by") or []
        if not isinstance(gb, list):
            gb = []
        verdicts.append(
            Verdict(
                claim_id=v["claim_id"],
                derived_type=ClaimType(v["derived_type"]),
                grounded=bool(v.get("grounded", False)),
                contradicts=bool(v.get("contradicts", False)),
                rationale=v.get("rationale", ""),
                grounded_by=[str(x) for x in gb],
                question=questions.get(str(v["claim_id"])),
            )
        )
    return verdicts


def split_reply(raw: str) -> tuple[str, str]:
    """Split a judge reply into (verdict part, questions part).

    The split is at the first ``QUESTIONS:`` line that comes after the first
    ``{``. Without such a line the whole reply is the verdict part (the old
    format), so the verdict JSON is parsed from exactly the text it was before.
    """
    start = raw.find("{")
    if start == -1:
        return raw, ""
    m = _MARKER_RE.search(raw, start)
    if m is None:
        return raw, ""
    return raw[: m.start()], raw[m.end():]


def _parse_verdict_json(text: str) -> dict:
    """Parse the verdict JSON object as before: first ``{`` to last ``}``.

    Second try, only when that fails: decode the first complete JSON object and
    ignore what follows it (e.g. question lines with a brace, written after the
    JSON without the marker line). A reply whose JSON itself is broken still
    raises, as before.
    """
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise ValueError(f"judge returned no JSON object: {text[:300]}")
    try:
        return json.loads(text[start : end + 1])
    except json.JSONDecodeError as first:
        try:
            data, _ = json.JSONDecoder().raw_decode(text, start)
        except json.JSONDecodeError:
            raise first from None
        if not isinstance(data, dict):
            raise first from None
        return data


def parse_questions(text: str, claim_ids=None) -> dict[str, str]:
    """``{claim_id: question}`` from the QUESTIONS block. Never raises.

    Lenient about the shape of a line (list markers, ``**c1**:``, ``<c1>: <q>``,
    ``[c1] q``, ``c1 — q``), strict about its id: a line counts only when the
    whole id on it is a safe id (``SAFE_CLAIM_ID_RE``) and, when ``claim_ids`` is
    given, exactly one of them. Unknown lines are skipped, the first line per
    claim wins, and whether a question is usable is the gate's call.
    """
    out: dict[str, str] = {}
    try:
        known = None if claim_ids is None else {str(c) for c in claim_ids}
        for line in (text or "").splitlines():
            parsed = _parse_line(line)
            if parsed is None:
                continue
            cid, q = parsed
            if not SAFE_CLAIM_ID_RE.fullmatch(cid):
                continue
            if known is not None and cid not in known:
                continue
            if cid not in out:
                out[cid] = q
    except Exception:  # noqa: BLE001 - a bad question must never cost the verdicts
        return {}
    return out


def _parse_line(line: str):
    """``(id as written, question)`` for one question line, or None."""
    line = _LIST_RE.sub("", line.strip(), count=1)
    for rx in _QLINE_RES:
        m = rx.match(line)
        if m:
            q = strip_leading_separator(m.group(2))
            # the prompt's own template echoed: "<c1>: <question>"
            if len(q) > 1 and q.startswith("<") and q.endswith(">"):
                q = q[1:-1].strip()
            return m.group(1), q
    return None

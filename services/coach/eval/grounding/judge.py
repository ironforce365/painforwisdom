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

_MARKER_RE = re.compile(r"^[ \t]*\**[ \t]*QUESTIONS:?[ \t]*\**[ \t]*$", re.MULTILINE | re.IGNORECASE)
_QLINE_RE = re.compile(r"^[ \t]*(?:[-*][ \t]+)?([A-Za-z0-9_.\-]+)[ \t]*[:|][ \t]*(.*?)[ \t]*$")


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
    questions = parse_questions(question_part)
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


def parse_questions(text: str) -> dict[str, str]:
    """``{claim_id: question}`` from the QUESTIONS block. Never raises.

    Lenient by design: unknown lines are skipped, the first line per claim wins,
    and whether a question is usable is the gate's call, not the parser's.
    """
    out: dict[str, str] = {}
    try:
        for line in (text or "").splitlines():
            m = _QLINE_RE.match(line)
            if not m:
                continue
            cid, q = m.group(1), m.group(2)
            if cid not in out:
                out[cid] = q
    except Exception:  # noqa: BLE001 - a bad question must never cost the verdicts
        return {}
    return out

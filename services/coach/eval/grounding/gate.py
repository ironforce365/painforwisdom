"""Gate orchestration: segment -> judge -> decide -> rewrite -> log -> reassemble.

judge_fn / rewrite_fn are injectable so tests run offline. Defaults use the real
subscription-backed judge and rewriter.

A demoted claim takes the demotion question the judge wrote for it in its one
call (``Verdict.question``) when that question is usable, the claim id is safe
and not repeated, and the judge was asked for a question for that verdict; only
otherwise is ``rewrite_fn`` called (one more sequential ``claude -p`` per claim). A claim with
no verdict at all keeps the old fail-safe: demote via ``rewrite_fn``.
"""
from __future__ import annotations

import re
from collections import Counter
from typing import Callable, Optional

from shared.perf import perf_annotate

from .corpus import RegressionCorpus
from .decide import decide
from .judge import _SYSTEM as _JUDGE_SYSTEM
from .judge import (
    SAFE_CLAIM_ID_RE,
    ambiguous_claim_ids,
    claim_id_core,
    judge_claims,
    strip_leading_separator,
)
from .rewriter import demote_to_question
from .segmenter import segment, strip_claim_tags
from .types import Action, ClaimType, Decision, GateResult, Source
from .validations import PendingValidations

# The rewriter's output has no length check in code; its prompt asks for "ONE
# short, open question". A judge question is held to an explicit cap instead:
# anything longer is treated as unusable and the claim falls back to the rewriter.
MAX_QUESTION_CHARS = 200


# Words = whitespace-separated tokens that contain a letter, so "¿Qué sentiste?"
# counts two, and "N/A?" (one token) or a bare "?" (none) stay below the minimum.
MIN_QUESTION_WORDS = 2
# A source id (M1 memory, D3 doctrine, S1 legacy) leaks the judge's input. Upper
# case always counts. A lower-case token counts only when upper-cased it is one of
# the source ids the judge was shown: this draft's sources and cites, plus the
# ids in the judge's own system prompt (its example [\"M1\"] is on every call,
# so "m1" counts even on a doctrine-only turn). "m2" in "¿Cuántos m2 tiene tu
# piso?" is square metres unless M2 was shown.
_SOURCE_ID_RE = re.compile(r"\b[MDS]\d+\b")
_ID_TOKEN_RE = re.compile(r"\b[A-Za-z]+\d+\b")
PROMPT_SOURCE_IDS = frozenset(_SOURCE_ID_RE.findall(_JUDGE_SYSTEM))
# Words that betray the judging rather than talk to the user. "grounded" is not
# one: "What helps you feel grounded right now?" is a coaching question.
_JUDGING_WORDS_RE = re.compile(
    r"\b(claim|claims|source|sources|verdict)\b", re.IGNORECASE
)
# One layer of wrapping a model may put around the whole question, stripped
# before the checks, after the straight quotes.
_WRAPPERS = (
    ("**", "**"),
    ("“", "”"),  # curly double quotes
    ("‘", "’"),  # curly single quotes
    ("«", "»"),  # guillemets
    ("(", ")"),
)


# An apostrophe inside a word ("Don’t") is not a closing curly quote.
_APOSTROPHE_RE = re.compile(r"(?<=\w)’(?=\w)")


def _unwrap(q: str) -> str:
    """Strip straight quotes, a leading separator, then one clean outer pair.

    Clean = the text starts with the opening and ends with the closing, and
    neither appears inside ("**Is it** fine?**" and "(Is it) fine (now?)" are
    not one pair: they are left as they are and the checks see them whole).
    """
    q = strip_leading_separator(q.strip().strip('"').strip())
    for left, right in _WRAPPERS:
        if len(q) > len(left) + len(right) and q.startswith(left) and q.endswith(right):
            inner = q[len(left):-len(right)]
            seen = _APOSTROPHE_RE.sub("", inner) if right == "’" else inner
            if left in seen or right in seen:
                return q
            return inner.strip()
    return q


def _leaks_source_id(q: str, source_ids) -> bool:
    if _SOURCE_ID_RE.search(q):
        return True
    known = {str(s).upper() for s in (source_ids or ())} | PROMPT_SOURCE_IDS
    return any(tok.upper() in known for tok in _ID_TOKEN_RE.findall(q))


def _starts_with_claim_id(q: str, claim_ids) -> bool:
    """The text opens with a draft claim id (bare or wrapped) and a separator
    (":", "|", em or en dash): a question line inside the question."""
    head = q.lstrip("*<[ \t")
    for core in {claim_id_core(c) for c in claim_ids if claim_id_core(c)}:
        if re.match(re.escape(core) + r"[*>\]]*[ \t]*[:|—–]", head):
            return True
    return False


def _word_count(q: str) -> int:
    return sum(1 for tok in q.split() if any(ch.isalpha() for ch in tok))


def usable_question(q: object, *, source_ids=(), claim_ids=()) -> Optional[str]:
    """The judge's question normalised as the rewriter's output is, or None.

    Normalised = surrounding straight quotes and a leading separator stripped,
    then one clean outer layer of wrapping (curly quotes, guillemets,
    parentheses, **bold**). Usable = one line, exactly one question mark and it
    ends the text, at least MIN_QUESTION_WORDS words with a letter, at most
    MAX_QUESTION_CHARS, and nothing that belongs to the gate rather than the
    user: no claim tag, no angle-bracket markup, no upper-case source id (M1, D3,
    S1) and no token that upper-cased is one of ``source_ids`` or of
    PROMPT_SOURCE_IDS (ids in the judge's system prompt), none of the words
    claim(s), source(s), verdict, and no opening "<draft claim id>:" (``claim_ids``;
    also with "|", an em or en dash). None sends the claim to the rewriter.
    """
    if not isinstance(q, str):
        return None
    q = _unwrap(q)
    if not q or len(q) > MAX_QUESTION_CHARS:
        return None
    if "\n" in q or "\r" in q or "[[" in q or "]]" in q:
        return None
    if q.count("?") != 1 or not q.endswith("?"):
        return None
    if _word_count(q) < MIN_QUESTION_WORDS:
        return None
    if "<" in q or ">" in q:
        return None
    if _leaks_source_id(q, source_ids) or _JUDGING_WORDS_RE.search(q):
        return None
    if _starts_with_claim_id(q, claim_ids):
        return None
    return q


def _asked_for_question(v) -> bool:
    """The judge prompt's own rule: a question line only for a claim it set not
    grounded, contradicted, or interpretation. A line written anyway for a
    grounded fact or grounded conceptual claim is off that protocol and is never
    shown; if decide demotes the claim (typed mode), the rewriter writes it."""
    return (not v.grounded) or v.contradicts or v.derived_type is ClaimType.INTERPRETATION


def _judge_question(c, v, *, unsafe_ids, claim_ids, source_ids) -> Optional[str]:
    """The judge's question for demoted claim ``c``, or None (-> rewriter).

    None when the id is in ``unsafe_ids`` (repeated in the draft, or sharing its
    core with another draft id, e.g. ``c1`` and ``<c1>``), when the id has a
    character outside ``[A-Za-z0-9_.-]`` (the parser cannot file a line under it
    safely), when the judge was not asked for a question for this verdict, or
    when the question is not usable.
    """
    if c.id in unsafe_ids or not SAFE_CLAIM_ID_RE.fullmatch(c.id or ""):
        return None
    if not _asked_for_question(v):
        return None
    return usable_question(getattr(v, "question", None),
                           source_ids=source_ids, claim_ids=claim_ids)


def run_gate(
    draft: str,
    sources: list[Source],
    *,
    temperature: int,
    judge_fn: Callable = judge_claims,
    rewrite_fn: Callable = demote_to_question,
    corpus: Optional[RegressionCorpus] = None,
    validations: Optional[PendingValidations] = None,
    ts: str = "",
    thread_id: str = "",
    user_id: str = "",
) -> GateResult:
    claims, passthrough = segment(draft)
    # Counts for the enclosing gate_judge perf line (numbers only). Annotated in
    # finally so a failing gate still reports how far it got.
    counts = {"claims": len(claims), "demoted": 0, "rewrites": 0}
    try:
        return _run(
            claims, passthrough, sources, counts,
            temperature=temperature, judge_fn=judge_fn, rewrite_fn=rewrite_fn,
            corpus=corpus, validations=validations, ts=ts, thread_id=thread_id,
            user_id=user_id,
        )
    finally:
        perf_annotate(**counts)


def _run(
    claims, passthrough, sources, counts, *, temperature, judge_fn, rewrite_fn,
    corpus, validations, ts, thread_id, user_id,
) -> GateResult:
    def rewrite(c):
        counts["rewrites"] += 1
        return rewrite_fn(c, sources)

    verdicts = {v.claim_id: v for v in judge_fn(claims, sources)}
    # Claim ids come from the coach model and can repeat. A judge question is
    # keyed by id, so it cannot be told apart between claims sharing one: those
    # claims never take a judge question and each gets its own rewrite.
    repeated_ids = {cid for cid, n in Counter(c.id for c in claims).items() if n > 1}
    # Same for ids that differ only by a wrapper (c1 and <c1>, **c1**, [c1): the
    # line parser strips the wrapper, so their lines cannot be told apart either.
    claim_ids = [c.id for c in claims]
    unsafe_ids = repeated_ids | ambiguous_claim_ids(claim_ids)
    # Every id the judge saw: the sources and each claim's cite list (the judge
    # prompt shows "cites=M7" even when M7 is not among the sources).
    source_ids = [s.id for s in sources] + [cid for c in claims for cid in c.cites]
    # id -> kind, so decide() can enforce "a fact needs a MEMORY source".
    source_kinds = {s.id: s.kind for s in sources}
    out_lines: list[str] = []
    decisions: list[Decision] = []
    logged: list[str] = []

    for c in claims:
        v = verdicts.get(c.id)
        if v is None:
            # Fail-safe: no verdict -> demote (always via the rewriter).
            counts["demoted"] += 1
            q = rewrite(c)
            out_lines.append(q)
            decisions.append(Decision(c.id, Action.DEMOTE, q))
            continue
        d = decide(v, confidence=c.confidence, temperature=temperature, source_kinds=source_kinds)
        if d.action is Action.ASSERT:
            out_lines.append(c.text)
        elif d.action is Action.STATE_AS_READ:
            out_lines.append(f"My read: {c.text}")
            if validations is not None:
                # a stated read implicitly invites confirmation — remember it so
                # the user's answer can be matched and logged (Stream 2)
                validations.open({
                    "ts": ts,
                    "thread_id": thread_id,
                    "user_id": user_id,
                    "claim_id": c.id,
                    "claim_text": c.text,
                    "claim_type": v.derived_type.value,
                    "confidence": c.confidence,
                    "action": Action.STATE_AS_READ.value,
                    "question": "",
                })
        else:  # DEMOTE
            counts["demoted"] += 1
            judge_q = _judge_question(c, v, unsafe_ids=unsafe_ids, claim_ids=claim_ids,
                                      source_ids=source_ids)
            q = judge_q or rewrite(c)
            d.question = q
            out_lines.append(q)
            if corpus is not None:
                corpus.append(
                    {
                        "claim_id": c.id,
                        "signal": "catch",
                        "claim_text": c.text,
                        "type": v.derived_type.value,
                        "cited_sources": c.cites,
                        "demoted_question": q,
                        "judge_rationale": v.rationale,
                        "thread_id": thread_id,
                        "user_id": user_id,
                    }
                )
                logged.append(c.id)
            if validations is not None:
                validations.open({
                    "ts": ts,
                    "thread_id": thread_id,
                    "user_id": user_id,
                    "claim_id": c.id,
                    "claim_text": c.text,
                    "claim_type": v.derived_type.value,
                    "confidence": c.confidence,
                    "action": Action.DEMOTE.value,
                    "question": q,
                })
        decisions.append(d)

    if passthrough:
        out_lines.append(passthrough)
    # Last line of defence: never let a tag reach the user, even if one slipped
    # through normalization (malformed marker, unexpected shape). Claim/question
    # text is already clean, so on well-formed output this is a no-op.
    message = strip_claim_tags("\n".join(out_lines))
    return GateResult(message=message, decisions=decisions, logged_ids=logged)

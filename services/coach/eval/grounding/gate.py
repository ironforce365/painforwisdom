"""Gate orchestration: segment -> judge -> decide -> rewrite -> log -> reassemble.

judge_fn / rewrite_fn are injectable so tests run offline. Defaults use the real
subscription-backed judge and rewriter.

A demoted claim takes the demotion question the judge wrote for it in its one
call (``Verdict.question``) when that question is usable; only otherwise is
``rewrite_fn`` called (one more sequential ``claude -p`` per claim). A claim with
no verdict at all keeps the old fail-safe: demote via ``rewrite_fn``.
"""
from __future__ import annotations

import re
from collections import Counter
from typing import Callable, Optional

from shared.perf import perf_annotate

from .corpus import RegressionCorpus
from .decide import decide
from .judge import judge_claims
from .rewriter import demote_to_question
from .segmenter import segment, strip_claim_tags
from .types import Action, Decision, GateResult, Source
from .validations import PendingValidations

# The rewriter's output has no length check in code; its prompt asks for "ONE
# short, open question". A judge question is held to an explicit cap instead:
# anything longer is treated as unusable and the claim falls back to the rewriter.
MAX_QUESTION_CHARS = 200


MIN_QUESTION_WORDS = 3
_WORD_RE = re.compile(r"\w+")
# A source id (M1 memory, D3 doctrine, S1 legacy) leaks the judge's input.
_SOURCE_ID_RE = re.compile(r"\b[MDS]\d+\b")
# Words that betray the judging rather than talk to the user.
_JUDGING_WORDS_RE = re.compile(
    r"\b(claim|claims|source|sources|grounded|verdict)\b", re.IGNORECASE
)


def usable_question(q: object) -> Optional[str]:
    """The judge's question normalised as the rewriter's output is, or None.

    Usable = one line, exactly one question mark and it ends the text, at least
    MIN_QUESTION_WORDS words, at most MAX_QUESTION_CHARS, and nothing that
    belongs to the gate rather than the user: no claim tag, no angle-bracket
    markup, no source id, none of the words claim/source/grounded/verdict.
    None sends the claim to the rewriter.
    """
    if not isinstance(q, str):
        return None
    q = q.strip().strip('"').strip()
    if not q or len(q) > MAX_QUESTION_CHARS:
        return None
    if "\n" in q or "\r" in q or "[[" in q or "]]" in q:
        return None
    if q.count("?") != 1 or not q.endswith("?"):
        return None
    if len(_WORD_RE.findall(q)) < MIN_QUESTION_WORDS:
        return None
    if "<" in q or ">" in q:
        return None
    if _SOURCE_ID_RE.search(q) or _JUDGING_WORDS_RE.search(q):
        return None
    return q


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
            judge_q = None if c.id in repeated_ids else usable_question(getattr(v, "question", None))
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

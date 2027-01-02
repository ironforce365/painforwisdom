"""Gate orchestration: segment -> judge -> decide -> rewrite -> log -> reassemble.

judge_fn / rewrite_fn are injectable so tests run offline. Defaults use the real
subscription-backed judge and rewriter.

A demoted claim takes the demotion question the judge wrote for it in its own
call (``Verdict.question``) when every claim id of the draft is safe
(``draft_ids_take_judge_questions``), the judge was asked for a question for that
verdict and the question is usable; only otherwise is ``rewrite_fn`` called (one
more sequential ``claude -p`` per claim). A claim the judge was shown and gave no verdict
on keeps the old fail-safe: demote via ``rewrite_fn``.

The judge works in two calls at the same time (``judge.judge_claims``). When one of them
fails or is cut, its claims were not judged: they are left out, without a rewrite (the user
has already waited for the whole time limit) and without a decision, and count in
``removed``. The claims of the other call are gated as usual.

Verdicts are matched by claim id, and the ids come from the coach model. When two are
equal, ignoring case, the later claims get a new id before the judge sees them
(``_with_unique_ids``), so no claim is sent on the verdict of another. When the judge
gives one id several verdicts, the strictest decision holds.

A demoted claim is never sent as the coach wrote it. When its rewrite raises, times
out or gives no words, its line is left out and the rest stays gated
(``Decision.question`` is then None). After a rewrite that raised, no other is tried in
that turn: each may take the full timeout while the user waits. A broken claim tag is
left out with its claim the same way (``bad_tags`` on the perf line). A corpus or validations store
that cannot be written is logged and skipped (``store_failed``): the reply stays gated. When
the judge or the gate itself fails, ``integration.maybe_gate`` leaves every tagged claim out
(``without_claims``).
"""
from __future__ import annotations

import logging
import re
from dataclasses import replace
from typing import Callable, Optional

from shared.perf import perf_annotate

from .corpus import RegressionCorpus
from .decide import decide
from .judge import _SYSTEM as _JUDGE_SYSTEM
from .judge import judge_claims, strip_leading_separator
from .rewriter import demote_to_question
from .segmenter import parse_draft, strip_claim_tags
from .types import Action, Claim, ClaimType, Decision, GateResult, Source, Verdict
from .validations import PendingValidations

_LOG = logging.getLogger(__name__)

# What the user gets when every line of the reply was left out. It states nothing. In the
# two languages of the pilot, as agent.failures; the draft is in the user's language.
NOTHING_LEFT = "Tell me a bit more about that, in your own words."
NOTHING_LEFT_ES = "Cuéntame un poco más sobre eso, con tus palabras."
_ES_WORDS_RE = re.compile(r"\b(?:que|de|el|la|los|las|en|un|una|tu|te|es|por|con|para|y)\b", re.IGNORECASE)
_EN_WORDS_RE = re.compile(r"\b(?:the|you|your|and|of|to|is|in|that|a|was|it|on|for)\b", re.IGNORECASE)


def _nothing_left(draft: str) -> str:
    spanish = len(_ES_WORDS_RE.findall(draft)) > len(_EN_WORDS_RE.findall(draft))
    return NOTHING_LEFT_ES if spanish else NOTHING_LEFT


def without_claims(draft: str) -> tuple[str, int]:
    """The reply with every tagged claim left out, and how many those were: what is sent
    when the gate has no verdicts. What the coach did not tag stays, as on every turn."""
    claims, passthrough, broken = parse_draft(draft)
    message = strip_claim_tags(passthrough)
    return (message if _word_count(message) else _nothing_left(strip_claim_tags(draft))), len(claims) + broken


# The rewriter's output has no length check in code; its prompt asks for "ONE
# short, open question". A judge question is held to an explicit cap instead:
# anything longer is treated as unusable and the claim falls back to the rewriter.
MAX_QUESTION_CHARS = 200


# A claim id that can take a judge question: only [A-Za-z0-9_.-], beginning and
# ending with a letter or digit. Judge questions are used for a draft only when
# EVERY claim id of the draft is such an id and no two are equal ignoring case
# (draft_ids_take_judge_questions). One id that fails, and every demoted claim of
# the draft goes to the rewriter, exactly as before the judge wrote questions:
# with ids "c1" and "c1:" the judge's lines cannot be told apart safely.
DRAFT_CLAIM_ID_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_.\-]*[A-Za-z0-9])?")


def draft_ids_take_judge_questions(claim_ids) -> bool:
    ids = [str(c) for c in claim_ids]
    if not all(DRAFT_CLAIM_ID_RE.fullmatch(c) for c in ids):
        return False
    return len({c.casefold() for c in ids}) == len(ids)


def _with_unique_ids(claims: list[Claim]) -> list[Claim]:
    """The claims with no two ids equal ignoring case. The first of equal ids keeps it, each
    later one gets ``<id>-2``, ``<id>-3``, ...: the first that no claim of the draft has,
    the ``auto<n>`` ids of the parser included. Without equal ids nothing changes, and so
    neither does the judge prompt."""
    taken = {c.id.casefold() for c in claims}
    seen: set[str] = set()
    out: list[Claim] = []
    for c in claims:
        if c.id.casefold() in seen:
            n = 2
            while f"{c.id}-{n}".casefold() in taken:
                n += 1
            c = replace(c, id=f"{c.id}-{n}")
            taken.add(c.id.casefold())
        seen.add(c.id.casefold())
        out.append(c)
    return out


# Of several verdicts on one claim the first in this order holds.
_STRICTEST_FIRST = (Action.DEMOTE, Action.STATE_AS_READ, Action.ASSERT)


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


# The first word of the question: leading wrappers and punctuation skipped, then
# letters, digits, "_", "." and "-" up to the first other character (a space, a
# wrapper, ":", "|", a dash), then a trailing ".", "_" or "-" dropped. "[c2] q",
# "**c2**: q", "C2: q", "c2 q", "c2. q", "c2|q" all give "c2".
_FIRST_WORD_RE = re.compile(r"[\W_]*([\w.\-]+)")


def _starts_with_claim_id(q: str, claim_ids) -> bool:
    """The question's first word is a draft claim id, ignoring case: it would
    show the user a claim id, whatever follows it."""
    m = _FIRST_WORD_RE.match(q)
    if not m:
        return False
    first = m.group(1).rstrip("._-").casefold()
    return bool(first) and first in {str(c).casefold() for c in claim_ids}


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
    claim(s), source(s), verdict, and a first token that is not a draft claim id
    (``claim_ids``; ignoring case, wrappers and punctuation around it). None sends
    the claim to the rewriter.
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


def _asked_for_question(v, label) -> bool:
    """The judge prompt's own rule: a question line only for a claim it set not
    grounded, contradicted, or interpretation, or that the coach labelled conceptual
    and it calls a fact (decide may demote that one although it is grounded). A line
    written anyway for another grounded fact or grounded conceptual claim is off that
    protocol and is never shown; if decide demotes the claim (typed mode), the
    rewriter writes it."""
    return (
        (not v.grounded) or v.contradicts or v.derived_type is ClaimType.INTERPRETATION
        or (label is ClaimType.CONCEPTUAL and v.derived_type is ClaimType.FACT)
    )


def _judge_question(v, *, label, ids_safe, claim_ids, source_ids) -> Optional[str]:
    """The judge's question for a demoted claim, or None (-> rewriter).

    None when the draft's ids are not all safe (``ids_safe`` is
    ``draft_ids_take_judge_questions`` of the draft), when the judge was not
    asked for a question for this verdict, or when the question is not usable.
    """
    if not ids_safe:
        return None
    if not _asked_for_question(v, label):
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
    claims, passthrough, broken = parse_draft(draft)
    # Counts for the enclosing gate_judge perf line (numbers only). Annotated in
    # finally so a failing gate still reports how far it got.
    counts = {"claims": len(claims) + broken, "demoted": 0, "rewrites": 0, "removed": broken}
    if broken:
        counts["bad_tags"] = broken
        _LOG.warning("%d broken claim tags left out", broken)
    try:
        return _run(
            draft, claims, passthrough, sources, counts,
            temperature=temperature, judge_fn=judge_fn, rewrite_fn=rewrite_fn,
            corpus=corpus, validations=validations, ts=ts, thread_id=thread_id,
            user_id=user_id,
        )
    finally:
        perf_annotate(**counts)


def _run(
    draft, claims, passthrough, sources, counts, *, temperature, judge_fn, rewrite_fn,
    corpus, validations, ts, thread_id, user_id,
) -> GateResult:
    rewriter_broken = False

    def rewrite(c) -> Optional[str]:
        """The question for a demoted claim, or None: its line is then left out."""
        nonlocal rewriter_broken
        q = None
        if not rewriter_broken:
            counts["rewrites"] += 1
            try:
                q = rewrite_fn(c, sources)
            except Exception as e:  # noqa: BLE001 - the claim must not go out instead
                rewriter_broken = True
                _LOG.warning("rewrite failed (%s); leaving demoted claims out", type(e).__name__)
        if isinstance(q, str) and _word_count(q):
            return q
        counts["removed"] += 1
        return None

    def store(write: Callable, record: dict) -> None:
        """Bookkeeping: a full disk must not cost the reply its checks."""
        try:
            write(record)
        except Exception as e:  # noqa: BLE001
            counts["store_failed"] = 1
            _LOG.error("cannot write a grounding record (%s)", type(e).__name__)

    # Claim ids come from the coach model. A judge question is keyed by id: when
    # any id of the draft is unsafe (a character outside [A-Za-z0-9_.-], a
    # non-alphanumeric first or last character, or equal to another ignoring
    # case, which covers a repeated id), no claim of the draft takes a judge
    # question and every demoted claim gets its own rewrite. Asked of the ids as the
    # coach wrote them: a new id below does not make the draft safe.
    claim_ids = [c.id for c in claims]
    ids_safe = draft_ids_take_judge_questions(claim_ids)
    claims = _with_unique_ids(claims)
    judged = judge_fn(claims, sources)
    unjudged: set[str] = getattr(judged, "unjudged", set())  # a plain list: every call answered
    counts["removed"] += len(unjudged)
    verdicts: dict[str, list[Verdict]] = {}
    for v in judged:
        verdicts.setdefault(v.claim_id, []).append(v)
    # Every id the judge saw: the sources and each claim's cite list (the judge
    # prompt shows "cites=M7" even when M7 is not among the sources).
    source_ids = [s.id for s in sources] + [cid for c in claims for cid in c.cites]
    # id -> kind, so decide() can enforce "a fact needs a MEMORY source".
    source_kinds = {s.id: s.kind for s in sources}
    out_lines: list[str] = []
    decisions: list[Decision] = []
    logged: list[str] = []

    for c in claims:
        if c.id in unjudged:
            continue
        if c.id not in verdicts:
            # Fail-safe: no verdict -> demote (always via the rewriter).
            counts["demoted"] += 1
            q = rewrite(c)
            if q:
                out_lines.append(q)
            decisions.append(Decision(c.id, Action.DEMOTE, q))
            continue
        decided = [(decide(v, confidence=c.confidence, temperature=temperature, source_kinds=source_kinds,
                           label=c.type), v) for v in verdicts[c.id]]
        d, v = min(decided, key=lambda pair: _STRICTEST_FIRST.index(pair[0].action))
        if d.action is Action.ASSERT:
            out_lines.append(c.text)
        elif d.action is Action.STATE_AS_READ:
            out_lines.append(f"My read: {c.text}")
            if validations is not None:
                # a stated read implicitly invites confirmation — remember it so
                # the user's answer can be matched and logged (Stream 2)
                store(validations.open, {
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
            judge_q = _judge_question(v, label=c.type, ids_safe=ids_safe, claim_ids=claim_ids,
                                      source_ids=source_ids)
            q = judge_q or rewrite(c)
            d.question = q
            if q:
                out_lines.append(q)
            if corpus is not None:
                store(
                    corpus.append,
                    {
                        "claim_id": c.id,
                        "signal": "catch",
                        "claim_text": c.text,
                        "type": v.derived_type.value,
                        "cited_sources": c.cites,
                        "demoted_question": q or "",
                        "judge_rationale": v.rationale,
                        "thread_id": thread_id,
                        "user_id": user_id,
                    }
                )
                logged.append(c.id)
            if validations is not None and q:  # the user can only answer what they were asked
                store(validations.open, {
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
    if counts["removed"] and not _word_count(message):
        message = _nothing_left(strip_claim_tags(draft))
    return GateResult(message=message, decisions=decisions, logged_ids=logged)

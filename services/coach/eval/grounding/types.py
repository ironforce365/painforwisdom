"""Core types for the grounding gate."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional


# Source kinds that carry epistemic ROLE (Stream 3 — doctrine vs. memory).
# A fact about the user may only be grounded in a MEMORY source (what the user
# actually said, conversation-derived) or in the user's own words of this
# conversation: the USER_MESSAGE source (the message being answered, raw) and the
# EARLIER_MESSAGE sources (the user's messages before it). A DOCTRINE source
# (distilled, de-personalised vault wisdom) may only ground conceptual/principle
# claims, and the user's own words never ground one. Other kind strings (debrief,
# vault_entry, …) are "untyped" and keep legacy behaviour.
KIND_DOCTRINE = "doctrine"
KIND_MEMORY = "memory"
KIND_USER_MESSAGE = "user_message"
KIND_EARLIER_MESSAGE = "earlier_user_message"
USER_WORDS_KINDS = frozenset({KIND_USER_MESSAGE, KIND_EARLIER_MESSAGE})


class ClaimType(str, Enum):
    FACT = "fact"                    # stated as fact about the user
    INTERPRETATION = "interpretation"  # the coach's read, beyond the literal source
    CONCEPTUAL = "conceptual"        # general/theoretical, not user-specific


class Action(str, Enum):
    ASSERT = "assert"                # send as-is
    STATE_AS_READ = "state_as_read"  # interpretation above temperature -> "My read: ..."
    DEMOTE = "demote"                # rewrite to a question


@dataclass
class Source:
    id: str
    tier: int            # 1 (primary truth) or 2 (coach-derived)
    kind: str            # thread|debrief|vault_entry|vault_framework|doctrine|memory|user_message|earlier_user_message
    text: str
    # Times, with their zone, of the user's own messages only. `sent_at`: when the user sent
    # it, None when that is not known. `received_at`: when the service received it, which can
    # be hours later. It gives the age of a message without `sent_at`, and its order by the
    # arrival of the others, never a day. `answered_at`: only on the message being answered,
    # the moment of the answer, to which every age counts.
    sent_at: Optional[datetime] = None
    received_at: Optional[datetime] = None
    answered_at: Optional[datetime] = None


@dataclass
class Claim:
    id: str
    type: ClaimType
    text: str
    cites: list[str] = field(default_factory=list)
    confidence: Optional[int] = None  # 1-10, for interpretations


@dataclass
class Verdict:
    claim_id: str
    derived_type: ClaimType  # judge re-derived (anti-dodge), may differ from Claim.type
    grounded: bool           # fact/conceptual: entailed by ≥1 source that counts for it
    contradicts: bool        # interpretation: contradicts a source
    rationale: str
    # Source ids that ENTAIL the claim: cited ones, plus for a fact the user's own
    # messages even when not cited. Lets decide() apply the source-typed rule: a fact
    # must be entailed by a MEMORY source or the user's own words, not doctrine. For a
    # fact they count only with ``grounded``: the judge can reject it and still list ids.
    # Empty when the judge predates source typing → decide() falls back to legacy.
    grounded_by: list[str] = field(default_factory=list)
    # The question the gate puts to the user if this claim is demoted, written by
    # the judge in the same call (it sees every claim; the rewriter sees only the
    # claim text). None when the judge gave none; the gate then calls the rewriter.
    # Never read by decide().
    question: Optional[str] = None


@dataclass
class Decision:
    claim_id: str
    action: Action
    question: Optional[str] = None  # DEMOTE: the line sent instead; None = the claim is left out


@dataclass
class GateResult:
    message: str             # reassembled, gated message
    decisions: list[Decision]
    logged_ids: list[str]    # claim ids written to the regression corpus

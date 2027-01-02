"""Pure routing decision: hard floor for facts/conceptual, temperature band for
interpretations. No LLM, no I/O -- fully deterministic given a Verdict.

Note: an uncited conceptual claim with no vault support is re-derived as an
interpretation by the judge (see judge._SYSTEM), so by the time it reaches here,
CONCEPTUAL means "genuinely vault-citable theory" and takes the hard floor.
"""
from __future__ import annotations

from typing import Optional

from .types import (
    KIND_DOCTRINE,
    KIND_MEMORY,
    USER_WORDS_KINDS,
    Action,
    ClaimType,
    Decision,
    Verdict,
)

_GROUNDS_A_FACT = USER_WORDS_KINDS | {KIND_MEMORY}


def decide(
    verdict: Verdict,
    *,
    confidence: Optional[int],
    temperature: int,
    source_kinds: Optional[dict[str, str]] = None,
    label: Optional[ClaimType] = None,
) -> Decision:
    """Pure routing. ``source_kinds`` maps source id -> kind; ``label`` is the type the
    coach gave the claim.

    TYPED MODE (any source is ``doctrine``, ``memory`` or the user's own words, that
    is ``user_message`` or ``earlier_user_message``): a FACT about the user may be
    asserted only if the judge calls it grounded AND a MEMORY source or the user's own
    words entail it (doctrine can't ground biography). Both, because the judge rejects
    a fact whose time word no longer holds and may still list the message it came from.
    A CONCEPTUAL claim only if a source that is present and is not the user's own words
    entails it (the user saying a general thing does not make it true, and the judge can
    invent an id). A claim the coach labelled CONCEPTUAL and the judge calls a FACT must
    pass both rules: when the user said a general thing, the judge tends to call the
    claim a fact the user stated.
    LEGACY MODE (no typed kinds / no map): trust ``verdict.grounded`` as before.
    """
    dt = verdict.derived_type
    general = any(
        sid in (source_kinds or {}) and source_kinds[sid] not in USER_WORDS_KINDS
        for sid in verdict.grounded_by
    )
    typed = bool(source_kinds) and any(
        k == KIND_DOCTRINE or k in _GROUNDS_A_FACT for k in source_kinds.values()
    )
    if dt is ClaimType.FACT:
        if typed:
            grounded = verdict.grounded and any(
                source_kinds.get(sid) in _GROUNDS_A_FACT for sid in verdict.grounded_by
            ) and (general or label is not ClaimType.CONCEPTUAL)
        else:
            grounded = verdict.grounded
        # HARD FLOOR -- temperature ignored.
        action = Action.ASSERT if grounded else Action.DEMOTE
        return Decision(claim_id=verdict.claim_id, action=action)
    if dt is ClaimType.CONCEPTUAL:
        grounded = general if typed else verdict.grounded
        # HARD FLOOR -- temperature ignored.
        action = Action.ASSERT if grounded else Action.DEMOTE
        return Decision(claim_id=verdict.claim_id, action=action)
    # INTERPRETATION -- temperature band.
    if verdict.contradicts:
        return Decision(claim_id=verdict.claim_id, action=Action.DEMOTE)
    conf = confidence if confidence is not None else 1  # missing -> least confident
    action = Action.STATE_AS_READ if conf >= temperature else Action.DEMOTE
    return Decision(claim_id=verdict.claim_id, action=action)

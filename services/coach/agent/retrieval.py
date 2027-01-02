"""In-process vault pre-retrieval for the coach agent.

Why this exists: the coach's entire value is grounding every reply in Gonzalo's
vault. Relying on the model to call the `search_vault` MCP tool proved
unreliable — it answered from general knowledge and never retrieved (incident
2026-06-04: every turn logged `retrieved_sources: []` while the retrieval stack
was healthy). So we retrieve deterministically here, before the agent runs, and
inject the result into the turn prompt — a grounding floor the model cannot
skip. The model may still call `search_vault` to dig deeper on a thread.

The retriever (index + cross-encoder reranker) is built once per process and
cached. That is also cheaper than the per-turn MCP stdio spawn, which reloads
the reranker on every call.
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
from pathlib import Path

from shared.perf import perf_step

log = logging.getLogger("coach.retrieval")

_retriever = None  # process-wide singleton; built lazily on first turn
_doctrine_retriever = None  # doctrine-corpus retriever (Stream 3), built lazily
# Guards the singleton build so a boot-time warm-start (a background thread) and
# a first user turn can't build the same reranker twice concurrently, and so a
# concurrent turn blocks on the in-flight build instead of kicking off its own.
_build_lock = threading.Lock()


def _build_retriever():
    from vault_rag.builder import load_index
    from vault_rag.retriever import build_retriever

    storage_dir = Path(os.environ.get("COACH_INDEX_STORAGE_DIR", "/data/vault_rag"))
    index = load_index(storage_dir)
    return build_retriever(index, top_k=int(os.environ.get("COACH_VAULT_TOPK", "5")))


def _build_doctrine_retriever():
    from vault_rag.builder import load_index
    from vault_rag.retriever import build_retriever

    storage_dir = Path(os.environ.get("COACH_DOCTRINE_INDEX_DIR", "/data/doctrine_index"))
    index = load_index(storage_dir)
    return build_retriever(index, top_k=int(os.environ.get("COACH_DOCTRINE_TOPK", "5")))


def _get_retriever():
    global _retriever
    if _retriever is None:
        with _build_lock:
            if _retriever is None:  # re-check: another thread may have built it
                _retriever = _build_retriever()
    return _retriever


def _get_doctrine_retriever():
    global _doctrine_retriever
    if _doctrine_retriever is None:
        with _build_lock:
            if _doctrine_retriever is None:
                _doctrine_retriever = _build_doctrine_retriever()
    return _doctrine_retriever


def warm_start() -> None:
    """Build both retriever singletons (index load + full-corpus BM25 + cross-encoder
    model load) ahead of the first turn.

    Called from the FastAPI startup hook so the ~12–15s cold build no longer lands
    on the first unlucky user after every deploy / watchdog restart (2026-07-04
    turn-latency review, R4). Never raises: a missing index (e.g. no doctrine index
    built yet, or a test host) degrades to lazy first-turn build rather than
    crashing startup. Idempotent and safe to call repeatedly.
    """
    for name, getter in (("raw-vault", _get_retriever), ("doctrine", _get_doctrine_retriever)):
        try:
            getter()
            log.info("warm-start: %s retriever ready", name)
        except Exception:
            log.exception("warm-start: %s retriever build failed; will retry lazily", name)


def set_retriever_for_tests(retriever) -> None:
    """Inject a fake retriever (tests) or reset to None to force a rebuild."""
    global _retriever
    _retriever = retriever


def set_doctrine_retriever_for_tests(retriever) -> None:
    """Inject a fake doctrine retriever (tests) or reset to None."""
    global _doctrine_retriever
    _doctrine_retriever = retriever


def _node_to_dict(n) -> dict:
    return {
        "text": n.get_content(),
        "source": n.metadata.get("slug") or n.metadata.get("file_path", "unknown"),
        # Reranker scores are numpy float32; cast so downstream stays plain-Python.
        "score": float(n.score) if getattr(n, "score", None) is not None else None,
    }


def search_vault_warm(query: str, *, doctrine: bool) -> list[dict]:
    """Back the `search_vault` agent tool with the warm in-process retriever.

    Picks the doctrine retriever when the grounding gate is on (de-personalised
    principles — never raw biography, the "four months of recovery" leak) and the
    raw-vault retriever otherwise. Reuses the process-wide singleton built for
    pre-retrieval, so a mid-turn dig-deeper never re-pays the cold cross-encoder
    load the per-turn MCP stdio subprocess incurred (~30s/call). Never raises: a
    retrieval failure degrades to no results rather than taking down the turn.

    Emits ``perf step=search_vault ms=<n> chunks=<n>``, plus
    ``error=<ExceptionClass>`` when the call failed (numbers and class names only).
    """
    with perf_step("search_vault") as fields:
        fields["chunks"] = 0
        try:
            retriever = _get_doctrine_retriever() if doctrine else _get_retriever()
            results = [_node_to_dict(n) for n in retriever.retrieve(query)]
        except Exception as exc:
            fields["error"] = type(exc).__name__
            log.exception("warm search_vault retrieval failed; returning no results")
            return []
        fields["chunks"] = len(results)
        return results


def format_vault_context(results: list[dict]) -> str:
    """Render retrieved chunks as a context block for the agent's turn prompt.

    Returns "" when there is nothing to inject. Source slugs are deliberately
    NOT included: conversation rule #1 forbids citing the vault to the user, and
    this block becomes part of the model's context, so leaking slugs risks them
    surfacing in the reply. Slugs are tracked separately for the inbox log.
    """
    blocks = []
    for i, r in enumerate(results, 1):
        text = (r.get("text") or "").strip()
        if not text:
            continue
        blocks.append(f"[{i}] {text}")
    if not blocks:
        return ""
    body = "\n\n".join(blocks)
    return (
        "<vault_context>\n"
        "Relevant excerpts from Gonzalo's knowledge base for THIS turn. "
        "Ground your reply in these; do not cite, name, or quote them as sources.\n\n"
        f"{body}\n"
        "</vault_context>"
    )


def retrieve_for_turn_rich(text: str) -> tuple[str, list[str], dict[str, str]]:
    """Retrieve vault context for a turn → (context_block, source_slugs, slug_text).

    ``slug_text`` maps each slug to its retrieved chunk text so the grounding
    judge can check entailment against real source text (Stream 2 plumbing —
    slug-only sources carried ``text=""`` and were unverifiable). Blank chunks
    are omitted from the map.

    Never raises: a retrieval failure degrades the turn to no-context (the system
    prompt handles "nothing relevant") rather than taking down the coach.

    Emits ``perf step=vault_retrieve ms=<n> chunks=<n>``, plus
    ``error=<ExceptionClass>`` when retrieval failed (numbers and class names only).
    """
    with perf_step("vault_retrieve") as fields:
        fields["chunks"] = 0
        try:
            results = [_node_to_dict(n) for n in _get_retriever().retrieve(text)]
        except Exception as exc:
            fields["error"] = type(exc).__name__
            log.exception("vault pre-retrieval failed; proceeding without context")
            return "", [], {}
        fields["chunks"] = len(results)
    slugs = [r["source"] for r in results if r.get("source")]
    slug_text: dict[str, str] = {}
    for r in results:
        chunk = (r.get("text") or "").strip()
        if r.get("source") and chunk:
            slug_text.setdefault(r["source"], chunk)
    return format_vault_context(results), slugs, slug_text


def retrieve_for_turn(text: str) -> tuple[str, list[str]]:
    """Back-compat two-tuple wrapper around :func:`retrieve_for_turn_rich`."""
    block, slugs, _ = retrieve_for_turn_rich(text)
    return block, slugs


_DOCTRINE_ID_MIN, _DOCTRINE_IDS = 10_000, 90_000  # five digits, no leading zero


def _doctrine_number(text: str) -> int:
    digest = hashlib.sha256(text.encode("utf-8", "surrogatepass")).digest()
    return _DOCTRINE_ID_MIN + int.from_bytes(digest[:8], "big") % _DOCTRINE_IDS


def doctrine_sources(results: list[dict]) -> list[tuple[str, str]]:
    """``[(id, text)]`` of the retrieved principles, in order.

    An id is ``D`` and five digits taken from the text of the principle, not its rank:
    the blocks of earlier turns stay in the coach's session, so a principle must keep
    its id when it comes back at another rank, and an id of an earlier turn must not
    name another principle now. Made from the text, it needs no state that a reset, a
    restart, a failed turn or an outreach fork could leave wrong.

    The one place where doctrine ids are made. The `<doctrine>` block shows them to
    the coach, and the grounding gate lists the same pairs as sources
    (service._slugs_to_sources), so an id the coach can read is an id it can cite.
    Blank results are dropped. Two principles of one turn never share an id: the
    later one in text order, whatever their ranks, takes the next free number.
    """
    texts = [t for t in ((r.get("text") or "").strip() for r in results) if t]
    numbers: dict[int, int] = {}  # position in texts -> number
    taken: set[int] = set()
    for i in sorted(range(len(texts)), key=texts.__getitem__):
        n = _doctrine_number(texts[i])
        while n in taken:
            n = _DOCTRINE_ID_MIN + (n + 1 - _DOCTRINE_ID_MIN) % _DOCTRINE_IDS
        taken.add(n)
        numbers[i] = n
    return [(f"D{numbers[i]}", text) for i, text in enumerate(texts)]


def format_doctrine_context(results: list[dict]) -> str:
    """Render distilled doctrine principles as the `<doctrine>` block, or ''.

    Doctrine is teaching material — transferable principles, NOT facts about the
    user. Framed so the model reasons WITH it but never attributes it to the
    person it's talking to. Slugs omitted (same no-citation rule as the vault).
    Each principle opens with the id the coach cites it by, see doctrine_sources.
    """
    blocks = [f"[{sid}] {text}" for sid, text in doctrine_sources(results)]
    if not blocks:
        return ""
    body = "\n\n".join(blocks)
    return (
        "<doctrine>\n"
        "Distilled coaching principles relevant to THIS turn — transferable wisdom "
        "to reason WITH. This is teaching material, NOT facts about the person you "
        "are talking to; never attribute it to them as their own history.\n\n"
        f"{body}\n"
        "</doctrine>"
    )


def retrieve_doctrine_for_turn(
    text: str, *, stats: dict | None = None
) -> tuple[str, list[str], list[tuple[str, str]]]:
    """Retrieve distilled doctrine for a turn → (block, slugs, sources).

    ``sources`` holds the id and text of each principle in the block, for the
    grounding gate and its judge. Never raises: a failure (e.g. no doctrine index
    yet) degrades to empty, and the system prompt handles "nothing relevant".

    ``stats``, when given, receives ``chunks`` (number of retrieved chunks) and,
    on a swallowed failure, ``error`` (the exception class name). The caller puts
    them on the ``doctrine_retrieve`` perf line, so a failed retrieval is visible
    there instead of only as a traceback. Numbers and class names only.
    """
    if stats is None:
        stats = {}
    stats["chunks"] = 0
    try:
        nodes = _get_doctrine_retriever().retrieve(text)
    except Exception as exc:
        stats["error"] = type(exc).__name__
        log.exception("doctrine pre-retrieval failed; proceeding without doctrine")
        return "", [], []
    stats["chunks"] = len(nodes)
    results = [_node_to_dict(n) for n in nodes]
    slugs = [r["source"] for r in results if r.get("source")]
    return format_doctrine_context(results), slugs, doctrine_sources(results)

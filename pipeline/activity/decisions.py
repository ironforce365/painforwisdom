"""What each stage used of the activity inputs and why: ``<run_dir>/decisions/<stage>.json``
(spec 2027-01-01-activity-source 1.5, 3.3).

A stage asks for the block in its system prompt (``inputs.system_appendix``), takes it off the reply with ``split``
before its own parser sees the text, and writes it with ``record``, or ``record_skip`` when it never asked the model.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from pipeline.activity.inputs import write_json

SCHEMA = 1
MARKER = "---inputs-decision---"
BLOCK_TOKENS = 1500  # added to a stage's max_tokens in an activity run: a cut reply loses the block, which comes last
NOT_SAID = "the stage did not say"
NO_REASON = "no reason given"
CONTENT = {
    "extract": "coaching thought",
    "kb_curator": "vault entry",
    "writer": "blog post",
    "research": "Notion research pages",
    "youtube_metadata": "YouTube Short",
    "extract_image": "post picture",
}

_MARKER = re.compile(r"-{2,}[ \t]*/?inputs-decision[ \t]*-{2,}", re.IGNORECASE)
_FENCE_OPEN = re.compile(r"\A\s*```\w*[ \t]*\n?")
_FENCE_CLOSE = re.compile(r"\A\s*```[ \t]*(?=\n|\Z)")
_FENCE_BEFORE = re.compile(r"(?:\A|\n)[ \t]*```\w*[ \t]*\n?\s*\Z")
# A block whose markers were forgotten: a closing JSON object that starts with the decision.
_UNMARKED = re.compile(
    r"(?:\A|\n)[ \t]*(?:```\w*[ \t]*\n\s*)?(?=\{\s*\"(?:decision|inputs|private_terms)\"\s*:)",
)


# --- the reply ---------------------------------------------------------------------------------------------------


def _json_object(part: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """The JSON object ``part`` starts with (a code fence around it is fine), and the text after it."""
    body = _FENCE_OPEN.sub("", part, count=1).lstrip()
    try:
        value, end = json.JSONDecoder().raw_decode(body)
    except ValueError:
        return None, ""
    return (value if isinstance(value, dict) else None), _FENCE_CLOSE.sub("", body[end:], count=1)


def _starts_json(part: str) -> bool:
    return _FENCE_OPEN.sub("", part, count=1).lstrip().startswith("{")


def split(text: str) -> Tuple[str, Optional[Dict[str, Any]]]:
    """(the reply without the block, the block). None when there is no block or it does not parse.

    A broken or cut block is taken off as well: its private terms must not reach a post, the vault or a search. A
    reply without any trace of a block comes back as it is.
    """
    parts = _MARKER.split(text)
    if len(parts) == 1:
        m = _UNMARKED.search(text)
        if not m:
            return text, None
        parts = [text[:m.start()], text[m.start():]]
    json_parts = {i for i in range(1, len(parts)) if _starts_json(parts[i])}
    # Without any JSON the block is broken: what stands between each pair of markers.
    blocks = json_parts or set(range(1, len(parts), 2))
    kept = [parts[0]]
    block: Optional[Dict[str, Any]] = None
    for i in range(1, len(parts)):
        if i not in blocks:
            kept.append(parts[i])
            continue
        value, after = _json_object(parts[i])
        block = value or block
        if value is not None and i == len(parts) - 1:  # no closing marker: the object itself says where it ends
            kept.append(after)
        # A fence around markers and block leaves its two halves in the text before and after them.
        if i + 1 < len(parts) and _FENCE_BEFORE.search(kept[0]) and _FENCE_CLOSE.match(parts[i + 1]):
            kept[0] = _FENCE_BEFORE.sub("\n", kept[0])
            parts[i + 1] = _FENCE_CLOSE.sub("", parts[i + 1], count=1)
    return "".join(kept).strip() + "\n", block


def skip_line(text: str, marker: str) -> Optional[str]:
    """The reason of a ``<marker> <reason>`` line, None when the reply has none."""
    m = re.search(rf"^[ \t>*`]*{re.escape(marker)}[ \t*`]*(.*)$", text, re.MULTILINE)
    return (one_line(m.group(1)).strip("*`") or NO_REASON) if m else None


def one_line(value: Any) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


# --- the record --------------------------------------------------------------------------------------------------


def path_for(run_dir: str | os.PathLike[str], stage: str) -> Path:
    return Path(run_dir) / "decisions" / f"{stage}.json"


def record(
    run_dir: str | os.PathLike[str],
    stage: str,
    content: str,
    block: Optional[Mapping[str, Any]],
    data: Mapping[str, Any],
    *,
    decision: Optional[str] = None,
    reason: Optional[str] = None,
    source: Any = None,
    rejected: Sequence[Mapping[str, str]] = (),
) -> Dict[str, Any]:
    """Write the stage's record and return it. ``block`` is what ``split`` gave, None when it was absent or broken.

    ``decision`` ("use" or "skip") is what really happened, and wins over what the block says; without it the block
    decides. ``source`` and ``rejected`` are for the Short and the picture.
    """
    block = block or {}
    claimed = block.get("decision") if block.get("decision") in ("use", "skip") else None
    claimed_reason = one_line(block.get("reason"))
    final = decision or claimed or "use"
    if reason is None:
        reason = claimed_reason or NOT_SAID
        if claimed and claimed != final:
            reason = f"the stage said {claimed}: {reason}"

    said: Dict[str, Mapping[str, Any]] = {}
    for entry in block.get("inputs") if isinstance(block.get("inputs"), list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str) and isinstance(entry.get("used"), bool):
            said.setdefault(entry["id"].strip(), entry)
    rows: List[Dict[str, Any]] = []
    complete = bool(claimed and claimed_reason)
    for item in data["inputs"]:
        entry = said.get(item["id"])
        why = one_line(entry.get("reason")) if entry else ""
        complete = complete and bool(why)
        # Nothing is used by an output that does not exist, and an input that could not be obtained has nothing to use.
        used = bool(entry and entry["used"] and final == "use" and not item["missing"])
        rows.append({"id": item["id"], "used": used, "reason": why or NOT_SAID})

    terms = None
    if stage == "extract":
        terms = _terms(block.get("private_terms"))
        complete = complete and terms is not None
    return _write(run_dir, stage, content, final, reason, rows, terms, source, rejected, complete)


def record_skip(
    run_dir: str | os.PathLike[str],
    stage: str,
    content: str,
    reason: str,
    data: Mapping[str, Any],
    *,
    rejected: Sequence[Mapping[str, str]] = (),
) -> Dict[str, Any]:
    """The record of a stage that was skipped before it asked the model. It is complete: the reason covers every input."""
    rows = [{"id": item["id"], "used": False, "reason": reason} for item in data["inputs"]]
    return _write(run_dir, stage, content, "skip", reason, rows, None, None, rejected, True)


def _write(run_dir: str | os.PathLike[str], stage: str, content: str, decision: str, reason: str,
           rows: List[Dict[str, Any]], terms: Optional[List[str]], source: Any,
           rejected: Sequence[Mapping[str, str]], complete: bool) -> Dict[str, Any]:
    out = {"schema": SCHEMA, "stage": stage, "content": content, "decision": decision, "reason": reason,
           "inputs": rows, "private_terms": terms, "source": source, "rejected": [dict(r) for r in rejected],
           "complete": complete}
    write_json(path_for(run_dir, stage), out)
    return out


def _terms(value: Any) -> Optional[List[str]]:
    """A list with anything but text in it is no list of names: redacting by half of it would look safe and not be."""
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return None
    return list(dict.fromkeys(v.strip() for v in value if v.strip()))


def private_terms(run_dir: str | os.PathLike[str]) -> Optional[List[str]]:
    """The names ``extract`` found in the inputs; None when they could not be listed."""
    try:
        found = json.loads(path_for(run_dir, "extract").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return _terms(found.get("private_terms")) if isinstance(found, dict) else None

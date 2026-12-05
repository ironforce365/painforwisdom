"""Accept a writer output the non-post guard rejected as the run's post, after a false positive (OPERATIONS.md §9).

    python -m pipeline.post_override --run-dir processed/<run>/langgraph --reason "<why it is a real post>" [--by NAME]

Per run and explicit: it names one run directory and needs a reason; there is no switch or env var that turns the
guard off. It accepts ``painforwisdom-writer/rejected_output.md`` only when that output was rejected as a non-post
(``pipeline.post_guard``) and passes every other writer check (no ``[[link:`` marker, a known Shape, the length
limits). It writes ``blog_post.md`` from it, as the writer would have, and the record ``RECORD``: who and when, the
operator's reason, the detector reason it overrides, the sha256 of the accepted text and the fingerprints of the
title and body each later non-post check reads. Continue the run with the existing Retry: the writer then takes the
accepted text instead of calling the model.

Honoured only for that exact text: the writer (``accepted_output``), ``bv_wordpress`` (``honours_markdown``), the
blog package build and ``run_target`` (``fingerprints``) and the console Publish confirm (``validate_fields``, from
the copy the node puts in each package, ``package_copy``). An edited text has another fingerprint: the guard
applies again.

Standard library only at import (plus ``pipeline.publish.post_text``): ``pipeline.publish.package`` imports this
module and the console server imports that one. ``accept`` loads the writer lazily.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Optional, Sequence

from pipeline.publish.post_text import split_post

WRITER_DIR = "painforwisdom-writer"
REJECTED = f"{WRITER_DIR}/rejected_output.md"
BLOG_POST = f"{WRITER_DIR}/blog_post.md"
RECORD = f"{WRITER_DIR}/non_post_override.json"


class OverrideRefused(RuntimeError):
    """The override does not apply to this run; nothing was written."""


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def fingerprint(title: Optional[str], body: Optional[str]) -> str:
    """The (title, body) pair a non-post check hands to ``post_guard.non_post_reason``. Whitespace inside the
    title is folded (``package.non_post_errors`` folds it), the body is taken as given, stripped."""
    return sha256(json.dumps([" ".join((title or "").split()), (body or "").strip()], ensure_ascii=False))


def load(run_dir: Path) -> Optional[dict]:
    """The run's override record; None when there is none or it does not read as one."""
    try:
        record = json.loads((Path(run_dir) / RECORD).read_text())
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) and record.get("kind") == "non_post_override" else None


def _fingerprints_of(record: Optional[dict]) -> frozenset[str]:
    values = (record or {}).get("fingerprints")
    return frozenset(v for v in values if isinstance(v, str)) if isinstance(values, list) else frozenset()


def fingerprints(run_dir: Path) -> frozenset[str]:
    """The fingerprints the run's record accepts; empty without a record."""
    return _fingerprints_of(load(run_dir))


def package_copy(run_dir: Path) -> Optional[dict]:
    """What a package built in this run carries, so ``validate_fields`` (which sees the package, not the run)
    honours the override too. ``run_target`` never trusts this copy: it reads the record."""
    record = load(run_dir)
    if record is None:
        return None
    keys = ("accepted_at", "accepted_by", "reason", "detector_reason", "accepted_sha256", "fingerprints")
    return {"record": RECORD, **{k: record.get(k) for k in keys}}


def package_fingerprints(package: dict) -> frozenset[str]:
    copy = package.get("non_post_override")
    return _fingerprints_of(copy if isinstance(copy, dict) else None)


def honours_markdown(run_dir: Path, text: str) -> bool:
    """True when the record accepts this ``blog_post.md`` text (as ``non_post_reason_for_markdown`` reads it)."""
    post = split_post(text or "")
    return fingerprint(post.title, post.body) in fingerprints(run_dir)


def accepted_output(run_dir: Path) -> Optional[str]:
    """The kept writer output the record accepted, while ``rejected_output.md`` is still exactly that text."""
    record = load(run_dir)
    if record is None:
        return None
    try:
        text = (Path(run_dir) / REJECTED).read_text()
    except OSError:
        return None
    return text if sha256(text) == record.get("accepted_sha256") else None


def clip(text: str, limit: Optional[int] = None) -> str:
    """``text`` cut to ``limit`` characters, the last one an ellipsis; unchanged when it fits or without a limit."""
    if limit is None or len(text) <= limit:
        return text
    return text[: max(limit - 1, 0)].rstrip() + "…"


def note(record: dict, limit: Optional[int] = None) -> str:
    """The one-line override note. ``limit`` caps the detector reason and the operator's reason each (``clip``),
    for the run summary and its notification; the record keeps both in full."""
    detector_reason = clip(str(record.get("detector_reason") or "?"), limit)
    reason = clip(str(record.get("reason") or "?"), limit)
    return (f"non-post guard overridden by {record.get('accepted_by') or '?'} at {record.get('accepted_at') or '?'} "
            f"({RECORD}, sha256 {str(record.get('accepted_sha256') or '')[:12]}): "
            f"{detector_reason}; reason: {reason}")


def _views(raw: str) -> tuple[str, str, list[str]]:
    """(title, blog_post.md text, fingerprints) of an accepted writer output: the writer's own reading, the
    ``blog_post.md`` it writes, and the title and body of the blog and WordPress packages ``wordpress_draft`` builds
    from it, each as its non-post check reads it."""
    from pipeline.nodes import writer  # noqa: PLC0415 - the LLM client and runtime, only when accepting
    from pipeline.nodes.wordpress_draft import _strip_title_line  # noqa: PLC0415
    from pipeline.publish import package, specs  # noqa: PLC0415
    from pipeline.publish.post_text import post_body  # noqa: PLC0415

    title, blog_md = writer._parse_title_and_body(writer._strip_shape_line(raw))
    raw_post, md_post = split_post(raw), split_post(blog_md)
    pairs = [
        (raw_post.title or writer._parse_title_and_body(raw)[0], raw_post.body),
        (md_post.title, md_post.body),
        package.non_post_input({"title": title[:specs.BLOG["title"]["max"]], "body": post_body(blog_md)}),
        package.non_post_input({"title": title[:specs.WORDPRESS["title"]["max"]], "body": _strip_title_line(blog_md)}),
    ]
    return title, blog_md, sorted({fingerprint(t, b) for t, b in pairs})


def accept(run_dir: Path, reason: str, by: str = "") -> dict:
    """Check the run's kept writer output, write ``blog_post.md`` and the record, return the record.

    OverrideRefused, with nothing written, when there is no kept output, it was rejected for something other than
    being a non-post, it fails another writer check, or a ``blog_post.md`` the override did not write is there."""
    from pipeline.nodes import writer  # noqa: PLC0415

    run_dir = Path(run_dir)
    reason = " ".join((reason or "").split())
    if not reason:
        raise OverrideRefused("--reason is required: say why this output is a real post")
    rejected = run_dir / REJECTED
    if not rejected.is_file():
        raise OverrideRefused(f"no rejected writer output at {rejected}: nothing to accept")
    raw = rejected.read_text()
    blog_path = run_dir / BLOG_POST
    previous = load(run_dir)
    if blog_path.is_file() and not (previous and sha256(blog_path.read_text()) == previous.get("blog_post_sha256")):
        raise OverrideRefused(f"{blog_path} already exists and no override wrote it: the writer produced a post "
                              "after this rejection; nothing to accept")
    if writer.LINK_MARKER in raw:
        raise OverrideRefused(f"{rejected} was rejected for its {writer.LINK_MARKER}...]] marker, not as a non-post: "
                              "the override covers only the non-post guard. Retry the writer.")
    detector_reason = writer._non_post_reason(raw)
    if not detector_reason:
        try:
            writer._check_post(raw)
            other = "it passes every writer check now"
        except writer.WriterOutputError as exc:
            other = str(exc)
        raise OverrideRefused(f"{rejected} is not flagged as a non-post ({other}): the override covers only the "
                              "non-post guard. Retry the writer.")
    try:
        shape, words = writer._check_shape_and_length(raw)
    except writer.WriterOutputError as exc:
        raise OverrideRefused(f"{rejected} also fails another writer check: {exc}") from None

    title, blog_md, prints = _views(raw)
    record = {
        "schema": 1,
        "kind": "non_post_override",
        "run_id": run_dir.parent.name,
        "accepted_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "accepted_by": by.strip() or getpass.getuser(),
        "reason": reason,
        "detector_reason": detector_reason,
        "source": REJECTED,
        "accepted_sha256": sha256(raw),
        "blog_post_sha256": sha256(blog_md),
        "title": title,
        "shape": shape,
        "body_words": words,
        "fingerprints": prints,
    }
    blog_path.write_text(blog_md)
    tmp = run_dir / f"{RECORD}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n")
    os.replace(tmp, run_dir / RECORD)
    return record


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="python -m pipeline.post_override", description=__doc__.split("\n\n")[0])
    p.add_argument("--run-dir", required=True, type=Path, help="the run, e.g. processed/<run>/langgraph")
    p.add_argument("--reason", required=True, help="why the flagged output is a real post (recorded)")
    p.add_argument("--by", default="", help="who accepts it (default: the login user)")
    args = p.parse_args(argv)
    run_dir = args.run_dir.resolve()
    try:
        record = accept(run_dir, args.reason, args.by)
    except OverrideRefused as exc:
        print(f"[post-override] refused: {exc}", file=sys.stderr)
        return 1
    print(f"[post-override] run {record['run_id']}: accepted {REJECTED} as the post ({record['shape']}, "
          f"{record['body_words']} words, title {record['title']!r}); {note(record)}")
    print(f"[post-override] wrote {run_dir / BLOG_POST} and {run_dir / RECORD}. Continue the run with Retry "
          f"(console) or: python -m pipeline.retry --profile <profile> --run-id {record['run_id']} "
          f"--processed-root {run_dir.parent.parent}" + ("" if run_dir.name == "langgraph" else f" --run-suffix {run_dir.name}"))
    return 0


if __name__ == "__main__":
    sys.exit(main())

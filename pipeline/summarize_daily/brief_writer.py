"""Brief writer for the daily summarizer.

Translates a `Cluster` from `clusterer` into a v2 PoC-format cluster dict, caches
each source's text, then delegates rendering to the existing `poc_brief_v2.run_cluster`.

Output: `briefs/<theme>/<YYYY-MM-DD>--<sub-angle-slug>/{deep-dive,application,audio-prompts}.md`
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from pipeline.runtime import STATE_ROOT
from pipeline.scripts.poc_brief_v2 import run_cluster
from pipeline.summarize_daily.clusterer import Cluster, source_urls
from pipeline.summarize_daily.fetcher import (
    _BINARY_SNIFF_LEN,
    FetchError,
    _looks_binary,
    fetch as fetch_url,
    fetcher_for,
    redact,
)


CACHE_DIR = STATE_ROOT / "briefs" / ".cache"


def _slug_for_source(url: str) -> str:
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
    return f"daily-{digest}"


def _ensure_source_cached(url: str) -> str:
    """Fetch one source, write cleaned text into the per-URL cache slug the
    v2 PoC will read. Returns the slug."""
    slug = _slug_for_source(url)
    cache_file = CACHE_DIR / f"{slug}.txt"
    if cache_file.exists() and cache_file.stat().st_size > 0:
        # Older cache entries written before the fetcher's binary-extraction
        # fix hold raw PDF/EPUB/MOBI bytes (or their U+FFFD-corrupted text
        # round-trip). Serving those straight to `claude -p` crashes the focal
        # pre-summary (rc=1) and — once garbage tokens inflate past 200k —
        # trips the 1M-context billing gate. fetch_url self-heals its own
        # cache, but this short-circuit bypassed it entirely. Sniff the head
        # and fall through to a clean re-fetch when the cache is binary.
        head = cache_file.read_bytes()[:_BINARY_SNIFF_LEN]
        # Blank text, from before a scanned PDF counted as a failed fetch, is dropped too.
        if not _looks_binary(head) and cache_file.read_text(errors="replace").strip():
            return slug
        cache_file.unlink()
    text = fetch_url(url)
    cache_file.write_text(text)
    return slug


def _fetch_row(row: Dict[str, Any]) -> Tuple[str, str, str]:
    """Try the row's sources in order. Returns (slug, url, "") for the first that works, else
    ("", first url, every source's error). Each failure is one flushed journal line."""
    urls = source_urls(row)
    kind = row.get("type") or "?"
    errors: List[str] = []
    for url in urls:
        try:
            return _ensure_source_cached(url), url, ""
        except Exception as exc:  # noqa: BLE001 - httpx, pypdf and transcript errors too: that source failed
            # Some exceptions print pages of advice: keep the start, on one line.
            error = redact(f"{type(exc).__name__}: {exc}")[:200]
            where = redact(url)
            print(f"!! Fetch failed: {error} | fetcher={fetcher_for(url)} | kind={kind} | {where}", flush=True)
            errors.append(f"{where}: {error}" if len(urls) > 1 else error)
    if not urls:
        errors.append("the row has no source URL")
        print(f"!! Fetch failed: {errors[0]} | fetcher=none | kind={kind} | (no url)", flush=True)
    return "", urls[0] if urls else "", "; ".join(errors)


def cluster_to_v2_dict(cluster: Cluster) -> Tuple[Dict[str, Any], List[Dict[str, str]]]:
    """Build the v2 PoC cluster dict.

    Returns (dict, skipped) where `skipped` is one entry per row none of whose
    sources could be fetched: `{"page_id", "url", "title", "error"}`. The row is
    omitted from the brief. Survivors are kept so a single bad source no longer
    aborts the whole run.
    """
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    sources: List[Dict[str, Any]] = []
    skipped: List[Dict[str, str]] = []
    for r in cluster.rows:
        slug, url, error = _fetch_row(r)
        if error:
            skipped.append({"page_id": r.get("page_id", ""), "url": url, "title": r.get("title", ""), "error": error})
            continue
        sources.append(
            {
                "slug": slug,
                "title": r.get("title", ""),
                "author_host": r.get("author_host", ""),
                "type": r.get("type", ""),
                "specific_location": r.get("specific_location", ""),
                "url": url,
                "research_angle": r.get("research_angle", "") or cluster.sub_angle,
                "relevance": r.get("relevance", ""),
            }
        )

    framing = (
        f"Daily brief for the `{cluster.theme}` theme on the angle "
        f"'{cluster.sub_angle}'. {len(sources)} reachable references "
        f"selected from Notion's research queue, anchored to Gonzalo's vault "
        f"entry `{cluster.vault_entry}`."
    )
    return (
        {
            "theme": cluster.theme,
            "sub_angle": cluster.sub_angle.replace("-", " "),
            "framing": framing,
            "vault_entry": cluster.vault_entry,
            "sources": sources,
        },
        skipped,
    )


def write_brief(
    cluster: Cluster,
    on_fetched: Optional[Callable[[List[Dict[str, str]]], None]] = None,
) -> Tuple[Path, List[Dict[str, str]]]:
    """Render the cluster to disk.

    `on_fetched(skipped)` runs once the sources were tried, before any LLM call, so the fetch
    results are known even when the synthesis then fails.

    Returns (cluster_dir, skipped_rows). Caller is responsible for notifying
    on a non-empty `skipped` list and/or filtering `cluster.rows` to match
    survivors before marking Notion.
    """
    cluster_dict, skipped = cluster_to_v2_dict(cluster)
    if on_fetched is not None:
        on_fetched(skipped)
    if not cluster_dict["sources"]:
        raise FetchError(
            f"all {len(cluster.rows)} sources in cluster failed to fetch — "
            f"no brief written"
        )
    run_cluster(cluster_dict)
    # v2 PoC writes briefs/<theme>/<date>--<sub-slug>/
    # Resolve the same path here so the caller can return it.
    from datetime import date
    import re

    def _slug(s: str) -> str:
        s = s.lower()
        s = re.sub(r"[^a-z0-9]+", "-", s)
        return s.strip("-")[:50]

    today = date.today().isoformat()
    sub_slug = _slug(cluster_dict["sub_angle"])
    return (
        STATE_ROOT / "briefs" / cluster.theme / f"{today}--{sub_slug}",
        skipped,
    )

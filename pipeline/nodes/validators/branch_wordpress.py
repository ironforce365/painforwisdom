"""Branch validator: blog lineage (writer → notion_blog → wordpress_draft).

Also owns featured image check (extract_image joins into wordpress_draft).
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

from pipeline import post_override
from pipeline.activity.inputs import is_activity_run
from pipeline.nodes.validators.shared import check, skip_check, verdict_from
from pipeline.post_guard import non_post_reason_for_markdown
from pipeline.state import State

POST_CHECK = "blog_post.md is a post"  # passes with the override note as detail; the summarizer shows that note


def fetch_page_blocks(page_id_str: str) -> List[Dict[str, Any]]:
    """Thin wrapper around pipeline.notion_client.fetch_page_blocks.

    Defined here so tests can patch it at the import site
    (pipeline.nodes.validators.branch_wordpress.fetch_page_blocks)
    without triggering the notion-client SDK import at module load time.
    """
    from pipeline.notion_client import fetch_page_blocks as _real  # noqa: PLC0415
    return _real(page_id_str)


def _audit(state: State) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    if state.get("writer_declined"):
        reason = state.get("writer_decline_reason", "")
        if is_activity_run(state):
            return [skip_check("writer produced a post or skipped with a reason", reason)]
        return [check("writer produced a post", False, f"writer declined: {reason}", severity="secondary")]

    bp = state.get("blog_post_path", "")
    findings.append(check("blog_post.md exists", bool(bp) and Path(bp).is_file(), str(bp)))
    if bp and Path(bp).is_file():
        # The writer rejects a non-post already (writer._check_post); this catches a blog_post.md that reached
        # the branch another way (a run resumed past the writer, an edited file), so it never ends PASS.
        text = Path(bp).read_text(errors="replace")
        reason = non_post_reason_for_markdown(text)
        if reason and state.get("run_dir") and post_override.honours_markdown(Path(state["run_dir"]), text):
            # An operator accepted exactly this text (python -m pipeline.post_override); an edit fails again.
            record = post_override.load(Path(state["run_dir"])) or {}
            findings.append(check(POST_CHECK, True, post_override.note(record)))
        else:
            findings.append(check(POST_CHECK, reason is None, reason or ""))

    bu = state.get("notion_blog_url", "")
    findings.append(check("Notion blog page URL recorded", bool(bu), str(bu)))
    if bu:
        try:
            page_id = str(bu).rstrip("/").split("-")[-1].replace(":", "").replace("/", "")
            blocks = fetch_page_blocks(page_id)
            findings.append(check("Notion blog body non-empty", len(blocks) > 0, f"blocks={len(blocks)}"))
        except Exception as exc:
            findings.append(check(
                "Notion blog body non-empty",
                False,
                f"fetch error: {exc}",
                severity="secondary",
            ))

    # WordPress draft: PASS if url present OR mode off/manual OR skipped-with-reason.
    wp_url = state.get("wordpress_url", "")
    if wp_url:
        findings.append(check("WordPress draft created or skipped cleanly", True, str(wp_url)))
    elif state.get("wordpress_skip_reason") in ("off", "manual"):
        findings.append(check("WordPress draft created or skipped cleanly", True, state["wordpress_skip_reason"]))
    elif state.get("wordpress_skipped"):
        findings.append(check(
            "WordPress draft created or skipped cleanly",
            True,
            f"skipped: {state.get('wordpress_skip_reason', '')}",
            severity="secondary",
        ))
    else:
        findings.append(check(
            "WordPress draft created or skipped cleanly",
            False,
            "no url, not skipped",
            severity="secondary",
        ))

    # Featured image: present OR explicitly failed/skipped flag.
    fip = state.get("featured_image_path", "")
    if fip:
        findings.append(check("featured image present or explicitly skipped", True, fip, severity="secondary"))
    elif state.get("image_extraction_failed"):
        findings.append(check("featured image present or explicitly skipped", True, "skipped", severity="secondary"))
    else:
        findings.append(check(
            "featured image present or explicitly skipped",
            False,
            "no image, no skip flag",
            severity="secondary",
        ))

    return findings


def node_bv_wordpress(state: State) -> Dict[str, Any]:
    print("[bv_wordpress] start")
    # wordpress_draft has two inbound edges (notion_blog, extract_image) and
    # LangGraph fires it as soon as either parent emits. The first fire often
    # happens after extract_image (when notion_blog hasn't run yet), so
    # wordpress_draft skips with "no blog post" and we get called with empty
    # blog_post_path. Committing a verdict here would lock in a stale FAIL
    # that wins the summarizer race when bv_research finishes later. Bail
    # out instead — wordpress_draft will re-fire after notion_blog completes
    # and trigger us again with real state.
    if not state.get("blog_post_path") and not state.get("notion_blog_url") and not state.get("writer_declined"):
        print("[bv_wordpress] skip (premature fire; blog lineage not done yet)")
        return {}
    findings = _audit(state)
    verdict = verdict_from(findings)
    print(f"[bv_wordpress] done verdict={verdict}")
    return {
        "branch_findings_wordpress": findings,
        "branch_verdict_wordpress": verdict,
        "branch_validations_done": ["wordpress"],
    }

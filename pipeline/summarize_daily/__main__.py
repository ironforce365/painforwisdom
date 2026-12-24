"""Daily summarizer CLI entry point.

  python -m pipeline.summarize_daily --dry-run
  python -m pipeline.summarize_daily --apply
  python -m pipeline.summarize_daily --apply --mcp-publish
  python -m pipeline.summarize_daily --apply --mcp-publish --count 3

--dry-run prints the cluster that would be picked + cost forecast. No fetch.
--apply runs the full pipeline. --mcp-publish additionally pushes to NotebookLM.
--count N produces up to N briefs in one run, each with its own audio overview
and its own Telegram message. Themes already used in the run are skipped so
each brief covers a different topic. Default 3 (≈3h of listening for Gonzalo's
commute + run window).

Rows whose sources cannot be fetched do not use up a brief; after failing on 3
different days a row is retired (Reachable=no). --max-cost-usd stops the run
before a paid call that could pass it. Rows whose brief did not fit under a
whole cap wait until the cap is raised; other rows go first.

Exit code 0 when the run did what it could, including zero briefs because no
row could be fetched, and a stop at the cost cap: the unit restarts on failure,
which would spend the cap again. Non-zero when the queue cannot be loaded, or
when no brief was produced and at least one crashed.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv

from pipeline.runtime import STATE_ROOT, append_metric  # noqa: E402

load_dotenv(STATE_ROOT / ".env")

from pipeline.summarize_daily.brief_writer import write_brief  # noqa: E402
from pipeline.summarize_daily.clusterer import (  # noqa: E402
    Cluster,
    MIN_ROWS_PER_BRIEF,
    fetch_pending_rows,
    pick_cluster,
)
from pipeline.summarize_daily.cost_cap import CostCapReached, CostGuard, OverCapRows, capped  # noqa: E402
from pipeline.summarize_daily.fetch_attempts import MAX_FAILED_DAYS, FetchAttempts  # noqa: E402
from pipeline.summarize_daily.fetcher import FetchError, redact  # noqa: E402
from pipeline.summarize_daily.notion_state import mark_summarized, mark_unreachable  # noqa: E402


DAILY_LOG = STATE_ROOT / "reports" / "daily-summarizer-runs.jsonl"
ALERT_STATE = STATE_ROOT / "reports" / "daily-brief-alert-state.json"
FETCH_ATTEMPTS = STATE_ROOT / "reports" / "daily-brief-fetch-attempts.json"
OVER_CAP = STATE_ROOT / "reports" / "daily-brief-over-cap.json"

# What became of one cluster.
PRODUCED, UNFETCHABLE, CRASHED, CAPPED = "produced", "unfetchable", "crashed", "capped"


def _daily_chat_id() -> str | None:
    """Dedicated Telegram channel for daily summaries. Falls back to the
    pipeline default ($TELEGRAM_CHAT_ID) if unset."""
    return os.environ.get("TELEGRAM_DAILY_SUMMARY_CHAT_ID") or None


def _print_dry_run(cluster: Cluster) -> None:
    print(f"Picked theme: {cluster.theme}")
    print(f"Sub-angle:    {cluster.sub_angle}")
    print(f"Vault entry:  {cluster.vault_entry}")
    print(f"Rows ({len(cluster.rows)}):")
    for r in cluster.rows:
        url = r.get("alt_source_url") or r.get("source_url") or "(no url)"
        print(f"  - {r.get('title','')[:60]:60s}  {r.get('type','?'):8s}  {url}")
    print("\nEstimated LLM cost: ~$0.40 (per-row summaries + synthesis + application + prompts)")
    print("No fetch, no LLM calls, no Notion writes performed.")


def _retire(attempts: FetchAttempts, page_id: str, today: date) -> str:
    """Take a row off the queue in Notion. Returns what to tell the owner."""
    count = attempts.count(page_id)
    reason = (
        f"{today.isoformat()}: retired by the daily brief after {count} failed attempts on {count} days. "
        f"Set Reachable to yes to requeue. Error: {attempts.error(page_id)}"
    )
    try:
        mark_unreachable(page_id, reason)
    except Exception as exc:  # noqa: BLE001 - the count stays, so the next run writes it again
        print(f"!! Retirement of row {page_id} not written to Notion, next run retries: "
              f"{type(exc).__name__}: {exc}", flush=True)
        return f"attempt {count} of {MAX_FAILED_DAYS}; retirement not written to Notion, the next run retries"
    attempts.clear(page_id)
    print(f"Row {page_id} retired after {count} failed attempts: Reachable=no", flush=True)
    return f"retired after {count} failed attempts (Reachable=no; set it to yes to requeue)"


def _record_fetches(cluster: Cluster, skipped: list[dict], attempts: FetchAttempts, today: date) -> None:
    """Count the failed rows, retire those at the limit, clear the rows that worked."""
    failed = {s["page_id"] for s in skipped}
    for r in cluster.rows:
        if r.get("page_id", "") not in failed:
            attempts.clear(r.get("page_id", ""))
    for s in skipped:
        count = attempts.record_failure(s["page_id"], s["error"])
        s["note"] = f"attempt {count} of {MAX_FAILED_DAYS}"
        print(f"!! Row {s['page_id']}: {s['note']}", flush=True)
        if attempts.exhausted(s["page_id"]):
            s["note"] = _retire(attempts, s["page_id"], today)


def _run_one_brief(
    cluster: Cluster,
    *,
    mcp_publish: bool,
    attempts: FetchAttempts,
    guard: CostGuard,
    today: date,
    index: int = 1,
    total: int = 1,
    crashes: list[str] | None = None,
) -> tuple[str, set[str]]:
    """Build + publish + notify for a single cluster.

    Returns (outcome, consumed_page_ids). consumed_page_ids covers all rows
    the cluster touched (success + skipped), so the outer loop won't re-pick
    them in subsequent iterations of the same run. After a cap stop it holds
    only the rows that were fetched, which are the ones that did not fit.
    """
    consumed_page_ids = {r.get("page_id") for r in cluster.rows}
    skipped: list[dict] = []

    def on_fetched(failed: list[dict]) -> None:
        skipped.extend(failed)
        _record_fetches(cluster, skipped, attempts, today)

    print(f"\n=== Building brief {index}/{total}: {cluster.theme} / {cluster.sub_angle} ===")
    try:
        with capped(guard):
            cluster_dir, _ = write_brief(cluster, on_fetched)
    except FetchError as exc:
        print(f"!! Brief aborted: {exc}")
        _send_fetch_failure_telegram(cluster, skipped=skipped, aborted=True)
        return UNFETCHABLE, consumed_page_ids
    except CostCapReached:
        print(f"!! Brief {index}/{total} stopped by the cost cap; its rows stay in the queue.")
        return CAPPED, consumed_page_ids - {s["page_id"] for s in skipped}
    except Exception as exc:  # noqa: BLE001
        # Anything else from the LLM/synthesis stack (rate limits, long-context
        # gating, transient 5xx, etc.) used to crash the whole systemd unit and
        # silently kill the remaining briefs in the run. Now: log, alert,
        # mark this cluster's rows as consumed (so the next iteration picks a
        # different theme), and keep going.
        print(f"!! Brief {index}/{total} crashed: {type(exc).__name__}: {exc}")
        if crashes is not None:
            crashes.append(f"{type(exc).__name__}: {exc}")
        return CRASHED, consumed_page_ids
    print(f"Brief written: {cluster_dir}")
    if skipped:
        print(f"!! Skipped {len(skipped)} unreachable sources:")
        for s in skipped:
            print(f"   - {s['title'][:60]}  {redact(s['url'])}  ({s['error']})")
        failed_ids = {s["page_id"] for s in skipped}
        cluster.rows = [r for r in cluster.rows if r.get("page_id", "") not in failed_ids]
        if len(cluster.rows) < MIN_ROWS_PER_BRIEF:
            print(
                f"!! Only {len(cluster.rows)} source(s) survived (< MIN={MIN_ROWS_PER_BRIEF}); "
                "still publishing what we have but flagging the brief."
            )

    notebooklm_url = ""
    audio_url = ""
    visuals: dict[str, str] = {}
    if mcp_publish:
        try:
            from pipeline.summarize_daily.notebooklm_publisher import publish

            result = publish(
                cluster_dir=cluster_dir,
                theme=cluster.theme,
                sub_angle=cluster.sub_angle,
                vault_entry_slug=cluster.vault_entry,
                sources=[
                    {
                        "title": r.get("title", ""),
                        "author_host": r.get("author_host", ""),
                        "type": r.get("type", ""),
                        "relevance": r.get("relevance", ""),
                    }
                    for r in cluster.rows
                ],
            )
            notebooklm_url = result.notebook_url
            audio_url = result.audio_url
            visuals = {
                "slide_deck": result.slide_deck_path,
                "mind_map": result.mindmap_path,
                "infographic": result.infographic_path,
            }
            print(
                f"NotebookLM: {result.notebook_url}  status={result.status}  "
                f"audio_url={'yes' if audio_url else 'no'}  "
                f"slides={'yes' if result.slide_deck_path else 'no'}  "
                f"mindmap={'yes' if result.mindmap_path else 'no'}  "
                f"infographic={'yes' if result.infographic_path else 'no'}"
            )
        except Exception as exc:  # noqa: BLE001
            print(f"!! MCP publish failed: {exc}")

    # Vault dir for the derivative theory + application entries written by
    # poc_brief_v2.run_cluster. Resolved here (not via the publisher) so the
    # Telegram message can surface it even if NotebookLM publish failed.
    sub_slug_for_vault = cluster_dir.name.split("--", 1)[-1] if "--" in cluster_dir.name else cluster_dir.name
    today_for_vault = cluster_dir.name.split("--", 1)[0] if "--" in cluster_dir.name else ""
    vault_brief_dir = (
        STATE_ROOT / "obsidian-vault" / "gonzalo-book" / "deep-dive"
        / cluster.theme / f"{today_for_vault}--{sub_slug_for_vault}"
        if today_for_vault else None
    )

    # Notion gets the notebook URL (long-lived); audio_url is a CDN URL that
    # may rotate, so it's not the right thing to persist back to the source row.
    ok, errors = mark_summarized(cluster.rows, cluster_dir, notebooklm_url=notebooklm_url)
    print(f"\nNotion updates: {ok} ok, {len(errors)} failed.")
    for e in errors:
        print(f"  ! {e['page_id']}: {e['error']}")

    _send_telegram(
        cluster,
        cluster_dir,
        notebooklm_url,
        ok,
        len(errors),
        skipped=skipped,
        audio_url=audio_url,
        index=index,
        total=total,
        visuals=visuals,
        vault_dir=vault_brief_dir if vault_brief_dir and vault_brief_dir.exists() else None,
    )

    append_metric(
        DAILY_LOG,
        "daily-summarizer",
        theme=cluster.theme,
        sub_angle=cluster.sub_angle,
        rows=len(cluster.rows),
        notion_ok=ok,
        notion_fail=len(errors),
        notebooklm_url=notebooklm_url,
        audio_url=audio_url,
        slide_deck_path=visuals.get("slide_deck", ""),
        mindmap_path=visuals.get("mind_map", ""),
        infographic_path=visuals.get("infographic", ""),
        cluster_dir=str(cluster_dir.relative_to(STATE_ROOT)),
    )
    return PRODUCED, consumed_page_ids


def main(argv: list[str] | None = None, today: date | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    g = parser.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--apply", action="store_true")
    parser.add_argument("--mcp-publish", action="store_true", help="Upload to NotebookLM.")
    parser.add_argument(
        "--skip-themes",
        default="",
        help="Comma-separated theme names to skip this run.",
    )
    parser.add_argument(
        "--max-cost-usd",
        type=float,
        default=1.0,
        help="Cap per run: a paid call that could pass it is refused and the run stops (default $1.00). "
             "The claude -p pre-summary of a very long source is not counted.",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=3,
        help="How many briefs to produce in this run (default 3, ≈3h of audio).",
    )
    args = parser.parse_args(argv)
    today = today or date.today()

    skip_themes = {t.strip() for t in (args.skip_themes or "").split(",") if t.strip()}

    print("Loading pending rows from Notion...")
    rows = fetch_pending_rows()
    print(f"Pending reachable rows: {len(rows)}")
    attempts = FetchAttempts(FETCH_ATTEMPTS, today)
    over_cap = OverCapRows(OVER_CAP)
    pending_ids = [r.get("page_id", "") for r in rows]
    if args.apply:
        attempts.keep_only(pending_ids)
        over_cap.keep_only(pending_ids)
    waiting = over_cap.waiting(pending_ids, args.max_cost_usd)
    release = f"raise --max-cost-usd, or remove their entries from {OVER_CAP}"
    print(f"Rows waiting for a higher cost cap: {len(waiting)}" + (f" ({release})" if waiting else ""), flush=True)
    if not rows:
        print("Research queue empty — no brief today.")
        return 0

    # --dry-run shows what the FIRST pick would be — no need to expand to N for
    # the cost forecast since each brief costs roughly the same.
    if args.dry_run:
        cluster = pick_cluster(rows, skip_themes=skip_themes, excluded_page_ids=waiting)
        if cluster is None:
            print("No eligible cluster after skip filter.")
            return 0
        _print_dry_run(cluster)
        if args.count > 1:
            print(f"\n(--count={args.count} would produce up to {args.count} briefs at ~$0.40 each.)")
        return 0

    # Rows at the limit whose retirement never reached Notion: write it now, never fetch them again.
    consumed: set[str] = {r["page_id"] for r in rows if attempts.exhausted(r.get("page_id", ""))}
    for page_id in sorted(consumed):
        _retire(attempts, page_id, today)
    consumed |= waiting

    used_themes: set[str] = set(skip_themes)
    guard = CostGuard(args.max_cost_usd)
    produced = 0
    produced_usd = 0.0
    crashes: list[str] = []
    did_not_fit: set[str] = set()

    index = 1
    while index <= max(args.count, 1):
        cluster = pick_cluster(
            rows,
            skip_themes=used_themes,
            excluded_page_ids=consumed,
        )
        if cluster is None:
            print(
                f"\nNo more eligible clusters after {produced} brief(s) "
                f"(target {args.count}). Stopping early."
            )
            break
        if produced and not guard.allows_another_brief(produced_usd / produced):
            break
        print(f"\n--- Daily brief {index}/{args.count} ---")
        spent_before = guard.spent_usd
        outcome, used_ids = _run_one_brief(
            cluster,
            mcp_publish=args.mcp_publish,
            attempts=attempts,
            guard=guard,
            today=today,
            index=index,
            total=args.count,
            crashes=crashes,
        )
        consumed |= used_ids
        if outcome == UNFETCHABLE:
            continue  # nothing was built: the brief and its theme are still open
        if outcome == PRODUCED:
            produced += 1
            produced_usd += guard.spent_usd - spent_before
        # Only a brief that had the whole cap to itself proves that it does not fit.
        if outcome == CAPPED and spent_before == 0 and not guard.no_price:
            did_not_fit = used_ids
            over_cap.remember(did_not_fit, guard.cap_usd)
        if guard.stop_reason:  # also set when only the vault entries were refused
            break
        used_themes.add(cluster.theme)
        index += 1

    print(f"\nDone — {produced}/{args.count} brief(s) produced this run, {guard.spent_usd:.4f} USD.")
    problems = list(crashes)
    if guard.stop_reason:
        problems.append(guard.stop_reason)
    if not produced:
        note = ""
        if did_not_fit:
            note = (f"a single brief does not fit under the cap. Its {len(did_not_fit)} row(s) wait until the cap "
                    f"is above {guard.cap_usd:.2f} USD; the other rows go first from the next run on.")
        elif guard.stop_reason:
            note = "the same rows will be picked again next run."
        elif waiting and not crashes:
            note = (f"no other row is left, and {len(waiting)} row(s) wait for a cost cap above "
                    f"{guard.cap_usd:.2f} USD. No paid call was made for them.")
        if note:
            problems.append(f"No brief was produced: {note}")
            print(f"!! {problems[-1]}", flush=True)
    if problems:
        _send_run_verdict_telegram(produced, args.count, problems, today=today)
    # The exit code rule is in the module docstring.
    return 1 if crashes and not produced and not guard.stop_reason else 0


def _summary_50w(cluster_dir: Path, cluster: Cluster) -> str:
    """Pull the first ≤50 words from application.md's opening paragraph (the
    cluster's punchline) and prepend theme/sub-angle. Deterministic, no LLM."""
    app_md = cluster_dir / "application.md"
    body = ""
    if app_md.exists():
        for para in app_md.read_text().split("\n\n"):
            stripped = para.strip()
            if stripped and not stripped.startswith("#") and not stripped.startswith(">"):
                body = stripped
                break
    words = body.split()
    if len(words) > 45:
        body = " ".join(words[:45]) + "…"
    return body or f"{cluster.theme} / {cluster.sub_angle} — {len(cluster.rows)} sources synthesized."


def _esc(text: str) -> str:
    """Escape `& < >` for Telegram HTML parse mode. Required for any dynamic
    content interpolated into the message — otherwise a theme name with `&`
    in it would 400 the sendMessage call."""
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _skipped_lines(skipped: list[dict]) -> list[str]:
    lines: list[str] = []
    for s in skipped:
        lines.append(f"• {_esc(s.get('title','')[:60])} — {_esc(s.get('error',''))}")
        if s.get("note"):
            lines.append(f"  {_esc(s['note'])}")
        url = s.get("url", "")
        if url:
            lines.append(f'  <a href="{url}">source</a>')
    return lines


def _send_telegram(
    cluster: Cluster,
    cluster_dir: Path,
    notebooklm_url: str,
    notion_ok: int,
    notion_fail: int,
    skipped: list[dict] | None = None,
    audio_url: str = "",
    index: int = 1,
    total: int = 1,
    visuals: dict[str, str] | None = None,
    vault_dir: Path | None = None,
) -> None:
    try:
        from pipeline.telegram import send  # noqa: WPS433 (local import: optional dep)
    except Exception as exc:  # noqa: BLE001
        print(f"!! Telegram import failed: {exc}")
        return

    skipped = skipped or []
    visuals = visuals or {}
    summary = _summary_50w(cluster_dir, cluster)
    # Progress-aware header so the dedicated channel reads as a queue:
    # `Audio 1/3 ready`, `Audio 2/3 ready`, etc.
    header = (
        f"🎧 Audio {index}/{total} ready — {_esc(cluster.theme)}"
        if notebooklm_url
        else f"📚 Brief {index}/{total} — {_esc(cluster.theme)} (publish failed)"
    )
    lines = [
        header,
        f"Sub-angle: {_esc(cluster.sub_angle)}",
        f"Sources: {len(cluster.rows)} | Notion: {notion_ok} ok / {notion_fail} fail",
    ]
    if skipped:
        lines.append(f"⚠️ Skipped {len(skipped)} unreachable source(s) — see below.")
    lines.extend(["", _esc(summary), ""])
    # The `audio_url` field (Google CDN URL) is dropped from the message —
    # it requires Google Sign-In and isn't shareable. The NotebookLM project
    # URL opens the audio panel in the mobile app, which is what Gonzalo
    # actually clicks on his commute. Rendered as an HTML href so the URL
    # doesn't take up half the line.
    if notebooklm_url:
        lines.append(f'🎧 <a href="{notebooklm_url}">Listen</a>')
    else:
        lines.append(f"Cluster dir: <code>{_esc(str(cluster_dir.relative_to(STATE_ROOT)))}</code>")
    # Companion visuals live in the same NotebookLM studio panel as the audio,
    # so a single tap on Listen surfaces all of them. The line below is a status
    # indicator — it tells Gonzalo which artifacts to expect when he opens the
    # notebook on his commute, without burning screen space on three redundant
    # links to the same URL.
    visual_indicators = []
    if visuals.get("slide_deck"):
        visual_indicators.append("📊 Slides")
    if visuals.get("mind_map"):
        visual_indicators.append("🧠 Mind map")
    if visuals.get("infographic"):
        visual_indicators.append("🖼️ Infographic")
    if visual_indicators:
        lines.append(" + ".join(visual_indicators) + " in the same notebook")
    if vault_dir is not None:
        try:
            vault_rel = vault_dir.relative_to(STATE_ROOT)
        except ValueError:
            vault_rel = vault_dir
        lines.append(f"📁 Vault: <code>{_esc(str(vault_rel))}</code>")
    if skipped:
        lines.append("")
        lines.append("Skipped sources:")
        lines.extend(_skipped_lines(skipped))
        lines.append("")
        lines.append("To ban permanently: add the URL to <code>config/fetch_denylist.txt</code>.")
    text = "\n".join(lines)
    try:
        rc = send(text, chat_id=_daily_chat_id(), parse_mode="HTML")
        print(f"Telegram send rc={rc}")
    except Exception as exc:  # noqa: BLE001
        print(f"!! Telegram send failed: {exc}")


def _error_signature(error: str) -> str:
    """Collapse errors differing only by ids/hashes (e.g. cache file names)."""
    return re.sub(r"[0-9a-fA-F]{8,}", "<id>", error)[:300]


def _distinct_signatures(crashes: list[str]) -> list[str]:
    return list(dict.fromkeys(_error_signature(c) for c in crashes))


def _zero_brief_streak(today: date, log_path: Path) -> tuple[int | None, str]:
    """(days since last produced brief, its date) from DAILY_LOG; (None, "") if none."""
    last = ""
    try:
        for line in log_path.read_text().splitlines():
            try:
                ts = json.loads(line).get("ts", "")[:10]
            except (ValueError, AttributeError):
                continue
            last = max(last, ts)
    except OSError:
        pass
    if not last:
        return None, ""
    return (today - date.fromisoformat(last)).days, last


def _should_send_verdict(today: date, signatures: list[str], state_path: Path) -> bool:
    """False on a systemd retry that hit the same signatures already sent today."""
    try:
        prev = json.loads(state_path.read_text())
    except (OSError, ValueError):
        return True
    return not (prev.get("date") == today.isoformat() and prev.get("signatures") == sorted(signatures))


def _record_verdict(today: date, signatures: list[str], state_path: Path) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({"date": today.isoformat(), "signatures": sorted(signatures)}))


def _verdict_text(produced: int, total: int, signatures: list[str], streak: int | None, last: str) -> str:
    lines = [f"⚠️ Daily brief: {produced}/{total} produced", ""]
    lines += [f"<code>{_esc(s)}</code>" for s in signatures]
    if produced == 0:
        lines.append("")
        if streak is None:
            lines.append("No brief on record in the run log.")
        elif streak > 0:
            lines.append(f"0 briefs for {streak} day(s) (last brief {last}).")
    return "\n".join(lines)


def _send_run_verdict_telegram(
    produced: int, total: int, crashes: list[str], today: date | None = None
) -> None:
    """One end-of-run message replacing per-brief crash pings (io-a3179469)."""
    today = today or date.today()
    signatures = _distinct_signatures(crashes)
    if not _should_send_verdict(today, signatures, ALERT_STATE):
        print("Run verdict already sent today with same signatures — skipping Telegram.")
        return
    streak, last = _zero_brief_streak(today, DAILY_LOG)
    try:
        from pipeline.telegram import send  # noqa: WPS433
    except Exception as exc:  # noqa: BLE001
        print(f"!! Telegram import failed: {exc}")
        return
    try:
        rc = send(_verdict_text(produced, total, signatures, streak, last),
                  chat_id=_daily_chat_id(), parse_mode="HTML")
        print(f"Telegram send (verdict) rc={rc}")
    except Exception as exc:  # noqa: BLE001
        print(f"!! Telegram send failed: {exc}")
        return
    _record_verdict(today, signatures, ALERT_STATE)


def _send_fetch_failure_telegram(
    cluster: Cluster,
    skipped: list[dict],
    aborted: bool,
) -> None:
    """Notify when fetch errors block the brief (full or partial)."""
    try:
        from pipeline.telegram import send  # noqa: WPS433
    except Exception as exc:  # noqa: BLE001
        print(f"!! Telegram import failed: {exc}")
        return
    header = "❌ Daily brief ABORTED" if aborted else "⚠️ Daily brief — fetch failures"
    lines = [
        header,
        f"Theme: {_esc(cluster.theme)}  /  sub-angle: {_esc(cluster.sub_angle)}",
        f"Failed sources: {len(skipped)} / {len(cluster.rows)}",
        "",
    ]
    lines.extend(_skipped_lines(skipped))
    lines.append("")
    lines.append("Ban a URL: add it to <code>config/fetch_denylist.txt</code>.")
    try:
        rc = send("\n".join(lines), chat_id=_daily_chat_id(), parse_mode="HTML")
        print(f"Telegram send (failure) rc={rc}")
    except Exception as exc:  # noqa: BLE001
        print(f"!! Telegram send failed: {exc}")


if __name__ == "__main__":
    sys.exit(main())

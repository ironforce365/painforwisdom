# Backlog

Snapshot 2026-11-30 from `jarvis wo list painforwisdom`, `jarvis fo list painforwisdom`,
`jarvis backlog list painforwisdom`, `gh issue list` (no open issues) and `gh pr list` (one open PR).
No item carries a priority field; order below is the lead's: in-flight work first, then what touches
prod or readers, then pipeline follow-ups, then items that look done and need closing.
Live source of truth is the commands above; refresh this page when it drifts.

## 1. In flight

1. **fo-f7e5e389 Blog engage** (5/7 children done; manager wo-b6ee5187 idle). Remaining:
   wo-1b7ce595 heart + comments section + privacy text (`needs_review`, panel gave up) and
   wo-d59ad8fb engage go-live (blocked by wo-1b7ce595). Spec `2026-11-19-blog-engage.md`.
2. **wo-ea199982 Adopt the scoped Cloudflare token** (`needs_review`, one catalog setting held for the user).
3. **Ship PR #156 (unpublish)**: merged 2026-11-23, after `pipeline-v0.1.14`, so not in prod
   (`git log pipeline-v0.1.14..origin/main`).

## 2. Prod and reader-facing

4. bl-8b9778e9 Blog site: real 404 page. Pages answers 200 + home page for unknown paths, so broken
   post links cannot be monitored.
5. bl-04b935fd Console: choose engine (v1 LangGraph / v2 sessions) at launch (decision order do-c1846a63).
6. bl-ebe8c8d6 Console: at 1280 px the debug panel overlaps the `summarizer` DAG node.

## 3. Pipeline and console follow-ups

7. bl-fa81b290 Answer kb_curator approvals and error retry/abort from the console, not Telegram.
   Check first: spec `2026-11-05-console-end-to-end.md` (PR #119) may already cover it.
8. bl-930cef66 Agentic stages for session pipeline v2.
9. bl-95696b49 Session pipeline v2: resume after crash and `--dir` batch.
10. bl-965cb1d9 Console: stream token usage within one LLM call (spec `2026-11-03-console-operability.md` §4.5).
11. bl-ccd91f81 Console: per-node `paused_s` / `resumed_at` in run detail, to hatch HITL pauses on finished runs.
12. bl-576c6ed8 Rest of the project split: CI path filters, coach repair, full Jarvis split.
13. bl-89f83eb6 Coach to Claude 5: needs grounding re-calibration first; model pin sits in PR #78.

## 4. Jarvis OS items filed on this project

14. bl-97ec0012 Accepting an escalated assumption does not wake an idle worker.
15. bl-d384d58f Alarm flag "blocked on a decision only the user can take" not cleared after the answer.

## 5. Looks done or obsolete: confirm and close (see [Your move](/your-move.md))

- bl-dff0b22f v2 sessions inherit stale `ANTHROPIC_AUTH_TOKEN`: fixed by PR #134,
  `pipeline/v2/session.py:70` blanks it.
- bl-c53adc0f WordPress Personal plan purchase: WordPress publishing retired (PR #150).
- bl-849334c0 Console as systemd unit from the live folder: done (PR #109); the other half
  (`processed/` under `STATE_ROOT`) is not: prod runs still live in the live checkout's `processed/`
  (`OPERATIONS.md` §9).

## Open PRs

- PR #78 perf(coach) turn-latency fix stack, open, not draft; PR #87 with the same title merged
  2026-10-31. bl-89f83eb6 says the coach model pin sits in #78.

---
type: Jarvis Order Playbook
title: Feature
description: A spec section or a new capability in the pipeline, console or coach. The spec is the contract; read it by section.
tags: [feature]
jarvis_rank: 40
jarvis_kinds: [planner, manager]
jarvis_child: true
jarvis_match: [add, new, build, support, spec, console, dashboard, publish target, pipeline v2]
---
# Feature

1. Your spec section: `jarvis spec toc` / `jarvis spec section` on `docs/superpowers/specs/<spec>.md`; never read a spec whole.
2. Past calls that bind you: [Decisions](/decisions.md); open neighbours: `pilot list painforwisdom`.
3. Console work: `OPERATIONS.md` §9 and `pipeline/ui/e2e/decision_tree.json`; every run branch needs a console action (spec `2026-11-05-console-end-to-end.md`).
4. Stage prompts live in `pipeline/agents/`; `load_agent_prompt` strips from `## OUTPUT` on (kn-ca306ce5).
5. Tests per `CLAUDE.md` "Tests"; a new test file lands in CI core unless marked integration. UI change: screenshot in the PR (kn-eeda2d24).
6. Add a line to [Decisions](/decisions.md) for any choice the spec did not settle.

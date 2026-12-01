---
type: Jarvis Order Playbook
title: Bug fix
description: One defect in the pipeline, console or coach. Load the cited entries and the one module named; widen only if the cause is elsewhere.
tags: [bugfix]
jarvis_rank: 30
jarvis_kinds: [investigator, analyst]
jarvis_match: [fix, bug, broken, regression, crash, fails, failed, error, wrong, stale]
---
# Bug fix

1. The backlog item or issue and every `kn-…` it cites: `jarvis backlog show <id>`, `jarvis learn show <ids>`; then `jarvis learn search "<symptom>"`.
2. The named module through Serena. Component map: [Brief](/brief.md) "What it is".
3. Prod-only bugs: state lives under `PAINFORWISDOM_STATE_ROOT`, code in the live checkout; dev has both the same, so test with two roots (kn-d7a7d3ed).
4. Tests: `CLAUDE.md` "Tests". A console change needs `cd pipeline/ui/e2e && npm test` (`npm ci` first in a fresh worktree, kn-7076060a) and a screenshot (kn-eeda2d24).
5. Merged is not live: say in the PR whether it needs a ship ([Release](/playbooks/release.md)).

---
type: Jarvis Order Playbook
title: Release
description: Ship the pipeline or the coach. The ship scripts are the whole procedure; shipping is gated, and both lines move the same live checkout.
tags: [release, shipit]
jarvis_rank: 20
jarvis_match: [ship, shipit, ship-it, cut a release, new release, deploy, redeploy, deploy-live]
---
# Release

- Pipeline: `pipeline/scripts/shipit.sh [patch|minor|major|X.Y.Z] [--base <40-char sha>]` (`OPERATIONS.md` §9). Coach: the `/coach-ship-it` skill.
- Lead session: the `shipper` agent runs it; who may approve a release is in `.claude/agents/lead.md` "Limits".
- Jarvis work orders: gated as a release, by exact string: `jarvis brief gates` first; a `--dry-run` is gated too (kn-b0969a85, kn-f6c07506).
- From a worktree the Telegram notify fails for lack of `.env`; non-fatal (kn-6d80c7ef).
- Deploy refused on an active prod run: wait, then rerun `pipeline/scripts/deploy-live.sh <tag>`, never the ship.
- Know what ships: `git log <last pipeline-v tag>..origin/main`; merged is not live (kn-f1e2a490).
- A coach ship runs `docker compose up -d` for the whole stack, so it creates any service container that is missing: compare `docker ps` with the compose services before shipping.
- After a coach ship, check auth by content: a protected route answers 401 without the token; never print the env file or the token.
- After: update [Not verified](/not-verified.md) for what went live and close its items in `pilot list painforwisdom`.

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

## The main checkout has local changes

`shipit.sh` refuses when the checkout it runs from has uncommitted tracked changes (staged or not; untracked
files, submodule dirt and the OS-managed files it lists are ignored). Do not clean that checkout: the changes are
not yours. Ship from a throwaway worktree instead (how `pipeline-v0.1.19` shipped):

1. `git fetch origin`, then `git worktree add --detach <dir> origin/main`.
2. From `<dir>`: the ship command with `--dry-run` first; read its plan (tag, `base:` sha, the PR list).
3. The same command without `--dry-run`.
4. `git worktree remove <dir>`.

From a worktree the Telegram notify is not sent (no `.env`, see above); report the ship yourself.

## Pinning a pipeline ship below the head of main (`--base`)

- Use `--base <full sha>` when `origin/main` holds merged changes that must not reach the live checkout yet,
  typically coach changes waiting for their own coach ship. Pick the last commit whose whole range you want live;
  check it with `git log <last pipeline-v tag>..<sha>`. `pipeline-v0.1.19` was pinned this way (`2b17382`,
  below merged coach PRs); after it the console answered the new version and the coach containers were not
  restarted.
- A pipeline deploy (`pipeline/scripts/deploy-live.sh`) moves the live checkout, which is also the coach's build
  source, but never touches docker ("coach untouched"): the coach containers keep running their last build, and
  any later rebuild in that checkout would build the coach code the pipeline ship brought along.

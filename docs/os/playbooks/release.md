---
type: Jarvis Order Playbook
title: Release
description: Ship the pipeline or the coach. The ship scripts are the whole procedure; shipping is gated. A pipeline ship moves the live checkout and restarts the console; a coach ship makes the host pull published images and touches neither.
tags: [release, shipit]
jarvis_rank: 20
jarvis_match: [ship, shipit, ship-it, cut a release, new release, deploy, redeploy, deploy-live]
---
# Release

- Pipeline: `pipeline/scripts/shipit.sh [patch|minor|major|X.Y.Z] [--base <40-char sha>]` (`OPERATIONS.md` §9).
- Coach (`services/coach/RELEASE.md`, or the `/coach-ship-it` skill). GitHub Actions publishes the images; the host pulls them and builds nothing.
  - Ship: `services/coach/scripts/ship-it.sh [patch|minor|major|X.Y.Z] [--base <40-char sha>]`. It refuses a commit without `.github/workflows/coach-images.yml`: pass a later one.
  - Deploy a published version: `services/coach/scripts/deploy-live.sh vX.Y.Z`
  - Go back to the version before: `services/coach/scripts/deploy-live.sh --rollback`
  - No `~/.coach-releases/current` on the host yet: it is the first image-based ship. Follow "First ship" in `RELEASE.md`; it has a strict order and owner steps.
- Lead session: the `shipper` agent runs it; who may approve a release is in `.claude/agents/lead.md` "Limits".
- Jarvis work orders: gated as a release, by exact string: `jarvis brief gates` first; a `--dry-run` is gated too (kn-b0969a85, kn-f6c07506).
- From a worktree the Telegram notify fails for lack of `.env`; non-fatal (kn-6d80c7ef).
- Pipeline deploy refused on an active prod run: wait, then rerun `pipeline/scripts/deploy-live.sh <tag>`, never the ship.
- Know what ships: `git log <last pipeline-v tag>..origin/main` (coach: `<last v tag>..origin/main`); merged is not live (kn-f1e2a490).
- A coach deploy starts the whole stack, so it creates any service container that is missing: compare `docker ps` with `~/.coach-releases/current/scripts/coach-compose.sh config --services` before shipping.
- After a coach ship, `curl -fsS http://127.0.0.1:8800/health` must answer the new version, and the digests in the publish run's summary must equal those in `~/.coach-releases/current/images.env` (commands: "Check a ship" in `RELEASE.md`).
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

- **Hard rule until the first image-based coach ship has succeeded** (`~/.coach-releases/current` exists on
  the host): pin every pipeline ship below the merge of the coach image change. The installed coach watchdog
  still reads the live checkout's compose file, and the new one there would make every heal fail. Command:
  "First ship" step 1 in `services/coach/RELEASE.md`. The first pipeline ship above that merge also closes
  the way back to coach v0.1.19, so wait until the new coach release has proved itself.
- After that, coach changes on `main` are no reason to pin: a pipeline ship moves the live checkout, and the
  coach runs from its own release folder.
- Otherwise use `--base <full sha>` when `origin/main` holds merged pipeline changes that must not go live yet.
  Pick the last commit whose whole range you want live; check it with `git log <last pipeline-v tag>..<sha>`.

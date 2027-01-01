---
name: coach-ship-it
description: Ship a new coach version — cut release/X.Y.Z from merged origin/main, bump + tag vX.Y.Z on it, push, wait until GitHub Actions has published the images, then pull and start them on the host via services/coach/scripts/ship-it.sh, notify Telegram. Also says how to deploy a published version and how to roll back. Use when the user says "ship the coach", "ship coach vX.Y.Z", "release the coach", "cut a coach release", "deploy a new coach tag", or "roll back the coach".
---

# coach-ship-it

Wrapper around `services/coach/scripts/ship-it.sh` (process: `services/coach/RELEASE.md`).
The host pulls published images and builds nothing.

| To | Run, from the repo root |
|---|---|
| Ship a new version | `services/coach/scripts/ship-it.sh [bump] [--base <40-char sha>]` |
| Deploy a version that is already published | `services/coach/scripts/deploy-live.sh vX.Y.Z` |
| Go back to the version before | `services/coach/scripts/deploy-live.sh --rollback` |

The rest of this file is about the first. The other two restart the live coach as well: confirm first.

## Argument: optional `patch` (default) | `minor` | `major` | `X.Y.Z`

The version derives from the latest `v*` tag; main's pyproject holds the placeholder `0.0.0`.

## Pre-flight

1. **First image-based ship?** If `~/.coach-releases/current` does not exist on the host, stop and
   follow "First ship" in `services/coach/RELEASE.md`: it has a strict order and owner steps.
2. The code must already be merged to `main`. Run from the dev checkout at `origin/main`
   (`git pull --ff-only`), or pass `--base <40-char sha>` of an `origin/main` commit.
   `gh auth status` must be logged in.
3. Show the plan: `services/coach/scripts/ship-it.sh --dry-run [bump]`.
4. **Confirm.** "About to ship `<tag>` (branch `release/X.Y.Z`): push it, let GitHub Actions publish
   the images, then pull them and restart the live coach stack. Confirm?" — wait for an explicit yes.

## Execution

```bash
services/coach/scripts/ship-it.sh [bump] [--base <40-char sha>]
```

Run it in the background: it waits up to 90 minutes for the publish run. In order:

1. Tag: release branch, version bump, tag, push, GitHub release.
2. Wait for the `coach-images.yml` run of that tag. No success, no deploy.
3. Pull: `deploy-live.sh` pulls both images and prepares `~/.coach-releases/vX.Y.Z`.
4. Health: it starts them and waits until `/health` answers the new version and every service runs.
5. `~/.coach-releases/current` moves to the new version, and the watchdog restarts from it.

First turn after the restart is ~55s (cold reranker, once per process); the bot's 240s limit
covers it.

## Error handling

Once the tag is pushed, never run `ship-it.sh` again for that version and never delete the tag or the
branch.

- **Refused before pushing** (dirty tree, HEAD not origin/main, commit without `coach-images.yml`, `gh`
  missing or logged out, tag/branch exists, lock held): relay the message; nothing was published.
- **Publish failed or timed out:** nothing was deployed, production has not changed. Read the run the
  script printed. If it failed, `gh run rerun <id>`; if it still runs, wait. Once it has succeeded,
  `deploy-live.sh <tag>`. If the tagged code is the cause, fix it on main and ship a new version.
- **`cannot pull <image>`:** production has not changed. The version is unpublished (check the run) or
  a package is not public (an owner step, "First ship" step 6 in `RELEASE.md`). Then
  `deploy-live.sh <tag>`.
- **`<tag> was not deployed. <previous> runs again.`:** the new version did not start correctly and
  the deploy put the previous one back. Report the `coach-agent` log lines it printed. The fix is a
  new version, or `deploy-live.sh <tag>` when the cause was on the host.
- **`THE COACH MAY BE DOWN`:** report at once, with
  `~/.coach-releases/current/scripts/coach-compose.sh ps`. If both versions failed for the same reason (a
  port in use, a mount, a missing setting), the env file or the host is at fault and another version does
  not help: the owner corrects it, then `deploy-live.sh <previous>`.
- **`line N of <env file>: docker compose and systemd ... do not read the same usable value for <NAME>`:**
  production has not changed. Report the line number and the name; never print the line. The owner writes it
  as "Lines of the env file" in `RELEASE.md` says, then `deploy-live.sh <tag>`. The check covers the agent
  port, the bridge address and the host paths. From the first release after v0.1.20 the watchdog reads every
  variable as the deploy does, so no other line needs a special form; an older one still misreads them.
- **Telegram: `cannot read its settings, auto-heal is OFF`:** the watchdog runs but heals nothing until docker
  compose can read the env file. The message names the cause without a value; the owner corrects it.
- **`WATCHDOG WAS NOT INSTALLED`:** the new version is live but nothing heals it. Fix the cause, then
  `~/.coach-releases/current/scripts/install-watchdog.sh`.
- **`WATCHDOG WAS NOT RESTARTED`:** the deploy failed and the watchdog may probe an old port. The same
  command, once the cause is fixed.
- **Any other deploy failure:** the table under "Deploy a published version" in `RELEASE.md`.
- **gh release failure:** non-fatal; the script prints the command to publish later.

## Post-run

1. `curl -fsS http://127.0.0.1:8800/health` answers the new version.
2. Compare the digests in the publish run's summary with `~/.coach-releases/current/images.env`; both
   must match (commands: "Check a ship" in `RELEASE.md`).
3. Surface the tag shipped, the release page, the health answer, the digest comparison and
   `~/.coach-releases/current/scripts/coach-compose.sh ps`.

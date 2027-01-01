# Coach release process

A coach release is two versioned images. Pushing the tag `vX.Y.Z` makes GitHub Actions build them
once and publish them; the host pulls them and starts them. The host builds nothing and runs no git
for a deploy, and a rollback starts images it still has.

**Is this the first image-based ship?** If `~/.coach-releases/current` does not exist on the host,
follow [First ship](#first-ship) instead of "Ship a new version". Its order is strict.

The pipeline has its own release line, `pipeline-vX.Y.Z` tags (`OPERATIONS.md` §9). The two lines
share no version, no lock and no deployed code.

## Commands

From a clean checkout of `origin/main`:

| To | Run |
|---|---|
| Ship a new version | `services/coach/scripts/ship-it.sh` |
| Deploy a version that is already published | `services/coach/scripts/deploy-live.sh vX.Y.Z` |
| Go back to the version before | `services/coach/scripts/deploy-live.sh --rollback` |
| Ask the running coach its version | `curl -fsS http://127.0.0.1:8800/health` |
| See which release is current | `readlink ~/.coach-releases/current` |
| Run compose on the deployed release | `~/.coach-releases/current/scripts/coach-compose.sh ps` |

`deploy-live.sh` needs no checkout: `~/.coach-releases/current/scripts/deploy-live.sh` is the same
script, from the running release.

## Concepts

- **Tag** `vX.Y.Z`. The next version derives from the latest `v*` tag. `services/coach/pyproject.toml`
  on main holds the placeholder `0.0.0`.
- **Release branch** `release/X.Y.Z`, one per version, cut from the shipped commit. Its one extra
  commit is the version bump, which the tag points at. The publish workflow refuses a tag that is on
  no `origin/release/*` branch.
- **Images** `ghcr.io/ironforce365/painforwisdom-coach:vX.Y.Z` and
  `ghcr.io/ironforce365/painforwisdom-coach-mem0:vX.Y.Z`, public, so the host needs no registry
  login. A published version is never overwritten. The tag `cache` is for builds only; never deploy it.
- **Release folder** `~/.coach-releases` (`COACH_RELEASES_DIR`):
  - `vX.Y.Z/`: `docker-compose.yml`, `scripts/`, `watchdog/` and `systemd/`, copied out of that
    version's coach image, and `images.env`, the digests of its two images. The coach is started,
    healed and rolled back by these digests, not by the tag.
  - `current`: symlink to the running version. It moves only after a healthy deploy.
  - `history`: one tag per line, added after each successful deploy or rollback. The
    [way back](#way-back-from-the-first-ship) turns every line into `vX.Y.Z abandoned`. The newest
    line of a version counts: a marked version is no rollback target and is not one of the three kept,
    until it is deployed successfully again.
  - `deploy.lock`: held during a deploy, and by the watchdog during each of its cycles.
- **Three versions are kept** on the host: the running one and the two before it. A deploy removes
  older release folders and their images. The registry keeps every version.
- **Watchdog**: `painforwisdom-coach-watchdog.service` (systemd `--user`) runs from
  `~/.coach-releases/current` and heals that release. Each deploy reinstalls and restarts it. Compose
  reads the env file for its heals and for its own settings, as for a deploy ([details](#lines-of-the-env-file)).

What the host reads, and from where:

| What | Where |
|---|---|
| Images | GitHub's container registry, at the first deploy of a version |
| Compose file, scripts, watchdog, unit | the release folder |
| Secrets and settings | `~/workspace/painforwisdom-live/services/coach/.env.coach` (`COACH_ENV_FILE`). Gitignored, and the only file a deploy reads in the live checkout. |
| Vault, corpus, allowlist | bind mounts at `VAULT_HOST_PATH`, `COACH_CORPUS_HOST_PATH` and `COACH_ACCESS_HOST_PATH`, set in the env file as absolute paths. The vault and the corpus must be existing directories, the allowlist an existing file. |
| Vault index, state, user memories, Whisper cache | docker volumes `coach_coach_data`, `coach_coach_state`, `coach_mem0_pg_data`, `coach_whisper_cache` |

A deploy or a rollback never removes a volume or a bind mount, and does not undo what is written in
them. The agent's `SessionMap` is in memory by design: a restart starts new sessions.

## Ship a new version

Land the change on `main` via PR. `gh` must be installed and logged in. Then, from a clean checkout
of `origin/main`:

```bash
services/coach/scripts/ship-it.sh --dry-run             # print the plan, change nothing
services/coach/scripts/ship-it.sh                       # patch bump
services/coach/scripts/ship-it.sh minor                 # or major, or an explicit 0.2.0
services/coach/scripts/ship-it.sh --base <40-char sha>  # ship that origin/main commit
```

Or the `/coach-ship-it` skill. The script:

1. Cuts `release/X.Y.Z`, bumps and tags it in a throwaway worktree, and pushes branch and tag.
2. Publishes a GitHub release with the commits since the previous tag (best-effort).
3. Waits for the `coach-images.yml` run the tag started, which builds, checks and publishes both
   images. Limits: 300 s to appear, `COACH_SHIPIT_PUBLISH_TIMEOUT_S` (5400 s) to finish.
4. Runs `deploy-live.sh vX.Y.Z` (next section).
5. Sends a Telegram COMPLETE or FAILED message through `notify_telegram.sh` (silent when
   `TELEGRAM_COACH_BOT_TOKEN` or `TELEGRAM_COACH_ALERT_CHAT_ID` is missing; with
   `COACH_NOTIFY_DRY_RUN=1` it prints the message instead).

Dirty `OPERATION.md`, `ASSUMPTIONS.md`, `.claude/settings.json` and `.serena/project.yml` do not
block a ship; any other tracked change does. A commit without `.github/workflows/coach-images.yml` (a
`--base` from before it existed) would start no publish run: the script refuses it, `--dry-run` included,
before it creates a branch or tag. Pass a later commit of `origin/main`.

**Once the tag is pushed, never run `ship-it.sh` again for that version and never delete the tag.**
If the ship stopped after that, wait for the publish run, then `deploy-live.sh vX.Y.Z`.

### Check a ship

```bash
curl -fsS http://127.0.0.1:8800/health                  # {"status":"ok","version":"X.Y.Z"}
~/.coach-releases/current/scripts/coach-compose.sh ps   # every service is running
systemctl --user is-active painforwisdom-coach-watchdog.service
```

Then compare the published digests with the deployed ones. The publish run writes
`<image>:vX.Y.Z@sha256:<digest>` for both images to its job summary and its log:

```bash
run=$(gh run list --workflow coach-images.yml --event push \
  --commit "$(git rev-parse 'vX.Y.Z^{commit}')" --json databaseId --jq '.[0].databaseId')
gh run view "$run" --web        # the job summary, or as text:
gh run view "$run" --log | grep -oE 'ghcr\.io/[^ ]+@sha256:[0-9a-f]{64}' | sort -u
cat ~/.coach-releases/current/images.env
```

Both `sha256:` values must be the same in the two places. If they differ, the host does not run what
was published: roll back and find out why.

### Rerun a failed publish

Production has not changed: a ship deploys only after the publish run has succeeded.

```bash
gh run list --workflow coach-images.yml --event push --limit 5   # find the run id
gh run view <run id> --log-failed                                # why it failed
gh run rerun <run id>
gh run watch <run id> --exit-status
services/coach/scripts/deploy-live.sh vX.Y.Z                      # once it has succeeded
```

A rerun is safe: an image already published from the same commit is skipped, and one published from
another commit is refused. A rerun uses the workflow and scripts of the tagged commit, so if those
are the cause, fix them on `main` and ship a new version.

## Deploy a published version

```bash
services/coach/scripts/deploy-live.sh vX.Y.Z
```

1. Takes `deploy.lock`. A watchdog cycle can hold it, so it waits up to 600 s.
2. Pulls both images by tag and checks their version labels. If the version is still on the host it
   uses that and needs no network.
3. Copies the release files out of the coach image into the release folder.
4. Checks the env file ([its lines](#lines-of-the-env-file)), the API token, the bridge address, the
   bind mounts (absolute paths, and the vault, corpus and allowlist exist), the host ports (one for the
   agent, and every port a started service publishes is free or held by the running container of that
   service) and the four volumes. A refusal names the variable, never its value.
5. Starts the release and waits until `/health` answers this version. 10 s later every service must
   be running.
6. Moves `current`, adds to `history`, installs the watchdog and removes old versions.

| The deploy says | What runs now | Do |
|---|---|---|
| `cannot pull ...` | what ran before | Check that the publish run succeeded and that both packages are public, then deploy again. |
| Any other `FAIL` before `start vX.Y.Z` (env file, token, bridge address, missing volumes, a tag that gives another digest) | what ran before | Fix what it names and deploy again. |
| `line N of ...: docker compose and systemd (the watchdog) do not read the same usable value for <NAME>` | what ran before | Write that line in the [accepted form](#lines-of-the-env-file) and deploy again. |
| `docker compose cannot read ...` or `systemd cannot read ...` (the env file) | what ran before | Correct that line. If it is the last one, look for a quote left open above it. |
| `a *_HOST_PATH in ... is a relative path` or `<NAME>_HOST_PATH does not name an existing directory` (or `regular file`) | what ran before | Correct that path in the env file, or restore what is missing there, and deploy again. Docker would have mounted an empty directory: an empty vault or allowlist. `--init` does not allow it either. |
| `cannot tell the one host port of coach-agent` | what ran before | Set `COACH_AGENT_PORT` to one port number, or remove it, and deploy again. |
| `<NAME> is also the port of the service ...`, `the port in <NAME> is already published by the container ...` or `something other than the current <service> already listens on the port in <NAME>`, where `<NAME>` is `COACH_AGENT_PORT` or `COACH_MONITOR_PORT` | what ran before | Set that variable to a free port, or stop what holds it (`sudo ss -ltnp` shows it), and deploy again. Two services cannot swap their ports in one deploy. |
| `vX.Y.Z was not deployed. vA.B.C runs again.` | the previous version | Read the `coach-agent` log lines it printed. Ship a fix. |
| `... did not come back healthy. THE COACH MAY BE DOWN.` | possibly nothing | `coach-compose.sh ps` and `logs`, then deploy a version that worked. If both versions failed for the same reason, such as a port already in use, a mount that fails or a missing setting, the env file or the host is at fault: every version reads that file, so another version does not help. Correct it, then deploy the version that ran before. |
| `vX.Y.Z is the current release and it does not run correctly` | the broken version | `deploy-live.sh --rollback` |
| `there is no earlier release here to put back` | possibly the failed version | The [way back](#way-back-from-the-first-ship) of the first ship. |
| `the WATCHDOG WAS NOT RESTARTED` (after one of the failures above) | as that failure says, with a watchdog that may probe an old port and restart a healthy agent | Fix the cause, then `~/.coach-releases/current/scripts/install-watchdog.sh`. |
| `its WATCHDOG WAS NOT INSTALLED` | the new version, with no working watchdog | Fix the cause, then `~/.coach-releases/current/scripts/install-watchdog.sh`. |

Missing volumes are refused because compose would create empty ones, and the coach would have no
memory. `deploy-live.sh vX.Y.Z --init` allows it, for a new installation only.

Settings other than the defaults are for tests and throwaway stacks. The installed watchdog uses
the default release folder and env file, so do not change `COACH_RELEASES_DIR` or
`COACH_ENV_FILE` in production.

One setting may change in production: `COACH_AGENT_PORT`, the agent's port on the host (default 8800,
which the commands in this file use). Set it in the env file, as a plain `COACH_AGENT_PORT=9000` line
([accepted form](#lines-of-the-env-file)), and deploy. Compose, the deploy's health check and the
watchdog all take it from there. The watchdog reads its own settings only when it starts, so a deploy
restarts it, also one that fails after it started containers. Other callers of the agent, such as the follow-along
connector, must be changed by hand. A value exported only in the shell is for throwaway stacks: it wins
over the env file for the deploy, but the systemd watchdog never sees it and would restart a healthy agent.

### Lines of the env file

From the first release after v0.1.20, docker compose alone reads the env file, for a deploy and for the
watchdog. A heal resolves **every** variable of the compose file as the deploy does, whatever form its line
has: a comment after the value, `export`, `NAME: value`, `$HOME`. systemd no longer loads the file, and the
watchdog gives compose no variable but `PATH`, `HOME` and `DOCKER_*`. What remains:

- **Edit the file, then deploy at once.** A heal uses the file as it is at that moment. An edit that is not
  deployed reaches the bot with its next heal, while the agent keeps the old values: a new `COACH_API_TOKEN`
  then gives 401 on every call. The watchdog's own settings (agent port, alert token and chat id) stay as they
  were at its start. If it is restarted between the edit and the deploy, by a crash or a reboot, it can probe
  a new port nobody listens on yet and restart a healthy agent.
- A variable exported in the shell that runs the deploy still beats the file there, and the watchdog never
  sees it. The same goes for `$NAME` in a value, when `NAME` is set only in that shell.
- If compose cannot read the file, the watchdog heals nothing, says so once on Telegram and tries again every
  minute. For that message it reads the token and the chat id without docker, which needs plain `NAME=value` lines.

Up to v0.1.20, systemd reads the file for the watchdog, which passes what it read to compose at every heal,
and the two do not read every line the same. Such a version keeps doing so until a newer one is deployed,
and a rollback to one brings it back. So the deploy still wants `COACH_AGENT_PORT`, `COACH_AGENT_BRIDGE_IP`
and every `*_HOST_PATH` variable, whose misreading does the most harm, in a form both read the same:

```
NAME=value
```

- Nothing else on the line: no `export`, no `NAME: value`, no comment after the value. A comment goes on
  a line of its own.
- The value is bare, or whole in one pair of single or double quotes. Bare: no quotes around a part, no
  backslash, no `$`, no `#` at its start or after a blank. In double quotes: no `"`, backslash or `$`. In
  single quotes: no `'` and no backslash. Spaces inside a path are fine in all three.
- `$HOME` is refused for them, because systemd does not expand it. Write the path out. `~/` at the start works.
- Leaving the variable out is fine, and so is `NAME=` for the port and the bridge address, which then
  take their default. A host path has no default. If a variable has several lines, the last one counts,
  and every one must have this form.
- Look above the line too: a quote left open, or a backslash at the end of a line, even of a comment, can
  swallow the next line.

`deploy-live.sh` refuses any other line before it starts anything (`scripts/check_env_file.py`). It reads
the file with the installed docker compose and with a port of systemd's parser, and compares the two.
It checks at a deploy only: after an edit of the env file, deploy, also when the version stays the same.

To check the file on the host at any time, also before the first ship, run this from any checkout of
this repository other than the live one. It only reads, and prints line numbers and variable names, never a value:

```bash
git fetch -q origin main && git show origin/main:services/coach/scripts/check_env_file.py | python3 -I - ~/workspace/painforwisdom-live/services/coach/.env.coach
```

## Roll back

```bash
services/coach/scripts/deploy-live.sh --rollback
# the same, without a checkout:
~/.coach-releases/current/scripts/deploy-live.sh --rollback
```

It deploys the newest version in `history` that is not `current` and not marked `abandoned`, through
the same steps, and prints which one first. It needs no network while the images of that version are
on the host. Then check `/health` as after a ship.

- Run twice, it returns to where it started. To go further back, name the version:
  `deploy-live.sh vX.Y.Z`. One that is no longer on the host is pulled again.
- It refuses, and changes nothing, when there is no `current` or no other version in `history` that is
  not marked `abandoned`. So after the first ship and before the second, the only way back is the
  [one below](#way-back-from-the-first-ship). The same holds for the first ship after that way back.
- Versions up to v0.1.19 have no published images; `deploy-live.sh` cannot deploy them.

## First ship

The first image-based ship replaces the v0.1.19 stack, which was built on the host. Follow the order.
Steps marked **Owner** need the owner's account or decision. Run the commands on the production host,
from a clean checkout of `origin/main` that is not the live checkout. Before step 1, run the
[check of the env file](#lines-of-the-env-file) and correct every line it names.

1. **No pipeline ship at or above this feature's merge before this first coach ship has succeeded.**
   The installed watchdog still reads the live checkout's compose file. A pipeline ship would put the
   new file there, and every heal would fail for lack of `COACH_IMAGE`. If a pipeline ship is urgent,
   pin it to the commit before the merge:

   ```bash
   merge=$(git log --first-parent --diff-filter=A --format=%H origin/main -- services/coach/docker-compose.build.yml | tail -1)
   pipeline/scripts/shipit.sh --base "$(git rev-parse "$merge^")"
   ```

   After the first coach ship, a pipeline ship above the merge is safe, but it closes the way back
   below, because the old watchdog runs its code and compose file from the live checkout. Do it only
   once the new release has proved itself.
2. Save the way back, both files, and the volumes' creation dates for step 7. The deploy replaces the
   installed unit, so it cannot be saved later.

   ```bash
   git show v0.1.19:services/coach/docker-compose.yml > ~/coach-v0.1.19-compose.yml
   cp ~/.config/systemd/user/painforwisdom-coach-watchdog.service ~/coach-v0.1.19-watchdog.service
   grep ExecStart ~/coach-v0.1.19-watchdog.service   # must name painforwisdom-live, not .coach-releases
   docker volume inspect --format '{{.Name}} {{.CreatedAt}}' \
     coach_coach_data coach_coach_state coach_mem0_pg_data coach_whisper_cache > ~/coach-v0.1.19-volumes.txt
   ```

   Do not prune images: `coach-coach-agent`, `coach-telegram-bot`, `coach-monitor` and
   `coach-mem0-api` are the v0.1.19 build. The new images need about 14 GB more on the docker disk,
   and a download of about 4.3 GB: check `df -h` first.
3. **Owner:** in the organisation's package settings on GitHub, allow public container packages.
4. Stop the old watchdog, which does not know the deploy lock:

   ```bash
   systemctl --user stop painforwisdom-coach-watchdog.service
   ```

   Nothing heals the coach until step 5 has finished. If you stop here for a while, or the ship fails
   before it starts the new release, start the watchdog again with `systemctl --user start` and the
   same name, and stop it again before the next attempt.
5. Ship. The new version is published and the deploy pulls it.

   ```bash
   services/coach/scripts/ship-it.sh --dry-run
   services/coach/scripts/ship-it.sh
   ```

   If the publish run fails, see [Rerun a failed publish](#rerun-a-failed-publish).
6. Only if the deploy says that an image cannot be pulled. Production has not changed.
   1. **Owner:** set both packages, `painforwisdom-coach` and `painforwisdom-coach-mem0`, to public in
      their package settings. This cannot be undone.
   2. Check that they can be pulled without a login, then deploy. Do not run the ship again.

      ```bash
      docker logout ghcr.io
      docker pull ghcr.io/ironforce365/painforwisdom-coach:vX.Y.Z
      docker pull ghcr.io/ironforce365/painforwisdom-coach-mem0:vX.Y.Z
      services/coach/scripts/deploy-live.sh vX.Y.Z
      ```
7. Check, besides [the checks of every ship](#check-a-ship):

   ```bash
   docker compose ls    # still one project named coach
   docker volume inspect --format '{{.Name}} {{.CreatedAt}}' \
     coach_coach_data coach_coach_state coach_mem0_pg_data coach_whisper_cache \
     | diff ~/coach-v0.1.19-volumes.txt - && echo "same volumes"
   systemctl --user show -p ActiveState -p ExecStart painforwisdom-coach-watchdog.service
   ```

   The watchdog must be active and run `.coach-releases/current/watchdog/runner.py`. A Telegram
   message to the coach must get a reply.
8. **Owner:** if the host's crontab has coach lines, replace them with those in
   `services/coach/crontab.example`. Edit with `crontab -e`; loading the example file as a whole would
   replace every other line.

### Way back from the first ship

It needs no build. The order matters: a running new watchdog would recreate containers on the new
release's digests.

```bash
systemctl --user stop painforwisdom-coach-watchdog.service
docker compose -p coach --env-file ~/workspace/painforwisdom-live/services/coach/.env.coach -f ~/coach-v0.1.19-compose.yml up -d --no-build
[ ! -f ~/.coach-releases/history ] || sed -i -E 's/^v[0-9.]+$/& abandoned/' ~/.coach-releases/history
rm -f ~/.coach-releases/current
cp ~/coach-v0.1.19-watchdog.service ~/.config/systemd/user/painforwisdom-coach-watchdog.service
systemctl --user daemon-reload
systemctl --user start painforwisdom-coach-watchdog.service
```

- `sed` marks every version in `history` as abandoned, because the way back leaves all image-based
  releases. Without the mark, `--rollback` after the next ship would start the abandoned release. A
  second run changes nothing, and there is no `history` yet if the first deploy failed.
- `rm` removes the symlink only. If it stayed, the next failed deploy would put the abandoned release
  back.
- v0.1.19 answers `/health` with `{"status":"ok"}` and no version.
- It is the same when the first deploy failed before the new watchdog was installed.
- It works only while the live checkout is below this feature's merge (step 1).
- The next attempt starts again from step 2. If its version is already published, step 5 is
  `deploy-live.sh vX.Y.Z` instead of the ship. Once that deploy succeeds, the version is a normal one
  again: its new line in `history` has no mark.

The CI job `coach deploy rehearsal` runs this sequence on a throwaway stack: the function `way_back`
in `services/coach/scripts/rehearse-deploy.sh`. Change both together.

## API token

The agent refuses to start without `COACH_API_TOKEN`, and publishes port 8800 only on `127.0.0.1` and
the docker bridge address (`COACH_AGENT_BRIDGE_IP`, default `172.17.0.1`). `deploy-live.sh` checks
both before it starts anything (`scripts/check-api-token.sh`, `scripts/check-bridge-ip.sh`), so a
deploy that misses either leaves the running stack as it was.

Set up once per host. `.env.coach` is
`~/workspace/painforwisdom-live/services/coach/.env.coach`:

1. `openssl rand -hex 32` and add `COACH_API_TOKEN=<value>` to `.env.coach` (gitignored; never commit
   it).
2. Bridge address: `ip -4 addr show docker0` should list `172.17.0.1`. If docker0 has another address
   here, add `COACH_AGENT_BRIDGE_IP=<that address>` ([accepted form](#lines-of-the-env-file)) to `.env.coach`.
3. Follow-along (the API's other consumer): Console -> Connectors -> Coach -> Token = the same value,
   save. Until then its requests get `401` ("the coach refused the token").
4. Deploy.
5. Check: `curl -s -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8800/reset` answers
   `401`; `curl -fsS http://127.0.0.1:8800/health` still answers ok; a Telegram message still gets a
   reply; the follow-along connector's health check / one question works.
6. From another machine on the LAN/tailnet, `curl http://<host>:8800/health` should fail to connect
   (the port is bound to 127.0.0.1 and docker0 only).

The bridge address is still reachable by a LAN host that has a route to it (for example one that
routes 172.17.0.0/16 via this machine), so the token is the protection and the narrow bind is defence
in depth.

Rotating the token: change it in `.env.coach`, then update the follow-along connector and run

```bash
~/.coach-releases/current/scripts/coach-compose.sh up -d --no-build coach-agent telegram-bot
```

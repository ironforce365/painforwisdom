# Coach ships as versioned images

Feature order `fo-aebea926`. Backlog bl-79d21356 (version label lies) and bl-70b74d2a (image not built from the lock).

## 1. Problem, design and decisions

Today `services/coach/scripts/deploy-live.sh` checks a coach tag out in the live checkout shared with the pipeline and runs `docker compose build` there. The checkout's version lies, the build re-resolves dependencies on the production host, a rollback is a rebuild, and each release line moves the other's code.

After this feature: pushing tag `vX.Y.Z` makes GitHub Actions build two images once and publish them. The deploy pulls them, copies the release's own compose file and scripts out of the coach image into a release folder outside git, and starts them. No git, no build, no live checkout.

Flow: `ship-it.sh` cuts `release/X.Y.Z` and tag, pushes; workflow `coach-images.yml` builds, checks, publishes; `ship-it.sh` waits for that run; `deploy-live.sh vX.Y.Z` pulls, prepares, starts, checks, and only then makes the release `current`.

Decisions. Each one goes into `docs/os/decisions.md` with its why.

| # | Decision | Why; rejected |
|---|---|---|
| D1 | Registry is GitHub's container registry: `ghcr.io/ironforce365/painforwisdom-coach` and `ghcr.io/ironforce365/painforwisdom-coach-mem0`. Public: anyone can pull, no login on the host. | Same owner as the repo, the workflow's own token can push, no new account. Public packages are free, and container storage and bandwidth are "currently free" with a month's notice of change (GitHub docs, read 2026-12-24). The images hold only what the public repo and public package indexes hold; the committed `access.json` is an empty list. Rejected: private packages, which put a credential on the host to protect nothing. |
| D2 | The version comes from the tag at build time, as a build argument. `pyproject.toml` on `main` becomes the placeholder `0.0.0`. The release branch with its bump commit stays. | A placeholder cannot be mistaken for a version. Rejected: merging the bump back, which needs a PR per ship and is stale again between ships. The release branch keeps coach tags off `main`, so the pipeline console's `git describe --tags` does not start showing coach tags. |
| D3 | The release's compose file, scripts, watchdog and unit are copied out of the coach image. | They always match the image, and the host needs no git. The Dockerfile already copies them to `/app`. |
| D4 | The lock is refreshed to exactly what the v0.1.19 image contains before the image installs from it. | `uv.lock` is far behind production (`torch` 2.10.0 against 2.16.0, `mcp` 1.27.1 against 2.4.0). Installing from it as it is would silently downgrade production. |
| D5 | CUDA torch stays. | The owner declined CPU-only torch on 2026-06-16 (kn-080d54ce). Cost: a 13.1 GB image. |
| D6 | Three versions are kept on the host: the running one and the two before it. The registry keeps all. | A rollback needs no download. Worst case about 40 GB if no layer is shared. |
| D7 | On a failed health check the deploy puts the release `current` names back by itself, then exits non-zero. A failed redeploy of `current` itself has nothing to put back: it is left in place. | `current` still names the previous release, so the watchdog would pull single services back to it anyway and leave a mix. |
| D8 | The coach stays in this repository. | Moving it was ruled out of this order. The two lines no longer share anything that needs a split. |

What stays shared after this feature, and why:

- The env file stays at `<live checkout>/services/coach/.env.coach`. It is gitignored, so no checkout moves it, and moving a secret file is the owner's call. It is the only thing a deploy reads there.
- One repository and one `main`: a coach tag still contains the pipeline source of its commit, but nothing deploys it.
- The host's Docker daemon.

Out of scope: slimmer images, a separate monitor image, CPU torch, pinning apt packages and base images (each image is built once, so the published artifact does not change), signing, multi-architecture builds.

## 2. Contracts between the pieces

Each section repeats the names it uses. This is the full list; a change here is a change to every piece.

- **Images**: `ghcr.io/ironforce365/painforwisdom-coach` and `ghcr.io/ironforce365/painforwisdom-coach-mem0`, tag `vX.Y.Z`.
- **Labels on both**: `org.opencontainers.image.version` = `X.Y.Z` (no `v`), `org.opencontainers.image.revision` = full commit sha of the tag, `org.opencontainers.image.source` = the repo URL.
- **Version answer**: `GET /health` on port 8800 returns `{"status": "ok", "version": "X.Y.Z"}`; env `COACH_VERSION` in the coach image carries it.
- **Workflow**: `.github/workflows/coach-images.yml`, runs on push of a tag `v[0-9]+.[0-9]+.[0-9]+`.
- **Release folder** `COACH_RELEASES_DIR`, default `$HOME/.coach-releases`:
  - `vX.Y.Z/` with `docker-compose.yml`, `scripts/`, `watchdog/`, `systemd/` copied from `/app` in the coach image, and `images.env`
  - `current`: symlink to the running version's folder, relative (`vX.Y.Z`)
  - `history`: one tag per line, appended after each successful deploy or rollback
  - `deploy.lock`: held with `flock` for the whole deploy, and by the watchdog for each cycle
- **`images.env`**: exactly `COACH_IMAGE=<repo>@sha256:<digest>` and `COACH_MEM0_IMAGE=<repo>@sha256:<digest>`.
- **Compose call**: `docker compose -p coach --env-file <.env.coach> --env-file <release>/images.env -f <release>/docker-compose.yml ...`. `-p` is always given: the project name decides the volume names. `COACH_IMAGE` and `COACH_MEM0_IMAGE` are always removed from the environment first: an exported value beats `--env-file`.
- **Digest hand-over**: the registry is the record. The workflow publishes a tag once and never moves it, reads the digest back from the registry and prints `<repo>:vX.Y.Z@sha256:<digest>` in its job summary. The deploy resolves the tag to its digest at the first pull and records it in `images.env`; from then on it starts, heals and rolls back by that digest only, and refuses if the tag ever gives another.
- **Env file**: `COACH_ENV_FILE`, default `$HOME/workspace/painforwisdom-live/services/coach/.env.coach`.
- **Volumes**: `coach_coach_data`, `coach_coach_state`, `coach_mem0_pg_data`, `coach_whisper_cache`.

## 3. Locked dependencies

Goal: both images install exactly the locked versions, CI tests those versions, and the lock starts from what production runs.

Production's versions, read from the v0.1.19 images with `pip freeze` on 2026-12-24, are committed beside this spec: `docs/superpowers/specs/2026-12-24-coach-prod-pins.txt` (193 packages, Python 3.11) and `docs/superpowers/specs/2026-12-24-coach-mem0-prod-pins.txt` (41 packages, Python 3.12).

**Coach lock.** This recipe was run while planning, with uv, and reproduced all 193 pins exactly; the export has one extra line, `setuptools`, which `pip freeze` leaves out:

1. In `services/coach/pyproject.toml` set `version = "0.0.0"` (one-line comment: the version comes from the release tag) and `requires-python = ">=3.11.5"`, and add `[tool.uv] environments = ["sys_platform == 'linux' and platform_machine == 'x86_64' and python_full_version < '3.12'"]`. Without that limit the pins do not resolve: some support no older 3.11 patch, others differ on newer Pythons.
2. Add the pins temporarily as `[tool.uv] constraint-dependencies`, run `uv lock`, remove them, run `uv lock` again. The result does not change.
3. `requirements.txt` becomes generated: `uv export --frozen --no-hashes --extra test --no-emit-project --no-annotate -o requirements.txt`. The test extra stays, because today's image has it.

No hashes: CI installs the CPU build of the same torch version, whose files have other hashes.

**mem0 lock.** Rename today's hand-written `services/coach/mem0-server/requirements.txt` to `requirements.in` and generate `requirements.txt` with `uv pip compile --python-version 3.12 --python-platform linux` with the mem0 pins as `-c` constraints. Verified: it gives exactly the 41 pins. The `-c` file is for this first generation only; kept, it would block upgrades.

**Dockerfiles.** Both install with `pip install --no-deps -r requirements.txt`, then `pip check`. If `pip check` already fails on today's v0.1.19 set, list the known complaint instead of changing a version. In `services/coach/Dockerfile` pin the Claude Code CLI to `@anthropic-ai/claude-code@2.1.355`, the version in the v0.1.19 image. Keep the dependency layer keyed on `requirements.txt` only, and correct the comments that describe the old mirror.

**CI** (`.github/workflows/ci.yml`, job `coach`): install the generated `requirements.txt` with `--no-deps` and the CPU index, leaving out lines that start with `nvidia-`, `cuda-` or `triton`, which only the CUDA build of torch needs. `torch==2.16.0` accepts the CPU build `2.16.0+cpu`. The job must not download CUDA packages.

**Drift check.** The Python test below sees direct dependencies only; this step is what catches a changed transitive pin. A CI step with a pinned uv version runs `uv lock --check`, regenerates both files and fails on any difference. For mem0, start from a copy of the committed file as the output, so uv keeps its pins; an empty output would pick up newer releases and turn red by itself. `services/coach/tests/test_requirements_sync.py` now asserts what needs no uv: every dependency named in `pyproject.toml` (test extra included) is in `requirements.txt` with `==`, at the version `uv.lock` holds; and the pyproject version is `0.0.0`. The bump on a release branch makes `uv.lock` disagree with `pyproject.toml` about the project's own version, so nothing in an image build may run `uv lock --check` or `uv sync --locked`.

Traps:

- These are the versions production runs but CI has never tested: the old CI installed whatever was newest that day. If a coach test fails on them, fix the test or report it; do not move the version to make it pass.
- A later upgrade is `uv lock --upgrade-package <name>` plus the export. Say so in the header comment of `requirements.txt` or beside the CI step.

## 4. Versioned images and the publish workflow

Goal: pushing `vX.Y.Z` builds each image once, off the production host, checks it, and publishes it with a version that can be read back.

**Version in the image.** `services/coach/Dockerfile` and `services/coach/mem0-server/Dockerfile` take build arguments `COACH_VERSION` (default `0.0.0`) and `COACH_REVISION`, and set the labels `org.opencontainers.image.version` (`X.Y.Z`, no `v`), `org.opencontainers.image.revision` (full sha) and `org.opencontainers.image.source`. The coach image also sets env `COACH_VERSION`. Declare the arguments after the dependency layer; placed earlier they rebuild 7.5 GB at every release. `health()` in `services/coach/agent/service.py` returns `{"status": "ok", "version": <COACH_VERSION, or "dev" when unset>}`. That is the only line of coach behaviour this feature changes. `/health` needs no token and is published only on loopback and the docker bridge. `tests/test_api_auth.py` asserts the exact old body; update it. `/health/deep` does not change.

**Workflow** `.github/workflows/coach-images.yml`:

- On push of a tag `v[0-9]+.[0-9]+.[0-9]+`: build, check, publish. `pipeline-v*` tags must not match.
- On `pull_request` touching either Dockerfile, either `requirements.txt`, `.dockerignore` or the workflow: build and check, never publish.
- `contents: read` by default; `packages: write` only on the job that publishes, which never runs for a pull request. Login uses `GITHUB_TOKEN`; no secret is added.
- Refuse a tag whose commit is not on an `origin/release/*` branch. This replaces the deploy's old "G4" check, so it needs a full fetch.
- Never overwrite a published version. Put this decision and the branch check in a script, `services/coach/scripts/publish-images.sh`, tested with stubbed `docker` and `git`, because no pull request run reaches it. For each image, if the tag exists: skip it when its revision label is this commit, fail when it is another. So a run that published one image and died can be rerun.
- Check the image before publishing it. For the coach: `pip freeze` equals `requirements.txt`, ignoring `setuptools` (freeze omits it), environment markers, name spelling and the project itself; labels are right; `/app/docker-compose.yml`, `/app/scripts`, `/app/watchdog` and `/app/systemd` exist, because the deploy copies them out; no `/app/.env` or `/app/.env.coach`; the agent starts with `COACH_API_ALLOW_OPEN=1` and dummy settings and `/health` answers the version. For mem0: the same `pip freeze` comparison, labels, and `import mem0` works.
- Record the digest. After each push, and for a skipped image too, `publish-images.sh` reads the digest of `vX.Y.Z` back from the registry and writes `<repo>:vX.Y.Z@sha256:<digest>` for both images to the job summary (`$GITHUB_STEP_SUMMARY`). No digest, or one that differs from the digest the push reported, fails the job. The deploy needs no file from this job: it resolves the same tag in the registry and stores the digest in its release folder's `images.env`. The summary is what an operator compares that file with.

**Limits to design for.** GitHub documents 14 GB of storage for `ubuntu-latest`; the coach image is 13.1 GB unpacked, so remove preinstalled toolchains the job does not use, print `df -h` before and after, and do not hold two copies of the image. The registry allows 10 GB per layer and 10 minutes per upload; the largest layer is 7.57 GB unpacked. If a push hits the time limit, split the dependency layer (torch and CUDA first, the rest second), still from the one `requirements.txt`.

**Layer reuse.** With an unchanged `requirements.txt`, a new release must reuse the published dependency layer, or every release costs the host a full download and 13 GB more disk. Suggested: inline cache (`BUILDKIT_INLINE_CACHE=1`) with a moving tag `cache` on each package as the cache source, which nothing ever deploys. A missing cache must not fail the build. Another method is fine if it needs no extra credential.

What can be shown before the first real tag: the pull request run builds and checks both images on GitHub's runner. The push, the package's visibility and the layer reuse can only be seen at the first real ships; list them in the pull request for the docs piece.

## 5. Deploy by pull, and rollback

Goal: `services/coach/scripts/deploy-live.sh` runs a published version without git, without building, and without touching the live checkout's code; going back is fast.

**Compose file** (`services/coach/docker-compose.yml`):

- Every `build: .` becomes `image: ${COACH_IMAGE:?set by deploy-live.sh, see RELEASE.md}`; mem0's `build: ./mem0-server` becomes `image: ${COACH_MEM0_IMAGE:?...}`. A bare compose call then refuses instead of starting something else.
- Top-level `name: coach`. The project name used to come from the folder name; in a folder called `v0.1.20` it would become another project with new, empty volumes.
- Host ports take defaults: `${COACH_AGENT_PORT:-8800}` and `${COACH_MONITOR_PORT:-8810}`, so a throwaway project can run beside production. `test_api_auth.py` asserts the literal ports.
- Service names, volume keys, mounts and everything else stay as they are. `pgvector/pgvector:pg16` stays; never run `docker compose pull`, which could replace it.
- Local builds move to `services/coach/docker-compose.build.yml`, an override with the `build:` keys. Compose checks `:?` in each file, so a local build still sets `COACH_IMAGE=coach:dev COACH_MEM0_IMAGE=coach-mem0:dev`.

**`scripts/coach-compose.sh <args>`** is the one place that builds the compose call: `docker compose -p "${COACH_COMPOSE_PROJECT:-coach}" --env-file "$COACH_ENV_FILE" --env-file <release>/images.env -f <release>/docker-compose.yml "$@"`, for `$COACH_RELEASES_DIR/current` unless a release folder is given. It unsets `COACH_IMAGE` and `COACH_MEM0_IMAGE` first: a local build may have exported them, and the environment beats `images.env`. The deploy and operators both use it.

**`deploy-live.sh vX.Y.Z [--init]`** and **`deploy-live.sh --rollback`**. Settings: `COACH_RELEASES_DIR` (default `$HOME/.coach-releases`), `COACH_ENV_FILE` (default `${COACH_LIVE_DIR:-$HOME/workspace/painforwisdom-live}/services/coach/.env.coach`), `COACH_COMPOSE_PROJECT` (`coach`), `COACH_IMAGE_REPO` (`ghcr.io/ironforce365/painforwisdom-coach`; mem0 is the same plus `-mem0`), `COACH_HEALTH_URL`, `COACH_SKIP_WATCHDOG` (unset). Steps:

1. Check the tag's shape. Take `flock` on `$COACH_RELEASES_DIR/deploy.lock` for the whole run. The watchdog holds the same lock during a cycle, and one heal can take 300 s, so wait for it up to `COACH_DEPLOY_LOCK_TIMEOUT_S` (default 600), then refuse.
2. If the release folder exists and both digests are on the host, use them: no network. Otherwise `docker pull` both images by tag. On failure print which image is missing and that it may be unpublished or not public, and exit. If the folder exists and the tag now gives another digest, refuse: a published version never changes.
3. Check both images' version labels equal `X.Y.Z`. Resolve digests.
4. Copy `/app/docker-compose.yml`, `/app/scripts`, `/app/watchdog`, `/app/systemd` out of the coach image with `docker create` and `docker cp`; write `images.env`; build the folder under a temporary name and rename it, so a half-written release never exists.
5. Checks, all before anything is started: the env file exists; `check-api-token.sh` and `check-bridge-ip.sh` (the ones beside the running deploy script) against the release's compose file; the project's four volumes (`<project>_coach_data`, `_coach_state`, `_mem0_pg_data`, `_whisper_cache`) exist. A missing volume is refused, because compose would silently create an empty one; `--init` allows it for a new installation.
6. `up -d --no-build`.
7. Wait for `/health` as today (45 tries, 2 s apart) and require `version` to equal `X.Y.Z`: the old container also answers `ok`. Then, after 10 s, every service `up` started must be in state `running`: a dead bot or mem0 is a failed deploy too.
8. On success: move `current` with one atomic rename, append to `history`, install the watchdog with `current/scripts/install-watchdog.sh` unless `COACH_SKIP_WATCHDOG=1`, then clean up. A watchdog install failure is loud and non-zero, and does not undo the deploy.
9. On failure: print the last log lines of `coach-agent`, then exit non-zero in every case, saying what runs now. `current` and `history` do not change. What is put back:
   - `current` is another version: `up -d --no-build` that release and wait for its health.
   - `current` is the version being deployed (a redeploy): there is nothing to put back. Leave it, and print the `--rollback` command.
   - No `current`: say so and point at the way back in the first-ship section of `RELEASE.md`.

   Remove the failed version's folder only if this run created it, and never the folder `current` points to. A folder that was there before the run belongs to a kept version: it is `current` or a rollback target, and without it the watchdog and `coach-compose.sh` have no compose file. Images are left for the next clean-up.

`--rollback` deploys the newest version in `history` that is not `current`, through the same steps, and prints which one first. It works offline when the images are on the host. Run twice, it returns to where it started; to go further back, name the tag.

**Clean-up** keeps the last three distinct versions in `history` (`current` always among them), and removes every other release folder and every other image, by digest, only from the two coach repositories. It never fails the deploy. The old `docker image prune` and `docker builder prune` go. Never `down`, never a volume command. The images built by the old scheme (`coach-coach-agent`, `coach-telegram-bot`, `coach-monitor`, `coach-mem0-api`) are left alone: they are the way back from the first ship.

**Removed**: git fetch and checkout, the G4 check and `DEPLOY_FORCE_LEGACY`, `refuse_active_run` and `deploy_console` (the checkout does not move, so the console and its runs are not affected), and sourcing `pipeline/scripts/deploy-lib.sh`. In that library only the header comment changes. `pipeline/scripts/deploy-live.sh` does not change.

**Other callers**: `services/coach/crontab.example` calls compose from the main checkout and would now stop at `:?`. Use `docker exec coach-coach-agent-1 ...` for the exec lines and `$HOME/.coach-releases/current/scripts/coach-compose.sh` for the eval line.

**Tests.** `tests/test_console_service.py` (repo root) tests both deploy scripts through one `Tree` fixture. Move the coach deploy's tests to `services/coach/tests/test_deploy_live.py`, rewritten with stubbed `docker`, `curl` and `systemctl`; keep every pipeline deploy test and its active-run coverage, moving a case to the pipeline script where only the coach script covered it.

Cases the failure path must have, each checking the exit code, `current`, and which folders remain:

- A new version fails its health check: the release `current` names runs again; only the new folder is gone.
- A redeploy of the version `current` names fails: `current` still resolves, its compose file and `images.env` are there, nothing else is started, and `--rollback` then works.
- `--rollback` fails: the release `current` names runs again, and the rollback target keeps its folder.
- The first deploy fails with no `current`: non-zero exit, and the message names the way back in `RELEASE.md`.

## 6. Watchdog follows the release

Goal: the host watchdog heals the version that was deployed, whatever the live checkout holds.

Today `services/coach/watchdog/runner.py` runs from the live checkout and recreates containers with that checkout's compose file, with no `-p`. A pipeline ship moves that file, so a heal could start another configuration.

The deploy (another piece) maintains `COACH_RELEASES_DIR`, default `$HOME/.coach-releases`. `current` is a symlink to the running release's folder, which holds `docker-compose.yml`, `images.env`, `scripts/`, `watchdog/` and `systemd/`. It holds `flock` on `deploy.lock` in the same directory while it works.

- **`_compose_cmd`** gives `docker compose -p coach --env-file <COACH_ENV_FILE> --env-file <current>/images.env -f <current>/docker-compose.yml ...`. `COACH_ENV_FILE` defaults to `$HOME/workspace/painforwisdom-live/services/coach/.env.coach`. Resolve `current` at each heal, not at import. The project comes from `COACH_COMPOSE_PROJECT`, default `coach`. `COACH_COMPOSE_DIR` goes away. A recreate also passes `--no-build`. Run compose with `COACH_IMAGE` and `COACH_MEM0_IMAGE` removed from the environment: an exported value beats `images.env`.
- **Deploys and heals exclude each other.** A cycle first tries a non-blocking `flock` on `deploy.lock`. If a deploy holds it, skip the whole cycle, probes included, so failures during a deploy do not count towards a heal. Otherwise keep it until the cycle's heals finish, and release it even when the cycle raises. The deploy waits up to 10 minutes for it. A missing directory or lock file must not stop the loop.
- **No `current`**: log it, alert once, do not heal. Never fall back to the live checkout.
- **Unit** `services/coach/systemd/painforwisdom-coach-watchdog.service`: `ExecStart` runs `%h/.coach-releases/current/watchdog/runner.py`; `EnvironmentFile` stays the live `.env.coach` for the Telegram token. Never list `images.env` as an `EnvironmentFile`: the process environment beats compose's `--env-file`, so the watchdog would keep starting the digests it was launched with.
- **`scripts/install-watchdog.sh`** is run from the release folder after a healthy deploy, and by hand. It checks `current/watchdog/runner.py` and the env file, copies the unit from its own sibling `systemd/`, reloads, enables and restarts. The restart matters: a running process keeps the old release's code.

The decision rules in `watchdog/logic.py` do not change.

## 7. Ship waits for the published images

Goal: `services/coach/scripts/ship-it.sh` is still one command, and deploys only what the registry holds.

It keeps cutting `release/X.Y.Z`, committing the version bump there, tagging and pushing. The tag push starts the workflow `.github/workflows/coach-images.yml` (another piece), which publishes both images or fails.

- `gh` becomes required: check it is installed and logged in before anything is cut. `--dry-run` only warns.
- After the push and the GitHub release, find the run with `gh run list --workflow coach-images.yml --commit <commit sha> --event push --json databaseId,status,conclusion`, polling until it appears (limit 5 minutes), then poll it until it completes (limit `COACH_SHIPIT_PUBLISH_TIMEOUT_S`, default 5400). The tag is annotated, so the sha is `git rev-parse 'vX.Y.Z^{commit}'`; plain `git rev-parse vX.Y.Z` gives the tag object and no run would ever match. Do not use `gh run watch` without that run id: it could follow another run.
- On success run `deploy-live.sh vX.Y.Z` as today. On failure or timeout do not deploy: send the FAILED notification, print the run's URL and the next commands (`gh run rerun <id>`, then `deploy-live.sh vX.Y.Z`), exit non-zero. Production has not changed.
- The lock default becomes `/tmp/coach-release.lock`. Today both lines share `/tmp/coach-ship-it.lock` because both moved the live checkout. The coach no longer does, and waiting for a build under a shared lock would block a pipeline ship. `pipeline/scripts/shipit.sh` does not change.
- The previous version still comes from the latest `v*` tag. With no tag at all the fallback is `pyproject.toml`, which now holds `0.0.0`; the bump on the release branch still writes the real version there.
- Correct the header comment, and the messages that speak of building or of the live checkout.

`services/coach/tests/test_ship_it.py` stubs `gh`, the deploy and the notifier; extend it, with poll intervals settable so tests do not sleep.

## 8. Rehearsal on a throwaway stack

Goal: prove the real deploy script against a real Docker daemon, volumes included, without going near production.

`services/coach/scripts/rehearse-deploy.sh`, run by a CI job (`coach deploy rehearsal`) in `.github/workflows/ci.yml` on GitHub's runner. It uses a local registry container (`registry:2` on a loopback port), the project name `coach-rehearsal-<random>`, a temporary `COACH_RELEASES_DIR`, a generated env file with dummy values, free ports through `COACH_AGENT_PORT`, `COACH_MONITOR_PORT` and `COACH_HEALTH_URL`, `COACH_IMAGE_REPO` pointing at the local registry, a stub `systemctl` first on `PATH` that logs its calls, and a temporary `HOME`, so the watchdog unit is installed into a scratch folder and nothing on the machine is touched. `COACH_SKIP_WATCHDOG=1` except in steps 2 and 3.

The images are small stand-ins, not the 13 GB one: a coach image that serves `/health` with its version and carries the repo's real `docker-compose.yml`, `scripts/`, `watchdog/` and `systemd/` under `/app`; a mem0 image that serves `/health`. Postgres is the real `pgvector/pgvector:pg16`. The compose file starts services with commands like `uvicorn agent.service:app` and `python -m telegram_bot.bot`; the stand-in answers them with stub modules, so the compose file is not altered. The real images are checked by the publish workflow.

Scenario, one run, each step asserted:

1. **Old scheme**: start the project from a fixture copy of the v0.1.19 compose file, built from the stand-ins, and write a marker into each of the four volumes, as a row in Postgres for its volume. Put a copy of the v0.1.19 watchdog unit in the scratch unit folder, and save it and the compose file as the first ship does.
2. **First deploy** of `v0.0.1` over it. Markers intact, `/health` answers `0.0.1`, no volume created or replaced (compare names and creation times). The new watchdog unit has replaced the old one, and was enabled and restarted.
3. **Back to the old scheme** with the whole way back of the first ship, in this order: stop the watchdog; `docker compose -p <project> --env-file <env file> -f <saved v0.1.19 compose file> up -d --no-build`; remove the `current` symlink; copy the saved unit back; `systemctl --user daemon-reload`; start the watchdog. Keep the sequence in one function of the script, which `RELEASE.md` will quote. Assert the order from the `systemctl` log and that the stop came before the compose call; the containers run the old scheme's images; the installed unit is byte for byte the saved one; one cycle of the new `watchdog/runner.py` finds no `current` and recreates nothing. Then deploy `v0.0.1` again.
4. `v0.0.2`, then `--rollback` with the registry stopped: `0.0.1` answers, markers intact.
5. A version that is not in the registry is refused, and the running containers' ids do not change.
6. A version whose `/health` never answers: non-zero exit, the previous version runs again.
7. With enough versions deployed, exactly three remain, and the old scheme's images are still there.
8. While a deploy holds the lock, one watchdog cycle does nothing. Without the lock, `_compose_cmd` pointed at the rehearsal project recreates the agent on the deployed digest.
9. A failed redeploy of the running version: replace the health answer of the version `current` names (for example a stand-in that reads a flag file), deploy that version again, expect a non-zero exit, and check that `current` still resolves to a folder with its compose file and `images.env`, and that `--rollback` then works.

Safety: refuse to run if the project name is `coach` or does not start with `coach-rehearsal-`; every docker command names the project or a rehearsal image; the exit trap removes only this project's containers and volumes, this registry container and these images. Never `docker system prune` or any unfiltered prune. Never read the real `.env.coach`.

It should finish in about five minutes. If the stand-ins cannot run a step, say which in the pull request; do not drop it silently.

## 9. Documents and the first ship

Goal: someone who has read only the docs can ship, roll back and do the first ship.

- **`services/coach/RELEASE.md`**: the new flow, what the host reads and from where, the release folder, rollback, keeping three versions, rerunning a failed publish, and the first ship below. Delete the live-checkout, G4 and legacy-rollback text. Keep the API token section, with paths corrected.
- **`services/coach/README.md`**: setup with a local build (`docker-compose.build.yml`), and how to read the running version.
- **`docs/os/playbooks/release.md`**: its coach lines give the ship, `deploy-live.sh vX.Y.Z` and `deploy-live.sh --rollback` commands, and say that the host pulls images and builds nothing. The coach no longer moves the live checkout or restarts the console; the front matter `description` says it does, so correct that too. Its advice to pin a pipeline ship below merged coach changes is no longer needed after the first new coach ship; until then it is a hard rule (below).
- **`.claude/skills/coach-ship-it/SKILL.md`**: the steps (tag, wait for the publish run, pull, health, `current`), the confirmation text (no rebuild, no console restart), the rollback command, and error handling for a failed or timed-out publish, an image that cannot be pulled, and a deploy that put the previous version back. Remove the console and active-run errors, which can no longer happen.
- Both of them, and `RELEASE.md`, tell the operator to compare the digests in the publish run's summary with `~/.coach-releases/current/images.env` after a ship.
- **`OPERATIONS.md`** §8 and §9, and **`docs/os/brief.md`**: statements that both lines move the same checkout.
- **`docs/os/decisions.md`**: D1 to D8 of section 1, newest first, in the file's format, plus any choice made while building.
- **`docs/os/not-verified.md`**: what the first real ship must show: the workflow publishes both images; whether the packages start public; time and size of the first pull; the second ship reuses the dependency layer; a real rollback; the watchdog running from the release folder.

`.claude/agents/lead.md`, `.claude/agents/shipper.md` and `CLAUDE.md` also describe the shared checkout but are outside this order's fence. Do not edit them; name them in the pull request as a follow-up, with the comment in `pipeline/scripts/shipit.sh` that says both ships move the same checkout.

**First ship**, written out in `RELEASE.md` and in the final pull request, which must say "needs a coach ship". Owner steps are marked.

1. **No pipeline ship at or above this merge before the first coach ship has succeeded.** The installed watchdog still reads the live checkout's compose file; a pipeline ship would put the new file there, and every heal would fail for lack of `COACH_IMAGE`. If a pipeline ship is urgent, pin it below the merge with `--base`. After the first coach ship such a pipeline ship is safe, but it closes the way back below, because the old watchdog runs its code and compose file from the live checkout. Do it only once the new release has proved itself.
2. Save the way back, both files: `git show v0.1.19:services/coach/docker-compose.yml > ~/coach-v0.1.19-compose.yml` and `cp ~/.config/systemd/user/painforwisdom-coach-watchdog.service ~/coach-v0.1.19-watchdog.service`. The deploy replaces the installed unit, so it cannot be saved later. Do not prune images: `coach-coach-agent`, `coach-telegram-bot`, `coach-monitor` and `coach-mem0-api` are the v0.1.19 build.
3. Owner: in the organisation's package settings, allow public container packages.
4. Stop the old watchdog, which does not know the deploy lock: `systemctl --user stop painforwisdom-coach-watchdog.service`.
5. Run the ship. The new version is published; the deploy pulls it.
6. If the deploy says an image cannot be pulled, production has not changed. Owner: set both packages to public in their settings (this cannot be undone), check with `docker logout ghcr.io` and `docker pull`, then run `deploy-live.sh <tag>`. Do not rerun the ship.
7. Check: `/health` answers the version; `docker compose ls` still shows one project `coach`; the four volumes have their old creation dates; a Telegram message gets a reply; the watchdog is active and runs from `~/.coach-releases/current`.
8. Owner: if the host's crontab has coach lines, replace them with those in `crontab.example`.

Way back from the first ship, no build needed. The order matters: a running new watchdog would recreate containers on the new release's digests.

1. `systemctl --user stop painforwisdom-coach-watchdog.service`
2. `docker compose -p coach --env-file <live>/services/coach/.env.coach -f ~/coach-v0.1.19-compose.yml up -d --no-build`
3. `rm -f ~/.coach-releases/current` (the symlink only). Otherwise the next failed deploy would put the abandoned release back.
4. `cp ~/coach-v0.1.19-watchdog.service ~/.config/systemd/user/painforwisdom-coach-watchdog.service`
5. `systemctl --user daemon-reload`
6. `systemctl --user start painforwisdom-coach-watchdog.service`

It is the same when the first deploy failed before the new unit was installed. It works only while the live checkout is below this feature's merge (step 1 of the first ship). The next attempt starts again from step 2. The rehearsal runs this sequence in its step 3.

No billing step is needed while the packages are public. The owner's standing steps are the package visibility above and nothing else: there is no credential on the host.

## Agent profile

You build release and deployment tooling for the painforwisdom coach: a Telegram endurance coach with real pilot users, run by docker compose on one Linux host. A mistake here can empty its database or stop it answering, so you prefer refusing to guessing.

What you know about this codebase:

- The coach lives in `services/coach/`. Five compose services (agent, bot, monitor, eval, synthetic) share one image; `mem0-server/` is the second. Postgres is an upstream image.
- The scripts are bash with `set -euo pipefail`, written to be tested: every external path and command can be replaced through an environment variable or a stub on `PATH`. Follow `services/coach/tests/test_ship_it.py` for the style: temporary git repos, stub executables that log their arguments, assertions on those logs.
- Run coach tests from the repo root with `PYTHONPATH=services/coach python -m pytest services/coach/tests -q`, and the pipeline's with `python -m pytest tests -q -rs`. A test file that starts a server, a subprocess or an external program is marked `pytestmark = pytest.mark.integration`.
- `docs/os/decisions.md` records each choice the spec did not settle, with its why, in the same pull request.

Traps:

- The compose project name decides the volume names. Another project name means new, empty volumes and a coach with no memory. Always pass `-p`.
- The process environment beats `--env-file`.
- `access.json` is a single-file bind mount: never replace it, and never treat the copy in the image as real.
- `docker compose pull` and `up --pull always` can replace Postgres. Do not use them.
- `requirements.txt` files are generated from the lock. Never edit one by hand.

What you never do:

- Never run `ship-it.sh`, `shipit.sh` or either `deploy-live.sh` against anything but stubs or a throwaway project whose name starts with `coach-rehearsal-`.
- Never touch the live checkout, the running `coach` containers or volumes, `~/.coach-state`, or any `.env` file. Never log in to a registry.
- Never put a secret, a user's data, a host name or a private path into an image, a log, a test or a document. The repository and the images are public.
- Never commit inside `obsidian-vault/`. Never change coach behaviour, prompts or grounding.
- Never weaken a check to make a test pass. If a real build or a real Docker daemon was not available, say in the pull request exactly what was not run.

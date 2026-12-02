# Coach release process

Same model as Jarvis OS `scripts/shipit.sh`: code reaches `main` only through a
reviewed PR; shipping cuts a release from a commit already on `origin/main`,
bumps the version on its own release branch (main is never bumped), and deploys
from origin.

The pipeline has its own release line, `pipeline-vX.Y.Z` tags (`OPERATIONS.md` §9);
its tags never affect the coach version.

## Concepts

- **Tag:** `vX.Y.Z`. The next version derives from the latest `v*` tag, not from
  `services/coach/pyproject.toml` on main.
- **Release branch:** `release/X.Y.Z`, one per version, cut from the shipped
  commit. It carries a single extra commit: the pyproject version bump, which the
  tag points at. `deploy-live.sh` refuses a tag not reachable from an
  `origin/release/*` branch (the **G4 gate**).
- **LIVE_DIR:** a stable checkout the prod stack runs from, decoupled from any
  dev worktree. Default `$HOME/workspace/painforwisdom-live` (override with
  `COACH_LIVE_DIR`). Holds the gitignored `services/coach/.env.coach`.
- **Durable state survives deploys:** vault RAG index, mem0 postgres, user
  memories (docker volumes), the host allowlist (`COACH_ACCESS_HOST_PATH`,
  default `/home/gonzalo/.coach-state/access.json`) and the vault bind
  (`VAULT_HOST_PATH`). The `SessionMap` is in-memory by design — no snapshot.

## Ship a new version

Land the change on `main` via PR, then from a clean checkout of `origin/main`:

```bash
services/coach/scripts/ship-it.sh                  # patch bump (v0.1.15 -> v0.1.16)
services/coach/scripts/ship-it.sh minor            # or major, or an explicit 0.2.0
services/coach/scripts/ship-it.sh --base <40-char sha>  # ship that origin/main commit
services/coach/scripts/ship-it.sh --dry-run        # print the plan, change nothing
```

Or the `/coach-ship-it` skill. `ship-it.sh` cuts `release/X.Y.Z`, bumps and tags
it in a throwaway worktree, pushes branch + tag, publishes a GitHub release with
the commits since the previous tag (best-effort), runs `deploy-live.sh vX.Y.Z`,
and sends a Telegram COMPLETE/FAILED alert via `notify_telegram.sh` (reads
`TELEGRAM_COACH_BOT_TOKEN` + `TELEGRAM_COACH_ALERT_CHAT_ID`; silent no-op if
unset). Dirty `OPERATION.md`, `ASSUMPTIONS.md`, `.claude/settings.json` and
`.serena/project.yml` do not block; any other tracked change does.

### One-time: API auth token (first release with `agent/auth.py`)

From that release on, the agent refuses to start without `COACH_API_TOKEN`, and
publishes port 8800 only on `127.0.0.1` and the docker bridge address
(`COACH_AGENT_BRIDGE_IP`, default `172.17.0.1`). `deploy-live.sh` checks both
before it moves the live checkout or builds anything (`scripts/check-api-token.sh`,
`scripts/check-bridge-ip.sh`), so a deploy missing either fails early and leaves
the checkout and the running stack as they were. The check scripts come from the
checkout you run the deploy from; only the compose file is read from the target
tag (`git show`). So the first deploy of this release brings the checks with it,
and a rollback to an older tag passes both checks, because its compose file does
not mention the variables. Before shipping it:

1. `openssl rand -hex 32` and add `COACH_API_TOKEN=<value>` to
   `$COACH_LIVE_DIR/services/coach/.env.coach` (gitignored; never commit it).
2. Bridge address: `ip -4 addr show docker0` should list `172.17.0.1`. If docker0
   has another address here, add `COACH_AGENT_BRIDGE_IP=<that address>` (plain
   `KEY=value`) to `.env.coach`. If you miss it, the deploy refuses before
   changing anything, naming `COACH_AGENT_BRIDGE_IP`; set it and deploy the tag again.
3. Follow-along (the API's other consumer): Console -> Connectors -> Coach ->
   Token = the same value, save. The API still running now ignores the header, so
   setting it first means no gap. If the connector cannot hold a token yet, set it
   right after step 4 instead; until then its requests get `401` ("the coach
   refused the token").
4. Ship as usual (`ship-it.sh` / `/coach-ship-it`). The deploy recreates
   `coach-agent` (new port binding, token) and the bot (which sends it). It also
   moves the live checkout, which the pipeline console shares.
5. Check: `curl -s -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8800/reset`
   answers `401`; `curl -fsS http://127.0.0.1:8800/health` still answers ok; a
   Telegram message still gets a reply; the follow-along connector's health check
   / one question works.
6. From another machine on the LAN/tailnet, `curl http://<host>:8800/health`
   should now fail to connect (the port is bound to 127.0.0.1 and docker0 only).

The bridge address is still reachable by a LAN host that has a route to it (for
example one that routes 172.17.0.0/16 via this machine), so the token is the
protection and the narrow bind is defence in depth.

Rotating the token: change it in `.env.coach`, then
`docker compose -p coach --env-file .env.coach up -d coach-agent telegram-bot`
from `$COACH_LIVE_DIR/services/coach`, and update the follow-along connector.

## Deploy an existing tag

```bash
services/coach/scripts/deploy-live.sh v0.1.16
```

Fetches the tag into `COACH_LIVE_DIR`, checks the G4 gate, `docker compose build
&& up -d` (project `coach`), waits for `/health`. Use this, never `ship-it.sh`,
when a ship died after its tag was pushed.

Emergency rollback to a pre-release tag: `DEPLOY_FORCE_LEGACY=1 deploy-live.sh <tag>`.
`COACH_NOTIFY_DRY_RUN=1` makes the notifier print instead of calling Telegram.

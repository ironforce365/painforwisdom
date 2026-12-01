# Virtual coach (Stack C)

Telegram-fronted endurance coach over Gonzalo's Obsidian vault. See spec at
`docs/superpowers/specs/2026-05-24-virtual-coach-design.md` and plan at
`docs/superpowers/plans/2026-05-25-virtual-coach-stack-c.md`.

## Architecture

```
Telegram → telegram-bot (allowlist + Whisper) → HTTP → coach-agent → ClaudeSDKClient
                                                          │
                                                          ├─ MCP: vault_rag (LlamaIndex PropertyGraph)
                                                          ├─ MCP: user_memory (per-user scratchpad)
                                                          └─ MCP: mem0 (long-term facts)
                                                          │
                                                          └─ post-turn → /vault/_inbox/<user>/<ts>.md
                                                                          └─ sidecar → Notion review queue
```

## Setup

1. `cp .env.template .env.coach` and fill secrets, including `COACH_API_TOKEN` (`openssl rand -hex 32`, see API authentication below).
2. `claude setup-token` on your laptop → copy `CLAUDE_CODE_OAUTH_TOKEN` into `.env.coach`.
3. **Do NOT** set `ANTHROPIC_API_KEY` in `.env.coach` — it silently shadows OAuth.
4. Add allowed Telegram numeric user IDs to `access.json`.

### Onboarding new users

You no longer need to edit `access.json` by hand. New users:

1. Add `TELEGRAM_COACH_ALERT_CHAT_ID=<your-numeric-chat-id>` to `.env.coach`. To find it: DM `@userinfobot` on Telegram.
2. Run the bot.
3. When someone new DMs the bot, you (admin) get a Telegram message with their info and Approve/Deny buttons. Tapping Approve writes them into `access.json` atomically — the bot picks it up immediately, no restart needed.

5. `docker compose --env-file .env.coach -f docker-compose.yml build`
6. `docker compose --env-file .env.coach -f docker-compose.yml up -d`
7. First-time vault index build:
   ```bash
   docker compose exec coach-agent python -m vault_rag.rebuild_cron
   ```
8. Send a Telegram message to verify.

## API authentication

`coach-agent` (port 8800) drives the owner's Claude subscription, so every route
except `GET /health` and `GET /health/deep` (liveness only, polled by the host
watchdog and `deploy-live.sh`) requires one shared secret (`agent/auth.py`):

```
Authorization: Bearer $COACH_API_TOKEN
```

- Missing/wrong token: `401` with `WWW-Authenticate: Bearer`. Constant-time compare.
- No `COACH_API_TOKEN` in the environment: the agent **refuses to start**, so a
  lost token can never silently re-open the API. `COACH_API_ALLOW_OPEN=1` runs it
  open (logged as a warning): local development only.
- Callers: the Telegram bot, `coach-eval` and `synthetic` read `COACH_API_TOKEN`
  from `.env.coach` via compose (`telegram_bot/coach_client.py` sends it). The
  follow-along "Coach" connector (navigation project) sends the same token from
  its Console -> Connectors -> Coach -> Token field.
- Manual call: `curl -H "Authorization: Bearer $COACH_API_TOKEN" -H 'content-type: application/json' -d '{"user_id":"me","text":"hi","channel":"test"}' http://127.0.0.1:8800/turn`

Network: the port is published on `127.0.0.1` (host callers) and on the docker0
gateway `172.17.0.1` (`COACH_AGENT_BRIDGE_IP`), which is where
`host.docker.internal:host-gateway` points for containers of other compose
projects (the follow-along backend). It is no longer published on the LAN or
tailnet addresses. A `127.0.0.1`-only publish would cut the follow-along
container off (checked with throwaway containers, docker 29.3). If the host ever
has no docker0 bridge at that address, set `COACH_AGENT_BRIDGE_IP` in
`.env.coach`, or the agent container will fail to bind.

## Cron sidecars

See `crontab.example`. Install with `crontab crontab.example` on the host or wire via systemd timers.

## Quota notes

- From 2026-06-15 the Agent SDK draws a separate monthly credit bucket on the Max plan.
- `quota_monitor.py` reads `total_cost_usd` from agent JSONL and alerts Telegram at 80%.
- Authoritative billing is at https://console.anthropic.com — the SDK number is a client-side estimate.

## Single-user OAuth ToS

The OAuth subscription token is authorized for one principal (Gonzalo). Pilot users send messages
that the coach processes ON BEHALF OF Gonzalo — they are addressees, not principals.

#!/usr/bin/env bash
# check-api-token.sh — deploy preflight for the coach API auth (2026-12-01).
#
#   Usage: check-api-token.sh <env-file> <compose-file>
#
# The agent refuses to start without COACH_API_TOKEN (agent/auth.py). Catch that
# BEFORE `docker compose build/up` so a deploy of a release that needs the token
# fails fast and leaves the running stack untouched, instead of replacing it with
# an agent that crash-loops. Passes when the compose file does not know about
# COACH_API_TOKEN (older release), when the token is set (shell env or env
# file), or when COACH_API_ALLOW_OPEN=1 is set explicitly. Never prints the token.
set -euo pipefail

ENV_FILE="${1:?usage: check-api-token.sh <env-file> <compose-file>}"
COMPOSE_FILE="${2:?usage: check-api-token.sh <env-file> <compose-file>}"

grep -q 'COACH_API_TOKEN' "$COMPOSE_FILE" || exit 0

# Value of KEY in the env file (last assignment wins, quotes stripped), or "".
env_value() {
  local line
  line="$(grep -E "^[[:space:]]*(export[[:space:]]+)?$1=" "$ENV_FILE" 2>/dev/null | tail -n 1 || true)"
  line="${line#*=}"
  line="${line%%#*}"
  line="$(printf '%s' "$line" | tr -d "\"'[:space:]")"
  printf '%s' "$line"
}

token="${COACH_API_TOKEN:-$(env_value COACH_API_TOKEN)}"
[ -n "$token" ] && exit 0

open="${COACH_API_ALLOW_OPEN:-$(env_value COACH_API_ALLOW_OPEN)}"
case "$(printf '%s' "$open" | tr '[:upper:]' '[:lower:]')" in
  1|true|yes|on)
    echo "WARN: COACH_API_ALLOW_OPEN is set: the coach API will run WITHOUT authentication." >&2
    exit 0 ;;
esac

echo "FAIL: COACH_API_TOKEN is not set in $ENV_FILE." >&2
echo "      This release requires it (the agent refuses to start without it)." >&2
echo "      Add: COACH_API_TOKEN=\$(openssl rand -hex 32)   and put the same value in the" >&2
echo "      follow-along Console -> Connectors -> Coach -> Token. See services/coach/RELEASE.md." >&2
exit 1

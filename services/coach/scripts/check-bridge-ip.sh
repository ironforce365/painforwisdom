#!/usr/bin/env bash
# check-bridge-ip.sh — deploy preflight for the coach-agent bridge publish (2026-12-02).
#
#   Usage: check-bridge-ip.sh <env-file> <compose-file>
#
# docker-compose.yml publishes the agent port on ${COACH_AGENT_BRIDGE_IP:-172.17.0.1}
# (the docker0 gateway). If that address is not assigned to a local interface,
# coach-agent cannot bind, and a deploy would replace the running stack and then
# fail its health check. Catch it BEFORE anything is built or restarted.
#
# Resolves the address the way compose does: shell env, then the env file, then the
# default written in the compose file. Passes when the compose file does not know
# about COACH_AGENT_BRIDGE_IP (older release). Never guesses another address: fix
# it by setting COACH_AGENT_BRIDGE_IP in the env file.
set -euo pipefail

ENV_FILE="${1:?usage: check-bridge-ip.sh <env-file> <compose-file>}"
COMPOSE_FILE="${2:?usage: check-bridge-ip.sh <env-file> <compose-file>}"

grep -q 'COACH_AGENT_BRIDGE_IP' "$COMPOSE_FILE" 2>/dev/null || exit 0

# Value of KEY in the env file (last assignment wins, quotes stripped), or "".
# Same parsing as check-api-token.sh.
env_value() {
  local line
  line="$(grep -E "^[[:space:]]*(export[[:space:]]+)?$1=" "$ENV_FILE" 2>/dev/null | tail -n 1 || true)"
  line="${line#*=}"
  line="${line%%#*}"
  line="$(printf '%s' "$line" | tr -d "\"'[:space:]")"
  printf '%s' "$line"
}

# shellcheck disable=SC2016  # the literal ${...} from the compose file
default="$(sed -n 's/.*\${COACH_AGENT_BRIDGE_IP:-\([^}]*\)}.*/\1/p' "$COMPOSE_FILE" | head -n 1)"
addr="${COACH_AGENT_BRIDGE_IP:-$(env_value COACH_AGENT_BRIDGE_IP)}"
addr="${addr:-$default}"

if [ -z "$addr" ]; then
  echo "FAIL: cannot work out the coach-agent bridge address (COACH_AGENT_BRIDGE_IP)." >&2
  echo "      Set COACH_AGENT_BRIDGE_IP in $ENV_FILE. See services/coach/RELEASE.md." >&2
  exit 1
fi

if ! command -v ip >/dev/null 2>&1; then
  echo "FAIL: 'ip' not found; cannot check that COACH_AGENT_BRIDGE_IP=$addr is a local address." >&2
  exit 1
fi

if ip -o addr show | awk '{print $4}' | cut -d/ -f1 | grep -qxF "$addr"; then
  exit 0
fi

echo "FAIL: COACH_AGENT_BRIDGE_IP=$addr is not assigned to any local interface," >&2
echo "      so coach-agent could not publish port 8800 on it and the deploy would" >&2
echo "      fail after replacing the running stack. Nothing was built or restarted." >&2
echo "      Find the docker bridge gateway (ip -4 addr show docker0, or" >&2
echo "      docker network inspect bridge) and set COACH_AGENT_BRIDGE_IP=<that address>" >&2
echo "      in $ENV_FILE. See services/coach/RELEASE.md." >&2
exit 1

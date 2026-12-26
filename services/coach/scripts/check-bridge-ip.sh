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
# Resolves the address the way compose does: shell env (if set at all), else the
# env file, then the default written in the compose file when the value is empty.
# Fails closed on an env-file line for the variable it cannot interpret. Passes when the compose file does not know
# about COACH_AGENT_BRIDGE_IP (older release). Never guesses another address: fix
# it by setting COACH_AGENT_BRIDGE_IP in the env file. Prints the variable's name, never
# a value: a line of the env file can hold anything.
#
# deploy-live.sh runs check_env_file.py before this, which is stricter about the line.
set -euo pipefail

ENV_FILE="${1:?usage: check-bridge-ip.sh <env-file> <compose-file>}"
COMPOSE_FILE="${2:?usage: check-bridge-ip.sh <env-file> <compose-file>}"

grep -q 'COACH_AGENT_BRIDGE_IP' "$COMPOSE_FILE" 2>/dev/null || exit 0

KEY=COACH_AGENT_BRIDGE_IP

unparsable() {
  echo "FAIL: cannot interpret the $KEY line in $ENV_FILE." >&2
  echo "      Write it as $KEY=<IPv4 address> (or remove it to use the default)." >&2
  echo "      See services/coach/RELEASE.md. Nothing was built or restarted." >&2
  exit 1
}

# The env-file value of KEY, matching what `docker compose --env-file` does
# (probed on compose v5.1.0 with `docker compose config`): the last line for KEY
# wins; `export`, leading blanks and blanks or ':' around '=' are accepted; quotes
# are stripped; ` #comment` after a bare value and `#comment` after a quoted one
# are dropped; an empty value means "use the compose default". Anything else for
# KEY (variable references, `#` without a blank, trailing words, a bare key) is
# refused rather than guessed at.
env_file_value() {
  local line q ip='[0-9]{1,3}(\.[0-9]{1,3}){3}'
  line="$(grep -E "^[[:space:]]*(export[[:space:]]+)?${KEY}([^A-Za-z0-9_]|\$)" "$ENV_FILE" 2>/dev/null | tail -n 1 || true)"
  [ -n "$line" ] || return 0
  local head="^[[:space:]]*(export[[:space:]]+)?${KEY}[[:space:]]*[=:][[:space:]]*"
  q="'"
  if [[ "$line" =~ ${head}($ip)?([[:space:]]+#.*)?[[:space:]]*$ ]] && { [ -n "${BASH_REMATCH[2]}" ] || [ -z "${BASH_REMATCH[4]}" ]; }; then
    printf '%s' "${BASH_REMATCH[2]}"
  elif [[ "$line" =~ ${head}\"($ip)?\"[[:space:]]*(#.*)?$ ]] || [[ "$line" =~ ${head}${q}($ip)?${q}[[:space:]]*(#.*)?$ ]]; then
    printf '%s' "${BASH_REMATCH[2]}"
  else
    unparsable
  fi
}

# shellcheck disable=SC2016  # the literal ${...} from the compose file
default="$(sed -n 's/.*\${COACH_AGENT_BRIDGE_IP:-\([^}]*\)}.*/\1/p' "$COMPOSE_FILE" | head -n 1)"
# Precedence as compose applies it to ${VAR:-default}: a variable set in the shell
# wins over the env file even when it is empty (and empty means the default).
if [ -n "${COACH_AGENT_BRIDGE_IP+set}" ]; then
  addr="$COACH_AGENT_BRIDGE_IP"
else
  addr="$(env_file_value)"
fi
addr="${addr:-$default}"

if [ -z "$addr" ]; then
  echo "FAIL: cannot work out the coach-agent bridge address (COACH_AGENT_BRIDGE_IP)." >&2
  echo "      Set COACH_AGENT_BRIDGE_IP in $ENV_FILE. See services/coach/RELEASE.md." >&2
  exit 1
fi

if ! command -v ip >/dev/null 2>&1; then
  echo "FAIL: 'ip' not found; cannot check that COACH_AGENT_BRIDGE_IP is a local address." >&2
  exit 1
fi

if ip -o addr show | awk '{print $4}' | cut -d/ -f1 | grep -qxF "$addr"; then
  exit 0
fi

echo "FAIL: the address in COACH_AGENT_BRIDGE_IP (or its default in the compose file) is" >&2
echo "      not assigned to any local interface, so coach-agent could not publish its port" >&2
echo "      on it and the deploy would fail after replacing the running stack. Nothing was" >&2
echo "      built or restarted." >&2
echo "      Find the docker bridge gateway (ip -4 addr show docker0, or" >&2
echo "      docker network inspect bridge) and set COACH_AGENT_BRIDGE_IP=<that address>" >&2
echo "      in $ENV_FILE. See services/coach/RELEASE.md." >&2
exit 1

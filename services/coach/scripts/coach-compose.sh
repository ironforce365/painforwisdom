#!/usr/bin/env bash
# coach-compose.sh — docker compose for a deployed coach release. The only place that
# builds the call; deploy-live.sh and operators both use it.
#
#   Usage: coach-compose.sh [--release <folder>] <compose arguments>
#          coach-compose.sh ps
#          coach-compose.sh logs --tail 50 coach-agent
#
# Default release: $COACH_RELEASES_DIR/current. Settings: COACH_RELEASES_DIR,
# COACH_ENV_FILE, COACH_COMPOSE_PROJECT (defaults below).
set -euo pipefail

release="${COACH_RELEASES_DIR:-$HOME/.coach-releases}/current"
if [ "${1:-}" = "--release" ]; then
  release="${2:?usage: coach-compose.sh [--release <folder>] <compose arguments>}"
  shift 2
fi
env_file="${COACH_ENV_FILE:-${COACH_LIVE_DIR:-$HOME/workspace/painforwisdom-live}/services/coach/.env.coach}"

for f in "$release/docker-compose.yml" "$release/images.env" "$env_file"; do
  [ -f "$f" ] || { echo "FAIL: missing $f" >&2; exit 1; }
done
# Resolve `current` once, so both files come from the same release.
release="$(cd "$release" && pwd -P)"

# The environment beats --env-file: a value exported for a local build would start
# that image instead of the release's.
unset COACH_IMAGE COACH_MEM0_IMAGE

# -p always: the project name decides the volume names, and another name means new,
# empty volumes.
exec docker compose -p "${COACH_COMPOSE_PROJECT:-coach}" \
  --env-file "$env_file" --env-file "$release/images.env" \
  -f "$release/docker-compose.yml" "$@"

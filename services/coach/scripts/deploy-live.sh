#!/usr/bin/env bash
# deploy-live.sh — deploy a coach release tag to the live docker stack.
#
# Mirrors auto_heycrypto/scripts/deploy-live.sh, adapted for the coach's
# docker-compose deployment (heycrypto uses systemd + conda + streamlit).
#
#   Usage: deploy-live.sh <vX.Y.Z>
#
# Steps:
#   0. Refuse while a pipeline run is active in PFW_PROCESSED_ROOT (default
#      COACH_LIVE_DIR/processed). Override with DEPLOY_IGNORE_ACTIVE_RUN=1.
#   1. Fetch tags in COACH_LIVE_DIR.
#   2. G4 gate: the tag must be reachable from a release/* branch — this
#      blocks deploying a tag that bypassed the release line. Override with
#      DEPLOY_FORCE_LEGACY=1 for an emergency rollback to a pre-release tag.
#   2b. Preflight: check-api-token.sh refuses when the release needs
#      COACH_API_TOKEN and .env.coach lacks it; check-bridge-ip.sh refuses when
#      COACH_AGENT_BRIDGE_IP is not a local address. The check scripts are the
#      ones next to this script (the checkout the operator deploys from); only
#      the compose file is read from the target tag (git show).
#   2c. Checkout the tag (detached) in COACH_LIVE_DIR. Steps 0-2b change
#      nothing, so any refusal leaves the shared checkout and the stack as they were.
#   3. docker compose build + up -d (project "coach") from
#      COACH_LIVE_DIR/services/coach with --env-file .env.coach.
#   4. Wait for the agent /health to return 200.
#   5. Install the pipeline units from the new tag, restart the console, wait
#      for its /api/graph to return 200.
#
# Pipeline-only releases use pipeline/scripts/ instead; this script always deploys the coach.
#
# Durable state — the vault RAG index, mem0 postgres, user memories (docker
# volumes), the host allowlist (COACH_ACCESS_HOST_PATH) and the vault bind
# (VAULT_HOST_PATH) — all persist across deploys. The coach SessionMap is
# in-memory by design, so there is no session snapshot/restore step (unlike
# heycrypto's live trading sessions).
set -euo pipefail

TAG="${1:?usage: deploy-live.sh <vX.Y.Z>}"
LIVE_DIR="${COACH_LIVE_DIR:-$HOME/workspace/painforwisdom-live}"
REMOTE="${COACH_DEPLOY_REMOTE:-origin}"
PROJECT="${COACH_COMPOSE_PROJECT:-coach}"
HEALTH_URL="${COACH_HEALTH_URL:-http://127.0.0.1:8800/health}"
RELEASE_PREFIX="${COACH_RELEASE_PREFIX:-origin/release/}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=pipeline/scripts/deploy-lib.sh
. "$SCRIPT_DIR/../../../pipeline/scripts/deploy-lib.sh"

# G1: strict semver tag.
[[ "$TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "G1 FAIL: bad tag '$TAG' (want vX.Y.Z)"; exit 1; }
[ -d "$LIVE_DIR/.git" ] || { echo "FAIL: COACH_LIVE_DIR is not a git checkout: $LIVE_DIR"; exit 1; }

refuse_active_run

echo "==> fetch $REMOTE tags in $LIVE_DIR"
git -C "$LIVE_DIR" fetch --tags --prune "$REMOTE"

# G4: tag must be reachable from a release/ branch. Refs only (the fetch above),
# nothing from the working tree, so it runs before the checkout moves.
TAG_SHA="$(git -C "$LIVE_DIR" rev-parse "${TAG}^{commit}")"
if [ "${DEPLOY_FORCE_LEGACY:-0}" != "1" ]; then
  if ! git -C "$LIVE_DIR" branch -r --contains "$TAG_SHA" | grep -qE "^[[:space:]]*${RELEASE_PREFIX}"; then
    echo "G4 FAIL: $TAG ($TAG_SHA) is not reachable from a ${RELEASE_PREFIX}* branch."
    echo "         cut/forward the release branch first, or set DEPLOY_FORCE_LEGACY=1 (emergency only)."
    exit 1
  fi
fi

COMPOSE_DIR="$LIVE_DIR/services/coach"
ENV_FILE="$COMPOSE_DIR/.env.coach"

[ -f "$ENV_FILE" ] || { echo "FAIL: missing $ENV_FILE (copy it from a configured checkout; it is gitignored)"; exit 1; }
# Preflight BEFORE the checkout moves: the live checkout is shared with the
# pipeline console, so a refused deploy must leave it on the old tag next to the
# old containers. The check scripts are this script's siblings (the checkout the
# operator deploys from); only the compose file comes from the target tag, via
# `git show`. So the first deploy that needs the checks brings them along, and a
# rollback to a tag whose compose file lacks the variables passes both checks.
#   - API auth: a release that needs COACH_API_TOKEN must not replace the running
#     stack with an agent that refuses to start.
#   - Bridge address: COACH_AGENT_BRIDGE_IP must be a local address, or
#     coach-agent cannot bind its port.
PREFLIGHT_DIR="$(mktemp -d)"
trap 'rm -rf "$PREFLIGHT_DIR"' EXIT
TARGET_COMPOSE="$PREFLIGHT_DIR/docker-compose.yml"
git -C "$LIVE_DIR" show "tags/$TAG:services/coach/docker-compose.yml" > "$TARGET_COMPOSE"
"$SCRIPT_DIR/check-api-token.sh" "$ENV_FILE" "$TARGET_COMPOSE"
"$SCRIPT_DIR/check-bridge-ip.sh" "$ENV_FILE" "$TARGET_COMPOSE"

echo "==> checkout $TAG (detached)"
git -C "$LIVE_DIR" checkout --detach "tags/$TAG"

dc() {
  docker compose -p "$PROJECT" --project-directory "$COMPOSE_DIR" \
    --env-file "$ENV_FILE" -f "$COMPOSE_DIR/docker-compose.yml" "$@"
}

echo "==> build"
dc build
echo "==> up -d"
dc up -d

echo "==> wait for health ($HEALTH_URL)"
for i in $(seq 1 45); do
  if curl -fsS -m 5 "$HEALTH_URL" >/dev/null 2>&1; then
    echo "healthy after $((i * 2))s"
    break
  fi
  if [ "$i" = 45 ]; then echo "FAIL: health timeout at $HEALTH_URL"; exit 1; fi
  sleep 2
done

deploy_console "$TAG"

echo "==> deployed $TAG to project '$PROJECT' from $LIVE_DIR"
dc ps

# Reclaim disk — best-effort, and only AFTER health passed (a failed deploy exits
# above, keeping the old image as a rollback target). Each rebuild retags :latest
# and leaves the previous coach image (~11GB) dangling; without this they pile up
# silently (a prior ship died on a full disk). `until=168h` evicts only build
# cache unused for >7 days, preserving the active pip cache mount so rebuilds stay
# fast. Failures here never fail the deploy.
echo "==> reclaim disk: prune dangling images + stale build cache (best-effort)"
docker image prune -f || true
docker builder prune -f --filter until=168h || true
docker system df || true

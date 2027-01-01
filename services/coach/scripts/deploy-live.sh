#!/usr/bin/env bash
# deploy-live.sh — run a published coach version on this host, or go back to the last one.
#
#   Usage: deploy-live.sh <vX.Y.Z> [--init]
#          deploy-live.sh --rollback
#
# Pulls the two images of the version, copies that release's compose file and scripts out
# of the coach image into $COACH_RELEASES_DIR/vX.Y.Z, checks, starts, and only then moves
# the `current` symlink. No git and no build; the live checkout is read for its env file only.
#
#   1. Lock deploy.lock (the watchdog holds the same lock during a cycle).
#   2. Images: from the host when the release folder exists and both digests are here,
#      else `docker pull` by tag. A tag that now gives another digest is refused.
#   3. Both version labels must match the tag.
#   4. Build the release folder under a temporary name and rename it.
#   5. Preflight: env file (compose and systemd must read the port, the bridge address and
#      the host paths the same, check_env_file.py), API token, bridge address, bind mounts
#      (absolute, and the vault, corpus and allowlist exist), host ports (one for the agent,
#      and every published one free or held by the current container of its service,
#      check_agent_port.py), the four volumes. --init allows missing volumes (new
#      installation only), nothing else. Preflight prints names of variables, never values:
#      errors of docker compose can quote the env file.
#   6. up -d --no-build; /health must answer this version; 10 s later every service must
#      be running.
#   7. Move `current`, append to `history`, install the watchdog, clean up.
#   On failure after step 6 began, the release `current` names is started again and its
#   watchdog restarted. Every failure exits non-zero and leaves `current` and `history`
#   as they were.
#
# --rollback deploys the newest version in `history` that is neither `current` nor marked
# abandoned, through the same steps. No network when its images are still here (three
# versions are kept).
#
# `history` has one line per successful deploy: "vX.Y.Z". The way back from the first ship
# (RELEASE.md) turns it into "vX.Y.Z abandoned". The newest line of a version decides.
#
# Settings: COACH_RELEASES_DIR, COACH_ENV_FILE, COACH_COMPOSE_PROJECT, COACH_IMAGE_REPO,
# COACH_HEALTH_URL, COACH_SKIP_WATCHDOG=1, COACH_DEPLOY_LOCK_TIMEOUT_S.
# COACH_AGENT_PORT and COACH_MONITOR_PORT are read by the compose file, from the shell, else
# the env file, else the default; the health check uses the agent port compose resolves.
# Production sets them in the env file: the systemd watchdog never sees a value exported
# only in the shell, and would restart a healthy agent. A shell value is for throwaway stacks.
#
# Durable state is never touched: docker volumes, the vault bind, and the allowlist at
# COACH_ACCESS_HOST_PATH. Images of the old scheme (coach-coach-agent, ...) are never removed.
set -euo pipefail

TAG_RE='^v[0-9]+\.[0-9]+\.[0-9]+$'
REF_RE='^[^@[:space:]]+@sha256:[0-9a-f]{64}$'
KEEP_VERSIONS=3

# -P: run from `current/scripts`, this must stay the same folder after `current` moves.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
RELEASES_DIR="${COACH_RELEASES_DIR:-$HOME/.coach-releases}"
ENV_FILE="${COACH_ENV_FILE:-${COACH_LIVE_DIR:-$HOME/workspace/painforwisdom-live}/services/coach/.env.coach}"
PROJECT="${COACH_COMPOSE_PROJECT:-coach}"
IMAGE_REPO="${COACH_IMAGE_REPO:-ghcr.io/ironforce365/painforwisdom-coach}"
HEALTH_URL="${COACH_HEALTH_URL:-}"  # when empty, set by check_resolved
LOCK_TIMEOUT_S="${COACH_DEPLOY_LOCK_TIMEOUT_S:-600}"

TAG=""        # version being deployed
CURRENT=""    # version `current` names, empty if none
FOLDER=""     # its release folder
CREATED=0     # 1 once this run created FOLDER
STAGE=prepare # prepare -> started (containers may have changed) -> live (`current` moved)
TMP=""
CID=""

die() { echo "FAIL: $*" >&2; exit 1; }
usage() { echo "usage: deploy-live.sh <vX.Y.Z> [--init] | deploy-live.sh --rollback" >&2; exit 2; }

compose() {  # <release folder> <compose arguments>
  local folder="$1"; shift
  bash "$SCRIPT_DIR/coach-compose.sh" --release "$folder" "$@"
}

take_lock() {
  # Append: the file is shared with the watchdog, never truncate or replace it.
  exec 9>>"$RELEASES_DIR/deploy.lock"
  flock -n 9 && return 0
  echo "==> another deploy or a watchdog cycle holds the lock; waiting up to ${LOCK_TIMEOUT_S}s"
  flock -w "$LOCK_TIMEOUT_S" 9 || die "$RELEASES_DIR/deploy.lock is still held after ${LOCK_TIMEOUT_S}s; nothing was changed"
}

read_current() {
  local link="$RELEASES_DIR/current"
  if [ -L "$link" ]; then
    CURRENT="$(basename "$(readlink "$link")")"
    [[ "$CURRENT" =~ $TAG_RE ]] || die "$link points to '$CURRENT', which is not a version"
  elif [ -e "$link" ]; then
    die "$link is not a symlink"
  fi
}

# Versions of `history`, newest first, each once. Only the newest line of a version counts,
# and only a bare tag is eligible: "vX.Y.Z abandoned" hides the older lines too.
versions_newest_first() {
  [ -f "$RELEASES_DIR/history" ] || return 0
  tac "$RELEASES_DIR/history" | awk '$1 ~ /^v[0-9]+\.[0-9]+\.[0-9]+$/ && !seen[$1]++ && $0 == $1'
}

rollback_target() {  # <version to skip>
  versions_newest_first | awk -v skip="$1" '$0 != skip && !n++'
}

image_ref() {  # <release folder> <variable>: the recorded <repo>@sha256:<digest>
  local ref
  ref="$(sed -n "s/^$2=//p" "$1/images.env" 2>/dev/null)" || return 1
  [[ "$ref" =~ $REF_RE ]] || return 1
  printf '%s\n' "$ref"
}

on_host() { docker image inspect "$1" >/dev/null 2>&1; }

PULLED=""  # set by pull_image: <repo>@<digest the registry gave for the tag>
pull_image() {  # <repo>
  local ref="$1:$TAG" out
  echo "==> pull $ref"
  # The digest is read from the pull itself: RepoDigests can list several for one image.
  if ! out="$(docker pull "$ref" | while IFS= read -r line; do
                printf '%s\n' "$line" >&2; printf '%s\n' "$line"; done)"; then
    die "cannot pull $ref. It may be unpublished (check the publish run of $TAG) or the package may not be public. Nothing was changed."
  fi
  [[ "$out" =~ Digest:\ (sha256:[0-9a-f]{64}) ]] || die "docker pull gave no digest for $ref"
  PULLED="$1@${BASH_REMATCH[1]}"
  on_host "$PULLED" || die "pulled $ref but $PULLED is not on this host"
}

check_label() {  # <image ref>
  local label
  label="$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}' "$1")" \
    || die "cannot read the labels of $1"
  [ "$label" = "${TAG#v}" ] || die "$1 is labelled version '$label', not ${TAG#v}"
}

# Fills FOLDER with the release, from the host if possible.
prepare_release() {
  local coach mem0 part
  if [ -e "$FOLDER" ]; then
    [ -f "$FOLDER/docker-compose.yml" ] && coach="$(image_ref "$FOLDER" COACH_IMAGE)" \
      && mem0="$(image_ref "$FOLDER" COACH_MEM0_IMAGE)" \
      || die "$FOLDER is damaged (no compose file, or images.env does not name two digests)"
    if on_host "$coach" && on_host "$mem0"; then
      echo "==> $TAG is already on this host; no download"
    else
      # A published version never changes: the tag must still give the recorded digest.
      pull_image "${coach%@*}"
      [ "$PULLED" = "$coach" ] || die "$TAG now gives $PULLED, but this host deployed $coach. A published version must not change."
      pull_image "${mem0%@*}"
      [ "$PULLED" = "$mem0" ] || die "$TAG now gives $PULLED, but this host deployed $mem0. A published version must not change."
    fi
    check_label "$coach"
    check_label "$mem0"
    return 0
  fi

  pull_image "$IMAGE_REPO"; coach="$PULLED"
  pull_image "$IMAGE_REPO-mem0"; mem0="$PULLED"
  check_label "$coach"
  check_label "$mem0"

  echo "==> copy the release files out of the coach image into $FOLDER"
  TMP="$(mktemp -d "$RELEASES_DIR/.tmp.XXXXXX")"
  chmod 755 "$TMP"
  CID="$(docker create "$coach" true)"  # never started, only read
  for part in docker-compose.yml scripts watchdog systemd; do
    docker cp "$CID:/app/$part" "$TMP/$part"
  done
  docker rm "$CID" >/dev/null
  CID=""
  printf 'COACH_IMAGE=%s\nCOACH_MEM0_IMAGE=%s\n' "$coach" "$mem0" > "$TMP/images.env"
  mv -T "$TMP" "$FOLDER"
  TMP=""
  CREATED=1
}

# Reads `compose config --format json` on stdin; prints the published agent port and the host paths
# of the vault, the corpus and the allowlist, one per line. A line is empty when the config
# does not give exactly one value.
RESOLVED_PY='
import json, sys
services = json.load(sys.stdin)["services"]
def only(values):
    values = set(values)
    print(values.pop() if len(values) == 1 else "")
only(str(p.get("published", "")) for p in services["coach-agent"].get("ports") or []
     if p.get("target") == 8800)
for service, target in (("coach-agent", "/vault"), ("coach-agent", "/corpus"),
                        ("telegram-bot", "/app/access.json")):
    only(v["source"] for v in services[service].get("volumes") or []
         if v.get("type") == "bind" and v.get("target") == target)
'

check_host_path() {  # <variable> <-d|-f> <kind> <path compose will mount>
  [ -n "$4" ] || die "cannot tell which host path $1 gives; write it in $ENV_FILE as one absolute path"
  [ "$2" "$4" ] || die "$1 does not name an existing $3. Docker would create an empty directory there or mount the wrong thing. Correct it in $ENV_FILE (a value exported in the shell wins over the file)."
}

# What compose will really use, so quotes, `~` and shell precedence need no second parser.
# Sets HEALTH_URL. The config holds secrets: it only goes through pipes.
check_resolved() {
  local config out resolved port
  # The same profiles as `up` below: a service it does not start cannot be in the way.
  config="$(compose "$FOLDER" config --format json 2>/dev/null)" \
    && out="$(printf '%s' "$config" | python3 -I -c "$RESOLVED_PY" 2>/dev/null)" \
    || die "cannot read the ports and bind mounts of the release with $ENV_FILE"
  mapfile -t resolved <<<"$out"
  check_host_path VAULT_HOST_PATH -d directory "${resolved[1]:-}"
  check_host_path COACH_CORPUS_HOST_PATH -d directory "${resolved[2]:-}"
  check_host_path COACH_ACCESS_HOST_PATH -f "regular file" "${resolved[3]:-}"
  printf '%s' "$config" | python3 -I "$SCRIPT_DIR/check_agent_port.py" "$PROJECT" || exit 1

  [ -z "$HEALTH_URL" ] || return 0
  port="${resolved[0]:-}"
  [[ "$port" =~ ^[1-9][0-9]*$ ]] \
    || die "cannot tell the one host port of coach-agent; set COACH_AGENT_PORT to a single port number in $ENV_FILE"
  HEALTH_URL="http://127.0.0.1:$port/health"
}

preflight() {  # <1 to allow missing volumes>
  local key volume rendered missing=""
  [ -f "$ENV_FILE" ] || die "missing env file $ENV_FILE"
  # First: the checks below read the file as compose does, or more loosely.
  python3 -I "$SCRIPT_DIR/check_env_file.py" "$ENV_FILE" || exit 1
  bash "$SCRIPT_DIR/check-api-token.sh" "$ENV_FILE" "$FOLDER/docker-compose.yml"
  bash "$SCRIPT_DIR/check-bridge-ip.sh" "$ENV_FILE" "$FOLDER/docker-compose.yml"

  # A relative host path in the env file resolves from the release folder, where docker
  # would create an empty directory instead of mounting the vault or the real access.json.
  # Without path resolution compose prints the source as configured, and a relative one
  # always starts with a dot. `rendered` holds secrets: never print it.
  rendered="$(compose "$FOLDER" config --no-path-resolution 2>/dev/null)" \
    || die "docker compose cannot read the release with $ENV_FILE. Its message is not shown, because it can quote the file. Check that COACH_AGENT_PORT, COACH_MONITOR_PORT, COACH_AGENT_BRIDGE_IP and the *_HOST_PATH variables have usable values."
  if grep -qE "^ *source: ['\"]?\." <<<"$rendered"; then
    die "a *_HOST_PATH in $ENV_FILE is a relative path; write it as an absolute path"
  fi
  check_resolved

  for key in coach_data coach_state mem0_pg_data whisper_cache; do
    volume="${PROJECT}_$key"
    docker volume inspect "$volume" >/dev/null 2>&1 || missing="$missing $volume"
  done
  [ -n "$missing" ] || return 0
  [ "$1" = 1 ] || die "missing volumes:$missing. Compose would create them empty. Use --init only for a new installation."
  echo "==> --init: compose will create$missing"
}

wait_health() {  # <version>: the old container answers ok too, so ok is not enough
  local want="${1#v}" body i last="no answer"
  echo "==> wait for version $want at $HEALTH_URL"
  for i in $(seq 1 45); do
    if body="$(curl -fsS -m 5 "$HEALTH_URL" 2>/dev/null)"; then
      if [[ "$body" =~ \"version\"[[:space:]]*:[[:space:]]*\"([^\"]*)\" ]]; then
        last="version ${BASH_REMATCH[1]}"
        [ "${BASH_REMATCH[1]}" != "$want" ] || { echo "healthy: version $want"; return 0; }
      else
        last="an answer without a version"
      fi
    else
      last="no answer"
    fi
    [ "$i" = 45 ] || sleep 2
  done
  echo "FAIL: health timeout at $HEALTH_URL, wanted version $want, last got: $last" >&2
  return 1
}

services_running() {
  local expected states service dead=""
  expected="$(compose "$FOLDER" config --services)" || return 1
  states="$(compose "$FOLDER" ps --format '{{.Service}} {{.State}}')" || return 1
  [ -n "$expected" ] || return 1
  for service in $expected; do
    grep -qxF "$service running" <<<"$states" || dead="$dead $service"
  done
  [ -z "$dead" ] || { echo "FAIL: not running:$dead" >&2; return 1; }
}

# Installs and restarts the watchdog of the release `current` names. fd 9 is the deploy lock.
install_watchdog() {
  [ "${COACH_SKIP_WATCHDOG:-}" != 1 ] || return 0
  echo "==> install the watchdog of $(readlink "$RELEASES_DIR/current")"
  bash "$RELEASES_DIR/current/scripts/install-watchdog.sh" 9>&-
}

# After a failed start: say what runs now, and start the release `current` names again.
put_back() {
  local target
  echo "==> last log lines of coach-agent" >&2
  compose "$FOLDER" logs --no-color --tail 40 coach-agent >&2
  if [ -z "$CURRENT" ]; then
    echo "FAIL: $TAG did not start correctly, and there is no earlier release here to put back." >&2
    echo "      Its containers may still be up. The way back is in the first-ship section of services/coach/RELEASE.md." >&2
  elif [ "$CURRENT" = "$TAG" ]; then
    echo "FAIL: $TAG is the current release and it does not run correctly. It was left in place." >&2
    target="$(rollback_target "$CURRENT")"
    if [ -n "$target" ]; then
      echo "      To go back to $target: $SCRIPT_DIR/deploy-live.sh --rollback" >&2
    else
      echo "      There is no earlier release to go back to in $RELEASES_DIR/history; see services/coach/RELEASE.md." >&2
    fi
  else
    echo "==> $TAG failed; starting $CURRENT again" >&2
    if compose "$RELEASES_DIR/$CURRENT" up -d --no-build && wait_health "$CURRENT"; then
      echo "FAIL: $TAG was not deployed. $CURRENT runs again." >&2
    else
      echo "FAIL: $TAG was not deployed, and $CURRENT did not come back healthy. THE COACH MAY BE DOWN." >&2
    fi
  fi
  # The containers were started with the env file as it is now; the running watchdog still has
  # the one of its last start. After a port change it would restart a healthy agent.
  [ -z "$CURRENT" ] || install_watchdog >&2 \
    || echo "FAIL: the WATCHDOG WAS NOT RESTARTED and may probe an old port. Fix the cause and run $RELEASES_DIR/current/scripts/install-watchdog.sh" >&2
}

on_exit() {
  local rc=$?
  trap - EXIT
  trap '' INT TERM HUP  # putting the old release back must not be cut short
  set +e
  [ -z "$CID" ] || docker rm "$CID" >/dev/null 2>&1
  [ -z "$TMP" ] || rm -rf "$TMP"
  if [ "$STAGE" = started ]; then
    [ "$rc" != 0 ] || rc=1
    put_back
  fi
  if [ "$STAGE" != live ] && [ "$CREATED" = 1 ] && [ "$TAG" != "$CURRENT" ]; then
    rm -rf "$FOLDER"
  fi
  exit "$rc"
}

# Keeps the last KEEP_VERSIONS versions, `current` first. Runs after a good deploy only.
clean_up() {
  local keep keep_refs="" keep_ids="" version key ref id dir images repo tag digest
  keep="$({ echo "$TAG"; versions_newest_first; } | awk -v max="$KEEP_VERSIONS" '!seen[$0]++ && n++ < max')"
  for dir in "$RELEASES_DIR"/v*; do
    version="${dir##*/}"
    [[ "$version" =~ $TAG_RE ]] && [ -d "$dir" ] && [ ! -L "$dir" ] || continue
    grep -qxF "$version" <<<"$keep" && continue
    echo "remove release folder $version"
    rm -rf "$dir" || return 1
  done

  for version in $keep; do
    for key in COACH_IMAGE COACH_MEM0_IMAGE; do
      ref="$(image_ref "$RELEASES_DIR/$version" "$key")" \
        || { echo "cannot tell which images $version needs; no image removed" >&2; return 1; }
      keep_refs+="$ref"$'\n'
      if id="$(docker image inspect --format '{{.Id}}' "$ref" 2>/dev/null)"; then keep_ids+="$id"$'\n'; fi
    done
  done
  images="$(docker image ls --all --digests --no-trunc --format '{{.Repository}} {{.Tag}} {{.Digest}} {{.ID}}')" || return 1
  while read -r repo tag digest id; do
    [ "$repo" = "$IMAGE_REPO" ] || [ "$repo" = "$IMAGE_REPO-mem0" ] || continue
    [[ "$digest" == sha256:* ]] || continue
    grep -qxF "$repo@$digest" <<<"$keep_refs" && continue
    grep -qxF "$id" <<<"$keep_ids" && continue
    echo "remove image $repo@$digest"
    # Removing only the digest leaves a tagged image on disk, so the tag goes first.
    [ "$tag" = "<none>" ] || docker image rm "$repo:$tag" >/dev/null || return 1
    ! on_host "$repo@$digest" || docker image rm "$repo@$digest" >/dev/null || return 1
  done <<<"$images"
}

main() {
  local init=0 rollback=0 arg watchdog_ok=1
  for arg in "$@"; do
    case "$arg" in
      --init) init=1 ;;
      --rollback) rollback=1 ;;
      -*) usage ;;
      *) [ -z "$TAG" ] || usage; TAG="$arg" ;;
    esac
  done
  if [ "$rollback" = 1 ]; then
    [ -z "$TAG" ] && [ "$init" = 0 ] || usage
  else
    [ -n "$TAG" ] || usage
    [[ "$TAG" =~ $TAG_RE ]] || die "bad tag '$TAG' (want vX.Y.Z)"
  fi
  for arg in docker curl flock python3; do
    command -v "$arg" >/dev/null 2>&1 || die "'$arg' not found"
  done

  mkdir -p "$RELEASES_DIR"
  RELEASES_DIR="$(cd "$RELEASES_DIR" && pwd -P)"
  # coach-compose.sh and install-watchdog.sh must use the same places.
  export COACH_RELEASES_DIR="$RELEASES_DIR" COACH_ENV_FILE="$ENV_FILE" COACH_COMPOSE_PROJECT="$PROJECT"
  take_lock
  trap on_exit EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  trap 'exit 129' HUP
  rm -rf "$RELEASES_DIR"/.tmp.*  # left by a killed run

  read_current
  if [ "$rollback" = 1 ]; then
    [ -n "$CURRENT" ] || die "no current release to roll back from; name the version to deploy"
    TAG="$(rollback_target "$CURRENT")"
    [ -n "$TAG" ] || die "no version other than $CURRENT in $RELEASES_DIR/history that is not marked abandoned; nothing was changed"
    echo "==> roll back from $CURRENT to $TAG"
  fi
  FOLDER="$RELEASES_DIR/$TAG"

  prepare_release
  preflight "$init"

  echo "==> start $TAG in project '$PROJECT'"
  STAGE=started
  compose "$FOLDER" up -d --no-build || die "docker compose up failed"
  wait_health "$TAG" || exit 1
  sleep 10  # a service that dies at start needs a moment to do it
  services_running || exit 1

  ln -sfn "$TAG" "$RELEASES_DIR/.current.new"
  mv -T "$RELEASES_DIR/.current.new" "$RELEASES_DIR/current"
  STAGE=live
  echo "$TAG" >> "$RELEASES_DIR/history"
  echo "==> $TAG is live"

  install_watchdog || watchdog_ok=0
  echo "==> clean up, keeping the last $KEEP_VERSIONS versions"
  clean_up || echo "WARN: clean-up did not finish; the deploy is not affected" >&2
  compose "$FOLDER" ps || true

  [ "$watchdog_ok" = 1 ] || die "$TAG is live, but its WATCHDOG WAS NOT INSTALLED. Fix the cause and run $RELEASES_DIR/current/scripts/install-watchdog.sh"
  echo "==> deployed $TAG to project '$PROJECT' from $FOLDER"
}

main "$@"
exit

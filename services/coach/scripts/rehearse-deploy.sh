#!/usr/bin/env bash
# rehearse-deploy.sh — run the real deploy-live.sh, compose file, watchdog and Postgres
# through a first ship, its way back, rollbacks and failures, on a throwaway stack.
#
#   Usage: rehearse-deploy.sh        (CI job "coach deploy rehearsal")
#
# Contract: docs/superpowers/specs/2026-12-24-coach-versioned-images.md section 8. One PASS
# line per step; the first failed check ends the run. After every deploy, good or bad, the
# marker in each of the four volumes and the volumes' creation times must be unchanged.
#
# The two host ports are only in the env file, as in production: deploy and watchdog have to
# find them there.
#
# Kept away from production:
#   - The project is coach-rehearsal-<random>. COACH_COMPOSE_PROJECT may name another, but
#     one without that prefix, or one that already exists, is refused.
#   - HOME, the release folder and the env file are scratch ones; the caller's environment
#     is dropped. No real .env.coach is read, no registry login is used.
#   - `docker` and `systemctl` are the wrappers in tests/fixtures/rehearsal/bin.
#   - The exit trap removes this project's containers, volumes and network, the registry
#     container and the images built or pulled here. Base images and build cache stay.
#
# The coach and mem0 images are small stand-ins (tests/fixtures/rehearsal/image).
set -euo pipefail

PROJECT="${COACH_COMPOSE_PROJECT-coach-rehearsal-$$-$RANDOM}"
[[ "$PROJECT" =~ ^coach-rehearsal-[a-z0-9]([a-z0-9-]*[a-z0-9])?$ ]] || {
  echo "REFUSED: project name '$PROJECT' does not have the form coach-rehearsal-<name>" >&2
  exit 1
}

# On GitHub's runner the real systemd reads the env file in step 10, elsewhere the port of its
# parser in check_env_file.py: that needs root, and a rehearsal asks nobody for it.
REAL_SYSTEMD=()
[ "${GITHUB_ACTIONS:-}" != true ] || REAL_SYSTEMD=(--real-systemd)

# The environment beats --env-file: nothing the caller exported may reach the stack.
for name in $(compgen -e); do
  case "$name" in PATH | LANG | TMPDIR | DOCKER_HOST) ;; *) unset "$name" 2>/dev/null || true ;; esac
done

COACH_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
FIXTURES="$COACH_DIR/tests/fixtures/rehearsal"
UNIT=painforwisdom-coach-watchdog.service
LABEL="label=com.docker.compose.project=$PROJECT"
REGISTRY="$PROJECT-registry"
SERVICES="coach-agent telegram-bot monitor mem0-api"  # all but Postgres
STEP="setup"
DEPLOY_PID=""

fail() { echo "FAIL ($STEP): $*" >&2; exit 1; }
say() { echo "==> [${SECONDS}s] $*"; }
step() { STEP="$*"; say "step $STEP"; }
pass() { echo "PASS $STEP"; }

for name in docker curl flock ip ss python3; do
  command -v "$name" >/dev/null || fail "'$name' not found"
done
existing="$(docker ps -aq --filter "$LABEL" && docker volume ls -q --filter "$LABEL" \
            && docker ps -aq --filter "name=^$REGISTRY\$")" || fail "cannot ask the Docker daemon"
[ -z "$existing" ] || fail "$PROJECT already exists on this Docker daemon; it was left alone"

# ---- scratch host ------------------------------------------------------------------------

WORK="$(mktemp -d "${TMPDIR:-/tmp}/$PROJECT.XXXXXX")"
OUT="$WORK/last-output"
SILENT="$WORK/vault/silent"  # versions whose /health does not answer, read by the stand-in

free_port() {  # below the ephemeral range, so no outgoing connection takes it meanwhile
  python3 - <<'PY'
import random, socket
while True:
    port = random.randrange(20000, 30000)
    with socket.socket() as s:
        try:
            s.bind(("0.0.0.0", port))
        except OSError:
            continue
    print(port)
    break
PY
}
REGISTRY_PORT="$(free_port)"
COACH_AGENT_PORT="$(free_port)"
COACH_MONITOR_PORT="$(free_port)"

# For the two wrappers. DOCKER_*, because the watchdog passes nothing else on to docker.
DOCKER_REHEARSAL_DOCKER="$(command -v docker)"
export DOCKER_REHEARSAL_DOCKER DOCKER_REHEARSAL_PROJECT="$PROJECT" DOCKER_REHEARSAL_CALLS="$WORK/calls.log"
export PATH="$FIXTURES/bin:$PATH" PYTHONDONTWRITEBYTECODE=1
export HOME="$WORK/home"
LIVE="$HOME/workspace/painforwisdom-live/services/coach"
UNITS="$HOME/.config/systemd/user"
export COACH_COMPOSE_PROJECT="$PROJECT"
export COACH_RELEASES_DIR="$HOME/.coach-releases"
export COACH_ENV_FILE="$LIVE/.env.coach"
export COACH_IMAGE_REPO="127.0.0.1:$REGISTRY_PORT/$PROJECT"
AGENT_HEALTH_URL="http://127.0.0.1:$COACH_AGENT_PORT/health"  # not exported: for the checks here
export COACH_SKIP_WATCHDOG=1  # emptied by first_deploy and in step 7
# For watchdog cycles. Nothing listens on port 1, so a cycle that probes sees a dead agent.
export COACH_BOT_CONTAINER="$PROJECT-telegram-bot-1"
export COACH_AGENT_DEEP_URL="http://127.0.0.1:1/health/deep"

rehearsal_images() {  # every tag and digest of this run's own repositories
  local filters=(--filter "reference=$COACH_IMAGE_REPO" --filter "reference=$COACH_IMAGE_REPO-mem0") s
  for s in $SERVICES; do filters+=(--filter "reference=$PROJECT-$s"); done
  docker image ls --digests --no-trunc "${filters[@]}" \
    --format $'{{.Repository}}:{{.Tag}}\n{{.Repository}}@{{.Digest}}' | { grep -v '<none>' || true; } | sort -u
}

clean_up() {
  local rc=$? name left
  trap - EXIT
  trap '' INT TERM HUP
  set +e
  if [ -n "$DEPLOY_PID" ]; then kill "$DEPLOY_PID" 2>/dev/null; wait "$DEPLOY_PID"; fi
  if [ "$rc" != 0 ]; then
    echo "==> containers at the failure" >&2
    docker ps -a --filter "$LABEL" --format '{{.Names}} {{.Image}} {{.Status}}' >&2
  fi
  say "clean up"
  for name in $(docker ps -a --filter "$LABEL" --format '{{.Names}}') "$REGISTRY"; do
    docker rm -fv "$name" >/dev/null 2>&1 && echo "removed container $name"
  done
  for name in $(docker volume ls -q --filter "$LABEL"); do
    docker volume rm "$name" >/dev/null && echo "removed volume $name"
  done
  for name in $(docker network ls --filter "$LABEL" --format '{{.Name}}'); do
    docker network rm "$name" >/dev/null && echo "removed network $name"
  done
  for name in $(rehearsal_images); do  # removing a tag can take its digest with it
    docker image rm "$name" >/dev/null 2>&1 && echo "removed image $name"
  done
  left="$(docker ps -a --filter "name=$PROJECT" --format '{{.Names}}'; docker volume ls -q --filter "name=$PROJECT"
          docker network ls --filter "name=$PROJECT" --format '{{.Name}}'; rehearsal_images)"
  rm -rf "$WORK" && echo "removed the scratch folder"
  if [ -n "$left" ]; then
    printf 'FAIL: left behind:\n%s\n' "$left" >&2
    [ "$rc" != 0 ] || rc=1
  fi
  [ "$rc" != 0 ] || echo "==> rehearsal passed: eleven steps, ${SECONDS}s, nothing left behind"
  exit "$rc"
}
trap clean_up EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

# ---- what is checked ---------------------------------------------------------------------

in_service() {  # <service> <command>
  local service="$1"; shift
  docker exec "$PROJECT-$service-1" "$@"
}
# Over TCP: while a new database initialises, only its unix socket answers.
sql() { in_service mem0-postgres psql -h 127.0.0.1 -U rehearsal -d rehearsal -v ON_ERROR_STOP=1 -tAc "$1"; }

markers() {
  local data cache state pg
  data="$(in_service coach-agent cat /data/marker)" || return 1
  cache="$(in_service coach-agent cat /root/.cache/marker)" || return 1
  state="$(in_service telegram-bot cat /state/marker)" || return 1
  pg="$(sql 'SELECT value FROM rehearsal_marker')" || return 1
  printf '%s\n' "$data" "$state" "$pg" "$cache"
}
volumes() {
  local name names
  names="$(docker volume ls -q --filter "name=$PROJECT" | sort)" || return 1
  for name in $names; do
    docker volume inspect --format '{{.Name}} {{.CreatedAt}}' "$name" || return 1
  done
}
MARKERS="$(printf "$PROJECT-%s\n" data state pg cache)"
VOLUMES=""  # set in step 1
check_data() {  # <after what>
  local got
  got="$(markers)" || fail "cannot read the markers after $1"
  [ "$got" = "$MARKERS" ] || fail "markers changed after $1:"$'\n'"$got"
  got="$(volumes)" || fail "cannot list the volumes after $1"
  [ "$got" = "$VOLUMES" ] || fail "volumes changed after $1:"$'\n'"$got"$'\n'"were:"$'\n'"$VOLUMES"
  echo "    data intact after $1: 4 markers, 4 volumes with the same creation times"
}

containers() {  # name, id and start time: changes when anything is recreated or restarted
  local name names
  names="$(docker ps --filter "$LABEL" --format '{{.Names}}' | sort)" || return 1
  for name in $names; do
    docker inspect --format '{{.Name}} {{.Id}} {{.State.StartedAt}}' "$name" || return 1
  done
}
image_of() { docker inspect --format '{{.Config.Image}}' "$PROJECT-$1-1"; }
check_health() {  # <body>: a container started just now gets 15 s
  local body="" i
  for i in $(seq 1 15); do
    ! body="$(curl -fsS -m 5 "$AGENT_HEALTH_URL" 2>/dev/null)" || break
    [ "$i" = 15 ] || sleep 1
  done
  [ "$body" = "$1" ] || fail "/health answers '$body', wanted '$1'"
}

check_runs() {  # <vX.Y.Z>: it answers, `current` names it, and it runs from its own digests
  local folder="$COACH_RELEASES_DIR/$1" service key want got
  check_health "{\"status\": \"ok\", \"version\": \"${1#v}\"}"
  [ "$(readlink "$COACH_RELEASES_DIR/current")" = "$1" ] || fail "current does not name $1"
  for service in $SERVICES; do
    key=COACH_IMAGE; [ "$service" != mem0-api ] || key=COACH_MEM0_IMAGE
    want="$(sed -n "s/^$key=//p" "$folder/images.env")"
    [[ "$want" == "$COACH_IMAGE_REPO"*@sha256:* ]] || fail "$key in the images.env of $1 is '$want'"
    got="$(image_of "$service")"
    [ "$got" = "$want" ] || fail "$service runs $got, not $want"
  done
}

old_images() {
  local s
  for s in $SERVICES; do docker image inspect --format "$s {{.Id}}" "$PROJECT-$s" || return 1; done
}
OLD_IMAGES=""  # set in step 1
check_runs_old_scheme() {
  local service got
  for service in $SERVICES; do
    got="$(image_of "$service")"
    [ "$got" = "$PROJECT-$service" ] || fail "$service runs $got, not the image of the old scheme"
  done
  [ "$(old_images)" = "$OLD_IMAGES" ] || fail "the images of the old scheme changed"
  check_health '{"status": "ok"}'
}

run_deploy() {  # <ok|fails> <script> <arguments>
  local want="$1" script="$2" rc=0; shift 2
  say "deploy-live.sh $*"
  bash "$script" "$@" > "$OUT" 2>&1 || rc=$?
  sed 's/^/    | /' "$OUT"
  case "$want" in
    ok) [ "$rc" = 0 ] || fail "deploy-live.sh $* exited $rc" ;;
    *) [ "$rc" != 0 ] || fail "deploy-live.sh $* exited 0, a failure was expected" ;;
  esac
  check_data "deploy-live.sh $* (exit $rc)"
}
deploy() { run_deploy "$1" "$COACH_DIR/scripts/deploy-live.sh" "$2"; }
rollback() { run_deploy "$1" "$COACH_RELEASES_DIR/current/scripts/deploy-live.sh" --rollback; }  # <ok|fails>
output_has() { grep -qF -- "$1" "$OUT" || fail "the output does not say '$1'"; }

watchdog() {  # <release folder> <python statement>: with that release's real runner
  local rc=0
  python3 - "$1" "$2" > "$OUT" 2>&1 <<'PY' || rc=$?
import sys
sys.path.insert(0, sys.argv[1])
from watchdog import runner
state = runner.WatchdogState()
exec(sys.argv[2])
PY
  sed 's/^/    | /' "$OUT"
  [ "$rc" = 0 ] || fail "the watchdog runner exited $rc"
}
TWO_CYCLES='for _ in range(2): runner.run_once(state)'  # it heals at the second failing one

calls_after() {  # <line count>: the systemctl and compose calls logged since, in order
  tail -n "+$(($1 + 1))" "$DOCKER_REHEARSAL_CALLS" | grep -E '^(systemctl|docker compose) ' || true
}
calls_count() { wc -l < "$DOCKER_REHEARSAL_CALLS"; }

# ---- the way back of the first ship ------------------------------------------------------

# services/coach/RELEASE.md quotes this. The order matters: a running new watchdog would
# recreate containers on the new release's digests.
way_back() {
  systemctl --user stop "$UNIT"
  docker compose -p "$PROJECT" --env-file "$COACH_ENV_FILE" -f "$HOME/coach-v0.1.19-compose.yml" up -d --no-build
  [ ! -f "$HOME/.coach-releases/history" ] || sed -i -E 's/^v[0-9.]+$/& abandoned/' "$HOME/.coach-releases/history"
  rm -f "$HOME/.coach-releases/current"
  cp "$HOME/coach-v0.1.19-watchdog.service" "$HOME/.config/systemd/user/$UNIT"
  systemctl --user daemon-reload
  systemctl --user start "$UNIT"
}

# ---- setup: registry, images, env file ---------------------------------------------------

image_context() {  # <folder> <compose file>: laid out like services/coach
  mkdir -p "$1"
  cp -R "$FIXTURES/image/." "$COACH_DIR/scripts" "$COACH_DIR/watchdog" "$COACH_DIR/systemd" "$1/"
  cp "$FIXTURES/image/uvicorn" "$1/mem0-server/"
  cp "$2" "$1/docker-compose.yml"
}
publish_one() {  # <image> <X.Y.Z> <context>: push it and forget it here, so a deploy really pulls
  docker build -q --build-arg "COACH_VERSION=$2" -t "$1:v$2" "$3" >/dev/null
  docker push -q "$1:v$2"
  docker image rm "$1:v$2" >/dev/null
}
registry_answers() { curl -fsS -m 2 "http://127.0.0.1:$REGISTRY_PORT/v2/" >/dev/null 2>&1; }
wait_registry() {
  local i
  for i in $(seq 1 30); do
    ! registry_answers || return 0
    sleep 1
  done
  fail "the registry does not answer after ${i}s"
}

mkdir -p "$LIVE" "$UNITS" "$WORK/vault" "$WORK/corpus"
echo '{}' > "$WORK/access.json"
# No chat id: the watchdog must not call Telegram from here.
cat > "$COACH_ENV_FILE" <<ENV
MEM0_PG_USER=rehearsal
MEM0_PG_PASSWORD=dummy
MEM0_PG_DB=rehearsal
OPENAI_API_KEY=dummy
ANTHROPIC_API_KEY=dummy
CLAUDE_CODE_OAUTH_TOKEN=dummy
TELEGRAM_COACH_BOT_TOKEN=dummy
TELEGRAM_COACH_ALERT_CHAT_ID=
COACH_API_TOKEN=dummy
COACH_AGENT_PORT=$COACH_AGENT_PORT
COACH_MONITOR_PORT=$COACH_MONITOR_PORT
VAULT_HOST_PATH=$WORK/vault
COACH_CORPUS_HOST_PATH=$WORK/corpus
COACH_ACCESS_HOST_PATH=$WORK/access.json
ENV

say "project $PROJECT: local registry, stand-in images v0.0.1 to v0.0.6"
docker run -d --name "$REGISTRY" -p "127.0.0.1:$REGISTRY_PORT:5000" registry:2 >/dev/null
wait_registry
image_context "$WORK/image" "$COACH_DIR/docker-compose.yml"
for n in 1 2 3 4 5 6; do
  publish_one "$COACH_IMAGE_REPO" "0.0.$n" "$WORK/image"
  publish_one "$COACH_IMAGE_REPO-mem0" "0.0.$n" "$WORK/image/mem0-server"
done
[ -z "$(rehearsal_images)" ] || fail "published images are still on this host"

# ---- the eleven steps --------------------------------------------------------------------

step "1/11 old scheme: the v0.1.19 compose file runs, a marker in each volume, way back saved"
image_context "$LIVE" "$FIXTURES/v0.1.19/docker-compose.yml"
# v0.1.19 has its two host ports written in; they alone change, to free ports.
sed -i "s/:8800:8800\"/:$COACH_AGENT_PORT:8800\"/; s/:8810:8810\"/:$COACH_MONITOR_PORT:8810\"/" \
  "$LIVE/docker-compose.yml"
cp "$FIXTURES/v0.1.19/$UNIT" "$UNITS/$UNIT"
old_compose=(docker compose -p "$PROJECT" --env-file "$COACH_ENV_FILE" -f "$LIVE/docker-compose.yml")
"${old_compose[@]}" build --quiet
"${old_compose[@]}" up -d --no-build --quiet-pull
# Both files saved as the first ship does.
cp "$LIVE/docker-compose.yml" "$HOME/coach-v0.1.19-compose.yml"
cp "$UNITS/$UNIT" "$HOME/coach-v0.1.19-watchdog.service"

in_service coach-agent sh -c "echo $PROJECT-data > /data/marker; echo $PROJECT-cache > /root/.cache/marker"
in_service telegram-bot sh -c "echo $PROJECT-state > /state/marker"
for i in $(seq 1 30); do
  ! sql "CREATE TABLE rehearsal_marker AS SELECT '$PROJECT-pg'::text AS value" >/dev/null 2>&1 || break
  [ "$i" != 30 ] || fail "Postgres did not accept the marker"
  sleep 1
done
VOLUMES="$(volumes)"
[ "$(cut -d' ' -f1 <<<"$VOLUMES")" = \
  "$(printf "${PROJECT}_%s\n" coach_data coach_state mem0_pg_data whisper_cache)" ] \
  || fail "unexpected volumes:"$'\n'"$VOLUMES"
sed 's/^/    /' <<<"$VOLUMES"
check_data "the start of the old scheme"
OLD_IMAGES="$(old_images)"
check_runs_old_scheme
pass

check_watchdog_restarted() {  # <call count before>: by install-watchdog.sh, once
  [ "$(calls_after "$1" | grep '^systemctl')" = "$(printf 'systemctl --user %s\n' \
      daemon-reload "enable $UNIT" "restart $UNIT" "is-active --quiet $UNIT")" ] \
    || fail "unexpected systemctl calls:"$'\n'"$(calls_after "$1")"
}
first_deploy() {  # <vX.Y.Z>: over the old scheme, with the watchdog
  local before
  before="$(calls_count)"
  COACH_SKIP_WATCHDOG='' deploy ok "$1"
  check_runs "$1"
  cmp "$COACH_DIR/systemd/$UNIT" "$UNITS/$UNIT" || fail "the new unit is not installed"
  check_watchdog_restarted "$before"
}

step "2/11 first deploy over the old scheme: data intact, new watchdog unit enabled and restarted"
first_deploy v0.0.1
pass

step "3/11 way back to the old scheme in order, the watchdog then recreates nothing, --rollback never goes to the abandoned v0.0.1"
before="$(calls_count)"
way_back
want="systemctl --user stop $UNIT
docker compose -p $PROJECT --env-file $COACH_ENV_FILE -f $HOME/coach-v0.1.19-compose.yml up -d --no-build
systemctl --user daemon-reload
systemctl --user start $UNIT"
[ "$(calls_after "$before")" = "$want" ] || fail "wrong order:"$'\n'"$(calls_after "$before")"
[ ! -L "$COACH_RELEASES_DIR/current" ] || fail "current is still there"
[ "$(cat "$COACH_RELEASES_DIR/history")" = "v0.0.1 abandoned" ] || fail "v0.0.1 is not marked abandoned"
cmp "$FIXTURES/v0.1.19/$UNIT" "$UNITS/$UNIT" || fail "the installed unit is not the saved one"
check_runs_old_scheme
check_data "the way back"
before="$(containers)"
watchdog "$COACH_RELEASES_DIR/v0.0.1" "$TWO_CYCLES"
output_has "no usable coach release"
[ "$(containers)" = "$before" ] || fail "the watchdog changed the containers"
first_deploy v0.0.6
[ ! -e "$COACH_RELEASES_DIR/v0.0.1" ] || fail "the abandoned version still counts among the kept ones"
before="$(containers)"
history="$(cat "$COACH_RELEASES_DIR/history")"
[ "$history" = $'v0.0.1 abandoned\nv0.0.6' ] || fail "unexpected history:"$'\n'"$history"
rollback fails
output_has "no version other than v0.0.6"
[ "$(containers)" = "$before" ] || fail "the refused rollback changed the containers"
[ "$(cat "$COACH_RELEASES_DIR/history")" = "$history" ] || fail "the refused rollback changed history"
check_runs v0.0.6
# The same version again clears the mark: step 4 rolls back to it.
deploy ok v0.0.1
check_runs v0.0.1
pass

step "4/11 v0.0.2, then --rollback to v0.0.1 with the registry stopped"
deploy ok v0.0.2
check_runs v0.0.2
docker stop "$REGISTRY" >/dev/null
! registry_answers || fail "the registry still answers"
rollback ok
check_runs v0.0.1
docker start "$REGISTRY" >/dev/null
wait_registry
pass

step "5/11 a version that is not in the registry is refused, no container changes"
before="$(containers)"
deploy fails v0.0.9
output_has "cannot pull $COACH_IMAGE_REPO:v0.0.9"
[ "$(containers)" = "$before" ] || fail "containers changed"
check_runs v0.0.1
pass

step "6/11 a host path with a comment after it, which only compose strips, is refused, no container changes"
cp "$COACH_ENV_FILE" "$WORK/env.good"
sed -i 's|^COACH_ACCESS_HOST_PATH=.*|& # allowlist|' "$COACH_ENV_FILE"
before="$(containers)"
deploy fails v0.0.2
output_has "line $(grep -n '^COACH_ACCESS_HOST_PATH=.* # allowlist$' "$COACH_ENV_FILE" | cut -d: -f1) of $COACH_ENV_FILE"
output_has "for COACH_ACCESS_HOST_PATH."
! grep -qF "$WORK/access.json" "$OUT" || fail "the refusal shows the value"
[ "$(containers)" = "$before" ] || fail "containers changed"
cp "$WORK/env.good" "$COACH_ENV_FILE"
check_runs v0.0.1
pass

step "7/11 a version whose /health never answers fails, v0.0.1 runs again with its watchdog restarted"
history="$(cat "$COACH_RELEASES_DIR/history")"
echo 0.0.3 > "$SILENT"
before="$(calls_count)"
COACH_SKIP_WATCHDOG='' deploy fails v0.0.3
check_watchdog_restarted "$before"
output_has "wanted version 0.0.3, last got: no answer"
output_has "v0.0.1 runs again"
check_runs v0.0.1
[ "$(cat "$COACH_RELEASES_DIR/history")" = "$history" ] || fail "history changed"
[ ! -e "$COACH_RELEASES_DIR/v0.0.3" ] || fail "the folder of the failed version is still there"
pass

step "8/11 exactly three versions remain, the images of the old scheme are still there"
deploy ok v0.0.4
deploy ok v0.0.5
check_runs v0.0.5
# Newest first in `history`: v0.0.5, v0.0.4, v0.0.1 (the rollback of step 4).
got="$(cd "$COACH_RELEASES_DIR" && printf '%s\n' v*)"
[ "$got" = $'v0.0.1\nv0.0.4\nv0.0.5' ] || fail "release folders kept:"$'\n'"$got"
want="$(sed -n 's/^COACH_.*IMAGE=//p' "$COACH_RELEASES_DIR"/v*/images.env | sort)"
got="$(rehearsal_images | grep -F "$COACH_IMAGE_REPO" | grep -F '@sha256:' || true)"
[ "$got" = "$want" ] || fail "images kept:"$'\n'"$got"$'\n'"wanted:"$'\n'"$want"
sed 's/^/    kept /' <<<"$got"
[ "$(old_images)" = "$OLD_IMAGES" ] || fail "the images of the old scheme changed"
pass

step "9/11 the watchdog skips its cycle during a deploy; without one it heals on the deployed digest"
before="$(containers)"
# A redeploy of the running version changes no container, so any change is the watchdog's.
bash "$COACH_DIR/scripts/deploy-live.sh" v0.0.5 > "$WORK/background" 2>&1 &
DEPLOY_PID=$!
for i in $(seq 1 60); do
  ! grep -q '^healthy: ' "$WORK/background" || break
  [ "$i" != 60 ] || fail "the background deploy did not get healthy"
  sleep 0.5
done
watchdog "$COACH_RELEASES_DIR/current" "$TWO_CYCLES"
[ "$(grep -c 'a deploy is running: cycle skipped' "$OUT")" = 2 ] || fail "the cycles were not skipped"
rc=0
wait "$DEPLOY_PID" || rc=$?
DEPLOY_PID=""
sed 's/^/    | /' "$WORK/background"
[ "$rc" = 0 ] || fail "the background deploy exited $rc"
[ "$(containers)" = "$before" ] || fail "containers changed while the deploy held the lock"
check_data "deploy-live.sh v0.0.5 in the background"

# The same two cycles without the lock do heal, so the check above was able to fail.
watchdog "$COACH_RELEASES_DIR/current" "$TWO_CYCLES"
output_has "healing: docker compose -p $PROJECT "
[ "$(containers)" != "$before" ] || fail "the watchdog did not restart the agent"

before="$(docker inspect --format '{{.Id}}' "$PROJECT-coach-agent-1")"
watchdog "$COACH_RELEASES_DIR/current" 'runner.execute(runner.Action("recreate", ["coach-agent"]))'
[ "$(docker inspect --format '{{.Id}}' "$PROJECT-coach-agent-1")" != "$before" ] || fail "the agent was not recreated"
check_runs v0.0.5
check_data "the heals"
pass

step "10/11 a heal resolves every variable as the deploy does, also lines that systemd reads otherwise"
env_forms() { python3 "$COACH_DIR/tests/fixtures/env_forms.py" "$@" "${REAL_SYSTEMD[@]}"; }
mkdir "$WORK/forms"
env_forms compare "$COACH_DIR" "$WORK/forms" > "$OUT" 2>&1 || { cat "$OUT" >&2; fail "deploy and heal differ"; }
sed 's/^/    /' "$OUT"

# The same for real containers, with the lines that broke the bot after a heal.
bot_env() { docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$PROJECT-telegram-bot-1" | sort; }
cp "$COACH_ENV_FILE" "$WORK/env.good"
sed -i 's/^COACH_API_TOKEN=.*/COACH_API_TOKEN=rotated # by hand/' "$COACH_ENV_FILE"
cat >> "$COACH_ENV_FILE" <<'ENV'
COACH_QUOTA_LIMIT=7 # cap
COACH_OUTREACH_TICK_MIN: 31
export COACH_QUOTA_TZ=Europe/Madrid
ENV
deploy ok v0.0.5
check_runs v0.0.5
deployed="$(bot_env)"
for want in COACH_API_TOKEN=rotated COACH_QUOTA_LIMIT=7 COACH_OUTREACH_TICK_MIN=31 COACH_QUOTA_TZ=Europe/Madrid; do
  grep -qxF "$want" <<<"$deployed" || fail "the deployed bot does not have $want"
done
before="$(docker inspect --format '{{.Id}}' "$PROJECT-telegram-bot-1")"
env_forms unit-env "$COACH_ENV_FILE" > "$WORK/unit-env"
grep -qzxF 'COACH_API_TOKEN=rotated # by hand' "$WORK/unit-env" || fail "systemd reads the token line like compose"
(
  while IFS= read -r -d '' pair; do export "${pair?}"; done < "$WORK/unit-env"
  watchdog "$COACH_RELEASES_DIR/current" 'runner.execute(runner.Action("recreate", ["telegram-bot"]))'
)
[ "$(docker inspect --format '{{.Id}}' "$PROJECT-telegram-bot-1")" != "$before" ] || fail "the bot was not recreated"
[ "$(bot_env)" = "$deployed" ] || fail "the healed bot has another environment than the deployed one"
[ "$(in_service coach-agent printenv COACH_API_TOKEN)" = rotated ] || fail "agent and bot have different tokens"
check_data "the heal of the bot"
cp "$WORK/env.good" "$COACH_ENV_FILE"
pass

step "11/11 a failed redeploy of the running version leaves its release in place, --rollback then works"
echo 0.0.5 > "$SILENT"
deploy fails v0.0.5
output_has "deploy-live.sh --rollback"
[ "$(readlink "$COACH_RELEASES_DIR/current")" = v0.0.5 ] || fail "current moved"
for name in docker-compose.yml images.env; do
  [ -f "$COACH_RELEASES_DIR/current/$name" ] || fail "current has no $name"
done
rollback ok
check_runs v0.0.4
pass

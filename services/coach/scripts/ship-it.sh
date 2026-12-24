#!/usr/bin/env bash
# ship-it.sh — cut a coach release from ALREADY-merged main, wait until its images are
# published, then deploy them to the live docker stack. Ports Jarvis OS scripts/shipit.sh
# (agentic_os); see RELEASE.md.
#
#   1. gh is installed and logged in; clean tree; the shipped commit is on origin/main
#      (HEAD itself without --base) and contains the publish workflow of step 5.
#      Version = next after the latest vX.Y.Z tag — main's pyproject is never bumped.
#   2. Cut release/X.Y.Z from that commit.
#   3. Bump services/coach/pyproject.toml + commit + annotated tag vX.Y.Z ON the release
#      branch, in a throwaway worktree so the shared checkout never moves.
#   4. Push branch + tag to origin, then publish a GitHub release whose notes list what
#      main gained since the previous tag (best-effort).
#   5. Wait for the coach-images.yml run the tag push started: GitHub Actions builds and
#      publishes the images, nothing is built here. Failed or timed out: no deploy.
#   6. deploy-live.sh vX.Y.Z: pulls the published images, starts them, checks health.
#   7. Notify Telegram (best-effort).
#
# Usage:
#   ship-it.sh                  # patch bump from the latest v* tag
#   ship-it.sh X.Y.Z            # explicit version
#   ship-it.sh patch|minor|major
#   ship-it.sh --base <sha>     # ship THAT origin/main commit (full 40-char sha), not HEAD
#   ship-it.sh --dry-run [...]  # print what would happen, change nothing
#
# Env overrides (whole seconds for the _S ones):
#   COACH_SHIPIT_PUBLISH_TIMEOUT_S     5400  limit for the publish run to complete
#   COACH_SHIPIT_RUN_APPEAR_TIMEOUT_S  300   limit for the publish run to appear
#   COACH_SHIPIT_POLL_INTERVAL_S       15    pause between two polls
#   COACH_SHIPIT_DEPLOY_OVERRIDE       <scriptdir>/deploy-live.sh
#   COACH_SHIPIT_NOTIFY_OVERRIDE       <scriptdir>/notify_telegram.sh
#   COACH_SHIPIT_LOCK_PATH             /tmp/coach-release.lock
set -euo pipefail

DRY_RUN=0
BASE_SHA=""
BUMP_OR_VERSION=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --base)    shift; BASE_SHA="${1:-}" ;;
    *) BUMP_OR_VERSION="$1" ;;
  esac
  shift
done

say() { printf '\033[1;36m▶ %s\033[0m\n' "$*"; }
run() { if [ "$DRY_RUN" = 1 ]; then printf '  [dry-run] %s\n' "$*"; else eval "$*"; fi; }
die() { printf '\033[1;31m✗ %s\033[0m\n' "$*" >&2; exit 1; }

# An abbreviation names one commit today and can name another later.
if [ -n "$BASE_SHA" ] && { [ "${#BASE_SHA}" != 40 ] || [ -n "${BASE_SHA//[0-9a-f]/}" ]; }; then
  die "--base takes a full 40-character sha, not '$BASE_SHA'"
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(git -C "$SCRIPT_DIR" rev-parse --show-toplevel)"
cd "$REPO"
DEPLOY_SCRIPT="${COACH_SHIPIT_DEPLOY_OVERRIDE:-$SCRIPT_DIR/deploy-live.sh}"
TELEGRAM_SCRIPT="${COACH_SHIPIT_NOTIFY_OVERRIDE:-$SCRIPT_DIR/notify_telegram.sh}"
# Not the pipeline's lock: waiting for a build must not block a pipeline ship.
LOCK_PATH="${COACH_SHIPIT_LOCK_PATH:-/tmp/coach-release.lock}"
PYPROJECT="services/coach/pyproject.toml"
PUBLISH_WORKFLOW="coach-images.yml"
PUBLISH_TIMEOUT_S="${COACH_SHIPIT_PUBLISH_TIMEOUT_S:-5400}"
RUN_APPEAR_TIMEOUT_S="${COACH_SHIPIT_RUN_APPEAR_TIMEOUT_S:-300}"
POLL_INTERVAL_S="${COACH_SHIPIT_POLL_INTERVAL_S:-15}"
# A limit that is not a number would never be reached, after the tag is already pushed.
for n in "$PUBLISH_TIMEOUT_S" "$RUN_APPEAR_TIMEOUT_S" "$POLL_INTERVAL_S"; do
  [[ "$n" =~ ^[0-9]+$ ]] || die "COACH_SHIPIT_*_S settings take whole seconds, not '$n'"
done

notify() { if [ "$DRY_RUN" = 1 ]; then printf '  [dry-run] notify: %s\n' "$1"; else
           [ -x "$TELEGRAM_SCRIPT" ] && "$TELEGRAM_SCRIPT" "$1" || true; fi; }

# --- lock: one ship at a time ---------------------------------------------------
exec 9>"$LOCK_PATH"
flock -n 9 || die "another ship-it holds $LOCK_PATH"

# --- 1. preconditions -----------------------------------------------------------
# Without gh the publish run cannot be followed, so refuse before anything is cut.
GH_PROBLEM=""
if ! command -v gh >/dev/null 2>&1; then
  GH_PROBLEM="gh is not installed"
elif ! timeout 60 gh auth status --active --hostname github.com >/dev/null 2>&1; then
  GH_PROBLEM="gh is not logged in to github.com, or cannot reach it (gh auth status, gh auth login)"
fi
if [ -n "$GH_PROBLEM" ]; then
  [ "$DRY_RUN" = 1 ] || die "$GH_PROBLEM — it is needed to wait for the published images"
  say "WARNING: $GH_PROBLEM — a real ship would stop here"
fi

# Files Jarvis/Serena rewrite in managed checkouts: not authored edits, never a release
# input (release is cut from a sha and deployed from published images), so they do not block.
OS_MANAGED_PATHS=(OPERATION.md ASSUMPTIONS.md .claude/settings.json .serena/project.yml)
BLOCKING=()
while IFS= read -r p; do
  [ -n "$p" ] || continue
  listed=0
  for m in "${OS_MANAGED_PATHS[@]}"; do [ "$p" = "$m" ] && listed=1; done
  if [ "$listed" = 1 ]; then say "ignoring OS-managed dirty file: $p"; else BLOCKING+=("$p"); fi
done < <({ git -c core.quotePath=false diff --ignore-submodules=dirty --name-only
           git -c core.quotePath=false diff --ignore-submodules=dirty --cached --name-only; } | sort -u)
[ "${#BLOCKING[@]}" -eq 0 ] || die "tracked changes present — releases are cut from a clean, already-merged main:
$(printf '     %s\n' "${BLOCKING[@]}")"
[ -x "$DEPLOY_SCRIPT" ] || die "deploy script not found/executable: $DEPLOY_SCRIPT"

ORIGIN_URL="$(git remote get-url origin 2>/dev/null)" \
  || die "no 'origin' remote — git is the source of truth for releases"
say "syncing with origin ($ORIGIN_URL)"
git fetch origin --tags --prune --quiet || die "cannot fetch origin — releases require the remote"
git rev-parse -q --verify refs/remotes/origin/main >/dev/null || die "origin/main not found"
if [ -n "$BASE_SHA" ]; then
  git cat-file -e "$BASE_SHA^{commit}" 2>/dev/null \
    || die "--base $BASE_SHA is not a commit in this checkout — fetch origin and pass a sha from origin/main"
  git merge-base --is-ancestor "$BASE_SHA" origin/main \
    || die "--base $BASE_SHA is not an ancestor of origin/main — releases are cut from already-merged main"
elif [ "$(git rev-parse HEAD)" != "$(git rev-parse origin/main)" ]; then
  die "HEAD is not origin/main — land the code on main via a merged PR and pull first
     (local $(git rev-parse --short HEAD) vs origin/main $(git rev-parse --short origin/main))"
fi
SHIP_SHA="$(git rev-parse "${BASE_SHA:-HEAD}")"
# GitHub reads the workflow from the tagged commit: without it no run starts, and the
# version number is spent.
git cat-file -e "$SHIP_SHA:.github/workflows/$PUBLISH_WORKFLOW" 2>/dev/null \
  || die "commit $SHIP_SHA has no .github/workflows/$PUBLISH_WORKFLOW, so its tag would publish no images — pass a later commit of origin/main with --base"

latest_tagged() {  # highest X.Y.Z among vX.Y.Z tags, empty if none
  git tag -l 'v*' | sed -E 's/^v//' | { grep -E '^[0-9]+\.[0-9]+\.[0-9]+$' || true; } | sort -V | tail -1
}
bump() {  # bump <X.Y.Z> <major|minor|patch>
  local IFS=.; read -r ma mi pa <<<"$1"
  case "$2" in
    major) echo "$((ma+1)).0.0" ;;
    minor) echo "$ma.$((mi+1)).0" ;;
    patch) echo "$ma.$mi.$((pa+1))" ;;
  esac
}
PREV="$(latest_tagged)"
[ -n "$PREV" ] || PREV="$(sed -n 's/^version = "\([^"]*\)".*/\1/p' "$PYPROJECT" | head -n1)"
case "$BUMP_OR_VERSION" in
  "")                VERSION="$(bump "$PREV" patch)" ;;
  major|minor|patch) VERSION="$(bump "$PREV" "$BUMP_OR_VERSION")" ;;
  *) [[ "$BUMP_OR_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] \
       || die "invalid version/bump: '$BUMP_OR_VERSION' (want X.Y.Z or major|minor|patch)"
     VERSION="$BUMP_OR_VERSION" ;;
esac
TAG="v$VERSION"
REL_BRANCH="release/$VERSION"
git rev-parse -q --verify "refs/tags/$TAG" >/dev/null && die "tag $TAG already exists"
git ls-remote --exit-code --tags origin "refs/tags/$TAG" >/dev/null 2>&1 && die "tag $TAG already exists on origin"
git rev-parse -q --verify "refs/heads/$REL_BRANCH" >/dev/null && die "branch $REL_BRANCH already exists"

say "Releasing coach $VERSION  (previous: v$PREV, base: ${SHIP_SHA:0:9})"
say "  branch: $REL_BRANCH   tag: $TAG"

# --- 2. cut the release branch --------------------------------------------------
run "git branch '$REL_BRANCH' '$SHIP_SHA'"

# --- 3. bump + commit + tag on the release branch (main untouched) -------------
if [ "$DRY_RUN" = 1 ]; then WT="<tmp-worktree>"; else WT="$(mktemp -d)"; fi
cleanup() { [ "$DRY_RUN" != 1 ] && [ -d "${WT:-}" ] && git worktree remove --force "$WT" 2>/dev/null || true; }
trap cleanup EXIT
run "git worktree add --quiet '$WT' '$REL_BRANCH'"
# awk, not GNU-only `sed -i '0,/re/…'`: replace the first version line only
run "awk -v v='$VERSION' '!done && /^version *= *\"[^\"]+\"/ { sub(/\"[^\"]+\"/, \"\\\"\" v \"\\\"\"); done = 1 } { print }' '$WT/$PYPROJECT' > '$WT/$PYPROJECT.bumped' && mv '$WT/$PYPROJECT.bumped' '$WT/$PYPROJECT'"
run "git -C '$WT' add '$PYPROJECT'"
run "git -C '$WT' commit -q -m 'Release coach $TAG'"
run "git -C '$WT' tag -a '$TAG' -m 'Coach $TAG'"
run "git worktree remove --force '$WT'"

# --- 4. push, then publish the GitHub release ------------------------------------
# The tag push starts the workflow that builds and publishes the images. The branch goes
# first: the workflow refuses a tag whose commit is on no origin/release/* branch.
run "git push -q origin 'refs/heads/$REL_BRANCH:refs/heads/$REL_BRANCH'"
run "git push -q origin 'refs/tags/$TAG'"

# Tags sit on release-branch bump commits, not main, so prev-tag..ship-sha is exactly
# what main gained since the last release.
release_notes() {
  local range="$SHIP_SHA"
  git rev-parse -q --verify "refs/tags/v$PREV" >/dev/null 2>&1 && range="v$PREV..$SHIP_SHA"
  printf "## What's changed\n\n"
  git log --first-parent --format='- %s (%h)' "$range"
}
NOTES_FILE="$(mktemp)"
release_notes > "$NOTES_FILE"
sed 's/^/    /' "$NOTES_FILE"
if [ "$DRY_RUN" = 1 ]; then
  printf "  [dry-run] gh release create '%s' --title 'Coach %s' --notes-file <notes> --verify-tag\n" "$TAG" "$TAG"
elif timeout 60 gh release create "$TAG" --title "Coach $TAG" --notes-file "$NOTES_FILE" --verify-tag; then
  say "release page published for $TAG"
else
  say "gh release create failed (non-fatal); later: gh release create $TAG --generate-notes"
fi
rm -f "$NOTES_FILE"

# --- 5. wait for the published images --------------------------------------------
RUN_ID=""
RUN_URL=""
publish_failed() {  # publish_failed <why>: report, skip the deploy, exit non-zero
  local steps
  if [ -n "$RUN_ID" ]; then
    steps="run:  ${RUN_URL:-gh run view $RUN_ID}
     if it failed:            gh run rerun $RUN_ID
     once it has succeeded:   services/coach/scripts/deploy-live.sh $TAG"
  else
    steps="look for the run:        gh run list --workflow $PUBLISH_WORKFLOW
     once it has succeeded:   services/coach/scripts/deploy-live.sh $TAG"
  fi
  notify "<b>ship-it $TAG FAILED</b>: $1. Not deployed, production has not changed. ${RUN_URL:+$RUN_URL }Once the images are published run deploy-live.sh $TAG, never ship-it."
  die "$1 — not deployed, production has not changed
     $steps
     never rerun ship-it for $TAG: the tag is already on origin"
}

wait_for_images() {
  local commit began view status conclusion url shown=""
  # The tag is annotated: without ^{commit} this is the tag object, which no run matches.
  commit="$(git rev-parse "refs/tags/$TAG^{commit}")"
  say "waiting for $PUBLISH_WORKFLOW to publish the images of $TAG (commit ${commit:0:9})"
  say "  if this is interrupted: once that run has succeeded, services/coach/scripts/deploy-live.sh $TAG"

  # A gh call that fails here is one missed poll, not a failed publish: the limit decides.
  began=$SECONDS
  while :; do
    RUN_ID="$(timeout 60 gh run list --workflow "$PUBLISH_WORKFLOW" --commit "$commit" --event push \
                --json databaseId,status,conclusion --jq '.[0].databaseId // empty')" || RUN_ID=""
    [ -z "$RUN_ID" ] || break
    [ $((SECONDS - began)) -lt "$RUN_APPEAR_TIMEOUT_S" ] \
      || publish_failed "no $PUBLISH_WORKFLOW run appeared for $TAG within ${RUN_APPEAR_TIMEOUT_S}s"
    sleep "$POLL_INTERVAL_S"
  done

  began=$SECONDS
  while :; do
    if view="$(timeout 60 gh run view "$RUN_ID" --json status,conclusion,url \
                 --jq '"\(.status) \(.url) \(.conclusion // "")"')"; then
      read -r status url conclusion <<<"$view"
      RUN_URL="$url"
      [ "$status" = "$shown" ] || say "  $status  $RUN_URL"
      shown="$status"
      if [ "$status" = completed ]; then
        [ "$conclusion" = success ] || publish_failed "publishing the images of $TAG ended in '$conclusion'"
        say "images of $TAG published"
        return 0
      fi
    fi
    [ $((SECONDS - began)) -lt "$PUBLISH_TIMEOUT_S" ] \
      || publish_failed "the images of $TAG were not published within ${PUBLISH_TIMEOUT_S}s"
    sleep "$POLL_INTERVAL_S"
  done
}
if [ "$DRY_RUN" = 1 ]; then
  printf '  [dry-run] wait for the %s run of %s (limit %ss)\n' "$PUBLISH_WORKFLOW" "$TAG" "$PUBLISH_TIMEOUT_S"
else
  wait_for_images
fi

# --- 6. deploy (pull the published images, start, health) -----------------------
say "deploying $TAG via $DEPLOY_SCRIPT"
if ! run "'$DEPLOY_SCRIPT' '$TAG'"; then
  notify "<b>ship-it $TAG FAILED</b>%0Adeploy-live.sh exited non-zero. Tag and images are published; rerun deploy-live.sh $TAG, never ship-it."
  die "deploy-live.sh failed — rerun '$DEPLOY_SCRIPT $TAG' (tag and images are already published)"
fi

# --- 7. notify ------------------------------------------------------------------
notify "<b>ship-it $TAG COMPLETE</b>%0ADeployed from $REL_BRANCH (base ${SHIP_SHA:0:9})%0ATime: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
say "shipped $TAG"

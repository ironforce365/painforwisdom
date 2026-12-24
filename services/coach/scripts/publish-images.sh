#!/usr/bin/env bash
# publish-images.sh — push the two checked images of a coach release, each version once.
# Run by .github/workflows/coach-images.yml after it built <repo>:vX.Y.Z and <repo>-mem0:vX.Y.Z
# locally and logged in to the registry.
#
#   Usage: publish-images.sh [--check] <vX.Y.Z>
#
#   1. The tag must be the checked-out commit and lie on an origin/release/* branch.
#   2. Per image: tag not in the registry -> push; there with this commit as its revision
#      label -> skip (a run that died half way can be rerun); anything else -> refuse.
#      Both images are looked at before the first push.
#   3. Read the digest back from the registry and write <repo>:vX.Y.Z@sha256:<digest> to the
#      job summary. No digest, or another one than the push reported, fails.
#
# --check stops after step 2 and pushes nothing: the workflow refuses a bad tag before the build.
#
# Env: COACH_IMAGE_REPO (default ghcr.io/ironforce365/painforwisdom-coach),
#      GITHUB_STEP_SUMMARY (set by GitHub Actions).
set -euo pipefail

IMAGE_REPO="${COACH_IMAGE_REPO:-ghcr.io/ironforce365/painforwisdom-coach}"
SUMMARY="${GITHUB_STEP_SUMMARY:-/dev/null}"
DIGEST_RE='sha256:[0-9a-f]{64}'

die() { echo "FAIL: $*" >&2; exit 1; }

registry() {  # <ref> <format>: ask the registry, never the local images
  docker buildx imagetools inspect --format "$2" "$1" 2>&1
}

image_state() {  # <ref>: prints absent or published; refuses everything else
  local ref="$1" out
  if out="$(registry "$ref" '{{index .Image.Config.Labels "org.opencontainers.image.revision"}}')"; then
    [ "$out" = "$COMMIT" ] || die "$ref is already published from revision '$out', not $COMMIT. A published version is never overwritten: ship a new one."
    echo published
  elif [[ "$out" == *"$ref: not found" ]]; then
    echo absent
  else
    # A network or permission error says nothing about the tag; pushing now could overwrite it.
    die "cannot tell whether $ref is published: $out"
  fi
}

publish() {  # <repo> <state>
  local ref="$1:$TAG" out pushed="" digest
  if [ "$2" = published ]; then
    echo "==> $ref is already published from this commit; skipped"
  else
    echo "==> push $ref"
    out="$(docker push "$ref" | tee /dev/stderr)" || die "cannot push $ref"
    [[ "$out" =~ digest:\ ($DIGEST_RE) ]] || die "docker push reported no digest for $ref"
    pushed="${BASH_REMATCH[1]}"
  fi

  digest="$(registry "$ref" '{{.Manifest.Digest}}')" || die "cannot read the digest of $ref back: $digest"
  [[ "$digest" =~ ^$DIGEST_RE$ ]] || die "the registry gives no digest for $ref: '$digest'"
  [ -z "$pushed" ] || [ "$digest" = "$pushed" ] || die "the registry gives $digest for $ref, but the push reported $pushed"
  echo "$ref@$digest"
  # shellcheck disable=SC2016  # the backticks are markdown
  printf -- '- `%s@%s`\n' "$ref" "$digest" >> "$SUMMARY"

  # The next build takes unchanged layers from the moving tag `cache`. Nothing deploys it.
  if [ -n "$pushed" ]; then
    docker tag "$ref" "$1:cache" && docker push --quiet "$1:cache" \
      || echo "::warning::cannot move $1:cache; the next release may not reuse the dependency layer"
  fi
}

CHECK_ONLY=0
[ "${1:-}" != --check ] || { CHECK_ONLY=1; shift; }
TAG="${1:-}"
[ $# = 1 ] && [[ "$TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] \
  || { echo "usage: publish-images.sh [--check] <vX.Y.Z>" >&2; exit 2; }

COMMIT="$(git rev-parse --verify --quiet "refs/tags/$TAG^{commit}")" || die "no tag $TAG in this checkout"
[ "$(git rev-parse HEAD)" = "$COMMIT" ] || die "the checkout is not at $TAG ($COMMIT)"
RELEASE_BRANCHES="$(git for-each-ref --contains "$COMMIT" --format='%(refname:short)' refs/remotes/origin/release/)"
[ -n "$RELEASE_BRANCHES" ] || die "$TAG ($COMMIT) is on no origin/release/* branch. Coach releases are cut by ship-it.sh."

COACH_STATE="$(image_state "$IMAGE_REPO:$TAG")"
MEM0_STATE="$(image_state "$IMAGE_REPO-mem0:$TAG")"
echo "$TAG: coach $COACH_STATE, mem0 $MEM0_STATE"
[ "$CHECK_ONLY" = 0 ] || exit 0

publish "$IMAGE_REPO" "$COACH_STATE"
publish "$IMAGE_REPO-mem0" "$MEM0_STATE"

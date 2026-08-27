#!/usr/bin/env bash
# =============================================================================
# hf2dir image build script.
#
# Builds the shared web/worker image with version + git metadata baked in as
# OCI labels, optionally tags it and pushes it to a registry.
#
# Usage:
#   ./build.sh                          # build hf2dir:<git-desc> and hf2dir:latest
#   ./build.sh -t v1.2.0                # build with an explicit version tag
#   ./build.sh -r registry.example.com/you   # also tag for a registry
#   ./build.sh -r registry.example.com/you -p # ...and push
#   ./build.sh --no-cache               # force a clean rebuild
#
# Env overrides:
#   IMAGE_NAME (default: hf2dir)
#   PLATFORM   (e.g. linux/amd64 ; enables buildx when set)
# =============================================================================
set -euo pipefail

# --- locate project root (dir of this script) --------------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# --- defaults ----------------------------------------------------------------
IMAGE_NAME="${IMAGE_NAME:-hf2dir}"
REGISTRY=""
VERSION=""
PUSH=0
NO_CACHE=""
PLATFORM="${PLATFORM:-}"

# --- arg parsing -------------------------------------------------------------
usage() { sed -n '2,25p' "$0"; exit "${1:-0}"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    -t|--tag)      VERSION="$2"; shift 2;;
    -r|--registry) REGISTRY="${2%/}"; shift 2;;
    -p|--push)     PUSH=1; shift;;
    --no-cache)    NO_CACHE="--no-cache"; shift;;
    -h|--help)     usage 0;;
    *) echo "unknown arg: $1" >&2; usage 1;;
  esac
done

# --- derive metadata ---------------------------------------------------------
GIT_COMMIT="$(git rev-parse --short HEAD 2>/dev/null || echo unknown)"
if [[ -z "$VERSION" ]]; then
  # e.g. v1.0.0-3-gabc123, or fall back to the short commit / 'dev'
  VERSION="$(git describe --tags --always --dirty 2>/dev/null || echo "$GIT_COMMIT")"
  [[ "$VERSION" == "unknown" ]] && VERSION="dev"
fi
BUILD_DATE="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

LOCAL_TAG="${IMAGE_NAME}:${VERSION}"
LATEST_TAG="${IMAGE_NAME}:latest"

echo "=============================================="
echo " image      : ${IMAGE_NAME}"
echo " version    : ${VERSION}"
echo " git commit : ${GIT_COMMIT}"
echo " build date : ${BUILD_DATE}"
[[ -n "$REGISTRY" ]] && echo " registry   : ${REGISTRY}"
[[ -n "$PLATFORM" ]] && echo " platform   : ${PLATFORM}"
echo " push       : $([[ $PUSH -eq 1 ]] && echo yes || echo no)"
echo "=============================================="

BUILD_ARGS=(
  --build-arg "APP_VERSION=${VERSION}"
  --build-arg "GIT_COMMIT=${GIT_COMMIT}"
  --build-arg "BUILD_DATE=${BUILD_DATE}"
)

TAGS=(-t "$LOCAL_TAG" -t "$LATEST_TAG")
if [[ -n "$REGISTRY" ]]; then
  TAGS+=(-t "${REGISTRY}/${LOCAL_TAG}" -t "${REGISTRY}/${LATEST_TAG}")
fi

# --- build -------------------------------------------------------------------
if [[ -n "$PLATFORM" ]]; then
  # multi-arch / cross build path via buildx (requires the buildx plugin)
  PUSH_FLAG="--load"
  [[ $PUSH -eq 1 ]] && PUSH_FLAG="--push"
  docker buildx build --platform "$PLATFORM" $NO_CACHE \
    "${BUILD_ARGS[@]}" "${TAGS[@]}" $PUSH_FLAG .
else
  # Plain build; works with the legacy builder or BuildKit.
  docker build $NO_CACHE "${BUILD_ARGS[@]}" "${TAGS[@]}" .
  if [[ $PUSH -eq 1 ]]; then
    [[ -z "$REGISTRY" ]] && { echo "ERROR: --push requires --registry" >&2; exit 1; }
    echo "--> pushing ${REGISTRY}/${LOCAL_TAG} and :latest"
    docker push "${REGISTRY}/${LOCAL_TAG}"
    docker push "${REGISTRY}/${LATEST_TAG}"
  fi
fi

echo "--> done. built tags:"
printf '    %s\n' "$LOCAL_TAG" "$LATEST_TAG"
[[ -n "$REGISTRY" ]] && printf '    %s\n' "${REGISTRY}/${LOCAL_TAG}" "${REGISTRY}/${LATEST_TAG}"

echo
echo "run locally with:"
echo "    docker compose up -d --build"
echo "inspect metadata with:"
echo "    docker inspect ${LOCAL_TAG} --format '{{json .Config.Labels}}'"

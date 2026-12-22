#!/usr/bin/env bash
# Check out the last released tag of each SDK, with the tests that tag contains and the
# hand-written tests as they were when it was released.
#
# Usage: checkout_released_sdks.sh <release list> <dir> [language ...]
#
# <release list> is the file find_released_sdks.sh writes. Each SDK lands in
# <dir>/pipeshub-sdk-<language>, the layout run_sdk_tests.sh expects.
# Needs gh, logged in or with GH_TOKEN set.
set -euo pipefail

RELEASES=$(realpath "$1")
DEST=$(realpath -m "$2")
shift 2
LANGS=("$@")
[ ${#LANGS[@]} -gt 0 ] || LANGS=(typescript python go)

mkdir -p "$DEST"

# A bare repository for the commits the hand-written tests come from.
HISTORY=$(mktemp -d)
trap 'rm -rf "$HISTORY"' EXIT
git init --quiet --bare "$HISTORY"

gh_api() {
  local attempt
  for attempt in 1 2 3; do
    if gh api "$@"; then
      return 0
    fi
    echo "gh api $* failed (attempt $attempt)" >&2
    sleep $((attempt * 5))
  done
  return 1
}

# The last commit on main when the release was published. Its hand-written tests are the
# ones the release was tested with, so they expect what the release's users rely on.
tests_commit() {
  local lang=$1 tag=$2 published
  published=$(gh_api "repos/pipeshub-ai/pipeshub-sdk-$lang/releases/tags/$tag" --jq .published_at)
  gh_api "repos/pipeshub-ai/pipeshub-ai/commits?sha=main&until=$published&per_page=1" --jq '.[0].sha'
}
for lang in "${LANGS[@]}"; do
  tag=$(awk -F': *' -v lang="$lang" '$1 == lang { print $2 }' "$RELEASES")
  if [ -z "$tag" ]; then
    echo "no release listed for $lang in $RELEASES" >&2
    exit 1
  fi
  rm -rf "$DEST/pipeshub-sdk-$lang"
  git -c advice.detachedHead=false clone --quiet --depth 1 --branch "$tag" \
    "https://github.com/pipeshub-ai/pipeshub-sdk-$lang.git" "$DEST/pipeshub-sdk-$lang"

  # Speakeasy writes a placeholder as the client id, and the v2.0.1 tag still has it, so its
  # test can never sign in. Same patch generate_sdks.sh applies; a tag without it is unchanged.
  if [ "$lang" = typescript ] && [ -d "$DEST/pipeshub-sdk-$lang/src/__tests__" ]; then
    find "$DEST/pipeshub-sdk-$lang/src/__tests__" -name '*.ts' -exec sed -i \
      's#clientID: "<YOUR_CLIENT_ID_HERE>",#clientID: process.env["PIPESHUB_CLIENT_ID"] ?? "value",#g' {} +
  fi

  # A tag holds only Speakeasy's generated tests, which cover little (v2.0.1: a version check and
  # one list call). The hand-written tests of its release day test chat, streams, records and
  # error statuses as that release saw them, so a later server change that breaks the release's
  # users fails here, as a FLAG. A newer release moves them on with no file to update.
  commit=$(tests_commit "$lang" "$tag")
  if [[ ! "$commit" =~ ^[0-9a-f]{40}$ ]]; then
    echo "no commit on main before the $tag release of pipeshub-sdk-$lang" >&2
    exit 1
  fi
  git -C "$HISTORY" fetch --quiet --depth 1 https://github.com/pipeshub-ai/pipeshub-ai.git "$commit"
  rm -rf "$HISTORY/tree"
  mkdir "$HISTORY/tree"
  git -C "$HISTORY" archive "$commit" integration-tests/sdk_tests/handwritten | tar -x -C "$HISTORY/tree"
  # Each commit's own install.sh, so the tests land where they did then.
  "$HISTORY/tree/integration-tests/sdk_tests/handwritten/install.sh" "$lang" "$DEST/pipeshub-sdk-$lang"
  echo "pipeshub-sdk-$lang $tag: hand-written tests from pipeshub-ai $commit"
done

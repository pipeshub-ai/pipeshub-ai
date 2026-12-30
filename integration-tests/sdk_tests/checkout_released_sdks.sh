#!/usr/bin/env bash
# Check out the last released tag of each SDK, with the tests that tag contains and the
# hand-written tests as they were when it was released.
#
# Usage: checkout_released_sdks.sh <release list> <dir> [language ...]
#
# <release list> is the file find_released_sdks.sh writes. Each SDK lands in
# <dir>/pipeshub-sdk-<language>, the layout run_sdk_tests.sh expects. A language that cannot
# be prepared is left out (no directory) and the others go on; the exit code is non-zero if
# any was left out. With SDK_REPORTS_DIR set, the reason goes to
# $SDK_REPORTS_DIR/previous-<language>.checkout-error, which report.py shows.
# Calls no GitHub API: the commits come from the release list, and the clones are public.
# Runs no code from those commits: only their test files are copied, by today's install.sh.
set -euo pipefail

INSTALL="$(cd "$(dirname "$0")" && pwd)/handwritten/install.sh"

RELEASES=$(realpath "$1")
DEST=$(realpath -m "$2")
shift 2
LANGS=("$@")
[ ${#LANGS[@]} -gt 0 ] || LANGS=(typescript python go)

mkdir -p "$DEST"

# A bare repository for the commits the hand-written tests come from.
HISTORY=$(mktemp -d)
trap 'rm -rf "$HISTORY"' EXIT
git init --quiet --bare "$HISTORY/repo"

listed() {
  awk -F': *' -v key="$1" '$1 == key { print $2 }' "$RELEASES"
}

# "|| return 1" on every command: errexit is off inside a function called from an || list.
# Built in a .partial folder and moved into place only when complete: a folder named
# pipeshub-sdk-<language> is always a released SDK with its release-day tests.
prepare() {
  local lang=$1 tag commit sdk="$DEST/.pipeshub-sdk-$1.partial"
  tag=$(listed "$lang")
  commit=$(listed "$lang-tests")
  [ -n "$tag" ] || { echo "no release listed for $lang in $RELEASES"; return 1; }
  [[ "$commit" =~ ^[0-9a-f]{40}$ ]] || { echo "no release-day test commit listed for $lang in $RELEASES"; return 1; }

  rm -rf "$sdk"
  git -c advice.detachedHead=false clone --quiet --depth 1 --branch "$tag" \
    "https://github.com/pipeshub-ai/pipeshub-sdk-$lang.git" "$sdk" || return 1

  # Speakeasy writes a placeholder as the client id, and the v2.0.1 tag still has it, so its
  # test can never sign in. Same patch generate_sdks.sh applies; a tag without it is unchanged.
  if [ "$lang" = typescript ] && [ -d "$sdk/src/__tests__" ]; then
    find "$sdk/src/__tests__" -name '*.ts' -exec sed -i \
      's#clientID: "<YOUR_CLIENT_ID_HERE>",#clientID: process.env["PIPESHUB_CLIENT_ID"] ?? "value",#g' {} + || return 1
  fi

  # A tag holds only Speakeasy's generated tests, which cover little (v2.0.1: a version check and
  # one list call). The hand-written tests of its release day test chat, streams, records and
  # error statuses as that release saw them, so a later server change that breaks the release's
  # users fails here, as a FLAG. A newer release moves them on with no file to update.
  git -C "$HISTORY/repo" fetch --quiet --depth 1 https://github.com/pipeshub-ai/pipeshub-ai.git "$commit" || return 1
  rm -rf "$HISTORY/tree" && mkdir "$HISTORY/tree" || return 1
  git -C "$HISTORY/repo" archive "$commit" integration-tests/sdk_tests/handwritten \
    | tar -x -C "$HISTORY/tree" || return 1
  "$INSTALL" "$lang" "$sdk" "$HISTORY/tree/integration-tests/sdk_tests/handwritten/$lang" || return 1
  mv "$sdk" "$DEST/pipeshub-sdk-$lang" || return 1
  echo "pipeshub-sdk-$lang $tag: hand-written tests from pipeshub-ai $commit"
}

failed=()
for lang in "${LANGS[@]}"; do
  [ -z "${SDK_REPORTS_DIR:-}" ] || rm -f "$SDK_REPORTS_DIR/previous-$lang.checkout-error"
  rm -rf "$DEST/pipeshub-sdk-$lang" "$DEST/.pipeshub-sdk-$lang.partial"
  if ! reason=$(prepare "$lang" 2>&1); then
    rm -rf "$DEST/pipeshub-sdk-$lang" "$DEST/.pipeshub-sdk-$lang.partial"
    failed+=("$lang")
    echo "$reason" >&2
    if [ -n "${SDK_REPORTS_DIR:-}" ]; then
      mkdir -p "$SDK_REPORTS_DIR"
      printf '%s\n' "$reason" > "$SDK_REPORTS_DIR/previous-$lang.checkout-error"
    fi
  else
    echo "$reason"
  fi
done

if [ ${#failed[@]} -gt 0 ]; then
  echo "could not prepare the released SDK for: ${failed[*]}" >&2
  exit 1
fi

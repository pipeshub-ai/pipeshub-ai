#!/usr/bin/env bash
# Write the latest GitHub release of each SDK as the release list that
# checkout_released_sdks.sh and report.py read.
#
# Usage: find_released_sdks.sh <release list> [language ...]
#
# <release list> gets one flat "language: tag" line per SDK. The tag is the one
# GitHub marks Latest in pipeshub-ai/pipeshub-sdk-<language> (no draft and no
# pre-release), so the previous run follows each release without a file to update.
# Needs gh, logged in or with GH_TOKEN set.
set -euo pipefail

OUT=$1
shift
LANGS=("$@")
[ ${#LANGS[@]} -gt 0 ] || LANGS=(typescript python go)

# A failed lookup must leave no list behind: an earlier run's file would let the
# checkout and the report go on with its older tags.
rm -f "$OUT"

latest_tag() {
  local repo=$1 attempt
  for attempt in 1 2 3; do
    if gh api "repos/$repo/releases/latest" --jq .tag_name; then
      return 0
    fi
    echo "could not read the latest release of $repo (attempt $attempt)" >&2
    sleep $((attempt * 5))
  done
  return 1
}

lines=()
for lang in "${LANGS[@]}"; do
  repo="pipeshub-ai/pipeshub-sdk-$lang"
  tag=$(latest_tag "$repo")
  # The tag becomes a git clone --branch argument and a report label.
  if [[ ! "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo "the latest release of $repo has the tag '$tag', which is not vMAJOR.MINOR.PATCH" >&2
    exit 1
  fi
  lines+=("$lang: $tag")
done

mkdir -p "$(dirname "$OUT")"
printf '%s\n' "${lines[@]}" > "$OUT"
cat "$OUT"

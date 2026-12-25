#!/usr/bin/env bash
# Write the latest GitHub release of each SDK, and the commit its release-day tests come
# from, as the release list that checkout_released_sdks.sh and report.py read.
#
# Usage: find_released_sdks.sh <release list> [language ...]
#
# <release list> gets two flat lines per SDK:
#   <language>: <tag>          the tag GitHub marks Latest in pipeshub-ai/pipeshub-sdk-<language>
#                              (no draft and no pre-release)
#   <language>-tests: <sha>    the last commit on pipeshub-ai main when that release was
#                              published; its hand-written tests are the ones the release
#                              was tested with, so they expect what its users rely on
# The previous run follows each release without a file to update. A language whose lookup
# fails is left out of the list, so checkout_released_sdks.sh reports it alone and the others
# still run; the exit code is then non-zero. With no language found, no list is written.
# Needs gh, logged in or with GH_TOKEN set. This is the only step of the previous run that
# calls the GitHub API, so the token never reaches the released SDKs or their tests.
set -euo pipefail

OUT=$1
shift
LANGS=("$@")
[ ${#LANGS[@]} -gt 0 ] || LANGS=(typescript python go)

# A failed lookup must leave no list behind: an earlier run's file would let the
# checkout and the report go on with its older tags.
rm -f "$OUT"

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

# Prints "<tag> <commit>" for one language. errexit does not reach inside a command
# substitution, so each lookup checks its own status.
lookup() {
  local repo="pipeshub-ai/pipeshub-sdk-$1" release tag published commit
  release=$(gh_api "repos/$repo/releases/latest" --jq '.tag_name + " " + .published_at') || {
    echo "could not read the latest release of $repo" >&2
    return 1
  }
  read -r tag published <<< "$release"
  # The tag becomes a git clone --branch argument and a report label.
  if [[ ! "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo "the latest release of $repo has the tag '$tag', which is not vMAJOR.MINOR.PATCH" >&2
    return 1
  fi
  # GitHub ignores an empty or unreadable until= and answers the newest commit, which would
  # put today's tests in place of the release's.
  if [[ ! "$published" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]]; then
    echo "the $tag release of $repo has the publication time '$published', which is not a UTC timestamp" >&2
    return 1
  fi
  commit=$(gh_api "repos/pipeshub-ai/pipeshub-ai/commits?sha=main&until=$published&per_page=1" --jq '.[0].sha') || {
    echo "could not read the pipeshub-ai main history before $published" >&2
    return 1
  }
  if [[ ! "$commit" =~ ^[0-9a-f]{40}$ ]]; then
    echo "no commit on pipeshub-ai main before the $tag release of $repo ($published)" >&2
    return 1
  fi
  echo "$tag $commit"
}

lines=()
failed=()
for lang in "${LANGS[@]}"; do
  if found=$(lookup "$lang"); then
    read -r tag commit <<< "$found"
    lines+=("$lang: $tag" "$lang-tests: $commit")
  else
    failed+=("$lang")
  fi
done

if [ ${#lines[@]} -eq 0 ]; then
  echo "no released SDK found for: ${failed[*]}" >&2
  exit 1
fi
mkdir -p "$(dirname "$OUT")"
printf '%s\n' "${lines[@]}" > "$OUT"
cat "$OUT"
if [ ${#failed[@]} -gt 0 ]; then
  echo "no released SDK found for: ${failed[*]}; the previous run reports them as not prepared" >&2
  exit 1
fi

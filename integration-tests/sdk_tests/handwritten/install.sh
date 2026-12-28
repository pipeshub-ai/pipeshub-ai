#!/usr/bin/env bash
# Copy the hand-written tests for one language into an SDK checkout.
#
# Usage: install.sh <typescript|python|go> <sdk dir> [<source dir>]
#
# <source dir> holds the tests to copy; it defaults to this folder's <language>/.
# checkout_released_sdks.sh passes a release day's copy, so that no script from an older
# commit runs.
#
# Speakeasy cannot generate tests for streaming operations, so these are written
# by hand. They live here, next to the spec, so a change to an operation and to
# its test land in the same commit.
set -euo pipefail

lang=$1
sdk_dir=$2
src=${3:-"$(cd "$(dirname "$0")" && pwd)/$lang"}
[ -d "$src" ] || { echo "no tests to install in $src" >&2; exit 2; }

case "$lang" in
  typescript) dest="$sdk_dir/src/__tests__/handwritten" ;;
  python)     dest="$sdk_dir/tests/handwritten" ;;
  go)         dest="$sdk_dir/tests/handwritten" ;;
  *) echo "unknown language: $lang" >&2; exit 2 ;;
esac

rm -rf "$dest"
mkdir -p "$dest"
cp -R "$src/." "$dest/"

# The Go module's import path ends in its major version (…/v2, …/v3), so take it from the SDK:
# a new major version must not leave these tests importing the old one.
if [ "$lang" = go ]; then
  module=$(awk '$1 == "module" { gsub(/"/, "", $2); print $2; exit }' "$sdk_dir/go.mod")
  [ -n "$module" ] || { echo "no module line in $sdk_dir/go.mod" >&2; exit 2; }
  find "$dest" -name '*.go' -exec sed -i -E "s#\"github\.com/pipeshub-ai/pipeshub-sdk-go(/v[0-9]+)?([/\"])#\"$module\2#" {} +
fi

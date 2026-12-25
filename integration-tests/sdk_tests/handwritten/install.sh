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

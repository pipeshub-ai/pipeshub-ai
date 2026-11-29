#!/bin/sh
# Runs before Qdrant on every start: the Compose files' qdrant command and the chart's qdrant-storage-guard init
# container. Qdrant migrates its storage one minor release at a time and has no downgrade, yet it opens storage it
# cannot handle without complaint: 1.15 ran for hours on storage 1.20 had written. So the volume records the release
# that last opened it, and this refuses a release that is older than that, or more than one minor newer.
#
# The Compose files carry this script inline (whole-line comments dropped, each $ doubled for Compose);
# backend/python/tests/unit/deployment/test_qdrant_storage_guard.py keeps every copy equal to this file.
# With arguments it execs them once the check passes; without (the init container) it only checks.
set -eu

storage="${QDRANT__STORAGE__STORAGE_PATH:-./storage}"
marker="$storage/.pipeshub-qdrant-version"

say() { echo "qdrant-storage-guard: $*" >&2; }
refuse() {
  say "$1"
  say "Nothing was started and the volume is unchanged."
  exit 78
}
step_hint() {
  refuse "$1 Upgrade the storage one minor release at a time: ./install.sh --upgrade on Docker Compose, or the steps in \"Upgrading Qdrant\" in the Helm chart README."
}

is_release() {
  case "$1" in
    "" | *[!0-9.]* | .* | *. | *..* | *.*.*.*) return 1 ;;
    *.*) return 0 ;;
  esac
  return 1
}
major() { echo "${1%%.*}"; }
minor() {
  rest="${1#*.}"
  echo "${rest%%.*}"
}

has_collections() {
  [ -d "$storage/collections" ] && [ -n "$(ls -A "$storage/collections" 2>/dev/null)" ]
}

image="$(./qdrant --version 2>/dev/null | sed -n 's/^qdrant v\{0,1\}\([0-9][0-9.]*\).*/\1/p' | head -n 1)"
is_release "$image" || refuse "./qdrant --version did not name a Qdrant release."

recorded=""
if [ -f "$marker" ]; then
  recorded="$(head -n 1 "$marker" | tr -d ' \t\r')"
  is_release "$recorded" || refuse "$marker holds '$recorded', which is not a Qdrant release. Write the release that last opened this volume into it (for example 1.20.2)."
elif has_collections; then
  # A volume from before the marker: what PipesHub shipped then was 1.15, which 1.16 opens and 1.17 does not.
  if [ -n "${PIPESHUB_QDRANT_STORAGE_VERSION:-}" ]; then
    recorded="$PIPESHUB_QDRANT_STORAGE_VERSION"
    is_release "$recorded" || refuse "PIPESHUB_QDRANT_STORAGE_VERSION='$recorded' is not a Qdrant release (for example 1.19.2)."
  elif [ "$(major "$image")" -ne 1 ] || [ "$(minor "$image")" -gt 16 ]; then
    step_hint "This volume has collections but no $marker, so it was last opened by a release before the marker: Qdrant 1.15 as PipesHub shipped it, which Qdrant $image cannot open. If you know a later release opened it, set PIPESHUB_QDRANT_STORAGE_VERSION to that release."
  fi
fi

# Storage without collections holds nothing a release could misread, so any release may open it.
if [ -n "$recorded" ] && has_collections; then
  if [ "$(major "$recorded")" -ne "$(major "$image")" ]; then
    refuse "Qdrant $recorded last opened this volume and this image is Qdrant $image: a different major release. Follow Qdrant's upgrade notes for it."
  fi
  if [ "$(minor "$recorded")" -gt "$(minor "$image")" ]; then
    refuse "Qdrant $recorded last opened this volume; this image is Qdrant $image, an older release, and Qdrant cannot downgrade its storage. Start Qdrant $recorded or newer: the Compose file or chart values in use are older than the storage."
  fi
  if [ "$(( $(minor "$image") - $(minor "$recorded") ))" -gt 1 ]; then
    step_hint "Qdrant $recorded last opened this volume; Qdrant $image is more than one minor release newer, and Qdrant migrates storage one minor release at a time."
  fi
fi

mkdir -p "$storage"
{ printf '%s\n' "$image" >"$marker.tmp" && mv -f "$marker.tmp" "$marker"; } || refuse "Could not write $marker."
say "volume last opened by ${recorded:-no recorded release}; starting Qdrant $image."
[ "$#" -eq 0 ] || exec "$@"

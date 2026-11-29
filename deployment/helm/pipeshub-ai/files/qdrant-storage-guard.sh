#!/bin/sh
# Runs before Qdrant on every start: the Compose files' qdrant command and the chart's qdrant-storage-guard init
# container. Qdrant migrates its storage one minor release at a time and has no downgrade, yet it opens storage it
# cannot handle without complaint: 1.15 ran for hours on storage 1.20 had written. So the volume records the release
# that last opened it, and this refuses a release that is older than that, or more than one minor newer.
#
# Two records, because the release written before Qdrant opens the volume may never finish opening it (it crashed, or
# was stopped while it migrated): .pipeshub-qdrant-version is the release that last *started* on the volume (written
# here, before Qdrant runs, so a rollback after a partial migration is refused), and .pipeshub-qdrant-opened the
# release that last *finished* opening it (written once Qdrant answers /readyz, by a watcher this starts beside Qdrant,
# by the chart's readiness probe through --record-opened, and by install.sh after each step it runs). A release one
# minor newer is admitted only from a start that finished; the same release can always try again.
#
# The Compose files carry this script inline (whole-line comments dropped, each $ doubled for Compose);
# backend/python/tests/unit/deployment/test_qdrant_storage_guard.py keeps every copy equal to this file.
# With arguments it execs them once the check passes; without (the init container) it only checks; with
# --record-opened (the chart's readiness probe) it records the release that finished opening the volume, and succeeds
# only while Qdrant answers /readyz.
set -eu

storage="${QDRANT__STORAGE__STORAGE_PATH:-./storage}"
marker="$storage/.pipeshub-qdrant-version"
opened="$storage/.pipeshub-qdrant-opened"

say() { echo "qdrant-storage-guard: $*" >&2; }
refuse() {
  say "$1"
  say "Nothing was started and the volume is unchanged."
  exit 78
}
step_hint() {
  refuse "$1 Upgrade the storage one minor release at a time: ./install.sh --upgrade on Docker Compose (a hot-reload stack: \"Qdrant storage upgrades\" in deployment/docker-compose/ADVANCED_DEPLOYMENT.md), or the steps in \"Upgrading Qdrant\" in the Helm chart README."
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
patch() {
  rest="${1#*.}"
  case "$rest" in *.*) echo "${rest#*.}" ;; *) echo "" ;; esac
}
first_line() { head -n 1 "$1" 2>/dev/null | tr -d ' \t\r'; }

# The release this volume's last start wrote, recorded as finished once Qdrant answers /readyz on this host. bash has
# /dev/tcp (the image has no curl); /readyz needs no API key.
record_opened() {
  command -v bash >/dev/null 2>&1 || return 1
  bash -c 'exec 3<>"/dev/tcp/127.0.0.1/$1" && printf "GET /readyz HTTP/1.0\r\nHost: localhost\r\n\r\n" >&3 && head -n 1 <&3' \
    _ "${QDRANT__SERVICE__HTTP_PORT:-6333}" 2>/dev/null | grep -q ' 200' || return 1
  # Recovery mode answers /readyz on dummy shards without opening the collections: ready, but not a finished open.
  # The image's entrypoint.sh enters it on its own when QDRANT_ALLOW_RECOVERY_MODE is true and Qdrant is killed while it
  # initialises, setting QDRANT__STORAGE__RECOVERY_MODE for Qdrant alone, so while it is allowed, ready is no proof.
  [ -z "${QDRANT__STORAGE__RECOVERY_MODE:-}" ] && [ "${QDRANT_ALLOW_RECOVERY_MODE:-false}" != true ] || return 0
  started="$(first_line "$marker")"
  [ -n "$started" ] && [ "$(first_line "$opened")" != "$started" ] || return 0
  printf '%s\n' "$started" >"$opened.tmp" && mv -f "$opened.tmp" "$opened"
}
if [ "${1:-}" = "--record-opened" ]; then
  record_opened
  exit
fi

has_collections() {
  [ -d "$storage/collections" ] && [ -n "$(ls -A "$storage/collections" 2>/dev/null)" ]
}

image="$(./qdrant --version 2>/dev/null | sed -n 's/^qdrant v\{0,1\}\([0-9][0-9.]*\).*/\1/p' | head -n 1)"
is_release "$image" || refuse "./qdrant --version did not name a Qdrant release."

recorded=""
# Whether $recorded is known to have finished opening the volume: always for a release the operator names (it is
# what they say opened it), only with a matching .pipeshub-qdrant-opened for a release this guard wrote.
finished=true
if [ -f "$marker" ]; then
  recorded="$(first_line "$marker")"
  [ "$(first_line "$opened")" = "$recorded" ] || finished=false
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
  if [ "$(minor "$recorded")" -gt "$(minor "$image")" ] || {
    [ "$(minor "$recorded")" -eq "$(minor "$image")" ] && [ -n "$(patch "$recorded")" ] && [ -n "$(patch "$image")" ] &&
      [ "$(patch "$recorded")" -gt "$(patch "$image")" ]
  }; then
    refuse "Qdrant $recorded last opened this volume; this image is Qdrant $image, an older release, and Qdrant cannot downgrade its storage. Start Qdrant $recorded or newer: the Compose file or chart values in use are older than the storage."
  fi
  if [ "$(( $(minor "$image") - $(minor "$recorded") ))" -gt 1 ]; then
    step_hint "Qdrant $recorded last opened this volume; Qdrant $image is more than one minor release newer, and Qdrant migrates storage one minor release at a time."
  fi
  if [ "$(minor "$image")" -gt "$(minor "$recorded")" ] && ! "$finished"; then
    refuse "Qdrant $recorded started on this volume but never finished opening it (the last release that did: $(first_line "$opened" | grep . || echo none recorded)), so its migration may be incomplete and Qdrant $image must not open it yet. Start Qdrant $recorded again until it is ready, then upgrade."
  fi
fi

mkdir -p "$storage"
{ printf '%s\n' "$image" >"$marker.tmp" && mv -f "$marker.tmp" "$marker"; } || refuse "Could not write $marker."
say "volume last opened by ${recorded:-no recorded release}; starting Qdrant $image."
[ "$#" -gt 0 ] || exit 0
# The watcher outlives this shell's exec into Qdrant (it keeps its pid) and stops with it.
qdrant_pid=$$
(
  while kill -0 "$qdrant_pid" 2>/dev/null; do
    record_opened && exit 0
    sleep "${PIPESHUB_QDRANT_OPENED_POLL_SECS:-5}"
  done
) </dev/null >/dev/null 2>&1 &
exec "$@"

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
# minor newer is admitted only from a start that finished; the same release can always try again. A third,
# .pipeshub-qdrant-drained, names the 1.16 release whose move off RocksDB a scan by this script found finished: only that
# scan writes it, so an opened record an older chart's probe wrote (it never scanned) is not taken as proof of the move.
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
drained="$storage/.pipeshub-qdrant-drained"
lock="$storage/.pipeshub-qdrant-guard.flock"
drain_lock="$storage/.pipeshub-qdrant-drain.flock"

say() { echo "qdrant-storage-guard: $*" >&2; }
refuse() {
  say "$1"
  say "Nothing was started and the volume is unchanged."
  exit 78
}
step_hint() {
  refuse "$1 Upgrade the storage one minor release at a time: ./install.sh --upgrade on Docker Compose (a hot-reload stack: \"Qdrant storage upgrades\" in deployment/docker-compose/ADVANCED_DEPLOYMENT.md), or the steps in \"Upgrading Qdrant\" in the Helm chart README."
}

# A component of ten digits or more is refused: shell arithmetic on it overflows, and a failed comparison would read as
# "not older" and let the open go ahead.
is_release() {
  case "$1" in
    "" | *[!0-9.]* | .* | *. | *..* | *.*.*.* | *[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]*) return 1 ;;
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

qdrant_release() { ./qdrant --version 2>/dev/null | sed -n 's/^qdrant v\{0,1\}\([0-9][0-9.]*\).*/\1/p' | sed -n 1p; }

# Whether Qdrant 1.16 has moved this storage off RocksDB, which 1.17 needs finished and which 1.16 does after /readyz
# already answers: prints "data" while a segment has an .sst file or a non-empty RocksDB log, "none" once it has
# neither (1.16 leaves an empty RocksDB directory behind), and fails when the storage cannot be read, which is neither.
# install.sh runs this same function in its upgrade probe (QDRANT_ROCKSDB_STATE); the installer tests keep it equal.
rocksdb_state() {
  [ -d "$storage/collections" ] || { echo none; return 0; }
  # With $scan_timeout set, each scan runs under timeout, which ends its whole process group (the nested finds too), so
  # a hung scan fails ("could not inspect") instead of holding the caller for ever. Unset, the scans run as they are.
  sst="$(${scan_timeout:+timeout "$scan_timeout"} find "$storage/collections" -path '*/segments/*' -name '*.sst' -print)" || return 2
  [ -z "$sst" ] || { echo data; return 0; }
  # Each MANIFEST's directory is scanned with its path passed whole (a collection name may hold a newline). With -exec
  # ... {} + find's own status fails when any scan it runs fails, so a failed scan is "could not inspect", never "none".
  logs="$(${scan_timeout:+timeout "$scan_timeout"} find "$storage/collections" -path '*/segments/*' -name 'MANIFEST-*' -exec sh -c '
    for manifest do find "${manifest%/*}" -maxdepth 1 -name "[0-9]*.log" -size +0c -print || exit 1; done' sh {} +)" || return 2
  if [ -z "$logs" ]; then echo none; else echo data; fi
}

# Writes $1 to the record file $2, under the start lock, only while the marker still names $1: a start reads the marker
# and the records together, so it sees each write or none, and a start that rewrote the marker meanwhile wins.
record_under_lock() {
  command -v flock >/dev/null 2>&1 || return 1
  (
    flock -w "${PIPESHUB_QDRANT_RECORD_LOCK_WAIT_SECS:-3}" 8 || exit 1
    [ "$(first_line "$marker")" = "$1" ] || exit 0
    printf '%s\n' "$1" >"$2.tmp" && mv -f "$2.tmp" "$2"
  ) 8>>"$lock"
}

# Scans for RocksDB data and, once there is none, records that release $1 drained the volume; fails until then.
drain_now() {
  [ "$(rocksdb_state || echo error)" = none ] || return 1
  record_under_lock "$1" "$drained"
}

# The same scan, started beside the caller and left running: a readiness probe must answer within its timeout, and a
# large volume can take longer to scan than that, so the probe never waits for it and is ready on a later run, once the
# scan has recorded the drain. One scan at a time (a lock the scan holds); a probe that finds one running starts none.
drain_in_background() {
  command -v flock >/dev/null 2>&1 || return 1
  # Bounded (PIPESHUB_QDRANT_DRAIN_SCAN_SECS, 1800 by default): a scan that hangs is ended, records no drain and releases
  # the lock, so a later probe starts it again instead of the pod staying not ready behind a lock nobody gives back.
  (
    flock -n 7 || exit 0
    if command -v timeout >/dev/null 2>&1; then scan_timeout="${PIPESHUB_QDRANT_DRAIN_SCAN_SECS:-1800}"; fi
    drain_now "$1"
  ) 7>>"$drain_lock" </dev/null >/dev/null 2>&1 &
}

# Records that the release this Qdrant runs (the argument, else ./qdrant --version) finished opening the volume, once
# Qdrant answers /readyz on this host, and succeeds only then. bash has /dev/tcp (the image has no curl) and openssl for
# a Qdrant serving TLS; /readyz needs no API key. The release is this process's own, never the marker's current value:
# another start may have written the marker since, and its release has not finished anything. With "background" (the
# chart's readiness probe) a 1.16 drain scan runs beside it rather than inline.
record_opened() {
  release="${1:-$(qdrant_release)}"
  is_release "$release" || return 1
  if [ "${QDRANT__SERVICE__ENABLE_TLS:-false}" = true ]; then
    # The REST port speaks TLS only. The image's openssl asks over loopback, where no certificate name could match;
    # the clients are the ones that verify the server.
    command -v openssl >/dev/null 2>&1 || return 1
    printf 'GET /readyz HTTP/1.0\r\nHost: localhost\r\n\r\n' \
      | openssl s_client -quiet -connect "127.0.0.1:${QDRANT__SERVICE__HTTP_PORT:-6333}" 2>/dev/null | sed -n 1p \
      | grep ' 200' >/dev/null || return 1
  else
    command -v bash >/dev/null 2>&1 || return 1
    bash -c 'exec 3<>"/dev/tcp/127.0.0.1/$1" && printf "GET /readyz HTTP/1.0\r\nHost: localhost\r\n\r\n" >&3 && head -n 1 <&3' \
      _ "${QDRANT__SERVICE__HTTP_PORT:-6333}" 2>/dev/null | grep ' 200' >/dev/null || return 1
  fi
  # Recovery mode answers /readyz on dummy shards without opening the collections: ready, but not a finished open.
  # The image's entrypoint.sh enters it on its own when QDRANT_ALLOW_RECOVERY_MODE is true and Qdrant is killed while it
  # initialises, setting QDRANT__STORAGE__RECOVERY_MODE for Qdrant alone, so while it is allowed, ready is no proof.
  [ -z "${QDRANT__STORAGE__RECOVERY_MODE:-}" ] && [ "${QDRANT_ALLOW_RECOVERY_MODE:-false}" != true ] || return 0
  # A later start on this volume wrote another release: nothing this process opened is left to record.
  [ "$(first_line "$marker")" = "$release" ] || return 0
  # 1.16 is ready before its move off RocksDB is done: not finished, and not ready for the chart's rollout, until a scan
  # by this script has recorded the drain. An opened record alone is no proof (an older chart's probe wrote it without
  # scanning). Once the drain is recorded the probe reads the records only, so a ready pod stays ready without scanning.
  if [ "$(major "$release")" -eq 1 ] && [ "$(minor "$release")" -eq 16 ] && [ "$(first_line "$drained")" != "$release" ]; then
    if [ "${2:-}" = background ]; then
      drain_in_background "$release"
      return 1
    fi
    drain_now "$release" || return 1
  fi
  # Already recorded: ready at once.
  [ "$(first_line "$opened")" != "$release" ] || return 0
  record_under_lock "$release" "$opened"
}
if [ "${1:-}" = "--record-opened" ]; then
  record_opened "" background
  exit
fi

# Whether the storage holds collections. One that cannot be read refuses: taken as empty, any release would be let in
# and recorded on a volume that may hold 1.15 collections.
has_collections() {
  [ -e "$storage/collections" ] || return 1
  entries="$(ls -A "$storage/collections")" || refuse "Could not read $storage/collections, so whether this volume holds collections is unknown."
  [ -n "$entries" ]
}

image="$(qdrant_release)"
is_release "$image" || refuse "./qdrant --version did not name a Qdrant release."

# One start checks and records at a time: two starts on the same volume could otherwise both pass the checks below
# against the same record. The lock is flock on an open file of the volume, held by this process: the kernel releases it
# when the holder exits, however it exits, so nothing is ever left to take over and no start can remove another's.
mkdir -p "$storage"
command -v flock >/dev/null 2>&1 || refuse "flock is missing from this image, so this start cannot lock the volume against another."
# Tried in a subshell first: a redirection that fails on exec ends dash at once, before refuse can say why.
( : >>"$lock" ) 2>/dev/null || refuse "Could not open $lock."
exec 9>>"$lock"
flock -w "${PIPESHUB_QDRANT_GUARD_LOCK_WAIT_SECS:-60}" 9 \
  || refuse "Another Qdrant start is still checking this volume ($lock). Start this one again once it has started."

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
  else
    # Compared as 1.15 below, so an older release is refused like any downgrade.
    recorded="1.15"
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
  # Past 1.16 the move off RocksDB is checked on the volume itself, not taken from the record: a record written by an
  # earlier probe, or by a loop that resumed past 1.16, may predate the move, and 1.17 cannot open what 1.16 left.
  if [ "$(major "$recorded")" -eq 1 ] && [ "$(minor "$recorded")" -eq 16 ] && [ "$(minor "$image")" -gt 16 ]; then
    case "$(rocksdb_state || echo error)" in
      none) ;;
      data) refuse "Qdrant 1.16 has not finished moving this volume off RocksDB, and Qdrant $image cannot open storage still on it. Start Qdrant $recorded again until it is ready (its readiness waits for the move), then upgrade." ;;
      *) refuse "Could not inspect $storage/collections for RocksDB data, so whether Qdrant 1.16 finished moving this volume off it is unknown." ;;
    esac
  fi
fi

{ printf '%s\n' "$image" >"$marker.tmp" && mv -f "$marker.tmp" "$marker"; } || refuse "Could not write $marker."
# Released before Qdrant starts: the lock covers the check and the record, not the release's whole run.
exec 9>&-
say "volume last opened by ${recorded:-no recorded release}; starting Qdrant $image."
[ "$#" -gt 0 ] || exit 0
# The watcher outlives this shell's exec into Qdrant (it keeps its pid) and stops with it. It records the release
# this start runs, not whatever the marker says by then.
qdrant_pid=$$
(
  while kill -0 "$qdrant_pid" 2>/dev/null; do
    record_opened "$image" && exit 0
    sleep "${PIPESHUB_QDRANT_OPENED_POLL_SECS:-5}"
  done
) </dev/null >/dev/null 2>&1 &
exec "$@"

#!/usr/bin/env bash
# ==============================================================================
# PipesHub one-click upgrade helper. Runs on the Docker host, never in a container.
# ==============================================================================
# The app can do one thing here: leave a release number in updates/inbox/request.
# This script checks that it is a published release newer than the one running,
# then runs the upgrade an operator would type:
#
#   ./install.sh --upgrade --version X.Y.Z[-slim] --yes
#
# and reports in updates/outbox, which the app mounts read-only. Nothing the app
# wrote is ever echoed back or run.
#
#   pipeshub-updater.sh            handle a waiting request (systemd or launchd runs this)
#   pipeshub-updater.sh --install  start watching for requests (install.sh runs this)
#   pipeshub-updater.sh --remove   stop watching
#
# Linux needs systemd and root (install.sh run with sudo, or as root). macOS uses a
# launchd agent for the user who ran install.sh. Elsewhere (Windows/WSL included)
# --install says why it was skipped, and the update notice shows the command instead.
#
# Nothing is rolled back automatically: a release can migrate data on upgrade, and
# rollback.sh says when going back is unsafe. A failed upgrade is reported, with its
# log in .pipeshub-upgrade.log.
#
# bash 3.2 (macOS /bin/bash): no ${v,,}, no associative arrays, no mapfile.
# ==============================================================================
set -euo pipefail

SCRIPT_PATH="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
COMPOSE_DIR="$(cd "$(dirname "$SCRIPT_PATH")/.." && pwd)"
INBOX="$COMPOSE_DIR/updates/inbox"
OUTBOX="$COMPOSE_DIR/updates/outbox"
ENV_FILE="$COMPOSE_DIR/.env"
LOG_FILE="$COMPOSE_DIR/.pipeshub-upgrade.log"
HISTORY_FILE="$COMPOSE_DIR/.pipeshub-image-history"
LOCK_DIR="$COMPOSE_DIR/.pipeshub-upgrade.lock"
TAKEN="$COMPOSE_DIR/.pipeshub-upgrade-request"
RELEASES_API="${PIPESHUB_RELEASES_API:-https://api.github.com/repos/pipeshub-ai/pipeshub-ai/releases/tags}"
APP_UID="${PIPESHUB_APP_UID:-1000}"
SYSTEMD_DIR="${PIPESHUB_SYSTEMD_DIR:-/etc/systemd/system}"
LAUNCHD_DIR="${PIPESHUB_LAUNCHD_DIR:-${HOME:-}/Library/LaunchAgents}"
# The app writes its request in one small write; a second lets a request created that instant finish landing.
SETTLE_SECS="${PIPESHUB_UPDATER_SETTLE_SECS:-1}"
RELEASE_RE='^[0-9]+\.[0-9]+\.[0-9]+$'
# One watcher per install folder.
ID="$(printf '%s' "$COMPOSE_DIR" | cksum | cut -d' ' -f1)"
UNIT="pipeshub-updater-${ID}"
LABEL="ai.pipeshub.updater.${ID}"

now() { date -u +%Y-%m-%dT%H:%M:%SZ; }

env_val() { # args: key -> its value in .env, unquoted
  [[ -f "$ENV_FILE" ]] || return 0
  grep -E "^${1}=" "$ENV_FILE" | tail -1 | cut -d= -f2- | tr -d "\r\"'" || true
}

# Written whole, then renamed into place, so the app never reads half a file.
write_outbox() { # args: name content
  local tmp
  tmp="$(mktemp "$OUTBOX/.tmp.XXXXXX")"
  printf '%s\n' "$2" >"$tmp"
  chmod 644 "$tmp"
  mv -f "$tmp" "$OUTBOX/$1"
}

# state: running, succeeded, failed or refused. version: a checked release or "". reason: one of the fixed words below.
report() { # args: state version reason
  write_outbox status.json "$(printf '{"state":"%s","version":"%s","reason":"%s","updatedAt":"%s"}' "$1" "$2" "$3" "$(now)")"
}

# 0 when release $1 is later than release $2 (both X.Y.Z; 10# so 08 is not read as octal).
newer() {
  local a1 a2 a3 b1 b2 b3
  IFS=. read -r a1 a2 a3 <<<"$1"
  IFS=. read -r b1 b2 b3 <<<"$2"
  if (( 10#$a1 != 10#$b1 )); then (( 10#$a1 > 10#$b1 )); return; fi
  if (( 10#$a2 != 10#$b2 )); then (( 10#$a2 > 10#$b2 )); return; fi
  (( 10#$a3 > 10#$b3 ))
}

# The version label of the app image .env points at: release builds carry it, local builds leave it empty.
running_version() {
  local ref image tag
  ref="$(env_val PIPESHUB_APP_PINNED)"
  if [[ -z "$ref" ]]; then
    image="$(env_val PIPESHUB_IMAGE)"
    tag="$(env_val IMAGE_TAG)"
    ref="${image:-pipeshubai/pipeshub-ai}:${tag:-latest}"
  fi
  docker image inspect "$ref" --format '{{ index .Config.Labels "org.opencontainers.image.version" }}' 2>/dev/null || true
}

# 0 when v$1 is a published release on GitHub: not a draft, not a pre-release.
published() {
  local body tag_re
  body="$(curl -fsS --max-time 20 -H 'Accept: application/vnd.github+json' "$RELEASES_API/v$1" 2>/dev/null)" || return 1
  tag_re="\"tag_name\": *\"v${1//./\\.}\""
  printf '%s' "$body" | grep -Eq "$tag_re" \
    && printf '%s' "$body" | grep -Eq '"draft": *false' \
    && printf '%s' "$body" | grep -Eq '"prerelease": *false'
}

# Moves the request out of the app's reach before reading it, so it cannot be swapped for a link or a pipe
# mid-read. Prints its first line (at most 32 bytes); returns 1 when there is no request.
take_request() {
  local f="$INBOX/request"
  [[ -e "$f" || -L "$f" ]] || return 1
  rm -rf "$TAKEN"
  mv -f "$f" "$TAKEN" 2>/dev/null || return 1
  if [[ -f "$TAKEN" && ! -L "$TAKEN" ]]; then
    head -c 32 "$TAKEN" | head -n 1 | tr -d ' \t\r\n' || true
  fi
  rm -rf "$TAKEN"
}

# Anything else in the inbox goes too: launchd runs this for as long as the folder is not empty.
clear_inbox() { find "$INBOX" -mindepth 1 -maxdepth 1 -exec rm -rf {} + 2>/dev/null || true; }

proc_start() { ps -o lstart= -p "$1" 2>/dev/null | tr -s ' ' || true; } # args: pid -> when it started, or ""

# 0 when this run holds the lock. The owner is a pid and its start time: after a reboot the pid can belong to
# another process, which started later, so the lock is taken over. A ps without lstart (busybox) reads every
# lock as stale; systemd and launchd never start a second run while one is going, so that only loses the guard.
lock() {
  local pid started
  if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    pid="$(sed -n 1p "$LOCK_DIR/owner" 2>/dev/null || true)"
    started="$(sed -n 2p "$LOCK_DIR/owner" 2>/dev/null || true)"
    if [[ "$pid" =~ ^[0-9]+$ && -n "$started" && "$(proc_start "$pid")" == "$started" ]]; then return 1; fi
    rm -rf "$LOCK_DIR"
    mkdir "$LOCK_DIR" 2>/dev/null || return 1
  fi
  printf '%s\n%s\n' "$$" "$(proc_start "$$")" >"$LOCK_DIR/owner"
  trap 'rm -rf "$LOCK_DIR"' EXIT
}

# rollback.sh goes back to the last line here; a rolling tag (slim, latest) would not go back, so record the release.
record_history() { # args: running release, IMAGE_TAG
  local prev
  case "$2" in
    slim|*-slim) prev="$1-slim" ;;
    latest|'') prev="$1" ;;
    *) prev="$2" ;;
  esac
  if [[ "$(tail -1 "$HISTORY_FILE" 2>/dev/null | cut -d' ' -f2 || true)" != "$prev" ]]; then
    printf '%s %s\n' "$(now)" "$prev" >>"$HISTORY_FILE"
  fi
}

handle() {
  local v current tag target
  [[ -d "$INBOX" && -d "$OUTBOX" ]] || return 0
  sleep "$SETTLE_SECS"
  # Another upgrade is running: its report stays, and the request waits in the inbox for the next run.
  lock || return 0
  if ! v="$(take_request)"; then clear_inbox; return 0; fi
  clear_inbox
  [[ "$v" =~ $RELEASE_RE ]] || { report refused "" not-a-release; return 0; }
  current="$(running_version)"
  [[ "$current" =~ $RELEASE_RE ]] || { report refused "$v" unknown-current; return 0; }
  newer "$v" "$current" || { report refused "$v" not-newer; return 0; }
  published "$v" || { report refused "$v" not-published; return 0; }
  tag="$(env_val IMAGE_TAG)"
  case "$tag" in slim|*-slim) target="$v-slim" ;; *) target="$v" ;; esac
  record_history "$current" "$tag"
  report running "$v" ""
  printf '\n== %s upgrade %s -> %s ==\n' "$(now)" "$current" "$target" >>"$LOG_FILE"
  # install.sh sets the watcher up again at its end; PIPESHUB_UPDATER_RUN keeps it from restarting this very job.
  if (cd "$COMPOSE_DIR" && PIPESHUB_UPDATER_RUN=1 ./install.sh --upgrade --version "$target" --yes) \
      </dev/null >>"$LOG_FILE" 2>&1; then
    report succeeded "$v" ""
  else
    report failed "$v" upgrade-failed
  fi
}

skip() { # args: why -> no watcher; the app shows the upgrade command instead
  rm -f "$OUTBOX/helper.json"
  echo "One-click upgrades are not set up: $1. The update notice shows the upgrade command instead."
  exit 0
}

systemd_units() { # args: path|service -> the unit file
  if [[ "$1" == path ]]; then
    printf '%s\n' "[Unit]" "Description=Watch for a PipesHub one-click upgrade request in ${INBOX}" "" \
      "[Path]" "PathExists=${INBOX}/request" "Unit=${UNIT}.service" "" "[Install]" "WantedBy=multi-user.target"
  else
    printf '%s\n' "[Unit]" "Description=PipesHub one-click upgrade for ${COMPOSE_DIR}" "" \
      "[Service]" "Type=oneshot" "User=root" "ExecStart=/bin/bash ${SCRIPT_PATH}" "TimeoutStartSec=3h"
  fi
}

launchd_plist() {
  cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>${LABEL}</string>
  <key>ProgramArguments</key><array><string>/bin/bash</string><string>${SCRIPT_PATH}</string></array>
  <key>QueueDirectories</key><array><string>${INBOX}</string></array>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>/usr/local/bin:/opt/homebrew/bin:/Applications/Docker.app/Contents/Resources/bin:/usr/bin:/bin:/usr/sbin:/sbin</string></dict>
  <key>StandardOutPath</key><string>${COMPOSE_DIR}/.pipeshub-updater.out</string>
  <key>StandardErrorPath</key><string>${COMPOSE_DIR}/.pipeshub-updater.out</string>
</dict>
</plist>
EOF
}

install_watcher() {
  local os="${PIPESHUB_UPDATER_OS:-$(uname -s)}"
  mkdir -p "$INBOX" "$OUTBOX"
  chmod 755 "$OUTBOX"
  # Run by an upgrade this watcher started: reloading it now would stop that upgrade (launchd kills the job).
  if [[ "${PIPESHUB_UPDATER_RUN:-}" == 1 ]]; then write_outbox helper.json '{"protocol":1}'; return 0; fi
  # Unit files and plists name these paths as they are: no spaces, quotes or systemd specifiers.
  # shortcut: install folders with other characters get the copy-paste command; quote them when someone needs it.
  [[ "$SCRIPT_PATH" =~ ^[A-Za-z0-9._/-]+$ ]] || skip "the install folder's path has characters the watcher cannot name"
  case "$os" in
    Linux)
      grep -qi microsoft /proc/version 2>/dev/null && skip "Windows (WSL) is not supported yet"
      [[ -d "${PIPESHUB_SYSTEMD_RUNTIME:-/run/systemd/system}" ]] || skip "this Linux host does not run systemd"
      [[ "$(id -u)" == 0 ]] || skip "setting up the watcher needs root (run install.sh with sudo)"
      chown "$APP_UID:$APP_UID" "$INBOX"
      chmod 700 "$INBOX"
      systemd_units path >"$SYSTEMD_DIR/${UNIT}.path"
      systemd_units service >"$SYSTEMD_DIR/${UNIT}.service"
      systemctl daemon-reload
      systemctl enable --now "${UNIT}.path" >/dev/null 2>&1
      ;;
    Darwin)
      case "$COMPOSE_DIR/" in
        "${HOME:-}/Documents/"*|"${HOME:-}/Desktop/"*|"${HOME:-}/Downloads/"*)
          skip "macOS keeps background helpers out of Documents, Desktop and Downloads; install PipesHub elsewhere" ;;
      esac
      chmod 700 "$INBOX"
      mkdir -p "$LAUNCHD_DIR"
      launchd_plist >"$LAUNCHD_DIR/${LABEL}.plist"
      launchctl bootout "gui/$(id -u)/${LABEL}" >/dev/null 2>&1 || true
      launchctl bootstrap "gui/$(id -u)" "$LAUNCHD_DIR/${LABEL}.plist"
      ;;
    *) skip "$os is not supported yet" ;;
  esac
  write_outbox helper.json '{"protocol":1}'
  echo "One-click upgrades are set up: admins can upgrade from the update notice."
}

remove_watcher() {
  local os="${PIPESHUB_UPDATER_OS:-$(uname -s)}"
  rm -f "$OUTBOX/helper.json"
  case "$os" in
    Linux)
      if [[ -f "$SYSTEMD_DIR/${UNIT}.path" ]]; then
        systemctl disable --now "${UNIT}.path" >/dev/null 2>&1 || true
        rm -f "$SYSTEMD_DIR/${UNIT}.path" "$SYSTEMD_DIR/${UNIT}.service"
        systemctl daemon-reload || true
      fi
      ;;
    Darwin)
      if [[ -f "$LAUNCHD_DIR/${LABEL}.plist" ]]; then
        launchctl bootout "gui/$(id -u)/${LABEL}" >/dev/null 2>&1 || true
        rm -f "$LAUNCHD_DIR/${LABEL}.plist"
      fi
      ;;
  esac
}

main() {
  case "${1:-}" in
    --install) install_watcher ;;
    --remove) remove_watcher ;;
    '') handle ;;
    *) echo "usage: $0 [--install|--remove]" >&2; exit 2 ;;
  esac
}

# Sourced by its test for the unit and plist text; run, it does its job.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then main "$@"; fi

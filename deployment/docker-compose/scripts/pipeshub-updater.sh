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
# The image-signature settings of the install.sh run that set this helper up (install.sh reads them from its
# environment only), so an upgrade this helper runs checks signatures as strictly as that run did.
SETTINGS_FILE="$COMPOSE_DIR/.pipeshub-updater.env"
SETTINGS_KEYS="PIPESHUB_IMAGE_VERIFY PIPESHUB_IMAGE_VERIFY_NO_TLOG PIPESHUB_IMAGE_PUBKEY PIPESHUB_SIGNER_REPOSITORY PIPESHUB_SIGNER_WORKFLOW"
RELEASES_API="${PIPESHUB_RELEASES_API:-https://api.github.com/repos/pipeshub-ai/pipeshub-ai/releases/tags}"
APP_UID="${PIPESHUB_APP_UID:-1000}"
SYSTEMD_DIR="${PIPESHUB_SYSTEMD_DIR:-/etc/systemd/system}"
LAUNCHD_DIR="${PIPESHUB_LAUNCHD_DIR:-${HOME:-}/Library/LaunchAgents}"
# The app writes its request in one small write; a second lets a request created that instant finish landing.
SETTLE_SECS="${PIPESHUB_UPDATER_SETTLE_SECS:-1}"
# Kept below the app's STALE_RUN_MS (update-helper.utils.ts) with room to spare.
HEARTBEAT_SECS="${PIPESHUB_UPDATER_HEARTBEAT_SECS:-300}"
RELEASE_RE='^[0-9]+\.[0-9]+\.[0-9]+$'
# One watcher per install folder.
ID="$(printf '%s' "$COMPOSE_DIR" | cksum | cut -d' ' -f1)"
UNIT="pipeshub-updater-${ID}"
LABEL="ai.pipeshub.updater.${ID}"

now() { date -u +%Y-%m-%dT%H:%M:%SZ; }

# The KEY=value lines of .env, as install.sh's env_assignments reads them: an indented or `export` line counts, and
# the lines inside a quoted value that runs over several lines are that value's text, not assignments.
env_lines() {
  awk '
    function closes(str, q,    i, ch) {
      for (i = 1; i <= length(str); i++) {
        ch = substr(str, i, 1)
        if (q == "\"" && ch == "\\") i++
        else if (ch == q) return i
      }
      return 0
    }
    q != "" { if (closes($0, q)) q = ""; next }
    { sub(/^[ \t]+/, ""); sub(/^export[ \t]+/, "") }
    /^[A-Za-z_][A-Za-z0-9_]*=/ { print; v = substr($0, index($0, "=") + 1); c = substr(v, 1, 1)
      if ((c == "\047" || c == "\"") && closes(substr(v, 2), c) == 0) q = c }' "$ENV_FILE"
}

# args: key -> its value in .env as install.sh reads it: quotes and a ` # comment` go.
env_val() {
  local v
  [[ -f "$ENV_FILE" ]] || return 0
  v="$(env_lines | grep -E "^${1}=" | tail -1 | cut -d= -f2- | tr -d '\r' || true)"
  case "$v" in
    \"*) v="${v#\"}"; v="${v%%\"*}" ;;
    \'*) v="${v#\'}"; v="${v%%\'*}" ;;
    *) v="${v%%[[:space:]]#*}"; v="${v%"${v##*[![:space:]]}"}" ;;
  esac
  printf '%s' "$v"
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

# The release this install's running app container has: its image's version label, else the release in the tag
# it was started from (1.3.0 was published without the label; a rolling tag such as slim or latest names none).
# Empty when neither says. Not the image .env names: install.sh pins the new image before Compose replaces the
# container, so after a failed upgrade .env can name a release that never started. -ef: the same folder, whatever
# symlinks lead to it.
running_version() {
  local cid wd v ref
  for cid in $(docker ps -q --filter label=com.docker.compose.service=pipeshub-ai 2>/dev/null); do
    wd="$(docker inspect "$cid" --format '{{ index .Config.Labels "com.docker.compose.project.working_dir" }}' 2>/dev/null)" || continue
    [[ -n "$wd" && "$wd" -ef "$COMPOSE_DIR" ]] || continue
    v="$(docker inspect "$cid" --format '{{ index .Config.Labels "org.opencontainers.image.version" }}' 2>/dev/null || true)"
    if [[ ! "$v" =~ $RELEASE_RE ]]; then
      ref="$(docker inspect "$cid" --format '{{ .Config.Image }}' 2>/dev/null || true)"
      ref="${ref%%@*}"
      v=""
      [[ "${ref##*/}" == *:* ]] && v="${ref##*:}" && v="${v%-slim}"
    fi
    printf '%s\n' "$v"
    return 0
  done
}

# 0 when v$1 is a published release on GitHub: not a draft, not a pre-release.
published() {
  local body tag_re
  body="$(curl -fsS --max-time 20 -H 'Accept: application/vnd.github+json' "$RELEASES_API/v$1" 2>/dev/null)" || return 1
  tag_re="\"tag_name\": *\"v${1//./\\.}\""
  printf '%s' "$body" | grep -E "$tag_re" >/dev/null \
    && printf '%s' "$body" | grep -E '"draft": *false' >/dev/null \
    && printf '%s' "$body" | grep -E '"prerelease": *false' >/dev/null
}

# Moves the request out of the app's reach before reading it, so it cannot be swapped for a link or a pipe
# mid-read. Prints its first line (at most 32 bytes); returns 1 when there is no request.
take_request() {
  local f="$INBOX/request"
  [[ -e "$f" || -L "$f" ]] || return 1
  rm -rf "$TAKEN"
  mv -f "$f" "$TAKEN" 2>/dev/null || return 1
  # Straight away, so the app never sees neither the request nor a report while the request is read below.
  report running "" ""
  if [[ -f "$TAKEN" && ! -L "$TAKEN" ]]; then
    # The app creates the file, then writes it; a write that has not landed yet lands in the moved file.
    local n=0
    while [[ ! -s "$TAKEN" ]] && (( n++ < 5 )); do sleep 1; done
    head -c 32 "$TAKEN" | sed -n 1p | tr -d ' \t\r\n' || true
  fi
  rm -rf "$TAKEN"
}

# Anything else in the inbox goes too: launchd runs this for as long as the folder is not empty. A request that
# arrived meanwhile stays, for the next run (systemd and launchd start one while it is there).
clear_inbox() { find "$INBOX" -mindepth 1 -maxdepth 1 ! -name request -exec rm -rf {} + 2>/dev/null || true; }

# 0 while the lock's owner is still running.
# A lock is stale only when that is known: its process is gone, or started after the lock was written.
busy() {
  local pid started
  pid="$(sed -n 1p "$LOCK_DIR/owner" 2>/dev/null || true)"
  started="$(sed -n 2p "$LOCK_DIR/owner" 2>/dev/null || true)"
  # no owner to judge: it is being written, unless it has stayed that way for a minute
  if [[ ! "$pid" =~ ^[0-9]+$ ]]; then [[ -z "$(find "$LOCK_DIR/owner" -mmin +1 2>/dev/null)" ]]; return; fi
  ps -p "$pid" >/dev/null 2>&1 || kill -0 "$pid" 2>/dev/null || [[ -d "/proc/$pid" ]] || return 1
  [[ -n "$started" && "$(proc_start "$pid")" == "$started" ]] || older_than_lock "$pid"
}

# 0 when the process was already running when the lock was written. An earlier copy of this helper wrote the start time
# in its own language and time zone, so the texts can differ for a live owner. A later process given the owner's pid
# is younger than the file. Unknown counts as older: the lock is kept.
older_than_lock() { # args: pid
  local t d=0 h=0 m s written sampled
  # The clock first: a stall before ps then makes the process look older than the file, never younger.
  sampled="$(date +%s)"
  written="$(stat -c %Y "$LOCK_DIR/owner" 2>/dev/null || stat -f %m "$LOCK_DIR/owner" 2>/dev/null || true)"
  t="$(ps -o etime= -p "$1" 2>/dev/null | tr -d ' ' || true)" # [[days-]hours:]minutes:seconds
  [[ "$sampled" =~ ^[0-9]+$ ]] || return 0
  [[ "$t" =~ ^(([0-9]+-)?[0-9]+:)?[0-9]+:[0-9]+$ && "$written" =~ ^[0-9]+$ ]] || return 0
  if [[ "$t" == *-* ]]; then d="${t%%-*}"; t="${t#*-}"; fi
  s="${t##*:}"; t="${t%:*}"; m="${t##*:}"
  if [[ "$t" == *:* ]]; then h="${t%:*}"; fi
  (( ((10#$d * 24 + 10#$h) * 60 + 10#$m) * 60 + 10#$s + 2 >= sampled - written ))
}

# args: pid -> when it started, or "". In one language and time zone, or a lock taken from a login shell looks stale
# to a run started by the system (and the other way round).
proc_start() { LC_ALL=C TZ=UTC ps -o lstart= -p "$1" 2>/dev/null | tr -s ' ' || true; }

owner_lines() { printf '%s\n%s\n' "$1" "$(proc_start "$1")"; } # args: owner pid
own_lock() { [[ "$(sed -n 1p "$LOCK_DIR/owner" 2>/dev/null)" == "$1" ]]; } # args: owner pid

# The owner appears complete or not at all, and only if there is none: a link fails when the name is taken. So the run
# that made the directory, however late, and a run that found it without an owner cannot both succeed.
publish_owner() { # args: owner pid
  local new="$LOCK_DIR/owner.$$" rc=1
  owner_lines "$1" >"$new" 2>/dev/null || return 1
  # a file system without hard links: exclusive create still lets only one run make the file
  if ln "$new" "$LOCK_DIR/owner" 2>/dev/null || (set -C; cat "$new" >"$LOCK_DIR/owner") 2>/dev/null; then rc=0; fi
  rm -f "$new"
  return "$rc"
}

# 0 when this run holds the lock. The owner is a pid and its start time: after a reboot the pid can belong to
# another process, which started later, so the lock is taken over.
# Taking over never removes the directory: two runs can judge the same owner dead, and the slower one must not remove
# the lock the faster one holds by then. One run at a time (takeover/) replaces the owner, and only the one it judged.
lock() { # args: [owner pid] (default: this run, and the lock goes when it exits)
  local pid="${1:-$$}" seen claim="$LOCK_DIR/takeover"
  if mkdir "$LOCK_DIR" 2>/dev/null; then
    publish_owner "$pid" || return 1
  # A lock made a moment ago may not have its owner written yet.
  elif [[ ! -s "$LOCK_DIR/owner" ]] && sleep 1 && [[ ! -e "$LOCK_DIR/owner" ]]; then
    publish_owner "$pid" || return 1
  else
    seen="$(cat "$LOCK_DIR/owner" 2>/dev/null || true)"
    busy && return 1
    if ! mkdir "$claim" 2>/dev/null; then
      echo "Could not take over the lock: another run is doing so, or was cut short. If no backup or upgrade is running, remove $LOCK_DIR" >&2
      return 1
    fi
    if [[ "$(cat "$LOCK_DIR/owner" 2>/dev/null || true)" != "$seen" ]] \
      || ! owner_lines "$pid" >"$claim/owner" || ! mv -f "$claim/owner" "$LOCK_DIR/owner"; then
      rm -rf "$claim"
      return 1
    fi
    rmdir "$claim"
  fi
  own_lock "$pid" || return 1
  # A lock taken as root goes to the folder's owner, or their next run could not take it over.
  [[ "$(id -u)" != 0 ]] \
    || chown -R "$(stat -c '%u:%g' "$COMPOSE_DIR" 2>/dev/null || stat -f '%u:%g' "$COMPOSE_DIR")" "$LOCK_DIR" 2>/dev/null || true
  [[ -n "${1:-}" ]] || trap 'if own_lock "$$"; then rm -rf "$LOCK_DIR"; fi' EXIT
}

# rollback.sh goes back to the last line here: the release that ran. Not IMAGE_TAG as such: a rolling tag (slim,
# latest) would not go back, and after a failed upgrade a release tag can already name the release not yet running.
record_history() { # args: running release, IMAGE_TAG
  local prev
  case "$2" in
    slim|*-slim) prev="$1-slim" ;;
    latest|'') prev="$1" ;;
    *) if [[ "$2" =~ $RELEASE_RE ]]; then prev="$1"; else prev="$2"; fi ;;
  esac
  if [[ "$(tail -1 "$HISTORY_FILE" 2>/dev/null | cut -d' ' -f2 || true)" != "$prev" ]]; then
    printf '%s %s\n' "$(now)" "$prev" >>"$HISTORY_FILE"
  fi
}

handle() {
  local v current tag target hb rc
  [[ -d "$INBOX" && -d "$OUTBOX" ]] || return 0
  sleep "$SETTLE_SECS"
  # Another upgrade is running: its report stays, and the request waits in the inbox for the next run.
  lock || return 0
  if ! v="$(take_request)"; then clear_inbox; return 0; fi
  clear_inbox
  [[ "$v" =~ $RELEASE_RE ]] || { report refused "" not-a-release; return 0; }
  # Reported before the checks below (GitHub can be slow), so the app always has the request or a report to follow.
  report running "$v" ""
  # A local build upgrades by rebuilding this checkout, which is not the published release.
  [[ "$(env_val IMAGE_SOURCE)" != local ]] || { report refused "$v" local-build; return 0; }
  current="$(running_version)"
  [[ "$current" =~ $RELEASE_RE ]] || { report refused "$v" unknown-current; return 0; }
  newer "$v" "$current" || { report refused "$v" not-newer; return 0; }
  published "$v" || { report refused "$v" not-published; return 0; }
  tag="$(env_val IMAGE_TAG)"
  case "$tag" in slim|*-slim) target="$v-slim" ;; *) target="$v" ;; esac
  record_history "$current" "$tag"
  printf '\n== %s upgrade %s -> %s ==\n' "$(now)" "$current" "$target" >>"$LOG_FILE"
  # A fresh "running" every few minutes: the app reads a report that stops being renewed as a run that died.
  ( while sleep "$HEARTBEAT_SECS"; do report running "$v" ""; done ) &
  hb=$!
  # install.sh sets the watcher up again at its end; PIPESHUB_UPDATER_RUN keeps it from restarting this very job,
  # makes it exit non-zero when the app does not come up healthy, and stops it where it would ask before going on.
  if (cd "$COMPOSE_DIR" && load_settings && PIPESHUB_UPDATER_RUN=1 ./install.sh --upgrade --version "$target" --yes) \
      </dev/null >>"$LOG_FILE" 2>&1; then rc=0; else rc=1; fi
  kill "$hb" 2>/dev/null || true
  wait "$hb" 2>/dev/null || true
  if (( rc != 0 )); then
    report failed "$v" upgrade-failed
  elif [[ "$(running_version)" != "$v" ]]; then
    report failed "$v" not-running
  else
    report succeeded "$v" ""
  fi
}

# Exports the saved settings, each a plain KEY=value line with a key from SETTINGS_KEYS; nothing is evaluated.
load_settings() {
  local k v
  [[ -f "$SETTINGS_FILE" ]] || return 0
  while IFS='=' read -r k v; do
    case " $SETTINGS_KEYS " in *" $k "*) export "$k=$v" ;; esac
  done <"$SETTINGS_FILE"
}

# Each key keeps its saved value unless this run sets it: a later install.sh run without the variable (every
# healthy start sets the helper up again) must not drop PIPESHUB_IMAGE_VERIFY=require back to the default.
save_settings() {
  local k v tmp
  tmp="$(mktemp "$COMPOSE_DIR/.pipeshub-updater.env.XXXXXX")"
  chmod 600 "$tmp"
  for k in $SETTINGS_KEYS; do
    # Unset keeps what was saved; set, even to empty (back to install.sh's default), replaces it.
    if [[ -n "${!k+x}" ]]; then v="${!k}"; else v="$(grep -E "^${k}=" "$SETTINGS_FILE" 2>/dev/null | tail -1 | cut -d= -f2- || true)"; fi
    # A value on more than one line is not saved (and install.sh falls back to its default for it).
    if [[ -n "$v" && "$v" != *$'\n'* ]]; then printf '%s=%s\n' "$k" "$v" >>"$tmp"; fi
  done
  mv -f "$tmp" "$SETTINGS_FILE"
}

# The first path under the install folder (but not the app's inbox and outbox), or a folder above it, that every
# user can write (a sticky folder such as /tmp aside). The root helper runs files from here unattended.
world_writable() {
  local d="$COMPOSE_DIR"
  find "$COMPOSE_DIR" \( -path "$INBOX" -o -path "$OUTBOX" \) -prune -o -perm -0002 ! -type l -print 2>/dev/null | sed -n 1p
  while [[ "$d" != / ]]; do
    d="$(dirname "$d")"
    find "$d" -maxdepth 0 -perm -0002 ! -perm -1000 -print 2>/dev/null
  done | sed -n 1p
}

skip() { # args: why -> no watcher (one set up earlier is removed); the app shows the upgrade command instead
  remove_watcher >/dev/null 2>&1 || true
  echo "One-click upgrades are not set up: $1. The update notice shows the upgrade command instead."
  exit 0
}

systemd_units() { # args: path|service -> the unit file
  if [[ "$1" == path ]]; then
    printf '%s\n' "[Unit]" "Description=Watch for a PipesHub one-click upgrade request in ${INBOX}" "" \
      "[Path]" "PathExists=${INBOX}/request" "Unit=${UNIT}.service" "" "[Install]" "WantedBy=multi-user.target"
  else
    # No time limit, as under launchd: install.sh gives each slow step its own deadline (a Qdrant storage step waits
    # up to QDRANT_STEP_READY_SECS, and a walk can take several), and stopping it partway is worse than waiting.
    printf '%s\n' "[Unit]" "Description=PipesHub one-click upgrade for ${COMPOSE_DIR}" "" \
      "[Service]" "Type=oneshot" "User=root" "ExecStart=/bin/bash ${SCRIPT_PATH}" "TimeoutStartSec=infinity"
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
  local os="${PIPESHUB_UPDATER_OS:-$(uname -s)}" ww
  mkdir -p "$INBOX" "$OUTBOX"
  chmod 755 "$OUTBOX"
  [[ "$(env_val IMAGE_SOURCE)" != local ]] || skip "this install builds the app from source; upgrade it by updating the checkout"
  # Run by an upgrade this watcher started: reloading it now would stop that upgrade (launchd kills the job).
  if [[ "${PIPESHUB_UPDATER_RUN:-}" == 1 ]]; then write_outbox helper.json '{"protocol":1}'; return 0; fi
  # Set up only where the app can tell its own release (and so offers upgrades) and this helper can check it.
  [[ "$(running_version)" =~ $RELEASE_RE ]] \
    || skip "the running app image does not say which release it is (no version label, and a tag such as slim or latest)"
  # Unit files and plists name these paths as they are: no spaces, quotes or systemd specifiers.
  # shortcut: install folders with other characters get the copy-paste command; quote them when someone needs it.
  [[ "$SCRIPT_PATH" =~ ^[A-Za-z0-9._/-]+$ ]] || skip "the install folder's path has characters the watcher cannot name"
  case "$os" in
    Linux)
      grep -qi microsoft /proc/version 2>/dev/null && skip "Windows (WSL) is not supported yet"
      [[ -d "${PIPESHUB_SYSTEMD_RUNTIME:-/run/systemd/system}" ]] || skip "this Linux host does not run systemd"
      [[ "$(id -u)" == 0 ]] || skip "setting up the watcher needs root (run install.sh with sudo)"
      # It runs files from here as root later, unattended: nothing here, or above here, may be writable by every user.
      ww="$(world_writable)"
      [[ -z "$ww" ]] || skip "$ww is writable by every user, and the watcher would run files from here as root; chmod o-w it first"
      save_settings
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
      save_settings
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
  rm -f "$OUTBOX/helper.json" "$SETTINGS_FILE"
  # A request left waiting is dropped too, so turning the helper back on never acts on an old click.
  clear_inbox
  rm -rf "$INBOX/request"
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
    # install.sh --uninstall: takes the lock for itself (pid), so no upgrade starts while it removes the stack; 1 while
    # an upgrade holds it. The lock outlives the call and goes stale once that pid exits.
    --hold) [[ "${2:-}" =~ ^[0-9]+$ ]] && lock "$2" ;;
    '') handle ;;
    *) echo "usage: $0 [--install|--remove|--hold PID]" >&2; exit 2 ;;
  esac
}

# Sourced by its test for the unit and plist text; run, it does its job.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then main "$@"; fi

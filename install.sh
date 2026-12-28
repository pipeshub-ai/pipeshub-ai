#!/usr/bin/env bash
# ==============================================================================
# PipesHub AI — one-command installer entrypoint
# ==============================================================================
# Two supported ways to run it:
#
#   1. From a cloned repository (developers / contributors):
#        ./install.sh [OPTIONS]
#
#   2. Standalone, without cloning (fastest for trying PipesHub):
#        curl -fsSL https://get.pipeshub.com/install | bash
#
# This wrapper deliberately contains no install logic of its own. The real
# installer lives at deployment/docker-compose/install.sh. This file only
# decides WHERE the deployment files come from:
#   - repo mode:        delegate to the in-tree installer.
#   - standalone mode:  download docker-compose.yml + the installer for a pinned
#                       release into ./pipeshub (override with PIPESHUB_DIR) and
#                       run them from there.
#
# Standalone mode installs prebuilt images only. Building from source (--build)
# requires a full git clone, so use option 1 for that.
#
# Optional environment overrides (standalone mode):
#   PIPESHUB_REF   branch, tag, or commit SHA to install (default: the latest release; if that cannot be read the run
#                  stops, and main is used only when you name it here)
#   PIPESHUB_DIR   directory to download deployment files into (default: ./pipeshub)
#
# Run again in a directory that already has an install, it starts the files that are there and changes no version.
# With --upgrade or --version it downloads that release's files first and keeps the ones it replaces in
# .pipeshub-releases/ for ./rollback.sh.
# ==============================================================================
set -euo pipefail

# bash 3.2 (macOS) can end a script with status 0 on an unset variable or a broken line once an EXIT trap is set, so 0
# counts only when the run got to a place that says it finished. Cleanup goes in _AT_EXIT, which may read $st.
_FINISHED=false
_AT_EXIT=""
exit() { local st="${1-$?}"; [[ "$st" != 0 ]] || _FINISHED=true; builtin exit "$st"; }
on_exit() {
  local st=$?
  trap - EXIT
  if (( st == 0 )) && ! $_FINISHED; then
    printf '✗ This stopped before it finished, so what it was asked to do is not done. See the message above.\n' >&2
    st=1
  fi
  [[ -z "$_AT_EXIT" ]] || eval "$_AT_EXIT"
  builtin exit "$st"
}
trap on_exit EXIT

REPO="pipeshub-ai/pipeshub-ai"
RAW_BASE="https://raw.githubusercontent.com"
API_BASE="https://api.github.com"
INNER_SUBPATH="deployment/docker-compose"

if [ -t 1 ]; then C_CYAN=$'\033[36m'; C_RED=$'\033[31m'; C_RESET=$'\033[0m'; else C_CYAN=""; C_RED=""; C_RESET=""; fi
note() { printf "%s>%s %s\n" "$C_CYAN" "$C_RESET" "$*"; }
err()  { printf "%sError:%s %s\n" "$C_RED" "$C_RESET" "$*" >&2; exit 1; }

# When invoked as `curl ... | bash`, BASH_SOURCE[0] is the shell name (or empty)
# and points to no real file, so we cannot resolve a script directory — that is
# the signal we are running standalone rather than from a checkout.
SELF_SRC="${BASH_SOURCE[0]:-}"
SELF_DIR=""
if [[ -n "$SELF_SRC" && "$SELF_SRC" != "bash" && "$SELF_SRC" != "sh" && -f "$SELF_SRC" ]]; then
  SELF_DIR="$(cd "$(dirname "$SELF_SRC")" && pwd)"
fi

# ── Repo mode ─────────────────────────────────────────────────────────────────
# This file is at the root of a checkout and the real installer is present.
if [[ -n "$SELF_DIR" && -f "$SELF_DIR/$INNER_SUBPATH/install.sh" ]]; then
  exec bash "$SELF_DIR/$INNER_SUBPATH/install.sh" "$@"
fi

# ── Standalone mode ───────────────────────────────────────────────────────────
DEST="${PIPESHUB_DIR:-$PWD/pipeshub}"

die() { err "$@"; }
# ── Replacing an install's files ──────────────────────────────────────────────
# The same in install.sh, rollback.sh and the one-line installer (the day-2 test compares them). Before the first file
# changes, the old set is copied aside and .pipeshub-swap records what is about to change; it goes once the outcome is
# settled. A run that finds it was cut off, so it puts the old files back unless the new version had started.
release_upgrade_lock() { # args: install-folder -> gives back the lock if this process holds it
  local lock="$1/.pipeshub-upgrade.lock"
  [[ "$(sed -n 1p "$lock/owner" 2>/dev/null)" != "$$" ]] || rm -rf "${lock:?}"
}

die_locked() { # args: install-folder [message while the owner runs]
  local lock="$1/.pipeshub-upgrade.lock" owner
  owner="$(sed -n 1p "$lock/owner" 2>/dev/null)" || owner=""
  if [[ "$owner" =~ ^[0-9]+$ ]] && ps -p "$owner" >/dev/null 2>&1; then
    die "${2:-An upgrade, backup or restore is running in $1 (.pipeshub-upgrade.lock). Run this again once it has finished. Nothing was changed.}"
  fi
  die "${lock} was left behind by a run that no longer exists, and cannot be taken over (a run with sudo can leave it owned by root). If no upgrade, backup or restore is running, remove it and run this again: sudo rm -rf '${lock}'  Nothing was changed."
}

# Writes a file of secrets from stdin: beside it first, mode 600, then renamed over it, so a full disk or a stop leaves
# the old content whole. A link stays a link: the file it points at is replaced. args: file
write_env_file() {
  local dest="$1" link hops=0 tmp
  while [[ -L "$dest" ]]; do
    hops=$((hops + 1)); (( hops <= 40 )) || return 1
    link="$(readlink "$dest")" || return 1
    [[ "$link" == /* ]] || link="$(dirname "$dest")/$link"
    dest="$link"
  done
  tmp="$(mktemp "${dest}.tmp.XXXXXX")" || return 1
  # The owner is kept when this runs as root on a user's file, before anything is in the new one.
  [[ ! -f "$dest" || "$(id -u)" != 0 ]] \
    || chown "$(stat -c '%u:%g' "$dest" 2>/dev/null || stat -f '%u:%g' "$dest")" "$tmp" 2>/dev/null || true
  if chmod 600 "$tmp" && cat >"$tmp" && mv -f "$tmp" "$dest"; then
    return 0
  fi
  rm -f "${tmp:?}"
  return 1
}

version_tag() { # args: .env -> the release or channel it names
  { sed -n 's/^IMAGE_TAG=//p' "$1" 2>/dev/null || true; } | tail -1 | tr -d '\r\042\047'
}
saved_line() { # args: .env key -> the line that sets it, as written ("" when none does)
  { grep "^${2}=" "$1" 2>/dev/null || true; } | tail -1
}
# Puts the image digests back as they were: a pin names one release, so it goes back with the files and the tag of a
# run that started nothing. args: .env app-line sandbox-line (as saved_line printed them)
put_pins_back() {
  local env="$1" key line tmp
  [[ -f "$env" ]] || return 0
  for key in PIPESHUB_APP_PINNED PIPESHUB_SANDBOX_PINNED; do
    line="$2"; shift
    [[ "$(saved_line "$env" "$key")" != "$line" ]] || continue
    # Written beside first: piped straight into .env, an awk that stops part way would leave .env cut short.
    tmp="$(mktemp)" || return 1
    LINE="$line" awk -v key="${key}=" '
      index($0, key) == 1 { if (!done && ENVIRON["LINE"] != "") print ENVIRON["LINE"]; done = 1; next }
      { print }
      END { if (!done && ENVIRON["LINE"] != "") print ENVIRON["LINE"] }' "$env" >"$tmp" \
      && write_env_file "$env" <"$tmp" || { rm -f "${tmp:?}"; return 1; }
    rm -f "${tmp:?}"
  done
}
# The one folder name a release's files are kept under. A branch has "/" in its name, and nothing here may name the
# folder itself or the one above it.
kept_name() { # args: release or ref
  local name="${1//\//_}"
  case "$name" in ""|.|..) name=previous ;; esac
  printf '%s' "$name"
}

# The files about to be replaced, copied aside whole before the first of them changes: built beside the set's name and
# renamed into place, so a copy that is cut off is never taken for a set.
keep_release() { # args: kept-folder install-folder file...
  local to="$1" dir="$2" file new="${1}.new"; shift 2
  rm -rf "${new:?}" && mkdir -p "$new" || return 1
  for file in "$@" .pipeshub-files.cksum; do
    [[ -f "$dir/$file" ]] || continue
    { mkdir -p "$(dirname "$new/$file")" && cp -p "$dir/$file" "$new/$file"; } || { rm -rf "${new:?}"; return 1; }
  done
  rm -rf "${to:?}" && mv "$new" "$to"
}

# Removes a file that an upgrade being undone had added. Not the helper: only it takes over a lock that a dead run left,
# and releases up to 1.3.0 do not ship one.
remove_added_file() { # args: install-folder file
  [[ "$2" == scripts/pipeshub-updater.sh ]] || rm -f "${1:?}/$2"
}

# args: pid -> when it started, or "" (as the upgrade lock records it).
proc_started() {
  local at
  at="$(LC_ALL=C TZ=UTC ps -o lstart= -p "$1" 2>/dev/null | tr -s ' ' || true)"
  # A ps without these options (busybox): the start time the kernel keeps.
  [[ -n "$at" ]] || at="$(sed 's/.*) //' "/proc/$1/stat" 2>/dev/null | cut -d' ' -f20 || true)"
  printf '%s' "$at"
}
# True while the run that is replacing these files still runs: its swap is not a cut one, whoever looks.
swap_is_live() { # args: install-folder
  local pid since
  pid="$(sed -n 's/^owner=//p' "$1/.pipeshub-swap" 2>/dev/null || true)"
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  since="$(sed -n 's/^owner_since=//p' "$1/.pipeshub-swap")"
  if [[ -n "$since" ]]; then [[ "$(proc_started "$pid")" == "$since" ]]; else kill -0 "$pid" 2>/dev/null || [[ -d "/proc/$pid" ]]; fi
}
# args: install-folder old-release kept-folder-name started-mark-name env-backup-name-or-empty file...
begin_swap() {
  local dir="$1" old="$2" keep="$3" mark="$4" env="$5" journal="$1/.pipeshub-swap"; shift 5
  { printf 'old=%s\nkeep=%s\nmark=%s\nenv=%s\nwas=%s\n' "$old" "$keep" "$mark" "$env" "$(version_tag "$dir/.env")"
    printf 'app_pin=%s\nsandbox_pin=%s\n' "$(saved_line "$dir/.env" PIPESHUB_APP_PINNED)" "$(saved_line "$dir/.env" PIPESHUB_SANDBOX_PINNED)"
    printf 'owner=%s\nowner_since=%s\n' "$$" "$(proc_started "$$")"
    [[ $# -eq 0 ]] || printf 'file=%s\n' "$@"; } >"$journal.new" && mv -f "$journal.new" "$journal"
}

# 0 when a replacement that was cut off has been undone. The new files stay when the new version had started, or .env
# already names it; otherwise the old files and image digests come back. A rollback that was cut off before starting is
# undone with its whole .env.
finish_cut_swap() { # args: install-folder
  local dir="$1" journal="$1/.pipeshub-swap" line key val old="" keep="" mark="" env="" was="" app_pin="" sandbox_pin=""
  local file from bad=false
  local -a files=()
  [[ -f "$journal" ]] || return 1
  ! swap_is_live "$dir" || return 1
  while IFS= read -r line; do
    key="${line%%=*}"; val="${line#*=}"
    case "$key" in
      old) old="$val" ;; keep) keep="$val" ;; mark) mark="$val" ;; env) env="$val" ;; was) was="$val" ;; file) files+=("$val") ;;
      app_pin) app_pin="$val" ;; sandbox_pin) sandbox_pin="$val" ;;
    esac
  done <"$journal"
  # old is a release or a branch and is only ever written into the marker; every other value is a path in this folder.
  [[ -n "$old" && -n "$mark" ]] || bad=true
  for val in "$keep" "$mark" "$env"; do
    case "$val" in */*|.|..) bad=true ;; esac
  done
  for file in ${files[@]+"${files[@]}"}; do
    case "/$file/" in //*|*/../*) bad=true ;; esac
  done
  ! $bad || die "${journal} is damaged, so the files here may be of two releases. Copy one release's deployment/docker-compose files here, then remove it."
  if [[ ! -e "$dir/$mark" ]] && { [[ -n "$env" ]] || [[ "$(version_tag "$dir/.env")" == "$was" ]]; }; then
    from="$dir/.pipeshub-releases/$keep"
    [[ ${#files[@]} -eq 0 || ( -n "$keep" && -d "$from" ) ]] \
      || die "An upgrade was cut off and the files it replaced are not in ${from}. Copy one release's files here, then remove ${journal}."
    if [[ -n "$env" && -f "$dir/$env" ]]; then
      write_env_file "$dir/.env" <"$dir/$env" || die "Could not put ${dir}/.env back; the earlier one is ${dir}/${env}."
    elif [[ -z "$env" ]]; then
      put_pins_back "$dir/.env" "$app_pin" "$sandbox_pin" || die "Could not put the image digests back in ${dir}/.env."
    fi
    for file in ${files[@]+"${files[@]}"}; do
      if [[ -f "$from/$file" ]]; then
        cp -p "$from/$file" "$dir/$file.pipeshub-new" && mv -f "$dir/$file.pipeshub-new" "$dir/$file"
      else
        remove_added_file "$dir" "$file"
      fi || die "Could not put ${dir}/${file} back; it is in ${from}."
    done
    if [[ ${#files[@]} -gt 0 ]]; then
      [[ ! -f "$from/.pipeshub-files.cksum" ]] || cp -p "$from/.pipeshub-files.cksum" "$dir/" || true
      if [[ "$old" == previous ]]; then rm -f "$dir/.pipeshub-release"; else printf '%s\n' "$old" >"$dir/.pipeshub-release"; fi
    fi
    rm -f "$journal"
    return 0
  fi
  rm -f "$journal" "${dir:?}/$mark"
  return 1
}
# ── end of the shared part ────────────────────────────────────────────────────

take_upgrade_lock() {
  local rc=2
  [[ "$(sed -n 1p "$DEST/.pipeshub-upgrade.lock/owner" 2>/dev/null)" != "$$" ]] || return 0
  # Given back on any exit, when this process is the one that holds it.
  _AT_EXIT='release_upgrade_lock "$DEST"'
  if [[ -f "$DEST/scripts/pipeshub-updater.sh" ]]; then rc=0; bash "$DEST/scripts/pipeshub-updater.sh" --hold "$$" || rc=$?; fi
  (( rc != 0 )) || return 0
  # 1 is "held". A helper that is missing or cannot run must not stop the run that replaces it, unless a lock is there.
  if (( rc != 1 )) && [[ ! -d "$DEST/.pipeshub-upgrade.lock" ]]; then return 0; fi
  die_locked "$DEST"
}
refuse_unfinished_restore() {
  [[ ! -e "$DEST/.restore-incomplete" ]] \
    || err "A restore did not finish in $DEST. Run scripts/pipeshub-backup.sh restore <backup> --overwrite there first. Nothing was changed."
}

# Stopping and removing go on whatever state the files are in.
_leaving=false
for _arg in "$@"; do case "$_arg" in --stop|--uninstall|--doctor|-h|--help) _leaving=true ;; esac; done
if ! $_leaving; then
  refuse_unfinished_restore
  if [[ -f "$DEST/.pipeshub-swap" ]]; then
    take_upgrade_lock
    ! finish_cut_swap "$DEST" || note "An upgrade was cut off; the files that were there before it are back."
  fi
fi

# The commands that only read an install never download one.
for _arg in "$@"; do
  case "$_arg" in
    --status|--logs|--support-bundle)
      if [[ ! -f "$DEST/.env" || ! -f "$DEST/install.sh" ]]; then
        [[ "$_arg" != --status ]] || { case " $* " in *" --json "*) echo '{"installed":false}' ;; *) echo "PipesHub is not installed in $DEST." ;; esac; exit 3; }
        err "PipesHub is not installed in $DEST."
      fi
      export PIPESHUB_NO_PULL="${PIPESHUB_NO_PULL:-1}"
      exec bash "$DEST/install.sh" "$@" ;;
  esac
done

note "PipesHub standalone installer (no local repository detected)."

for _arg in "$@"; do
  if [[ "$_arg" == "--build" ]]; then
    err "Standalone install cannot build from source (the checkout is not present). Clone the repository and run ./install.sh --build."
  fi
done
case "${PIPESHUB_IMAGE_SOURCE:-}" in
  local) err "Standalone install cannot use PIPESHUB_IMAGE_SOURCE=local. Clone the repository and run ./install.sh --build." ;;
esac

if command -v curl >/dev/null 2>&1; then
  dl()    { curl -fsSL "$1" -o "$2"; }
  fetch() { curl -fsSL "$1"; }
elif command -v wget >/dev/null 2>&1; then
  dl()    { wget -qO "$2" "$1"; }
  fetch() { wget -qO- "$1"; }
else
  err "Need either curl or wget to download PipesHub. Install one and re-run."
fi

_upgrade=false
_version="${PIPESHUB_VERSION:-}"
_prev_arg=""
for _arg in "$@"; do
  [[ "$_arg" != --upgrade ]] || _upgrade=true
  [[ "$_prev_arg" != --version ]] || _version="$_arg"
  _prev_arg="$_arg"
done
# v1.2.3, as releases are tagged, names the image 1.2.3.
[[ ! "$_version" =~ ^v[0-9]+\.[0-9]+\.[0-9]+(-slim)?$ ]] || _version="${_version#v}"

saved_image_tag() { # -> IMAGE_TAG in the install's .env, unquoted
  sed -n 's/^IMAGE_TAG=//p' "$DEST/.env" 2>/dev/null | tail -1 | tr -d "\r\042\047" || true
}

run_installer() { # args: the installer's arguments
  # Reconnect stdin to the terminal so the installer's interactive prompts work
  # even though our own stdin is the piped script body (curl | bash). Probe that
  # /dev/tty is actually openable (it isn't in CI or a detached pipe, where the
  # device node exists but has no controlling terminal); otherwise pass stdin
  # through unchanged so callers can still drive it with --yes / env vars.
  if (exec </dev/tty) 2>/dev/null; then
    exec bash "$DEST/install.sh" "$@" </dev/tty
  elif [[ -z "$SELF_DIR" ]]; then
    # curl | bash: stdin is this script, and a question would take its next line for the answer.
    exec bash "$DEST/install.sh" "$@" </dev/null
  else
    exec bash "$DEST/install.sh" "$@"
  fi
}

# An existing install, and nothing asked that changes its version: its own files run, and no newer image is pulled
# (an installer from an earlier release re-pulls a rolling tag unless told not to).
if [[ -f "$DEST/.env" && -f "$DEST/install.sh" && -f "$DEST/docker-compose.yml" \
      && "$_upgrade" == false && -z "$_version" && -z "${PIPESHUB_REF:-}" ]]; then
  note "PipesHub is already installed in $DEST; running it as it is."
  note "To upgrade, run this again with: --upgrade --version X.Y.Z"
  export PIPESHUB_NO_PULL="${PIPESHUB_NO_PULL:-1}"
  run_installer "$@"
fi

# The command that runs this again as root, with the settings the user gave: sudo drops the environment. A secret is
# named for them to pass again, never printed.
sudo_command() { # args: the installer's arguments
  local name set="" secret="" arg args=""
  for name in $(compgen -e | grep '^PIPESHUB_' | sort); do
    case "$name" in
      *PASSWORD*|*SECRET*|*TOKEN*|*KEY*|*CREDENTIAL*) secret+=" $name" ;;
      *) if [[ "${!name}" == *://*@* ]]; then secret+=" $name"; else set+=" $name=$(printf '%q' "${!name}")"; fi ;;
    esac
  done
  for arg in "$@"; do args+=" $(printf '%q' "$arg")"; done
  printf 'curl -fsSL https://get.pipeshub.com/install | sudo%s bash -s --%s' "${set:+ env$set}" "$args"
  [[ -z "$secret" ]] || printf '  (not shown, add it after "sudo env" as you set it:%s)' "$secret"
}

# An unreadable .env hides which release runs, so no file is replaced on a guess.
[[ ! -e "$DEST/.env" || -r "$DEST/.env" ]] \
  || err "Cannot read $DEST/.env (a run with sudo leaves it owned by root). Nothing was changed. Run this with sudo: $(sudo_command "$@")"

latest_release() {
  fetch "$API_BASE/repos/$REPO/releases/latest" 2>/dev/null \
    | awk -F'"' '/"tag_name"/ && !n++ { print $4 }' || true
}

# Resolve the ref to install: explicit override wins; on an existing install, the release of the image this run will
# start; otherwise the latest published release. Never a branch nobody asked for.
REF="${PIPESHUB_REF:-}"
if [[ -z "$REF" && -f "$DEST/.env" ]]; then
  _target="${_version:-$(saved_image_tag)}"
  if [[ "${_target%-slim}" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then REF="v${_target%-slim}"; fi
fi
if [[ -z "$REF" ]]; then
  REF="$(latest_release)"
  [[ -n "$REF" ]] || err "Could not read the latest release from GitHub (no network, or its limit of 60 requests an hour from one address). Nothing was changed. Name the release and run again, for example: curl -fsSL https://get.pipeshub.com/install | PIPESHUB_REF=vX.Y.Z bash   (releases: https://github.com/$REPO/releases)"
  note "Using latest GitHub release: $REF"
fi
note "Installing from ref: $REF"

mkdir -p "$DEST" || err "Cannot create install directory: $DEST"
note "Downloading deployment files into: $DEST"

# Files of an install are replaced only while no backup, restore or upgrade is using them (the lock the installer, the
# one-click helper and pipeshub-backup.sh share; the installer started below finds it held by its parent).
if [[ -f "$DEST/.env" ]]; then
  take_upgrade_lock
  # Looked at with the lock held: a restore that began meanwhile cannot be missed.
  refuse_unfinished_restore
fi

# Everything is downloaded and checked here first, and moved into place only once all of it is good. A refusal thus
# leaves a running install as it was: its host watcher runs scripts/pipeshub-updater.sh from $DEST on every request.
# Inside $DEST, so that each move is a rename and a script being read is never rewritten under its reader.
_stage="$(mktemp -d "$DEST/.download.XXXXXX")" || err "Cannot write to $DEST"
_AT_EXIT='rm -rf "$_stage"; release_upgrade_lock "$DEST"'
_staged=()
stage() { # args: path below the compose directory, what needs it (for the error)
  mkdir -p "$_stage/$(dirname "$1")" || err "Cannot create $_stage/$(dirname "$1")"
  dl "$base_url/$1" "$_stage/$1" \
    || err "Failed to download $1$2 (ref: $REF). Set PIPESHUB_REF to a valid tag/branch and retry."
  _staged+=("$1")
}

base_url="$RAW_BASE/$REPO/$REF/$INNER_SUBPATH"
stage docker-compose.yml ""
stage install.sh ""
# A copy of semver_gte in deployment/docker-compose/install.sh (installer_test.sh checks that both agree): 0 if the version
# is at least the minimum, 1 if older, 2 if it has no leading number.
semver_gte() {
  local a="${1#v}" b="${2#v}" i x y
  local -a av bv
  a="${a%%[!0-9.]*}"; b="${b%%[!0-9.]*}"
  [[ "$a" == [0-9]* ]] || return 2
  IFS=. read -r -a av <<<"$a"; IFS=. read -r -a bv <<<"$b"
  for i in 0 1 2; do
    x="${av[i]:-0}"; y="${bv[i]:-0}"
    if ((10#$x != 10#$y)); then ((10#$x > 10#$y)); return; fi
  done
}
# The installer of $REF refuses a Compose older than its MIN_COMPOSE, which cannot read its docker-compose.yml. Refuse here
# too, before a running install's files are replaced by ones this host cannot start. No version read: the installer decides.
_min_compose="$(sed -n 's/^MIN_COMPOSE="\(.*\)"$/\1/p' "$_stage/install.sh")"
# Where this user cannot reach the Docker socket, the installer runs itself again under sudo (the same test, at the top of
# deployment/docker-compose/install.sh), and root may find another Compose plugin than this user's: read the one it will run.
_docker=(docker)
if [[ $EUID -ne 0 ]] && command -v docker >/dev/null 2>&1 && [[ -S /var/run/docker.sock ]] && ! docker info >/dev/null 2>&1 \
   && command -v sudo >/dev/null 2>&1; then
  _docker=(sudo docker)
fi
# stdin is this script under curl | bash, so the command must not read it
_compose_version="$("${_docker[@]}" compose version --short </dev/null 2>/dev/null || true)"
_compose_rc=0
[[ -z "$_min_compose" ]] || semver_gte "$_compose_version" "$_min_compose" || _compose_rc=$?
if [[ "$_compose_rc" -eq 1 ]]; then
  _compose_old="Docker Compose ${_compose_version#v} cannot read the docker-compose.yml of $REF: $_min_compose or later is required."
  _compose_fix="Update Docker Desktop, or upgrade the Compose plugin: https://docs.docker.com/compose/install/linux/"
  # --stop and --uninstall start nothing, and the installer only warns for them: --uninstall must still take the one-click
  # upgrade helper away. Every other run would start the stack from files this Compose cannot read.
  _teardown=false
  for _arg in "$@"; do case "$_arg" in --stop|--uninstall) _teardown=true ;; esac; done
  $_teardown || err "$_compose_old No file in $DEST was replaced. $_compose_fix"
  note "Warning: $_compose_old $_compose_fix"
fi
# Files beside docker-compose.yml that Compose reads when it creates a container (Qdrant's seccomp profile, Neo4j's wrapper), as the
# compose file of $REF names them: this script runs from main, and a release before the profile names none.
# (``compose_download_files`` is read by deployment/docker-compose/tests/published_hub_smoke.sh, which stages exactly this set.)
compose_download_files() { # args: the compose file -> the paths beside it to download, one per line
  { grep -oE 'seccomp=\./[A-Za-z0-9_./-]+' "$1" | sed 's|^seccomp=\./||'
    # Neo4j's memory wrapper, which docker-compose.yml bind-mounts as the container's entrypoint (a missing source is created as a directory).
    grep -oE '^[[:space:]]*-[[:space:]]+\./neo4j/[A-Za-z0-9_./-]+:' "$1" | sed -E 's|^[[:space:]]*-[[:space:]]+\./||; s|:$||'
  } | sort -u
}
while IFS= read -r _file; do
  [[ -n "$_file" ]] || continue
  stage "$_file" ", which docker-compose.yml needs"
  # A downloaded file has no execute bit, and the Neo4j container runs its wrapper directly as its entrypoint.
  case "$_file" in neo4j/*) chmod +x "$_stage/$_file" || err "Cannot make $_file executable" ;; esac
done < <(compose_download_files "$_stage/docker-compose.yml")
# Helper scripts the installer of $REF runs from its scripts/ directory (the local model's download for --ai-mode cpu),
# from the same ref; a release whose installer names none downloads none.
installer_download_files() { # args: the installer -> the scripts it runs beside it, one per line
  grep -oE '/scripts/[A-Za-z0-9_.-]+\.sh' "$1" | sed 's|^/||' | sort -u
}
# Every copy of each helper that a release or an earlier main commit shipped, as "path sha256" (append a line when a
# helper changes; never remove one, since an installer from that release or commit, PIPESHUB_REF included, downloads
# its own copy). The installer runs a helper (the model download checks the model's checksum), so a downloaded helper
# that is none of these is never put in $DEST or run.
HELPER_SHA256S="
scripts/local-ai-model.sh 6a060f21fb1b9a6b47a41f0010b06a099b0c7fe66eef74cce219b8bdcd713b82
scripts/local-ai-model.sh 43658905de27380bf9055a63adbee996f2f0848169c6e9fffe03cd347258fd23
scripts/local-ai-model.sh 42bc9aa5e0815fffcf825f129d08938ad6f3eba4b8181da495a69bdbc4d45ab2
scripts/local-ai-model.sh 24fac88a3fcb5f3958499fb220c16c39fb31464a0efc931f601134b6db6d95db
scripts/local-ai-model.sh 90af47570c9a73edb1b5db794f47dc83f25439db01e564f321b3c63700756144
scripts/pipeshub-updater.sh 3a5a7fe5b01056a688360759765db65acb0789506f4255b219e66abb1de6849e
scripts/pipeshub-updater.sh 1f771114c3448f6ce36422dbedaa588a0e7b5a354fcb57ada2a231fe15379274
scripts/pipeshub-updater.sh adec3c682c6b85992fc4aec19a13c4b3c59477cd18774a8d38b05d4f8916e154
scripts/pipeshub-updater.sh e0b59bc86179c693d3f049e9d5cbe65d8812cb636f65ff50ecd62af8d89ac87d
scripts/pipeshub-updater.sh 01bd1c39616a5c23f29cc95d9cd40f5b11f2feb3ea8f3d0b0dfd13738adaa628
"
sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1
  elif command -v shasum >/dev/null 2>&1; then shasum -a 256 "$1" | cut -d' ' -f1
  else return 1; fi
}
while IFS= read -r _file; do
  [[ -n "$_file" ]] || continue
  stage "$_file" ", which install.sh needs"
  _sum="$(sha256_of "$_stage/$_file")" || err "Need sha256sum or shasum to check $_file before running it."
  [[ "$HELPER_SHA256S" == *$'\n'"$_file $_sum"$'\n'* ]] \
    || err "$_file from $REF is not a copy this script knows (sha256 $_sum), so it was not run. Install from a release, or from a checkout of the repository (./install.sh there)."
  chmod +x "$_stage/$_file"
done < <(installer_download_files "$_stage/install.sh")
chmod +x "$_stage/install.sh"
# rollback.sh goes with them; a ref from before it, or a failed download, leaves the one that is there.
if dl "$base_url/rollback.sh" "$_stage/rollback.sh"; then
  chmod +x "$_stage/rollback.sh"
  _staged+=("rollback.sh")
else
  rm -f "$_stage/rollback.sh"
  note "rollback.sh could not be downloaded for $REF."
fi
for _file in "${_staged[@]}"; do
  [[ -s "$_stage/$_file" ]] || err "$_file from $REF is empty; nothing was changed."
  case "$_file" in *.sh) bash -n "$_stage/$_file" || err "$_file from $REF is not a complete script; nothing was changed." ;; esac
done

# Whatever would stop a move is looked for before the first one, so the files are replaced together or not at all.
for _file in "${_staged[@]}"; do
  _dir="$(dirname "$DEST/$_file")"
  mkdir -p "$_dir" || err "Cannot create $_dir"
  [[ -w "$_dir" ]] || err "Cannot write to $_dir"
  # Compose creates a missing bind-mount source as a directory; mv would put the file inside it.
  [[ ! -d "$DEST/$_file" ]] || err "$DEST/$_file is a directory, but the install needs a file there. Remove it and re-run."
done
# The files these installers download, with their checksums as written, so that a file edited since is noticed.
FILES_MANIFEST=".pipeshub-files.cksum"
record_files() { # args: dir file... -> notes each file as it is now
  local dir="$1" file; shift
  for file in "$@"; do printf '%s\t%s\n' "$(cksum <"$dir/$file")" "$file"; done >"$dir/$FILES_MANIFEST"
}
# Copies every file that differs from what was written here aside, and says so. args: dir copy-folder file...
keep_edited_files() {
  local dir="$1" to="$2" file was; shift 2
  [[ -f "$dir/$FILES_MANIFEST" ]] || return 0
  for file in "$@"; do
    [[ -f "$dir/$file" ]] || continue
    was="$(awk -F'\t' -v f="$file" '$2 == f { print $1 }' "$dir/$FILES_MANIFEST")"
    [[ -n "$was" && "$was" != "$(cksum <"$dir/$file")" ]] || continue
    mkdir -p "$(dirname "$to/$file")" && cp -p "$dir/$file" "$to/$file" || return 1
    echo "! You edited $file. The release's copy replaces it; yours is kept as $to/$file."
  done
}

# A .env the new installer would refuse is refused before a file is replaced.
if [[ -f "$DEST/.env" ]] && grep -q PIPESHUB_CHECK_ENV "$_stage/install.sh"; then
  case " $* " in
    *" --stop "*|*" --uninstall "*|*" --doctor "*) ;;
    *) PIPESHUB_CHECK_ENV="$DEST/.env" bash "$_stage/install.sh" </dev/null || err "Nothing was changed." ;;
  esac
fi

# The set being replaced, kept under the release it came from, for ./rollback.sh.
_old="$(cat "$DEST/.pipeshub-release" 2>/dev/null || true)"
if [[ -z "$_old" ]]; then
  _old="$(saved_image_tag)"
  if [[ "${_old%-slim}" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then _old="v${_old%-slim}"; else _old=previous; fi
fi
_keep="$DEST/.pipeshub-releases/$(kept_name "$_old")"
_replacing=false
_mark="$DEST/.pipeshub-started.$$"
if [[ -f "$DEST/install.sh" ]]; then
  _replacing=true
  keep_release "$_keep" "$DEST" "${_staged[@]}" || err "Cannot keep a copy of the files in $DEST; nothing was changed."
  keep_edited_files "$DEST" "$DEST/.pipeshub-releases/edited-$(date -u +%Y%m%dT%H%M%SZ)" "${_staged[@]}" \
    || err "Cannot keep a copy of your edited files; nothing was changed."
fi
# install.sh moves last: a swap cut off earlier leaves the installer that was there to run.
_ordered=()
for _file in "${_staged[@]}"; do [[ "$_file" == install.sh ]] || _ordered+=("$_file"); done
_staged=("${_ordered[@]}" install.sh)
if $_replacing; then
  rm -f "$_mark"
  begin_swap "$DEST" "$_old" "${_keep##*/}" "${_mark##*/}" "" "${_staged[@]}" || err "Cannot write to $DEST; nothing was changed."
fi
for _file in "${_staged[@]}"; do
  if ! mv -f "$_stage/$_file" "$DEST/$_file"; then
    ! $_replacing || cp -Rp "$_keep/." "$DEST/" || true
    err "Cannot replace $DEST/$_file; the files that were there are in $_keep."
  fi
done
printf '%s\n' "$REF" >"$DEST/.pipeshub-release"
record_files "$DEST" "${_staged[@]}" || note "Could not record the files' checksums."
rm -rf "$_stage"
_AT_EXIT='release_upgrade_lock "$DEST"'

# An installer from before these names does not say whether it started anything, or whether the app came up: Docker is
# asked instead. service_id, app_id and app_came_up are as in rollback.sh.
[[ "${_docker[0]}" != sudo ]] || docker() { "${_docker[@]}" "$@"; }
log() { note "$*"; }
HEALTH_WAIT="${PIPESHUB_ROLLBACK_WAIT_SECS:-600}"
[[ "$HEALTH_WAIT" =~ ^[0-9]{1,6}$ ]] || HEALTH_WAIT=600
HEALTH_WAIT=$((10#$HEALTH_WAIT))
APP_STATE=""
project_name() {
  local name="${PIPESHUB_PROJECT:-}" line
  if [[ -z "$name" ]]; then
    # As rollback.sh reads it: the quotes around it and a comment after it are not part of the name.
    line="$({ grep -E '^[[:space:]]*(export[[:space:]]+)?COMPOSE_PROJECT_NAME=' "$DEST/.env" 2>/dev/null || true; } \
      | tail -1 | tr -d '\r')"
    name="${line#*=}"
    case "$name" in
      \"*\"*) name="${name#\"}"; name="${name%%\"*}" ;;
      \'*\'*) name="${name#\'}"; name="${name%%\'*}" ;;
      *) name="${name%%[[:space:]]#*}"; name="${name%"${name##*[![:space:]]}"}" ;;
    esac
  fi
  printf '%s' "${name:-pipeshub-ai}"
}
service_id() { # args: service
  { docker ps -aq --filter "label=com.docker.compose.project=$(project_name)" \
      --filter "label=com.docker.compose.service=$1" --filter label=com.docker.compose.oneoff=False 2>/dev/null || true; } \
    | sed -n 1p
}
app_id() { service_id pipeshub-ai; }
app_came_up() {
  local until=$((SECONDS + HEALTH_WAIT)) id state health restarts said=false
  while true; do
    id="$(app_id)"; state=""; health=""; restarts=""
    [[ -z "$id" ]] || read -r state health restarts < <(docker inspect -f \
      '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} {{.RestartCount}}' "$id" 2>/dev/null) || true
    [[ "$state" != running || "$health" != healthy ]] || return 0
    if [[ -z "$id" ]]; then
      APP_STATE="there is no app container"
    elif [[ ! "$restarts" =~ ^[0-9]+$ ]]; then
      APP_STATE="Docker does not say what state the app is in"
    else
      APP_STATE="the app is ${state}, health ${health}, restarted ${restarts} times"
      (( restarts < 4 )) || return 1
    fi
    (( SECONDS < until )) || return 1
    $said || log "waiting up to ${HEALTH_WAIT}s for the app to be healthy"
    said=true
    sleep 5
  done
}
# The ids of the project's containers: unchanged, when an installer created none.
containers_now() {
  local ids
  ids="$(docker ps -aq --filter "label=com.docker.compose.project=$(project_name)" </dev/null 2>/dev/null)" || return 1
  printf '%s\n' "$ids" | sort
}

# A new installer that stops before it starts anything (a pull that fails) leaves the old containers running, so the
# files that were there go back with them.
go_back_hint() { # args: the IMAGE_TAG this install ran before
  local was="$1"
  # A channel such as latest names no release: the replaced files' release does, in the same variant.
  if [[ ! "${was%-slim}" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    was="${_old#v}"
    case "$1" in slim|*-slim) was="${was%-slim}-slim" ;; esac
  fi
  if [[ "${was%-slim}" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    note "To go back to $was, run:"
    printf '\n  curl -fsSL https://get.pipeshub.com/install | PIPESHUB_DIR=%q%s bash -s -- --version %s\n\n' \
      "$DEST" "${PIPESHUB_PROJECT:+ PIPESHUB_PROJECT=$(printf '%q' "$PIPESHUB_PROJECT")}" "$was"
  else
    note "The files that were there are in $_keep."
  fi
}
run_replacing() { # args: the installer's arguments
  local mark="$_mark" tag app_pin sandbox_pin rc=0 arg claim="$_version" starts=true before="" after="" knows_mark=true
  tag="$(saved_image_tag)"
  app_pin="$(saved_line "$DEST/.env" PIPESHUB_APP_PINNED)"; sandbox_pin="$(saved_line "$DEST/.env" PIPESHUB_SANDBOX_PINNED)"
  for arg in "$@"; do
    case "$arg" in
      --stop|--uninstall|--doctor|--status|--logs|--support-bundle|-h|--help) claim=""; starts=false ;;
      --print-env-only) starts=false ;;
    esac
  done
  if ! grep -q PIPESHUB_STARTED_MARK "$DEST/install.sh"; then
    knows_mark=false
    before="$(containers_now)" || before=unknown
  fi
  # The installer keeps the files chosen here.
  export PIPESHUB_KEEP_FILES=1
  if (exec </dev/tty) 2>/dev/null; then
    PIPESHUB_STARTED_MARK="$mark" bash "$DEST/install.sh" "$@" </dev/tty || rc=$?
  elif [[ -z "$SELF_DIR" ]]; then
    PIPESHUB_STARTED_MARK="$mark" bash "$DEST/install.sh" "$@" </dev/null || rc=$?
  else
    PIPESHUB_STARTED_MARK="$mark" bash "$DEST/install.sh" "$@" || rc=$?
  fi
  # Exit 0 from the installer is checked against what was asked for.
  if (( rc == 0 )) && [[ "$(cat "$DEST/.pipeshub-release" 2>/dev/null)" != "$REF" || ( -n "$claim" && "$(saved_image_tag)" != "$claim" ) ]]; then
    printf '✗ %s was asked for, but this install has other files or names %s. It was not upgraded.\n' "${claim:-$REF}" "$(saved_image_tag)" >&2
    rc=1
  fi
  if (( rc != 0 )) && ! $knows_mark && $starts; then
    after="$(containers_now)" || after=unknown
    if [[ "$before" == unknown || "$before" != "$after" ]]; then
      : >"$mark"
      note "$REF's installer may have started containers, so its files stay. No data was deleted."
      go_back_hint "$tag"
    fi
  fi
  if (( rc != 0 )) && [[ ! -e "$mark" && "$(saved_image_tag)" == "$tag" ]]; then
    if cp -Rp "$_keep/." "$DEST/"; then
      if [[ "$_old" == previous ]]; then rm -f "$DEST/.pipeshub-release"; else printf '%s\n' "$_old" >"$DEST/.pipeshub-release"; fi
      put_pins_back "$DEST/.env" "$app_pin" "$sandbox_pin" || note "Could not put the image digests back in $DEST/.env."
      note "Nothing was started, so the files that were there are back."
    else
      note "Could not put every file back; they are in $_keep."
    fi
  fi
  # Exit 0 from an installer that does not check health says nothing about the app.
  if (( rc == 0 )) && $starts && ! grep -q PIPESHUB_REQUIRE_HEALTHY "$DEST/install.sh" && ! app_came_up; then
    printf '✗ %s was installed, but did not come up: %s. No data was deleted.\n' "$REF" "$APP_STATE" >&2
    go_back_hint "$tag"
    rc=1
  fi
  rm -f "$mark" "$DEST/.pipeshub-swap"
  exit "$rc"
}

note "Launching installer..."
# Inner banner prints this so the ref survives even if the terminal scrolls.
export PIPESHUB_INSTALL_REF="$REF"
# One compound command: bash has read all of it before the installer can read stdin.
if $_replacing; then run_replacing "$@"; else run_installer "$@"; fi; _FINISHED=true

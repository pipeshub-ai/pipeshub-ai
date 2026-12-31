#!/usr/bin/env bash
# ==============================================================================
# Roll a PipesHub deployment back to a previous image tag.
# ==============================================================================
# Shipping daily is safe when a bad release is cheap to undo, not when every
# release is perfect. This is the undo, and it is deliberately boring: it moves
# IMAGE_TAG in .env and re-runs the installer's upgrade path, which is the same
# code path a forward upgrade uses and is therefore already exercised.
#
#   ./rollback.sh                 # back to the previously recorded tag
#   ./rollback.sh 2.0.0           # back to a specific version
#   ./rollback.sh --list          # what this deployment has run
#   ./rollback.sh --dry-run 2.0.0 # print what would happen
#
# An install made by `curl | bash` also has the deployment files of the releases it upgraded from, in
# .pipeshub-releases/: they go back with the image.
#
# What it does NOT do: restore data. A rollback undoes code, not migrations. If
# the release you are undoing migrated data irreversibly, restore from backup
# instead — this script tells you when that risk applies rather than pretending
# it does not exist.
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

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${PIPESHUB_ENV_FILE:-$SCRIPT_DIR/.env}"
HISTORY_FILE="${PIPESHUB_HISTORY_FILE:-$SCRIPT_DIR/.pipeshub-image-history}"
INSTALLER="$SCRIPT_DIR/install.sh"
LOG_PREFIX="rollback"

log()  { echo "${LOG_PREFIX}: $*"; }
die()  { echo "${LOG_PREFIX}: $*" >&2; exit 1; }

DRY_RUN=false
TARGET=""
for arg in "$@"; do
  case "$arg" in
    --list)     LIST_ONLY=true ;;
    --dry-run)  DRY_RUN=true ;;
    -h|--help)  sed -n '2,23p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    -*)         die "unknown option: $arg" ;;
    *)          TARGET="$arg" ;;
  esac
done
# v1.2.3, as releases are tagged, names the image 1.2.3.
[[ ! "${TARGET:-}" =~ ^v[0-9]+\.[0-9]+\.[0-9]+(-slim)?$ ]] || TARGET="${TARGET#v}"

[[ -f "$ENV_FILE" ]]  || die "no .env at $ENV_FILE — is this a PipesHub deployment directory?"
[[ -f "$INSTALLER" ]] || die "no install.sh at $INSTALLER"

[[ -r "$ENV_FILE" ]] || die "Cannot read ${ENV_FILE} (a run with sudo leaves it owned by root). Nothing was changed. Run this with sudo."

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
# run that started nothing. args: .env app-line sandbox-line migrate-line (as saved_line printed them)
put_pins_back() {
  local env="$1" key line tmp
  [[ -f "$env" ]] || return 0
  for key in PIPESHUB_APP_PINNED PIPESHUB_SANDBOX_PINNED PIPESHUB_MIGRATE_PINNED; do
    line="${2:-}"; shift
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
    printf 'migrate_pin=%s\n' "$(saved_line "$dir/.env" PIPESHUB_MIGRATE_PINNED)"
    printf 'owner=%s\nowner_since=%s\n' "$$" "$(proc_started "$$")"
    [[ $# -eq 0 ]] || printf 'file=%s\n' "$@"; } >"$journal.new" && mv -f "$journal.new" "$journal"
}

# 0 when a replacement that was cut off has been undone. The new files stay when the new version had started, or .env
# already names it; otherwise the old files and image digests come back. A rollback that was cut off before starting is
# undone with its whole .env.
finish_cut_swap() { # args: install-folder
  local dir="$1" journal="$1/.pipeshub-swap" line key val old="" keep="" mark="" env="" was="" app_pin="" sandbox_pin="" migrate_pin=""
  local file from bad=false
  local -a files=()
  [[ -f "$journal" ]] || return 1
  ! swap_is_live "$dir" || return 1
  while IFS= read -r line; do
    key="${line%%=*}"; val="${line#*=}"
    case "$key" in
      old) old="$val" ;; keep) keep="$val" ;; mark) mark="$val" ;; env) env="$val" ;; was) was="$val" ;; file) files+=("$val") ;;
      app_pin) app_pin="$val" ;; sandbox_pin) sandbox_pin="$val" ;; migrate_pin) migrate_pin="$val" ;;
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
      put_pins_back "$dir/.env" "$app_pin" "$sandbox_pin" "$migrate_pin" || die "Could not put the image digests back in ${dir}/.env."
    fi
    for file in ${files[@]+"${files[@]}"}; do
      if [[ -f "$from/$file" ]]; then
        cp -p "$from/$file" "$dir/$file.pipeshub-new" && mv -f "$dir/$file.pipeshub-new" "$dir/$file"
      else
        remove_added_file "$dir" "$file"
      fi || die "Could not put ${dir}/${file} back; it is in ${from}."
    done
    if [[ ${#files[@]} -gt 0 ]]; then
      # Without them here, the ones in place are of the removed files and would call the old ones edited.
      if [[ -f "$from/.pipeshub-files.cksum" ]]; then cp -p "$from/.pipeshub-files.cksum" "$dir/" || true
      else rm -f "${dir:?}/.pipeshub-files.cksum"; fi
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
  [[ "$(sed -n 1p "$SCRIPT_DIR/.pipeshub-upgrade.lock/owner" 2>/dev/null)" != "$$" ]] || return 0
  # Given back on any exit, when this process is the one that holds it.
  _AT_EXIT='release_upgrade_lock "$SCRIPT_DIR"'
  if [[ -f "$SCRIPT_DIR/scripts/pipeshub-updater.sh" ]]; then
    rc=0; bash "$SCRIPT_DIR/scripts/pipeshub-updater.sh" --hold "$$" || rc=$?
  fi
  (( rc != 0 )) || return 0
  # 1 is "held". A helper that is missing or cannot run stops nothing, unless a lock is there.
  if (( rc != 1 )) && [[ ! -d "$SCRIPT_DIR/.pipeshub-upgrade.lock" ]]; then return 0; fi
  die_locked "$SCRIPT_DIR"
}
# A rollback or upgrade that was cut off is undone before anything is read from the files.
if [[ -f "$SCRIPT_DIR/.pipeshub-swap" ]]; then
  take_upgrade_lock
  ! finish_cut_swap "$SCRIPT_DIR" || log "an earlier run was cut off; the files and .env from before it are back"
fi

# Settings are read, and IMAGE_TAG rewritten, only where a line is an assignment and not part of a quoted value.
env_lines() { # args: awk-program [tag] -> runs it on .env with "assigns" set to the key a top-level line assigns
  awk -v tag="${2:-}" '
    function closes(str, q,    i, ch) {
      for (i = 1; i <= length(str); i++) { ch = substr(str, i, 1); if (q == "\"" && ch == "\\") i++; else if (ch == q) return 1 }
      return 0
    }
    { assigns = ""; l = $0; sub(/^[ \t]+/, "", l); sub(/^export[ \t]+/, "", l); inside = (q != "") }
    inside && closes($0, q) { q = "" }
    !inside && l ~ /^[A-Za-z_][A-Za-z0-9_]*=/ { assigns = substr(l, 1, index(l, "=") - 1); v = substr(l, index(l, "=") + 1)
      c = substr(v, 1, 1); if ((c == "\047" || c == "\"") && !closes(substr(v, 2), c)) q = c }
    '"$1" "$ENV_FILE"
}
env_val() { # args: KEY -> its last value without quotes, or a comment after it
  env_lines 'assigns == "'"$1"'" { val = v }
    END {
      c = substr(val, 1, 1)
      if (c == "\"" || c == "\047") { val = substr(val, 2); sub(c ".*", "", val) } else { sub(/[ \t]+#.*/, "", val); sub(/[ \t\r]+$/, "", val) }
      print val
    }' | tr -d "\r\"'"
}

CURRENT="$(env_val IMAGE_TAG)"
[[ -n "$CURRENT" ]] || die "IMAGE_TAG is not set in $ENV_FILE"

# The history file is append-only. install.sh and the one-click helper add the
# release they replace, and record_current below the one running now, so there
# is a rollback target as soon as the deployment is upgraded once.
record_current() {
  local tag="$1"
  [[ -f "$HISTORY_FILE" ]] || : > "$HISTORY_FILE"
  if [[ "$(tail -1 "$HISTORY_FILE" 2>/dev/null | cut -d' ' -f2 || true)" != "$tag" ]]; then
    printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$tag" >> "$HISTORY_FILE"
  fi
}

if [[ "${LIST_ONLY:-false}" == true ]]; then
  record_current "$CURRENT"
  log "image history for this deployment (oldest first):"
  if [[ -s "$HISTORY_FILE" ]]; then
    nl -ba "$HISTORY_FILE" | sed 's/^/  /'
  else
    echo "  (none recorded)"
  fi
  log "currently running: ${CURRENT}"
  exit 0
fi

# Resolve the target: an explicit argument, else the entry before the current one.
if [[ -z "$TARGET" ]]; then
  TARGET="$(grep -v " ${CURRENT}\$" "$HISTORY_FILE" 2>/dev/null | tail -1 | cut -d' ' -f2 || true)"
  [[ -n "$TARGET" ]] || die "no previous tag recorded for this deployment. Pass one explicitly: ./rollback.sh 2.0.0"
fi

[[ "$TARGET" != "$CURRENT" ]] || die "already running ${CURRENT}; nothing to roll back to"

# The Compose files of 1.x start its older Qdrant (1.15) on the data that 2.x converted, with no check. The
# installer of 2.x writes PIPESHUB_DATA_2X before it starts; older .env files name the Qdrant that opened the data. The tag
# of an image built here can be any name.
refuse_return_to_1x() {
  local opened; opened="$(env_val QDRANT_STORAGE_VERSION)"
  [[ "$TARGET" =~ ^[01]\.[0-9] && "$(env_val IMAGE_SOURCE)" != local ]] || return 0
  [[ "$(env_val PIPESHUB_DATA_2X)" == true || ( -n "$opened" && "$opened" != 1.15* ) \
    || "$(env_val IMAGE_TAG)" =~ ^([2-9]|[1-9][0-9]+)\. ]] || return 0
  die "cannot go back from ${CURRENT} to ${TARGET}. 2.0 converts the search data (Qdrant), and a 1.x release opens converted data without an error, so search could be wrong with nothing to show it. Nothing was changed. To run 1.x again, restore the backup from before the upgrade: https://github.com/pipeshub-ai/pipeshub-ai/blob/main/deployment/docker-compose/ADVANCED_DEPLOYMENT.md#going-back-to-1x"
}
refuse_return_to_1x

# The repository this install runs (a private mirror, or a distribution's own images).
_repo="$(env_val PIPESHUB_IMAGE || true)"
IMAGE="${_repo:-pipeshubai/pipeshub-ai}:${TARGET}"
# Compose derives the sandbox image from IMAGE_TAG unless .env pins
# SANDBOX_DOCKER_IMAGE, which local builds do. Honour that override, retagged to
# the rollback target — validating the default when the deployment will start a
# pinned image checks the wrong thing.
# `|| true`: env_val greps, and grep exits 1 when the key is absent, which
# under `set -e` aborts the script inside a plain assignment. The existing
# env_val calls survive only because they sit inside [[ ]].
_sandbox_override="$(env_val SANDBOX_DOCKER_IMAGE || true)"
if [[ -n "$_sandbox_override" ]]; then
  SANDBOX_IMAGE="${_sandbox_override%:*}:${TARGET}"
else
  SANDBOX_IMAGE="pipeshubai/pipeshub-sandbox:${TARGET}"
fi

log "current : ${CURRENT}"
log "target  : ${TARGET}"

# Fail before touching the deployment if the target does not exist. Discovering
# a typo after .env has been rewritten is a far worse place to be.
# Compose starts both, so a tag that exists for one and not the other strands the
# deployment half-rolled-back — with .env already rewritten.
for _image in "$IMAGE" "$SANDBOX_IMAGE"; do
  # An image already on this machine needs no registry: an air-gapped host, or one that loaded it.
  if ! docker image inspect "$_image" >/dev/null 2>&1 && ! docker manifest inspect "$_image" >/dev/null 2>&1; then
    die "${_image} is not available in the registry, and not on this machine. Check the tag with: ./rollback.sh --list"
  fi
done
log "verified ${IMAGE} and ${SANDBOX_IMAGE} exist"

# Warn where a rollback cannot fully undo the release.
if [[ -n "$(env_val DATA_STORE)" ]]; then
  cat <<EOF

  ${LOG_PREFIX}: before you continue
  ---------------------------------------------------------------
  Rolling back changes the code, not the data. If ${CURRENT} ran a
  migration that rewrote existing records, the older image may not
  understand them, and the correct recovery is restoring a backup
  rather than rolling back.

  Safe to roll back:  a bug in request handling, UI, or a connector
  Restore instead:    anything that changed stored data on upgrade
  ---------------------------------------------------------------
EOF
fi

# The sandbox plane these Compose files run (R43-SOCK): the broker reaches Docker only through the policy proxy's
# broker profile. An image from before it has no such profile and its broker sends the legacy credential, so code
# execution stops while the rest of the app runs. An image carries the plane it speaks as a label; the release
# tooling test keeps the Dockerfile's value equal to this one.
SANDBOX_PLANE_VERSION=2
SANDBOX_PLANE_LABEL="ai.pipeshub.sandbox-plane.version"

# The target image's label: from its local copy, else from the registry's config without pulling it. Empty when
# the image has none (built before the label), "unknown" when neither can be read.
target_sandbox_plane() {
  local out
  if out="$(docker image inspect "$IMAGE" --format "{{ index .Config.Labels \"${SANDBOX_PLANE_LABEL}\" }}" 2>/dev/null)"; then
    [[ "$out" == "<no value>" ]] && out=""
    printf '%s' "$out"
    return 0
  fi
  if out="$(docker buildx imagetools inspect "$IMAGE" --format '{{ json .Image }}' 2>/dev/null)"; then
    printf '%s' "$out" | grep -oE '"ai\.pipeshub\.sandbox-plane\.version": *"[0-9]+"' | sed -n 1p \
      | grep -oE '[0-9]+"$' | tr -d '"' || true
    return 0
  fi
  printf unknown
}

# The deployment files kept from the target release, if this install upgraded from it.
RELEASE_MARKER="$SCRIPT_DIR/.pipeshub-release"
KEPT="$SCRIPT_DIR/.pipeshub-releases/v${TARGET%-slim}"
[[ -f "$KEPT/docker-compose.yml" && -f "$KEPT/install.sh" ]] || KEPT=""
CURRENT_FILES="$(sed -n 1p "$RELEASE_MARKER" 2>/dev/null || true)"
if [[ -n "$KEPT" ]]; then
  log "deployment files: the ones kept from ${TARGET%-slim} go back with the image"
elif [[ -n "$CURRENT_FILES" ]]; then
  log "no deployment files were kept for ${TARGET%-slim}: the ones of ${CURRENT_FILES} stay"
fi

_plane="$(target_sandbox_plane)"
# With the target's own files back, its sandbox plane is the one that runs.
[[ -z "$KEPT" ]] || _plane="$SANDBOX_PLANE_VERSION"
if [[ ! "$_plane" =~ ^[0-9]+$ ]] || (( _plane < SANDBOX_PLANE_VERSION )); then
  if [[ "$_plane" == unknown ]]; then
    _plane_why="Could not read the labels of ${IMAGE}. If ${TARGET}
  is older than the release that put the sandbox broker behind the
  Docker API proxy (R43-SOCK), this applies:"
  else
    _plane_why="${TARGET} is older than the release that put the sandbox
  broker behind the Docker API proxy (R43-SOCK)."
  fi
  cat <<EOF

  ${LOG_PREFIX}: code execution
  ---------------------------------------------------------------
  ${_plane_why}
  With this release's Compose files the app, chat and search keep
  working, but coding agents and code runs stop: the older sandbox
  broker cannot reach Docker through this release's proxy.

  To keep code execution, roll back with ${TARGET}'s own files:
    1. Get deployment/docker-compose as of ${TARGET}, e.g.
         git checkout v${TARGET%-slim} -- deployment/docker-compose
       or from that release's page on GitHub.
    2. Copy this .env into that folder and run there:
         ./install.sh --yes --upgrade
  ---------------------------------------------------------------
EOF
  if [[ "$DRY_RUN" != true && -t 0 ]]; then
    read -r -p "${LOG_PREFIX}: roll back to ${TARGET} with these files, without code execution? [y/N] " _answer
    [[ "$_answer" =~ ^[Yy]$ ]] || die "not rolled back. To keep code execution, follow the steps above."
  fi
fi

if [[ "$DRY_RUN" == true ]]; then
  log "dry run — would set IMAGE_TAG=${TARGET} in ${ENV_FILE} and run: ./install.sh --yes --upgrade"
  exit 0
fi

# One run at a time changes the install: the one-click helper and scripts/pipeshub-backup.sh hold the same lock. The
# installer started below finds it held by its parent.
take_upgrade_lock
# Looked at with the lock held: a restore that began meanwhile cannot be missed.
[[ ! -e "$SCRIPT_DIR/.restore-incomplete" ]] \
  || die "a restore did not finish; run scripts/pipeshub-backup.sh restore <backup> --overwrite first"
# An upgrade to 2.x can have finished while this one waited for an answer.
refuse_return_to_1x
_now="$(env_val IMAGE_TAG)"
[[ "$_now" == "$CURRENT" ]] || die "another run changed the version from ${CURRENT} to ${_now} while this one waited. This run changed nothing; start it again."
record_current "$CURRENT"

restore_env() {
  write_env_file "$ENV_FILE" <"${ENV_FILE}.before-rollback" && rm -f "${ENV_FILE}.before-rollback" \
    || log "could not put .env back; the earlier one is ${ENV_FILE}.before-rollback"
}

# Copies every file of set $1 into place by rename; rollback.sh stays, being the script that is running.
use_files() { # args: kept-folder
  local file
  while IFS= read -r file; do
    file="${file#./}"
    [[ "$file" != rollback.sh ]] || continue
    mkdir -p "$SCRIPT_DIR/$(dirname "$file")" \
      && cp -p "$1/$file" "$SCRIPT_DIR/$file.pipeshub-new" \
      && mv -f "$SCRIPT_DIR/$file.pipeshub-new" "$SCRIPT_DIR/$file" || return 1
  done < <(cd "$1" && find . -type f)
}

# Puts back the files that were here. Without checksums among them, the target's would call them edited.
put_back() {
  local status=0
  use_files "$REPLACED" || status=1
  [[ -f "$REPLACED/.pipeshub-files.cksum" ]] || rm -f "${SCRIPT_DIR:?}/.pipeshub-files.cksum"
  return "$status"
}

# The installers source .env: a line read two ways stops this before a file is replaced.
if grep -q PIPESHUB_CHECK_ENV "$SCRIPT_DIR/install.sh" 2>/dev/null; then
  PIPESHUB_CHECK_ENV="$ENV_FILE" bash "$SCRIPT_DIR/install.sh" </dev/null || die "nothing was changed; correct ${ENV_FILE} first"
fi

REPLACED=""
_files=()
_old="${CURRENT_FILES:-previous}"
if [[ -n "$KEPT" ]]; then
  # The files in use now are kept in turn, to go back to if the target does not start, or later by name.
  REPLACED="$SCRIPT_DIR/.pipeshub-releases/$(kept_name "$_old")"
  while IFS= read -r _file; do
    _file="${_file#./}"
    [[ "$_file" == rollback.sh || "$_file" == .pipeshub-files.cksum ]] || _files+=("$_file")
  done < <(cd "$KEPT" && find . -type f)
  keep_release "$REPLACED" "$SCRIPT_DIR" "${_files[@]}" || die "cannot keep a copy of the files here; nothing was changed"
fi

# A copy of .env, so that a rollback that fails or is cut off is itself undone. Readable by its owner from the start.
rm -f "${ENV_FILE}.before-rollback"
(umask 077 && cat "$ENV_FILE" >"${ENV_FILE}.before-rollback") || die "cannot keep a copy of ${ENV_FILE}; nothing was changed"
_mark="$SCRIPT_DIR/.pipeshub-started.$$"
rm -f "$_mark"
begin_swap "$SCRIPT_DIR" "$_old" "${REPLACED##*/}" "${_mark##*/}" .env.before-rollback ${_files[@]+"${_files[@]}"} \
  || die "cannot write to ${SCRIPT_DIR}; nothing was changed"
# Removes what says this rollback is under way, once its outcome is settled.
settled() { rm -f "$SCRIPT_DIR/.pipeshub-swap" "$_mark"; }

if [[ -n "$KEPT" ]]; then
  use_files "$KEPT" || { put_back || true; settled; rm -f "${ENV_FILE}.before-rollback"
    die "could not put the files of ${TARGET} in place; the earlier ones are back"; }
  [[ -f "$KEPT/.pipeshub-files.cksum" ]] || rm -f "$SCRIPT_DIR/.pipeshub-files.cksum"
  printf 'v%s\n' "${TARGET%-slim}" >"$RELEASE_MARKER"
fi
_new_env="$(env_lines 'assigns == "IMAGE_TAG" { print "IMAGE_TAG=" tag; found = 1; next } { print } END { if (!found) print "IMAGE_TAG=" tag }' "$TARGET")"
printf '%s\n' "$_new_env" | write_env_file "$ENV_FILE" || {
  [[ -z "$REPLACED" ]] || put_back || true
  [[ -z "$CURRENT_FILES" ]] || printf '%s\n' "$CURRENT_FILES" >"$RELEASE_MARKER"
  settled; die "cannot write ${ENV_FILE}; nothing was changed"; }
log "set IMAGE_TAG=${TARGET} (previous .env saved as ${ENV_FILE}.before-rollback)"

log "re-running the installer's upgrade path"
# PIPESHUB_REQUIRE_HEALTHY: without it the installer also ends with 0 when the app never becomes healthy.
if ! (cd "$SCRIPT_DIR" && PIPESHUB_KEEP_FILES=1 PIPESHUB_REQUIRE_HEALTHY=1 PIPESHUB_STARTED_MARK="$_mark" bash ./install.sh --yes --upgrade); then
  if [[ -n "$REPLACED" ]]; then
    put_back || log "could not put every file back; they are in ${REPLACED}"
    [[ -z "$CURRENT_FILES" ]] || printf '%s\n' "$CURRENT_FILES" >"$RELEASE_MARKER"
  fi
  restore_env
  settled
  log "ROLLBACK FAILED: ${TARGET} did not start and become healthy (output above)."
  log ".env is back on ${CURRENT}; starting ${CURRENT} again"
  # --no-pull: the image that ran before, not a newer one behind a rolling tag.
  if (cd "$SCRIPT_DIR" && PIPESHUB_KEEP_FILES=1 PIPESHUB_REQUIRE_HEALTHY=1 bash ./install.sh --yes --upgrade --no-pull); then
    die "rollback to ${TARGET} FAILED. PipesHub runs ${CURRENT} again, as before. If ${CURRENT} changed stored data, going back needs a backup from before it, not a rollback."
  fi
  die "rollback to ${TARGET} FAILED, and ${CURRENT} did not become healthy again either (output above). .env is back on ${CURRENT}. Read the app's log (docker compose logs pipeshub-ai), then run: ./install.sh"
fi

settled
[[ "$(env_val IMAGE_TAG)" == "$TARGET" ]] \
  || die "the installer ran, but ${ENV_FILE} names $(env_val IMAGE_TAG), not ${TARGET}: this was not rolled back"
record_current "$TARGET"
log "rolled back to ${TARGET}"
log "verify with: curl -fsS http://localhost:$(env_val APP_PORT)/api/v1/health/services"
_FINISHED=true

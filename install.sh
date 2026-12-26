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
#   PIPESHUB_REF   branch, tag, or commit SHA to install (default: latest release, else main)
#   PIPESHUB_DIR   directory to download deployment files into (default: ./pipeshub)
# ==============================================================================
set -euo pipefail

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

# Resolve the ref to install: explicit override wins; otherwise the latest
# published release tag; otherwise main.
REF="${PIPESHUB_REF:-}"
if [[ -z "$REF" ]]; then
  _latest="$(fetch "$API_BASE/repos/$REPO/releases/latest" 2>/dev/null \
          | awk -F'"' '/"tag_name"/ && !n++ { print $4 }' || true)"
  if [[ -n "$_latest" ]]; then
    REF="$_latest"
    note "Using latest GitHub release: $REF"
  else
    REF="main"
    note "Could not read GitHub latest release (network or unauthenticated 60/hr rate limit). Falling back to main."
  fi
fi
note "Installing from ref: $REF"

DEST="${PIPESHUB_DIR:-$PWD/pipeshub}"
mkdir -p "$DEST" || err "Cannot create install directory: $DEST"
note "Downloading deployment files into: $DEST"

# Everything is downloaded and checked here first, and moved into place only once all of it is good. A refusal thus
# leaves a running install as it was: its host watcher runs scripts/pipeshub-updater.sh from $DEST on every request.
# Inside $DEST, so that each move is a rename and a script being read is never rewritten under its reader.
_stage="$(mktemp -d "$DEST/.download.XXXXXX")" || err "Cannot write to $DEST"
trap 'rm -rf "$_stage"' EXIT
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
scripts/pipeshub-updater.sh e0b59bc86179c693d3f049e9d5cbe65d8812cb636f65ff50ecd62af8d89ac87d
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

# Whatever would stop a move is looked for before the first one, so the files are replaced together or not at all.
for _file in "${_staged[@]}"; do
  _dir="$(dirname "$DEST/$_file")"
  mkdir -p "$_dir" || err "Cannot create $_dir"
  [[ -w "$_dir" ]] || err "Cannot write to $_dir"
  # Compose creates a missing bind-mount source as a directory; mv would put the file inside it.
  [[ ! -d "$DEST/$_file" ]] || err "$DEST/$_file is a directory, but the install needs a file there. Remove it and re-run."
done
for _file in "${_staged[@]}"; do
  mv -f "$_stage/$_file" "$DEST/$_file" || err "Cannot replace $DEST/$_file"
done
rm -rf "$_stage"   # exec below runs no EXIT trap
trap - EXIT

note "Launching installer..."
# Inner banner prints this so the ref survives even if the terminal scrolls.
export PIPESHUB_INSTALL_REF="$REF"
# Reconnect stdin to the terminal so the installer's interactive prompts work
# even though our own stdin is the piped script body (curl | bash). Probe that
# /dev/tty is actually openable (it isn't in CI or a detached pipe, where the
# device node exists but has no controlling terminal); otherwise pass stdin
# through unchanged so callers can still drive it with --yes / env vars.
if (exec </dev/tty) 2>/dev/null; then
  exec bash "$DEST/install.sh" "$@" </dev/tty
else
  exec bash "$DEST/install.sh" "$@"
fi

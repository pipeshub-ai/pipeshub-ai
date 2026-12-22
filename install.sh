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
          | grep -m1 '"tag_name"' | cut -d'"' -f4 || true)"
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

base_url="$RAW_BASE/$REPO/$REF/$INNER_SUBPATH"
dl "$base_url/docker-compose.yml" "$DEST/docker-compose.yml" \
  || err "Failed to download docker-compose.yml (ref: $REF). Set PIPESHUB_REF to a valid tag/branch and retry."
dl "$base_url/install.sh" "$DEST/install.sh" \
  || err "Failed to download install.sh (ref: $REF). Set PIPESHUB_REF to a valid tag/branch and retry."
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
  mkdir -p "$DEST/$(dirname "$_file")" || err "Cannot create $DEST/$(dirname "$_file")"
  dl "$base_url/$_file" "$DEST/$_file" \
    || err "Failed to download $_file, which docker-compose.yml needs (ref: $REF). Set PIPESHUB_REF to a valid tag/branch and retry."
  # A downloaded file has no execute bit, and the Neo4j container runs its wrapper directly as its entrypoint.
  case "$_file" in neo4j/*) chmod +x "$DEST/$_file" || err "Cannot make $DEST/$_file executable" ;; esac
done < <(compose_download_files "$DEST/docker-compose.yml")
# Helper scripts the installer of $REF runs from its scripts/ directory (the local model's download for --ai-mode cpu),
# from the same ref; a release whose installer names none downloads none.
installer_download_files() { # args: the installer -> the scripts it runs beside it, one per line
  grep -oE '/scripts/[A-Za-z0-9_.-]+\.sh' "$1" | sed 's|^/||' | sort -u
}
# Every copy of each helper that a release or an earlier main commit shipped, as "path sha256" (append a line when a
# helper changes; never remove one, since an installer from that release or commit, PIPESHUB_REF included, downloads
# its own copy). The installer runs a helper (the model download checks the model's checksum), so a downloaded helper
# that is none of these is never made executable or run.
HELPER_SHA256S="
scripts/local-ai-model.sh 6a060f21fb1b9a6b47a41f0010b06a099b0c7fe66eef74cce219b8bdcd713b82
scripts/local-ai-model.sh 43658905de27380bf9055a63adbee996f2f0848169c6e9fffe03cd347258fd23
scripts/local-ai-model.sh 42bc9aa5e0815fffcf825f129d08938ad6f3eba4b8181da495a69bdbc4d45ab2
scripts/local-ai-model.sh 24fac88a3fcb5f3958499fb220c16c39fb31464a0efc931f601134b6db6d95db
scripts/local-ai-model.sh 90af47570c9a73edb1b5db794f47dc83f25439db01e564f321b3c63700756144
scripts/pipeshub-updater.sh 3a5a7fe5b01056a688360759765db65acb0789506f4255b219e66abb1de6849e
scripts/pipeshub-updater.sh 1f771114c3448f6ce36422dbedaa588a0e7b5a354fcb57ada2a231fe15379274
"
sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1
  elif command -v shasum >/dev/null 2>&1; then shasum -a 256 "$1" | cut -d' ' -f1
  else return 1; fi
}
while IFS= read -r _file; do
  [[ -n "$_file" ]] || continue
  mkdir -p "$DEST/$(dirname "$_file")" || err "Cannot create $DEST/$(dirname "$_file")"
  dl "$base_url/$_file" "$DEST/$_file" \
    || err "Failed to download $_file, which install.sh needs (ref: $REF). Set PIPESHUB_REF to a valid tag/branch and retry."
  _sum="$(sha256_of "$DEST/$_file")" || err "Need sha256sum or shasum to check $_file before running it."
  printf '%s\n' "$HELPER_SHA256S" | grep -qxF "$_file $_sum" \
    || err "$_file from $REF is not a copy this script knows (sha256 $_sum), so it was not run. Install from a release, or from a checkout of the repository (./install.sh there)."
  chmod +x "$DEST/$_file"
done < <(installer_download_files "$DEST/install.sh")
chmod +x "$DEST/install.sh"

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

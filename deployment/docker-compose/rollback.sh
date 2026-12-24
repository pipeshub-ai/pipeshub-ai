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
#   ./rollback.sh 0.6.0           # back to a specific version
#   ./rollback.sh --list          # what this deployment has run
#   ./rollback.sh --dry-run 0.6.0 # print what would happen
#
# What it does NOT do: restore data. A rollback undoes code, not migrations. If
# the release you are undoing migrated data irreversibly, restore from backup
# instead — this script tells you when that risk applies rather than pretending
# it does not exist.
# ==============================================================================
set -euo pipefail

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
    -h|--help)  sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    -*)         die "unknown option: $arg" ;;
    *)          TARGET="$arg" ;;
  esac
done

[[ -f "$ENV_FILE" ]]  || die "no .env at $ENV_FILE — is this a PipesHub deployment directory?"
[[ -f "$INSTALLER" ]] || die "no install.sh at $INSTALLER"

env_val() { grep -E "^${1}=" "$ENV_FILE" | tail -1 | cut -d= -f2- | tr -d '\r"'; }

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
record_current "$CURRENT"

if [[ "${LIST_ONLY:-false}" == true ]]; then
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
  [[ -n "$TARGET" ]] || die "no previous tag recorded for this deployment. Pass one explicitly: ./rollback.sh 0.6.0"
fi

[[ "$TARGET" != "$CURRENT" ]] || die "already running ${CURRENT}; nothing to roll back to"

IMAGE="pipeshubai/pipeshub-ai:${TARGET}"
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
  if ! docker manifest inspect "$_image" >/dev/null 2>&1; then
    die "${_image} is not available in the registry. Check the tag with: ./rollback.sh --list"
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

_plane="$(target_sandbox_plane)"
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
         git checkout v${TARGET} -- deployment/docker-compose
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

# Rewrite IMAGE_TAG in place, keeping a copy so a failed rollback is itself
# reversible.
cp "$ENV_FILE" "${ENV_FILE}.before-rollback"
if grep -qE '^IMAGE_TAG=' "$ENV_FILE"; then
  sed -i.bak -E "s|^IMAGE_TAG=.*|IMAGE_TAG=${TARGET}|" "$ENV_FILE" && rm -f "${ENV_FILE}.bak"
else
  printf 'IMAGE_TAG=%s\n' "$TARGET" >> "$ENV_FILE"
fi
log "set IMAGE_TAG=${TARGET} (previous .env saved as ${ENV_FILE}.before-rollback)"

log "re-running the installer's upgrade path"
# PIPESHUB_REQUIRE_HEALTHY: without it the installer also ends with 0 when the app never becomes healthy.
if ! (cd "$SCRIPT_DIR" && PIPESHUB_REQUIRE_HEALTHY=1 bash ./install.sh --yes --upgrade); then
  mv "${ENV_FILE}.before-rollback" "$ENV_FILE"
  log "ROLLBACK FAILED: ${TARGET} did not start and become healthy (output above)."
  log ".env is back on ${CURRENT}; starting ${CURRENT} again"
  # --no-pull: the image that ran before, not a newer one behind a rolling tag.
  if (cd "$SCRIPT_DIR" && PIPESHUB_REQUIRE_HEALTHY=1 bash ./install.sh --yes --upgrade --no-pull); then
    die "rollback to ${TARGET} FAILED. PipesHub runs ${CURRENT} again, as before. If ${CURRENT} changed stored data, going back needs a backup from before it, not a rollback."
  fi
  die "rollback to ${TARGET} FAILED, and ${CURRENT} did not become healthy again either (output above). .env is back on ${CURRENT}. Read the app's log (docker compose logs pipeshub-ai), then run: ./install.sh"
fi

record_current "$TARGET"
log "rolled back to ${TARGET}"
log "verify with: curl -fsS http://localhost:$(env_val APP_PORT)/api/v1/health/services"

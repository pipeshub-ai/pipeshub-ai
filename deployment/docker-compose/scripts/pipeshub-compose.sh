#!/usr/bin/env bash
# `docker compose` with the stack's own compose files, from any shell: COMPOSE_FILE when it is set (environment or .env), else
# docker-compose.yml plus the files install.sh keeps in .env as PIPESHUB_COMPOSE_OVERRIDES (it passes them with -f and ignores
# COMPOSE_FILE; install.sh:81-95 reads the last such line), and docker-compose.ca.yml where install.sh wrote one (--ca-cert), which
# it includes in every call while it exists. Project and profiles come from .env as usual.
#   scripts/pipeshub-compose.sh exec pg-backup pgbackrest info
set -euo pipefail
cd "$(dirname "$0")/.."
if [ -z "${COMPOSE_FILE:-}" ] && [ -f .env ] && ! grep -qE '^[[:space:]]*(export[[:space:]]+)?COMPOSE_FILE=' .env; then
  # Read as install.sh reads it (env_assignments, _unquote): the last line, indented or exported too, without its quotes
  # or a comment after the value.
  overrides="$(sed -nE 's/^[[:space:]]*(export[[:space:]]+)?PIPESHUB_COMPOSE_OVERRIDES=//p' .env | tail -1)"
  case "$overrides" in
    \"*\"*) overrides="${overrides#\"}"; overrides="${overrides%%\"*}" ;;
    \'*\'*) overrides="${overrides#\'}"; overrides="${overrides%%\'*}" ;;
    *) overrides="${overrides%%[[:space:]]#*}"; overrides="${overrides%"${overrides##*[![:space:]]}"}" ;;
  esac
  if [ -f docker-compose.ca.yml ]; then overrides="${overrides:+$overrides:}docker-compose.ca.yml"; fi
  # .env may name another separator, for a COMPOSE_FILE of its own.
  if [ -n "$overrides" ]; then export COMPOSE_FILE="docker-compose.yml:$overrides" COMPOSE_PATH_SEPARATOR=:; fi
fi
exec docker compose "$@"

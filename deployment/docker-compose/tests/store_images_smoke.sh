#!/usr/bin/env bash
# The release's gate for the PostgreSQL and migrate images: the postgres and pgbouncer services start from the image,
# and the migrate image brings an empty database up to date, twice.
#
#   PG_MAJOR=18 PG_CANDIDATE=repo:tag MIGRATE_CANDIDATE=repo:tag bash deployment/docker-compose/tests/store_images_smoke.sh
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
: "${PG_CANDIDATE:?}" "${MIGRATE_CANDIDATE:?}"
export PG_MAJOR="${PG_MAJOR:-18}"
# Both, as install.sh sets them: pipeshub-migrate depends on postgres, and Compose does not find a service whose profile is off.
export COMPOSE_PROFILES=postgres,postgres-migrate
project="pxh-store-smoke-$$"
work="$(mktemp -d)"
dc() { docker compose --env-file "$work/env" -p "$project" -f docker-compose.yml -f "$work/images.yml" "$@"; }
cleanup() { dc down -v >/dev/null 2>&1 || true; rm -rf "$work"; }
trap cleanup EXIT
trap 'exit 143' INT TERM

for role in ADMIN NODE CONNECTORS INDEXING QUERY KV JOBS MIGRATE BACKUP; do
  echo "PG_${role}_PASSWORD=$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')"
done > "$work/env"
cat > "$work/images.yml" <<YML
services:
  postgres:
    image: "$PG_CANDIDATE"
    pull_policy: never
  pgbouncer:
    image: "$PG_CANDIDATE"
    pull_policy: never
  pipeshub-migrate:
    image: "$MIGRATE_CANDIDATE"
    pull_policy: never
YML

docker pull "$PG_CANDIDATE"
docker pull "$MIGRATE_CANDIDATE"
if ! { dc up -d --no-build --wait --wait-timeout 600 postgres pgbouncer && dc run --rm --no-deps pipeshub-migrate \
    && dc run --rm --no-deps pipeshub-migrate; }; then
  dc logs --tail 100 || true
  exit 1
fi
tables="$(dc exec -T postgres psql -U postgres -d pipeshub -tAc \
  "SELECT count(*) FROM information_schema.tables WHERE table_schema NOT IN ('pg_catalog', 'information_schema')")"
[[ "$tables" =~ ^[0-9]+$ && "$tables" -gt 0 ]] || { echo "the migration left no tables (got '${tables}')"; exit 1; }
echo "store images ok: ${tables} tables"

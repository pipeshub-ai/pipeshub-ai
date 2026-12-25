#!/usr/bin/env bash
# Every service that talks to PostgreSQL waits for the migration job and is stopped while it runs: in each file set an install
# makes (docker-compose.yml plus the PIPESHUB_COMPOSE_OVERRIDES that run PostgreSQL), rendered with every profile on, each
# service with a PostgreSQL address in its environment depends on pipeshub-migrate with condition service_completed_successfully
# and restart true (tests/compose_migrate_order_test.sh shows what restart true does). Every compose file here that names the job
# or a PostgreSQL address must be in one of the file sets. Renders only (docker compose config): nothing is started.
# Needs docker compose v2.24.4 or later.
set -euo pipefail
cd "$(dirname "$0")/.."
DOCKER="${DOCKER:-docker}"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
for v in ADMIN NODE CONNECTORS INDEXING QUERY JOBS MIGRATE BACKUP KV MONITOR; do echo "PG_${v}_PASSWORD=pw"; done > "$work/env"
: > "$work/pgbackrest.env"
echo "PGBACKREST_ENV_FILE=$work/pgbackrest.env" >> "$work/env"
fail=0

file_sets=(
  docker-compose.yml
  docker-compose.yml:docker-compose.postgres-docstore.yml
  docker-compose.yml:docker-compose.postgres-docstore.yml:docker-compose.postgres-graph.yml
  docker-compose.yml:docker-compose.postgres-docstore.yml:docker-compose.postgres-backup.yml
  docker-compose.yml:docker-compose.postgres-only.yml
  docker-compose.yml:docker-compose.postgres-only.yml:docker-compose.postgres-backup.yml
  docker-compose.yml:docker-compose.docstore-shadow.yml
)

for set in "${file_sets[@]}"; do
  args=(); IFS=':' read -r -a files <<< "$set"
  for f in "${files[@]}"; do args+=(-f "$f"); done
  if ! COMPOSE_PROFILES='*' $DOCKER compose --env-file "$work/env" -p "migrate-deps-$$" "${args[@]}" config --format json > "$work/c.json"; then
    echo "FAIL $set does not render"; fail=1; continue
  fi
  python3 - "$work/c.json" "$set" <<'EOF' || fail=1
import json, re, sys
services, file_set = json.load(open(sys.argv[1]))["services"], sys.argv[2]
# A PostgreSQL address: user@host:port in a URL, or host:port/database (the exporter's DATA_SOURCE_URI).
PG = re.compile(r"@(postgres|pgbouncer):\d|^(postgres|pgbouncer):\d+/")
EXEMPT = {
    "postgres-exporter": "reads only server statistics as the monitor login; it watches the upgrade, so it runs during it",
    "pgbouncer-exporter": "reads only the pooler's statistics as the monitor login; it watches the upgrade, so it runs during it",
}
if "docker-compose.docstore-shadow.yml" in file_set:
    EXEMPT["pipeshub-ai"] = "shadow mode: users get MongoDB's answers, and the compared PostgreSQL reads are not awaited (libs/repositories/shadow.ts)"
bad = 0
for name, s in sorted(services.items()):
    if name == "pipeshub-migrate" or not any(PG.search(str(v)) for v in (s.get("environment") or {}).values()):
        continue
    if name in EXEMPT:
        print(f"ok   {name} talks to PostgreSQL, exempt: {EXEMPT[name]} ({file_set})")
        continue
    dep = (s.get("depends_on") or {}).get("pipeshub-migrate") or {}
    got = f"condition={dep.get('condition')} restart={dep.get('restart')}"
    if got == "condition=service_completed_successfully restart=True":
        print(f"ok   {name} waits for pipeshub-migrate and stops while it runs ({file_set})")
    else:
        print(f"FAIL {name} talks to PostgreSQL but its pipeshub-migrate dependency is '{got}', wanted "
              f"'condition=service_completed_successfully restart=True' ({file_set})")
        bad = 1
sys.exit(bad)
EOF
done

covered=" ${file_sets[*]//:/ } "
for f in docker-compose*.yml; do
  grep -qE 'pipeshub-migrate|@(postgres|pgbouncer):[0-9]' "$f" || continue
  if [[ "$covered" == *" $f "* ]]; then echo "ok   $f is in a file set"
  else echo "FAIL $f names the migration job or a PostgreSQL address but is in no file set of this test: add the set that uses it"; fail=1; fi
done
exit "$fail"

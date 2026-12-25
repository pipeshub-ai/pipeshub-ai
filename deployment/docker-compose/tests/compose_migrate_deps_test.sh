#!/usr/bin/env bash
# Every service that talks to PostgreSQL waits for the migration job and is stopped while it runs: in each file set an install
# makes (docker-compose.yml plus the PIPESHUB_COMPOSE_OVERRIDES that run PostgreSQL), rendered with every profile on, each
# service with a PostgreSQL address in its environment (a URL to postgres or pgbouncer, or PGHOST naming either or a socket
# directory), or that mounts the volume or host directory the postgres service has for its Unix socket or its data (a container
# reaches the socket only through a shared mount), depends on pipeshub-migrate with condition
# service_completed_successfully and restart true (tests/compose_migrate_order_test.sh shows what restart true does), unless it
# is named below with why it may run during the upgrade. Every compose file here that names the job
# or a PostgreSQL address must be in one of the file sets. Renders only (docker compose config): nothing is started.
# Needs docker compose v2.24.4 or later.
set -euo pipefail
cd "$(dirname "$0")/.."
DOCKER="${DOCKER:-docker}"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
for v in ADMIN NODE CONNECTORS INDEXING QUERY JOBS MIGRATE BACKUP KV MONITOR; do echo "PG_${v}_PASSWORD=pw"; done > "$work/env"
: > "$work/pgbackrest.env"
fail=0

file_sets=(
  docker-compose.yml
  docker-compose.yml:docker-compose.postgres-docstore.yml
  docker-compose.yml:docker-compose.postgres-docstore.yml:docker-compose.postgres-graph.yml
  docker-compose.yml:docker-compose.postgres-docstore.yml:docker-compose.postgres-backup.yml
  docker-compose.yml:docker-compose.postgres-only.yml
  docker-compose.yml:docker-compose.postgres-only.yml:docker-compose.postgres-backup.yml
  docker-compose.yml:docker-compose.postgres-only.yml:docker-compose.parsing.yml:docker-compose.postgres-only.parsing.yml
  docker-compose.yml:docker-compose.docstore-shadow.yml
)

# check.py RENDER FILE_SET: judges one rendered file set; check.py --self-check: the client detection on canned services.
cat > "$work/check.py" <<'EOF'
import json, os, re, sys
# A PostgreSQL address: a URL whose host is postgres or pgbouncer (with or without a login or port), user@host:port in any URL,
# or host:port/database (the exporter's DATA_SOURCE_URI).
PG = re.compile(r"postgres(ql)?(\+\w+)?://([^@/\s]*@)?(postgres|pgbouncer)([:/?\s]|$)|@(postgres|pgbouncer)(:\d|[/?]|$)|^(postgres|pgbouncer):\d+/")
# The postgres service's socket and data directories (/var/run/postgresql, /var/lib/postgresql/...): another container that mounts
# one reaches the server without an address.
SERVER_DIRS = re.compile(r"^/var/(run|lib)/postgresql(/|$)")
def server_mounts(services):
    return [(v["type"], v["source"]) for v in services.get("postgres", {}).get("volumes") or []
            if v.get("type") in ("volume", "bind") and v.get("source") and SERVER_DIRS.match(v.get("target", ""))]
def shares(m, mounts):
    src = m.get("source")
    if not src:
        return False
    if m.get("type") == "bind":     # the same host directory, or one inside or around it
        return any(t == "bind" and os.path.commonpath([src, s]) in (src, s) for t, s in mounts)
    return (m.get("type"), src) in mounts
def pghost(value):                  # PGHOST: a list of hosts; a path is a socket directory
    return any(h in ("postgres", "pgbouncer") or h.startswith("/") for h in str(value).split(","))
def client(name, s, mounts):
    env = s.get("environment") or {}
    if any(PG.search(str(v)) for v in env.values()) or pghost(env.get("PGHOST") or ""):
        return "talks to PostgreSQL"
    if name != "postgres" and any(shares(v, mounts) for v in s.get("volumes") or []):
        return "mounts the PostgreSQL socket or data directory"
    return None

if sys.argv[1] == "--self-check":
    server = {"volumes": [{"type": "volume", "source": "pg_data", "target": "/var/lib/postgresql/data"},
                          {"type": "bind", "source": "/srv/pg/run", "target": "/var/run/postgresql"}]}
    mounts = server_mounts({"postgres": server})
    env = lambda **e: {"environment": e}
    vol = lambda t, src: {"volumes": [{"type": t, "source": src, "target": "/x"}]}
    caught = [env(U="postgresql://postgres:5432/pipeshub"), env(U="postgres://postgres/pipeshub"),
              env(U="postgresql+psycopg://u:p@postgres/pipeshub"), env(U="postgres://u@pgbouncer:6432/x?sslmode=disable"),
              env(U="postgres://pgbouncer"), env(U="u:p@postgres:5432/x"), env(U="postgres:5432/pipeshub"),
              env(PGHOST="postgres"), env(PGHOST="other,pgbouncer"), env(PGHOST="/var/run/postgresql"),
              vol("volume", "pg_data"), vol("bind", "/srv/pg/run"), vol("bind", "/srv/pg"), vol("bind", "/srv/pg/run/sub")]
    missed = [env(DATA_STORE="postgres"), env(DOC_STORE="postgres"), env(U="redis://redis:6379"),
              env(U="postgresql://db.example.com/x"), env(U="postgresql://postgresx:5432/x"), env(REDIS_HOST="postgres"),
              env(PGHOST="db.example.com"), vol("volume", "other"), vol("bind", "/srv/pgx"), vol("bind", "/srv/pg/run2")]
    bad = [c for c in caught if not client("svc", c, mounts)] + [c for c in missed if client("svc", c, mounts)]
    for c in bad:
        print(f"FAIL the client detection gets this service wrong: {c}")
    print("ok   the client detection self-check" if not bad else "FAIL the client detection self-check")
    sys.exit(1 if bad else 0)

services, file_set = json.load(open(sys.argv[1]))["services"], sys.argv[2]
mounts = server_mounts(services)
EXEMPT = {
    "pg-backup": "a physical backup (pgBackRest over the server's socket, the data volume read-only): it neither changes the schema"
                 " nor reads it as the app does, and PostgreSQL takes an online backup while the database runs normally",
    "pg-restore-copy": "one-off containers of scripts/pg-restore.sh (scale 0, run with --no-deps): they restore a backup into a volume"
                       " of their own, apart from the live database",
    "postgres-exporter": "reads only server statistics as the monitor login; it watches the upgrade, so it runs during it",
    "pgbouncer-exporter": "reads only the pooler's statistics as the monitor login; it watches the upgrade, so it runs during it",
}
if "docker-compose.docstore-shadow.yml" in file_set:
    EXEMPT["pipeshub-ai"] = "shadow mode: users get MongoDB's answers, and the compared PostgreSQL reads are not awaited (libs/repositories/shadow.ts)"
bad = 0
for name, s in sorted(services.items()):
    how = None if name == "pipeshub-migrate" else client(name, s, mounts)
    if how is None:
        continue
    if name in EXEMPT:
        print(f"ok   {name} {how}, exempt: {EXEMPT[name]} ({file_set})")
        continue
    dep = (s.get("depends_on") or {}).get("pipeshub-migrate") or {}
    got = f"condition={dep.get('condition')} restart={dep.get('restart')}"
    if got == "condition=service_completed_successfully restart=True":
        print(f"ok   {name} waits for pipeshub-migrate and stops while it runs ({file_set})")
    else:
        print(f"FAIL {name} {how} but its pipeshub-migrate dependency is '{got}', wanted "
              f"'condition=service_completed_successfully restart=True' ({file_set})")
        bad = 1
sys.exit(bad)
EOF
python3 -I "$work/check.py" --self-check || fail=1

for set in "${file_sets[@]}"; do
  args=(); IFS=':' read -r -a files <<< "$set"
  for f in "${files[@]}"; do args+=(-f "$f"); done
  # On the command, not in --env-file: a variable the shell exports overrides the env file.
  if ! COMPOSE_PROFILES='*' PGBACKREST_ENV_FILE="$work/pgbackrest.env" $DOCKER compose --env-file "$work/env" -p "migrate-deps-$$" "${args[@]}" config --format json > "$work/c.json"; then
    echo "FAIL $set does not render"; fail=1; continue
  fi
  python3 -I "$work/check.py" "$work/c.json" "$set" || fail=1
done

covered=" ${file_sets[*]//:/ } "
for f in docker-compose*.yml; do
  grep -qE 'pipeshub-migrate|@(postgres|pgbouncer)([:/?]|$)|postgres(ql)?(\+[a-z]+)?://(postgres|pgbouncer)([:/?]|$)|PGHOST|/var/(run|lib)/postgresql' "$f" || continue
  if [[ "$covered" == *" $f "* ]]; then echo "ok   $f is in a file set"
  else echo "FAIL $f names the migration job, a PostgreSQL address or its socket or data directory but is in no file set of this test: add the set that uses it"; fail=1; fi
done
exit "$fail"

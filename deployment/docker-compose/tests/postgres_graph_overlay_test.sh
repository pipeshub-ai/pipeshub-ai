#!/usr/bin/env bash
# docker-compose.postgres-graph.yml, after docker-compose.postgres-docstore.yml: documents and graph on PostgreSQL, Redis and Qdrant
# kept. With every profile on, and with the profiles the installer derives for it, no MongoDB, Neo4j or ArangoDB service renders;
# PostgreSQL, PgBouncer, the migration job, Redis, Qdrant and the app do; the app selects PostgreSQL for documents and graph and
# keeps Redis and Qdrant. Renders only (docker compose config): nothing is started. Needs docker compose v2.29.1 or later.
set -euo pipefail
cd "$(dirname "$0")/.."
DOCKER="${DOCKER:-docker}"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
env_file="$work/env"
for v in ADMIN NODE CONNECTORS INDEXING QUERY JOBS MIGRATE BACKUP KV; do echo "PG_${v}_PASSWORD=pw"; done > "$env_file"
fail=0
check() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1: got '$2', wanted '$3'"; fail=1; fi; }
dc() { $DOCKER compose --env-file "$env_file" -p pgraph-$$ -f docker-compose.yml -f docker-compose.postgres-docstore.yml \
  -f docker-compose.postgres-graph.yml "$@"; }

# The profiles install.sh derives for this mode (DATA_STORE as the wizard leaves it, Redis broker and KV, the docstore override).
# Each function whole, a one-liner included (the .env readers opt_in_profiles calls come with it).
derived="$(for f in _saved_env_val _unquote env_assignments get_existing_val env_unquoted ai_mode_uses_bundled_server ai_mode_floor opt_in_profiles derive_compose_profiles; do
  awk -v fn="$f" 'index($0, fn "() {") == 1 {g = 1; s = NR} g {print} g && (/^}$/ || (NR == s && /}$/)) {exit}' install.sh
done)"
installer_profiles="$(ENV_FILE=/dev/null PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-docstore.yml:docker-compose.postgres-graph.yml \
  DATA_STORE=neo4j KV_STORE_TYPE=redis MESSAGE_BROKER=redis SANDBOX_MODE=broker bash -c "$derived"'
derive_compose_profiles')"
for profiles in '*' "$installer_profiles"; do
  services="$(COMPOSE_PROFILES="$profiles" dc config --services | sort)"
  check "no MongoDB, Neo4j or ArangoDB renders (profiles: $profiles)" "$(echo "$services" | grep -cxE 'mongodb|neo4j|arango' || true)" 0
  for s in postgres pgbouncer pipeshub-migrate redis qdrant pipeshub-ai; do
    check "$s renders (profiles: $profiles)" "$(echo "$services" | grep -cx "$s")" 1
  done
done
envs="$(COMPOSE_PROFILES='*' dc config --format json | python3 -c 'import json,sys; e=json.load(sys.stdin)["services"]["pipeshub-ai"]["environment"]; print(" ".join(k+"="+str(e.get(k)) for k in ("DOC_STORE","DATA_STORE","VECTOR_DB_TYPE","QDRANT_HOST","KV_STORE_TYPE","MESSAGE_BROKER")))')"
check "the app keeps documents and graph on PostgreSQL, vectors on Qdrant, KV and broker on Redis" "$envs" \
  "DOC_STORE=postgres DATA_STORE=postgres VECTOR_DB_TYPE=qdrant QDRANT_HOST=qdrant KV_STORE_TYPE=redis MESSAGE_BROKER=redis"
deps="$(COMPOSE_PROFILES='*' dc config --format json | python3 -c 'import json,sys; print(" ".join(sorted(json.load(sys.stdin)["services"]["pipeshub-ai"].get("depends_on", {}))))')"
check "the app waits on no MongoDB, Neo4j or ArangoDB" "$(echo "$deps" | tr ' ' '\n' | grep -cxE 'mongodb|neo4j|arango' || true)" 0
exit "$fail"

#!/usr/bin/env bash
# Runs graph integration tests against a throwaway, migrated PostgreSQL in Docker, the way pg-runtime.yml runs them, without a venv
# on the host and without touching a running install (its own containers, no published port, no volume; the server's data is in
# memory and goes with its container).
#   scripts/pg_graph_it_local.sh                               # every shared graph_db test file's PostgreSQL cases
#   scripts/pg_graph_it_local.sh -x --durations=0              # the same, with these pytest options added (no test path given)
#   scripts/pg_graph_it_local.sh tests/integration/graph_db/postgres/test_x.py -x   # given a path: these pytest arguments only, from backend/python
# Images (built by ./install.sh --build, or set): PG_IT_SERVER_IMAGE (pipeshubai/postgres:18-11), PG_IT_MIGRATE_IMAGE
# (pipeshubai/pipeshub-migrate:local, for backend/db's requirements) and PG_IT_APP_IMAGE (pipeshubai/pipeshub-ai:local, for
# backend/python's). The checkout's code is what runs; the images give only the interpreters and their packages. The test tools the
# app image lacks (dev.lock's packages it does not have at that version) are installed once, hash-checked, into PG_IT_CACHE (default
# ~/.cache/pipeshub/pg-graph-it), one folder per lock and image. DOCKER (default docker) is the client, e.g. DOCKER="sudo docker".
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
docker_cli=${DOCKER:-docker}
server_image=${PG_IT_SERVER_IMAGE:-pipeshubai/postgres:18-11}
migrate_image=${PG_IT_MIGRATE_IMAGE:-pipeshubai/pipeshub-migrate:local}
app_image=${PG_IT_APP_IMAGE:-pipeshubai/pipeshub-ai:local}
name="pxh-pg-graph-it-$$"
lock="$root/backend/python/requirements/dev.lock"
dk() { $docker_cli "$@"; }
cleanup() { dk rm -f "$name" >/dev/null 2>&1 || true; }
trap cleanup EXIT

given_path=0
for arg in "$@"; do
  [ -e "$root/backend/python/${arg%%::*}" ] && [[ "$arg" != -* ]] && { given_path=1; break; }
done
if [ "$given_path" = 0 ]; then
  mapfile -t files < <(cd "$root/backend/python" && python3 "$root/scripts/pg_shared_graph_files.py" --local)
  set -- "${files[@]}" -m integration -k 'postgres and not neo4j and not arango' "$@"
fi

app_id=$(dk image inspect --format '{{.Id}}' "$app_image")
deps="${PG_IT_CACHE:-$HOME/.cache/pipeshub/pg-graph-it}/$( (sha256sum "$lock"; echo "$app_id") | sha256sum | cut -c1-16)"
if [ ! -f "$deps/.done" ]; then
  mkdir -p "$deps"
  dk run --rm -u "$(id -u):$(id -g)" -v "$root:/repo:ro" -v "$deps:/deps" -e HOME=/tmp --entrypoint sh "$app_image" -c '
    set -e
    python3 - /repo/backend/python/requirements/dev.lock >/tmp/missing.lock <<"PY"
import re, sys
from importlib import metadata
have = {re.sub(r"[-_.]+", "-", d.metadata["Name"]).lower(): d.version for d in metadata.distributions()}
keep = False
for line in open(sys.argv[1]):
    if line[:1] not in (" ", "#", "\n", ""):
        name, _, version = line.split(" ")[0].partition("==")
        keep = have.get(re.sub(r"[-_.]+", "-", name).lower()) != version.split(";")[0]
    if keep:
        sys.stdout.write(line)
PY
    python3 -m pip install --quiet --no-deps --require-hashes --no-compile --target /deps -r /tmp/missing.lock'
  touch "$deps/.done"
fi

# The image's own entrypoint and init script (its roles) want every service password from .env; the stock entrypoint with no init
# script starts a bare server, and prepare_pg_test_db.sh creates the roles. No network but its own loopback: the other two
# containers join its namespace and reach it on 127.0.0.1, the only host prepare_pg_test_db.sh takes with its fixed password.
dk run -d --name "$name" --network none -e POSTGRES_HOST_AUTH_METHOD=trust -e PGDATA=/var/lib/postgresql/data \
  --tmpfs /var/lib/postgresql/data:rw,uid=999,gid=999 --tmpfs /docker-entrypoint-initdb.d:ro --entrypoint docker-entrypoint.sh "$server_image" postgres >/dev/null
for _ in $(seq 1 60); do
  dk exec "$name" pg_isready -q -h 127.0.0.1 -U postgres && break
  sleep 1
done
dk exec "$name" pg_isready -q -h 127.0.0.1 -U postgres || { dk logs "$name" >&2; echo "pg_graph_it_local: the server did not start" >&2; exit 1; }

exports=$(dk run --rm --network "container:$name" -u "$(id -u):$(id -g)" -v "$root:/repo:ro" -e HOME=/tmp \
  -e PG_ADMIN_URL=postgresql://postgres@127.0.0.1:5432/postgres -e PREPARE_PG_PYTHON=python \
  --entrypoint bash "$migrate_image" /repo/scripts/prepare_pg_test_db.sh pipeshub_graph_it)
env_args=()
while IFS= read -r line; do
  [[ "$line" == export\ * ]] && env_args+=(-e "${line#export }")
done <<<"$exports"

dk run --rm --network "container:$name" -u "$(id -u):$(id -g)" -v "$root:/repo:ro" -v "$deps:/deps:ro" -w /repo/backend/python \
  -e HOME=/tmp -e PYTHONPATH=/repo/backend/python:/deps -e PYTHONDONTWRITEBYTECODE=1 -e REQUIRE_SERVICES=1 "${env_args[@]}" \
  --entrypoint python3 "$app_image" -m pytest -p no:cacheprovider --timeout=600 -rs "$@"

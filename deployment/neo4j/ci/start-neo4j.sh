#!/usr/bin/env bash
# Starts a Neo4j through the memory wrapper for the CI jobs and the local gates, and waits until it answers.
#   start-neo4j.sh <small|default|MiB> <host port> <container name>
# small = the smallest container the wrapper accepts (its own dry run says which); default = 4 GiB, as Compose runs it.
# The password is ensure-it-pass; the lock timeout and plan-cache settings are those of the integration compose file.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WRAPPER="$HERE/../../docker-compose/neo4j/memory-entrypoint.sh"
size="$1" port="$2" name="$3"
case "$size" in
  small)
    dir="$(mktemp -d)"; echo $((16384 * 1048576)) > "$dir/memory.max"
    # The signed configuration is the worst case, a node with 8 or more CPUs (8 GC threads, L_min 3977 MiB); a 4-CPU CI runner would
    # otherwise run the smaller 4-CPU one (3953 MiB, 4 GC threads). So the wrapper is told 8 CPUs here.
    mib="$(PIPESHUB_NPROC=8 PIPESHUB_NEO4J_MEMORY_DRY_RUN=1 PIPESHUB_CGROUP_ROOT="$dir" PIPESHUB_PROC_CGROUP="$dir/none" sh "$WRAPPER" 2>/dev/null | sed -n 's/^l_min=//p')"; rm -rf "$dir"
    export START_NEO4J_NPROC=8 ;;
  default) mib=4096 ;;
  *) mib="$size" ;;
esac
docker rm -f -v "$name" >/dev/null 2>&1 || true
docker run -d --name "$name" -m "${mib}m" --memory-swap "${mib}m" -p "127.0.0.1:${port}:7687" \
  ${START_NEO4J_NPROC:+-e PIPESHUB_NPROC=$START_NEO4J_NPROC} ${START_NEO4J_EXTRA:-} -e NEO4J_AUTH=neo4j/ensure-it-pass -e NEO4J_ACCEPT_LICENSE_AGREEMENT=yes -e 'NEO4J_PLUGINS=["apoc"]' \
  -e 'NEO4J_dbms_security_procedures_unrestricted=apoc.*' -e NEO4J_dbms_cypher_min__replan__interval=30m -e NEO4J_db_lock_acquisition_timeout=10s \
  -v "$WRAPPER:/pipeshub/memory-entrypoint.sh:ro" --entrypoint tini neo4j:5.26.0 -g -- /pipeshub/memory-entrypoint.sh neo4j >/dev/null
for _ in $(seq 1 90); do
  # The probe runs in a client container, not in the database's cgroup.
  docker exec "$name" wget -q --spider http://localhost:7474 2>/dev/null && { sleep 5; docker logs "$name" 2>&1 | grep 'neo4j memory:' || true; exit 0; }
  sleep 2
done
docker logs "$name" 2>&1 | tail -30 || true; docker rm -f -v "$name" >/dev/null 2>&1; exit 1

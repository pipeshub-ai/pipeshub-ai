#!/usr/bin/env bash
# the JVM's native memory (everything outside the heap, as NMT reports it) stays within the reserve the wrapper
# budgets, at 4, 32, 96 and 128 CPUs. A node with that many CPUs is simulated with -XX:ActiveProcessorCount and PIPESHUB_NPROC
# (the wrapper reads the CPU count from the cgroup and nproc; the container here has the host's).
#   native-cpus.sh <container name> <host port> [cpus...]       (default 4 32 96 128; limit LIMIT_MIB, default the wrapper's l_min)
# Prints one line per CPU count: `NATIVE cpus=N budget=B MiB nmt_outside_heap=M MiB direct=D` and exits 1 when M exceeds B.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WRAPPER="$HERE/../../docker-compose/neo4j/memory-entrypoint.sh"
name=$1 port=$2; shift 2
cpus_list=("${@:-4 32 96 128}"); [ $# -gt 0 ] || cpus_list=(4 32 96 128)
wrapper_field() { # wrapper_field FIELD LIMIT_MIB CPUS: one value of the wrapper's dry run in a fake cgroup of that size
  local d; d=$(mktemp -d); echo $(($2 * 1048576)) > "$d/memory.max"
  PIPESHUB_NPROC=$3 PIPESHUB_NEO4J_MEMORY_DRY_RUN=1 PIPESHUB_CGROUP_ROOT="$d" PIPESHUB_PROC_CGROUP="$d/none" sh "$WRAPPER" 2>/dev/null | sed -n "s/^$1=//p"; rm -rf "$d"
}
rc=0
for cpus in "${cpus_list[@]}"; do
  limit=${LIMIT_MIB:-$(wrapper_field l_min 8192 "$cpus")}
  docker rm -f -v "$name" >/dev/null 2>&1 || true
  docker run -d --name "$name" -m "${limit}m" --memory-swap "${limit}m" -p "127.0.0.1:${port}:7687" \
    -e NEO4J_AUTH=neo4j/ensure-it-pass -e NEO4J_ACCEPT_LICENSE_AGREEMENT=yes -e PIPESHUB_NPROC="$cpus" \
    -e NEO4J_server_jvm_additional="-XX:ActiveProcessorCount=$cpus -XX:NativeMemoryTracking=summary" \
    -v "$WRAPPER:/pipeshub/memory-entrypoint.sh:ro" --entrypoint tini neo4j:5.26.0 -g -- /pipeshub/memory-entrypoint.sh neo4j >/dev/null
  for _ in $(seq 1 90); do docker exec "$name" wget -q --spider http://localhost:7474 2>/dev/null && break; sleep 2; done
  "${PYTHON:-python3}" - "$port" "$cpus" <<'PY' || { echo "FAIL cpus=$cpus: the concurrent readers did not run cleanly" >&2; rc=1; }
import sys, threading, time
from neo4j import GraphDatabase
port, cpus = sys.argv[1], int(sys.argv[2])
drv = GraphDatabase.driver(f"bolt://127.0.0.1:{port}", auth=("neo4j", "ensure-it-pass"))
with drv.session() as s:
    for b in range(15):  # each statement stays within the per-transaction cap
        s.run("UNWIND range($lo, $lo + 9999) AS i CREATE (:R {id: i, g: i % 500, name: 'n' + toString(i)})", lo=b * 10000 + 1).consume()
stop = time.time() + 90
reads, errors, refused = [0], [], [0]
lock = threading.Lock()
def work(k):
    try:
        with drv.session() as s:
            while time.time() < stop:
                try:
                    s.run("MATCH (a:R) WHERE a.g = $g WITH a ORDER BY a.name RETURN count(a), collect(a.id)[..100]", g=(k * 7) % 500).consume()
                    with lock:
                        reads[0] += 1
                except Exception as exc:  # the pool's refusal of a heavy statement is expected here; anything else is not
                    with lock:
                        if "memory" in str(exc).lower() and "threshold" in str(exc).lower() or "MemoryLimitExceeded" in str(exc):
                            refused[0] += 1
                        else:
                            errors.append(f"{type(exc).__name__}: {str(exc)[:100]}")
    except Exception as exc:  # the reader could not even connect
        with lock:
            errors.append(f"{type(exc).__name__}: {str(exc)[:100]}")
ts = [threading.Thread(target=work, args=(k,)) for k in range(24)]
[t.start() for t in ts]; [t.join() for t in ts]
print(f"READERS reads={reads[0]} refused={refused[0]} errors={len(errors)}", flush=True)
if errors or reads[0] == 0:
    print(f"FAIL the concurrent readers did not run cleanly: {errors[:3]}", file=sys.stderr)
    sys.exit(1)
PY
  pid=$(docker exec "$name" sh -c 'pgrep -f org.neo4j | head -1')
  nmt=$(docker exec -u neo4j "$name" jcmd "$pid" VM.native_memory summary scale=MB)
  total=$(sed -n 's/^Total: reserved=[0-9]*MB, committed=\([0-9]*\)MB.*/\1/p' <<<"$nmt" | sed -n 1p)
  heap=$(sed -n 's/^-  *Java Heap (reserved=[0-9]*MB, committed=\([0-9]*\)MB).*/\1/p' <<<"$nmt" | sed -n 1p)
  # Both readings must be numbers: an empty one would read as 0 in the arithmetic below and the check would pass without measuring anything.
  [[ "$total" =~ ^[0-9]+$ && "$heap" =~ ^[0-9]+$ ]] || { echo "FAIL cpus=$cpus: no native memory reading (total '${total}', heap '${heap}'): jcmd VM.native_memory printed something else" >&2; rc=1; docker rm -f -v "$name" >/dev/null 2>&1; continue; }
  outside=$((total - heap))
  native=$(wrapper_field reserve "$limit" "$cpus")
  allowed=$((native - limit * 10 / 100))
  echo "NATIVE cpus=$cpus limit=${limit}m budget=${allowed}MiB nmt_outside_heap=${outside}MiB (total ${total}, heap ${heap})"
  [ "$outside" -le "$allowed" ] || { echo "FAIL cpus=$cpus: native memory ${outside} MiB exceeds the budgeted ${allowed} MiB" >&2; rc=1; }
  docker rm -f -v "$name" >/dev/null 2>&1
done
exit $rc

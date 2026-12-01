#!/usr/bin/env bash
# Neo4j sized from its container (deployment/docker-compose/neo4j/memory-entrypoint.sh), in real neo4j containers.
#
#   settings   at 2G and 3G the wrapper starts Neo4j with the derived settings (read back with SHOW SETTINGS), applies an
#              operator's size over the derived one, refuses a container below the minimum, and exits with the reason.
#   oom        negative control, two load shapes (write-heavy scans, and large UNWIND writes with KH-style walks), each with a
#              3G container: the stock fixed sizes (2G heap + 1G page cache) are OOM-killed; the derived sizes survive the same
#              load: still running, 0 restarts, 0 cgroup OOM kills (memory.events), 0 JVM OutOfMemoryError exits, and anonymous plus kernel
#              memory (memory.stat anon + kernel, sampled every second from the host cgroup) <= 90% of the limit. memory.peak is only
#              reported: it counts reclaimable file cache and sits at the limit in any write-heavy run.
#
# usage: neo4j_memory_test.sh settings|oom|all        env: PREFIX (container prefix, default neo4jmem; no host port is published),
#        NEO4J_IMAGE, DOCKER ("sudo -n docker" if the socket needs it), ROUNDS (read rounds in the load, default 3),
#        REPEATS (derived-arm repeats per shape, default 1), SHAPES (default "write unwind")
# Every container is named ${PREFIX}-* and removed with its volumes on exit. At most 4 GiB each, at most 2 containers at a time
# (the database and one client container that runs every cypher-shell).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WRAPPER="$HERE/../neo4j/memory-entrypoint.sh"
DOCKER="${DOCKER:-docker}"
PREFIX="${PREFIX:-neo4jmem}"
IMAGE="${NEO4J_IMAGE:-neo4j:5.26.0}"
ROUNDS="${ROUNDS:-3}"
REPEATS="${REPEATS:-1}"
SHAPES="${SHAPES:-write unwind}"
ANON_MAX_PERCENT=90  # of the container limit
PASS=neo4jmemtest-pass
NET="${PREFIX}-net"
fail=0

cleanup() {
  $DOCKER ps -aq --filter "name=^${PREFIX}-" | xargs -r $DOCKER rm -f -v >/dev/null 2>&1 || true
  $DOCKER network rm "$NET" >/dev/null 2>&1 || true
}
trap cleanup EXIT
cleanup
$DOCKER network create "$NET" >/dev/null

check() { # check <name> <expected> <actual>
  if [[ "$2" == "$3" ]]; then echo "ok   $1"; else echo "FAIL $1: want '$2' got '$3'"; fail=1; fi
}

CL="${PREFIX}-cl"
client() { # one client container for every cypher-shell: never inside the database's cgroup
  $DOCKER inspect "$CL" >/dev/null 2>&1 || $DOCKER run -d --name "$CL" --network "$NET" -m 2g --entrypoint sleep "$IMAGE" infinity >/dev/null
}
cypher() { # cypher <container> <query>
  client
  $DOCKER exec "$CL" cypher-shell -a "bolt://$1:7687" -u neo4j -p "$PASS" --format plain "$2"
}

wait_ready() { # wait_ready <container> <seconds>
  local i
  for ((i = 0; i < $2; i++)); do
    cypher "$1" "RETURN 1" >/dev/null 2>&1 && return 0
    [[ "$($DOCKER inspect -f '{{.State.Running}}' "$1")" == true ]] || return 1
    sleep 2
  done
  return 1
}

# start <name> <memory> [docker args...] [-- command args...]: the stock entrypoint unless the caller passes --entrypoint
start() {
  local name="${PREFIX}-$1" mem="$2"; shift 2
  local opts=() cmd=()
  while (( $# )) && [[ "$1" != -- ]]; do opts+=("$1"); shift; done
  (( $# )) && shift; cmd=("$@")
  $DOCKER run -d --name "$name" --network "$NET" --network-alias "$name" -m "$mem" --memory-swap "$mem" \
    -e NEO4J_AUTH="neo4j/$PASS" -e NEO4J_ACCEPT_LICENSE_AGREEMENT=yes "${opts[@]}" "$IMAGE" "${cmd[@]}" >/dev/null
}

setting() { # setting <container> <name> -> the value SHOW SETTINGS prints, e.g. 1.11GiB
  cypher "$1" "SHOW SETTINGS YIELD name, value WHERE name = '$2' RETURN value" | tail -1 | tr -d '"'
}

to_mib() { awk -v v="$1" 'BEGIN { n = v + 0; if (v ~ /GiB/) n *= 1024; else if (v ~ /KiB/) n /= 1024; else if (v ~ /B$/ && v !~ /MiB/) n /= 1048576; printf "%d", n }'; }

within() { # within <name> <want MiB> <got text>: SHOW SETTINGS rounds to 3 significant digits, so allow 1%
  local got; got="$(to_mib "$3")"
  if awk -v w="$2" -v g="$got" 'BEGIN { d = w - g; if (d < 0) d = -d; exit !(d <= w * 0.01 + 1) }'; then echo "ok   $1 ($3 ~ $2m)"; else echo "FAIL $1: want ~${2}m got $3"; fail=1; fi
}

# derived <limit MiB> [env...]: what the wrapper computes for a container of that limit (its own dry run, on a fake cgroup file)
derived() {
  local dir; dir="$(mktemp -d)"; echo $(($1 * 1048576)) > "$dir/memory.max"; shift
  env -i PATH="$PATH" "$@" PIPESHUB_NEO4J_MEMORY_DRY_RUN=1 PIPESHUB_CGROUP_ROOT="$dir" PIPESHUB_PROC_CGROUP="$dir/none" sh "$WRAPPER" 2>/dev/null
  rm -rf "$dir"
}
field() { grep "^$2=" <<<"$1" | cut -d= -f2-; }

wrapper_args=(--entrypoint tini -v "$WRAPPER:/pipeshub/memory-entrypoint.sh:ro")
wrapped() { # wrapped <name> <memory> [docker args...]: start Neo4j through the wrapper
  local n="$1" m="$2"; shift 2
  start "$n" "$m" "${wrapper_args[@]}" "$@" -- -g -- /pipeshub/memory-entrypoint.sh neo4j
}

settings() {
  local mem mib name want
  for mib in "$(field "$(derived 6000)" l_min)" 4000 4096; do   # exactly the smallest size, above it, and the Compose default
    mem=$mib; name="${PREFIX}-s${mem}"
    wrapped "s${mem}" "${mib}m"
    wait_ready "$name" 60 || { echo "FAIL ${mem}m did not start"; $DOCKER logs "$name" 2>&1 | tail -20; fail=1; continue; }
    want="$(derived "$mib")"
    within "${mem}m heap max" "$(field "$want" heap_max)" "$(setting "$name" server.memory.heap.max_size)"
    within "${mem}m heap initial" "$(field "$want" heap_initial)" "$(setting "$name" server.memory.heap.initial_size)"
    within "${mem}m page cache" "$(field "$want" page_cache)" "$(setting "$name" server.memory.pagecache.size)"
    within "${mem}m transaction pool" "$(field "$want" tx_pool)" "$(setting "$name" dbms.memory.transaction.total.max)"
    # The running JVM's own command line, not the configuration: a bootloader that drops -Xmx still shows the derived size in
    # SHOW SETTINGS (JAVA_OPTS made the JVM run at 25 % of the container).
    flags="$($DOCKER exec "$name" sh -c 'pid=$(pgrep -f org.neo4j | head -1); tr "\0" "\n" < /proc/$pid/cmdline')"
    jvm() { awk -v p="$1" 'index($0, p) == 1 { print; found = 1; exit } END { if (!found) print "(absent)" }' <<<"$flags"; }
    check "${mem}m the JVM has the derived maximum heap" "-Xmx$(( $(field "$want" heap_max) * 1024 ))k" "$(jvm -Xmx)"
    check "${mem}m the JVM has the derived initial heap" "-Xms$(( $(field "$want" heap_initial) * 1024 ))k" "$(jvm -Xms)"
    check "${mem}m the heap is pre-touched" "-XX:+AlwaysPreTouch" "$(jvm -XX:+AlwaysPreTouch)"
    check "${mem}m direct memory flag reaches the JVM" "-XX:MaxDirectMemorySize=$(field "$want" direct)m" "$(jvm -XX:MaxDirectMemorySize=)"
    for nflag in -XX:ReservedCodeCacheSize=192m -XX:MaxMetaspaceSize=256m; do check "${mem}m the JVM has $nflag" "$nflag" "$(jvm "$nflag")"; done
    check "${mem}m GC threads are capped" "-XX:ParallelGCThreads=$(field "$want" gc_threads)" "$(jvm -XX:ParallelGCThreads=)"
    check "${mem}m exits on out-of-memory" "-XX:+ExitOnOutOfMemoryError" "$(jvm -XX:+ExitOnOutOfMemoryError)"
    within "${mem}m per-transaction cap" "$(field "$want" tx_cap)" "$(setting "$name" db.memory.transaction.max)"
    $DOCKER rm -f -v "$name" >/dev/null
  done

  # An operator's own JVM option and ours both reach the real JVM (one setting each, the operator's first).
  name="${PREFIX}-sjvm"
  wrapped sjvm 4096m -e NEO4J_server_jvm_additional="-Dpipeshub.probe=1 -XX:+UseStringDeduplication"
  wait_ready "$name" 60 || { echo "FAIL operator JVM options did not start"; $DOCKER logs "$name" 2>&1 | tail; fail=1; }
  flags="$($DOCKER exec "$name" sh -c 'pid=$(pgrep -f org.neo4j | head -1); tr "\0" "\n" < /proc/$pid/cmdline')"
  for want_flag in -Dpipeshub.probe=1 -XX:+UseStringDeduplication -XX:+ExitOnOutOfMemoryError -XX:ReservedCodeCacheSize=192m -XX:MaxMetaspaceSize=256m; do
    check "operator JVM options: $want_flag reaches the JVM" "$want_flag" "$(awk -v p="$want_flag" 'index($0, p) == 1 { print; found = 1; exit } END { if (!found) print "(absent)" }' <<<"$flags")"
  done
  $DOCKER rm -f -v "$name" >/dev/null

  # A host cgroup namespace (Docker's default-cgroupns-mode=host): the container's own limit is still found, not the host's memory.
  name="${PREFIX}-shost"
  wrapped shost 4000m --cgroupns=host
  wait_ready "$name" 60 || { echo "FAIL cgroupns=host did not start"; $DOCKER logs "$name" 2>&1 | tail -20; fail=1; }
  want="$(derived 4000)"
  within "cgroupns=host heap max" "$(field "$want" heap_max)" "$(setting "$name" server.memory.heap.max_size)"
  within "cgroupns=host page cache" "$(field "$want" page_cache)" "$(setting "$name" server.memory.pagecache.size)"
  $DOCKER rm -f -v "$name" >/dev/null

  # An operator's size is kept and the rest derived from what remains.
  name="${PREFIX}-sov"
  wrapped sov 4000m -e NEO4J_server_memory_heap_max__size=1800m
  wait_ready "$name" 60 || { echo "FAIL override did not start"; $DOCKER logs "$name" 2>&1 | tail; fail=1; }
  want="$(derived 4000 NEO4J_server_memory_heap_max__size=1800m)"
  within "operator heap kept" 1800 "$(setting "$name" server.memory.heap.max_size)"
  within "page cache from what remains" "$(field "$want" page_cache)" "$(setting "$name" server.memory.pagecache.size)"
  $DOCKER rm -f -v "$name" >/dev/null

  # Too small: the container stops with the reason, it does not start and die later.
  name="${PREFIX}-ssmall"
  wrapped ssmall 1g
  sleep 6
  check "1g container exits" "false" "$($DOCKER inspect -f '{{.State.Running}}' "$name")"
  check "1g container exit code" "1" "$($DOCKER inspect -f '{{.State.ExitCode}}' "$name")"
  grep -q "too small for Neo4j: it needs at least $(field "$(derived 6000)" l_min) MiB" < <($DOCKER logs "$name" 2>&1) && echo "ok   1g says why" || { echo "FAIL 1g does not say why"; fail=1; }
  $DOCKER rm -f -v "$name" >/dev/null
}

# The load: two shapes. Each runs from the client container, plus tools in the database's own cgroup (one cypher-shell JVM
# each, as an operator's docker exec is).
running() { [[ "$($DOCKER inspect -f '{{.State.Running}}' "$1" 2>/dev/null)" == true ]]; }

load_write() { # parallel writes, a scan that fills the page cache, concurrent memory-heavy reads
  local db="$1" w i r p
  for w in 1 2 3 4; do
    ( for i in $(seq 0 19); do
        cypher "$db" "UNWIND range(1, 20000) AS i CREATE (:T {id: i + (${w} * 100 + ${i}) * 20000, s: reduce(a = '', k IN range(1, 20) | a + 'abcdefghij') + toString(i)})" >>"$OUT/w.$w" 2>&1 || true
      done ) &
  done
  wait
  running "$db" || return 0
  cypher "$db" "MATCH (n:T) RETURN count(n), sum(size(n.s))" >/dev/null 2>&1 || true
  for r in $(seq 1 "$ROUNDS"); do
    for p in 1 2 3 4 5 6 7 8; do cypher "$db" "MATCH (n:T) WITH collect(n.s) AS a RETURN size(a)" >>"$OUT/q.$p" 2>&1 & done
    for i in 1 2 3; do $DOCKER exec "$db" cypher-shell -u neo4j -p "$PASS" "RETURN 1" >/dev/null 2>&1 || true; done
    wait
    running "$db" || return 0
  done
}

load_unwind() { # large UNWIND writes under a 3-level tree, then KH-style walks with DISTINCT/ORDER BY/collect and a big sort
  local db="$1" w i r p
  cypher "$db" "UNWIND range(1, 50) AS g CREATE (:G {id: g})" >/dev/null 2>&1 || true
  cypher "$db" "MATCH (g:G) UNWIND range(1, 20) AS f CREATE (:F {id: g.id * 100 + f})-[:IN]->(g)" >/dev/null 2>&1 || true
  cypher "$db" "CREATE INDEX f_id IF NOT EXISTS FOR (n:F) ON (n.id)" >/dev/null 2>&1 || true
  for w in 1 2 3 4; do
    ( for i in $(seq 0 29); do
        cypher "$db" "UNWIND range(1, 25000) AS i WITH i, (${w} * 100 + ${i}) * 25000 + i AS k
            MATCH (f:F {id: (k % 50 + 1) * 100 + (k % 20) + 1})
            CREATE (:T {id: k, s: reduce(a = '', x IN range(1, 40) | a + 'abcdefghij') + toString(k)})-[:IN]->(f)" >>"$OUT/w.$w" 2>&1 || true
      done ) &
  done
  wait
  running "$db" || return 0
  for r in $(seq 1 "$ROUNDS"); do
    for p in 1 2 3 4 5 6; do
      cypher "$db" "MATCH (g:G {id: $p})<-[:IN*1..3]-(n) WITH DISTINCT n ORDER BY n.id DESC WITH collect({id: n.id, s: n.s}) AS rows RETURN size(rows)" >>"$OUT/q.$p" 2>&1 &
    done
    cypher "$db" "MATCH (n:T) WITH n ORDER BY n.s DESC LIMIT 200000 RETURN count(*)" >>"$OUT/q.sort" 2>&1 &
    $DOCKER exec "$db" cypher-shell -u neo4j -p "$PASS" "MATCH (n:T) WHERE n.id % 7 = 0 WITH collect(n.s) AS a RETURN size(a)" >>"$OUT/q.exec" 2>&1 || true
    for i in 1 2; do $DOCKER exec "$db" cypher-shell -u neo4j -p "$PASS" "RETURN 1" >/dev/null 2>&1 || true; done
    wait
    running "$db" || return 0
  done
}

# oom_arm <stock|derived> <shape> <memory>: one load against one fresh container. Sets OOM_RESULT (the facts) and OOM_VERDICT
# (survived|died). The database's cgroup is read from the host (a docker exec would add a process to it), once a second.
oom_arm() {
  local arm="$1" shape="$2" mem="$3" name="${PREFIX}-db"
  OUT="$(mktemp -d)"; export OUT
  $DOCKER rm -f -v "$name" >/dev/null 2>&1 || true
  if [[ $arm == stock ]]; then
    start db "$mem" -e NEO4J_server_memory_heap_initial__size=1G -e NEO4J_server_memory_heap_max__size=2G -e NEO4J_server_memory_pagecache_size=1G
  else
    wrapped db "$mem"
  fi
  wait_ready "$name" 90 || { echo "FAIL $arm/$shape did not start"; $DOCKER logs "$name" 2>&1 | tail; fail=1; OOM_VERDICT=died; return; }
  local id cg peak=0 anon=0 v a
  id="$($DOCKER inspect -f '{{.Id}}' "$name")"; cg="/sys/fs/cgroup/system.slice/docker-${id}.scope"
  [[ -r "$cg/memory.stat" ]] || { echo "FAIL the container's cgroup is not readable at $cg"; fail=1; }
  cypher "$name" "CREATE INDEX t_id IF NOT EXISTS FOR (n:T) ON (n.id)" >/dev/null 2>&1 || true
  "load_${shape}" "$name" &
  local lp=$!
  while kill -0 "$lp" 2>/dev/null; do
    v="$(cat "$cg/memory.peak" 2>/dev/null || echo 0)"; (( v > peak )) && peak=$v
    a="$(awk '$1 == "anon" || $1 == "kernel" { n += $2 } END { print n + 0 }' "$cg/memory.stat" 2>/dev/null || echo 0)"; [[ "$a" =~ ^[0-9]+$ ]] && (( a > anon )) && anon=$a
    sleep 1
  done
  wait "$lp" || true
  local limit state oomk jvm_oom exceeded
  limit="$($DOCKER inspect -f '{{.HostConfig.Memory}}' "$name")"
  state="$($DOCKER inspect -f 'running={{.State.Running}} oomkilled={{.State.OOMKilled}} exit={{.State.ExitCode}} restarts={{.RestartCount}}' "$name")"
  oomk="$(awk '$1 == "oom_kill" { print $2 }' "$cg/memory.events" 2>/dev/null || echo 0)"
  jvm_oom="$($DOCKER logs "$name" 2>&1 | grep -c 'OutOfMemoryError' || true)"
  exceeded="$(cat "$OUT"/q.* "$OUT"/w.* 2>/dev/null | grep -cE 'MemoryLimitExceeded|threshold reached|transaction memory' || true)"
  OOM_RESULT="$state cgroup_oom_kill=$oomk jvm_oom_lines=$jvm_oom anon_max=$anon anon_pct=$(( anon * 1000 / limit / 10 )).$(( anon * 1000 / limit % 10 )) peak_pct=$(( peak * 100 / limit )) (reported only) refusals=$exceeded"
  echo "     $arm/$shape at $mem: $OOM_RESULT"
  OOM_ANON_PM=$(( anon * 1000 / limit )); OOM_OOMK="$oomk"; OOM_JVM_OOM="$jvm_oom"; OOM_STATE="$state"
  if [[ "$state" == "running=true oomkilled=false exit=0 restarts=0" && "$oomk" == 0 && "$jvm_oom" == 0 ]]; then OOM_VERDICT=survived; else OOM_VERDICT=died; fi
  rm -rf "$OUT"
  $DOCKER rm -f -v "$name" >/dev/null
}

oom() {
  local mem=3g shape rep smallest
  smallest="$(field "$(derived 6000)" l_min)m"   # the derived sizes run at the smallest size the wrapper accepts
  for shape in $SHAPES; do
    # The negative control: the load can kill the stock split. Whether it does on a given run depends on how much of the page cache the runner
    # lets the JVM touch (93.2 % and survived once, 98-100 % and killed in every other run), so it gets up to STOCK_TRIES runs and must kill once.
    for try in $(seq 1 "${STOCK_TRIES:-3}"); do
      oom_arm stock "$shape" "$mem"
      [[ "$OOM_VERDICT" == died ]] && break
      echo "     stock/$shape survived try $try of ${STOCK_TRIES:-3} (anon ${OOM_ANON_PM}/1000 of the limit): trying again"
    done
    check "$shape: the stock sizes (2G heap + 1G page cache) are killed at $mem" "died" "$OOM_VERDICT"
    check "$shape: the stock sizes are OOM-killed by the cgroup, not stopped some other way" "true" "$([[ "$OOM_STATE" == *oomkilled=true* || "$OOM_OOMK" -gt 0 ]] && echo true || echo false)"
    # Claimed: the stock sizes die at 3g (above); the derived sizes survive at the smallest size with anonymous memory under the gate.
    # NOT claimed: that the derivation separates from the stock split at the smallest size (measured: stock 84-91 %, derived 83 %).
    for rep in $(seq 1 "$REPEATS"); do
      oom_arm derived "$shape" "$smallest"
      check "$shape #$rep: the derived sizes survive the same load at the smallest size (running, 0 restarts, 0 cgroup OOM kills, 0 JVM OutOfMemoryError)" "survived" "$OOM_VERDICT"
      shown="$(( OOM_ANON_PM / 10 )).$(( OOM_ANON_PM % 10 ))"  # one decimal: 90.9 % must not pass as 90
      if (( OOM_ANON_PM <= ANON_MAX_PERCENT * 10 )); then echo "ok   $shape #$rep: anonymous memory ${shown}% <= ${ANON_MAX_PERCENT}.0% of the limit"; else echo "FAIL $shape #$rep: anonymous memory ${shown}% > ${ANON_MAX_PERCENT}.0% of the limit"; fail=1; fi
    done
  done
}

case "${1:-all}" in
  settings) settings ;;
  oom) oom ;;
  all) settings; oom ;;
  *) echo "usage: $0 settings|oom|all" >&2; exit 2 ;;
esac
(( fail == 0 )) && echo "neo4j_memory_test: PASS" || { echo "neo4j_memory_test: FAIL"; exit 1; }

#!/usr/bin/env bash
# The provider suites in sequence against ONE long-lived Neo4j started through the memory wrapper at its smallest size
# (PHASE=suites), then the heap rule on a store of its own per measured step (PHASE=measure). Both by default.
#
# SUITES: after every step on the long-lived store, each gate is checked and a miss fails the run: the suite passed (rc 0), no skipped test
# beyond the allowed ones, 0 cgroup OOM kills, the container running with 0 restarts, 0 JVM OutOfMemoryError, anonymous plus kernel memory
# (memory.stat anon + kernel, sampled each second from the host cgroup) <= 90.0 % of the limit, GC time < 5 % of the step's own wall time (the change
# in jstat GCT over the change in JVM uptime since the step before). One store, not one per suite: heap and native memory grow with a store's
# history, and that is where a floor that held on fresh stores failed. The live set after GC is printed for each step but is NOT
# gated there: on this store it holds what the suites themselves sent, test-only Cypher included (154 MiB of ANTLR alone), see heap_rule.py.
#
# MEASURE: the heap rule (heap >= live / 0.75 + pool) for EVERY step, on a fresh store per step. Each suite step wrote a log of
# the Cypher texts it sent, with who sent each (tests/query_text_log.py); the texts product code sent are replayed (EXPLAIN) on a fresh
# store at the smallest size, REPLAY_ROUNDS times, with a full collection after each round, and heap_rule.py judges the maximum live set
# of the rounds. Also the union of all steps ("all"), and then, on that union's store, aged by product texts only, the pool-saturating load
# of neo4j_memory_test.sh (pool-load.py): at most 2 organic Full GCs, GC share <= 10 %, each Full GC recovers to <= 75 % (gc_stats.py).
#   lmin-sequence.sh                 (from the repository root; backend/python deps installed; ArangoDB at ARANGO_IT_URL)
# env: NAME (container, default neo4j-lmin), PORT (17963; the measure stores use PORT+1), HISTDIR (default $RUNNER_TEMP or /tmp), STEPS (default all
# five), PHASE (suites|measure|both), REPLAY_ROUNDS (10), PERM_GEN_SEED (a seed for the generated permission worlds)
set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
CI="$ROOT/deployment/neo4j/ci"
NAME="${NAME:-neo4j-lmin}" PORT="${PORT:-17963}" HIST="${HISTDIR:-${RUNNER_TEMP:-/tmp}}"
STEPS="${STEPS:-gprov gperm viewer kh kh_legacy}"
PHASE="${PHASE:-both}"
ANON_MAX_PERMILLE=900 GC_MAX_PERMILLE=50
fail=0
phase_suites() {
bash "$CI/start-neo4j.sh" small "$PORT" "$NAME" >&2 || exit 1
limit="$(docker inspect -f '{{.HostConfig.Memory}}' "$NAME")"
cg="/sys/fs/cgroup/system.slice/docker-$(docker inspect -f '{{.Id}}' "$NAME").scope"
# A gate that cannot read the container's cgroup would pass without measuring (anon 0 %, no kills): refuse to run instead.
[ -r "$cg/memory.stat" ] && [ -r "$cg/memory.events" ] || { echo "FAIL the container's cgroup is not readable at $cg: the memory gate cannot measure" >&2; docker rm -f -v "$NAME" >/dev/null 2>&1; exit 1; }
export NEO4J_IT_URI="bolt://127.0.0.1:$PORT" NEO4J_IT_PASSWORD=ensure-it-pass ARANGO_IT_PASSWORD="${ARANGO_IT_PASSWORD:-ensure-it-pass}"
export ARANGO_IT_URL="${ARANGO_IT_URL:-http://127.0.0.1:17902}"
# The suites that read the *_TEST_* names run on the same stores (their passwords default to "testpassword", which skipped 178 tests).
export NEO4J_TEST_URI="$NEO4J_IT_URI" NEO4J_TEST_PASSWORD="$NEO4J_IT_PASSWORD" ARANGO_TEST_URL="$ARANGO_IT_URL" ARANGO_TEST_PASSWORD="$ARANGO_IT_PASSWORD"
# Skips that are by design in this job, each with its reason: suites for stores it does not start (PostgreSQL, Qdrant), the
# small-preset suites (they need their own Neo4j), and the cases that apply to one store only.
ALLOW=(--allow "[postgres" --allow test_file_type_requeue_real_backend --allow test_reindex_sync_ordering_real_backend
       --allow test_graph_view_paging_real_backends --allow test_graph_view_real_backends   # PostgreSQL variants (PG_CORE_URL)
       --allow test_keep_old_copy_search_real_stores                                        # Qdrant (QDRANT_IT_HOST)
       --allow test_replace_edges_to_memory_real_neo4j --allow test_graph_memory_limit_real_neo4j  # the small preset (its own Neo4j)
       --allow test_hierarchy_backfill --allow test_record_links --allow test_redundant_group_edges  # one store's cases (neo4j_only / arango_only)
       --allow put_back_moves_the_generation
       --allow test_an_open_apps_member_is_matched_by_the_apps_handle_not_its_key)  # ArangoDB only (kh_legacy)
export KH_PERM_NEO4J_URI="$NEO4J_IT_URI" KH_PERM_NEO4J_PASSWORD=ensure-it-pass KH_PERM_ARANGO_URL="$ARANGO_IT_URL" KH_PERM_ARANGO_PASSWORD="$ARANGO_IT_PASSWORD" KH_PERM_ARANGO_DB=kh_perm_conformance
COST=(tests/integration/kh_browse_cost tests/integration/graph_db/test_kh_browse_arrow_property_real_backends.py tests/integration/graph_db/test_kh_browse_denied_children_real_backends.py tests/integration/graph_db/test_kh_declared_group_cross_connector_real_backends.py tests/integration/graph_db/test_permitted_entity_records_differential.py tests/integration/graph_db/test_record_diagnostics_conformance.py tests/integration/test_tool_bounds_neo4j_e2e.py tests/integration/graph_db/test_kh_split_numbered_pages_real_neo4j.py)

for step in $STEPS; do
  case $step in
    gprov) args=(tests/integration/graph_db tests/integration/github_teams -m "integration and not redis_restart" --ignore=tests/integration/graph_db/postgres --ignore=tests/integration/graph_db/test_connector_enumeration_memory.py --timeout=300) ;;
    gperm) export PERM_GEN_WORLDS=50; args=(tests/permissions/test_conformance_graph.py tests/integration/graph_permissions -m integration --timeout=3000) ;;
    viewer) args=(tests/permissions --ignore=tests/permissions/test_conformance_kh.py -m integration --timeout=3000) ;;
    kh) args=(tests/permissions/test_conformance_kh.py -m integration --timeout=3000) ;;
    kh_legacy) export KH_BROWSE_MODE=legacy; args=(tests/permissions/test_conformance_kh.py -m integration --timeout=3000) ;;
    cost) args=(-p tests.integration.kh_browse_cost.statement_trace "${COST[@]}" -m "integration and not redis_restart" --timeout=900) ;;
    *) echo "FAIL unknown step $step"; fail=1; continue ;;
  esac
  ( a=0; while [ -r "$cg/memory.stat" ]; do x=$(awk '$1=="anon"||$1=="kernel"{n+=$2} END{print n+0}' "$cg/memory.stat"); [ "${x:-0}" -gt "$a" ] && a=$x; echo "$a" > "$HIST/anon.$step"; sleep 1; done ) & sampler=$!
  # Every distinct Cypher text this step sends, with who sent it (tests/query_text_log.py): one file per step, so each step's product texts are its own.
  rm -f "$HIST/query-texts-$step.jsonl" "$HIST/query-texts-$step.jsonl.origins"
  # GC time over the step's own interval: the counters read immediately before and immediately after the suite, before any diagnostic runs
  # (a forced collection, a class histogram) and not from JVM start.
  pid="$(docker exec "$NAME" sh -c 'pgrep -f org.neo4j | head -1' 2>/dev/null)"
  gct0="$(docker exec -u neo4j "$NAME" sh -c "jstat -gcutil $pid | tail -1 | awk '{print \$NF}'" 2>/dev/null)"
  up0="$(docker exec -u neo4j "$NAME" sh -c "jcmd $pid VM.uptime | tail -1 | awk '{print \$1}'" 2>/dev/null)"
  ( cd "$ROOT/backend/python" && PIPESHUB_QUERY_TEXT_LOG="$HIST/query-texts-$step.jsonl" timeout 14400 python -m pytest -p no:cacheprovider "${args[@]}" --junitxml="$HIST/j-$step.xml" > "$HIST/log-$step.txt" 2>&1 ); rc=$?
  kill "$sampler" 2>/dev/null; wait "$sampler" 2>/dev/null; unset KH_BROWSE_MODE
  gct="$(docker exec -u neo4j "$NAME" sh -c "jstat -gcutil $pid | tail -1 | awk '{print \$NF}'" 2>/dev/null)"
  up="$(docker exec -u neo4j "$NAME" sh -c "jcmd $pid VM.uptime | tail -1 | awk '{print \$1}'" 2>/dev/null)"
  amax="$(cat "$HIST/anon.$step" 2>/dev/null || echo 0)"
  docker exec -u neo4j "$NAME" sh -c "jcmd $pid GC.class_histogram | sed -n 1,40p" > "$HIST/hist-$step.txt" 2>&1
  docker exec -u neo4j "$NAME" sh -c "jcmd $pid GC.heap_info" > "$HIST/heap-$step.txt" 2>&1
  # Both readings must be numbers: a failed jstat or jcmd (an empty value read as 0) would make the GC share 0 and the gate pass without a measurement.
  num='^[0-9]+([.][0-9]+)?$'
  if [[ "${gct:-}" =~ $num && "${up:-}" =~ $num && "${gct0:-}" =~ $num && "${up0:-}" =~ $num ]]; then
    gcpm="$(awk -v g="$gct" -v u="$up" -v pg="$gct0" -v pu="$up0" 'BEGIN { d = u - pu; if (d <= 0) d = 1; printf "%d", (g - pg) / d * 1000 }')"
  else
    echo "FAIL $step: no GC telemetry (jstat GCT '${gct0:-}'..'${gct:-}', JVM uptime '${up0:-}'..'${up:-}'): the GC share cannot be measured"; fail=1; gcpm=1000
  fi
  oomk="$(awk '$1=="oom_kill"{print $2}' "$cg/memory.events" 2>/dev/null || echo 0)"
  state="$(docker inspect -f 'running={{.State.Running}} restarts={{.RestartCount}}' "$NAME")"
  jvm="$(docker logs "$NAME" 2>&1 | grep -c OutOfMemoryError || true)"
  anonpm=$(( amax * 1000 / limit ))
  echo "STEP $step rc=$rc anon=$((anonpm / 10)).$((anonpm % 10))% gc=$((gcpm / 10)).$((gcpm % 10))% oom_kill=${oomk:-0} $state jvm_oom=$jvm"
  [ "$rc" -eq 0 ] || { echo "FAIL $step: the suite exited $rc"; fail=1; }
  [ "${oomk:-0}" -eq 0 ] && [ "$state" = "running=true restarts=0" ] && [ "$jvm" -eq 0 ] || { echo "FAIL $step: the store was killed, restarted or ran out of heap"; fail=1; }
  [ "$anonpm" -le "$ANON_MAX_PERMILLE" ] || { echo "FAIL $step: anonymous memory above $((ANON_MAX_PERMILLE / 10)) % of the limit"; fail=1; }
  [ "$gcpm" -le "$GC_MAX_PERMILLE" ] || { echo "FAIL $step: GC above $((GC_MAX_PERMILLE / 10)) % of the step's wall time"; fail=1; }
  python3 "$ROOT/scripts/assert_no_skips.py" "$HIST/j-$step.xml" "${ALLOW[@]}" || { echo "FAIL $step: a skipped test"; fail=1; }
  # Informational: what is live on this store after a full collection. It holds what the suites sent themselves, test-only Cypher included
  # (154 MiB of ANTLR, 80 % of the 690 MiB), so it is not what the floor has to hold and it is not gated here (heap_rule.py, MEASURE).
  docker exec -u neo4j "$NAME" sh -c "jcmd $pid GC.run >/dev/null; jcmd $pid GC.heap_info" > "$HIST/heap-after-gc-$step.txt" 2>&1
  live_k="$(sed -n 's/.*garbage-first heap *total [0-9]*K, used \([0-9]*\)K.*/\1/p' "$HIST/heap-after-gc-$step.txt" | sed -n 1p)"
  echo "     live set after GC on the suite-aged store: ${live_k:-?}K (informational: includes the suites' own test-only texts)"
done
docker rm -f -v "$NAME" >/dev/null 2>&1
}

# One fresh store at the smallest size, sent the product texts of one step, judged by the heap rule; with KEEP=1 the store stays for the load.
measure_one() { # <label> <texts.jsonl>
  local label="$1" texts="$2" mname="$NAME-m-$1" mport=$((PORT + 1)) rc
  if [ ! -s "$texts" ]; then echo "FAIL $label: no product texts were recorded for it ($texts)"; fail=1; return; fi
  START_NEO4J_EXTRA="-e NEO4J_server_jvm_additional=-Xlog:gc:file=/tmp/gc.log:uptime,tags" bash "$CI/start-neo4j.sh" small "$mport" "$mname" >&2 || { echo "FAIL $label: the fresh store did not start"; fail=1; return; }
  mkdir -p "$HIST/replay-hist-$label"
  ( timeout 21600 python -I "$CI/replay-vocabulary.py" "bolt://127.0.0.1:$mport" "$texts" "$mname" "${REPLAY_ROUNDS:-10}" "$HIST/replay-hist-$label" > "$HIST/replay-$label.txt" 2>&1 ); rc=$?
  tail -1 "$HIST/replay-$label.txt" | sed "s/^/     [$label] /"
  [ "$rc" -eq 0 ] || { echo "FAIL $label: the vocabulary's live set was still rising at the end of the replay (or the replay failed): $rc"; fail=1; }
  echo "HEAP-RULE $label: $(python3 -I "$CI/heap_rule.py" "$HIST/replay-$label.txt")" || true
  python3 -I "$CI/heap_rule.py" "$HIST/replay-$label.txt" >/dev/null || { echo "FAIL $label: the heap rule (live / 0.75 + pool <= heap) does not hold"; fail=1; }
  if [ "$label" = all ]; then pool_load "$mname" "$mport"; fi
  docker rm -f -v "$mname" >/dev/null 2>&1
}

# the pool-saturating load on the store that product texts alone have aged. Three conditions, each a tripwire set between what
# was measured on the two sides (not derived; they are in gc_stats.py's test with both sides' real logs):
#   organic Full GCs <= 2        good: 0-1 (seeds 66342, 52817), thrash: 19 in 50 s (a suite-aged store)
#   GC share <= 100 permille     good: 51-76, thrash: 179-271
#   each Full GC recovers to <= 75 % of the heap (the heap rule's own premise); thrash: 806-809 MiB of 1280
#   worst 10 s window's GC share <= 300 permille    good: 205-233, thrash: 472 (a burst is not diluted by a long quiet window)
#   worst 10 s window's median heap after young/mixed GCs <= 90 %   good: 66-75 %, thrash or a burst: 99 % (a quiet window cannot dilute it)
#   median heap after young/mixed GCs <= 75 %       good: 218-836 MiB of 1280 (17-65 %), thrash: 1238 (no Full GC with a near-full heap passes)
# A Full GC is G1 giving up on concurrent and young collections; one that recovers is the designed fallback under a deliberate load.
LOAD_GC_FLAGS="--max-full 2 --max-share-permille 100 --full-recovers-to-permille 750 --max-worst-window-permille 300 --after-median-permille 750 --worst-window-after-median-permille 900"
pool_load() { # <container> <port>
  local mname="$1" mport="$2" pid up0 up1 lrc
  pid="$(docker exec "$mname" sh -c 'pgrep -f org.neo4j | head -1')"
  up0="$(docker exec -u neo4j "$mname" sh -c "jcmd $pid VM.uptime | tail -1 | awk '{print \$1}'")"
  ( timeout 3600 python -I "$CI/pool-load.py" "bolt://127.0.0.1:$mport" "${LOAD_ROUNDS:-5}" > "$HIST/load.txt" 2>&1 ); lrc=$?
  up1="$(docker exec -u neo4j "$mname" sh -c "jcmd $pid VM.uptime | tail -1 | awk '{print \$1}'")"
  docker exec -u neo4j "$mname" cat /tmp/gc.log > "$HIST/gc-load.log" 2>/dev/null
  tail -1 "$HIST/load.txt" | sed 's/^/     [load] /'
  [ "$lrc" -eq 0 ] || { echo "FAIL load: a statement failed for a reason other than the pool's refusal"; fail=1; }
  state="$(docker inspect -f 'running={{.State.Running}} restarts={{.RestartCount}}' "$mname")"; jvm="$(docker logs "$mname" 2>&1 | grep -c OutOfMemoryError || true)"
  [ "$state" = "running=true restarts=0" ] && [ "$jvm" -eq 0 ] || { echo "FAIL load: the store stopped or ran out of heap ($state jvm_oom=$jvm)"; fail=1; }
  echo "LOAD-GC $(python3 -I "$CI/gc_stats.py" "$HIST/gc-load.log" "$up0" "$up1" $LOAD_GC_FLAGS)" || true
  python3 -I "$CI/gc_stats.py" "$HIST/gc-load.log" "$up0" "$up1" $LOAD_GC_FLAGS >/dev/null || { echo "FAIL load: too many organic Full GCs, too much GC time, or a Full GC that did not recover, on the store aged by product texts"; fail=1; }
}

phase_measure() {
  local step union="$HIST/query-texts-production-all.jsonl"
  : > "$union"
  local ok_steps=""
  for step in $STEPS; do
    # A stale output from an earlier run must never stand in for this run's texts: remove it first, and leave the step out when it cannot be rebuilt.
    rm -f "$HIST/query-texts-production-$step.jsonl"
    if python3 -I - "$HIST/query-texts-$step.jsonl.origins" "$HIST/query-texts-production-$step.jsonl" <<'PY'
import json, sys
rows = [json.loads(line) for line in open(sys.argv[1], encoding="utf-8")]  # a missing or malformed capture fails here
open(sys.argv[2], "w", encoding="utf-8").write("".join(json.dumps(r["text"]) + "\n" for r in rows if r["app"]))
PY
    then
      cat "$HIST/query-texts-production-$step.jsonl" >> "$union"; ok_steps="$ok_steps $step"
    else
      rm -f "$HIST/query-texts-production-$step.jsonl"; echo "FAIL $step: its recorded Cypher texts are missing or malformed; the step is left out of the replay"; fail=1
    fi
  done
  for step in $ok_steps; do measure_one "$step" "$HIST/query-texts-production-$step.jsonl"; done
  [ -n "$ok_steps" ] && measure_one all "$union"
}

case $PHASE in suites|both) phase_suites ;; esac
case $PHASE in measure|both) phase_measure ;; esac
exit $fail

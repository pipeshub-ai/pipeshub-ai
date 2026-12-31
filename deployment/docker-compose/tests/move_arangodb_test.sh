#!/usr/bin/env bash
# ==============================================================================
# Tests for scripts/move-arangodb-to-postgres.sh — pure bash, no Docker, no network. `docker` is a stub on PATH that records every
# call and answers for the tools, so these check what the script decides:
#   - the order of the steps, and that nothing is switched before the comparison passed;
#   - what --check and a refused install leave untouched;
#   - that a failed step leaves the right stores running, and that a second run goes on from there;
#   - that no password reaches the output or a command line.
# The tools it runs have their own tests against real stores (docstore-migrate, tests/integration/graph_to_pg).
#
# Run: bash deployment/docker-compose/tests/move_arangodb_test.sh
# ==============================================================================
set -uo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ROOT="$(mktemp -d)"; trap 'rm -rf "$ROOT"' EXIT
FAILED=0
pass() { printf "  ok   - %s\n" "$1"; }
fail() { printf "  FAIL - %s\n         %s\n" "$1" "$2"; FAILED=1; }
check() { if [[ "$2" == *"$3"* ]]; then pass "$1"; else fail "$1" "expected to contain: $3 | got: $2"; fi; }
check_not() { if [[ "$2" != *"$3"* ]]; then pass "$1"; else fail "$1" "should not contain: $3 | got: $2"; fi; }
check_eq() { if [[ "$2" == "$3" ]]; then pass "$1"; else fail "$1" "expected: $3 | got: $2"; fi; }

INST="$ROOT/install"; mkdir -p "$INST/scripts" "$ROOT/bin"
cp "$SRC/scripts/move-arangodb-to-postgres.sh" "$SRC/scripts/docstore-migrate.sh" "$INST/scripts/"
touch "$INST"/docker-compose{,.postgres-docstore,.postgres-graph,.postgres-only,.docstore-shadow,.https}.yml
CALLS="$ROOT/calls" ARGV="$ROOT/argv"; export CALLS ARGV
for s in migrate-to-postgres rollback-to-mongo pipeshub-backup; do
  printf '#!/usr/bin/env bash\necho "%s${*:+ $*}" >>"$CALLS"\n[ -z "${KILL:-}" ] || [ "$KILL" != "%s $1" ] || { kill -TERM "$PPID"; sleep 0.2; }\n[[ "|${FAIL:-}|" != *"|%s $1|"* ]]\n' "$s" "$s" "$s" >"$INST/scripts/$s.sh"; chmod +x "$INST/scripts/$s.sh"
done
cat >"$ROOT/bin/docker" <<'STUB'
#!/usr/bin/env bash
echo "$*" >>"$ARGV"
args=" $* "
say() { echo "$1" >>"$CALLS"; [ "${FAIL:-}" != "$1" ]; }
case "$args" in
  *" volume inspect "*) [[ " ${VOLUMES:-} " == *" ${*: -1} "* ]] ;;
  *" inspect -f "*) echo healthy ;;
  *" ps -q "*) echo abc ;;
  *mongosh*) if [ -n "${PXH_REOPEN:-}" ]; then echo reopen >>"$CALLS"; echo "fence=${REOPENED:-active}"; else echo "fence=${FENCE:-active}"; fi ;;
  *arangosh*) [[ "$args" =~ PXH_MODE=([a-z]+) ]]; say "arango:${BASH_REMATCH[1]}" ;;
  *graph_to_pg*)
    cmd="${args#*graph_to_pg }"; cmd="${cmd% }"
    case "$cmd" in
      preflight) echo "${PREFLIGHT:-{\"ok\": true, \"problems\": []\}}"; say "graph preflight"; [ -z "${PREFLIGHT:-}" ] || exit 3 ;;
      status) echo '{"progress": {"org": "org1"}, "running": true}' ;;
      "bulk --offline")
        if [ -n "${RESTARTED:-}" ] && ! grep -q wipe "$CALLS"; then say "graph bulk"; echo '{"error": "source_restarted", "ok": false}'; exit 3; fi
        echo '{"ok": true}'; say "graph bulk" ;;
      *) echo '{"ok": true}'; say "graph $cmd" ;;
    esac ;;
  *pendingMoveCode*) echo "code=move-0123456789" ;;
  *" run "*pipeshub-migrate*) say schema ;;
  *" restart arango "*) say restart-arango ;;
  *" stop pipeshub-ai "*) say stop ;;
  *" start pipeshub-ai "*) say start-old ;;
  *" rm -sf "*) say remove-old ;;
  *" up -d --wait "*) ;;
  *" up -d pipeshub-ai "*) say start-old ;;
  *" up -d "*) say start-new ;;
esac
STUB
chmod +x "$ROOT/bin/docker"

install() { # [env lines...]: a fresh ArangoDB install
  : >"$CALLS"; : >"$ARGV"; rm -f "$INST"/.env* "$INST/move-to-postgres.log"
  { printf 'COMPOSE_PROJECT_NAME=t\nDATA_STORE=arangodb\nCOMPOSE_PROFILES=graph-arango,sandbox\nARANGO_PASSWORD=rootsecret\nMONGO_PASSWORD=mongosecret\n'
    for l in "$@"; do echo "$l"; done; } >"$INST/.env"; chmod 600 "$INST/.env"
}
run() { OUT="$(cd / && env -u COMPOSE_PROFILES PATH="$ROOT/bin:$PATH" bash "$INST/scripts/move-arangodb-to-postgres.sh" "$@" 2>&1 </dev/null)"; RC=$?; }
steps() { paste -sd'|' "$CALLS"; }
saved() { sed -n "s/^$1=//p" "$INST/.env"; }

echo "== the move"
install PIPESHUB_COMPOSE_OVERRIDES=docker-compose.https.yml; run --yes
check_eq "it ends well" "$RC" 0
check_eq "the steps, in order" "$(steps)" "schema|graph preflight|stop|pipeshub-backup create|migrate-to-postgres --offline|arango:default|graph fill-source|arango:readonly|graph bulk|graph verify --sample 50|graph reset --yes|remove-old|start-new"
check_eq "the overrides put documents and graph on PostgreSQL and keep the operator's" "$(saved PIPESHUB_COMPOSE_OVERRIDES)" "docker-compose.postgres-docstore.yml:docker-compose.postgres-graph.yml:docker-compose.https.yml"
check_eq "the profiles start PostgreSQL and not ArangoDB" "$(saved COMPOSE_PROFILES)" "sandbox,postgres,postgres-migrate"
check_eq "the app is told to accept this change of stores" "$(saved PIPESHUB_STORES_CHANGE)" "move-0123456789"
check_eq "missing PostgreSQL passwords are made" "$(grep -cE '^PG_[A-Z]+_PASSWORD=[a-f0-9]{48}$' "$INST/.env")" 10
check_eq "the env file stays private" "$(stat -c %a "$INST/.env" 2>/dev/null || stat -f %Lp "$INST/.env")" 600
check_not "no volume is deleted" "$(cat "$ARGV")" "volume rm"
for secret in rootsecret mongosecret "$(saved PG_MIGRATE_PASSWORD)"; do check_not "no password is shown or put on a command line" "$OUT$(cat "$ARGV")" "$secret"; done
run --yes; check "a second run has nothing to do" "$OUT" "already keeps its graph in PostgreSQL"

echo "== before anything moves"
install; run --check
check_eq "--check only looks" "$RC $(steps)" "0 schema|graph preflight"
install; run
check_eq "without an answer nothing is stopped" "$RC $(steps)" "1 schema|graph preflight"
install; export PREFLIGHT='{"ok": false, "problems": [{"code": "identity_org", "detail": "x"}, {"code": "custom_source", "detail": "the source holds 2 custom source(s)"}]}'; run --yes
check_eq "an install that cannot be copied is left running" "$RC $(steps)" "1 schema|graph preflight"
check "and is told why" "$OUT" "the source holds 2 custom source(s)"
install; export PREFLIGHT='{"ok": false, "problems": [{"code": "identity_org", "detail": "x"}, {"code": "derived_fields_pending", "detail": "y"}]}'; run --yes
check_eq "what the move settles itself does not stop it" "$RC" 0
unset PREFLIGHT
install; sed -i.bak 's/arangodb/neo4j/' "$INST/.env"; run --yes
check_eq "an install on Neo4j is refused" "$RC $(steps)" "1 "
install PIPESHUB_COMPOSE_OVERRIDES=docker-compose.docstore-shadow.yml; run --yes
check_eq "so is one with a move of its own under way" "$RC $(steps)" "1 "
install; VOLUMES=t_postgres_data run --yes
check "PostgreSQL's volume without its password is refused" "$RC $OUT" "1 "
check_eq "and no new password is written over it" "$(saved PG_ADMIN_PASSWORD)" ""

echo "== a step that fails"
switched() { saved PIPESHUB_COMPOSE_OVERRIDES; }
install; FAIL="pipeshub-backup create" run --yes
check_eq "a failed backup: the app starts again on the old stores" "$RC $(steps)$(switched)" "1 schema|graph preflight|stop|pipeshub-backup create|start-old"
install; FAIL="migrate-to-postgres --offline" FENCE=readonly run --yes
check "failed documents: the copy is cleared and MongoDB writable before the app starts on it" "$(steps)" "|migrate-to-postgres --offline|migrate-to-postgres --reset|reopen|start-old"
check_eq "and nothing was switched" "$RC $(switched)" "1 "
install; FAIL="migrate-to-postgres --offline" FENCE=readonly REOPENED=readonly run --yes
check_not "a MongoDB that stays read-only gets no app" "$(steps)" "start"
install; FAIL="migrate-to-postgres --offline|migrate-to-postgres --reset" FENCE=readonly run --yes
check_not "nor does one whose unfinished copy is still there" "$(steps)" "start"
for f in "graph fill-source" "arango:readonly" "graph bulk" "graph verify --sample 50"; do
  install; FAIL="$f" run --yes
  check_eq "'$f' fails: nothing is switched" "$RC $(switched)" "1 "
  check_not "'$f' fails: the app is not started on half a move" "$(steps)" "start"
  check "'$f' fails: it says how to go back" "$OUT" "run it with --back"
done
install; KILL="migrate-to-postgres --offline" run --yes
check_eq "a run that is cut short switches nothing" "$RC $(switched)" "143 "
check "and still says how to go on or back" "$OUT" "run it with --back"
: >"$CALLS"; FENCE=retired run --yes
check_eq "the next run goes on with the graph" "$RC $(steps)" "0 schema|stop|arango:default|graph fill-source|arango:readonly|graph bulk|graph verify --sample 50|graph reset --yes|remove-old|start-new"
install; RESTARTED=1 FENCE=retired run --yes
check "a copy ArangoDB restarted under is made again from the start" "$RC $(steps)" "graph bulk|graph reset --wipe-target --confirm org1|graph bulk|graph verify"

echo "== --back"
for state in active:"" readonly:"" retired:"rollback-to-mongo|"; do
  install; FENCE="${state%%:*}" run --back
  check_eq "from a MongoDB that is ${state%%:*}, the app starts on the old stores" "$RC $(steps) $(switched)" "0 stop|${state#*:}migrate-to-postgres --reset|reopen|restart-arango|start-old "
done
install; FENCE=retired FAIL="rollback-to-mongo " run --back
check_not "MongoDB that is not the store again gets no app" "$RC $(steps)" "start-old"
install PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-docstore.yml; FENCE=retired run --back
check_eq "documents that were on PostgreSQL before the move stay there" "$RC $(steps)" "0 stop|restart-arango|start-old"
install PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-docstore.yml:docker-compose.postgres-graph.yml; run --back
check_eq "a move that ended is not undone" "$RC $(steps)" "1 "
check "a finished move cannot be taken back, and it says what can" "$OUT" "restore the backup made before the move"

[ "$FAILED" = 0 ] && echo "all passed"; exit "$FAILED"

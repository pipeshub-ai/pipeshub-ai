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
touch "$INST"/docker-compose{,.postgres-docstore,.postgres-graph,.postgres-only,.docstore-shadow,.external-mongodb,.podman,.https}.yml
CALLS="$ROOT/calls" ARGV="$ROOT/argv" DATABASES="$ROOT/databases"; INST_SCRIPT="$INST/scripts/move-arangodb-to-postgres.sh"; export CALLS ARGV DATABASES INST_SCRIPT
for s in migrate-to-postgres rollback-to-mongo pipeshub-backup; do
  printf '#!/usr/bin/env bash\necho "%s${*:+ $*}" >>"$CALLS"\n[ -z "${KILL:-}" ] || [ "$KILL" != "%s $1" ] || { kill -TERM "$PPID"; sleep 0.2; }\n[[ "|${FAIL:-}|" != *"|%s $1|"* ]]\n' "$s" "$s" "$s" >"$INST/scripts/$s.sh"; chmod +x "$INST/scripts/$s.sh"
done
cat >"$ROOT/bin/docker" <<'STUB'
#!/usr/bin/env bash
echo "$*" >>"$ARGV"
args=" $* "
say() {
  echo "$1" >>"$CALLS"
  [ "${KILL:-}" != "$1" ] || { pkill -TERM -f "$INST_SCRIPT"; sleep 0.3; }
  [[ "|${FAIL:-}|" != *"|$1|"* ]]
}
case "$args" in
  " version ") [ -z "${NO_DOCKER:-}" ] || { echo "permission denied" >&2; exit 1; } ;;
  *" volume inspect "*) [[ " ${VOLUMES-t_arango_data} " == *" ${*: -1} "* ]] ;;
  *" inspect -f {{.State"*) echo "${HEALTH:-healthy}" ;;
  *" inspect -f {{index"*) case "$args" in *migrate*) echo "${MIGRATE_RELEASE:-}" ;; *) echo "${APP_RELEASE:-}" ;; esac ;;
  *" image inspect "*) [ -z "${NO_IMAGE:-}" ] ;;
  *" config --images "*) echo "${MIGRATE_IMAGE:-pipeshubai/pipeshub-migrate:latest}" ;;
  *" config pipeshub-ai "*) [ -z "${BAD_FILES:-}" ] || { echo 'service "arango" has neither an image nor a build context' >&2; exit 15; }; printf '      DATA_STORE: %s\n' "${FINAL_STORE:-postgres}"; [ -n "${NO_DOC_STORE:-}" ] || echo '      DOC_STORE: "postgres"' ;;
  *" config --services "*) printf '%s\n' postgres pgbouncer arango ${SERVICES-mongodb redis} ;;
  *" pull "*) say pull ;;
  *" ps -q --status running "*) [ -z "${RUNNING:-}" ] || echo abc ;;
  *" ps "*"q "*) echo abc ;;
  *mongosh*) if [ -n "${PXH_REOPEN:-}" ]; then echo reopen >>"$CALLS"; echo "fence=${REOPENED:-active}"; else echo "fence=${FENCE:-active}"; fi ;;
  *arangosh*) [[ "$args" =~ PXH_MODE=([a-z]+) ]]; say "arango:${BASH_REMATCH[1]}" ;;
  *graph_to_pg*)
    cmd="${args#*graph_to_pg }"; cmd="${cmd% }"
    case "$cmd" in
      preflight) echo "${PREFLIGHT:-{\"ok\": true, \"problems\": []\}}"; say "graph preflight"; [ -z "${PREFLIGHT:-}" ] || exit 3 ;;
      status) echo '{"progress": {"org": "org1"}, "running": true}' ;;
      "bulk --offline")
        if [ -n "${REFUSES:-}" ]; then say "graph bulk"; echo '{"ok": false, "refused": 73, "refused_rows": [{"diff": "missing", "refused_because": "it links to nothing", "row": "[\"edge\", \"records/r0\", \"topics/lost\"]"}]}'; exit 3; fi
        if [ -n "${RESTARTED:-}" ] && ! grep -q wipe "$CALLS"; then say "graph bulk"; echo '{"error": "source_restarted", "ok": false}'; exit 3; fi
        echo '{"ok": true}'; say "graph bulk" ;;
      *) echo '{"ok": true}'; say "graph $cmd" ;;
    esac ;;
  *docstore-migrate.js*) say "documents preflight" || { printf '%s\n' '  "red": [' '    "message": "widgets holds 3 documents"' '  ],' '  "yellow": [' '    "message": "only a warning"' '  ],'; exit 3; } ;;
  *pendingMoveCode*) echo "code=move-0123456789" ;;
  *" run "*pipeshub-migrate*) say schema ;;
  *" restart arango "*) say restart-arango ;;
  *" rm -sf arango "*)      # as Compose does: the graph's override takes these services out
    [[ "$args" != *postgres-graph* ]] || { echo "no such service: arango" >&2; exit 1; }
    say remove-old ;;
  *" rm -sf pipeshub-ai "*) say app-off ;;
  *" up -d --wait --no-recreate "*) echo "databases: ${args##*--no-recreate }${PG_MIGRATE_PASSWORD:+ with the password of the shell}${MIGRATE_MONGO_URI:-}" >>"$DATABASES" ;;
  *" up -d pipeshub-ai "*) say start-old ;;
  *" up -d "*) say start-new ;;
esac
STUB
chmod +x "$ROOT/bin/docker"

install() { # [env lines...]: a fresh ArangoDB install
  : >"$CALLS"; : >"$ARGV"; : >"$DATABASES"; rm -f "$INST"/.env* "$INST/.move-to-postgres.unfinished" "$INST/move-to-postgres.log"
  { printf 'COMPOSE_PROJECT_NAME=t\nDATA_STORE=arangodb\nCOMPOSE_PROFILES=graph-arango,sandbox\nARANGO_PASSWORD=rootsecret\nMONGO_PASSWORD=mongosecret\n'
    for l in "$@"; do echo "$l"; done; } >"$INST/.env"; chmod 600 "$INST/.env"
}
run() { OUT="$(cd / && env -u COMPOSE_PROFILES HEALTH_TRIES=1 PATH="$ROOT/bin:$PATH" bash "$INST/scripts/move-arangodb-to-postgres.sh" "$@" 2>&1 </dev/null)"; RC=$?; }
steps() { paste -sd'|' "$CALLS"; }
saved() { sed -n "s/^$1=//p" "$INST/.env"; }

echo "== the move"
install PIPESHUB_COMPOSE_OVERRIDES=docker-compose.https.yml; run --yes
check_eq "it ends well" "$RC" 0
check_eq "the steps, in order" "$(steps)" "schema|graph preflight|documents preflight|app-off|pipeshub-backup create|migrate-to-postgres --offline|arango:default|graph fill-source|arango:readonly|graph bulk|graph verify --sample 50|graph reset --yes|remove-old|start-new"
check_eq "the overrides put documents and graph on PostgreSQL and keep the operator's" "$(saved PIPESHUB_COMPOSE_OVERRIDES)" "docker-compose.postgres-docstore.yml:docker-compose.postgres-graph.yml:docker-compose.https.yml"
check_eq "the profiles start PostgreSQL and not ArangoDB" "$(saved COMPOSE_PROFILES)" "sandbox,postgres,postgres-migrate"
check_eq "the app is told to accept this change of stores" "$(saved PIPESHUB_STORES_CHANGE)" "move-0123456789"
check_eq "missing PostgreSQL passwords are made" "$(grep -cE '^PG_[A-Z]+_PASSWORD=[a-f0-9]{48}$' "$INST/.env")" 10
check_eq "the env file stays private" "$(stat -c %a "$INST/.env" 2>/dev/null || stat -f %Lp "$INST/.env")" 600
check_eq "nor do its copies and the log" "$(cd "$INST" && for f in .env.bak.before-postgres move-to-postgres.log; do stat -c %a "$f" 2>/dev/null || stat -f %Lp "$f"; done | sort -u)" 600
check_not "no copy of the env file is left half made" "$(ls -A "$INST")" ".env.tmp"
check_eq "no volume is deleted" "$(grep -E 'volume (rm|prune)| down |rm -[a-z]*v' "$ARGV")" ""
for secret in rootsecret mongosecret "$(saved PG_MIGRATE_PASSWORD)"; do check_not "no password is shown or put on a command line" "$OUT$(cat "$ARGV")" "$secret"; done
run --yes; check "a second run has nothing to do" "$OUT" "already keeps its graph in PostgreSQL"
install PIPESHUB_COMPOSE_OVERRIDES=docker-compose.podman.yml:docker-compose.https.yml; run --yes
check_eq "Podman's file stays right after the first one" "$(saved PIPESHUB_COMPOSE_OVERRIDES)" "docker-compose.podman.yml:docker-compose.postgres-docstore.yml:docker-compose.postgres-graph.yml:docker-compose.https.yml"
install; run --yes --no-backup
check_eq "--no-backup leaves out the backup alone" "$RC $(steps | grep -c pipeshub-backup) $(steps | grep -c start-new)" "0 0 1"
install PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-docstore.yml; run --yes
check_eq "documents already on PostgreSQL: checked, backed up, and only the graph moves" "$RC $(steps)" "0 graph preflight|app-off|pipeshub-backup create|arango:default|graph fill-source|arango:readonly|graph bulk|graph verify --sample 50|graph reset --yes|remove-old|start-new"
install; SERVICES=mongodb run --yes
check_not "a Redis of the operator's own does not get a second one beside it" "$(cat "$DATABASES")" "redis"

echo "== before anything moves"
install; run --check
check_not "--check recreates no database that runs" "$(grep ' up ' "$ARGV" | grep -v -- --no-recreate)" "up"
check_eq "--check only looks" "$RC $(steps)" "0 schema|graph preflight|documents preflight"
install; run
check_eq "without an answer nothing is stopped" "$RC $(steps)" "1 schema|graph preflight|documents preflight"
install; export PREFLIGHT='{"ok": false, "problems": [{"code": "identity_org", "detail": "x"}, {"code": "custom_source", "detail": "the source holds 2 custom source(s)"}]}'; run --yes
check_eq "an install that cannot be copied is left running" "$RC $(steps)" "1 schema|graph preflight"
check "and is told why" "$OUT" "  - the source holds 2 custom source(s)"
check_not "but not what the move settles itself" "$OUT" "  - x"
install; export PREFLIGHT='{"ok": false, "problems": [{"code": "identity_org", "detail": "x"}, {"code": "derived_fields_pending", "detail": "y"}]}'; run --yes
check_eq "what the move settles itself does not stop it" "$RC" 0
unset PREFLIGHT
install; sed -i.bak 's/arangodb/neo4j/' "$INST/.env"; run --yes
check_eq "an install on Neo4j is refused" "$RC $(steps)" "1 "
install PIPESHUB_COMPOSE_OVERRIDES=docker-compose.docstore-shadow.yml; run --yes
check_eq "so is one with a move of its own under way" "$RC $(steps)" "1 "
install; FAIL="documents preflight" run --yes
check_eq "documents that cannot be copied: found before the application stops" "$RC $(steps)" "1 schema|graph preflight|documents preflight"
check "and it says what is in the way" "$OUT" "  - widgets holds 3 documents"
check_not "leaving out what is only a warning" "$OUT" "only a warning"
install; APP_RELEASE=2.0.0 MIGRATE_RELEASE=2.1.0 run --yes
check_eq "tables of another release are not made" "$RC $(steps)" "1 "
install; APP_RELEASE=2.0.0 MIGRATE_RELEASE=2.0.0 run --check; check_eq "those of the same release are" "$RC" 0
install; MIGRATE_IMAGE=registry.local/tools/schema:1 APP_RELEASE=2.0.0 MIGRATE_RELEASE=2.1.0 run --yes
check "nor is an image whose release cannot be found passed over" "$RC $(steps)$OUT" "1 
==> Starting PostgreSQL"; check "and the setting is named" "$OUT" "PIPESHUB_MIGRATE_IMAGE"
install; NO_IMAGE=1 FAIL=pull run --yes; check_eq "an image that cannot be pulled stops nothing" "$RC $(steps)" "1 pull"
install PIPESHUB_COMPOSE_OVERRIDES=docker-compose.external-mongodb.yml; run --yes; check_eq "an external MongoDB is refused" "$RC $(steps)" "1 "
install COMPOSE_FILE=a.yml; run --yes; check_eq "so is COMPOSE_FILE" "$RC $(steps)" "1 "
install; run --check --back; check_eq "--check with --back is refused" "$RC $(steps)" "2 "
for v in PIPESHUB_ENV_FILE PIPESHUB_PROJECT PIPESHUB_COMPOSE_OVERRIDES COMPOSE_PROJECT_NAME COMPOSE_FILE; do
  install; OUT="$(export "$v=docker-compose.https.yml"; run --yes --no-backup; echo "$RC $OUT")"
  check "$v in the shell is refused" "$OUT" "1 $v is set in this shell"; check_eq "$v in the shell: nothing ran" "$(steps)" ""
done
install; OUT="$(export PG_MIGRATE_PASSWORD=fromtheshell; run --yes; echo "$RC $OUT")"
check_not "a PostgreSQL password in the shell does not create the logins: the env file's does" "$(cat "$DATABASES")" "password of the shell"
install; OUT="$(export MIGRATE_MONGO_URI=mongodb://elsewhere; run --yes)"
check_not "nor does an address left from a copy by hand decide which MongoDB is copied" "$(cat "$DATABASES")" "elsewhere"
install PIPESHUB_COMPOSE_OVERRIDES=docker-compose.https.yml; FINAL_STORE=arangodb run --yes
check "a file of the operator's own that names the old store is found before the application stops" "$RC $(steps)$OUT" "PipesHub would not run on PostgreSQL after the move"
check_not "and nothing was stopped" "$(steps)" "app-off"
install PIPESHUB_COMPOSE_OVERRIDES=docker-compose.https.yml; NO_DOC_STORE=1 run --yes
check "and one that takes a store's name out" "$RC $OUT" "PipesHub would not run on PostgreSQL after the move"
install PIPESHUB_COMPOSE_OVERRIDES=docker-compose.https.yml; BAD_FILES=1 run --yes
check "one that changes a service the switch takes out: Compose's reason is shown" "$RC $OUT" 'PostgreSQL'"'"'s: service "arango" has neither'
check_not "and nothing was stopped" "$(steps)" "app-off"
install PIPESHUB_COMPOSE_OVERRIDES=docker-compose.https.yml; run --yes
check "it is looked for with the files in the order the switch writes them" "$(grep ' config pipeshub-ai' "$ARGV")" "-f docker-compose.yml -f docker-compose.postgres-docstore.yml -f docker-compose.postgres-graph.yml -f docker-compose.https.yml config"
install; NO_DOCKER=1 run --check
check "Docker that does not answer is said to be that" "$RC $(steps)$OUT" "Docker does not answer"
check_not "and not a wrong project" "$OUT" "COMPOSE_PROJECT_NAME"
if [ "$(id -u)" != 0 ]; then install; chmod 000 "$INST/.env"; run --check; chmod 600 "$INST/.env"; check "an env file of root's asks for sudo" "$RC $OUT" "run this command with sudo too"; fi
install; sed -i.bak '/COMPOSE_PROJECT_NAME/d' "$INST/.env"; VOLUMES=pipeshub-ai_arango_data run --yes
check_eq "no project name for the backup: found before the application stops" "$RC $(steps)" "1 "
run_check() { install; sed -i.bak '/COMPOSE_PROJECT_NAME/d' "$INST/.env"; VOLUMES=pipeshub-ai_arango_data run --check "$@"; }
run_check; check_eq "and --check says it too" "$RC $(steps)" "1 "; run_check --no-backup; check_eq "but not without a backup" "$RC" 0
install; sed -i.bak '/COMPOSE_PROJECT_NAME/d' "$INST/.env"; VOLUMES=pipeshub-ai_arango_data run --yes --no-backup
check_eq "without a backup the default name does" "$RC $(steps | grep -c start-new)" "0 1"
install; OUT="$(export MONGO_URI=mongodb://elsewhere; run --yes; echo "$RC $OUT")"; check "MONGO_URI in the shell is refused" "$OUT" "1 MONGO_URI is set"
install; VOLUMES=other_arango_data run --yes
check_eq "a project that holds no ArangoDB data is refused" "$RC $(steps)" "1 "
install MONGO_URI=mongodb://elsewhere; run --yes; check_eq "so is a MongoDB named by MONGO_URI" "$RC $(steps)" "1 "
install PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-docstore.yml
PREFLIGHT='{"ok": false, "problems": [{"code": "identity_org", "detail": "no organization"}]}' run --yes
check "with documents on PostgreSQL a missing organization is found before the application stops" "$RC $(steps) $OUT" "  - no organization"
check_not "and nothing was stopped" "$(steps)" "app-off"
install; VOLUMES="t_arango_data t_postgres_data" run --yes
check "PostgreSQL's volume without its password is refused" "$RC $OUT" "PG_ADMIN_PASSWORD is not in"
check_eq "before anything runs" "$RC $(steps)" "1 "
check_eq "and no new password is written over it" "$(saved PG_ADMIN_PASSWORD)" ""

echo "== a step that fails"
switched() { saved PIPESHUB_COMPOSE_OVERRIDES; }
install; FAIL="pipeshub-backup create" run --yes
check_eq "a failed backup: the app starts again on the old stores" "$RC $(steps)$(switched)" "1 schema|graph preflight|documents preflight|app-off|pipeshub-backup create|restart-arango|start-old"
check_eq "without waiting for PostgreSQL" "$(wc -l <"$DATABASES" | tr -d ' ')" 1
for state in readonly draining; do
  install; FENCE=$state FAIL="pipeshub-backup create" run --yes
  check_eq "and when an earlier run left MongoDB $state: it is writable first" "$RC $(steps)" "1 schema|graph preflight|app-off|pipeshub-backup create|migrate-to-postgres --reset|reopen|restart-arango|start-old"
  check_eq "once the databases answer again" "$(wc -l <"$DATABASES" | tr -d ' ')" 2
done
install; FENCE=readonly REOPENED=readonly FAIL="pipeshub-backup create" run --yes; check_not "a MongoDB that stays read-only gets no app after a failed backup" "$(steps)" "start-old"
install; FAIL="pipeshub-backup create|restart-arango" run --yes; check "and the reason is said even if that fails" "$OUT" "The backup failed"
install PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-docstore.yml; FAIL="graph verify --sample 50" run --yes; : >"$CALLS"; FAIL="pipeshub-backup create" run --yes
check_eq "also when an earlier run left ArangoDB read-only: it is writable before the app starts on it" "$RC $(steps)" "1 graph preflight|app-off|pipeshub-backup create|restart-arango|start-old"
install; FAIL="migrate-to-postgres --offline" FENCE=readonly run --yes
check "failed documents: the copy is cleared and MongoDB writable before the app starts on it" "$(steps)" "|migrate-to-postgres --offline|migrate-to-postgres --reset|reopen|restart-arango|start-old"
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
install; REFUSES=1 run --yes
check "an item PostgreSQL refuses is named, with the reason" "$OUT" "  - it links to nothing
    ['edge', 'records/r0', 'topics/lost']"
check "and how many there are in all" "$OUT" "Refused in all: 73"
check "and what to do about it" "$OUT" "with --back, delete the items named above in ArangoDB, then run it again"
check_not "which is not to run it again as it is" "$OUT" "To go on from here"
install; KILL="migrate-to-postgres --offline" run --yes
check_eq "a run that is cut short switches nothing" "$RC $(switched)" "143 "
check "and still says how to go on or back" "$OUT" "run it with --back"
: >"$CALLS"; FENCE=retired run --yes
check_eq "the next run goes on with the graph" "$RC $(steps)" "0 schema|app-off|arango:default|graph fill-source|arango:readonly|graph bulk|graph verify --sample 50|graph reset --yes|remove-old|start-new"
install; RESTARTED=1 FENCE=retired run --yes
check "a copy ArangoDB restarted under is made again from the start" "$RC $(steps)" "graph bulk|graph reset --wipe-target --confirm org1|graph bulk|graph verify"

echo "== a stop after the switch"
for f in remove-old start-new; do
  install; FAIL="$f" run --yes
  check_eq "'$f' fails: the install is on PostgreSQL" "$RC $(switched)" "1 docker-compose.postgres-docstore.yml:docker-compose.postgres-graph.yml"
  check "'$f' fails: it says to run it again" "$OUT" "Run this command again to finish"
  run --back; check_eq "'$f' fails: --back is refused" "$RC" 1; check_not "'$f' fails: and does not say it runs" "$OUT" "already runs on PostgreSQL"
  : >"$CALLS"; run
  check_eq "'$f' fails: the next run only finishes" "$RC $(steps)" "0 remove-old|start-new"
  run; check "'$f' fails: and then there is nothing to do" "$OUT" "Nothing to do"
done
install; KILL="graph reset --yes" run --yes
check_eq "killed right after the switch: the install is on PostgreSQL and nothing is started" "$RC $(steps | grep -c start)$(switched)" "143 0docker-compose.postgres-docstore.yml:docker-compose.postgres-graph.yml"
check "and it says to run it again" "$OUT" "Run this command again to finish"
: >"$CALLS"; run; check_eq "which finishes the move" "$RC $(steps)" "0 remove-old|start-new"
install; HEALTH=starting run --yes
check "an application that does not come up is no finished move" "$RC $OUT" "Run this command again to finish"
: >"$CALLS"; run; check_not "the next run waits on, and does not remove an application that is starting" "$RC $(steps)" "app-off"
OUT="$(export PIPESHUB_COMPOSE_OVERRIDES=docker-compose.https.yml; run --back; echo "$RC $OUT")"
check "after a move, --back from a shell with other overrides touches nothing" "$OUT" "1 PIPESHUB_COMPOSE_OVERRIDES is set in this shell"
install; mv "$INST/.env" "$INST/real.env"; ln -s real.env "$INST/.env"; run --yes
check_eq "an env file that is a link stays one" "$RC $(readlink "$INST/.env") $(sed -n 's/^PIPESHUB_COMPOSE_OVERRIDES=//p' "$INST/real.env")" "0 real.env docker-compose.postgres-docstore.yml:docker-compose.postgres-graph.yml"
rm -f "$INST/real.env"
install; FAIL="graph reset --yes" run --yes
check_eq "a copy that cannot be closed does not keep PipesHub down" "$RC" 0; check "but it is said" "$OUT" "could not be closed"

echo "== --back"
install; RUNNING=1 run --back
check_eq "with PipesHub running on its old stores there is nothing to do" "$RC $(steps)" "0 "
for state in active:"" readonly:"" retired:"rollback-to-mongo|"; do
  install; FENCE="${state%%:*}" run --back
  check_eq "from a MongoDB that is ${state%%:*}, the app starts on the old stores" "$RC $(steps) $(switched)" "0 app-off|${state#*:}migrate-to-postgres --reset|reopen|restart-arango|start-old "
done
install; FENCE=retired FAIL="rollback-to-mongo " run --back
check_not "MongoDB that is not the store again gets no app" "$RC $(steps)" "start-old"
install PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-docstore.yml; FENCE=retired run --back
check_eq "documents that were on PostgreSQL before the move stay there" "$RC $(steps)" "0 app-off|restart-arango|start-old"
install PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-docstore.yml:docker-compose.postgres-graph.yml; run --back
check_eq "a move that ended is not undone" "$RC $(steps)" "1 "
check "a finished move cannot be taken back, and it says what can" "$OUT" "restore the backup made before the move"

[ "$FAILED" = 0 ] && echo "all passed"; exit "$FAILED"

#!/usr/bin/env bash
# Moves a Docker Compose install that keeps its graph in ArangoDB to PostgreSQL: documents and graph, in one command.
#
#   scripts/move-arangodb-to-postgres.sh --check      say whether this install can move. The application keeps running and no data
#                                                     changes; it starts PostgreSQL beside the other stores, which stays
#   scripts/move-arangodb-to-postgres.sh              the move: check, back up, stop the application, copy, compare, switch, start
#   scripts/move-arangodb-to-postgres.sh --back       give up a move that stopped partway: the application starts on the old stores
#   scripts/move-arangodb-to-postgres.sh --yes        the move without the question
#   scripts/move-arangodb-to-postgres.sh --no-backup  without the backup, for an install you have just backed up yourself
#
# The application is stopped from the backup until the end. It starts on PostgreSQL only after every row was compared and a sample
# of people was seen to open the same records on both. Until then nothing is switched, and running the command again goes on where
# it stopped. The MongoDB and ArangoDB volumes are kept. Search vectors (Qdrant), Redis and uploaded files are not touched.
# The install is the one that .env in deployment/docker-compose describes; no password is printed.
set -euo pipefail

usage() { sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'; }
CHECK=0 BACK=0 YES=0 BACKUP=1
for arg in "$@"; do
  case "$arg" in
    -h|--help) usage; exit 0 ;;
    --check) CHECK=1 ;;
    --back) BACK=1 ;;
    --yes|-y) YES=1 ;;
    --no-backup) BACKUP=0 ;;
    *) echo "unknown option: $arg" >&2; usage >&2; exit 2 ;;
  esac
done
[ "$BACK" = 0 ] || [ "$CHECK" = 0 ] || { echo "choose --check or --back, not both" >&2; exit 2; }

# The switch is written to .env alone, and so is what the backup and the last steps read: a shell that says otherwise would hide a
# finished switch, or point a step at another install.
for v in PIPESHUB_ENV_FILE PIPESHUB_PROJECT PIPESHUB_COMPOSE_OVERRIDES COMPOSE_PROJECT_NAME COMPOSE_FILE; do
  eval "[ -z \"\${$v:-}\" ]" || { echo "$v is set in this shell, and this command only reads .env. Unset it, and put what it says in .env if it is not there (PIPESHUB_PROJECT is COMPOSE_PROJECT_NAME there). Nothing was changed." >&2; exit 1; }
done
unset COMPOSE_PROFILES      # the env file's, also for the run that ends the move
# The same for PostgreSQL's passwords: Compose would create the logins with the shell's, and the steps below sign in with the file's.
PG_LOGINS="ADMIN NODE CONNECTORS INDEXING QUERY KV JOBS MIGRATE BACKUP MONITOR"
for key in $PG_LOGINS; do unset "PG_${key}_PASSWORD"; done
unset MIGRATE_MONGO_URI      # of a copy made by hand: the documents would be read from that MongoDB

SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
env_file="$(dirname "$SCRIPTS")/.env"
[ ! -e "$env_file" ] || [ -r "$env_file" ] || { echo "You may not read $env_file. If PipesHub was installed with sudo, run this command with sudo too. Nothing was changed." >&2; exit 1; }
docker version >/dev/null || { echo "Docker does not answer: start it, or run this command as a user who may use it (sudo). Nothing was changed." >&2; exit 1; }
# shellcheck source-path=SCRIPTDIR source=docstore-migrate.sh
. "$SCRIPTS/docstore-migrate.sh"

DOCS_FILE=docker-compose.postgres-docstore.yml
GRAPH_FILE=docker-compose.postgres-graph.yml
NAME="${PROJECT:-pipeshub-ai}"
step() { printf '\n==> %s\n' "$*"; }
env_val() { eval "printf '%s' \"\${$1:-}\"" | grep . || env_get "$1"; }   # as Compose reads it: the environment, then the env file

# What install.sh adds to every call where it wrote one (--ca-cert).
if [ -f docker-compose.ca.yml ]; then DC+=(-f docker-compose.ca.yml); fi
LOG="$(dirname "$ENV_FILE")/move-to-postgres.log"
UNFINISHED="$(dirname "$ENV_FILE")/.move-to-postgres.unfinished"      # there from the switch until PipesHub ran on PostgreSQL
(umask 077; : >>"$LOG")
exec 9>>"$LOG"
! command -v flock >/dev/null 2>&1 || flock -n 9 || die "This command is already running on this install."

NOT_STARTED="Everything was moved and this install is set to PostgreSQL, but PipesHub did not start on it yet."
# The last steps, by themselves: a run that ends after the switch is finished by the next one.
finish() {
  trap 'rc=$?; trap - EXIT; [ "$rc" = 0 ] || echo "$NOT_STARTED Run this command again to finish. Details: $LOG" >&2 || true; exit "$rc"' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  trap 'exit 129' HUP
  step "Starting PipesHub on PostgreSQL"
  # The containers: their volumes stay. By the first file alone, as the overrides of the switch take these services out.
  docker compose --env-file "$ENV_FILE" -p "$NAME" -f docker-compose.yml --profile '*' rm -sf arango arango-users mongodb mongodb-users >&2
  "${DC[@]}" up -d >&2
  local id state=""
  id="$("${DC[@]}" ps -q pipeshub-ai)"
  for _ in $(seq 1 "${HEALTH_TRIES:-180}"); do
    state="$(docker inspect -f '{{.State.Health.Status}}' "$id" 2>/dev/null || true)"
    [ "$state" != healthy ] || break
    sleep 5
  done
  [ "$state" = healthy ] || die "PipesHub is not healthy after 15 minutes. Look at: ${DC[*]} logs pipeshub-ai"
  rm -f "$UNFINISHED"
  echo
  echo "PipesHub runs on PostgreSQL. Sign in, search for something you know, and open it."
  echo "The old data is still in the volumes ${NAME}_mongodb_data and ${NAME}_arango_data. Keep them until you are sure."
}

# ── can this install move at all ──────────────────────────────────────────────
if has_override "$GRAPH_FILE" || has_override docker-compose.postgres-only.yml; then
  if [ -f "$UNFINISHED" ] && [ "$BACK$CHECK" = 00 ]; then finish; exit 0; fi
  [ ! -f "$UNFINISHED" ] || die "$NOT_STARTED Run this command without options to finish. To go back instead, restore the backup made before the move (BACKUP.md)."
  [ "$BACK" = 0 ] || die "PipesHub already runs on PostgreSQL, and what people added since is only there, so this command cannot take it back. To go back and lose that, restore the backup made before the move (BACKUP.md)."
  die "This install already keeps its graph in PostgreSQL. Nothing to do."
fi
[ "$(env_val DATA_STORE)" = arangodb ] || die "This install does not keep its graph in ArangoDB (DATA_STORE in $ENV_FILE is '$(env_val DATA_STORE)'), so there is nothing to move."
for f in docker-compose.docstore-shadow.yml docker-compose.external-mongodb.yml; do
  ! has_override "$f" || die "This command does not cover an install that uses $f. Nothing was changed."
done
[ -z "$(env_get COMPOSE_FILE)" ] || die "$ENV_FILE sets COMPOSE_FILE, which this command does not read. List the extra files in PIPESHUB_COMPOSE_OVERRIDES instead, then run it again. Nothing was changed."
rm -f "$UNFINISHED"      # of a move that a restored backup undid
rm -f "$ENV_FILE.tmp.switched"      # of a run that was cut short; it holds passwords
[ -z "$(env_val MONGO_URI)" ] || die "MONGO_URI is set in $ENV_FILE or in this shell, so the documents may be in another MongoDB than this install's own, which this command does not cover. Nothing was changed."
[ "$BACKUP$BACK" != 10 ] || [ -n "$PROJECT" ] || die "The backup needs the name of the project in $ENV_FILE: add COMPOSE_PROJECT_NAME=$NAME if this install runs as that (docker compose ls). Nothing was changed."
docker volume inspect "${NAME}_arango_data" >/dev/null 2>&1 \
  || die "There is no volume ${NAME}_arango_data, so ArangoDB's data is not in the project $NAME. Set COMPOSE_PROJECT_NAME in $ENV_FILE to the project this install runs as (docker compose ls). Nothing was changed."

# The services of the old stores and of PostgreSQL side by side, whatever profiles the env file names.
profiles="$(env_get COMPOSE_PROFILES)"
with_pg="$profiles"
for p in graph-arango postgres postgres-migrate; do case ",$with_pg," in *",$p,"*) ;; *) with_pg="${with_pg:+$with_pg,}$p" ;; esac; done
export COMPOSE_PROFILES="$with_pg"
WITH_DOCS=("${DC[@]}"); has_override "$DOCS_FILE" || WITH_DOCS+=(-f "$DOCS_FILE")
# The install after the switch, with the files in the order .env will name them: the operator's own come last.
first="" rest=""
while read -r o; do
  case "$(override_name "$o")" in
    ""|"$DOCS_FILE") ;;
    docker-compose.podman.yml) first="$o:" ;;      # it has to come right after docker-compose.yml
    *) rest="$rest:$o" ;;
  esac
done <<<"$(printf '%s\n' "$_ov" | tr ':' '\n')"
SWITCHED_OV="$first$DOCS_FILE:$GRAPH_FILE$rest"
SWITCHED=(docker compose --env-file "$ENV_FILE" -p "$NAME" -f docker-compose.yml)
while read -r o; do SWITCHED+=(-f "$o"); done <<<"$(printf '%s\n' "$SWITCHED_OV" | tr ':' '\n')"
if [ -f docker-compose.ca.yml ]; then SWITCHED+=(-f docker-compose.ca.yml); fi
app() { # off | on. Off removes the container: Docker would start a stopped one again with the machine, in the middle of the move.
  if [ "$1" = off ]; then "${DC[@]}" rm -sf pipeshub-ai >&2; else "${DC[@]}" up -d pipeshub-ai >&2; fi
}
# The databases the move needs, as they run now: naming one that this install replaced by its own (external Redis) would start it.
databases() {
  local all svc names=(postgres pgbouncer arango)
  all="$("${DC[@]}" config --services)"
  for svc in mongodb redis; do ! printf '%s\n' "$all" | grep -x "$svc" >/dev/null || names+=("$svc"); done
  "${DC[@]}" up -d --wait --no-recreate "${names[@]}" >&2
}

# One command of the graph copy, in a one-off container of the application image that knows both stores. Its report (JSON, one line)
# goes to stdout, its events to the log. PG_MIGRATE_URL is passed by name, so the password is on no command line.
graph() {
  PG_MIGRATE_URL="postgresql://pipeshub_migrate:$(env_get PG_MIGRATE_PASSWORD)@postgres:5432/pipeshub?sslmode=disable" \
    "${WITH_DOCS[@]}" run --rm --no-deps -T -e PG_MIGRATE_URL -e DATA_STORE=arangodb -w /app/python \
      --entrypoint /usr/local/bin/docker-entrypoint.sh pipeshub-ai python -m app.migrations.graph_to_pg "$@" 2>>"$LOG" | tee -a "$LOG" | tail -n 1
}
# Why each item was refused, and which one it is.
refusals() { sed "s/\\\\\"/'/g" | grep -oE '"(refused_because|row)": "[^"]*"' | sed 's/^"refused_because": "/  - /; s/^"row": "/    /; s/"$//' || true; }
codes() { grep -o "\"$1\": \"[^\"]*\"" | sed "s/^\"$1\": \"//; s/\"\$//" | sort -u || true; }

# default | readonly. As root: the application's own login may not.
arango_mode() {
  PXH_ROOT_PW="$(env_val ARANGO_PASSWORD)" "${DC[@]}" exec -T -e PXH_ROOT_PW -e PXH_MODE="$1" arango arangosh \
    --server.endpoint tcp://localhost:8529 --server.username root --server.password @PXH_ROOT_PW@ --javascript.execute-string '
      const r = arango.PUT("/_admin/server/mode", {mode: require("internal").env.PXH_MODE});
      if (r.mode !== require("internal").env.PXH_MODE) throw new Error("ArangoDB did not change its mode: " + JSON.stringify(r));' >>"$LOG" 2>&1
}
# What MongoDB says about itself: active, draining, readonly (a copy runs, or was cut short) or retired (the documents were moved).
# With `reopen`, makes one whose copy was cut short writable again; a retired one stays retired.
mongo_state() {
  PXH_USER="$(env_val MONGO_USERNAME)" PXH_PW="$(env_val MONGO_PASSWORD)" PXH_DB="$(env_val MONGO_DB_NAME)" PXH_REOPEN="${1:-}" \
    "${DC[@]}" exec -T -e PXH_USER -e PXH_PW -e PXH_DB -e PXH_REOPEN mongodb mongosh --quiet --norc --eval '
      const e = process.env;
      if (e.PXH_PW) db.getSiblingDB("admin").auth(e.PXH_USER || "admin", e.PXH_PW);
      const f = db.getSiblingDB(e.PXH_DB || "es").docstore_fence;
      if (e.PXH_REOPEN) f.updateOne({_id: "fence", mode: {$in: ["draining", "readonly"]}}, {$set: {mode: "active"}});
      print("fence=" + ((f.findOne({_id: "fence"}) || {}).mode || "active"));' 2>>"$LOG" | sed -n 's/^fence=//p'
}

# Makes MongoDB the writable store again, wherever a move stopped, and clears the copy in PostgreSQL: the application never ran on it,
# and changes the documents in MongoDB from here on. An install that kept its documents in PostgreSQL before this move stays so.
documents_back() {
  ! has_override "$DOCS_FILE" || return 0
  case "$(mongo_state)" in
    active|draining|readonly) ;;
    retired) "$SCRIPTS/rollback-to-mongo.sh" >>"$LOG" 2>&1 || return 1 ;;
    *) return 1 ;;
  esac
  # the tool refuses this while MongoDB is retired, so it never empties a live store
  "$SCRIPTS/migrate-to-postgres.sh" --reset >>"$LOG" 2>&1 && [ "$(mongo_state reopen)" = active ]
}

# ── PostgreSQL beside the other stores ────────────────────────────────────────
if [ "$BACK" = 1 ] && [ -n "$("${DC[@]}" ps -q --status running pipeshub-ai)" ]; then
  if has_override "$DOCS_FILE" || [ "$(mongo_state)" = active ]; then
    echo "PipesHub is running on the stores it ran on before. There is nothing to take back."
    exit 0
  fi
fi
step "Starting PostgreSQL beside the stores this install runs on"
[ -n "$(env_get PG_MIGRATE_PASSWORD)" ] || (umask 077; cp "$ENV_FILE" "$ENV_FILE.bak.before-postgres") || die "$ENV_FILE could not be copied. Nothing was changed."
for key in $PG_LOGINS; do
  [ -z "$(env_get "PG_${key}_PASSWORD")" ] || continue
  ! docker volume inspect "${NAME}_postgres_data" >/dev/null 2>&1 \
    || [ "$key" = MONITOR ] || die "PostgreSQL's volume ${NAME}_postgres_data exists, but PG_${key}_PASSWORD is not in $ENV_FILE. Put the password back. Nothing was changed."
  env_set "PG_${key}_PASSWORD" "$(set +o pipefail; LC_ALL=C tr -dc 'a-f0-9' </dev/urandom | head -c 48)"
done
databases
if [ "$BACK" = 1 ]; then
  step "Going back to the stores PipesHub ran on"
  app off
  documents_back || die "The documents could not be handed back to MongoDB, so PipesHub stays stopped. Nothing is lost. Details: $LOG"
  # A restart is what ends the read-only mode for good, and what tells a later move that its half-made copy of the graph is out of date.
  "${DC[@]}" restart arango >&2
  databases
  app on
  echo "PipesHub is starting on the stores it ran on before the move."
  exit 0
fi
# A file of the operator's own that names a store is read after the two of the switch, and would undo it.
config="$("${SWITCHED[@]}" config pipeshub-ai 2>>"$LOG")" \
  || die "The files in PIPESHUB_COMPOSE_OVERRIDES do not work with PostgreSQL's: $(tail -n 1 "$LOG"). MongoDB and ArangoDB are no part of the install after the move, so a file of your own must not change them. Nothing was moved and the application was not stopped. Details: $LOG"
stores="$(printf '%s\n' "$config" | sed -nE 's/^ +(DATA_STORE|DOC_STORE): */\1=/p' | tr -d "\"'" | sort -u | paste -sd' ' -)"
[ "$stores" = "DATA_STORE=postgres DOC_STORE=postgres" ] || die "PipesHub would not run on PostgreSQL after the move: one of the files in PIPESHUB_COMPOSE_OVERRIDES sets DATA_STORE or DOC_STORE. Take that setting out. Nothing was moved and the application was not stopped."
# The tables have to be those of the release that runs here; a rolling tag (latest) can by now name a newer one.
image="$("${DC[@]}" config --images pipeshub-migrate | sed -n "/migrate/p" | sed -n 1p)"
[ -n "$image" ] || die "The image that makes PostgreSQL's tables has no 'migrate' in its name (PIPESHUB_MIGRATE_IMAGE), so its release cannot be compared with PipesHub's. Tag it with a name that has it. Nothing was moved and the application was not stopped."
docker image inspect "$image" >/dev/null 2>&1 || "${DC[@]}" pull -q pipeshub-migrate >&2 || die "The image $image could not be pulled. Nothing was moved and the application was not stopped."
release() { docker inspect -f '{{index .Config.Labels "org.opencontainers.image.version"}}' "$1" 2>/dev/null || true; }
ours="$(release "$("${DC[@]}" ps -aq pipeshub-ai | sed -n 1p)")"; theirs="$(release "$image")"
[ -z "$ours" ] || [ -z "$theirs" ] || [ "$ours" = "$theirs" ] \
  || die "PipesHub $ours runs here, but $image is of $theirs. Bring both to one release first: ./install.sh --upgrade. Nothing was moved."
# An application that has its documents there made them when it started.
has_override "$DOCS_FILE" || "${DC[@]}" run --rm --no-deps -T pipeshub-migrate >>"$LOG" 2>&1 || die "PostgreSQL's tables could not be created. Nothing was moved and the application was not stopped. Details: $LOG"
graph status >/dev/null || die "The graph copy tool did not start: it needs PipesHub 2.0 or later (./install.sh --upgrade), and PostgreSQL and ArangoDB running. Nothing was moved. Details: $LOG"

# ── check, with the application running ───────────────────────────────────────
DOCS_MOVED=0
if has_override "$DOCS_FILE"; then DOCS_MOVED=1 state=elsewhere; else state="$(mongo_state)" || state=""; fi
[ -n "$state" ] || die "MongoDB did not answer, so it is not known whether an earlier run moved the documents. Nothing was changed. Details: $LOG"
in_the_way() { # the reasons, one per line on stdin
  echo "This install cannot move yet. Nothing was moved and the application was not stopped. What is in the way:" >&2
  sed 's/^/  - /' >&2
  exit 1
}
if [ "$state" = retired ]; then
  step "The documents were moved by an earlier run: going on with the graph"
  DOCS_MOVED=1 BACKUP=0
else
  step "Checking the graph (reads every item; large installs take a while)"
  if ! report="$(graph preflight)"; then
    [ -n "$(printf '%s\n' "$report" | codes code)" ] || die "The check did not finish. Nothing was moved and the application was not stopped. Details: $LOG"
    # Two findings are settled during the move: fields still to be filled in, and that PostgreSQL has no organization before the documents.
    settled=derived_fields_pending; [ "$DOCS_MOVED" = 1 ] || settled="$settled|identity_org"
    left="$(printf '%s\n' "$report" | tr '{' '\n' | grep '"code"' | { grep -vE "\"code\": \"($settled)\"" || true; } | codes detail)"
    [ -z "$left" ] || printf '%s\n' "$left" | in_the_way
  fi
  echo "The graph can be copied."
fi
if [ "$state" = active ]; then
  step "Checking the documents"
  # It only reads, so the application may stay connected.
  if ! report="$("$SCRIPTS/docstore-migrate.sh" preflight --allow-clients 2>>"$LOG" | tee -a "$LOG")"; then
    left="$(printf '%s\n' "$report" | sed '/"yellow"/,$d' | codes message)"
    [ -n "$left" ] || die "The check did not finish. Nothing was moved and the application was not stopped. Details: $LOG"
    printf '%s\n' "$left" | in_the_way
  fi
  echo "The documents can be copied."
fi
[ "$CHECK" = 0 ] || exit 0

if [ "$YES" = 0 ]; then
  echo
  echo "PipesHub will be unavailable until this ends: the application stops now and starts again on PostgreSQL."
  [ "$BACKUP" = 0 ] || echo "A backup of the whole install is written first, to $(pwd)/backups."
  printf 'Go on? [y/N] '
  read -r reply || reply=""
  case "$reply" in y|Y|yes) ;; *) echo "Nothing was moved."; exit 1 ;; esac
fi

# ── the move ──────────────────────────────────────────────────────────────────
MOVING=1 REFUSED=0
how_to_go_on() { # whatever ended the run: a failed step, Ctrl+C, a closed terminal
  local rc=$?
  trap - EXIT
  if [ -f "$UNFINISHED" ] && [ "$rc" != 0 ]; then
    echo "$NOT_STARTED Run this command again to finish. Details: $LOG" >&2 || true
  elif [ "$MOVING" = 1 ] && [ "$rc" != 0 ]; then
    {
      echo
      echo "PipesHub is stopped and nothing is lost: the stores it ran on still hold everything. Details: $LOG"
      if [ "$REFUSED" = 1 ]; then echo "Run this command with --back, delete the items named above in ArangoDB, then run it again."
      else echo "To go on from here, run this command again. To go back to how it was, run it with --back."; fi
    } >&2 || true
  fi
  exit "$rc"
}
trap how_to_go_on EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
stopped() { printf '\n%s\n' "$1" >&2; exit 1; }
old_stores() { # why; the application starts again where it ran, whatever state PostgreSQL is in
  printf '\n%s\n' "$1" >&2
  "${DC[@]}" restart arango >&2      # an earlier run may have left it read-only
  app on
  MOVING=0
  exit 1
}

step "Stopping the application"
app off
if [ "$BACKUP" = 1 ]; then
  step "Backing up"
  "$SCRIPTS/pipeshub-backup.sh" create || {
    # An earlier run that was cut short while it copied the documents left MongoDB read-only, and a copy that goes stale from here on.
    [ "$state" = active ] || { databases && documents_back; } || stopped "The backup failed, and MongoDB could not be made writable again."
    old_stores "The backup failed, so nothing was moved. The application is starting again."
  }
  databases
fi

if [ "$DOCS_MOVED" = 0 ]; then
  step "Copying the documents and comparing them"
  if ! "$SCRIPTS/migrate-to-postgres.sh" --offline >>"$LOG" 2>&1; then
    [ "$(mongo_state)" != retired ] || stopped "The documents were copied, but the last step of their move failed."
    documents_back || stopped "The documents could not be copied, and MongoDB could not be made writable again."
    old_stores "The documents could not be moved, so nothing was switched. The application is starting again on MongoDB and ArangoDB. Details: $LOG"
  fi
fi

step "Copying the graph"
arango_mode default || stopped "ArangoDB could not be prepared for the copy."
graph fill-source >/dev/null || stopped "ArangoDB still holds items without the fields the copy needs."
arango_mode readonly || stopped "ArangoDB could not be made read-only for the copy."
if ! report="$(graph bulk --offline)"; then
  case "$report" in
    # The database restarted since an earlier run began the copy: only a copy from the start is known to be whole. It deletes what
    # that run wrote, which nothing else has written to: the application never ran on it.
    *'"source_restarted"'*)
      org="$(printf '%s\n' "$(graph status)" | codes org | sed -n 1p)"
      graph reset --wipe-target --confirm "$org" >/dev/null || stopped "The unfinished copy could not be cleared."
      graph bulk --offline >/dev/null || stopped "The graph could not be copied. Run this command again to see why." ;;
    # The tool names the first 50 and counts them all.
    *'"refused_because"'*) printf '%s\n' "$report" | refusals >&2; echo "Refused in all: $(printf '%s\n' "$report" | grep -o '"refused": [0-9]*' | grep -o '[0-9]*$')" >&2; REFUSED=1; stopped "PostgreSQL refused the items above, so the graph could not be copied whole." ;;
    *) printf '%s\n' "$report" | codes detail | sed 's/^/  - /' >&2; stopped "The graph could not be copied." ;;
  esac
fi

step "Comparing every row, and what a sample of 50 people can open"
graph verify --sample 50 >/dev/null || stopped "The copy is not the same as the original, so PipesHub was not switched to it."

# ── the switch: the env file, last of all the overrides ───────────────────────
step "Switching to PostgreSQL"
# The application refuses to start on other stores than the ones it recorded, unless this names the move.
code="$("${SWITCHED[@]}" run --rm --no-deps -T --entrypoint /usr/local/bin/docker-entrypoint.sh pipeshub-ai \
  node -e 'process.stdout.write("code=" + require("/app/backend/dist/libs/config/store-record").pendingMoveCode(process.env) + "\n")' 2>>"$LOG" \
  | sed -n 's/^code=//p')" || stopped "The application image could not say which move it has to accept."
(umask 077; cp "$ENV_FILE" "$ENV_FILE.bak.before-postgres" && cp -p "$ENV_FILE" "$ENV_FILE.tmp.switched") || stopped "$ENV_FILE could not be copied."
real="$ENV_FILE" ENV_FILE="$ENV_FILE.tmp.switched"      # the lines change together
[ -z "$code" ] || env_set PIPESHUB_STORES_CHANGE "$code"
env_set COMPOSE_PROFILES "$(printf '%s\n' "$with_pg" | tr ',' '\n' | grep -vx graph-arango | paste -sd, -)"
env_set PIPESHUB_COMPOSE_OVERRIDES "$SWITCHED_OV"
ENV_FILE="$real"
: >"$UNFINISHED"
# In one step, so no stop leaves half a file. A link stays a link.
if [ -L "$ENV_FILE" ]; then cat "$ENV_FILE.tmp.switched" >"$ENV_FILE" && rm -f "$ENV_FILE.tmp.switched"; else mv -f "$ENV_FILE.tmp.switched" "$ENV_FILE"; fi \
  || { rm -f "$UNFINISHED"; stopped "$ENV_FILE could not be written. Copy $ENV_FILE.bak.before-postgres over it first."; }
MOVING=0
graph reset --yes >/dev/null || echo "The finished copy could not be closed in PostgreSQL. That changes nothing for PipesHub. Details: $LOG" >&2
exec "$SCRIPTS/move-arangodb-to-postgres.sh"

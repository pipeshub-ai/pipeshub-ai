#!/usr/bin/env bash
# ==============================================================================
# The stores' own logins (mongodb-users, arango-users, neo4j-users), on real containers from the real docker-compose.yml, each
# phase in its own pxh- project that is removed (volumes too) on exit. No port is published.
#
#   upgrade  stores started from STORE_USERS_OLD_COMPOSE (default: this docker-compose.yml) with an .env that has no app logins,
#            data written as the administrator; this file then keeps the app on the administrator's login; once the .env has the
#            app logins (./install.sh --upgrade --store-users) the same data is reachable through them
#   fresh    a new install's app login writes its own database and cannot touch admin, another database or ArangoDB's _system;
#            the Neo4j migrator is a login of its own that can end the app's connections and still sign in
#   fence    MongoDB: revoking readWrite plus killAllSessions refuses the app's writes (a transaction opened before, an open
#            connection, a new one) while the administrator reads; running mongodb-users again does not give readWrite back,
#            nor the collMod role while the fence reads retired.
#            ArangoDB: the fencer puts the server in read-only mode; the app's writes (in a stream transaction opened before,
#            and new ones) are refused while root reads
#
# Env: STORE_USERS_ONLY=mongo|arango|neo4j, STORE_USERS_OLD_COMPOSE=<docker-compose.yml of the release upgraded from>,
# STORE_USERS_PROJECT=<prefix of the project names> (default pxh-storeusers-<pid>).
# Run: ${PXH_LANE:-} bash deployment/docker-compose/tests/store_users_test.sh
# ==============================================================================
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
OLD_COMPOSE="${STORE_USERS_OLD_COMPOSE:-$COMPOSE_DIR/docker-compose.yml}"
ONLY="${STORE_USERS_ONLY:-}"
BASE="${STORE_USERS_PROJECT:-pxh-storeusers-$$}"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/storeusers.XXXXXX")"
PASS=0; FAIL=0; PROJECTS=()
pass() { printf "  ok   - %s\n" "$1"; PASS=$((PASS + 1)); }
fail() { printf "  FAIL - %s\n" "$1"; FAIL=$((FAIL + 1)); }
expect() { # on a failure, the last lines of $out (probe output: no passwords) help to see why
  if eval "$2"; then pass "$1"; else fail "$1"; printf '%s\n' "${out:-}" | tail -4 | sed 's/^/        /'; fi
}
rand() { ( set +o pipefail; LC_ALL=C tr -dc 'a-f0-9' </dev/urandom | head -c "$1" ); }  # tr never ends: head must stop it
want() { [[ -z "$ONLY" || "$ONLY" == "$1" ]]; }

# The passwords reach the probes through the environment (docker exec -e NAME), never a command line.
export ROOT_PW="$(rand 32)" ARANGO_ROOT_PW="$(rand 32)" NEO_PW="$(rand 32)" APP_PW="$(rand 32)" ARANGO_APP_PW="$(rand 32)"
export FENCER_PW="$(rand 32)" MIGRATOR_PW="$(rand 32)"
APP_LINES="MONGO_APP_USERNAME=pipeshub_app
MONGO_APP_PASSWORD=$APP_PW
ARANGO_APP_USERNAME=pipeshub_app
ARANGO_APP_PASSWORD=$ARANGO_APP_PW
ARANGO_FENCER_PASSWORD=$FENCER_PW
NEO4J_MIGRATOR_PASSWORD=$MIGRATOR_PW"

PROJECT=""; FILE="$COMPOSE_DIR/docker-compose.yml"
use() { # project-suffix compose-file: the project and file the next compose calls use, with a fresh .env
  PROJECT="$BASE-$1"; FILE="$2"; PROJECTS+=("$PROJECT")
  cat >"$WORK/$PROJECT.env" <<EOF
COMPOSE_PROJECT_NAME=$PROJECT
MONGO_PASSWORD=$ROOT_PW
ARANGO_PASSWORD=$ARANGO_ROOT_PW
NEO4J_PASSWORD=$NEO_PW
REDIS_PASSWORD=$(rand 32)
QDRANT_API_KEY=$(rand 32)
KAFKA_PASSWORD=$(rand 32)
SECRET_KEY=$(rand 64)
EOF
}
compose() {
  docker compose --env-file "$WORK/$PROJECT.env" -p "$PROJECT" --project-directory "$COMPOSE_DIR" -f "$FILE" \
    --profile graph-arango --profile graph-neo4j "$@"
}
cleanup() {
  local p
  for p in "${PROJECTS[@]}"; do
    docker compose -p "$p" --project-directory "$COMPOSE_DIR" -f "$COMPOSE_DIR/docker-compose.yml" \
      --profile graph-arango --profile graph-neo4j --env-file "$WORK/$p.env" down -v --remove-orphans >/dev/null 2>&1
  done
  rm -rf -- "$WORK"
}
trap cleanup EXIT

wait_healthy() { # service seconds
  local i state
  for ((i = 0; i < $2; i++)); do
    state="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$(compose ps -q "$1")" 2>/dev/null)"
    [[ "$state" == healthy ]] && return 0
    sleep 1
  done
  return 1
}
# Starts a one-off users service (and its store) and prints its exit code, then its log.
run_users() { # service
  local id
  compose up -d "$1" >"$WORK/up.log" 2>&1 || { cat "$WORK/up.log" >&2; echo 99; return; }
  id="$(compose ps -aq "$1")"
  docker wait "$id"
  docker logs "$id" 2>&1
}
store_for() { case "$1" in mongo) echo mongodb ;; arango) echo arango ;; neo4j) echo neo4j ;; esac; }
start_stores() {
  local s svc=()
  for s in mongo arango neo4j; do want "$s" && svc+=("$(store_for "$s")"); done
  compose up -d "${svc[@]}" >"$WORK/up.log" 2>&1 || { cat "$WORK/up.log"; fail "the stores start"; return 1; }
  for s in "${svc[@]}"; do expect "$s becomes healthy" "wait_healthy $s 180"; done
}

mongo_js() { # user-env password-env js: runs as that login in the mongodb container
  compose exec -T -e PU="$1" -e "$2" -e PPW_NAME="$2" -e APP_PW -e ROOT_PW mongodb mongosh --quiet --norc --eval "
const U = process.env.PU, P = process.env[process.env.PPW_NAME];
const conn = new Mongo('mongodb://' + U + ':' + P + '@localhost:27017/?authSource=admin&directConnection=true');
$3" 2>&1
}
arango_js() { # user password-env database js: one arangosh per login
  compose exec -T -e "$2" arango arangosh --server.endpoint tcp://localhost:8529 --server.database "$3" \
    --server.username "$1" --server.password "@$2@" --javascript.execute-string "
const r = (f) => { try { f(); return 'ok'; } catch (x) { return 'refused:' + (x.errorNum || x.code); } };
const code = (path) => arango.GET_RAW(path).code;
$4" 2>&1
}
neo() { # user password-env cypher
  compose exec -T -e NEO4J_USERNAME="$1" -e "NEO4J_PASSWORD=${!2}" neo4j cypher-shell --format plain "$3" 2>&1
}

# ------------------------------------------------------------------------------
echo "== upgrade: an install from before the app logins =="
use upgrade "$OLD_COMPOSE"
if start_stores; then
  want mongo && expect "data written as MongoDB's administrator" \
    '[[ "$(mongo_js admin ROOT_PW "print(conn.getDB(\"es\").kept.insertOne({k: 1}).acknowledged)")" == *true* ]]'
  want arango && expect "data written as ArangoDB's root" \
    '[[ "$(arango_js root ARANGO_ROOT_PW _system "db._createDatabase(\"es\")"; arango_js root ARANGO_ROOT_PW es "db._create(\"kept\"); print(db.kept.save({_key: \"k\"})._key)")" == *k* ]]'
  want neo4j && expect "data written as Neo4j's neo4j" '[[ "$(neo neo4j NEO_PW "CREATE (n:Kept {k: 1}) RETURN n.k")" == *1* ]]'
  FILE="$COMPOSE_DIR/docker-compose.yml"
  expect "this file keeps the app on the administrator's MongoDB login" \
    '[[ "$(compose config pipeshub-ai 2>/dev/null | grep MONGO_URI)" == *"//admin:"* ]]'
  expect "and on ArangoDB's root" '[[ "$(compose config pipeshub-ai 2>/dev/null | grep "ARANGO_USERNAME:")" == *root* ]]'
  if want mongo; then
    out="$(run_users mongodb-users)"
    expect "mongodb-users exits 0 and changes nothing" '[[ "$out" == 0* && "$out" == *"signs in as the administrator"* ]]'
  fi
  if want arango; then
    out="$(run_users arango-users)"
    expect "arango-users exits 0 and changes nothing" '[[ "$out" == 0* && "$out" == *"signs in as root"* ]]'
  fi
  if want neo4j; then
    out="$(run_users neo4j-users)"
    expect "neo4j-users exits 0 and changes nothing" '[[ "$out" == 0* && "$out" == *"no migrator login"* ]]'
  fi
  # The explicit step: the logins in .env, then a restart. MongoDB's without its name, as the opt-in
  # docker-compose.mongo-app-user.yml of an earlier release let it be: the name is pipeshub_app.
  grep -v '^MONGO_APP_USERNAME=' <<<"$APP_LINES" >>"$WORK/$PROJECT.env"
  expect "with them the app signs in to MongoDB as pipeshub_app" \
    '[[ "$(compose config pipeshub-ai 2>/dev/null | grep MONGO_URI)" == *"//pipeshub_app:"* ]]'
  expect "and to ArangoDB as pipeshub_app" '[[ "$(compose config pipeshub-ai 2>/dev/null | grep "ARANGO_USERNAME:")" == *pipeshub_app* ]]'
  expect "the app's container holds no administrator login for the migration tool" \
    '[[ "$(compose config pipeshub-ai 2>/dev/null)" != *MIGRATE_MONGO_URI* ]]'
  # The opt-in file of an earlier release put the administrator's login in the app's container: listed now, Compose stops and
  # says to remove it.
  out="$(compose -f "$COMPOSE_DIR/docker-compose.mongo-app-user.yml" config pipeshub-ai 2>&1)"; rc=$?
  expect "listing the retired docker-compose.mongo-app-user.yml stops Compose, naming the fix" \
    '[[ "$rc" -ne 0 && "$out" == *"remove it from PIPESHUB_COMPOSE_OVERRIDES"* && "$out" != *"$ROOT_PW"* ]]'
  if want mongo; then
    out="$(run_users mongodb-users)"
    expect "mongodb-users creates the app's login" '[[ "$out" == 0* && "$out" == *"created pipeshub_app"* ]]'
    expect "the data is reachable through it" '[[ "$(mongo_js pipeshub_app APP_PW "print(conn.getDB(\"es\").kept.countDocuments({k: 1}))")" == *1* ]]'
  fi
  if want arango; then
    out="$(run_users arango-users)"
    expect "arango-users creates the app's login and the fencer" '[[ "$out" == 0* && "$out" == *"wrote pipeshub_app"* && "$out" == *"wrote pipeshub_fencer"* ]]'
    out="$(arango_js pipeshub_app ARANGO_APP_PW es 'print("got=" + db.kept.document("k")._key)')"
    expect "the data is reachable through it" '[[ "$out" == *got=k* ]]'
  fi
  if want neo4j; then
    out="$(run_users neo4j-users)"
    expect "neo4j-users writes the migrator login" '[[ "$out" == 0* && "$out" == *"wrote the migrator login"* ]]'
    expect "the migrator reads the data" '[[ "$(neo pipeshub_migrator MIGRATOR_PW "MATCH (n:Kept) RETURN count(n)")" == *1* ]]'
    expect "the app's neo4j login still reads it" '[[ "$(neo neo4j NEO_PW "MATCH (n:Kept) RETURN count(n)")" == *1* ]]'
  fi
fi

# ------------------------------------------------------------------------------
echo "== fresh install: the app's own logins =="
use fresh "$COMPOSE_DIR/docker-compose.yml"
# A database name the app does not use (its own is es, backend/nodejs/apps/src/libs/enums/db.enum.ts): arango-users must
# still grant es, the one the app signs in to.
printf '%s\nARANGO_DB_NAME=customdb\n' "$APP_LINES" >>"$WORK/$PROJECT.env"
if start_stores; then
  if want mongo; then
    # The app's MONGO_URI carries the password as written: one that would need percent-encoding is refused before any user is.
    cp "$WORK/$PROJECT.env" "$WORK/env.kept"
    sed -i.bak 's/^MONGO_APP_PASSWORD=.*/MONGO_APP_PASSWORD=a%b@c/' "$WORK/$PROJECT.env"
    out="$(run_users mongodb-users)"
    mv "$WORK/env.kept" "$WORK/$PROJECT.env"
    expect "mongodb-users refuses a password a connection string would have to encode" \
      '[[ "$out" != 0* && "$out" == *"may contain only letters, digits and . _ ~ -"* ]]'
    out="$(run_users mongodb-users)"
    expect "mongodb-users creates the app's login" '[[ "$out" == 0* && "$out" == *"created pipeshub_app"* ]]'
    out="$(mongo_js pipeshub_app APP_PW '
const es = conn.getDB("es");
const r = (f) => { try { f(); return "ok"; } catch (x) { return "refused:" + x.code; } };
print("write=" + r(() => es.w.insertOne({a: 1})));
print("index=" + r(() => es.w.createIndex({at: 1}, {expireAfterSeconds: 60})));
print("collmod=" + r(() => es.runCommand({collMod: "w", index: {keyPattern: {at: 1}, expireAfterSeconds: 120}}).ok));
const s = conn.startSession(); s.startTransaction(); s.getDatabase("es").w.insertOne({tx: 1});
print("tx=" + r(() => s.commitTransaction()));
print("stream=" + r(() => es.w.watch().close()));
print("admin=" + r(() => conn.getDB("admin").x.insertOne({a: 1})));
print("other=" + r(() => conn.getDB("other").x.insertOne({a: 1})));
print("users=" + r(() => conn.getDB("admin").runCommand({usersInfo: 1, showCredentials: false}).ok === 1 && conn.getDB("admin").getUsers()));
print("mkuser=" + r(() => conn.getDB("es").createUser({user: "x", pwd: "y", roles: []})));
')"
    expect "the app writes its own database" '[[ "$out" == *write=ok* ]]'
    expect "creates a TTL index and changes its expiry (collMod)" '[[ "$out" == *index=ok* && "$out" == *collmod=ok* ]]'
    expect "commits a transaction and opens a change stream" '[[ "$out" == *tx=ok* && "$out" == *stream=ok* ]]'
    expect "cannot write admin" '[[ "$out" == *admin=refused:13* ]]'
    expect "cannot write another database" '[[ "$out" == *other=refused:13* ]]'
    expect "cannot read the users or create one" '[[ "$out" == *users=refused:13* && "$out" == *mkuser=refused:13* ]]'
    # A user of another name that already exists with a role outside es is not the app's own login: mongodb-users refuses it
    # before changing its password, so it keeps neither the password in .env nor any role it had.
    out="$(mongo_js admin ROOT_PW 'conn.getDB("admin").createUser({user: "pipeshub_other", pwd: process.env.ROOT_PW,
      roles: [{role: "readWrite", db: "es"}, {role: "readWrite", db: "other"}]}); print("made")')"
    cp "$WORK/$PROJECT.env" "$WORK/env.kept"
    sed -i.bak 's/^MONGO_APP_USERNAME=.*/MONGO_APP_USERNAME=pipeshub_other/' "$WORK/$PROJECT.env"
    out+="$(run_users mongodb-users)"
    mv "$WORK/env.kept" "$WORK/$PROJECT.env"
    expect "mongodb-users refuses an existing user with a role on another database" \
      '[[ "$out" == *made* && "$out" == *"holds a role outside es"* && "$out" != *"password of pipeshub_other"* ]]'
    out="$(mongo_js pipeshub_other ROOT_PW 'print("signin=" + conn.getDB("es").runCommand({ping: 1}).ok)')"
    expect "and leaves its password as it was" '[[ "$out" == *signin=1* ]]'
    # An app login made by hand for the opt-in file of an earlier release has readWrite on es and nothing else: mongodb-users
    # adds the collMod role, and only that.
    out="$(mongo_js admin ROOT_PW 'conn.getDB("admin").createUser({user: "pipeshub_hand", pwd: process.env.APP_PW,
      roles: [{role: "readWrite", db: "es"}]}); print("made")')"
    cp "$WORK/$PROJECT.env" "$WORK/env.kept"
    sed -i.bak 's/^MONGO_APP_USERNAME=.*/MONGO_APP_USERNAME=pipeshub_hand/' "$WORK/$PROJECT.env"
    out+="$(run_users mongodb-users)"
    mv "$WORK/env.kept" "$WORK/$PROJECT.env"
    out+="$(mongo_js pipeshub_hand APP_PW '
const es = conn.getDB("es");
es.h.createIndex({at: 1}, {expireAfterSeconds: 60});
try { print("collmod=" + es.runCommand({collMod: "h", index: {keyPattern: {at: 1}, expireAfterSeconds: 120}}).ok) } catch (x) { print("collmod=refused:" + x.code) }
print("roles=" + conn.getDB("admin").runCommand({connectionStatus: 1}).authInfo.authenticatedUserRoles.map((r) => r.role + "@" + r.db).sort().join(","));
')"
    expect "a hand-made app login gets the collMod role" '[[ "$out" == *made* && "$out" == *"password of pipeshub_hand"* && "$out" == *collmod=1* ]]'
    expect "and no other" '[[ "$out" == *"roles=pipeshub_app_ttl@es,readWrite@es"* ]]'
  fi
  if want arango; then
    out="$(run_users arango-users)"
    expect "arango-users creates the database, the app's login and the fencer" '[[ "$out" == 0* && "$out" == *"wrote pipeshub_app"* ]]'
    cp "$WORK/$PROJECT.env" "$WORK/env.kept"
    sed -i.bak 's/^ARANGO_APP_USERNAME=.*/ARANGO_APP_USERNAME=pipeshub_fencer/' "$WORK/$PROJECT.env"
    out="$(run_users arango-users)"
    mv "$WORK/env.kept" "$WORK/$PROJECT.env"
    expect "it refuses the fencer's name for the app" '[[ "$out" != 0* && "$out" == *"must not be root or pipeshub_fencer"* ]]'
    expect "and leaves the fencer's password as it was" \
      '[[ "$(arango_js pipeshub_fencer FENCER_PW _system "print(\"fencer=\" + db._name())")" == *fencer=_system* ]]'
    # An existing account that reaches another database is not the app's own: arango-users refuses it before changing its
    # password, so it keeps that access and the password it had.
    out="$(arango_js root ARANGO_ROOT_PW _system 'const u = require("@arangodb/users"); db._createDatabase("otherdb");
u.save("pipeshub_other", require("internal").env.ARANGO_ROOT_PW); u.grantDatabase("pipeshub_other", "otherdb", "rw"); print("made")')"
    cp "$WORK/$PROJECT.env" "$WORK/env.kept"
    sed -i.bak 's/^ARANGO_APP_USERNAME=.*/ARANGO_APP_USERNAME=pipeshub_other/' "$WORK/$PROJECT.env"
    out+="$(run_users arango-users)"
    mv "$WORK/env.kept" "$WORK/$PROJECT.env"
    expect "arango-users refuses an existing account with access to another database" \
      '[[ "$out" == *made* && "$out" == *"already reaches otherdb"* && "$out" != *"wrote pipeshub_other"* ]]'
    out="$(arango_js pipeshub_other ARANGO_ROOT_PW otherdb 'print("signin=" + db._name())')"
    expect "and leaves its password as it was" '[[ "$out" == *signin=otherdb* ]]'
    out="$(arango_js pipeshub_app ARANGO_APP_PW es '
print("create=" + r(() => db._create("w")));
print("write=" + r(() => db.w.save({a: 1})));
print("aql=" + r(() => db._query("FOR d IN w RETURN d").toArray()));
const t = db._createTransaction({collections: {write: ["w"]}}); t.collection("w").save({tx: 1});
print("tx=" + r(() => t.commit()));
print("client=" + [code("/_db/es/_api/version"), code("/_db/es/_api/database/current"), code("/_db/es/_admin/statistics")].join(","));
print("system=" + [code("/_db/_system/_api/version"), code("/_db/_system/_api/database"), code("/_db/_system/_api/user")].join(","));
print("mode=" + arango.PUT_RAW("/_db/_system/_admin/server/mode", {mode: "readonly"}).code);
')"
    expect "the app creates collections, writes, queries and commits a stream transaction in its database" \
      '[[ "$out" == *create=ok* && "$out" == *write=ok* && "$out" == *aql=ok* && "$out" == *tx=ok* ]]'
    expect "the calls the app's client makes answer through its database" '[[ "$out" == *client=200,200,200* ]]'
    expect "_system refuses it" '[[ "$out" == *system=401,401,401* ]]'
    expect "it cannot set the server's mode" '[[ "$out" == *mode=401* ]]'
  fi
  if want neo4j; then
    out="$(run_users neo4j-users)"
    expect "neo4j-users writes the migrator login" '[[ "$out" == 0* ]]'
    out="$(run_users neo4j-users)"
    expect "a second run succeeds too" '[[ "$out" == 0* ]]'
    expect "the migrator signs in, apart from the app's login" '[[ "$(neo pipeshub_migrator MIGRATOR_PW "SHOW CURRENT USER YIELD user")" == *pipeshub_migrator* ]]'
    # an app connection held open by a slow statement, then ended by the migrator
    compose exec -T -e NEO4J_USERNAME=neo4j -e "NEO4J_PASSWORD=$NEO_PW" neo4j cypher-shell \
      "UNWIND range(1, 400000000) AS i WITH i WHERE i < 0 RETURN count(i)" >"$WORK/neo-app.log" 2>&1 &
    app_pid=$!
    for _ in $(seq 60); do   # until the app's connection is listed (bounded: 30 s)
      [[ "$(neo pipeshub_migrator MIGRATOR_PW "CALL dbms.listConnections() YIELD username WHERE username = 'neo4j' RETURN count(*)")" =~ [1-9] ]] && break
      sleep 0.5
    done
    killed="$(neo pipeshub_migrator MIGRATOR_PW "CALL dbms.listConnections() YIELD connectionId, username WHERE username = 'neo4j'
      WITH collect(connectionId) AS ids CALL dbms.killConnections(ids) YIELD connectionId RETURN count(connectionId)")"
    wait "$app_pid"; app_rc=$?
    expect "the migrator ends the app's connections" '[[ "$killed" =~ [1-9] && "$app_rc" -ne 0 ]]'
    expect "and still signs in" '[[ "$(neo pipeshub_migrator MIGRATOR_PW "RETURN 7")" == *7* ]]'
  fi
fi

# ------------------------------------------------------------------------------
echo "== fence probe (fresh install) =="
if want mongo && [[ "$PROJECT" == "$BASE-fresh" ]]; then
  out="$(mongo_js pipeshub_app APP_PW '
const es = conn.getDB("es"), root = new Mongo("mongodb://admin:" + process.env.ROOT_PW + "@localhost:27017/?authSource=admin&directConnection=true");
const r = (f) => { try { f(); return "ok"; } catch (x) { return "refused:" + x.code; } };
const s = conn.startSession(); s.startTransaction(); s.getDatabase("es").f.insertOne({before: 1});
const admin = root.getDB("admin");
admin.runCommand({grantRolesToUser: "pipeshub_app", roles: [{role: "read", db: "es"}]});
admin.runCommand({revokeRolesFromUser: "pipeshub_app", roles: [{role: "readWrite", db: "es"}, {role: "pipeshub_app_ttl", db: "es"}]});
root.getDB("es").docstore_fence.replaceOne({_id: "fence"}, {_id: "fence", mode: "retired", epoch: 2, at: new Date()}, {upsert: true});
admin.runCommand({killAllSessions: []});
print("txcommit=" + r(() => s.commitTransaction()));
print("open=" + r(() => es.f.insertOne({after: 1})));
const fresh = new Mongo("mongodb://pipeshub_app:" + process.env.APP_PW + "@localhost:27017/?authSource=admin&directConnection=true");
print("new=" + r(() => fresh.getDB("es").f.insertOne({after: 2})));
print("appreads=" + r(() => fresh.getDB("es").w.findOne()));
print("rootreads=" + root.getDB("es").w.countDocuments({}));
print("landed=" + root.getDB("es").f.countDocuments({}));
')"
  expect "a transaction opened before the fence does not commit" '[[ "$out" == *txcommit=refused:* && "$out" == *landed=0* ]]'
  expect "an open connection and a new one are refused" '[[ "$out" == *open=refused:13* && "$out" == *new=refused:13* ]]'
  expect "the administrator (the migrator) still reads" '[[ "$out" =~ rootreads=[1-9] ]]'
  expect "the app still reads" '[[ "$out" == *appreads=ok* ]]'
  out="$(run_users mongodb-users)"
  expect "mongodb-users runs again (a restart)" '[[ "$out" == 0* && "$out" == *"password of pipeshub_app"* ]]'
  expect "and does not give readWrite back" \
    '[[ "$(mongo_js pipeshub_app APP_PW "try { conn.getDB(\"es\").f.insertOne({a: 3}); print(\"wrote\") } catch (x) { print(\"refused:\" + x.code) }")" == *refused:13* ]]'
  # collMod changes a TTL index's expiry, and so what MongoDB deletes: the switch takes that role too, and a restart while the
  # fence reads retired must not give it back. Once the fence is active again (a rollback), a restart grants it as before.
  collmod_js='try { print("collmod=" + conn.getDB("es").runCommand({collMod: "w", index: {keyPattern: {at: 1}, expireAfterSeconds: 180}}).ok) } catch (x) { print("collmod=refused:" + x.code) }
print("roles=" + conn.getDB("admin").runCommand({connectionStatus: 1}).authInfo.authenticatedUserRoles.map((r) => r.role + "@" + r.db).sort().join(","));'
  out="$(mongo_js pipeshub_app APP_PW "$collmod_js")"
  expect "nor the collMod role while MongoDB is retired" '[[ "$out" == *collmod=refused:13* && "$out" == *"roles=read@es"* ]]'
  out="$(mongo_js admin ROOT_PW 'print("fence=" + conn.getDB("es").docstore_fence.updateOne({_id: "fence"}, {$set: {mode: "active"}}).modifiedCount)')"
  out+="$(run_users mongodb-users)"
  out+="$(mongo_js pipeshub_app APP_PW "$collmod_js")"
  expect "after a rollback a restart gives the collMod role back" \
    '[[ "$out" == *fence=1* && "$out" == *"password of pipeshub_app"* && "$out" == *collmod=1* && "$out" == *"roles=pipeshub_app_ttl@es,read@es"* ]]'
fi
if want arango && [[ "$PROJECT" == "$BASE-fresh" ]]; then
  # A stream transaction outlives the arangosh that opened it, so each login runs in its own process.
  out="$(arango_js pipeshub_app ARANGO_APP_PW es '
const t = db._createTransaction({collections: {write: ["w"]}}); t.collection("w").save({before: 1}); print("trx=" + t.id());')"
  trx="$(sed -n 's/^trx=\([0-9]*\).*/\1/p' <<<"$out")"
  out="$(arango_js pipeshub_fencer FENCER_PW _system 'print("fence=" + arango.PUT_RAW("/_admin/server/mode", {mode: "readonly"}).code);
print("mode=" + arango.GET("/_admin/server/availability").mode);')"
  out+="$(arango_js pipeshub_app ARANGO_APP_PW es "
const h = {'x-arango-trx-id': '$trx'};
const w = arango.POST_RAW('/_api/document/w', {inside: 1}, h);
print('txwrite=' + w.code + ':' + (w.parsedBody || {}).errorNum);
const c = arango.PUT_RAW('/_api/transaction/$trx', {});
print('txcommit=' + c.code + ':' + (c.parsedBody || {}).errorNum);
print('new=' + r(() => db.w.save({after: 1})));")"
  out+="$(arango_js root ARANGO_ROOT_PW es 'print("rootwrite=" + r(() => db.w.save({root: 1})));
print("rootreads=" + db.w.count());')"
  out+="$(arango_js pipeshub_fencer FENCER_PW _system 'print("unfence=" + arango.PUT_RAW("/_admin/server/mode", {mode: "default"}).code);')"
  out+="$(arango_js pipeshub_app ARANGO_APP_PW es 'print("after=" + r(() => db.w.save({later: 1})));
print("landed=" + db._query("FOR d IN w FILTER d.before == 1 OR d.inside == 1 RETURN 1").toArray().length);')"
  expect "the fencer sets read-only mode" '[[ "$out" == *fence=200* && "$out" == *mode=readonly* ]]'
  expect "a stream transaction opened before is refused, and does not commit" \
    '[[ -n "$trx" && "$out" == *txwrite=403:1004* && "$out" == *txcommit=403:1004* && "$out" == *landed=0* ]]'
  expect "a new write is refused, root's too" '[[ "$out" == *new=refused:1004* && "$out" == *rootwrite=refused:1004* ]]'
  expect "root (the migrator) still reads" '[[ "$out" =~ rootreads=[1-9] ]]'
  expect "unfencing gives writes back" '[[ "$out" == *unfence=200* && "$out" == *after=ok* ]]'
fi

printf "\n%d passed, %d failed\n" "$PASS" "$FAIL"
[[ "$FAIL" -eq 0 ]]

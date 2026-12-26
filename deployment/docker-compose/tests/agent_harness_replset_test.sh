#!/usr/bin/env bash
set -euo pipefail

compose_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
project_name="pipeshub-agent-harness-rs-${RANDOM}-${RANDOM}"
mongo_password="agent-harness-test-password"

compose=(
  docker compose
  --env-file /dev/null
  --project-name "${project_name}"
  --file "${compose_dir}/docker-compose.yml"
  --file "${compose_dir}/docker-compose.agent-harness.yml"
  --file "${compose_dir}/tests/docker-compose.agent-harness.test.yml"
)

cleanup() {
  "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

export MONGO_PASSWORD="${mongo_password}"
export MONGO_USERNAME=admin
# The base file holds mongod to 2 GiB; the itest suites' churn of databases (see below) peaked at 1.75 GiB of it.
export MONGO_MEMORY_LIMIT="${MONGO_MEMORY_LIMIT:-4G}"
export REDIS_PASSWORD=agent-harness-test-redis-password
# SEC-D-06: Compose renders only with every store's credential.
export QDRANT_API_KEY=agent-harness-test-qdrant-key KAFKA_PASSWORD=agent-harness-test-kafka-password

"${compose[@]}" config --quiet
"${compose[@]}" up --detach --wait mongodb

transaction_script='const s=db.getMongo().startSession(); const d=s.getDatabase("agent_harness_compose_test"); s.startTransaction(); d.a.insertOne({_id:1}); d.b.insertOne({_id:1}); s.commitTransaction(); const ok=d.a.countDocuments({_id:1})===1 && d.b.countDocuments({_id:1})===1; d.dropDatabase(); s.endSession(); quit(ok ? 0 : 1);'

run_transaction() {
  "${compose[@]}" exec --no-TTY mongodb mongosh \
    --quiet \
    --host localhost \
    --username "${MONGO_USERNAME}" \
    --password "${MONGO_PASSWORD}" \
    --authenticationDatabase admin \
    --eval "${transaction_script}"
}

run_transaction

mongosh_admin() {
  "${compose[@]}" exec --no-TTY mongodb mongosh \
    --quiet \
    --host localhost \
    --username "${MONGO_USERNAME}" \
    --password "${MONGO_PASSWORD}" \
    --authenticationDatabase admin \
    --eval "$1"
}

if [[ "${AGENT_HARNESS_RUN_NODE_ADMISSION_TEST:-false}" == "true" ]]; then
  # Every itest suite builds a database of its own (~130 collections, ~480 indexes) and drops it. MongoDB keeps
  # a dropped collection's and index's table open until its drop is older than the snapshot history window
  # (300 s by default), so with ~70 suites in a few minutes some 25000 tables stay open and mongod, held to 2 GiB
  # by the base file, is killed for memory. Each suite's connect then fails and the lane runs to its timeout
  # with no error printed. A window of seconds lets the drops finish while the suites run; the suites read
  # nothing older than the transaction they are in.
  mongosh_admin 'const r = db.adminCommand({setParameter: 1, minSnapshotHistoryWindowInSeconds: 10}); quit(r.ok === 1 ? 0 : 1);'
  window=$(mongosh_admin 'print(db.adminCommand({getParameter: 1, minSnapshotHistoryWindowInSeconds: 1}).minSnapshotHistoryWindowInSeconds)')
  if [[ "${window}" != "10" ]]; then
    echo "MongoDB kept a snapshot history window of ${window} s, not 10 s" >&2
    exit 1
  fi
  mongo_endpoint=$("${compose[@]}" port mongodb 27017)
  mongo_port=${mongo_endpoint##*:}
  repo_dir=$(cd "${compose_dir}/../.." && pwd)
  mongo_uri="mongodb://${MONGO_USERNAME}:${MONGO_PASSWORD}@127.0.0.1:${mongo_port}/?authSource=admin&replicaSet=rs0&directConnection=true"
  # The itests take the replica set from MONGO_IT_URI and need REDIS_IT_URL as well (the caller runs Redis);
  # require-itest-stores stops the run up front when either is missing, rather than mid-load.
  # --no-config skips the unit suite's mocks; the harness-on helper is required by name, as test:itest does: the
  # itests run as a hardened install whose orgs have the harness on (the Labs default is off since BETA).
  mocha_status=0
  (
    cd "${repo_dir}/backend/nodejs/apps"
    AGENT_HARNESS_TEST_MONGO_URI="${mongo_uri}" MONGO_IT_URI="${mongo_uri}" REPLICA_SET_AVAILABLE=true \
      AGENT_HARNESS_WORKER_ENABLED=true \
      TS_NODE_PROJECT=tsconfig.test.json \
      npx mocha --no-config \
        --require reflect-metadata \
        --require ts-node/register \
        --require ./tests/helpers/require-itest-stores.ts \
        --require ./tests/helpers/telemetry-env-global.ts \
        --require ./tests/helpers/harness-switch-env-global.ts \
        --timeout 30000 \
        --extension ts \
        --exit \
        tests/integration/agent-harness/mongo-admission.integration.test.ts \
        'tests/modules/agent-harness/*.mongo.itest.ts' \
        'tests/modules/control-plane/*.mongo.itest.ts'
  ) || mocha_status=$?

  # What the lane's failure looked like: a mongod killed for memory (restart: always brings it back, with every
  # connection of the run closed) and, behind it, tables of dropped databases still open.
  # --all: a mongod that died and was not restarted is not listed otherwise.
  mongod_id=$("${compose[@]}" ps --all --quiet mongodb)
  if [[ -z "${mongod_id}" ]]; then
    echo "no mongod container is left to ask" >&2
    exit 1
  fi
  mongod_state=$(docker inspect --format '{{.State.Status}} exit={{.State.ExitCode}} oomkilled={{.State.OOMKilled}} restarts={{.RestartCount}}' "${mongod_id}")
  if [[ "${mongod_state}" != "running exit=0 oomkilled=false restarts=0" ]]; then
    echo "mongod did not stay up through the suites (${mongod_state}; killed for memory?)" >&2
    exit 1
  fi
  # The last suite's own drops are still pending (their window is the 10 s above, then a checkpoint): wait for
  # them. What this catches is the pile of ~25000 that stays for the 300 s of the default window.
  # Read again after every wait, the last one included: 24 waits of 5 s between 25 reads.
  pending=-1
  for attempt in $(seq 1 25); do
    pending=$(mongosh_admin 'print(Number(db.serverStatus().storageEngine.dropPendingIdents))')
    if [[ "${pending}" =~ ^[0-9]+$ ]] && (( pending <= 500 )); then
      break
    fi
    if (( attempt < 25 )); then
      sleep 5
    fi
  done
  if [[ ! "${pending}" =~ ^[0-9]+$ ]] || (( pending > 500 )); then
    echo "mongod holds ${pending} tables of dropped collections and indexes open two minutes after the suites" >&2
    exit 1
  fi
  # Failed suites are reported above this line by mocha; the checks above name a mongod that did not survive them.
  if (( mocha_status != 0 )); then
    exit "${mocha_status}"
  fi
fi

# The healthcheck that initiated the set keeps running; after a restart the
# persisted config and key must bring the member back as primary.
"${compose[@]}" restart mongodb
"${compose[@]}" up --detach --wait mongodb
run_transaction

primary=$(
  "${compose[@]}" exec --no-TTY mongodb mongosh \
    --quiet \
    --host localhost \
    --username "${MONGO_USERNAME}" \
    --password "${MONGO_PASSWORD}" \
    --authenticationDatabase admin \
    --eval 'db.hello().isWritablePrimary'
)

if [[ "${primary}" != "true" ]]; then
  echo "MongoDB replica set did not become writable primary" >&2
  exit 1
fi

echo "Agent harness MongoDB replica-set transaction test passed"

#!/usr/bin/env bash
# An upgrade stops the app before the migration job runs, and starts it after the job exits 0, whatever changed. Toy services stand
# in for pipeshub-migrate (job), pipeshub-placement (worker) and the app; their dependencies are copied from the rendered
# docker-compose.postgres-only.yml: the worker waits for the job, the app for the job and the worker
# (tests/compose_migrate_deps_test.sh checks every other PostgreSQL service has the same dependency on the job). Cases:
#   1. the app's and the job's containers both change (a new release): the app and the worker stop first, start after the job;
#   2. only the job's container changes (a newer checkout, the app image unchanged or pinned): the same;
#   3. nothing changes (a plain re-run of `up -d`): neither is restarted;
#   4. the job changes and exits 1: the app and the worker stop first and are not started again.
# For each, no start or stop of the app or the worker falls between the job's start and its exit (judge, checked first on canned
# events). Without `restart: true` on the dependency, case 2 leaves the app serving while the job runs (Docker Compose v5
# recreates only the changed job). Needs a Docker daemon and docker compose; without them it prints a skip line and exits 0,
# except under CI (CI=true), where it fails.
# Run: bash deployment/docker-compose/tests/compose_migrate_order_test.sh   (PROJECT names the throwaway Compose project)
set -euo pipefail
cd "$(dirname "$0")/.."
DOCKER="${DOCKER:-docker}"
fail=0
check() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1: got '$2', wanted '$3'"; fail=1; fi; }

# judge EVENTS MARK SERVICE: the container events from line MARK on ("<time> <service> <action>" each), judged for SERVICE.
# Prints four words: was SERVICE stopped when the job started, did it neither start nor stop while the job ran (from the job's
# first start to its last exit), did it start at any time after the job exited (even if it stopped again: the end state is checked
# apart), and did it start or stop at all.
judge() {
  python3 - "$@" <<'EOF'
import sys
path, mark, svc = sys.argv[1], int(sys.argv[2]), sys.argv[3]
ev = [(int(t), s, a) for t, s, a in (l.split() for l in open(path).read().splitlines()[mark:] if len(l.split()) == 3)
      if a in ("start", "die")]
mine = [(t, a) for t, s, a in ev if s == svc]
job_start = next((t for t, s, a in ev if s == "job" and a == "start"), None)
job_die = next((t for t, s, a in reversed(ev) if s == "job" and a == "die"), None)
stopped = clean = started = False
if job_start is not None and job_die is not None and job_die > job_start:
    before = [a for t, a in mine if t < job_start]
    stopped = bool(before) and before[-1] == "die"
    clean = not any(job_start <= t <= job_die for t, _ in mine)
    started = any(a == "start" for t, a in mine if t > job_die)
print(" ".join("yes" if b else "no" for b in (stopped, clean, started, bool(mine))))
EOF
}

# The judge itself, on canned events.
canned="$(mktemp)"
printf '%s\n' "1 app die" "2 job start" "3 job die" "4 app start" \
  "5 app die" "6 job start" "7 app start" "8 app die" "9 job die" "10 app start" \
  "11 app die" "12 app start" "13 job start" "14 job die" "15 app start" \
  "16 job start" "17 job die" \
  "18 app die" "19 job start" "20 job die" \
  "21 app die" "22 job start" "23 job die" "24 app start" "25 app die" > "$canned"
seg() { sed -n "$1,$2p" "$canned" > "$canned.seg"; judge "$canned.seg" 0 app; }
check "judge: stopped before, idle during, started after" "$(seg 1 4)" "yes yes yes yes"
check "judge: a start and a stop while the job runs" "$(seg 5 10)" "yes no yes yes"
check "judge: started again before the job starts" "$(seg 11 15)" "no yes yes yes"
check "judge: never stopped" "$(seg 16 17)" "no yes no no"
check "judge: not started after the job" "$(seg 18 20)" "yes yes no yes"
check "judge: started after the job, then stopped again" "$(seg 21 25)" "yes yes yes yes"
rm -f "$canned" "$canned.seg"

if ! $DOCKER info >/dev/null 2>&1 || ! $DOCKER compose version >/dev/null 2>&1; then
  if [ "${CI:-}" = true ]; then echo "FAIL compose_migrate_order_test.sh needs a Docker daemon and docker compose, and CI has none"; exit 1; fi
  echo "skip: compose_migrate_order_test.sh needs a Docker daemon and docker compose"; exit "$fail"
fi
echo "docker compose $($DOCKER compose version --short)"
IMAGE="python:3.12-slim@sha256:f77ac9e44ae96ef2c90b8053ea08c31f8be030f824196b0ae4db6d462c84e51f"
PROJECT="${PROJECT:-migrate-order-$$}"
work="$(mktemp -d)"
events_pid=""
dc() { $DOCKER compose -p "$PROJECT" -f "$work/toy.json" "$@"; }
cleanup() {
  [ -z "$events_pid" ] || kill "$events_pid" 2>/dev/null || true
  dc down -v --remove-orphans -t 1 >/dev/null 2>&1 || true
  rm -rf "$work"
}
trap cleanup EXIT

for v in ADMIN NODE CONNECTORS INDEXING QUERY JOBS MIGRATE BACKUP KV MONITOR; do echo "PG_${v}_PASSWORD=pw"; done > "$work/env"
COMPOSE_PROFILES='*' $DOCKER compose --env-file "$work/env" -p "$PROJECT" -f docker-compose.yml -f docker-compose.postgres-only.yml \
  config --format json > "$work/real.json"
python3 - "$work/real.json" "$IMAGE" > "$work/toy.json" <<'EOF'
import json, sys
real, img = json.load(open(sys.argv[1]))["services"], sys.argv[2]
app, worker = real["pipeshub-ai"]["depends_on"], real["pipeshub-placement"]["depends_on"]
loop = ["sh", "-c", "trap 'exit 0' TERM; while :; do sleep 0.2; done"]
print(json.dumps({"services": {
    "job": {"image": img, "command": ["sh", "-c", "echo job $$REL; sleep 3; exit $$CODE"],
            "environment": {"REL": "${JOB_REL}", "CODE": "${JOB_CODE:-0}"}, "restart": "no"},
    "worker": {"image": img, "command": loop, "stop_grace_period": "2s", "depends_on": {"job": worker["pipeshub-migrate"]}},
    "app": {"image": img, "command": loop, "environment": {"REL": "${APP_REL}"}, "stop_grace_period": "2s",
            "depends_on": {"job": app["pipeshub-migrate"], "worker": app["pipeshub-placement"]}},
}}))
EOF
echo "dependencies: $(python3 -c 'import json,sys; s=json.load(open(sys.argv[1]))["services"]; print({n: s[n]["depends_on"] for n in ("worker", "app")})' "$work/toy.json")"
$DOCKER image inspect "$IMAGE" >/dev/null 2>&1 || $DOCKER pull -q "$IMAGE" >/dev/null

$DOCKER events --filter type=container --filter "label=com.docker.compose.project=$PROJECT" \
  --format '{{.TimeNano}} {{index .Actor.Attributes "com.docker.compose.service"}} {{.Action}}' > "$work/events" &
events_pid=$!
sleep 1
# up JOB_REL APP_REL [JOB_CODE]: one `up -d`; its exit code is in up_rc.
up() { up_rc=0; JOB_REL="$1" APP_REL="$2" JOB_CODE="${3:-0}" timeout 180 $DOCKER compose -p "$PROJECT" -f "$work/toy.json" up -d >/dev/null 2>&1 || up_rc=$?; sleep 1; }
state() { $DOCKER ps -a --filter "label=com.docker.compose.project=$PROJECT" --filter "label=com.docker.compose.service=$1" --format '{{.State}}' | sed -n 1p; }
# expect CASE MARK SERVICE WANT STATE: SERVICE's events since MARK judged WANT, and its container in STATE at the end.
expect() {
  local stopped clean started touched
  read -r stopped clean started touched <<< "$(judge "$work/events" "$2" "$3")"
  case $4 in
    restarted) check "$1: the $3 stops before the job starts" "$stopped" yes
               check "$1: the $3 neither starts nor stops while the job runs" "$clean" yes
               check "$1: the $3 starts after the job exits" "$started" yes ;;
    untouched) check "$1: the $3 is not restarted" "$touched" no ;;
    held)      check "$1: the $3 stops before the job starts" "$stopped" yes
               check "$1: the $3 neither starts nor stops while the job runs" "$clean" yes
               check "$1: the $3 is not started after the job fails" "$started" no ;;
  esac
  check "$1: the $3 is $5 at the end" "$(state "$3")" "$5"
}

up 1 1
check "the first start succeeds" "$up_rc" 0
check "the first start runs the app" "$(state app)" running

mark="$(wc -l < "$work/events")"; up 2 2
check "both changed: up succeeds" "$up_rc" 0
for s in app worker; do expect "both changed" "$mark" "$s" restarted running; done

mark="$(wc -l < "$work/events")"; up 3 2
check "only the job changed: up succeeds" "$up_rc" 0
for s in app worker; do expect "only the job changed" "$mark" "$s" restarted running; done

mark="$(wc -l < "$work/events")"; up 3 2
check "nothing changed: up succeeds" "$up_rc" 0
for s in app worker; do expect "nothing changed" "$mark" "$s" untouched running; done

mark="$(wc -l < "$work/events")"; up 4 2 1
if [ "$up_rc" -ne 0 ]; then echo "ok   the job fails: up exits $up_rc"; else echo "FAIL the job fails: up exits 0"; fail=1; fi
for s in app worker; do expect "the job fails" "$mark" "$s" held exited; done
exit "$fail"

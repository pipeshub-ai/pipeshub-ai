#!/usr/bin/env bash
# An upgrade stops the app before the migration job runs, and starts it after the job exits 0, whatever changed. Two toy
# services stand in for pipeshub-migrate and the app; the app's dependency on the job is copied from the rendered
# docker-compose.postgres-docstore.yml (tests/compose_migrate_deps_test.sh checks every other one is the same). Three cases:
#   1. the app's and the job's containers both change (a new release): the app stops first, starts after the job;
#   2. only the job's container changes (a newer checkout, the app image unchanged or pinned): the same;
#   3. nothing changes (a plain re-run of `up -d`): the app is not restarted.
# Without `restart: true` on the dependency, case 2 leaves the app serving while the job runs (Docker Compose v5 recreates
# only the changed job). Needs a Docker daemon and docker compose; without them it prints a skip line and exits 0.
# Run: bash deployment/docker-compose/tests/compose_migrate_order_test.sh   (PROJECT names the throwaway Compose project)
set -euo pipefail
cd "$(dirname "$0")/.."
DOCKER="${DOCKER:-docker}"
if ! $DOCKER info >/dev/null 2>&1 || ! $DOCKER compose version >/dev/null 2>&1; then
  echo "skip: compose_migrate_order_test.sh needs a Docker daemon and docker compose"; exit 0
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
fail=0
check() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1: got '$2', wanted '$3'"; fail=1; fi; }

for v in ADMIN NODE CONNECTORS INDEXING QUERY JOBS MIGRATE BACKUP KV; do echo "PG_${v}_PASSWORD=pw"; done > "$work/env"
COMPOSE_PROFILES='*' $DOCKER compose --env-file "$work/env" -p "$PROJECT" -f docker-compose.yml -f docker-compose.postgres-docstore.yml \
  config --format json > "$work/real.json"
python3 - "$work/real.json" "$IMAGE" > "$work/toy.json" <<'EOF'
import json, sys
dep = json.load(open(sys.argv[1]))["services"]["pipeshub-ai"]["depends_on"]["pipeshub-migrate"]
img = sys.argv[2]
print(json.dumps({"services": {
    "job": {"image": img, "command": ["sh", "-c", "echo job $$REL; sleep 3"], "environment": {"REL": "${JOB_REL}"}, "restart": "no"},
    "app": {"image": img, "command": ["sh", "-c", "trap 'exit 0' TERM; while :; do sleep 0.2; done"],
            "environment": {"REL": "${APP_REL}"}, "stop_grace_period": "2s", "depends_on": {"job": dep}},
}}))
EOF
echo "the app's dependency on the job: $(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["services"]["app"]["depends_on"]["job"])' "$work/toy.json")"
$DOCKER image inspect "$IMAGE" >/dev/null 2>&1 || $DOCKER pull -q "$IMAGE" >/dev/null

$DOCKER events --filter type=container --filter "label=com.docker.compose.project=$PROJECT" \
  --format '{{.TimeNano}} {{index .Actor.Attributes "com.docker.compose.service"}} {{.Action}}' > "$work/events" &
events_pid=$!
sleep 1
up() { JOB_REL="$1" APP_REL="$2" timeout 180 $DOCKER compose -p "$PROJECT" -f "$work/toy.json" up -d >/dev/null 2>&1; sleep 1; }

# The events of one `up -d`, judged: did the app stop before the job started, and start again after the job ended?
judge() {
  python3 - "$work/events" "$1" <<'EOF'
import sys
lines = [l.split() for l in open(sys.argv[1]).read().splitlines()[int(sys.argv[2]):] if len(l.split()) == 3]
first = lambda svc, act: next((int(t) for t, s, a in lines if s == svc and a == act), None)
last = lambda svc, act: next((int(t) for t, s, a in reversed(lines) if s == svc and a == act), None)
job_start, job_die, app_die, app_start = first("job", "start"), last("job", "die"), first("app", "die"), last("app", "start")
stopped_first = app_die is not None and job_start is not None and app_die < job_start
started_after = app_start is not None and job_die is not None and app_start > job_die
print(f"{'yes' if stopped_first else 'no'} {'yes' if started_after else 'no'} {'yes' if app_die is not None or app_start is not None else 'no'}")
EOF
}
state() { $DOCKER ps -a --filter "label=com.docker.compose.project=$PROJECT" --filter label=com.docker.compose.service=app --format '{{.State}}' | sed -n 1p; }

up 1 1
check "the first start runs the app" "$(state)" running

mark="$(wc -l < "$work/events")"; up 2 2; read -r first after _ <<< "$(judge "$mark")"
check "both changed: the app stops before the job starts" "$first" yes
check "both changed: the app starts after the job exits" "$after" yes
check "both changed: the app runs at the end" "$(state)" running

mark="$(wc -l < "$work/events")"; up 3 2; read -r first after _ <<< "$(judge "$mark")"
check "only the job changed: the app stops before the job starts" "$first" yes
check "only the job changed: the app starts after the job exits" "$after" yes
check "only the job changed: the app runs at the end" "$(state)" running

mark="$(wc -l < "$work/events")"; up 3 2; read -r _ _ touched <<< "$(judge "$mark")"
check "nothing changed: the app is not restarted" "$touched" no
check "nothing changed: the app runs at the end" "$(state)" running
exit "$fail"

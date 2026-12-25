#!/usr/bin/env bash
# While a copy made by scripts/pg-restore.sh is running (it stays up for as long as the operator wants it), the commands that
# postgres/README.md and pg-backup.sh print, `scripts/pipeshub-compose.sh exec pg-backup ...`, must still run in the scheduler's
# container. Compose before v2.39.3 lets `exec <service>` pick a running one-off of that service, so a copy started as a one-off of
# pg-backup took them: `pgbackrest check` and `backup` failed on the copy's data path, and `pg-backup.sh clear-gap-hold` took its lock in
# the copy's own /tmp, not the scheduler's, and released gap holds while the scheduler held the lock.
# The copy is started here with the service and options pg-restore.sh itself uses (read from the script), next to a scheduler that holds
# its lock. Run it with the oldest Compose you support as well (DOCKER_CONFIG naming a directory with cli-plugins/docker-compose).
# It also checks that the copy's service is never started by `up` and that install.sh --stop and --uninstall take a running copy down.
# Needs docker and the built image: PG_IMAGE_17 (default pmcompose/postgres:17-pmc, as in the other tests). No PostgreSQL server is started.
set -euo pipefail
cd "$(dirname "$0")/.."
DOCKER="${DOCKER:-docker}"
image="${PG_IMAGE_17:-pmcompose/postgres:17-pmc}"
work="$(mktemp -d)"; proj="${PROJECT_PREFIX:-pgimg}-copyexec-$$"; copy="${proj}-copy"
fail=0
check() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1: got '$2', wanted '$3'"; fail=1; fi; }
cleanup() { $DOCKER rm -f "$copy" >/dev/null 2>&1 || true; $DOCKER volume rm "$copy" >/dev/null 2>&1 || true
  dc down -v >/dev/null 2>&1 || true; rm -rf "$work"; }
trap cleanup EXIT
trap 'exit 1' INT TERM
dc() { $DOCKER compose "$@"; }
pc() { scripts/pipeshub-compose.sh "$@"; }

# the service pg-restore.sh runs the restored copy in, and every other one-off it runs: none may be a run of pg-backup
joined="$(sed -e ':a' -e '/\\$/N; s/\\\n[[:space:]]*/ /; ta' scripts/pg-restore.sh)"
svc="$(sed -n 's/^compose run -d .*--entrypoint docker-entrypoint\.sh \([a-z-]*\) .*/\1/p' <<<"$joined")"
check "pg-restore.sh starts the copy in one service" "$(wc -w <<<"$svc" | tr -d ' ')" 1
# every `compose run` (one per physical command, wherever on its line it starts: a function body included) names pg-restore-copy and
# never pg-backup
runs="$(grep -oE '(^|[^a-z_-])(compose|dc)( +-[^ ]+( +[^-][^ ]*)?)* +run +[^;|<)]*' <<<"$joined" || true)"
check "pg-restore.sh runs 5 one-offs through compose" "$(grep -c . <<<"$runs")" 5
check "the comparison runs in the scheduler's image, with no network" \
  "$(grep -c 'docker run --rm -i --network none .*--entrypoint perl "\$sched_image"' <<<"$joined")" 1
check "the restore step keeps the image's own entrypoint (an image may prepare the repository's configuration in it)" \
  "$(grep -c -- '--entrypoint pg-entrypoint.sh' <<<"$joined")" 0
check "each of them is in the copy's service, none in the scheduler's" \
  "$(grep -cE ' pg-restore-copy( |$)' <<<"$runs") $(grep -cE ' pg-backup( |$)' <<<"$runs" || true)" "5 0"

pw() { head -c 12 /dev/urandom | od -An -tx1 | tr -d ' \n'; }
{ for v in PG_ADMIN_PASSWORD PG_NODE_PASSWORD PG_CONNECTORS_PASSWORD PG_INDEXING_PASSWORD PG_QUERY_PASSWORD PG_JOBS_PASSWORD PG_MIGRATE_PASSWORD PG_BACKUP_PASSWORD PG_KV_PASSWORD; do echo "$v=$(pw)"; done
  echo "PG_MAJOR=17"; echo "PG_IMAGE=${image%:*}"; echo "PG_IMAGE_REV=${image##*:17-}"; echo REDIS_PASSWORD=x
  echo "COMPOSE_PROFILES=graph-neo4j,sandbox,postgres,postgres-migrate"; echo "PGBACKREST_ENV_FILE=$work/pgbackrest.env"
  echo "PG_BACKUP_EXPORTER_PORT=${PG_BACKUP_EXPORTER_PORT:-9188}"; } > "$work/env"
printf 'PGBACKREST_REPO1_RETENTION_FULL=2\n' > "$work/pgbackrest.env"
# the scheduler is a sleeping container here (no server to back up); the files, volumes and the rest of its service are the product's
printf 'services:\n  pg-backup:\n    command: ["sleep", "infinity"]\n    healthcheck:\n      disable: true\n' > "$work/sleep.yml"
export COMPOSE_FILE="docker-compose.yml:docker-compose.postgres-docstore.yml:docker-compose.postgres-backup.yml:$work/sleep.yml"
export COMPOSE_PROJECT_NAME="$proj" COMPOSE_ENV_FILES="$work/env"
echo "compose $(dc version --short), project $proj, image $image"

# the copy's service is never part of the stack: with every profile the project knows (what `docker compose --profile "*"` and the
# installer's stop and uninstall enable) it is planned with no replicas, none of the stack's profiles, no port and no dependency
all_profiles="$(sed -n 's/^ALL_COMPOSE_PROFILES="\(.*\)"$/\1/p' install.sh)"
check "install.sh lists pg-restore-copy among the profiles its stop and uninstall enable" "$(tr ',' '\n' <<<"$all_profiles" | grep -cx pg-restore-copy)" 1
for p in '*' "$all_profiles"; do
  check "planned with COMPOSE_PROFILES=${p:0:20}: no replicas, own profile, no port, no dependency" \
    "$(COMPOSE_PROFILES="$p" dc config --format json | perl -MJSON::PP -e '
      my $s = decode_json(join "", <STDIN>)->{services}{"pg-restore-copy"} or die "no service";
      print join " ", $s->{deploy}{replicas}, join(",", @{$s->{profiles}}), scalar(@{$s->{ports} || []}), scalar(keys %{$s->{depends_on} || {}})')" \
    "0 pg-restore-copy 0 0"
  COMPOSE_PROFILES="$p" dc up -d --no-deps --no-build pg-restore-copy >/dev/null 2>&1 || true
  check "up -d with COMPOSE_PROFILES=${p:0:20} starts no pg-restore-copy" \
    "$($DOCKER ps -aq --filter "label=com.docker.compose.project=$proj" --filter label=com.docker.compose.service=pg-restore-copy | wc -l | tr -d ' ')" 0
done

dc up -d --no-deps --no-build pg-backup >"$work/up1.log" 2>&1 || { cat "$work/up1.log"; echo "FAIL: pg-backup did not start"; dc up -d --no-deps --no-build pg-backup 2>&1 | tail -5; exit 1; }
sched="$(dc ps -q pg-backup)"
bk() { $DOCKER exec -i "$sched" "$@"; }
hold=/var/run/postgresql/pgbackrest-gap-hold.d
bk sh -c "mkdir -p $hold && echo full-1 > $hold/000000010000000000000099"

# the copy, as pg-restore.sh starts it (its own data path, as the restored server's)
dc run -d --no-deps --name "$copy" -v "$copy:/pgbackrest-restore" \
  -e PGDATA=/pgbackrest-restore -e PGBACKREST_PG1_PATH=/pgbackrest-restore --entrypoint sleep "$svc" infinity >/dev/null
check "the copy runs" "$($DOCKER inspect -f '{{.State.Running}}' "$copy")" true

path="$(for _ in $(seq 10); do pc exec -T pg-backup sh -c 'echo "$PGBACKREST_PG1_PATH"'; done | sort | uniq -c | tr -s ' ' | tr '\n' ';')"
check "the documented exec reaches the scheduler, 10 tries of 10" "$path" " 10 /var/lib/postgresql/data;"
check "its pgbackrest command line sees the stack's data path" \
  "$(pc exec -T pg-backup sh -c 'pgbackrest --stanza=x help >/dev/null 2>&1; echo "$PGBACKREST_PG1_PATH $(hostname)"')" \
  "/var/lib/postgresql/data ${sched:0:12}"

# the scheduler holds its lock; clear-gap-hold, as pg-backup.sh prints it, must wait for it and keep the hold
# the holder says so once it has the lock, and lets go when told to (not after a fixed time)
bk sh -c 'rm -f /tmp/lock.held /tmp/lock.release; exec 9>/tmp/pg-backup.lock; flock 9; : > /tmp/lock.held; for _ in $(seq 300); do [ -f /tmp/lock.release ] && exit 0; sleep 1; done' & holder=$!
for _ in $(seq 60); do bk test -f /tmp/lock.held && break; sleep 1; done
check "the scheduler holds its lock" "$(bk test -f /tmp/lock.held && echo held || echo not)" held
rc=0; out="$(pc exec -T -e PG_BACKUP_LOCK_WAIT_SECS=3 pg-backup pg-backup.sh clear-gap-hold 2>&1)" || rc=$?
check "clear-gap-hold waits for the scheduler's lock and gives up" "$rc $(grep -c 'a backup is running' <<<"$out") $(grep -c 'expiring by retention' <<<"$out")" "1 1 0"
check "and the hold is still there" "$(bk ls -A $hold)" 000000010000000000000099
bk touch /tmp/lock.release
wait "$holder" 2>/dev/null || true

# An override of pg-backup in a Compose file of the operator's does not reach pg-restore-copy (Compose resolves `extends` inside its own
# file). A restore must then refuse, naming what differs, before it creates anything: it would read another repository than the
# scheduler writes (the older backups of the old one), finish with exit 0 and, in place, leave a server that cannot start.
secret=s3cr3t-$$
printf 'services:\n  pg-backup:\n    environment:\n      - PGBACKREST_REPO1_PATH=/var/lib/pgbackrest/moved-%s\n    volumes:\n      - %s:/extra:ro\n' "$secret" "$work" > "$work/operator.yml"
ovr="${copy}-ovr"
# the restore went past the comparison: it says it is restoring (it then fails or not, there is no backup here), and the comparison
# neither refused nor failed to run
went_on() { echo "$(grep -c 'differ in\|could not run\|rejected the project' "$work/r.log") $(grep -c '^pg-restore: restoring' "$work/r.log")"; }
restore() { local rc=0; "$@" scripts/pg-restore.sh latest --into "$ovr" > "$work/r.log" 2>&1 || rc=$?; echo "$rc"; }
rc="$(COMPOSE_FILE="$COMPOSE_FILE:$work/operator.yml" restore env)"
check "an override of pg-backup alone makes pg-restore.sh refuse, exit 2" "$rc" 2
check "naming the repository path and the mount, not their values" \
  "$(grep -c 'differ in: .*environment PGBACKREST_REPO1_PATH' "$work/r.log") $(grep -c 'volume /extra' "$work/r.log") $(grep -c "$secret" "$work/r.log")" "1 1 0"
check "and nothing was created" "$($DOCKER volume ls -q --filter "name=^$ovr\$" | wc -l | tr -d ' ')" 0
printf 'services:\n  pg-backup:\n    environment:\n      - PGBACKREST_REPO1_PATH=/var/lib/pgbackrest/moved\n  pg-restore-copy:\n    environment:\n      - PGBACKREST_REPO1_PATH=/var/lib/pgbackrest/moved\n' > "$work/mirrored.yml"
rc="$(COMPOSE_FILE="$COMPOSE_FILE:$work/mirrored.yml" restore env)"
check "the same override on both services is not refused (it goes on to the restore)" "$(went_on)" "0 1"
$DOCKER volume rm "$ovr" >/dev/null 2>&1 || true
check "without an override pg-restore.sh is not refused for a difference either" \
  "$(restore env >/dev/null; went_on)" "0 1"
$DOCKER volume rm "$ovr" >/dev/null 2>&1 || true

# the whole mount counts, not only its source and target: a repository moved with volume.subpath is another repository
printf 'services:\n  pg-backup:\n    volumes:\n      - type: volume\n        source: pg_backup_repo\n        target: /var/lib/pgbackrest\n        volume:\n          subpath: moved\n' > "$work/subpath.yml"
rc="$(COMPOSE_FILE="$COMPOSE_FILE:$work/subpath.yml" restore env)"
check "a repository moved with volume.subpath on pg-backup alone is refused" "$rc $(grep -c 'differ in: .*volume /var/lib/pgbackrest' "$work/r.log")" "2 1"
# settings of the scheduler alone do not block a restore, and TZ (which decides the backup set and the reach check's verdict for a target without an offset) does
printf 'services:\n  pg-backup:\n    cap_add: [CHOWN]\n    environment:\n      - PG_BACKUP_FULL_DAYS=3\n      - PG_BACKUP_INCR_HOURS=2\n      - PGBACKREST_LOG_LEVEL_CONSOLE=warn\n' > "$work/tuning.yml"
rc="$(COMPOSE_FILE="$COMPOSE_FILE:$work/tuning.yml" restore env)"
check "the scheduler's own tuning (PG_BACKUP_*, console log level, cap_add) does not block a restore" \
  "$(went_on)" "0 1"
$DOCKER volume rm "$ovr" >/dev/null 2>&1 || true
printf 'services:\n  pg-backup:\n    environment:\n      - TZ=Asia/Tokyo\n' > "$work/tz.yml"
rc="$(COMPOSE_FILE="$COMPOSE_FILE:$work/tz.yml" restore env)"
check "a TZ on pg-backup alone is refused" "$rc $(grep -c 'differ in: .*environment TZ' "$work/r.log")" "2 1"
# every key is compared, not a list of them: a wrapper entrypoint (the restore steps run the image's own, so what it sets is lost), a
# service whose volumes or network come from elsewhere, and a setting nobody listed all refuse
refused() { # name, pg-backup override lines (indented 4), the text the refusal must name
  printf 'services:\n  pg-backup:\n%b' "$2" > "$work/k.yml"
  local rc; rc="$(COMPOSE_FILE="$COMPOSE_FILE:$work/k.yml" restore env)"
  check "pg-backup alone with $1 is refused" "$rc $(grep -c "differ in: .*$3" "$work/r.log")" "2 1"
}
refused "a wrapper entrypoint" '    entrypoint: ["sh", "-c", "export PGBACKREST_REPO1_PATH=/var/lib/pgbackrest/moved; exec pg-entrypoint.sh \\"$$@\\"", "wrap"]\n' entrypoint
refused "volumes_from" '    volumes_from: [postgres]\n' volumes_from
refused "network_mode" '    network_mode: none\n    networks: !reset {}\n' network_mode
refused "a key nobody listed (dns)" '    dns: [192.0.2.53]\n' dns
# the networks a service is on decide what the repository's host name resolves to (QA's same-named host on two networks)
printf 'services:\n  pg-backup:\n    networks: [pipeshub, repo2]\nnetworks:\n  repo2: {}\n' > "$work/net.yml"
rc="$(COMPOSE_FILE="$COMPOSE_FILE:$work/net.yml" restore env)"
check "pg-backup alone on another network is refused" "$rc $(grep -c 'differ in: .*network repo2' "$work/r.log")" "2 1"
printf 'services:\n  pg-backup:\n    networks:\n      pipeshub:\n        priority: 5\n' > "$work/netopt.yml"
rc="$(COMPOSE_FILE="$COMPOSE_FILE:$work/netopt.yml" restore env)"
check "a priority on a network they share is not" "$(went_on)" "0 1"
$DOCKER volume rm "$ovr" >/dev/null 2>&1 || true
# what is about the scheduler's own running is not
for case in "a memory limit|    deploy:\n      resources:\n        limits:\n          memory: 2G\n" "labels|    labels:\n      a: b\n" \
  "a logging driver|    logging:\n      driver: json-file\n      options:\n        max-size: 5m\n" "a restart policy|    restart: unless-stopped\n"; do
  printf 'services:\n  pg-backup:\n%b' "${case#*|}" > "$work/k.yml"
  rc="$(COMPOSE_FILE="$COMPOSE_FILE:$work/k.yml" restore env)"
  check "pg-backup alone with ${case%%|*} is not refused" "$(went_on)" "0 1"
  $DOCKER volume rm "$ovr" >/dev/null 2>&1 || true
done

# a list whose order matters (the resolver searches dns_search in the order given) is compared in order
printf 'services:\n  pg-backup:\n    dns_search: [a.example, b.example]\n  pg-restore-copy:\n    dns_search: [b.example, a.example]\n' > "$work/order.yml"
rc="$(COMPOSE_FILE="$COMPOSE_FILE:$work/order.yml" restore env)"
check "the same dns_search names in another order are refused" "$rc $(grep -c 'differ in: .*dns_search' "$work/r.log")" "2 1"
printf 'services:\n  pg-backup:\n    dns_search: [a.example, b.example]\n  pg-restore-copy:\n    dns_search: [a.example, b.example]\n' > "$work/order.yml"
rc="$(COMPOSE_FILE="$COMPOSE_FILE:$work/order.yml" restore env)"
check "the same dns_search names in the same order are not" "$(went_on)" "0 1"
$DOCKER volume rm "$ovr" >/dev/null 2>&1 || true
# a comparison program that is missing must not pass as a comparison that found nothing
mkdir "$work/tree" && cp -r . "$work/tree/dc" && rm "$work/tree/dc/scripts/pg-restore-compare.pl"
rc=0; "$work/tree/dc/scripts/pg-restore.sh" latest --into "$ovr" > "$work/r.log" 2>&1 || rc=$?
check "a missing comparison program exits 5 before anything is restored" \
  "$rc $(grep -c 'configuration check could not run' "$work/r.log") $(grep -c '^pg-restore: restoring' "$work/r.log") $($DOCKER volume ls -q --filter "name=^$ovr\$" | wc -l | tr -d ' ')" "5 1 0 0"

# The comparison sees both services' credentials, so it runs only in the scheduler's image, and only after the host has seen that
# pg-restore-copy runs that image. An image that is not the scheduler's is never started (here it does not even exist: the old code
# started the comparison in pg-restore-copy's image and could not run)
printf 'services:\n  pg-restore-copy:\n    image: no-such.invalid/pg-restore-copy:1\n' > "$work/img.yml"
rc="$(COMPOSE_FILE="$COMPOSE_FILE:$work/img.yml" restore env)"
check "pg-restore-copy on another image is refused by the host, before any image is started" \
  "$rc $(grep -c 'pg-restore-copy runs no-such.invalid/pg-restore-copy:1' "$work/r.log") $(grep -c 'could not run' "$work/r.log")" "2 1 0"
printf 'services:\n  pg-backup:\n    image: no-such.invalid/pg-backup:1\n' > "$work/img.yml"
rc="$(COMPOSE_FILE="$COMPOSE_FILE:$work/img.yml" restore env)"
check "the same for a scheduler-only image override" "$rc $(grep -c 'pg-backup runs no-such.invalid/pg-backup:1' "$work/r.log")" "2 1"
# a check that cannot run says so, with its own exit code, and restores nothing: both services on an image without perl
printf 'services:\n  pg-backup:\n    image: busybox:stable\n  pg-restore-copy:\n    image: busybox:stable\n' > "$work/noperl.yml"
rc="$(COMPOSE_FILE="$COMPOSE_FILE:$work/noperl.yml" restore env)"
check "a check that cannot run exits 5 with its message and creates nothing" \
  "$rc $(grep -c "configuration check could not run" "$work/r.log") $($DOCKER volume ls -q --filter "name=^$ovr\$" | wc -l | tr -d ' ')" "5 1 0"
$DOCKER volume rm "$ovr" >/dev/null 2>&1 || true

# install.sh --stop and --uninstall, as it runs them (down with every installer profile): a copy that is up goes with the stack, the
# stack's volumes too. The copy's own volume is a restored database: it stays until its owner removes it.
stack_volumes() { $DOCKER volume ls -q --filter "label=com.docker.compose.project=$proj" | tr '\n' ' '; }
COMPOSE_PROFILES="$all_profiles" dc down --remove-orphans >/dev/null 2>&1 || true
check "--stop removes a running copy" "$($DOCKER ps -aq --filter "name=^$copy\$" | wc -l | tr -d ' ')" 0
check "--stop leaves the stack's network removed" "$($DOCKER network ls -q --filter "label=com.docker.compose.project=$proj" | wc -l | tr -d ' ')" 0
dc up -d --no-deps --no-build pg-backup >/dev/null 2>&1
dc run -d --no-deps --name "$copy" -v "$copy:/pgbackrest-restore" --entrypoint sleep "$svc" infinity >/dev/null
COMPOSE_PROFILES="$all_profiles" dc down -v --remove-orphans >/dev/null 2>&1 || true
check "--uninstall removes a running copy" "$($DOCKER ps -aq --filter "name=^$copy\$" | wc -l | tr -d ' ')" 0
check "and leaves none of the stack's volumes" "$(stack_volumes)" ""
exit $fail

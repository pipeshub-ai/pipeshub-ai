#!/bin/sh
# Adds the image's server defaults when the container runs postgres; any other command (pgbouncer) passes through.
set -e
if [ "$1" = postgres ]; then
  shift
  # The compose file mounts the data volume at /var/lib/postgresql/data and sets PGDATA to it, on both majors. A cluster anywhere
  # else on the container's filesystem (the volume mounted one level up by an override, or a cluster of the 18 image's default
  # 18/docker) would be ignored and an empty one initialised beside it, so the app would start on an empty database: refuse.
  root="${PG_VOLUME_ROOT:-/var/lib/postgresql}"
  here="${PGDATA:-$root/data}"
  # (data/pgdata is the Helm chart's layout: the volume's subPath directory belongs to root, so the cluster is created one level down.)
  for found in "$root" "$root/data" "$root/data/pgdata" "$root"/*/docker; do
    if [ -f "$found/PG_VERSION" ] && [ "$found" != "$here" ]; then
      echo "pg-entrypoint: this volume holds a PostgreSQL $(cat "$found/PG_VERSION") cluster in $found, but this container (PGDATA=$here) would start an empty one beside it. Not starting." >&2
      echo "pg-entrypoint: mount the data volume at $here and set PGDATA to it (the compose file does), and use the image of that major (PG_MAJOR=$(cat "$found/PG_VERSION"))." >&2
      exit 78
    fi
  done
  # One rule for every password, checked before anything is initialised: letters, digits and . _ ~ - only. They go into connection
  # URLs (where @ : / ? # % would break the parse) and the role setup's SCRAM verifier needs printable ASCII.
  check_password() {
    case "$2" in
      *[!A-Za-z0-9._~-]*) echo "pg-entrypoint: $1 may contain only letters, digits and . _ ~ - . Not starting." >&2; exit 78 ;;
    esac
  }
  # Every password is checked before the stock entrypoint runs: a cluster initialised with one missing would be left without
  # its roles, and the next start would skip initialisation and serve it as it is.
  for v in POSTGRES_PASSWORD PG_NODE_PASSWORD PG_CONNECTORS_PASSWORD PG_INDEXING_PASSWORD PG_QUERY_PASSWORD \
           PG_JOBS_PASSWORD PG_MIGRATE_PASSWORD PG_BACKUP_PASSWORD PG_KV_PASSWORD; do
    eval "val=\${$v:-}"
    [ "$v" = POSTGRES_PASSWORD ] && name=PG_ADMIN_PASSWORD || name=$v
    if [ -z "$val" ]; then
      echo "pg-entrypoint: $name is empty; set it in .env. Not starting." >&2
      exit 78
    fi
    check_password "$name" "$val"
  done
  # optional: set only when the metrics exporter is used (the monitoring login, pg-roles.sh)
  [ -z "${PG_MONITOR_PASSWORD:-}" ] || check_password PG_MONITOR_PASSWORD "$PG_MONITOR_PASSWORD"
  # Create what is missing of the roles on every start, once the server answers on TCP (the initialisation server listens on the
  # socket only), so a volume that was left half-set-up repairs itself and PgBouncer's verifier file is rewritten. A failure is
  # logged and retried, and until it succeeds the server and PgBouncer stay unhealthy (no verifier file).
  roles="${PG_ROLES_SCRIPT:-/usr/local/bin/pg-roles.sh}"
  # The verifier file is the sign that role setup succeeded (the healthchecks of the server and the pooler require it): a file left by
  # an earlier start must not vouch for this one.
  auth_dir="${PG_AUTH_DIR:-/pgbouncer-auth}"
  rm -f "$auth_dir/userlist.txt" "$auth_dir/userlist.txt.new" 2>/dev/null || true
  if [ -x "$roles" ]; then
    (
      # No cap on the wait: a slow crash recovery or a large volume can take longer than any fixed limit (the container's own
      # healthcheck and start_period decide when that is too long).
      until pg_isready -q -h 127.0.0.1 -U postgres; do sleep 1; done
      # Already the postgres user when the container runs non-root (the Helm chart does); gosu needs root.
      as_postgres() { if [ "$(id -u)" = 0 ]; then gosu postgres "$@"; else "$@"; fi; }
      # After a point-in-time restore the server answers while it still replays WAL, read-only, and role setup writes: it waits for the
      # end of recovery, at most PG_ROLES_RECOVERY_WAIT_SECS (6 h), then tries anyway (and fails and retries, as below).
      waited=0
      while [ "$(as_postgres psql -XtAq -U "${POSTGRES_USER:-postgres}" -d "${POSTGRES_DB:-pipeshub}" -c 'select pg_is_in_recovery()' 2>/dev/null)" = t ]; do
        if [ "$waited" -ge "${PG_ROLES_RECOVERY_WAIT_SECS:-21600}" ]; then
          echo "pg-entrypoint: the server is still in recovery after ${waited}s (PG_ROLES_RECOVERY_WAIT_SECS); trying role setup anyway" >&2; break
        fi
        [ $((waited % 300)) = 0 ] && echo "pg-entrypoint: the server is in recovery (replaying WAL, read-only); role setup waits until it ends (${waited}s so far)" >&2
        sleep 1; waited=$((waited + 1))
      done
      # archive_timeout is the checkpointer's to keep, and after a recovery it first sleeps a whole checkpoint_timeout (5 min): until
      # then no unfinished segment is archived. A reload wakes it, and it goes by archive_timeout from there.
      if [ -n "${PGBACKREST_STANZA:-}" ]; then
        as_postgres psql -XtAq -U "${POSTGRES_USER:-postgres}" -d "${POSTGRES_DB:-pipeshub}" -c 'select pg_reload_conf()' >/dev/null \
          || echo "pg-entrypoint: could not reload the settings; the first WAL segment may be archived some minutes late" >&2
      fi
      # Retried with a pause, so the container recovers by itself once the cause clears; a permanent failure (a bad password) keeps
      # logging and leaves the server and pooler unhealthy (no verifier file).
      while :; do
        as_postgres "$roles" && break
        echo "pg-entrypoint: role setup failed; see the lines above. Retrying in ${PG_ROLES_RETRY_SECS:-10}s" >&2
        sleep "${PG_ROLES_RETRY_SECS:-10}"
      done
    ) &
  fi
  # Backups on (docker-compose.postgres-backup.yml sets the stanza): every finished WAL segment goes to the pgBackRest repository (with
  # the archive queue capped, pgbackrest-archive-push.sh), and
  # archive_timeout closes a segment at least that often, which bounds how much a point-in-time restore can lose
  # (https://www.postgresql.org/docs/17/continuous-archiving.html, 25.3.1). Put before "$@" so the command line can still override them.
  if [ -n "${PGBACKREST_STANZA:-}" ]; then
    set -- -c archive_mode=on -c 'archive_command=pgbackrest-archive-push.sh %p' -c archive_timeout="${PG_ARCHIVE_TIMEOUT:-60}" "$@"
    # The local repository is mounted here. A new named volume takes the image directory's owner (postgres), but a host directory named
    # by PG_BACKUP_REPO is created by Docker as root:0755, and archive-push runs as postgres: hand the directory (not its contents) over
    # while still root.
    repo=/var/lib/pgbackrest
    if [ "$(id -u)" = 0 ] && [ -d "$repo" ] && [ "$(stat -c %U "$repo")" != postgres ]; then
      chown postgres:postgres "$repo" && chmod 0750 "$repo"
    fi
  fi
  # effective_cache_size allocates nothing: it tells the planner how much data shared_buffers and the file cache hold, both charged to
  # the container's memory limit. Default to 3/4 of that limit (PG_MEMORY_LIMIT in Compose); without a limit PostgreSQL keeps its 4GB.
  ecs="${PG_EFFECTIVE_CACHE_SIZE:-}"
  if [ -z "$ecs" ]; then
    cg="${PG_CGROUP_DIR:-/sys/fs/cgroup}" pcg="${PG_PROC_CGROUP:-/proc/self/cgroup}"
    # This container's own group: the mount root in a private cgroup namespace, the path /proc/self/cgroup names under the
    # host's (the mount root is then the host's, with no limit). Docker puts the limit on that group itself.
    v2="$(sed -n 's/^0:://p' "$pcg" 2>/dev/null | sed -n 1p)"
    v1="$(awk -F: '$2 ~ /(^|,)memory(,|$)/ { print $3; exit }' "$pcg" 2>/dev/null || true)"
    lim=""
    for f in "$cg${v2%/}/memory.max" "$cg/memory${v1%/}/memory.limit_in_bytes" "$cg/memory.max" "$cg/memory/memory.limit_in_bytes"; do
      if [ -r "$f" ]; then lim="$(cat "$f")"; break; fi
    done
    # "max" (cgroup v2) and cgroup v1's near-2^63 "no limit" both mean none
    case "$lim" in ''|*[!0-9]*) ;; *) [ "${#lim}" -gt 15 ] || ecs="$((lim / 4096 * 3))kB" ;; esac
  fi
  # Server connections stay open behind PgBouncer, and glibc raises these thresholds after the first large free: each connection then keeps
  # the memory of its largest query plan (~130 MB, measured), and about 60 of them outgrow PG_MEMORY_LIMIT. Fixed thresholds give it back (~40 MB).
  export MALLOC_TRIM_THRESHOLD_="${MALLOC_TRIM_THRESHOLD_:-131072}" MALLOC_MMAP_THRESHOLD_="${MALLOC_MMAP_THRESHOLD_:-131072}"
  # pg_textsearch must be preloaded (pg-restore.sh starts a restored copy with the same list). shared_buffers is ~25% of PG_MEMORY_LIMIT.
  set -- postgres \
    -c shared_preload_libraries=pg_stat_statements,auto_explain,pg_textsearch \
    -c max_connections="${PG_MAX_CONNECTIONS:-200}" \
    -c shared_buffers="${PG_SHARED_BUFFERS:-1GB}" \
    ${ecs:+-c effective_cache_size="$ecs"} \
    ${PG_AUTOVACUUM_WORK_MEM:+-c autovacuum_work_mem="$PG_AUTOVACUUM_WORK_MEM"} \
    ${PG_MAINTENANCE_WORK_MEM:+-c maintenance_work_mem="$PG_MAINTENANCE_WORK_MEM"} \
    "$@"
fi
exec docker-entrypoint.sh "$@"

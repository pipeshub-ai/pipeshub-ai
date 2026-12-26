#!/usr/bin/env bash
# Backup and restore of the Docker Compose stack: every data volume of the project, .env and the secret files.
#
#   scripts/pipeshub-backup.sh create  [--dir DIR] [--encrypt age --recipient R | --encrypt openssl --passphrase-file F]
#                                      [--offsite-cmd CMD] [--allow-bind-mounts]
#   scripts/pipeshub-backup.sh verify  BACKUP [--identity F | --passphrase-file F] [--allow-unencrypted]
#   scripts/pipeshub-backup.sh restore BACKUP [--identity F | --passphrase-file F] [--allow-unencrypted] [--overwrite]
#                                      [--force-version] [--skip-volume KEY]... [--keep-newer-volumes] [--force-pg-archive]
#   scripts/pipeshub-backup.sh list    [--dir DIR]
#   scripts/pipeshub-backup.sh prune   --keep N [--dir DIR]
#
# Restore only a backup you made and kept where others cannot write. A changed backup can take over this host.
# A BACKUP is a directory: one compressed tar per volume, the env file, manifest.txt and SHA256SUMS. `create` and `restore`
# stop the stack while they work. The volume list comes from the Compose project itself (all profiles, plus any volume on
# disk that carries the project's label), so a volume added to a compose file is backed up without changing this script.
# See deployment/docker-compose/BACKUP.md.
set -euo pipefail
umask 077

# Volumes that hold no data. Everything else is backed up.
NOT_DATA=" pg_backup_socket "

reason=""; left_out=""
die() { reason="$*"; echo "pipeshub-backup: $*" >&2; exit 1; }
say() { echo "pipeshub-backup: $*" >&2; }
usage() { sed -n '3,11p' "$0" >&2; exit 2; }

abspath() { case "$1" in /*) printf '%s' "$1" ;; *) printf '%s/%s' "$PWD" "$1" ;; esac; }
compose_dir="$(cd "$(dirname "$0")/.." && pwd)"
wrapper="$compose_dir/scripts/pipeshub-compose.sh"
compose() { "$wrapper" --profile '*' "$@"; }

[ $# -ge 1 ] || usage
cmd="$1"; shift
backup_dir="$(abspath "${PIPESHUB_BACKUP_DIR:-$compose_dir/backups}")"
src=""; encrypt=none; recipient=""; identity=""; passfile=""; offsite=""; keep=""
overwrite=0; force_version=0; force_pg=0; allow_binds=0; allow_plain=0; keep_newer=0; skip=" "
while [ $# -gt 0 ]; do
  case "$1" in
    --dir|--encrypt|--recipient|--identity|--passphrase-file|--offsite-cmd|--keep|--skip-volume)
      [ $# -ge 2 ] || usage
      case "$1" in
        --dir) backup_dir="$(abspath "$2")" ;;
        --encrypt) encrypt="$2" ;;
        --recipient) recipient="$2" ;;
        --identity) identity="$(abspath "$2")" ;;
        --passphrase-file) passfile="$(abspath "$2")" ;;
        --offsite-cmd) offsite="$2" ;;
        --keep) keep="$2" ;;
        --skip-volume) skip="$skip$2 " ;;
      esac
      shift 2 ;;
    --overwrite) overwrite=1; shift ;;
    --force-version) force_version=1; shift ;;
    --force-pg-archive) force_pg=1; shift ;;
    --allow-bind-mounts) allow_binds=1; shift ;;
    --allow-unencrypted) allow_plain=1; shift ;;
    --keep-newer-volumes) keep_newer=1; shift ;;
    -*) usage ;;
    *) [ -z "$src" ] || usage; src="$(abspath "$1")"; shift ;;
  esac
done
cd "$compose_dir"

# ── small helpers ────────────────────────────────────────────────────────────
env_key() { printf '^[[:space:]]*(export[[:space:]]+)?(%s)[[:space:]]*=' "$1"; } # args: a key, as an ERE
env_val() { # args: KEY [file]; the last assignment wins, quotes removed; spaces and `export` as Compose takes them
  local v="" t
  [ -f "${2:-.env}" ] && v="$(sed -nE "s/$(env_key "$1")//p" "${2:-.env}" | tail -1)"
  v="${v%$'\r'}"
  t="${v#"${v%%[![:space:]]*}"}"
  case "$t" in
    \"*) v="${t#\"}"; v="${v%%\"*}" ;;
    \'*) v="${t#\'}"; v="${v%%\'*}" ;;
    *) v="${v%%[[:space:]]#*}"; v="${v#"${v%%[![:space:]]*}"}"; v="${v%"${v##*[![:space:]]}"}" ;;
  esac
  printf '%s' "$v"
}
sha() { if command -v sha256sum >/dev/null 2>&1; then sha256sum "$@"; else shasum -a 256 "$@"; fi; }
free_kb() { df -Pk "$1" | awk 'NR==2 {print $4}'; }
mval() { sed -n "/^$1=/{s///p;q;}" "$2/manifest.txt"; } # the first one; no pipe that ends early (pipefail)
NAME_RE='[A-Za-z0-9][A-Za-z0-9_.-]*'
REF_RE='[A-Za-z0-9][A-Za-z0-9_./:@-]*'
LINE_RE="^(format=1|complete=1|created=[0-9]{8}T[0-9]{6}Z|project=[a-z0-9][a-z0-9_-]*|host=$NAME_RE|image_tag=[A-Za-z0-9_.-]*|app_image=$REF_RE|app_image_id=(sha256:[0-9a-f]+)?|app_image_digests=[A-Za-z0-9_./:@ -]*|encryption=(none|age|openssl)|pg_repo=external|image=$NAME_RE $REF_RE|volume=$NAME_RE $NAME_RE [0-9]{1,15}|file=$NAME_RE .+)\$"
# A new manifest line or encryption value needs a new format number, so that an older script says what it is looking at
# instead of calling a good backup corrupt. Every later script keeps reading format 1, and encryption=openssl never
# changes its meaning (BACKUP.md).
newer_format() { # args: backup; sets newer to why this script cannot read it, else to nothing
  local n
  n="$(sed -n 's/^format=//p' "$1/manifest.txt" 2>/dev/null || true)"
  newer=""
  [[ "$n" =~ ^[0-9]+$ && "$n" != 1 ]] || return 0   # missing or malformed: the checks call it corrupt
  newer="written by a newer pipeshub-backup.sh (format $n): use the script from that release"
}
# every line has one of these shapes, and the single-valued ones appear once
valid_manifest() { # args: backup
  local m="$1/manifest.txt" k
  LC_ALL=C grep -q '[[:cntrl:]]' "$m" && return 1
  LC_ALL=C grep -Evq "$LINE_RE" "$m" && return 1
  for k in format complete created project host image_tag app_image app_image_id encryption; do
    [ "$(grep -c "^$k=" "$m")" = 1 ] || return 1
  done
  LC_ALL=C grep -Evq "^[0-9a-f]{64}  $NAME_RE\$" "$1/SHA256SUMS" && return 1
  [ -z "$(sed -n 's/^volume=\([^ ]*\) .*/\1/p;s/^file=\([^ ]*\) .*/\1/p' "$m" | sort | uniq -d)" ]
}
ext_of() { case "$1" in age) echo .age ;; openssl) echo .enc ;; *) echo "" ;; esac; }

seal() { # stdin -> stdout
  case "$encrypt" in
    age) age -r "$recipient" ;;
    openssl) openssl enc -aes-256-cbc -pbkdf2 -iter 600000 -salt -pass "file:$passfile" ;;
    *) cat ;;
  esac
}
unseal() { # args: mode file
  case "$1" in
    age) age -d -i "$identity" "$2" ;;
    openssl) openssl enc -d -aes-256-cbc -pbkdf2 -iter 600000 -pass "file:$passfile" -in "$2" ;;
    none) cat "$2" ;;
    *) return 1 ;;
  esac
}
need_key() { # args: mode
  case "$1" in
    none) ;;
    age) command -v age >/dev/null 2>&1 || die "age is not installed"; [ -s "$identity" ] || die "this backup is encrypted with age: pass --identity FILE" ;;
    openssl) [ -s "$passfile" ] || die "this backup is encrypted with openssl: pass --passphrase-file FILE" ;;
    *) die "unknown encryption '$1' in the manifest" ;;
  esac
}

# Checksums: every file the manifest names must be listed in SHA256SUMS and match. Needs no key.
check_sums() { # args: backup
  local b="$1" f ext
  [ -f "$b/manifest.txt" ] && [ -f "$b/SHA256SUMS" ] || return 1
  valid_manifest "$b" || return 1
  ext="$(ext_of "$(mval encryption "$b")")"
  for f in manifest.txt $(sed -n 's/^volume=\([^ ]*\) .*/\1/p' "$b/manifest.txt" | sed "s/\$/.tar.gz$ext/") \
           $(sed -n 's/^file=\([^ ]*\).*/\1/p' "$b/manifest.txt"); do
    grep -q "  $f\$" "$b/SHA256SUMS" || return 1
  done
  (cd "$b" && sha -c SHA256SUMS >/dev/null 2>&1)
}

verify_backup() { # args: backup; checksums, then every archive decrypts and reads to the end
  local b="$1" mode key f
  [ -d "$b" ] || die "no such backup: $b"
  newer_format "$b"   # first: a later format may checksum differently too
  [ -z "$newer" ] || die "$b was $newer"
  check_sums "$b" || die "$b is incomplete or corrupt (checksum or manifest check failed)"
  mode="$(mval encryption "$b")"
  if [ "$mode" = none ] && [ -n "$identity$passfile" ] && [ "$allow_plain" != 1 ]; then
    die "you gave a key, but this backup is not encrypted: it may have been replaced. If it really is a plain backup, pass --allow-unencrypted"
  fi
  need_key "$mode"
  for key in $(sed -n 's/^volume=\([^ ]*\) .*/\1/p' "$b/manifest.txt"); do
    f="$b/$key.tar.gz$(ext_of "$mode")"
    unseal "$mode" "$f" | tar -tzf - >/dev/null 2>&1 || die "$f cannot be read: wrong key or damaged archive"
  done
  for f in $(sed -n 's/^file=\([^ ]*\).*/\1/p' "$b/manifest.txt"); do
    unseal "$mode" "$b/$f" >/dev/null 2>&1 || die "$b/$f cannot be decrypted"
  done
}

backups_in() { # [prefix]; complete backups
  local d
  for d in "$backup_dir"/pipeshub-backup-"${1:-}"*; do
    case "$d" in *.partial) continue ;; esac
    [ -d "$d" ] || continue
    printf '%s\n' "$d"
  done
}

# ── the Compose project ──────────────────────────────────────────────────────
tmp=""; project=""; app=""; helper=""
# names this host's backups in a folder that several hosts share
host="$(hostname 2>/dev/null | tr -c 'A-Za-z0-9_.\n-' '-')"; host="${host:-localhost}"
pgbackrest_file() { # args: env file; where the stack reads pgBackRest's settings from
  local f="${PGBACKREST_ENV_FILE:-$(env_val PGBACKREST_ENV_FILE "$1")}"
  f="${f:-pgbackrest.env}"
  case "$f" in /*) printf '%s' "$f" ;; *) printf '%s/%s' "$compose_dir" "${f#./}" ;; esac
}
# The only files outside the volumes that restore writes: the model server's key, and a NAME.env file directly in this
# directory other than .env. Never through a link.
may_write() { # args: kind path
  local p="$2" name
  [ -n "$p" ] && [ ! -L "$p" ] || return 1
  case "$1" in
    # local-ai itself must be a real folder; this directory may be reached through a link
    secret) { [ "$p" = "$compose_dir/local-ai/api-key" ] || [ "$p" = "$compose_dir/./local-ai/api-key" ]; } && [ ! -L "$compose_dir/local-ai" ] ;;
    settings) name="${p#"$compose_dir"/}"
              [ "$name" != "$p" ] || return 1
              case "$name" in */*|.env) return 1 ;; *.env) return 0 ;; *) return 1 ;; esac ;;
    *) return 1 ;;
  esac
}
read_project() { # fills $tmp/{declared,mounts,secrets,images,disk}; the rendered config holds secrets and stays in $tmp (0700)
  compose config >"$tmp/config.yml" || die "Compose rejected the project (above)"
  project="$(sed -n '1s/^name: //p' "$tmp/config.yml")"
  [ -n "$project" ] || die "could not read the Compose project name"
  : >"$tmp/declared"; : >"$tmp/mounts"; : >"$tmp/secrets"; : >"$tmp/images"
  awk -v d="$tmp" '
    function unq(s) { gsub(/^["\047]|["\047]$/, "", s); return s }
    function val(  s) { s = $0; sub(/^[^:]*:[ ]*/, "", s); return unq(s) }
    function flush() { if (type == "bind" && !ro) print svc "\t" source "\t" target >> (d "/mounts"); type = source = target = ""; ro = 0 }
    /^[^ ]/ { flush(); sec = $1; sub(/:$/, "", sec); svc = ""; invol = 0; next }
    /^  [^ ]/ { flush(); item = $1; sub(/:$/, "", item); svc = item; invol = 0; next }
    sec == "volumes" && /^    name:/ { print item "\t" val() >> (d "/declared"); next }
    sec == "secrets" && /^    file:/ { print item "\t" val() >> (d "/secrets"); next }
    sec != "services" { next }
    /^    [^ -]/ { flush(); invol = ($1 == "volumes:") }
    /^    image:/ { print svc "\t" val() >> (d "/images"); next }
    invol && /^      - / { flush(); if ($2 == "type:") type = $3; next }
    invol && /^        source:/ { source = val() }
    invol && /^        target:/ { target = val() }
    invol && /^        read_only: true/ { ro = 1 }
    END { flush() }
  ' "$tmp/config.yml"
  [ -s "$tmp/declared" ] || die "the Compose project declares no volumes; refusing to continue"
  docker volume ls -q >"$tmp/disk" || die "could not list Docker volumes"
  app="$(awk -F'\t' '$1 == "pipeshub-ai" {print $2; exit}' "$tmp/images")"
  [ -n "$app" ] || die "no pipeshub-ai image in the Compose project"
  helper="${PIPESHUB_BACKUP_IMAGE:-$app}"   # runs the throwaway containers only; a backup records the app's image
}
on_disk() { grep -qxF -- "$1" "$tmp/disk"; }
vol_name() { # args: key
  local n; n="$(awk -F'\t' -v k="$1" '$1 == k {print $2; exit}' "$tmp/declared")"
  printf '%s' "${n:-${project}_$1}"
}
in_volume() { # args: volume mode command...; a throwaway container with the volume on /v
  local v="$1" mode="$2"; shift 2
  docker run --rm -i --pull never --network none --user 0 -v "$v:/v$mode" --entrypoint "$1" "$helper" "${@:2}" </dev/null
}
image_id() { docker image inspect --format '{{.Id}}' "$app" 2>/dev/null || true; }
# the registry digest is the same on Docker's two image stores; the id is not
image_digests() { docker image inspect --format '{{join .RepoDigests " "}}' "$app" 2>/dev/null || true; }
# Which repository PostgreSQL archives to, from a rendered config: Compose has already read env_file and resolved every
# spelling there. Lines of "service setting value" and "service mount type source"; nothing when nothing archives.
repo_selection() { # args: rendered config
  awk '
    function flush() { if (target == "/var/lib/pgbackrest") print svc, "mount", type, source; type = source = target = "" }
    /^[^ ]/ { flush(); sec = $1; next }
    sec != "services:" { next }
    /^  [^ ]/ { flush(); svc = $1; sub(/:$/, "", svc); key = ""; next }
    /^    [^ -]/ { flush(); key = $1; next }
    key == "environment:" && /^      PGBACKREST_/ { line = $0; sub(/^ +/, "", line); sub(/: /, " ", line); gsub(/["\047]/, "", line); print svc, line; next }
    key != "volumes:" { next }
    /^      - / { flush(); if ($2 == "type:") type = $3; next }
    /^        source:/ { source = $2 }
    /^        target:/ { target = $2 }
    END { flush() }
  ' "$1" | LC_ALL=C sort
}
# outside this project's volumes: a host directory, object storage, or another server. A type this does not know counts.
repo_external() { # args: a file holding repo_selection
  awk '$2 == "mount" && $3 == "bind" { f = 1 }
       $2 ~ /^PGBACKREST_REPO[0-9]+_TYPE$/ && $3 != "posix" && $3 != "cifs" { f = 1 }
       $2 ~ /^PGBACKREST_REPO[0-9]+_HOST$/ && $3 != "" { f = 1 }
       END { exit !f }' "$1"
}
repo_volume() { awk '$2 == "mount" && $3 == "volume" { print $4; exit }' "$1"; } # args: the same; the volume key, or ""
pg_repo_external() { repo_selection "$tmp/config.yml" >"$tmp/repo" && repo_external "$tmp/repo"; }
# The config the stack will have once this file is its .env. The files are chosen as pipeshub-compose.sh chooses them,
# but from this file: the wrapper would read the .env that is there now.
render_env() { # args: env file
  local files="${COMPOSE_FILE:-}" over
  if [ -z "$files" ]; then
    files="$(env_val COMPOSE_FILE "$1")"
    over="$(env_val PIPESHUB_COMPOSE_OVERRIDES "$1")"
    [ -n "$files" ] || [ -z "$over" ] || files="docker-compose.yml:$over"
  fi
  if [ -n "$files" ]; then COMPOSE_FILE="$files" docker compose --env-file "$1" --profile '*' config
  else docker compose --env-file "$1" --profile '*' config; fi
}
# The .env that restore installs when the repository stays as selected here: the backup's, with this install's own
# lines for the repository. A file that already agrees is left as it is.
keep_repo_lines() { # args: the backup's .env (rewritten in place)
  local re; re="$(env_key 'PG_BACKUP_REPO|PGBACKREST_[A-Za-z0-9_]*')"
  [ "$(grep -E "$re" .env || true)" != "$(grep -E "$re" "$1" || true)" ] || return 0
  { grep -Ev "$re" "$1" || true; grep -E "$re" .env || true; } >"$1.merged" && mv "$1.merged" "$1"
}

# ── stopping and starting ────────────────────────────────────────────────────
running=""; restart=0; partial=""; lock=""; staged=""; created=""; emptied=""; placed_env=0; swapping=0
upgrade_lock=""; marker=0; placed_files=""; removed=0
MARKER="$compose_dir/.restore-incomplete"
on_exit() {
  local rc=$? v
  trap - EXIT
  trap '' INT TERM HUP   # a second Ctrl-C must not stop the cleanup and leave the stack down
  set +e
  if [ "$swapping" = 1 ]; then
    # something else may have started it while the data was being replaced
    remove_containers || say "COULD NOT REMOVE THE CONTAINERS. Run: scripts/pipeshub-compose.sh rm --stop --force"
    say "THE RESTORE STOPPED PART WAY THROUGH REPLACING DATA. Its containers are removed, so neither a command nor a reboot starts it on mixed data."
    say "Fix the cause and run the same restore again with --overwrite. Do not run ./install.sh before it has finished."
    say "The unpacked copies are kept in these volumes: $staged"
    rc=1
  else
    local clean=1
    for v in $staged $created; do docker volume rm "$v" >/dev/null 2>&1 || clean=0; done
    # volumes that were empty before are emptied again: the stack must not start on half an archive
    for v in $emptied; do
      docker run --rm --pull never --network none --user 0 -v "$v:/v" --entrypoint sh "$helper" -c 'find /v -mindepth 1 -delete' ||
        { say "could not empty $v, which holds part of the backup"; rc=1; clean=0; }
    done
    [ "$placed_env" = 1 ] && rm -f "$compose_dir/.env"
    for v in $placed_files; do rm -f "$v"; done
    [ "$marker" = 1 ] && [ "$clean" = 1 ] && rm -f "$MARKER"
    if [ "$restart" = 1 ] && [ -n "$running" ]; then
      start_stack
      case $? in 0|2) ;; *) say "THE STACK DID NOT START: run scripts/pipeshub-compose.sh up -d --no-build $running"; rc=1 ;; esac
    fi
  fi
  [ -n "$partial" ] && rm -rf "$partial"
  [ -n "$tmp" ] && rm -rf "$tmp"
  [ -n "$upgrade_lock" ] && own_lock "$upgrade_lock" && rm -rf "$upgrade_lock"
  [ -n "$lock" ] && [ -z "$left_running" ] && own_lock "$lock" && rm -rf "$lock"
  # last, so that they are not lost above the Compose output
  if [ -n "$left_out" ]; then
    say "NOT restored, because restore does not write these paths. Copy them yourself:"
    printf '%s' "$left_out" >&2
  fi
  [ "$rc" = 0 ] || [ -z "$reason" ] || say "FAILED: $reason"
  exit "$rc"
}
# Removes the containers, never a volume (no -v). `restart: always` would otherwise bring them back with Docker.
remove_containers() { compose rm --stop --force >&2; }
# args: services that are to start. Adds each one-shot they wait for (service_completed_successfully: a migration, a
# user setup) whose own dependencies start too. `up --no-deps` would leave those out. The config is only piped, not kept.
with_one_shots() {
  local want=" $* " deps svc dep cond other needs rest ok added=1
  deps="$("$wrapper" -p "$project" config "$@" | awk '
    /^[^ ]/ { sec = $1; svc = ""; next }
    sec != "services:" { next }
    /^  [^ ]/ { svc = $1; sub(/:$/, "", svc); on = 0; next }
    /^    [^ ]/ { on = ($1 == "depends_on:"); next }
    on && /^      [^ ]/ { dep = $1; sub(/:$/, "", dep); next }
    on && /^        condition:/ { print svc, dep, $2 }')" || return 1
  while [ "$added" = 1 ]; do
    added=0
    while read -r svc dep cond; do
      [ "$cond" = service_completed_successfully ] || continue
      case "$want" in *" $svc "*) ;; *) continue ;; esac
      case "$want" in *" $dep "*) continue ;; esac
      ok=1
      while read -r other needs rest; do
        [ "$other" = "$dep" ] || continue
        case "$want" in *" $needs "*) ;; *) ok=0 ;; esac
      done <<<"$deps"
      [ "$ok" = 0 ] || { want="$want$dep "; added=1; }
    done <<<"$deps"
  done
  printf '%s' "$want"
}
# The ONLY place that starts containers. Nothing starts while a restore is unfinished (return 2). Containers that exist
# are started; after a restore removed them they are created. Services that are gone are skipped. --no-deps: a service
# that was stopped stays stopped, though another one depends on it (`compose start` would start it too). No --profile:
# with every profile on, Compose also wants the optional services that have no container, and starts nothing.
start_stack() {
  if [ -e "$MARKER" ]; then
    say "a restore is unfinished, so the stack is not started. Run the same restore again (with --overwrite)"
    return 2
  fi
  local have svc want=""
  if [ "$removed" = 1 ]; then
    have="$(compose config --services)" || return 1
  else
    have="$(docker ps -a --filter "label=com.docker.compose.project=$project" --format '{{.Label "com.docker.compose.service"}}')" || return 1
  fi
  for svc in $running; do
    if grep -qxF -- "$svc" <<<"$have"; then want="$want $svc"; else say "not starting $svc: it no longer exists (./install.sh --no-pull recreates the stack)"; fi
  done
  [ -n "$want" ] || return 0
  say "starting the stack again"
  # shellcheck disable=SC2086 # service names
  want="$(with_one_shots $want)" || return 1
  local all="" keep=--no-recreate
  for svc in $want; do
    grep -qxF -- "$svc" <<<"$have" && all="$all $svc"
  done
  [ "$removed" = 0 ] || keep=""   # there is nothing to keep: create them
  for _ in 1 2 3; do
    # shellcheck disable=SC2086 # service names
    "$wrapper" -p "$project" up -d --no-deps --pull never --no-build $keep $all >&2 && return 0
  done
  return 1
}
# in one language and time zone, so cron and a login shell read the same text (the upgrade helper does the same)
proc_start() { LC_ALL=C TZ=UTC ps -o lstart= -p "$1" 2>/dev/null | tr -s ' ' || true; }
alive() { ps -p "$1" >/dev/null 2>&1 || kill -0 "$1" 2>/dev/null || [ -d "/proc/$1" ]; }
# The lock names its owner (pid and start time), so one left by a power cut or kill -9 is recognised and taken over,
# with the list of services that run had stopped.
left_running=""; left_project=""
owner_lines() { printf '%s\n%s\n' "$$" "$(proc_start "$$")"; }
own_lock() { [ "$(sed -n 1p "$1/owner" 2>/dev/null)" = "$$" ]; } # args: lock directory
# The owner appears complete or not at all, and only if there is none: a link fails when the name is taken. So the run
# that made the directory, however late, and a run that found it without an owner cannot both succeed.
publish_owner() { # args: lock directory
  local new="$1/owner.$$" rc=1
  owner_lines >"$new" 2>/dev/null || return 1
  # a file system without hard links: exclusive create still lets only one run make the file
  if ln "$new" "$1/owner" 2>/dev/null || (set -C; cat "$new" >"$1/owner") 2>/dev/null; then rc=0; fi
  rm -f "$new"
  return "$rc"
}
# Taking over never removes the directory: two runs can judge the same owner dead, and the slower one must not remove
# the lock the faster one holds by then. One run at a time (takeover/) replaces the owner, and only the one it judged.
take_lock() {
  local d="$compose_dir/.backup.lock" seen pid started old now=""
  if mkdir "$d" 2>/dev/null; then
    publish_owner "$d" || die "another backup or restore is running"
  else
    [ -s "$d/owner" ] || sleep 1
    if [ ! -e "$d/owner" ]; then
      publish_owner "$d" || die "another backup or restore is running"
    else
    seen="$(cat "$d/owner" 2>/dev/null || true)"
    pid="$(sed -n 1p <<<"$seen")"; started="$(sed -n 2p <<<"$seen")"
    # without hard links the file exists before its text does; still empty a minute later, its writer is gone
    [[ "$pid" =~ ^[0-9]+$ ]] || [ -n "$(find "$d/owner" -mmin +1 2>/dev/null)" ] \
      || die "another backup or restore is running (if none is, remove $d)"
    if [[ "$pid" =~ ^[0-9]+$ ]] && alive "$pid"; then
      now="$(proc_start "$pid")"
      # a live process whose start time cannot be read or compared counts as the owner
      if [ -z "$started" ] || [ -z "$now" ] || [ "$now" = "$started" ]; then
        die "another backup or restore is running (pid $pid; if it is not, remove $d)"
      fi
    fi
    mkdir "$d/takeover" 2>/dev/null || die "another backup or restore is taking over the lock (if none is, remove $d)"
    if [ "$(cat "$d/owner" 2>/dev/null || true)" != "$seen" ]; then
      rmdir "$d/takeover"
      die "another backup or restore is running (it has just taken the lock)"
    fi
    owner_lines >"$d/takeover/owner" && mv -f "$d/takeover/owner" "$d/owner" || die "could not take the lock $d"
    rmdir "$d/takeover"
    fi
    say "taking over the lock of a run that did not finish"
    [ ! -f "$d/running" ] || left_running="$(tr -c 'A-Za-z0-9_.\n-' ' ' <"$d/running")"
    left_project="$(sed -nE '/^[a-z0-9][a-z0-9_-]*$/{p;q;}' "$d/project" 2>/dev/null || true)"
    [ ! -e "$d/removed" ] || removed=1
    old="$(cat "$d/tmp" 2>/dev/null || true)"
    case "$old" in */pipeshub-backup.??????) rm -rf "$old" ;; esac   # it holds the rendered configuration
  fi
  own_lock "$d" || die "another backup or restore is running"
  lock="$d"
}
# The one-click upgrade helper, install.sh and rollback.sh take this lock too.
take_upgrade_lock() {
  local d="$compose_dir/.pipeshub-upgrade.lock" updater="$compose_dir/scripts/pipeshub-updater.sh"
  if [ -f "$updater" ]; then
    bash "$updater" --hold "$$" || die "an upgrade or install is running (or left $d behind); try again when it is done"
  else
    mkdir "$d" 2>/dev/null || die "an upgrade or install is running (or left $d behind)"
    printf '%s\n%s\n' "$$" "$(proc_start "$$")" >"$d/owner"
  fi
  upgrade_lock="$d"
  [ "$(id -u)" != 0 ] || chown -R "$(stat -c '%u:%g' "$compose_dir" 2>/dev/null || stat -f '%u:%g' "$compose_dir")" "$d" 2>/dev/null || true
}
lock_run() { # this script's lock and a temporary folder, both removed on exit
  trap on_exit EXIT
  trap 'exit 130' INT TERM HUP
  take_lock
  tmp="$(mktemp -d "${TMPDIR:-/tmp}/pipeshub-backup.XXXXXX")"
  echo "$tmp" >"$lock/tmp"
}
begin() { # for what stops the stack: the upgrade lock too
  lock_run
  take_upgrade_lock
  # a run that was killed left services stopped: bring them back now, whatever happens to this run
  if [ -n "$left_running" ] && [ -n "$left_project" ] && [ ! -e "$MARKER" ]; then
    project="$left_project"; running="$left_running"
    if start_stack; then left_running=""; removed=0; rm -f "$lock/removed"; fi
    running=""
  fi
}
# what exists and when it last started, to notice anything that ran while the data was copied
snapshot() { # args: volume names
  local v ids=""
  ids="$(docker ps -aq --filter "label=com.docker.compose.project=$project")" || return 1
  for v in "$@"; do   # also one that restore has created since the volumes were listed
    ids="$ids $(docker ps -aq --filter "volume=$v")" || return 1
  done
  ids="$(printf '%s\n' $ids | sort -u)"
  [ -z "$ids" ] && return 0
  # shellcheck disable=SC2086 # container ids
  docker inspect -f '{{.Id}} {{.State.StartedAt}} {{.State.Running}}' $ids
}
check_quiet() { # args: volume names
  local v users
  snapshot "$@" >"$tmp/after" || die "could not check the containers"
  cmp -s "$tmp/before" "$tmp/after" || die "a container was started or changed during the copy (an upgrade, a restart policy, another command)"
  for v in "$@"; do
    users="$(docker ps -q --filter "volume=$v")" || die "could not check who uses volume $v"
    [ -z "$users" ] || die "volume $v was in use by container(s) $users during the copy"
  done
}
stop_stack() {
  local v users
  compose ps --services --status running --status restarting >"$tmp/running" || die "could not list the services"
  # shellcheck disable=SC2046,SC2086 # service names, one per word
  running="$(printf '%s\n' $left_running $(sed -n 's/^service=//p' "$MARKER" 2>/dev/null) $(cat "$tmp/running") | sort -u | tr '\n' ' ')"; running="${running# }"; running="${running% }"
  echo "$running" >"$lock/running"
  echo "$project" >"$lock/project"
  restart=1; left_running=""
  say "stopping the stack"
  compose stop >&2 || die "could not stop the stack"
  for v in "$@"; do
    on_disk "$v" || continue
    users="$(docker ps -q --filter "volume=$v")" || die "could not check who uses volume $v"
    [ -z "$users" ] || die "volume $v is still in use by container(s) $users; stop them first"
  done
  snapshot "$@" >"$tmp/before" || die "could not check the containers"
}

# ── create ───────────────────────────────────────────────────────────────────
do_create() {
  case "$encrypt" in
    none) [ -z "$recipient$passfile$identity" ] || die "a key was given without --encrypt age|openssl: refusing to write an unencrypted backup" ;;
    age) command -v age >/dev/null 2>&1 || die "age is not installed"; [ -n "$recipient" ] || die "--encrypt age needs --recipient" ;;
    openssl) command -v openssl >/dev/null 2>&1 || die "openssl is not installed"; [ -n "$(head -n 1 "$passfile" 2>/dev/null | tr -d '\r')" ] || die "--encrypt openssl needs --passphrase-file, with the passphrase on its first line" ;;
    *) die "--encrypt takes age or openssl" ;;
  esac
  [ -f .env ] || die "no .env in $compose_dir; this does not look like an installed stack"
  begin
  [ ! -e .restore-incomplete ] || die "the last restore did not finish: run it again before taking a backup"
  read_project

  # every declared volume, plus volumes that carry this project's label but are in none of the compose files now in use
  cp "$tmp/declared" "$tmp/all"
  docker volume ls -q --filter "label=com.docker.compose.project=$project" >"$tmp/labelled" || die "could not list the project's volumes"
  local v key name keys="" names="" binds
  while read -r v; do
    [ -n "$v" ] || continue
    awk -F'\t' -v n="$v" '$2 == n {f=1} END {exit !f}' "$tmp/all" || printf '%s\t%s\n' "${v#"${project}"_}" "$v" >>"$tmp/all"
  done <"$tmp/labelled"
  while IFS=$'\t' read -r key name; do
    case "$NOT_DATA" in *" $key "*) continue ;; esac
    if on_disk "$name"; then keys="$keys $key"; names="$names $name"; else say "volume $name does not exist yet; nothing to back up there"; fi
  done <"$tmp/all"
  # no app data volume means the wrong project (COMPOSE_PROJECT_NAME), and an empty backup that looks fine
  case " $keys " in
    *" pipeshub_data "*|*" pipeshub_root_local "*) ;;
    *) die "project '$project' has no PipesHub data volumes. Set COMPOSE_PROJECT_NAME in .env to the stack's project name" ;;
  esac

  binds="$(awk -F'\t' '$2 !~ /\.sock$/ && $3 !~ /^\/pipeshub-updates\// && $3 != "/var/lib/pgbackrest" {print "  " $1 ": " $2 " -> " $3}' "$tmp/mounts")"
  if [ -n "$binds" ]; then
    say "these writable host directories are NOT volumes and are not backed up:"; echo "$binds" >&2
    [ "$allow_binds" = 1 ] || die "copy them yourself, then pass --allow-bind-mounts"
  fi

  if [ ! -d "$backup_dir" ]; then mkdir -p "$backup_dir" && chmod 700 "$backup_dir"; fi
  local total=0 kb sizes="" avail
  for name in $names; do
    kb="$(in_volume "$name" :ro du -sk /v | awk '{print $1}')" || die "could not measure volume $name"
    case "$kb" in ''|*[!0-9]*) die "could not measure volume $name" ;; esac
    total=$((total + kb)); sizes="$sizes $kb"
  done
  avail="$(free_kb "$backup_dir")"
  # the uncompressed size plus 5%: compression is not assumed
  [ "$avail" -gt $((total + total / 20 + 1024)) ] \
    || die "not enough free space in $backup_dir: the volumes hold ${total} KiB and ${avail} KiB are free"

  local stamp final ext n f
  stamp="$(date -u +%Y%m%dT%H%M%SZ)"
  final="$backup_dir/pipeshub-backup-$project-$host-$stamp"
  [ ! -e "$final" ] || die "$final already exists"
  rm -rf "$backup_dir/pipeshub-backup-$project-$host"-[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T*.partial   # left by a killed run here
  partial="$final.partial"; mkdir "$partial"
  ext="$(ext_of "$encrypt")"
  {
    echo "format=1"
    echo "created=$stamp"
    echo "project=$project"
    echo "host=$host"
    echo "image_tag=$(env_val IMAGE_TAG)"
    echo "app_image=$app"
    echo "app_image_id=$(image_id)"
    echo "app_image_digests=$(image_digests)"
    echo "encryption=$encrypt"
    if pg_repo_external; then echo "pg_repo=external"; fi
    while IFS=$'\t' read -r n f; do echo "image=$n $f"; done <"$tmp/images"
  } >"$partial/manifest.txt"
  local bad
  bad="$(LC_ALL=C grep -Evm1 "$LINE_RE" "$partial/manifest.txt" || true)"
  [ -z "$bad" ] || die "cannot record this in a backup, fix it in .env or the compose files first: $bad"
  # shellcheck disable=SC2086 # volume names
  stop_stack $names

  # shellcheck disable=SC2086
  set -- $sizes
  for key in $keys; do
    name="$(awk -F'\t' -v k="$key" '$1 == k {print $2; exit}' "$tmp/all")"
    say "backing up $name"
    in_volume "$name" :ro tar --numeric-owner -S -czf - -C /v . | seal >"$partial/$key.tar.gz$ext" || die "backing up $name failed"
    echo "volume=$key $name $1" >>"$partial/manifest.txt"; shift
  done

  seal <.env >"$partial/env$ext" || die "could not save .env"
  echo "file=env$ext .env" >>"$partial/manifest.txt"
  while IFS=$'\t' read -r n f; do
    [ -f "$f" ] || continue
    seal <"$f" >"$partial/secret-$n$ext" || die "could not save the secret file $f"
    echo "file=secret-$n$ext $f" >>"$partial/manifest.txt"
  done <"$tmp/secrets"
  f="$(pgbackrest_file .env)"
  if [ -f "$f" ]; then
    seal <"$f" >"$partial/pgbackrest.env$ext" || die "could not save $f"
    echo "file=pgbackrest.env$ext $f" >>"$partial/manifest.txt"
  fi
  # shellcheck disable=SC2086
  check_quiet $names
  echo "complete=1" >>"$partial/manifest.txt"
  (cd "$partial" && sha -- * >"$tmp/sums") && mv "$tmp/sums" "$partial/SHA256SUMS" || die "could not write checksums"
  check_sums "$partial" || die "the new backup failed its own check"
  mv "$partial" "$final"; partial=""

  # the stack comes back before the copy off this host, so a slow upload does not add downtime
  if [ -n "$running" ]; then
    start_stack || { restart=0; die "the backup is at $final but THE STACK DID NOT START: run scripts/pipeshub-compose.sh up -d --no-build $running"; }
  fi
  restart=0
  [ "$encrypt" != none ] || say "this backup is NOT encrypted and holds your secrets; keep it private"
  if [ -n "$offsite" ]; then
    sh -c "$offsite \"\$1\"" sh "$final" >&2 || die "the off-host copy command failed; the backup is still at $final"
  fi
  echo "$final"
}

# ── restore ──────────────────────────────────────────────────────────────────
do_restore() {
  [ -n "$src" ] || usage
  say "restore only a backup you made and kept where others cannot write: a changed backup can take over this host"
  begin
  verify_backup "$src"
  local mode ext pg_file pg_saved
  mode="$(mval encryption "$src")"; ext="$(ext_of "$mode")"
  unseal "$mode" "$src/env$ext" >"$tmp/env" || die "cannot read .env from the backup"
  local had_marker=0
  [ ! -e .restore-incomplete ] || had_marker=1
  # The database that stays (--skip-volume postgres_data), or that goes into a repository chosen for it
  # (--force-pg-archive), keeps this install's repository settings: restoring the backup's would undo that choice.
  local keep_repo=0 may_keep=0 chosen="--force-pg-archive keeps the repository selected here"
  case "$skip" in *" postgres_data "*) may_keep=1 ;; esac
  [ "$force_pg" != 1 ] || may_keep=1
  if [ ! -f .env ]; then
    [ "$force_pg" != 1 ] || die "$chosen, and there is no .env yet: create it and the pgbackrest.env it names first"
    may_keep=0
  fi
  if [ "$may_keep" = 1 ]; then cp "$tmp/env" "$tmp/env.saved"; keep_repo_lines "$tmp/env"; fi

  # a new host has no .env or pgbackrest.env: the project is read with the backup's, and they are removed again if the
  # restore is refused. The marker goes first, so that a killed run cannot be mistaken for a finished one.
  if [ ! -f .env ]; then
    [ ! -L .env ] || die ".env is a link to a file that does not exist; remove it first"
    [ "$had_marker" = 1 ] || { : >"$MARKER"; marker=1; }
    cp "$tmp/env" .env; placed_env=1
  fi
  pg_file="$(pgbackrest_file "$tmp/env")"
  pg_saved="$src/pgbackrest.env$ext"
  if [ -f "$pg_saved" ] && [ ! -f "$pg_file" ]; then
    [ "$force_pg" != 1 ] || die "$chosen, and $pg_file is missing: put it there first"
    may_write settings "$pg_file" || die "the stack reads $pg_file, which is missing and which restore does not write. Decrypt $pg_saved to that path, then run this again"
    unseal "$mode" "$pg_saved" >"$tmp/file" || die "cannot read pgbackrest.env from the backup"
    cp "$tmp/file" "$pg_file" || die "could not write $pg_file"
    placed_files="$pg_file"
  fi
  read_project
  repo_selection "$tmp/config.yml" >"$tmp/repo" || die "could not read the PostgreSQL repository settings"
  if [ "$may_keep" = 1 ]; then
    if [ "$force_pg" = 1 ] || [ -s "$tmp/repo" ]; then keep_repo=1
    else cp "$tmp/env.saved" "$tmp/env"; pg_file="$(pgbackrest_file "$tmp/env")"; fi   # nothing archives here
  fi

  # the project this install runs now, the one the backup's .env gives, and the one backed up must be the same:
  # anything else would fill one set of volumes and start another, empty one
  local want_project after
  want_project="$(mval project "$src")"
  # as the stack will be: with the settings file that restore is going to replace holding the backup's copy
  local settings="${PGBACKREST_ENV_FILE:-}"
  if [ "$keep_repo" = 0 ] && [ "$overwrite" = 1 ] && [ -f "$pg_saved" ] && may_write settings "$pg_file"; then
    unseal "$mode" "$pg_saved" >"$tmp/pg.env" || die "cannot read pgbackrest.env from the backup"
    settings="$tmp/pg.env"
  fi
  if [ -n "$settings" ]; then PGBACKREST_ENV_FILE="$settings" render_env "$tmp/env" >"$tmp/after.yml"
  else render_env "$tmp/env" >"$tmp/after.yml"; fi || die "Compose rejected the backup's .env"
  after="$(sed -n '1s/^name: //p' "$tmp/after.yml")"
  if [ "$project" != "$want_project" ] || [ "$after" != "$want_project" ]; then
    die "project names differ: this install is '$project', the backup is of '$want_project' (its .env gives '$after'). Set COMPOSE_PROJECT_NAME=$want_project for this install"
  fi

  local have_id want_id have_tag want_tag d same=0 svc ref now_ref differs=""
  have_tag="$(env_val IMAGE_TAG)"; want_tag="$(mval image_tag "$src")"
  have_id="$(image_id)"; want_id="$(mval app_image_id "$src")"
  [ -n "$have_id" ] || die "the image $app is not on this host: docker pull it first"
  [ -n "$want_id" ] && [ "$have_id" = "$want_id" ] && same=1
  for d in $(image_digests); do
    case " $(mval app_image_digests "$src") " in *" $d "*) same=1 ;; esac
  done
  if [ "$have_tag" != "$want_tag" ] || [ "$same" != 1 ]; then
    differs="the app (backup: tag '$want_tag' ${want_id:-unknown}; here: tag '$have_tag' $have_id)"
  fi
  while read -r svc ref; do
    [ "$svc" != pipeshub-ai ] && [ "$ref" != "$(mval app_image "$src")" ] || continue
    now_ref="$(awk -F'\t' -v k="$svc" '$1 == k {print $2; exit}' "$tmp/images")"
    [ -z "$now_ref" ] || [ "$now_ref" = "$ref" ] || differs="$differs; $svc ($ref, here $now_ref)"
  done < <(sed -n 's/^image=//p' "$src/manifest.txt")
  if [ -n "$differs" ]; then
    [ "$force_version" = 1 ] || die "version differs: ${differs#; }. Install the same version, or pass --force-version"
  fi

  # checked before anything stops: what archives after the restore is what was selected
  local repo_key=""
  repo_selection "$tmp/after.yml" >"$tmp/repo.after" || die "could not read the PostgreSQL repository settings"
  if [ "$keep_repo" = 1 ]; then
    cmp -s "$tmp/repo" "$tmp/repo.after" \
      || die "the restored .env and compose files would give another PostgreSQL repository than the one selected here: compare COMPOSE_FILE, COMPOSE_PROFILES and PGBACKREST_ENV_FILE with the backup's .env"
    repo_key="$(repo_volume "$tmp/repo")"
  fi

  local key name kb targets="" keys=" " full="" need=0 dockerfree
  while read -r key name kb; do
    keys="$keys$key "
    case "$skip" in *" $key "*) say "skipping $key"; continue ;; esac
    if [ "$key" = "$repo_key" ]; then say "keeping the PostgreSQL repository volume $key as it is"; continue; fi
    [ "$(vol_name "$key")" = "$name" ] || die "volume $key was $name and would now be $(vol_name "$key"): use the same compose files"
    targets="$targets $key:$name"
    need=$((need + 10#$kb))
  done < <(sed -n 's/^volume=//p' "$src/manifest.txt")
  for key in $skip; do
    case "$keys" in *" $key "*) ;; *) die "--skip-volume $key: the backup has no such volume (it has:$keys)" ;; esac
  done
  [ -n "$targets" ] || die "nothing to restore"
  # an older data directory under a repository volume that is not rolled back with it
  key="$(repo_volume "$tmp/repo")"
  if [ "$force_pg" != 1 ] && [ -n "$key" ]; then
    case "$targets " in
      *" $key:"*) ;;
      *" postgres_data:"*)
        name="$(vol_name "$key")"
        if on_disk "$name"; then
          first="$(in_volume "$name" :ro find /v -mindepth 1 -print -quit)" || die "could not check whether $name is empty"
          [ -z "$first" ] || die "postgres_data would be restored but the archive volume $key would stay as it is, newer than the data. Restore both, or --skip-volume postgres_data"
        fi ;;
    esac
  fi

  # data volumes of this project that the backup does not cover would keep data newer than the rest
  local t names="" extra="" first
  docker volume ls -q --filter "label=com.docker.compose.project=$project" >"$tmp/labelled" || die "could not list the project's volumes"
  for name in $(awk -F'\t' '{print $2}' "$tmp/declared") $(cat "$tmp/labelled"); do
    # the key the compose files give it: a volume with its own name: does not carry the project's prefix
    key="$(awk -F'\t' -v n="$name" '$2 == n {print $1; exit}' "$tmp/declared")"; key="${key:-${name#"${project}"_}}"
    case "$NOT_DATA$keys$extra " in *" $key "*) continue ;; esac
    on_disk "$name" || continue
    first="$(in_volume "$name" :ro find /v -mindepth 1 -print -quit)" || die "could not check whether $name is empty"
    [ -z "$first" ] || extra="$extra $key"
  done
  if [ -n "$extra" ] && [ "$keep_newer" != 1 ]; then
    die "the backup does not contain these volumes, which hold data:$extra. They would stay as they are, newer than the rest. Pass --keep-newer-volumes to accept that"
  fi

  find_full() { # sets full: the targets that hold data
    full=""
    for t in $targets; do
      name="${t#*:}"
      on_disk "$name" || continue
      first="$(in_volume "$name" :ro find /v -mindepth 1 -print -quit)" || die "could not check whether $name is empty"
      [ -z "$first" ] || full="$full $name"
    done
    if [ -n "$full" ] && [ "$overwrite" != 1 ]; then
      die "these volumes already hold data:$full. Back them up first, then pass --overwrite to replace them"
    fi
  }
  find_full
  if ! cmp -s .env "$tmp/env" && [ "$overwrite" != 1 ]; then
    die ".env differs from the backup's (passwords in the volumes belong to the backup's). Pass --overwrite to replace it; the old one is kept"
  fi
  # outside the backup when it was made, now, or once restored
  cat "$tmp/repo" "$tmp/repo.after" >"$tmp/repos"
  if [ "$force_pg" != 1 ] && { [ "$(mval pg_repo "$src")" = external ] || repo_external "$tmp/repos"; }; then
    case "$targets" in *" postgres_data:"*)
      die "PostgreSQL archives to a repository outside this backup; restoring an older data volume would conflict with its history. Use --skip-volume postgres_data and scripts/pg-restore.sh, or point pgbackrest.env at an empty repository and pass --force-pg-archive" ;;
    esac
  fi

  for t in $targets; do names="$names ${t#*:}"; done
  # shellcheck disable=SC2086
  stop_stack $names
  find_full   # again: the services could write until now

  # temporary copies left by an earlier attempt are of a backup, not of live data
  if [ "$had_marker" = 1 ]; then
    while read -r name; do
      case "$name" in "${project}"_restore_*) docker volume rm "$name" >/dev/null 2>&1 || true ;; esac
    done <"$MARKER"
  else
    : >"$MARKER"; marker=1
  fi
  # what a later run has to start again, once the containers are gone
  for name in $running; do echo "service=$name" >>"$MARKER"; done

  # first unpack everything; data that is being replaced is not touched until all of it unpacked
  local stamp stage pairs="" probe current=0 required
  stamp="$(date -u +%Y%m%d%H%M%S)"
  probe="${project}_restore_${stamp}_space"
  echo "$probe" >>"$MARKER"
  docker volume create "$probe" >/dev/null || die "could not create a volume"
  staged="$probe"
  for name in $full; do
    kb="$(in_volume "$name" :ro du -sk /v | awk '{print $1}')" || die "could not measure volume $name"
    case "$kb" in ''|*[!0-9]*) die "could not measure volume $name" ;; esac
    current=$((current + kb))
  done
  dockerfree="$(in_volume "$probe" :ro df -Pk /v | awk 'NR==2 {print $4}')" || die "could not check free space for Docker volumes"
  case "$dockerfree" in ''|*[!0-9]*) die "could not check free space for Docker volumes" ;; esac
  # one unpacked copy, plus what replacing adds over the data that is there now
  required=$need
  if [ -n "$full" ] && [ "$need" -gt "$current" ]; then required=$((need + need - current)); fi
  [ "$dockerfree" -gt $((required + required / 20 + 1024)) ] \
    || die "not enough free space for Docker volumes: the restore needs ${required} KiB and ${dockerfree} KiB are free"
  # From here until the restore has finished there is no container: nothing for a reboot or a command to start.
  : >"$lock/removed"
  removed=1
  remove_containers || die "could not remove the containers"
  for name in $names; do
    on_disk "$name" || continue
    kb="$(docker ps -aq --filter "volume=$name")" || die "could not check who uses volume $name"
    [ -z "$kb" ] || die "volume $name is still attached to container(s) $kb; remove them first (docker rm, without -v)"
  done
  # shellcheck disable=SC2086
  snapshot $names >"$tmp/before" || die "could not check the containers"

  for t in $targets; do
    key="${t%%:*}"; name="${t#*:}"
    case " $full " in
      *" $name "*) stage="${project}_restore_${stamp}_$key"
                   echo "$stage" >>"$MARKER"
                   docker volume create "$stage" >/dev/null || die "could not create $stage"
                   staged="$staged $stage"; pairs="$pairs $stage:$name" ;;
      *) stage="$name"
         if ! on_disk "$name"; then
           docker volume create --label "com.docker.compose.project=$project" --label "com.docker.compose.volume=$key" "$name" >/dev/null \
             || die "could not create $name"
           created="$created $name"
         else
           emptied="$emptied $name"
         fi ;;
    esac
    say "unpacking $key"
    unseal "$mode" "$src/$key.tar.gz$ext" |
      docker run --rm -i --pull never --network none --user 0 -v "$stage:/v" --entrypoint tar "$helper" \
        --numeric-owner --same-owner -xzpf - -C /v || die "unpacking $key failed"
  done
  # shellcheck disable=SC2086
  check_quiet $names

  swapping=1
  for t in $pairs; do
    say "replacing ${t#*:}"
    docker run --rm --pull never --network none --user 0 -v "${t%%:*}:/from:ro" -v "${t#*:}:/to" --entrypoint sh "$helper" \
      -c 'find /to -mindepth 1 -delete && cp -a /from/. /to/' || die "replacing ${t#*:} failed"
  done
  # shellcheck disable=SC2086
  check_quiet $names

  local f dest key_ kind how
  if ! cmp -s .env "$tmp/env"; then
    cp .env ".env.before-restore-$stamp"
    cp "$tmp/env" .env.restoring && mv .env.restoring .env || die "could not write .env"
    read_project   # the secret files are where the restored .env puts them
  fi
  # Secret files and pgBackRest settings go only where may_write allows; anything else is left for the operator.
  while read -r f _; do
    key_="${f%"$ext"}"
    case "$key_" in
      env) continue ;;
      pgbackrest.env) kind=settings; dest="$pg_file"
        if [ "$keep_repo" = 1 ] && [ -f "$dest" ]; then say "kept $dest: it selects the PostgreSQL repository in use"; continue; fi ;;
      secret-*) kind=secret; dest="$(awk -F'\t' -v k="${key_#secret-}" '$1 == k {print $2; exit}' "$tmp/secrets")" ;;
      *) kind=none; dest="" ;;
    esac
    unseal "$mode" "$src/$f" >"$tmp/file" || die "cannot read $f"
    [ -n "$dest" ] && [ -f "$dest" ] && cmp -s "$tmp/file" "$dest" && continue
    if ! may_write "$kind" "$dest"; then
      case "$mode" in
        openssl) how="openssl enc -d -aes-256-cbc -pbkdf2 -iter 600000 -pass file:$(printf '%q' "$passfile") -in $(printf '%q' "$src/$f") -out" ;;
        age) how="age -d -i $(printf '%q' "$identity") $(printf '%q' "$src/$f") >" ;;
        *) how="cp $(printf '%q' "$src/$f")" ;;
      esac
      [ -z "$dest" ] || dest="$(printf '%q' "$dest")"
      left_out="$left_out  $how ${dest:-PATH}"$'\n'
      continue
    fi
    if [ -f "$dest" ]; then
      [ "$overwrite" = 1 ] || { say "kept the existing $dest (it differs from the backup's)"; continue; }
      cp -p "$dest" "$dest.before-restore-$stamp"
    else
      say "created $dest, readable by you only: ./install.sh --no-pull sets the owner the services need"
    fi
    mkdir -p "$(dirname "$dest")" && cp "$tmp/file" "$dest" || die "could not write $dest"
  done < <(sed -n 's/^file=//p' "$src/manifest.txt")

  swapping=0; marker=0; placed_env=0; placed_files=""; created=""; emptied=""
  for t in $staged; do docker volume rm "$t" >/dev/null 2>&1 || say "could not remove $t"; done
  staged=""
  # the restore has finished: only now may anything start
  rm -f "$MARKER"
  if [ -z "$running" ]; then
    say "restored. Start the stack with ./install.sh --no-pull"
  else
    start_stack || die "restored, but the stack did not start: run ./install.sh --no-pull"
  fi
  restart=0   # not before: an interrupted start is tried again on exit
}

# ── list, prune ──────────────────────────────────────────────────────────────
do_list() {
  local d
  while read -r d; do
    [ -n "$d" ] || continue
    newer_format "$d"
    [ -z "$newer" ] || { printf '%s  %s\n' "$d" "$newer"; continue; }
    valid_manifest "$d" 2>/dev/null || { printf '%s  unreadable or altered manifest\n' "$d"; continue; }
    printf '%s  tag=%s  encryption=%s  volumes=%s  %s\n' "$d" "$(mval image_tag "$d" 2>/dev/null)" "$(mval encryption "$d" 2>/dev/null)" \
      "$(grep -c '^volume=' "$d/manifest.txt" 2>/dev/null || echo 0)" "$(du -sk "$d" | awk '{print $1 " KiB"}')"
  done < <(backups_in)
}
do_prune() {
  [[ "$keep" =~ ^[1-9][0-9]{0,5}$ ]] || die "prune needs --keep N, a number from 1 to 999999"
  local d project_ good list total=0
  list="$(backups_in)"
  [ -n "$list" ] || die "no backup in $backup_dir; nothing removed"
  # newest first by the time each one records
  list="$(while read -r d; do printf '%s\t%s\n' "$(mval created "$d" 2>/dev/null)" "$d"; done <<<"$list" | sort -r | cut -f2-)"
  # per project; only backups that pass their checks count, the newest of them is never removed
  : >"$tmp/counts"
  while read -r d; do
    newer_format "$d"   # neither counted nor removed: this script cannot tell whether it is good
    if [ -n "$newer" ]; then say "left in place, $newer: $d"; continue; fi
    if ! check_sums "$d"; then say "left in place, fails its check: $d"; continue; fi
    project_="$(mval project "$d")/$(mval host "$d")"
    echo "$project_" >>"$tmp/counts"
    # fixed strings: a dot in a host name must not match another host's dash
    good="$(grep -Fcx -- "$project_" "$tmp/counts")"
    total=$((total + 1))
    if [ "$good" -gt 1 ] && [ "$good" -gt "$keep" ]; then rm -rf "$d"; say "removed $d"; fi
  done <<<"$list"
  [ "$total" -gt 0 ] || die "no backup in $backup_dir passes its check; nothing removed"
}

case "$cmd" in
  create) [ -z "$src" ] || usage; do_create ;;
  verify) [ -n "$src" ] || usage; verify_backup "$src"; echo "OK: $src" ;;
  restore) do_restore ;;
  list) do_list ;;
  prune) lock_run; do_prune ;;   # not while a restore may be reading a backup
  *) usage ;;
esac

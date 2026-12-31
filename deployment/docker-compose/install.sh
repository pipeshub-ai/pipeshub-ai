#!/usr/bin/env bash
# Requires: bash 3.2+, Docker Engine with Compose v2.29.1+
# ==============================================================================
# PipesHub AI — Interactive Installer  v1.0.0
# ==============================================================================
# Supports macOS, Linux (x86_64 / arm64) and Windows via WSL or Git Bash.
# Only depends on: bash, docker (compose v2), grep, tr, head, df, printf, read.
#
# Usage:
#   ./install.sh                 # interactive
#   ./install.sh --yes           # accept all defaults, non-interactive (CI)
#   ./install.sh --version 2.0.0 # pin a specific image tag
#   ./install.sh --build         # build image locally instead of pulling from Docker Hub
#   ./install.sh --no-pull       # start from the cached image (air-gapped / keep current)
#   ./install.sh --offline-bundle pipeshub-offline-1.2.3-amd64.manifest
#                                # air-gapped: verify the release's signed bundle offline, then load it
#   ./install.sh --print-env-only  # write .env and print compose command, don't launch
#   ./install.sh --reconfigure   # overwrite an existing .env (re-run wizard)
#   ./install.sh --upgrade       # pull/rebuild images and recreate containers
#   ./install.sh --rotate-signing-secrets  # replace JWT/cookie signing secrets (logs everyone out)
#   ./install.sh --enable-engines   # turn coding engines (Codex, OpenCode) on, at install or later
#   ./install.sh --disable-engines  # turn them off again (gVisor and engine images stay)
#   ./install.sh --add-claude-code [PATH]  # build Claude Code's image from your own claude binary
#   ./install.sh --doctor           # check whether coding engines are ready, one line per check with its fix
#   ./install.sh --stop          # stop the running stack (data preserved)
#   ./install.sh --uninstall     # stop the stack and remove all data volumes
#   ./install.sh --help
#
# Environment overrides for CI / scripted installs (all optional):
#   PIPESHUB_DEPLOY_TYPE     full | slim | eval
#   PIPESHUB_GRAPH_DB        neo4j | arango (arango is planned to be removed in 3.0)
#   PIPESHUB_BROKER          kafka | redis
#   PIPESHUB_KV_STORE        etcd | redis
#   PIPESHUB_VERSION         image tag (e.g. latest, slim, 2.0.0); for local builds the tag
#                            applied to the locally built image (default: local)
#   PIPESHUB_IMAGE_SOURCE    prebuilt | local (default: prebuilt)
#   PIPESHUB_PORT            host port to expose on (default 3000; 3200 for a separate instance)
#   PIPESHUB_PROJECT         Compose project name (default pipeshub-ai; use to run a second copy)
#   PIPESHUB_PUBLIC_URL      public HTTPS URL for external access (optional)
#   PIPESHUB_BIND_ADDRESS    host address the app port is published on (hardened default 127.0.0.1;
#                            0.0.0.0 when a public URL is set or under the compatibility profile)
#   PIPESHUB_GVISOR          auto (default: offer gVisor on a Linux Docker Engine; --yes skips it) | install | skip
#   PIPESHUB_HARDENED        true | false: the security profile (default: true on a fresh install; an upgrade keeps
#                            the release's behaviour it comes from)
#   PIPESHUB_ENGINES         on | off: the wizard's default for coding engines (saved in .env; --enable-engines and
#                            --disable-engines write it)
# ==============================================================================
set -euo pipefail

# bash 3.2 (macOS) can end a script with status 0 on an unset variable or a broken line once an EXIT trap is set, so 0
# counts only when the run got to a place that says it finished. Cleanup goes in _AT_EXIT, which may read $st.
_FINISHED=false
_AT_EXIT=""
exit() { local st="${1-$?}"; [[ "$st" != 0 ]] || _FINISHED=true; builtin exit "$st"; }
on_exit() {
  local st=$?
  trap - EXIT
  if (( st == 0 )) && ! $_FINISHED; then
    printf '✗ This stopped before it finished, so what it was asked to do is not done. See the message above.\n' >&2
    st=1
  fi
  [[ -z "$_AT_EXIT" ]] || eval "$_AT_EXIT"
  builtin exit "$st"
}
trap on_exit EXIT

# ── Reading .env ──────────────────────────────────────────────────────────────
# Installers up to now sourced .env and exported it, and an exported value beats .env's in Compose: that reading is what
# the containers were given and what a database was created with. So a line is taken only when sourcing it and Compose
# read it alike; anything else stops the run before it can change a value. The file is never run as shell code.
_ENV_PLAIN_BAD=$'[\\\\\'"`;&|<>()]'
_ENV_TILDE='(^|:)~'
_ENV_UNQUOTED='^([^[:blank:]]*)( +#.*|[[:blank:]]*)$'
# Control characters and, byte for byte, the blanks outside ASCII: bash keeps them at the ends of a value and Compose
# drops some, and which of them count as space depends on the locale, so the file is read in the C locale.
_ENV_CONTROL=$'[\001-\010\013\014\016-\037\177]'
_ENV_WIDE_BLANKS=($'\302\205' $'\302\240' $'\341\232\200' $'\342\200\200' $'\342\200\201' $'\342\200\202' $'\342\200\203'
  $'\342\200\204' $'\342\200\205' $'\342\200\206' $'\342\200\207' $'\342\200\210' $'\342\200\211' $'\342\200\212'
  $'\342\200\250' $'\342\200\251' $'\342\200\257' $'\342\201\237' $'\343\200\200')
# Names a shell sets or changes by itself: a reference to one never has one reading.
_ENV_SHELL_NAMES=" _ RANDOM SRANDOM SECONDS LINENO HISTCMD EPOCHSECONDS EPOCHREALTIME SHLVL PWD OLDPWD UID EUID PPID FUNCNAME GROUPS DIRSTACK PIPESTATUS "
_ENV_REF='^([A-Za-z_][A-Za-z0-9_]*)(.*)$'
_ENV_REF_BRACED='^\{([A-Za-z_][A-Za-z0-9_]*)\}(.*)$'
_ENV_REF_DEFAULT='^\{([A-Za-z_][A-Za-z0-9_]*)(:?)-([A-Za-z0-9_.:/@%+=,-]*)\}(.*)$'

# Settings no release has written, which the installer reads as Compose does, checks and saves itself: a line the two
# readings differ on is left to that code.
_ENV_OWN_KEYS=" MONGO_APP_PASSWORD MONGO_APP_USERNAME ARANGO_APP_PASSWORD ARANGO_APP_USERNAME ARANGO_FENCER_PASSWORD NEO4J_MIGRATOR_PASSWORD PIPESHUB_LOCAL_LLM_URL LOCAL_LLM_API_KEY LOCAL_LLM_API_KEY_FILE LOCAL_LLM_MODELS_DIR "

# The one rule against a file reaching what reads it: a line with one of these names is never assigned in this shell.
# These are every variable the loading code uses, and those of bash's own that change how it reads or what it runs.
# Compose reads the file itself, and a later line can still use the value (_ENV_KEPT). installer_day2_test.sh takes the
# names from the code and fails when one is missing.
_ENV_LOADER_NAMES=" _ea_filter _ea_project _ed_c _ed_out _ed_s _ee_colon _ee_default _ee_has _ee_kv _ee_name _ee_out _ee_s _ee_value \
_ENV_CONTROL _ENV_FILE_VALUES _ENV_KEPT _ENV_LOADER_NAMES _ENV_NUMBERS _ENV_OWN_KEYS _ENV_PLAIN_BAD _ENV_REF \
_ENV_REF_BRACED _ENV_REF_DEFAULT _ENV_SEEN _ENV_SHELL_NAMES _ENV_SWITCHES _ENV_TILDE _ENV_UNQUOTED _env_value \
_ENV_WIDE_BLANKS _le_at _le_blank _le_body _le_export _le_file _le_head _le_key _le_line _le_mode _le_more _le_n \
_le_quote _le_rest _le_tail _le_why _name BASH_ENV BASH_REMATCH ENV IFS LC_ALL POSIXLY_CORRECT "
# Settings used as numbers, and bash's integers, which run what an assigned expression holds: a[$(command)] is one. A
# line that is not a whole number is not assigned either.
_ENV_NUMBERS=" ENGINES_DOCTOR_WAIT_SECS HEALTH_WAIT_SECS QDRANT_STEP_READY_SECS SANDBOX_BROKER_WAIT_SECS HISTCMD \
MAILCHECK OPTIND RANDOM SECONDS SRANDOM "
_ENV_KEPT=()

# Sets $_env_value with $name, ${name} and ${name:-default} filled in. A name is taken only if an earlier line set it
# (_ENV_SEEN), or it is HOME or USER: anything else may be the shell's own, or differ from one run to the next. Fails
# for that, and for any other use of $.
_env_expand() { # args: text
  local _ee_s="$1" _ee_out="" _ee_name _ee_value _ee_colon _ee_default _ee_has _ee_kv
  while [[ "$_ee_s" == *\$* ]]; do
    _ee_out+="${_ee_s%%\$*}"; _ee_s="${_ee_s#*\$}"; _ee_has=false; _ee_colon=""; _ee_default=""
    if [[ "$_ee_s" =~ $_ENV_REF_BRACED || "$_ee_s" =~ $_ENV_REF ]]; then
      _ee_name="${BASH_REMATCH[1]}"; _ee_s="${BASH_REMATCH[2]}"
    elif [[ "$_ee_s" =~ $_ENV_REF_DEFAULT ]]; then
      _ee_name="${BASH_REMATCH[1]}"; _ee_colon="${BASH_REMATCH[2]}"; _ee_default="${BASH_REMATCH[3]}"; _ee_s="${BASH_REMATCH[4]}"; _ee_has=true
    else
      return 1
    fi
    [[ "$_ENV_SHELL_NAMES" != *" $_ee_name "* && "$_ee_name" != BASH* ]] || return 1
    [[ "$_ENV_SEEN" == *" $_ee_name "* || "$_ee_name" == HOME || "$_ee_name" == USER ]] || return 1
    # printenv, not ${!name}: this shell's own variables are not Compose's to see.
    # A name this shell is never given has its value in _ENV_KEPT.
    _ee_value=""; _ee_kv=""
    for _ee_kv in ${_ENV_KEPT[@]+"${_ENV_KEPT[@]}"}; do
      [[ "${_ee_kv%%=*}" != "$_ee_name" ]] || _ee_value="=${_ee_kv#*=}"
    done
    if [[ -n "$_ee_value" ]] && _ee_value="${_ee_value#=}" || _ee_value="$(printenv "$_ee_name")"; then
      [[ -n "$_ee_value" || -z "$_ee_colon" ]] || _ee_value="$_ee_default"
    else
      $_ee_has || return 1
      _ee_value="$_ee_default"
    fi
    _ee_out+="$_ee_value"
  done
  _env_value="$_ee_out$_ee_s"
}

# The inside of a double-quoted value: \$, \" and \\ stand for the second character to bash and to Compose.
_env_double() { # args: text
  local _ed_s="$1" _ed_out="" _ed_c
  [[ "$_ed_s" != *\`* ]] || return 1
  while [[ "$_ed_s" == *\\* ]]; do
    _env_expand "${_ed_s%%\\*}" || return 1
    _ed_s="${_ed_s#*\\}"; _ed_c="${_ed_s:0:1}"
    case "$_ed_c" in \\|\"|\$) ;; *) return 1 ;; esac
    _ed_out+="$_env_value$_ed_c"; _ed_s="${_ed_s:1}"
  done
  _env_expand "$_ed_s" || return 1
  _env_value="$_ed_out$_env_value"
}

# The line has stopped the run: what may be in the containers now, the command that shows it, and how to write it.
_env_advice() { # args: file key
  local _ea_project _ea_filter="label=com.docker.compose.project"
  [[ -n "$2" ]] || return 0
  _ea_project="$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' "$1" | tail -1 | tr -cd 'A-Za-z0-9_-')"
  [[ -z "$_ea_project" ]] || _ea_filter+="=$_ea_project"
  printf '  The value your containers use now can differ from the line as typed. This shows it (if it shows nothing, inspect the service that uses %s):\n' "$2"
  printf "    docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' \$(docker ps -aq --filter %s) | grep '^%s='\n" "$_ea_filter" "$2"
  printf '  Write what it shows as %s='\''value'\''. If it has a '\'' in it, write %s="value" with \\$ for $, \\" for " and \\\\ for \\. A value with both a '\'' and a backtick cannot be written so that both read it alike: change it in the service first.\n' "$2" "$2"
}

# What the installer runs as a command, evals, decides by or puts in arithmetic. A file it loads may name one (a later line can use the value,
# and Compose reads the file), but never sets it. installer_day2_test.sh checks this list against the script.
_ENV_SWITCHES="BANNER_IN_CLONE CHECK_EVERY CONTAINER_HEALTHY CRASH_LOOP_THRESHOLD DESIRED_PORT DETECTED_ARANGO DETECTED_ETCD \
DETECTED_KAFKA DETECTED_MONGO DETECTED_NEO4J DETECTED_POSTGRES DO_CUSTOMIZE ELAPSED ENGINES_CHECK_BROKER_AFTER_LAUNCH \
ENGINES_ENV_CHANGED ENGINES_ONLY ENGINES_REQUESTED ENV_EXISTS ETCD_CAN_GO ETCD_COPY_PENDING \
FLAG_ADD_CLAUDE_CODE FLAG_ALLOW_HTTP FLAG_BUILD FLAG_DELETE_POSTGRES FLAG_DISABLE_ENGINES FLAG_DOCTOR \
FLAG_ENABLE_ENGINES FLAG_INSTALL_GVISOR FLAG_JSON FLAG_LOGS FLAG_NO_PULL FLAG_PRINT_ENV_ONLY FLAG_RECONFIGURE \
FLAG_REMOVE_CA_CERTS FLAG_ROTATE_SIGNING_SECRETS FLAG_SKIP_GVISOR FLAG_STATUS FLAG_STOP FLAG_SUPPORT_BUNDLE \
FLAG_UNINSTALL FLAG_UPGRADE FLAG_YES FREE_KB GVISOR_FOR_ENGINES GVISOR_RUNSC_REGISTERED HEARTBEAT_EVERY HOST_REACHABLE \
INSTALL_SEPARATE IS_LINUX IS_MACOS IS_WINDOWS IS_WSL MAX_PORT MONGO_HEAL_GRACE_SECS MONGO_PROBE_WAIT_SECS \
MONGO_RSEQ_HEAL_TRIED MONGO_RSEQ_PROBE_SECS QDRANT_PROBE_REQUEST_SECS QDRANT_STEP_DEADLINE READY \
REDIS_AOF_HEAL_TRIED REPLACE_OVERRIDES SKIP_WIZARD START_TS STORE_START_SECONDS TOTAL_CORES TOTAL_RAM_MB _APP_MEMORY_CAP_MB \
_APP_MEMORY_FLOOR_MB _APP_SWAP_HEADROOM_MB _AT_EXIT _ENGINES_ON _ENV_SWITCHES _FINISHED _KEEP_PINS \
_KEEP_VERSION _PG_PULLED _RAM_MIN_MB _SIBLING_MEMORY_RESERVE_MB _STOP_ONLY _USE_BUILD _app_mem_mb _app_memswap_mb \
_bind_kept _ca_early_exit _cached _compose_rc _day2 _derived_app_mem_mb _docker_mem_mb _ee_has _engines_app_ok \
_engines_app_running _engines_broker_registry_differs _engines_broker_release_differs _engines_broker_started \
_engines_migrated _engines_plane_changed _engines_plane_down _engines_proxy_has_token _ep _ep_max _ep_port \
_has_arango _has_neo4j _heal_wait _healed_deadline _is_tty _keep_pg _le_export _llm_mem_mb _mem_bytes \
_mongo_restarts _neo4j_heap_init _neo4j_heap_max _pg_default_ok _repo_max_unused _spin _stores_new _val _vm_mb at available_mb bad base base_count began bytes \
count cp cpus derived distinct do_backup docker_ok elapsed every floor_mb found free from from_minor guessed have hex \
hops how i key label left length limit_mb line llm llm_mb lo mark marked_here mb mongo_tuned n need next ok poll rc \
reply rerank restarts rocksdb since skip st started status target target_minor text timeout took total wait waited x y MONGO_CONVERT_WAIT_SECS deadline"

# Exports the file's values. A line that cannot be taken stops the run, naming the line and the key and never the value;
# "lenient" (for stopping and removing, which only need Compose to read the project) leaves such a line to Compose, and
# "append" reads a file whose lines follow the last one's.
# The values the files gave to the installer's switches, for a later line of an appended file to use.
_ENV_FILE_VALUES=()

load_env_file() { # args: file [lenient|append]
  local LC_ALL=C _name
  [[ "${2:-}" == append ]] || { _ENV_SEEN=" "; _ENV_KEPT=(); }
  # The installer's switches are what they were before the file; what the file says of them is for its references and
  # for Compose. Kept in the positional parameters, which no line of the file can reach.
  set -- "$1" "${2:-}"
  for _name in $_ENV_SWITCHES; do
    if [[ -n "${!_name+x}" ]]; then set -- "$@" "$_name=${!_name}"; else set -- "$@" "$_name"; fi
  done
  [[ "$2" != append ]] || for _name in ${_ENV_FILE_VALUES[@]+"${_ENV_FILE_VALUES[@]}"}; do export "${_name?}"; done
  if _env_read "$1" "$2"; then set -- read "$@"; else set -- refused "$@"; fi
  _ENV_FILE_VALUES=()
  for _name in $_ENV_SWITCHES; do
    [[ "$_ENV_SEEN" != *" $_name "* ]] || _ENV_FILE_VALUES+=("$_name=${!_name-}")
  done
  for _name in "${@:4}"; do
    case "$_name" in *=*) printf -v "${_name%%=*}" '%s' "${_name#*=}" ;; *) unset "$_name" ;; esac
  done
  # Compose prefers an exported value to --env-file's, and the installer's own is not what the file says.
  for _name in $_ENV_SWITCHES; do
    [[ "$_ENV_SEEN" != *" $_name "* ]] || export -n "${_name?}"
  done
  [[ "$1" == read ]] || die_env
}

_env_read() { # args: file [lenient|append]
  local _le_file="$1" _le_mode="${2:-}" _le_line _le_more _le_key _le_rest _le_quote _le_why _le_n=0 _le_at
  local _le_body _le_head _le_tail _le_export _le_blank
  while IFS= read -r _le_line <&9 || [[ -n "$_le_line" ]]; do
    _le_n=$((_le_n + 1)); _le_at=$_le_n; _le_key=""; _le_why=""; _le_export=false; _env_value=""
    if [[ "$_le_line" == *$'\r'* ]]; then
      _le_why="has a Windows line ending; save the file with Unix (LF) line endings"
    else
      _le_line="${_le_line#"${_le_line%%[![:blank:]]*}"}"
      [[ -n "$_le_line" && "$_le_line" != \#* ]] || continue
      [[ "$_le_line" != export[[:blank:]]* ]] \
        || { _le_export=true; _le_line="${_le_line#export}"; _le_line="${_le_line#"${_le_line%%[![:blank:]]*}"}"; }
      if [[ ! "$_le_line" =~ ^([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
        _le_why="is not KEY=value (no space around =) or a comment"
      else
        _le_key="${BASH_REMATCH[1]}"; _le_rest="${BASH_REMATCH[2]}"
        case "$_le_rest" in
          \'*|\"*)
            _le_quote="${_le_rest:0:1}"; _le_rest="${_le_rest:1}"; _le_body=""
            while :; do
              if [[ "$_le_rest" != *"$_le_quote"* ]]; then
                IFS= read -r _le_more <&9 || [[ -n "$_le_more" ]] || { _le_why="opens a quote that is never closed"; break; }
                _le_n=$((_le_n + 1)); _le_rest+=$'\n'"$_le_more"
                continue
              fi
              _le_head="${_le_rest%%"$_le_quote"*}"; _le_rest="${_le_rest#*"$_le_quote"}"
              _le_tail="${_le_head##*[!\\]}"
              # In double quotes a quote after an odd run of backslashes is part of the value.
              [[ "$_le_quote" == \" ]] && (( ${#_le_tail} % 2 != 0 )) || { _le_body+="$_le_head"; break; }
              _le_body+="$_le_head$_le_quote"
            done
            if [[ -z "$_le_why" ]]; then
              _env_value="$_le_body"
              if [[ "$_le_rest" == *[![:blank:]]* && ! "$_le_rest" =~ ^[[:blank:]]+# ]]; then
                _le_why="has text after its closing quote"
              elif [[ "$_env_value" == *$'\r'* ]]; then
                _le_why="has a Windows line ending; save the file with Unix (LF) line endings"
              elif [[ "$_env_value" == *$_ENV_CONTROL* ]]; then
                _le_why="has a control character"
              elif [[ "$_le_quote" == \' ]]; then
                (( ${#_le_tail} % 2 == 0 )) || _le_why="ends in a backslash"
              elif ! _env_double "$_env_value"; then
                _le_why="has a backtick, a backslash that is not \\\$, \\\" or \\\\, or a \$ that is not a reference to a variable set above it"
              fi
            fi ;;
          *)
            # Compose starts a comment at " #" after a value only: "KEY= # text" is that text to it.
            if [[ "$_le_rest" =~ ^[[:blank:]]+$ ]]; then
              _env_value=""
            elif [[ "$_le_rest" == [[:blank:]]* ]]; then
              _le_why="has a space after ="
            elif [[ ! "$_le_rest" =~ $_ENV_UNQUOTED ]]; then
              _le_why="has a space in a value that is not in quotes"
            else
              _le_rest="${BASH_REMATCH[1]}"
              for _le_blank in "${_ENV_WIDE_BLANKS[@]}"; do
                [[ "$_le_rest" != "$_le_blank"* && "$_le_rest" != *"$_le_blank" ]] \
                  || _le_why="starts or ends with a space that is not a plain one"
              done
              if [[ -n "$_le_why" ]]; then
                :
              elif [[ "$_le_rest" == *$_ENV_CONTROL* ]]; then
                _le_why="has a control character"
              elif [[ "$_le_rest" =~ $_ENV_PLAIN_BAD || "$_le_rest" =~ $_ENV_TILDE ]]; then
                _le_why="has a quote, backslash, backtick, leading ~ or one of ; & | < > ( ) in a value that is not in quotes"
              elif $_le_export && [[ "$_le_rest" == *\{*,* || "$_le_rest" == *\{*..* || "$_le_rest" == *[\*\?[]* ]]; then
                # bash expands these in the arguments of export, as it does not in a plain assignment.
                _le_why="has braces or a wildcard on an export line"
              elif ! _env_expand "$_le_rest"; then
                _le_why="has a \$ that is not a reference to a variable set above it"
              fi
            fi ;;
        esac
      fi
    fi
    [[ -z "$_le_why" || -z "$_le_key" || "$_ENV_OWN_KEYS" != *" $_le_key "* ]] || continue
    if [[ -n "$_le_why" ]]; then
      { printf '✗ %s line %s: %s%s. The installer of an earlier release and Docker Compose would not read it alike.\n' \
          "$_le_file" "$_le_at" "${_le_key:+$_le_key }" "$_le_why"
        _env_advice "$_le_file" "$_le_key"; } >&2
      [[ "$_le_mode" == lenient ]] || return 1
      continue
    fi
    # bash does not let these be set.
    case "$_le_key" in UID|EUID|PPID|SHELLOPTS|BASHOPTS|BASH_VERSINFO) continue ;; esac
    _ENV_SEEN+="$_le_key "
    # A name that starts with "_" is one of this script's own, whichever it is: never set from a file.
    if [[ "$_le_key" == _* || "$_ENV_LOADER_NAMES" == *" $_le_key "* ]]; then _ENV_KEPT+=("$_le_key=$_env_value"); continue; fi
    if [[ "$_ENV_NUMBERS" == *" $_le_key "* ]]; then
      _ENV_KEPT+=("$_le_key=$_env_value")
      if [[ -n "$_env_value" && ! "$_env_value" =~ ^(0|[1-9][0-9]{0,8})$ ]]; then
        printf '! %s line %s: %s is not a whole number, so the installer uses its default.\n' "$_le_file" "$_le_at" "$_le_key" >&2
        continue
      fi
    fi
    export "$_le_key=$_env_value"
  done 9<"$_le_file"
}
die_env() { printf 'Nothing was changed.\n' >&2; exit 1; }

# The one-line installer and rollback.sh ask this before they replace or start anything.
if [[ -n "${PIPESHUB_CHECK_ENV:-}" ]]; then
  load_env_file "$PIPESHUB_CHECK_ENV"
  exit 0
fi

INSTALLER_VERSION="1.0.0"
# Set by etcd_copy_state. Assigned here so a value from the caller's environment never counts.
ETCD_COPY_PENDING=false
ETCD_CAN_GO=false
ENGINES_ONLY=false
_bind_kept=false
# The operator's security-profile request (ADR-OPS-07), read before an .env is sourced over it.
PIPESHUB_HARDENED_REQUESTED="${PIPESHUB_HARDENED-}"
# The same for the stores asked for: a PIPESHUB_STORES line in .env is not the caller's request, and no line sets a name with a leading _.
_STORES_ASKED="${PIPESHUB_STORES:-}"

# ── Transparent sudo re-exec (Linux: Docker socket not accessible to current user) ──
# If the Docker socket file exists but docker info fails, the user is almost
# certainly not in the 'docker' group. Re-exec with sudo so the rest of the
# installer works without a cryptic permission error.
# This runs before arg parsing so "$@" is still the full original argument list.
if [[ $EUID -ne 0 ]] && \
   command -v docker >/dev/null 2>&1 && \
   [[ -S /var/run/docker.sock ]] && \
   ! docker info >/dev/null 2>&1; then
  if command -v sudo >/dev/null 2>&1; then
    # sudo resets the environment, so every setting read below that is set here is named to keep. --preserve-env=list, not
    # `sudo env NAME=value`: it keeps the values off sudo's logged command line and also works where sudo allows only this script.
    _keep=""
    for _v in PIPESHUB_DEPLOY_TYPE PIPESHUB_STORES PIPESHUB_GRAPH_DB PIPESHUB_BROKER PIPESHUB_KV_STORE PIPESHUB_VERSION PIPESHUB_IMAGE_SOURCE \
              PIPESHUB_NO_PULL PIPESHUB_PORT PIPESHUB_PROJECT PIPESHUB_PUBLIC_URL PIPESHUB_IMAGE PIPESHUB_COMPOSE_OVERRIDES \
              PIPESHUB_ENV_EXTRA PIPESHUB_INSTALL_REF PIPESHUB_BLOCK_PRIVATE_ADDRESSES PIPESHUB_DATA_DIR PIPESHUB_WEB_FETCH_VIA_PROXY HEALTH_WAIT_SECS APP_MEMORY_LIMIT \
              APP_MEMSWAP_LIMIT APP_VERSION GIT_COMMIT IMAGE_TAG DEPLOY_TYPE DATA_STORE KV_STORE_TYPE MESSAGE_BROKER \
              COMPOSE_PROFILES QDRANT_MEMORY_LIMIT QDRANT_MEMORY_RESERVATION QDRANT_STEP_READY_SECS PIPESHUB_QDRANT_STORAGE_VERSION \
              PG_MEMORY_LIMIT PG_SHARED_BUFFERS PG_EFFECTIVE_CACHE_SIZE PG_SHM \
              NEO4J_HEAP_INITIAL NEO4J_HEAP_MAX NEO4J_PAGECACHE NEO4J_MEMORY_LIMIT NEO4J_MEMORY_RESERVATION \
              MONGO_GLIBC_TUNABLES MONGO_IMAGE_TAG MONGO_CACHE_GB MONGO_MEMORY_LIMIT MONGO_MEMORY_RESERVATION SANDBOX_DOCKER_IMAGE \
              PIPESHUB_AGENT_HARNESS PIPESHUB_HARDENED PIPESHUB_BIND_ADDRESS PIPESHUB_SANDBOX_IMAGE PIPESHUB_MIGRATE_IMAGE OTEL_COLLECTOR_ENABLED \
              PIPESHUB_IMAGE_CAPABILITIES PIPESHUB_OFFLINE_BUNDLE PIPESHUB_IMAGE_VERIFY PIPESHUB_IMAGE_VERIFY_NO_TLOG \
              PIPESHUB_IMAGE_PUBKEY PIPESHUB_SIGNER_REPOSITORY PIPESHUB_SIGNER_WORKFLOW PIPESHUB_GVISOR \
              PIPESHUB_GVISOR_RELEASE PIPESHUB_GVISOR_BASE_URL PIPESHUB_GVISOR_BIN_DIR PIPESHUB_GVISOR_SHA512 \
              SANDBOX_MODE SANDBOX_BROKER_WAIT_SECS DOCKER_HOST DOCKER_DEFAULT_PLATFORM MONGO_URI \
              PIPESHUB_ENGINES HARNESS_ENGINE_RUNS PIPESHUB_APP_PINNED AGENT_HARNESS_WORKER_ENABLED \
              HARNESS_ENGINE_IMAGE_REGISTRY PIPESHUB_ENGINES_WITHOUT_GVISOR ENGINES_DOCTOR_WAIT_SECS PG_MONITOR_PASSWORD \
              PIPESHUB_PG_METRICS PG_BACKUP_EXPORTER_PORT PIPESHUB_AI_MODE HF_TOKEN LOCAL_LLM_SLOTS LOCAL_LLM_CTX \
              LOCAL_LLM_THREADS LOCAL_LLM_GID LOCAL_LLM_API_KEY_FILE LOCAL_LLM_MODEL_FILE LOCAL_LLM_MODELS_DIR \
              LOCAL_LLM_MEMORY_LIMIT EMBEDDING_SERVER_RUNTIME EMBEDDING_SERVER_MAX_SEQ_LENGTH EMBEDDING_SERVER_RERANK_THREADS \
              EMBEDDING_SERVER_THREADS UPDATE_CHECK PIPESHUB_UPDATE_HELPER PIPESHUB_UPDATER_RUN PIPESHUB_REQUIRE_HEALTHY \
              PIPESHUB_ALLOW_UNHEALTHY PIPESHUB_ALLOW_HTTP PIPESHUB_KEEP_FILES PIPESHUB_STARTED_MARK PIPESHUB_CHECK_ENV PIPESHUB_SETUP_TOKEN \
              HARNESS_REPO_MAX_MB; do
      [[ -n "${!_v+x}" ]] && _keep="${_keep:+$_keep,}$_v"
    done
    # With nothing set the call stays plain sudo, which needs no permission to keep variables.
    # The commands that only read never stop at a password prompt (a monitor would hang, and a broken host is when the
    # support bundle is needed): sudo is used when it needs none, else they go on and report what they can.
    _sudo=(sudo)
    for _v in "$@"; do
      case "$_v" in --status|--logs|--support-bundle) _sudo=(sudo -n) ;; esac
    done
    if [[ ${#_sudo[@]} -eq 1 ]] || sudo -n "${BASH_SOURCE[0]}" --help >/dev/null 2>&1; then
      if [[ -n "$_keep" ]]; then exec "${_sudo[@]}" --preserve-env="$_keep" "${BASH_SOURCE[0]}" "$@"; fi
      exec "${_sudo[@]}" "${BASH_SOURCE[0]}" "$@"
    fi
  fi
  # sudo not available — fall through; the pre-flight check will give a clear error
fi

# ── colour helpers (degrade gracefully when not in a colour terminal) ─────────
if [ -t 1 ] && command -v tput >/dev/null 2>&1 && [ "$(tput colors 2>/dev/null || echo 0)" -ge 8 ]; then
  BOLD=$(tput bold)
  DIM=$(tput dim 2>/dev/null || echo "")
  RED=$(tput setaf 1)
  GREEN=$(tput setaf 2)
  YELLOW=$(tput setaf 3)
  CYAN=$(tput setaf 6)
  RESET=$(tput sgr0)
else
  BOLD="" DIM="" RED="" GREEN="" YELLOW="" CYAN="" RESET=""
fi

info()    { printf "${CYAN}  >${RESET} %s\n" "$*"; }
success() { printf "${GREEN}  ✔${RESET} %s\n" "$*"; }
warn()    { printf "${YELLOW}  !${RESET} %s\n" "$*"; }
error()   { printf "${RED}  ✖${RESET} %s\n" "$*" >&2; }
header()  { printf "\n${BOLD}${CYAN}%s${RESET}\n${DIM}" "$*"; printf '─%.0s' {1..60}; printf "${RESET}\n"; }
# --doctor exits 2 when it could not check (Docker not answering, no install here, an option it refuses), never 1,
# which means "not ready". Read from the arguments before anything can die: the override check and the parser come
# before the parsed flag is known.
DIE_STATUS=1
for _arg in "$@"; do [[ "$_arg" != --doctor ]] || DIE_STATUS=2; done
die()     { error "$*"; exit "$DIE_STATUS"; }

# ── constants ─────────────────────────────────────────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Where the installer was run from: a relative path an option names is read from there.
INVOKED_DIR="$(pwd)"
cd "$SCRIPT_DIR" || exit 1
ENV_FILE="${SCRIPT_DIR}/.env"
# ── Replacing an install's files ──────────────────────────────────────────────
# The same in install.sh, rollback.sh and the one-line installer (the day-2 test compares them). Before the first file
# changes, the old set is copied aside and .pipeshub-swap records what is about to change; it goes once the outcome is
# settled. A run that finds it was cut off, so it puts the old files back unless the new version had started.
release_upgrade_lock() { # args: install-folder -> gives back the lock if this process holds it
  local lock="$1/.pipeshub-upgrade.lock"
  [[ "$(sed -n 1p "$lock/owner" 2>/dev/null)" != "$$" ]] || rm -rf "${lock:?}"
}

die_locked() { # args: install-folder [message while the owner runs]
  local lock="$1/.pipeshub-upgrade.lock" owner
  owner="$(sed -n 1p "$lock/owner" 2>/dev/null)" || owner=""
  if [[ "$owner" =~ ^[0-9]+$ ]] && ps -p "$owner" >/dev/null 2>&1; then
    die "${2:-An upgrade, backup or restore is running in $1 (.pipeshub-upgrade.lock). Run this again once it has finished. Nothing was changed.}"
  fi
  die "${lock} was left behind by a run that no longer exists, and cannot be taken over (a run with sudo can leave it owned by root). If no upgrade, backup or restore is running, remove it and run this again: sudo rm -rf '${lock}'  Nothing was changed."
}

# Writes a file of secrets from stdin: beside it first, mode 600, then renamed over it, so a full disk or a stop leaves
# the old content whole. A link stays a link: the file it points at is replaced. args: file
write_env_file() {
  local dest="$1" link hops=0 tmp
  while [[ -L "$dest" ]]; do
    hops=$((hops + 1)); (( hops <= 40 )) || return 1
    link="$(readlink "$dest")" || return 1
    [[ "$link" == /* ]] || link="$(dirname "$dest")/$link"
    dest="$link"
  done
  tmp="$(mktemp "${dest}.tmp.XXXXXX")" || return 1
  # The owner is kept when this runs as root on a user's file, before anything is in the new one.
  [[ ! -f "$dest" || "$(id -u)" != 0 ]] \
    || chown "$(stat -c '%u:%g' "$dest" 2>/dev/null || stat -f '%u:%g' "$dest")" "$tmp" 2>/dev/null || true
  if chmod 600 "$tmp" && cat >"$tmp" && mv -f "$tmp" "$dest"; then
    return 0
  fi
  rm -f "${tmp:?}"
  return 1
}

version_tag() { # args: .env -> the release or channel it names
  { sed -n 's/^IMAGE_TAG=//p' "$1" 2>/dev/null || true; } | tail -1 | tr -d '\r\042\047'
}
saved_line() { # args: .env key -> the line that sets it, as written ("" when none does)
  { grep "^${2}=" "$1" 2>/dev/null || true; } | tail -1
}
# Puts the image digests back as they were: a pin names one release, so it goes back with the files and the tag of a
# run that started nothing. args: .env app-line sandbox-line migrate-line (as saved_line printed them)
put_pins_back() {
  local env="$1" key line tmp
  [[ -f "$env" ]] || return 0
  for key in PIPESHUB_APP_PINNED PIPESHUB_SANDBOX_PINNED PIPESHUB_MIGRATE_PINNED; do
    line="${2:-}"; shift
    [[ "$(saved_line "$env" "$key")" != "$line" ]] || continue
    # Written beside first: piped straight into .env, an awk that stops part way would leave .env cut short.
    tmp="$(mktemp)" || return 1
    LINE="$line" awk -v key="${key}=" '
      index($0, key) == 1 { if (!done && ENVIRON["LINE"] != "") print ENVIRON["LINE"]; done = 1; next }
      { print }
      END { if (!done && ENVIRON["LINE"] != "") print ENVIRON["LINE"] }' "$env" >"$tmp" \
      && write_env_file "$env" <"$tmp" || { rm -f "${tmp:?}"; return 1; }
    rm -f "${tmp:?}"
  done
}
# The one folder name a release's files are kept under. A branch has "/" in its name, and nothing here may name the
# folder itself or the one above it.
kept_name() { # args: release or ref
  local name="${1//\//_}"
  case "$name" in ""|.|..) name=previous ;; esac
  printf '%s' "$name"
}

# The files about to be replaced, copied aside whole before the first of them changes: built beside the set's name and
# renamed into place, so a copy that is cut off is never taken for a set.
keep_release() { # args: kept-folder install-folder file...
  local to="$1" dir="$2" file new="${1}.new"; shift 2
  rm -rf "${new:?}" && mkdir -p "$new" || return 1
  for file in "$@" .pipeshub-files.cksum; do
    [[ -f "$dir/$file" ]] || continue
    { mkdir -p "$(dirname "$new/$file")" && cp -p "$dir/$file" "$new/$file"; } || { rm -rf "${new:?}"; return 1; }
  done
  rm -rf "${to:?}" && mv "$new" "$to"
}

# Removes a file that an upgrade being undone had added. Not the helper: only it takes over a lock that a dead run left,
# and releases up to 1.3.0 do not ship one.
remove_added_file() { # args: install-folder file
  [[ "$2" == scripts/pipeshub-updater.sh ]] || rm -f "${1:?}/$2"
}

# args: pid -> when it started, or "" (as the upgrade lock records it).
proc_started() {
  local at
  at="$(LC_ALL=C TZ=UTC ps -o lstart= -p "$1" 2>/dev/null | tr -s ' ' || true)"
  # A ps without these options (busybox): the start time the kernel keeps.
  [[ -n "$at" ]] || at="$(sed 's/.*) //' "/proc/$1/stat" 2>/dev/null | cut -d' ' -f20 || true)"
  printf '%s' "$at"
}
# True while the run that is replacing these files still runs: its swap is not a cut one, whoever looks.
swap_is_live() { # args: install-folder
  local pid since
  pid="$(sed -n 's/^owner=//p' "$1/.pipeshub-swap" 2>/dev/null || true)"
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  since="$(sed -n 's/^owner_since=//p' "$1/.pipeshub-swap")"
  if [[ -n "$since" ]]; then [[ "$(proc_started "$pid")" == "$since" ]]; else kill -0 "$pid" 2>/dev/null || [[ -d "/proc/$pid" ]]; fi
}
# args: install-folder old-release kept-folder-name started-mark-name env-backup-name-or-empty file...
begin_swap() {
  local dir="$1" old="$2" keep="$3" mark="$4" env="$5" journal="$1/.pipeshub-swap"; shift 5
  { printf 'old=%s\nkeep=%s\nmark=%s\nenv=%s\nwas=%s\n' "$old" "$keep" "$mark" "$env" "$(version_tag "$dir/.env")"
    printf 'app_pin=%s\nsandbox_pin=%s\n' "$(saved_line "$dir/.env" PIPESHUB_APP_PINNED)" "$(saved_line "$dir/.env" PIPESHUB_SANDBOX_PINNED)"
    printf 'migrate_pin=%s\n' "$(saved_line "$dir/.env" PIPESHUB_MIGRATE_PINNED)"
    printf 'owner=%s\nowner_since=%s\n' "$$" "$(proc_started "$$")"
    [[ $# -eq 0 ]] || printf 'file=%s\n' "$@"; } >"$journal.new" && mv -f "$journal.new" "$journal"
}

# 0 when a replacement that was cut off has been undone. The new files stay when the new version had started, or .env
# already names it; otherwise the old files and image digests come back. A rollback that was cut off before starting is
# undone with its whole .env.
finish_cut_swap() { # args: install-folder
  local dir="$1" journal="$1/.pipeshub-swap" line key val old="" keep="" mark="" env="" was="" app_pin="" sandbox_pin="" migrate_pin=""
  local file from bad=false
  local -a files=()
  [[ -f "$journal" ]] || return 1
  ! swap_is_live "$dir" || return 1
  while IFS= read -r line; do
    key="${line%%=*}"; val="${line#*=}"
    case "$key" in
      old) old="$val" ;; keep) keep="$val" ;; mark) mark="$val" ;; env) env="$val" ;; was) was="$val" ;; file) files+=("$val") ;;
      app_pin) app_pin="$val" ;; sandbox_pin) sandbox_pin="$val" ;; migrate_pin) migrate_pin="$val" ;;
    esac
  done <"$journal"
  # old is a release or a branch and is only ever written into the marker; every other value is a path in this folder.
  [[ -n "$old" && -n "$mark" ]] || bad=true
  for val in "$keep" "$mark" "$env"; do
    case "$val" in */*|.|..) bad=true ;; esac
  done
  for file in ${files[@]+"${files[@]}"}; do
    case "/$file/" in //*|*/../*) bad=true ;; esac
  done
  ! $bad || die "${journal} is damaged, so the files here may be of two releases. Copy one release's deployment/docker-compose files here, then remove it."
  if [[ ! -e "$dir/$mark" ]] && { [[ -n "$env" ]] || [[ "$(version_tag "$dir/.env")" == "$was" ]]; }; then
    from="$dir/.pipeshub-releases/$keep"
    [[ ${#files[@]} -eq 0 || ( -n "$keep" && -d "$from" ) ]] \
      || die "An upgrade was cut off and the files it replaced are not in ${from}. Copy one release's files here, then remove ${journal}."
    if [[ -n "$env" && -f "$dir/$env" ]]; then
      write_env_file "$dir/.env" <"$dir/$env" || die "Could not put ${dir}/.env back; the earlier one is ${dir}/${env}."
    elif [[ -z "$env" ]]; then
      put_pins_back "$dir/.env" "$app_pin" "$sandbox_pin" "$migrate_pin" || die "Could not put the image digests back in ${dir}/.env."
    fi
    for file in ${files[@]+"${files[@]}"}; do
      if [[ -f "$from/$file" ]]; then
        cp -p "$from/$file" "$dir/$file.pipeshub-new" && mv -f "$dir/$file.pipeshub-new" "$dir/$file"
      else
        remove_added_file "$dir" "$file"
      fi || die "Could not put ${dir}/${file} back; it is in ${from}."
    done
    if [[ ${#files[@]} -gt 0 ]]; then
      # Without them here, the ones in place are of the removed files and would call the old ones edited.
      if [[ -f "$from/.pipeshub-files.cksum" ]]; then cp -p "$from/.pipeshub-files.cksum" "$dir/" || true
      else rm -f "${dir:?}/.pipeshub-files.cksum"; fi
      if [[ "$old" == previous ]]; then rm -f "$dir/.pipeshub-release"; else printf '%s\n' "$old" >"$dir/.pipeshub-release"; fi
    fi
    rm -f "$journal"
    return 0
  fi
  rm -f "$journal" "${dir:?}/$mark"
  return 1
}
# ── end of the shared part ────────────────────────────────────────────────────

# Ends a run that cannot read this install. --status then exits 4 with "healthy": null, so that a monitor does not take
# "could not tell" for an app that is down.
die_unread() { # args: message, then the run's arguments
  local message="$1"; shift
  case " $* " in *" --status "*) ;; *) die "$message" ;; esac
  [[ " $* " != *" --json "* ]] || echo '{"installed":true,"healthy":null,"dockerAnswers":null}'
  error "$message"; exit 4
}

if [[ -e "$ENV_FILE" && ! -r "$ENV_FILE" ]]; then
  case " $* " in
    *" --help "*|*" -h "*) ;;
    *)
      die_unread "Cannot read ${ENV_FILE} (a run with sudo leaves it owned by root). Nothing was changed. Run this again with sudo." "$@" ;;
  esac
fi

# A save of .env by an earlier release that failed and could not be put back left its copy: either file may be the whole
# one, so nothing reads or writes .env until a person has settled it. Prints what to do and succeeds when the copy is
# there. args: [what to run afterwards]
env_copy_left() {
  local copy="${ENV_FILE}.pipeshub-previous"
  [[ -e "$copy" || -L "$copy" ]] || return 1
  printf '%s is left from a save of %s that could not be finished. Compare the two files, keep the whole one as %s, delete %s, then %s.' \
    "$copy" "$ENV_FILE" "$ENV_FILE" "$copy" "${1:-run again}"
}
if _copy_steps="$(env_copy_left)"; then die_unread "$_copy_steps" "$@"; fi
COMPOSE_FILE="${SCRIPT_DIR}/docker-compose.yml"
# The KEY=value assignments of an env file, one per line, the blanks and an `export ` in front dropped (`. .env` and
# Compose both read an indented line as an assignment). The lines inside a quoted value that runs over several lines
# (Compose allows it) are that value's text, not assignments, and are left out.
# With "lines" as a second argument, "FIRST LAST" for each line outside such a value instead: an assignment whose value
# runs over several lines spans to the line that closes it. A value that never closes fails that mode. Quotes close as
# `. .env` reads them: inside double quotes a backslash escapes the next character (\" and \\), inside single quotes
# nothing is escaped. Read as bytes: macOS's awk stops at a letter that is not UTF-8. args: file [lines]
env_assignments() {
  LC_ALL=C awk -v lines="${2:-}" '
    function closes(str, q,    i, ch) {
      for (i = 1; i <= length(str); i++) {
        ch = substr(str, i, 1)
        if (q == "\"" && ch == "\\") i++
        else if (ch == q) return i
      }
      return 0
    }
    q != "" { if (closes($0, q)) { q = ""; if (lines != "") print s, NR }; next }
    { sub(/^[ \t]+/, ""); sub(/^export[ \t]+/, "") }
    /^[A-Za-z_][A-Za-z0-9_]*=/ { if (lines == "") print; v = substr($0, index($0, "=") + 1); c = substr(v, 1, 1)
      if ((c == "\047" || c == "\"") && closes(substr(v, 2), c) == 0) { q = c; s = NR; next } }
    lines != "" { print NR, NR }
    END { if (lines != "" && q != "") exit 1 }' "$1"
}

# PIPESHUB_IMAGE and PIPESHUB_COMPOSE_OVERRIDES are saved in .env when the
# installer writes it, so later runs (--stop, --upgrade, ...) keep using them.
# Read through env_assignments, as Compose reads the file: an `export KEY=` line counts, a line inside a quoted value does not.
_saved_env_val() { [[ -f "$ENV_FILE" ]] && env_assignments "$ENV_FILE" | LC_ALL=C grep -E "^$1=" | LC_ALL=C tail -1 | LC_ALL=C cut -d= -f2- || true; }
# Whether the saved .env assigns KEY, even to an empty value. The stream is read to its end: under pipefail a grep -q
# that stops at the first match would leave awk writing into a closed pipe, and a large .env would read as "absent".
_saved_env_has() { [[ -f "$ENV_FILE" && -n "$(env_assignments "$ENV_FILE" | LC_ALL=C grep -E "^$1=" | LC_ALL=C tail -n 1)" ]]; }
# A .env value as Compose reads it: KEY="value" and KEY='value' without the quotes (and anything after the closing
# one, such as a comment), an unquoted value without a ` # comment` and the blanks before it.
_unquote() {
  local v="$1"
  case "$v" in
    \"*\"*) v="${v#\"}"; printf '%s' "${v%%\"*}" ;;
    \'*\'*) v="${v#\'}"; printf '%s' "${v%%\'*}" ;;
    *)
      v="${v%%[[:space:]]#*}"
      printf '%s' "${v%"${v##*[![:space:]]}"}" ;;
  esac
}
# The repository this run was given, before the saved one fills in for it (apply_requested_image_repo).
_ASKED_IMAGE="${PIPESHUB_IMAGE:-}"
_ASKED_MIGRATE_IMAGE="${PIPESHUB_MIGRATE_IMAGE:-}"
PIPESHUB_IMAGE="${PIPESHUB_IMAGE:-$(_unquote "$(_saved_env_val PIPESHUB_IMAGE)")}"
# The files a run is given are added to the saved ones, never put in their place: a later run names only what it adds
# (HTTPS on an install with its own databases), and leaving a saved file out would bring back the bundled store it
# replaced. A list that names every saved file is taken in its own order. --replace-overrides takes the given list as it
# is, and saves it, to drop a file on purpose.
# One name per file, however its path is written.
override_key() { # args: path -> absolute, symlinked directories resolved
  local f="$1" d
  [[ "$f" == /* ]] || f="$(pwd)/${f#./}"
  if d="$(cd "$(dirname "$f")" 2>/dev/null && pwd -P)"; then f="${d}/$(basename "$f")"; fi
  printf '%s' "$f"
}
# A colon-separated list as one line per file: "key<newline>"; empty entries skipped.
override_keys() { # args: list
  local f
  local -a list=()
  IFS=':' read -r -a list <<< "$1"
  for f in ${list[@]+"${list[@]}"}; do [[ -z "$f" ]] || printf '%s\n' "$(override_key "$f")"; done
}
# The saved files the given list does not name, space-separated.
saved_overrides_not_given() { # args: saved given
  local f out="" given
  local -a list=()
  given="$(override_keys "$2")"
  IFS=':' read -r -a list <<< "$1"
  for f in ${list[@]+"${list[@]}"}; do
    [[ -z "$f" ]] || grep -qxF -- "$(override_key "$f")" <<< "$given" || out="${out:+${out} }${f}"
  done
  printf '%s' "$out"
}
merge_compose_overrides() { # args: saved given -> the colon-separated list this run uses
  local saved="$1" given="$2" all out="" f key seen base
  local -a list=()
  [[ -n "$given" ]] || { printf '%s' "$saved"; return 0; }
  if [[ -z "$(saved_overrides_not_given "$saved" "$given")" ]]; then all="$given"; else all="${saved}:${given}"; fi
  base="$(override_key docker-compose.yml)"
  seen="$base"
  IFS=':' read -r -a list <<< "$all"
  for f in ${list[@]+"${list[@]}"}; do
    [[ -n "$f" ]] || continue
    key="$(override_key "$f")"
    grep -qxF -- "$key" <<< "$seen" && continue
    seen="${seen}"$'\n'"${key}"
    out="${out:+${out}:}${f#./}"
  done
  printf '%s' "$out"
}
# Read ahead of the option loop, which runs after the file list is built.
REPLACE_OVERRIDES=false; _STOP_ONLY=false
for _arg in "$@"; do
  case "$_arg" in --replace-overrides) REPLACE_OVERRIDES=true ;; --stop) _STOP_ONLY=true ;; esac
done
_saved_overrides="$(_unquote "$(_saved_env_val PIPESHUB_COMPOSE_OVERRIDES)")"
if $REPLACE_OVERRIDES; then
  [[ -n "${PIPESHUB_COMPOSE_OVERRIDES+set}" ]] \
    || die "--replace-overrides saves a new list in place of the one in .env: give it in PIPESHUB_COMPOSE_OVERRIDES (empty for no extra files)."
else
  if [[ -n "${PIPESHUB_COMPOSE_OVERRIDES:-}" ]]; then
    _added="$(saved_overrides_not_given "$_saved_overrides" "$PIPESHUB_COMPOSE_OVERRIDES")"
    if [[ -n "$_added" ]]; then
      warn "Added from .env: ${_added}. To use only the files you named, and save that list, add --replace-overrides."
      warn "To drop one file, edit the PIPESHUB_COMPOSE_OVERRIDES line of ${ENV_FILE}."
    fi
  fi
  PIPESHUB_COMPOSE_OVERRIDES="$(merge_compose_overrides "$_saved_overrides" "${PIPESHUB_COMPOSE_OVERRIDES:-}")"
fi
# The PostgreSQL metrics exporters start wherever PostgreSQL runs; off, saved in .env, keeps them off on later runs. A name of its
# own because sourcing .env below would put the saved value back over an exported PIPESHUB_PG_METRICS.
PG_METRICS_CHOICE="${PIPESHUB_PG_METRICS:-$(_unquote "$(_saved_env_val PIPESHUB_PG_METRICS)")}"
case "$PG_METRICS_CHOICE" in ""|on|off) ;; *) die "PIPESHUB_PG_METRICS must be on or off, not '${PG_METRICS_CHOICE}'" ;; esac
# The edge collector's switch as the caller gave it, kept for the same reason (sourcing .env would put the saved value back
# over it) and saved below. Unset, the profile reads .env (as env_unquoted reads it) when it is derived, so a value
# PIPESHUB_ENV_EXTRA writes counts.
OTEL_CHOICE="${OTEL_COLLECTOR_ENABLED:-}"
# Exported empty is no choice: unset, so a --reconfigure carries the saved value over instead of dropping it.
[[ -n "$OTEL_CHOICE" ]] || unset OTEL_COLLECTOR_ENABLED
# Compose reads COMPOSE_FILE from .env only when no -f is given; the installer names its files with -f, so the
# engine steps read the admin's list here, before .env is sourced over the installer's own COMPOSE_FILE.
SAVED_COMPOSE_FILE="$(_unquote "$(_saved_env_val COMPOSE_FILE)")"
SAVED_COMPOSE_PATH_SEPARATOR="$(_unquote "$(_saved_env_val COMPOSE_PATH_SEPARATOR)")"

# Every compose call reads docker-compose.yml plus the files listed in
# PIPESHUB_COMPOSE_OVERRIDES (colon-separated; relative paths start here). Every later
# choice of files starts from BASE_COMPOSE_FILES, so none of them drops the overrides.
# Run again by the wizard when it picks the store overrides of a new install.
use_compose_overrides() {
  local override
  local -a overrides=()
  BASE_COMPOSE_FILES=(-f "$COMPOSE_FILE")
  if [[ -n "${PIPESHUB_COMPOSE_OVERRIDES:-}" ]]; then
    IFS=':' read -r -a overrides <<< "$PIPESHUB_COMPOSE_OVERRIDES"
    for override in "${overrides[@]}"; do
      [[ -n "$override" ]] || continue
      if [[ ! -f "$override" ]]; then
        # Stopping needs no file of the stack: `down --remove-orphans` removes its containers and keeps every volume.
        $_STOP_ONLY || die "PIPESHUB_COMPOSE_OVERRIDES: $override not found. If it is no longer used, remove it from the PIPESHUB_COMPOSE_OVERRIDES line of ${ENV_FILE}."
        warn "PIPESHUB_COMPOSE_OVERRIDES: $override not found; stopping without it."
        continue
      fi
      BASE_COMPOSE_FILES+=(-f "$override")
    done
  fi
  COMPOSE_FILES=("${BASE_COMPOSE_FILES[@]}")
  # The same files, as the hints print them for an operator to paste: each shell-quoted, so a path with a space stays one.
  COMPOSE_FILES_SHOWN="$(printf '%q ' "${BASE_COMPOSE_FILES[@]}")"
  COMPOSE_FILES_SHOWN="${COMPOSE_FILES_SHOWN% }"
}
use_compose_overrides
DEFAULT_APP_IMAGE_REPO="pipeshubai/pipeshub-ai"
APP_IMAGE_REPO="${PIPESHUB_IMAGE:-$DEFAULT_APP_IMAGE_REPO}"
# Written by --ca-cert and kept, so later runs and upgrades still trust the CA.
CA_DIR="${SCRIPT_DIR}/certs"
CA_COMPOSE_FILE="${SCRIPT_DIR}/docker-compose.ca.yml"
DEFAULT_PROJECT="pipeshub-ai"
PROJECT_NAME="$DEFAULT_PROJECT"
INSTALL_SEPARATE=false
# Fresh install uses 3000. A second copy on the same host defaults to 3200 so it
# does not steal the first instance's published port.
DEFAULT_APP_PORT=3000
# First start downloads the embedding model and cold-starts the full stack, which
# on smaller hosts can edge past 5 min; default generously and allow overriding.
# The start_period of every store a Compose file here waits for; a test compares them.
STORE_START_SECONDS=240
# What a start removed to free a port, said again if the start then fails or is stopped.
RELEASED_NOTE=""
HEALTH_WAIT_SECS="${HEALTH_WAIT_SECS:-420}"
# APP_PORT and HEALTH_URL are resolved later (after port selection in the wizard)

# ── CLI flags ─────────────────────────────────────────────────────────────────
FLAG_YES=false
FLAG_PRINT_ENV_ONLY=false
FLAG_RECONFIGURE=false
FLAG_UPGRADE=false
FLAG_STOP=false
FLAG_UNINSTALL=false
FLAG_DELETE_POSTGRES=false
FLAG_BUILD=false
FLAG_NO_PULL=false
OFFLINE_BUNDLE="${PIPESHUB_OFFLINE_BUNDLE:-}"
FLAG_ROTATE_SIGNING_SECRETS=false
FLAG_STORE_USERS=false
FLAG_REMOVE_CA_CERTS=false
FLAG_SKIP_GVISOR=false
FLAG_INSTALL_GVISOR=false
FLAG_ENABLE_ENGINES=false
CLI_REPO_MAX_MB=""
FLAG_DISABLE_ENGINES=false
FLAG_ADD_CLAUDE_CODE=false
CLAUDE_CODE_BINARY=""
FLAG_DOCTOR=false
# Coding engines: asked for in this run (the flag or the wizard's yes); host changes allowed for them (gVisor and
# the packages it unpacks with); and whether a missing prerequisite stops the run (--enable-engines on an install).
ENGINES_REQUESTED=false
ENGINES_HOST_OK=false
GVISOR_FOR_ENGINES=false  # --install-gvisor came from --enable-engines, not from the command line
ENGINES_STRICT=false
ENGINES_ENV_CHANGED=false
ENGINES_BUILT=""
ENGINES_PULLED=""
CLI_VERSION=""
CLI_CA_CERTS=()
CLI_AI_MODE=""
CLI_MODEL_URL=""
CLI_MODEL_KEY_FILE=""
CLI_MODEL_KEY=""
FLAG_STATUS=false
FLAG_JSON=false
FLAG_LOGS=false
FLAG_SUPPORT_BUNDLE=false
FLAG_ALLOW_HTTP=false
LOGS_SERVICE=""
# For a run that hands over to another release's installer (update_release_files).
ORIG_ARGS=("$@")

# ── CLI argument parsing ──────────────────────────────────────────────────────
usage() {
  cat <<EOF
${BOLD}PipesHub AI Installer v${INSTALLER_VERSION}${RESET}

Usage: $(basename "$0") [OPTIONS]

Options:
  -y, --yes            Accept all defaults, skip interactive prompts (CI)
      --version TAG    Pin a specific image tag (e.g. 2.0.0, latest, slim)
      --build          Build image locally from source instead of pulling from Docker Hub
      --no-pull        Do not refresh the image; start from the locally cached one
                       (air-gapped hosts, or to keep a known-good/old image). With every
                       image cached it builds none either, unless the migration image was
                       built from another checkout: that one is rebuilt from this checkout
      --offline-bundle MANIFEST
                       Air-gapped install from the release's offline bundle: checks its
                       signature offline (needs cosign on the host), then each file's
                       checksum, then loads the images (implies --no-pull)
      --print-env-only Write .env and print the compose command; do not launch
      --reconfigure    Overwrite an existing .env (re-run the wizard)
      --upgrade        Pull or rebuild images and recreate containers (data preserved)
      --rotate-signing-secrets
                       Replace JWT, scoped JWT, and cookie signing secrets.
                       Every session, refresh token, password-reset link,
                       in-flight service token, personal access token and
                       OAuth access token stops working. Requires an
                       existing .env. Combine with --upgrade to rotate during
                       an image refresh. Pass --yes to skip the confirm prompt.
      --store-users    Give the app its own MongoDB and ArangoDB logins (no administrator rights), and
                       add the logins a move to PostgreSQL uses apart from it (an ArangoDB fencer, a
                       Neo4j migrator). A new install has them; an existing one keeps the app on the
                       administrator's login until this is passed (with --upgrade). Writes the
                       passwords to .env; the *-users services create the logins at the next start
      --ca-cert FILE   Trust an internal CA (PEM or DER) for outbound HTTPS, e.g.
                       to a self-hosted wiki. Repeat for several CAs (root and
                       intermediates). Replaces any CAs set by an earlier run
                       and stays in effect for later runs and upgrades.
      --remove-ca-certs
                       Stop trusting the CAs added with --ca-cert
      --skip-gvisor    Do not install gVisor (runsc); sandboxes use hardened runc
      --install-gvisor Install gVisor without asking, also under --yes (it edits
                       /etc/docker/daemon.json and reloads Docker; --yes alone never does)
      --enable-engines Turn coding engines (Codex, OpenCode) on. On an existing install it
                       changes only what engines need: tries to install gVisor on a Linux Docker
                       Engine (and the bzip2/tar it unpacks with; without it engine runs are
                       refused, and the summary says so), moves code execution to
                       the sandbox broker, builds the engine images, sets
                       HARNESS_ENGINE_RUNS=true and PIPESHUB_ENGINES=on in .env, and restarts
                       the broker, its proxies and then the app. A second run changes nothing.
                       The images are the ones the app image's own allowlist names (read with
                       its python: no pull, no network). Building a missing one needs curl,
                       python3, tar, sha256sum and access to github.com, pypi.org and registry.npmjs.org;
                       with them loaded (air-gapped), or served by HARNESS_ENGINE_IMAGE_REGISTRY,
                       it needs none. Combine with --upgrade to do both in one run
      --disable-engines
                       Turn coding engines off (HARNESS_ENGINE_RUNS=false, PIPESHUB_ENGINES=off)
                       and restart the app; gVisor and the engine images stay
      --add-claude-code [PATH]
                       Build Claude Code's engine image from your own claude binary (PipesHub
                       never ships it). PATH is the binary; without it, the newest version
                       under ~/.local/share/claude/versions/ that this release accepts. Its
                       sha256 must be one of the tested versions the app image's allowlist
                       pins (otherwise it names them: install one with claude install VERSION).
                       Needs an existing install, python3 and docker build; the binary is
                       never run. Ends with the --doctor lines when the app is up
      --repo-max-mb MB Largest repository a coding engine may clone, in MB: 1 to 4096, default 1024. Saved in .env as
                       HARNESS_REPO_MAX_MB; on an existing install, run it with nothing else to change only that.
                       A clone sits in this host's memory while its sandbox lives, so leave that much free
      --doctor         Check whether coding engines are ready: one line per check, with its fix.
                       Asks the running app (its readiness check, inside the app container) and
                       changes nothing. Exits 0 ready, 1 not ready, 2 when the app could not be
                       asked. --enable-engines, an install and --upgrade run it at the end while
                       engines are on
      --ai-mode MODE   Hold the install to an AI mode: cpu, gpu_small or gpu_large (every model call stays on this
                       network; an admin cannot pick a cloud model), or cloud (the admin's choice, the default).
                       It is a floor: it replaces Cloud, but an org that has already saved a Private mode keeps it.
                       cpu also starts a local chat model (llama.cpp, profile local-ai) and downloads its weights
                       (about 5.2 GB; set HF_TOKEN after accepting the Gemma terms on Hugging Face). Then add it in
                       Workspace -> AI Models as an OpenAI-compatible model at http://local-llm:8080/v1, declared
                       local. gpu_small and gpu_large expect your own GPU model server on this network. Later
                       runs (--reconfigure, --upgrade) keep the mode and its settings; only --ai-mode changes them.
                       Run without sudo, the key's group must be one only you are in (or set LOCAL_LLM_GID)
      --model-url URL  With --ai-mode: the model server on another machine of this private network
                       (deployment/model-server), e.g. http://10.0.0.5:8080/v1. A public address or name is refused,
                       and so are user info and numbers not written as four plain decimals. Needs python3
                       No local model server is started on this host
      --model-key-file PATH
                       With --model-url: the file holding that server's key (written by install-model-server.sh;
                       absolute, or relative to this directory)
      --stop           Stop the running stack (data preserved)
      --uninstall      Stop and remove ALL data volumes (irreversible)
      --status         Show the version, the containers and whether the app is healthy. Exits 0 healthy, 1 not
                       healthy, 3 not installed here, 4 could not tell (.env cannot be read, or Docker does not answer).
      --json           With --status: one JSON object, holding no setting's value
      --logs [SERVICE] Show the last 200 log lines, of every service or of one (e.g. pipeshub-ai)
      --support-bundle Write pipeshub-support-<time>.tar.gz here: versions, services, images, container states and
                       the names of the settings (values only for those that name a choice). No logs and no
                       rendered configuration. Nothing is sent anywhere.
      --allow-http     Accept a public URL without HTTPS (passwords then cross the network unencrypted)
      --delete-postgres  With --uninstall: also delete the PostgreSQL data volume. Without it, --yes keeps that volume, with the
                       files, settings and search index its data needs, and an interactive run asks.
      --replace-overrides
                       Take PIPESHUB_COMPOSE_OVERRIDES as the whole list of extra files and save it, instead of adding it to
                       the list in .env (empty for none). With an install, --upgrade or --reconfigure
  -h, --help           Show this help

Environment overrides (bypass prompts in CI):
  PIPESHUB_DEPLOY_TYPE   full | slim | eval
  PIPESHUB_STORES        postgres | classic  (a new install's stores. postgres: documents and graph on PostgreSQL,
                         vectors on Qdrant, key-value store and broker on Redis; the default. classic: MongoDB and
                         Neo4j; the default for eval and for releases before 2.0. An offline bundle,
                         a directory with MongoDB or graph data volumes, an existing .env and overrides that set
                         the stores always keep theirs: asked for other stores, the run stops with nothing changed)
  PIPESHUB_GRAPH_DB      neo4j | arango  (classic stores only; arango is planned to be removed in 3.0)
  PIPESHUB_BROKER        kafka | redis
  PIPESHUB_KV_STORE      etcd | redis
  PIPESHUB_IMAGE_SOURCE  prebuilt | local  (default: prebuilt)
  PIPESHUB_NO_PULL       1 | true to skip the image refresh (same as --no-pull)
  PIPESHUB_OFFLINE_BUNDLE  the offline bundle's manifest (same as --offline-bundle)
  PIPESHUB_VERSION       image tag (prebuilt) or local build tag (default: local)
  PIPESHUB_PORT          host port (default: 3000; 3200 when installing a second copy)
  PIPESHUB_PROJECT       Compose project name (default: pipeshub-ai)
  PIPESHUB_IMAGE         app image repository (default: pipeshubai/pipeshub-ai)
  PIPESHUB_SANDBOX_IMAGE code sandbox image, a full reference (default: pipeshubai/pipeshub-sandbox:<tag>;
                         a prebuilt install writes it to .env as SANDBOX_DOCKER_IMAGE)
  PIPESHUB_MIGRATE_IMAGE repository of the PostgreSQL migration image (default: pipeshubai/pipeshub-migrate); its
                         tag is the app image's
  PIPESHUB_COMPOSE_OVERRIDES  extra compose files, colon-separated, layered over docker-compose.yml
                         (relative paths start in this directory; saved in .env with PIPESHUB_IMAGE).
                         Files named here are added to the saved ones; remove one by editing .env,
                         or give the whole list with --replace-overrides
  PIPESHUB_ENV_EXTRA     file whose lines are appended to a newly written .env (no keys the
                         installer writes itself; relative paths start in this directory)
  PIPESHUB_PUBLIC_URL    public HTTPS URL (e.g. https://pipeshub.yourdomain.com)
  PIPESHUB_ALLOW_HTTP    1 is the same as --allow-http
  PIPESHUB_ALLOW_UNHEALTHY  1 ends with status 0 even when the app did not become healthy (default: status 1)
  PIPESHUB_UPDATE_HELPER off to skip the one-click upgrade helper (Linux with systemd as root, or macOS);
                         the update notice then shows the upgrade command. UPDATE_CHECK=off also skips it
  PIPESHUB_BIND_ADDRESS  host address the app port is published on (default 127.0.0.1, this machine
                         only; 0.0.0.0 when a public URL is set). Saved in .env as APP_BIND_ADDRESS
  PIPESHUB_GVISOR        auto | install | skip  (gVisor for code sandboxes on a Linux Docker Engine;
                         auto asks, and --yes then skips it)
  PIPESHUB_AGENT_HARNESS on | off  (the agent harness, saved in .env as AGENT_HARNESS_WORKER_ENABLED;
                         default on, an existing .env keeps its choice; orgs still turn it on in Labs.
                         on also moves an upgraded install's code execution to the sandbox broker,
                         which coding engines need)
  PIPESHUB_IMAGE_CAPABILITIES  what the app image can run, when its label cannot be read (comma list
                         sandbox-broker,secret-key-file,agent-harness; none for an image older than them)
  PIPESHUB_HARDENED      true | false  (the security profile, saved in .env; a fresh install is hardened,
                         an upgrade from a release without it keeps that release's behaviour; an interactive
                         --upgrade offers to switch, and PIPESHUB_HARDENED=true ./install.sh --upgrade switches
                         without asking; an existing .env keeps its choice)
  PIPESHUB_PG_METRICS    on | off  (the PostgreSQL and PgBouncer metrics exporters; default on wherever PostgreSQL
                         runs, ports on 127.0.0.1 by default; off is saved in .env)
  HARNESS_REPO_MAX_MB    same as --repo-max-mb
  PIPESHUB_ENGINES       on | off  (the wizard's default answer for coding engines, default off; saved in
                         .env by --enable-engines / --disable-engines)
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -y|--yes)            FLAG_YES=true ;;
    --version)           [[ $# -lt 2 ]] && die "--version requires a TAG argument (e.g. --version 2.0.0)"; CLI_VERSION="$2"; shift ;;
    --build)             FLAG_BUILD=true ;;
    --no-pull)           FLAG_NO_PULL=true ;;
    --offline-bundle)    [[ $# -lt 2 ]] && die "--offline-bundle requires the bundle's .manifest file"; OFFLINE_BUNDLE="$2"; shift ;;
    --print-env-only)    FLAG_PRINT_ENV_ONLY=true ;;
    --reconfigure)       FLAG_RECONFIGURE=true ;;
    --upgrade)           FLAG_UPGRADE=true ;;
    --rotate-signing-secrets) FLAG_ROTATE_SIGNING_SECRETS=true ;;
    --store-users)       FLAG_STORE_USERS=true ;;
    --skip-gvisor)       FLAG_SKIP_GVISOR=true ;;
    --install-gvisor)    FLAG_INSTALL_GVISOR=true ;;
    --enable-engines)    FLAG_ENABLE_ENGINES=true ;;
    --disable-engines)   FLAG_DISABLE_ENGINES=true ;;
    --add-claude-code)
      FLAG_ADD_CLAUDE_CODE=true
      if [[ $# -ge 2 && "$2" != -* ]]; then
        CLAUDE_CODE_BINARY="$2"; shift
        [[ "$CLAUDE_CODE_BINARY" == /* ]] || CLAUDE_CODE_BINARY="${INVOKED_DIR}/${CLAUDE_CODE_BINARY}"
      fi ;;
    --repo-max-mb)       [[ $# -lt 2 || -z "$2" ]] && die "--repo-max-mb requires a size in MB (e.g. --repo-max-mb 2048)"; CLI_REPO_MAX_MB="$2"; shift ;;
    --doctor)            FLAG_DOCTOR=true ;;
    --ai-mode)           [[ $# -lt 2 || -z "$2" ]] && die "--ai-mode requires a mode (cpu, gpu_small, gpu_large or cloud)"; CLI_AI_MODE="$2"; shift ;;
    --model-url)         [[ $# -lt 2 ]] && die "--model-url requires the model server's URL"; CLI_MODEL_URL="$2"; shift ;;
    --model-key-file)    [[ $# -lt 2 ]] && die "--model-key-file requires a file"; CLI_MODEL_KEY_FILE="$2"; shift ;;
    --stop)              FLAG_STOP=true ;;
    --uninstall)         FLAG_UNINSTALL=true ;;
    --ca-cert)           [[ $# -lt 2 ]] && die "--ca-cert requires a FILE argument (e.g. --ca-cert ./internal-ca.pem)"; CLI_CA_CERTS+=("$2"); shift ;;
    --remove-ca-certs)   FLAG_REMOVE_CA_CERTS=true ;;
    --delete-postgres)   FLAG_DELETE_POSTGRES=true ;;
    --replace-overrides) ;;  # read before the file list is built
    --allow-http)        FLAG_ALLOW_HTTP=true ;;
    --status)            FLAG_STATUS=true ;;
    --json)              FLAG_JSON=true ;;
    --logs)
      FLAG_LOGS=true
      if [[ $# -ge 2 && "$2" != -* ]]; then
        [[ "$2" =~ ^[A-Za-z0-9_-]+$ ]] || die "--logs takes a service name, such as pipeshub-ai, not '$2'."
        LOGS_SERVICE="$2"; shift
      fi ;;
    --support-bundle)    FLAG_SUPPORT_BUNDLE=true ;;
    -h|--help)           usage; exit 0 ;;
    *) die "Unknown option: $1. Use --help for usage." ;;
  esac
  shift
done

# v1.2.3, as releases are tagged, names the image 1.2.3.
[[ ! "$CLI_VERSION" =~ ^v[0-9]+\.[0-9]+\.[0-9]+(-(alpha|beta|rc)\.[0-9]+)?(-slim)?$ ]] || CLI_VERSION="${CLI_VERSION#v}"
[[ ! "${PIPESHUB_VERSION:-}" =~ ^v[0-9]+\.[0-9]+\.[0-9]+(-(alpha|beta|rc)\.[0-9]+)?(-slim)?$ ]] || PIPESHUB_VERSION="${PIPESHUB_VERSION#v}"

# Kept under its own name: sourcing .env later puts the saved value back over an exported HARNESS_REPO_MAX_MB.
REPO_MAX_MB_ASKED="${CLI_REPO_MAX_MB:-${HARNESS_REPO_MAX_MB:-}}"
repo_max_mb_valid() { [[ "$1" =~ ^[1-9][0-9]{0,3}$ ]] && (( $1 <= 4096 )); }
if [[ -n "$REPO_MAX_MB_ASKED" ]] && ! repo_max_mb_valid "$REPO_MAX_MB_ASKED"; then
  die "The largest repository (--repo-max-mb, HARNESS_REPO_MAX_MB) must be a whole number of MB from 1 to 4096, not '${REPO_MAX_MB_ASKED}'."
fi
_repo_max_unused=false
if $FLAG_STOP || $FLAG_UNINSTALL || $FLAG_DOCTOR || $FLAG_ADD_CLAUDE_CODE || $FLAG_STATUS || $FLAG_LOGS || $FLAG_SUPPORT_BUNDLE; then
  # An exported value is left alone here: it must not stop a --status or a --stop.
  [[ -z "$CLI_REPO_MAX_MB" ]] || _repo_max_unused=true
elif { $FLAG_ENABLE_ENGINES || $FLAG_DISABLE_ENGINES; } && [[ -f "$ENV_FILE" ]] && ! $FLAG_UPGRADE && ! $FLAG_RECONFIGURE; then
  [[ -z "$REPO_MAX_MB_ASKED" ]] || _repo_max_unused=true
fi
if $_repo_max_unused; then
  die "--repo-max-mb (or an exported HARNESS_REPO_MAX_MB) goes with a run that starts the stack (install, --upgrade or --reconfigure, or on its own). Nothing was changed."
fi

case "$CLI_AI_MODE" in
  ""|cpu|gpu_small|gpu_large|cloud) ;;
  *) die "--ai-mode must be cpu, gpu_small, gpu_large or cloud, not '${CLI_AI_MODE}'" ;;
esac

if [[ -n "$OFFLINE_BUNDLE" ]]; then
  $FLAG_BUILD && die "--offline-bundle loads release images; it cannot be combined with --build."
  FLAG_NO_PULL=true
  # The tag the bundle's images carry; the signature over this line is checked before anything is loaded.
  if [[ -z "$CLI_VERSION" && -z "${PIPESHUB_VERSION:-}" && -f "$OFFLINE_BUNDLE" ]]; then
    CLI_VERSION="$(sed -n 's/^version \([A-Za-z0-9._-]*\)$/\1/p' "$OFFLINE_BUNDLE" | sed -n 1p)"
  fi
fi

if $REPLACE_OVERRIDES; then
  if $FLAG_STOP || $FLAG_UNINSTALL || $FLAG_DOCTOR || $FLAG_ADD_CLAUDE_CODE || $FLAG_STATUS || $FLAG_LOGS || $FLAG_SUPPORT_BUNDLE \
      || { { $FLAG_ENABLE_ENGINES || $FLAG_DISABLE_ENGINES; } && [[ -f "$ENV_FILE" ]] && ! $FLAG_UPGRADE && ! $FLAG_RECONFIGURE; }; then
    die "--replace-overrides saves a new list of files, so it goes with a run that starts the stack (install, --upgrade or --reconfigure)."
  fi
fi
if $FLAG_JSON && ! $FLAG_STATUS; then die "--json goes with --status."; fi
_day2=0
for _f in FLAG_STATUS FLAG_LOGS FLAG_SUPPORT_BUNDLE; do
  [[ "${!_f}" == false ]] || _day2=$((_day2 + 1))
done
if (( _day2 > 0 )); then
  (( _day2 == 1 )) || die "Run one of --status, --logs and --support-bundle at a time."
  for _f in FLAG_UPGRADE FLAG_STOP FLAG_UNINSTALL FLAG_RECONFIGURE FLAG_PRINT_ENV_ONLY FLAG_ROTATE_SIGNING_SECRETS \
            FLAG_ENABLE_ENGINES FLAG_DISABLE_ENGINES FLAG_BUILD FLAG_INSTALL_GVISOR FLAG_ADD_CLAUDE_CODE FLAG_DOCTOR; do
    [[ "${!_f}" == false ]] || die "--status, --logs and --support-bundle only read; run them on their own."
  done
fi

if $FLAG_DOCTOR; then
  for _f in FLAG_UPGRADE FLAG_STOP FLAG_UNINSTALL FLAG_RECONFIGURE FLAG_PRINT_ENV_ONLY FLAG_ROTATE_SIGNING_SECRETS \
            FLAG_ENABLE_ENGINES FLAG_DISABLE_ENGINES FLAG_BUILD FLAG_INSTALL_GVISOR FLAG_ADD_CLAUDE_CODE; do
    [[ "${!_f}" == false ]] || die "--doctor only checks; run it on its own (./install.sh --doctor)."
  done
fi

if $FLAG_ROTATE_SIGNING_SECRETS && $FLAG_STOP; then
  die "--rotate-signing-secrets cannot be combined with --stop."
fi
if $FLAG_ROTATE_SIGNING_SECRETS && $FLAG_UNINSTALL; then
  die "--rotate-signing-secrets cannot be combined with --uninstall."
fi
if [[ ${#CLI_CA_CERTS[@]} -gt 0 ]] && $FLAG_REMOVE_CA_CERTS; then
  die "--ca-cert cannot be combined with --remove-ca-certs."
fi
if { [[ ${#CLI_CA_CERTS[@]} -gt 0 ]] || $FLAG_REMOVE_CA_CERTS; } && { $FLAG_STOP || $FLAG_UNINSTALL || $FLAG_DOCTOR || $FLAG_ADD_CLAUDE_CODE; }; then
  die "--ca-cert and --remove-ca-certs cannot be combined with --stop, --uninstall, --doctor or --add-claude-code."
fi
# On an existing install these two flags run only the engine steps, which neither build the CA bundle nor recreate
# the app for new CAs; an app restarted there would point SSL_CERT_FILE at a bundle that was never built.
if { [[ ${#CLI_CA_CERTS[@]} -gt 0 ]] || $FLAG_REMOVE_CA_CERTS; } && { $FLAG_ENABLE_ENGINES || $FLAG_DISABLE_ENGINES; } \
    && [[ -f "$ENV_FILE" ]] && ! $FLAG_UPGRADE && ! $FLAG_RECONFIGURE; then
  die "--ca-cert and --remove-ca-certs run on their own on an existing install; run --enable-engines / --disable-engines separately."
fi
if $FLAG_ENABLE_ENGINES && $FLAG_DISABLE_ENGINES; then
  die "--enable-engines and --disable-engines cannot be combined."
fi
if $FLAG_ADD_CLAUDE_CODE; then
  for _flag in "$FLAG_ENABLE_ENGINES:--enable-engines" "$FLAG_DISABLE_ENGINES:--disable-engines" "$FLAG_STOP:--stop" \
      "$FLAG_UNINSTALL:--uninstall" "$FLAG_PRINT_ENV_ONLY:--print-env-only" "$FLAG_UPGRADE:--upgrade" \
      "$FLAG_RECONFIGURE:--reconfigure" "$FLAG_ROTATE_SIGNING_SECRETS:--rotate-signing-secrets" "$FLAG_BUILD:--build"; do
    [[ "${_flag%%:*}" == true ]] && die "--add-claude-code runs on its own; run ${_flag#*:} separately."
  done
  [[ -z "$OFFLINE_BUNDLE" ]] || die "--add-claude-code runs on its own; run --offline-bundle separately."
fi
if $FLAG_ENABLE_ENGINES || $FLAG_DISABLE_ENGINES; then
  $FLAG_STOP && die "--enable-engines / --disable-engines cannot be combined with --stop."
  $FLAG_UNINSTALL && die "--enable-engines / --disable-engines cannot be combined with --uninstall."
  $FLAG_PRINT_ENV_ONLY && die "--enable-engines / --disable-engines cannot be combined with --print-env-only."
  $FLAG_ROTATE_SIGNING_SECRETS && die "--enable-engines / --disable-engines cannot be combined with --rotate-signing-secrets."
  if $FLAG_ENABLE_ENGINES && $FLAG_SKIP_GVISOR; then
    warn "--skip-gvisor: gVisor is not installed, and engine runs are refused until the server has it (GVISOR.md)."
  fi
fi

# ── helpers ───────────────────────────────────────────────────────────────────

# Generate a random hex string of length (output bytes) using only /dev/urandom
# + tr. Produces strictly [a-f0-9] — safe for URIs, shell variables, and all
# database auth strings (no @, $, :, #, etc.).
gen_secret() {
  local length="${1:-32}"
  # Run in a subshell with pipefail disabled: when head(1) exits after reading
  # enough bytes, tr gets SIGPIPE (exit 141). pipefail would propagate that
  # non-zero status and trip set -e in the caller.
  ( set +o pipefail; LC_ALL=C tr -dc 'a-f0-9' < /dev/urandom 2>/dev/null | head -c "$((length * 2))" )
}

# SEC-D-05: the checks the services make at start that a shell can make here (the services also refuse a key that
# is a pattern or encoded text). Prints the reason, or nothing for a key that passes.
weak_secret_reason() {
  local key="$1" folded distinct
  folded="$(printf '%s' "$key" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9')"
  case "$folded" in
    *yourrandomencryptionsecretkey*|changeme|secret|secretkey|password|pipeshub|default|example|test|admin)
      echo "is a published placeholder"; return ;;
  esac
  if [[ ${#key} -lt 32 ]]; then echo "is shorter than 32 characters"; return; fi
  distinct="$(printf '%s' "$key" | fold -w1 | sort -u | wc -l | tr -d ' ')"
  if [[ "$distinct" -lt 10 ]]; then echo "repeats too few characters to be random"; fi
}

# SEC-D-06: credentials every store starts with, whatever the profiles. Each store reads its credential from the
# environment at every start (Redis's requirepass, Qdrant's API key, Kafka's SCRAM user written by kafka-init) and keeps
# none on its volume, so one missing from an older .env can be generated without locking anyone out of their data.
# MONGO_PASSWORD and the graph passwords are not here: those stores keep the password on their volume.
# The component keys and the legacy proxy token (ADR-KEY-02) have the same property.
# DOCKER_PROXY_TOKEN is not here: sync_docker_proxy_app_token writes it only in docker mode.
REGENERABLE_CREDENTIALS=(
  "REDIS_PASSWORD 16" "QDRANT_API_KEY 20" "KAFKA_PASSWORD 24"
  "EGRESS_PROXY_COMPONENT_KEY 32" "SANDBOX_BROKER_COMPONENT_KEY 32"
  "DOCKER_PROXY_BROKER_TOKEN 32"
)

# An .env from an older installer may lack one: generate it and write it back, saying which (never the value).
heal_regenerable_credentials() {
  local entry key length
  for entry in "${REGENERABLE_CREDENTIALS[@]}"; do
    key="${entry% *}"; length="${entry#* }"
    [[ -n "$(env_unquoted "$key")" ]] && continue
    printf -v "$key" '%s' "$(gen_secret "$length")"
    persist_env_var "$key" "${!key}"
    info "Generated ${key} in ${ENV_FILE} (SEC-D-06, ADR-KEY-02)."
  done
}

# The stores' own logins (mongodb-users, arango-users and neo4j-users in docker-compose.yml): the app's, with no administrator
# rights, and the ArangoDB fencer's and Neo4j migrator's that a move to PostgreSQL uses apart from it. A store whose volume is not
# created yet gets them; an existing one only when asked (--store-users), so an upgrade keeps the app on the administrator's login
# it ran with. A saved value is always kept, in the form .env holds it (quotes too). Sets the variables; prints nothing.
# A saved login value in a form `. .env` and Compose read alike: the installer exports what it sources, and Compose prefers that
# to its own reading of .env. A single-quoted value, and a variable reference (braced or not) unquoted or in double quotes, stay as
# written (both read them alike); any other goes through sourceable_env_value, which single-quotes a ~ that Bash would expand
# and Compose would not. Dies, naming the key and never the value, on one no form keeps ($$, $(...), a backslash, a comment).
store_user_saved() { # args: key -> the saved value in that form, "" when unset
  local v r re='^([A-Za-z0-9_.:/@%+=,-]|\$\{[A-Za-z_][A-Za-z0-9_]*\}|\$[A-Za-z_][A-Za-z0-9_]*)*$'
  v="$(existing_or_new "$1" "")"
  if [[ ${#v} -ge 2 && "$v" == \'*\' && "${v:1:${#v}-2}" != *[\'\\]* ]]; then printf '%s' "$v"; return 0; fi
  if [[ "$v" == *\$* ]]; then
    r="$v"; [[ ${#r} -lt 2 || "$r" != \"*\" ]] || r="${r:1:${#r}-2}"
    if [[ "$r" =~ $re ]]; then printf '%s' "$v"; return 0; fi
  elif r="$(sourceable_env_value "$v")"; then
    printf '%s' "$r"; return 0
  fi
  die "${1} in ${ENV_FILE} would be read one way by this installer and another by Compose. Write it in single quotes, or with only letters, digits, . _ : / @ % + = , - and variable references, then run again."
}
store_user_password() { # args: key generate(true|false) -> the saved value; else a new one when asked; else nothing
  local v
  v="$(store_user_saved "$1")" || exit
  [[ -n "$v" || "$2" != true ]] || v="$(gen_secret 16)"
  printf '%s' "$v"
}
store_user_credentials() { # args: asked(true|false) mongo_password; reads PROJECT_NAME, DATA_STORE
  local mongo=false arango=false neo4j=false
  if [[ -n "$(_unquote "$2")" ]]; then   # without it MongoDB checks no login (ensure_mongo_root_user adds one first)
    mongo="$1"; volume_exists "${PROJECT_NAME}_mongodb_data" || mongo=true
  fi
  case "${DATA_STORE:-}" in
    arangodb) arango="$1"; volume_exists "${PROJECT_NAME}_arango_data" || arango=true ;;
    neo4j) neo4j="$1"; volume_exists "${PROJECT_NAME}_neo4j_data" || neo4j=true ;;
  esac
  MONGO_APP_PASSWORD="$(store_user_password MONGO_APP_PASSWORD "$mongo")"
  ARANGO_APP_PASSWORD="$(store_user_password ARANGO_APP_PASSWORD "$arango")"
  ARANGO_FENCER_PASSWORD="$(store_user_password ARANGO_FENCER_PASSWORD "$arango")"
  NEO4J_MIGRATOR_PASSWORD="$(store_user_password NEO4J_MIGRATOR_PASSWORD "$neo4j")"
  # A password saved without its name (the opt-in Compose file of an earlier release named the user pipeshub_app by default).
  MONGO_APP_USERNAME="$(store_user_saved MONGO_APP_USERNAME)"
  [[ -z "$MONGO_APP_PASSWORD" || -n "$MONGO_APP_USERNAME" ]] || MONGO_APP_USERNAME=pipeshub_app
  ARANGO_APP_USERNAME="$(store_user_saved ARANGO_APP_USERNAME)"
  [[ -z "$ARANGO_APP_PASSWORD" || -n "$ARANGO_APP_USERNAME" ]] || ARANGO_APP_USERNAME=pipeshub_app
}
# Saved in this order, each password before its name: a save cut short leaves at most a password without its name, which the
# next run names (above), never a name without its password, which mongodb-users and arango-users refuse to start on.
STORE_USER_ENV_KEYS=(MONGO_APP_PASSWORD MONGO_APP_USERNAME ARANGO_APP_PASSWORD ARANGO_APP_USERNAME ARANGO_FENCER_PASSWORD
                     NEO4J_MIGRATOR_PASSWORD)

# SEC-D-08: the host address the app port is published on. Docker's published ports bypass ufw and firewalld, so
# keeping the app on this machine has to be the bind address. An explicit choice wins; otherwise a public URL means other
# machines (an HTTPS proxy or load balancer) must reach the port, and anything else means this machine only.
app_bind_address() {
  local explicit="$1" public_url="$2" host
  if [[ -n "$explicit" ]]; then printf '%s' "$explicit"; return; fi
  # tr, not ${x,,}: the installer supports bash 3.2 (macOS).
  host="$(printf '%s' "${public_url#*://}" | tr '[:upper:]' '[:lower:]')"
  # The host is what is left of the authority without its user part and port; only that decides.
  host="${host%%[/?#]*}"
  host="${host##*@}"
  [[ ! "$host" =~ ^(.*):[0-9]*$ ]] || host="${BASH_REMATCH[1]}"
  # A backslash is read as / by browsers, so what stands before it could be the host.
  if [[ "$2" != *\\* && ( -z "$host" || "$host" == localhost || "$host" == "[::1]" || "$host" =~ ^127(\.(25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])){3}$ ) ]]; then
    printf '127.0.0.1'
  else
    printf '0.0.0.0'
  fi
}

# A public URL over plain HTTP sends passwords and sign-in tokens in the clear, so it takes --allow-http. The URL an
# install already uses is kept, with a warning.
require_https_url() { # args: url saved-url
  local url
  url="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')"
  [[ -n "$url" ]] || return 0
  # Without a scheme, or with half of one, nothing says whether it is encrypted.
  if [[ ! "$url" =~ ^https?://[^/] ]]; then
    if [[ "$1" == "${2%/}" ]]; then warn "${1} is not a full URL: it should start with https://"; return 0; fi
    die "The public URL ${1} is not a URL: write it with its scheme, such as https://pipeshub.example.com."
  fi
  [[ "$url" == http://* && "$(app_bind_address "" "$url")" != 127.0.0.1 ]] || return 0
  if $FLAG_ALLOW_HTTP || [[ "${PIPESHUB_ALLOW_HTTP:-}" =~ ^(1|true|yes)$ ]] || [[ "$1" == "${2%/}" ]]; then
    warn "${1} is plain HTTP: passwords and sign-in tokens cross the network unencrypted."
    return 0
  fi
  die "The public URL ${1} is plain HTTP: passwords and sign-in tokens would cross the network unencrypted. Use an https:// URL with one of:
  - a reverse proxy that gets certificates for you, such as Caddy, in front of the app
  - a Cloudflare Tunnel
  - your load balancer or ingress, holding your own certificate
See https://github.com/pipeshub-ai/pipeshub-ai/blob/main/deployment/docker-compose/ADVANCED_DEPLOYMENT.md (\"Remote access and HTTPS\").
To use plain HTTP anyway (a trial on a network you trust), add --allow-http."
}

# What the bind address means for the operator, and what to set to change it.
explain_bind_address() {
  local address="$1" port="$2" public_url="$3"
  case "$address" in
    127.0.0.1|localhost|::1|"[::1]")
      info "The app listens on ${address}:${port}: only this machine can reach it (http://localhost:${port})."
      info "To serve other machines, put HTTPS in front and set FRONTEND_PUBLIC_URL (./install.sh --reconfigure),"
      info "or set APP_BIND_ADDRESS in .env (ADVANCED_DEPLOYMENT.md, \"Remote access and HTTPS\")."
      ;;
    *)
      warn "The app listens on ${address}:${port} over plain HTTP, reachable from other machines."
      warn "Docker's published ports bypass ufw and firewalld, so a host firewall does not close it."
      if [[ "$public_url" == http://* ]]; then
        warn "FRONTEND_PUBLIC_URL is plain http: passwords and sign-in tokens cross the network unencrypted."
        warn "Put HTTPS in front (Caddy or a Cloudflare Tunnel: ADVANCED_DEPLOYMENT.md, \"Remote access and HTTPS\")."
      fi
      warn "If your HTTPS proxy runs on this machine, set APP_BIND_ADDRESS=127.0.0.1 in .env so port ${port} stays local."
      ;;
  esac
}

# SEC-A-03: the block device under the daemon's volumes, which the sandbox broker caps each sandbox's writes on (the
# kernel's io.max takes a whole disk or a device-mapper device, never a partition). Blank when it cannot be found:
# the broker then runs without the cap and says so at start.
sandbox_data_device() {
  local root src majmin name kind parent
  root="$(docker info --format '{{.DockerRootDir}}' 2>/dev/null)" || return 0
  src="$(findmnt -no SOURCE --target "$root" 2>/dev/null | sed -n 1p)" || return 0
  src="${src%%\[*}"
  [[ "$src" == /dev/* ]] || return 0
  kind="$(lsblk -dno TYPE "$src" 2>/dev/null | sed -n 1p)"
  parent="$(lsblk -dno PKNAME "$src" 2>/dev/null | sed -n 1p)"
  if [[ -z "$kind" ]]; then
    # Cloud images mount / as /dev/root, a name with no device node behind it: the mount's device number finds the
    # real one, and a name the kernel cannot cap is never written.
    majmin="$(findmnt -no MAJ:MIN --target "$root" 2>/dev/null | sed -n 1p)"
    majmin="${majmin// /}"
    read -r name kind parent < <(lsblk -rno MAJ:MIN,NAME,TYPE,PKNAME 2>/dev/null |
      awk -v m="$majmin" '$1 == m { print $2, $3, $4; exit }') || return 0
    src="/dev/$name"
  fi
  case "$kind" in
    "") ;;
    part) [[ -n "$parent" ]] && printf '/dev/%s' "$parent" ;;
    *) printf '%s' "$src" ;;
  esac
  return 0
}

# ADR-OPS-06 (amended 2026-11-20): the agent harness's switch, AGENT_HARNESS_WORKER_ENABLED. On for a fresh install
# and for an upgrade whose .env does not name it: the harness runs idle until an org admin turns on Agent harness
# (Beta) in Labs, which is off by default. An .env that names it keeps its choice, so an upgrade never turns a
# disabled harness on. PIPESHUB_AGENT_HARNESS=on|off decides instead.
agent_harness_switch() { # -> true|false
  case "$(printf '%s' "${PIPESHUB_AGENT_HARNESS:-}" | tr '[:upper:]' '[:lower:]')" in
    on|true|yes|1)  echo true; return ;;
    off|false|no|0) echo false; return ;;
    "") ;;
    *) die "PIPESHUB_AGENT_HARNESS must be on or off, not '${PIPESHUB_AGENT_HARNESS}'" ;;
  esac
  local named
  named="$(env_unquoted AGENT_HARNESS_WORKER_ENABLED)"
  if [[ -n "$named" ]]; then echo "$named"; return; fi
  echo true
}

# Whether this run asks for the harness (PIPESHUB_AGENT_HARNESS=on). The switch's default, which an upgrade writes into
# .env, is not a request: an upgrade under the compatibility profile keeps running code as the release it came from did
# (ADR-OPS-07), and moves to the sandbox broker only when the operator asks for the harness or the hardened profile.
agent_harness_requested() { # -> true|false
  # Coding engines run in the harness on the sandbox broker, so asking for them asks for the broker too.
  [[ "${ENGINES_REQUESTED:-false}" == true ]] && { echo true; return; }
  case "$(printf '%s' "${PIPESHUB_AGENT_HARNESS:-}" | tr '[:upper:]' '[:lower:]')" in
    on|true|yes|1) echo true ;;
    *)             echo false ;;
  esac
}

# What the app image can run, from its label (the Dockerfile writes it; release_tooling_test.sh keeps this list equal
# to it). An image without the label predates the sandbox broker: this installer then sets it up as the upstream
# installer did (SANDBOX_MODE=docker, no broker), so a release image that is not published yet breaks nothing.
APP_IMAGE_CAPABILITIES_LABEL="ai.pipeshub.capabilities"
APP_IMAGE_CAPABILITIES_ALL="sandbox-broker,secret-key-file,agent-harness,engine-build-files,ai-mode,live-probes,gvisor-release-floor,ready-probes,external-store-tls,kafka-env-config"

# -> the label's list; "none" when the image has no label; "unknown" when neither the local copy nor the registry can
# be read (an image not pulled yet with no registry access, or no buildx): this release's own list is assumed then.
# PIPESHUB_IMAGE_CAPABILITIES names the list instead (a mirror whose labels cannot be read; "none" for an older image).
app_image_capabilities() {
  if [[ -n "${PIPESHUB_IMAGE_CAPABILITIES+set}" ]]; then printf '%s' "${PIPESHUB_IMAGE_CAPABILITIES:-none}"; return 0; fi
  if [[ "${IMAGE_SOURCE:-prebuilt}" == local ]]; then printf '%s' "$APP_IMAGE_CAPABILITIES_ALL"; return 0; fi
  local ref="${APP_IMAGE_REPO}:${IMAGE_TAG:-latest}" out
  if out="$(docker image inspect "$ref" --format "{{ index .Config.Labels \"${APP_IMAGE_CAPABILITIES_LABEL}\" }}" 2>/dev/null)"; then
    [[ -z "$out" || "$out" == "<no value>" ]] && out=none
    printf '%s' "$out"
    return 0
  fi
  if out="$(docker buildx imagetools inspect "$ref" --format '{{ json .Image }}' 2>/dev/null)"; then
    out="$(printf '%s' "$out" | grep -oE '"ai\.pipeshub\.capabilities": *"[^"]*"' | sed -n 1p | sed -E 's/.*: *"([^"]*)"$/\1/')"
    printf '%s' "${out:-none}"
    return 0
  fi
  printf unknown
}

image_can() { # args: capability capabilities -> status
  [[ "$2" == unknown || ",$2," == *",$1,"* ]]
}

# ADR-OPS-07: the security profile, PIPESHUB_HARDENED. A fresh install is hardened: nothing it has could break. An
# .env from a release without the switch keeps that release's behaviour (false, written down so it is visible) until
# the operator opts in; an .env this installer wrote before the switch existed ran the hardened defaults (its sandbox
# keys or bind address are the mark), so it stays hardened; an .env that names it keeps it. PIPESHUB_HARDENED given to
# the installer decides instead. Run before heal_regenerable_credentials, which writes those marks.
security_profile_choice() { # args: env_existed(true|false) -> true|false
  local existed="$1" named
  case "$(printf '%s' "${PIPESHUB_HARDENED_REQUESTED:-}" | tr '[:upper:]' '[:lower:]')" in
    true|on|yes|1)  echo true; return ;;
    false|off|no|0) echo false; return ;;
    "") ;;
    *) die "PIPESHUB_HARDENED must be true or false, not '${PIPESHUB_HARDENED_REQUESTED}'" ;;
  esac
  [[ "$existed" == true ]] || { echo true; return; }
  named="$(printf '%s' "$(env_unquoted PIPESHUB_HARDENED)" | tr '[:upper:]' '[:lower:]')"
  case "$named" in
    true|on|yes|1)  echo true; return ;;
    false|off|no|0) echo false; return ;;
  esac
  local mark
  for mark in SANDBOX_BROKER_COMPONENT_KEY EGRESS_PROXY_COMPONENT_KEY DOCKER_PROXY_BROKER_TOKEN APP_BIND_ADDRESS; do
    if [[ -n "$(env_unquoted "$mark")" ]]; then echo true; return; fi
  done
  echo false
}

# An upgrade on the compatibility profile offers the hardened one, default yes, when someone is there to answer. --yes
# and a non-interactive run keep the profile (it changes what refuses API clients and iframes); PIPESHUB_HARDENED=true
# ./install.sh --upgrade switches without asking, and PIPESHUB_HARDENED=false keeps it without asking.
offer_hardened_profile() { # -> status 0 to switch
  [[ -z "${PIPESHUB_HARDENED_REQUESTED:-}" ]] || return 1
  if $FLAG_YES || [[ ! -t 0 ]]; then return 1; fi
  local reply
  info "This install runs the compatibility security profile. The hardened one requires a password on every bundled"
  info "store (they are generated, and MongoDB's root user is added to its volume) and enforces the CSP; the app port"
  info "stays where it is published now (guides/HARNESS-OFF.md)."
  printf "\n  ${BOLD}Switch to the hardened security profile? [Y/n]: ${RESET}"
  read -r reply || return 1
  [[ ! "$reply" =~ ^[Nn] ]]
}

# What the profile means, said once per run where it was decided.
explain_security_profile() { # args: hardened(true|false)
  if [[ "$1" == true ]]; then
    info "Security profile: hardened (PIPESHUB_HARDENED=true): stores require credentials, a weak SECRET_KEY is replaced,"
    info "a new install binds the app port to 127.0.0.1 unless a public URL is set, the CSP is enforced (guides/HARNESS-OFF.md)."
  else
    warn "Security profile: compatibility (PIPESHUB_HARDENED=false): this install keeps the behaviour of the release it"
    warn "came from: open stores stay open, the app port stays on every interface, iframes and API clients work as before."
    warn "To adopt the hardened defaults: PIPESHUB_HARDENED=true ./install.sh --upgrade (guides/HARNESS-OFF.md)."
  fi
}

# SEC-A-04: the app's credential at the Docker API proxy, held only while the app creates sandboxes itself
# (SANDBOX_MODE=docker). On the broker it is blank, so the proxy admits the app to nothing.
sync_docker_proxy_app_token() { # args: sandbox_mode
  if [[ "$1" == docker ]]; then
    [[ -n "$(env_unquoted DOCKER_PROXY_TOKEN)" ]] && return 0
    DOCKER_PROXY_TOKEN="$(gen_secret 32)"
    persist_env_var DOCKER_PROXY_TOKEN "$DOCKER_PROXY_TOKEN"
    info "Generated DOCKER_PROXY_TOKEN in ${ENV_FILE}: the app's credential at the Docker API proxy (SEC-A-04)."
    return 0
  fi
  if [[ -n "$(env_unquoted DOCKER_PROXY_TOKEN)" ]]; then
    DOCKER_PROXY_TOKEN=""
    persist_env_var DOCKER_PROXY_TOKEN ""
    info "Cleared DOCKER_PROXY_TOKEN: on SANDBOX_MODE=${1:-(off)} the app does not reach the Docker API proxy."
  fi
}

# The Docker socket's group as the Docker API proxy sees it: the proxy joins that group instead of running as root
# (SEC-D-02). Read fresh on every run, since a host's docker group id can change; Docker Desktop's socket is root:root.
docker_socket_gid() {
  if [[ "$(uname -s)" == "Linux" && -S /var/run/docker.sock ]]; then
    stat -c %g /var/run/docker.sock
  else
    echo 0
  fi
}

# SEC-D-05 under the hardened profile: a weak SECRET_KEY moves to SECRET_KEY_PREVIOUS (still read, ADR-KEY-01) and a
# new random key takes its place. The compatibility profile keeps it with a warning: the services accept it there,
# and a release without the key ring (a rollback) can still open everything written under it.
secure_secret_key() { # args: hardened(true|false); reads and may set SECRET_KEY, SECRET_KEY_PREVIOUS
  local weak
  weak="$(weak_secret_reason "$SECRET_KEY")"
  [[ -n "$weak" ]] || return 1
  if [[ "$1" != true ]]; then
    warn "SECRET_KEY in $ENV_FILE $weak. Kept (compatibility profile); generate one with openssl rand -base64 32"
    warn "and rotate (guides/runbooks.md \"Rotating SECRET_KEY\"), or opt in: PIPESHUB_HARDENED=true ./install.sh --upgrade."
    return 1
  fi
  if [[ -n "$SECRET_KEY_PREVIOUS" ]]; then
    die "SECRET_KEY in $ENV_FILE $weak, and a rotation is already under way (SECRET_KEY_PREVIOUS is set). Finish it first (guides/runbooks.md \"Rotating SECRET_KEY\")."
  fi
  warn "SECRET_KEY in $ENV_FILE $weak. Generating a new random key; the old one is kept as SECRET_KEY_PREVIOUS so"
  warn "everything stored under it still opens. Once PipesHub is up, move your data to the new key:"
  # an install without the repository has no scripts/, and no compose files but docker-compose.yml
  local step compose="docker compose"
  [[ ! -f scripts/pipeshub-compose.sh ]] || compose="scripts/pipeshub-compose.sh"
  for step in rotate retire; do   # single quotes: the container's shell expands $MONGO_URI (unused with every store on PostgreSQL)
    warn "  ${compose} exec -w /app/backend pipeshub-ai sh -c 'node dist/modules/agent-harness/ops/rotate-secret-key-cli.js ${step} --mongo-uri \"\$MONGO_URI\" --db \"\$MONGO_DB_NAME\"'"
  done
  warn "then remove SECRET_KEY_PREVIOUS from $ENV_FILE and run ./install.sh again."
  SECRET_KEY_PREVIOUS="$SECRET_KEY"
  SECRET_KEY="$(gen_secret 32)"
  return 0
}

# Retrieve an existing value from .env (if the file exists), falling back to
# the supplied default when the key is absent or empty.  Used during
# --reconfigure to preserve secrets that were already used to initialise
# database volumes — regenerating them would break authentication.

# The PostgreSQL password rule of postgres/pg-entrypoint.sh (check_password); tests/installer_test.sh pins the two together.
pg_password_ok() {
  [[ "$1" != *[!A-Za-z0-9._~-]* ]]
}

# A key written twice counts as its last line, as Compose and `. .env` read it (a final `KEY=` is empty).
get_existing_val() {
  local key="$1" default="$2" val=""
  if [[ -f "$ENV_FILE" ]]; then
    # Read the assignments as the carry-over below reads them (env_assignments): an `export KEY=`
    # line counts, and a line inside a multi-line quoted value does not. Reading `^KEY=` alone
    # missed an exported setting, so a reconfigure wrote a "# KEY=" hint in its place, and the
    # carry-over, seeing that hint, dropped the operator's value.
    val="$(env_assignments "$ENV_FILE" | LC_ALL=C grep -E "^${key}=" | LC_ALL=C tail -n 1 | LC_ALL=C cut -d'=' -f2-)"
  fi
  printf '%s' "${val:-$default}"
}

# Read before anything rewrites .env (a reconfigure drops keys the installer does not manage); see the ARANGO_MEMORY_LIMIT warning below.
ARANGO_MEMORY_LIMIT_WAS="$(get_existing_val ARANGO_MEMORY_LIMIT "")"

# The value Compose reads for KEY from .env: its last line, unquoted. args: key [default]
env_unquoted() {
  local val
  val="$(_unquote "$(get_existing_val "$1" "")")"
  printf '%s' "${val:-${2:-}}"
}

# Given no repository, the saved one as the rest of the installer reads .env (an `export` line counts, a line inside a
# quoted value does not), before any image is checked or --reconfigure writes .env back from it. The start-up read
# above sees only `^PIPESHUB_IMAGE=` lines.
if [[ -z "$_ASKED_IMAGE" ]]; then
  PIPESHUB_IMAGE="$(env_unquoted PIPESHUB_IMAGE "")"
  APP_IMAGE_REPO="${PIPESHUB_IMAGE:-$DEFAULT_APP_IMAGE_REPO}"
fi
[[ -n "$_ASKED_MIGRATE_IMAGE" ]] || PIPESHUB_MIGRATE_IMAGE="$(env_unquoted PIPESHUB_MIGRATE_IMAGE "")"

# A saved value the installer generates or derives when there is none: one Compose reads as empty ("" or '') takes
# the default as a missing one does; any other keeps its quotes, so a rewritten .env means what it did. args: key default
existing_or_new() {
  local val
  val="$(get_existing_val "$1" "")"
  [[ -n "$(_unquote "$val")" ]] || val="$2"
  printf '%s' "$val"
}

# A value the operator typed into .env, written so that this script can source it and Compose reads the same
# value: as it is when it is plain, otherwise in single quotes, where neither expands anything. Fails, printing
# nothing, for a value that cannot be written that way: one with a quote, a $ or a backtick inside, a
# backslash between double quotes, a trailing comment, or an odd number of trailing backslashes (the last one
# escapes Compose's closing quote: "unterminated quoted value").
sourceable_env_value() {
  local v="$1"
  if [[ ${#v} -ge 2 && "$v" == \'*\' ]]; then
    v="${v:1:${#v}-2}"
    # Single quotes hold a $ or a backtick as written, for bash and Compose alike.
    local odd="${v##*[!\\]}"
    [[ "$v" != *\'* ]] && (( ${#odd} % 2 == 0 )) || return 1
    printf "'%s'" "$v"; return 0
  elif [[ ${#v} -ge 2 && "$v" == \"*\" ]]; then
    v="${v:1:${#v}-2}"
    [[ "$v" != *\\* ]] || return 1
  else
    [[ "$v" != *[[:space:]]#* ]] || return 1
    v="${v#"${v%%[![:space:]]*}"}"
    v="${v%"${v##*[![:space:]]}"}"
  fi
  [[ "$v" != *[\'\"\$\`]* ]] || return 1
  local trailing="${v##*[!\\]}"
  (( ${#trailing} % 2 == 0 )) || return 1
  if [[ "$v" =~ ^[A-Za-z0-9_.:/@%+=,-]*$ ]]; then printf '%s' "$v"; else printf "'%s'" "$v"; fi
}

# What follows KEY= in .env for a value read without its quotes, so that `. .env` and Compose read it back the same:
# a plain value as it is, anything else (a space at either end too) in single quotes, unchanged. Dies, naming the key
# and never the value, for one with a quote, $ or backtick, or an odd number of trailing backslashes (sourceable_env_value).
env_line_value() { # args: key value
  local v="$2" trailing
  if [[ "$v" =~ ^[A-Za-z0-9_.:/@%+=,-]*$ ]]; then printf '%s' "$v"; return 0; fi
  trailing="${v##*[!\\]}"
  if [[ "$v" == *[\'\"\$\`]* ]] || (( ${#trailing} % 2 != 0 )); then
    die "${1} cannot be written to ${ENV_FILE} so that Compose and the installer read it alike: it has a quote, \$, backtick or trailing backslash. Change it and run again."
  fi
  printf "'%s'" "$v"
}


# Keys the installer manages but leaves out of a rewritten .env on purpose (written only when set, or dropped):
# the rewrite does not carry them over from the old .env. A key the new .env names, even as a "# KEY=" hint,
# is the installer's too and needs no entry here.
INSTALLER_OWNED_ENV_KEYS=(
  PIPESHUB_IMAGE PIPESHUB_MIGRATE_IMAGE PIPESHUB_COMPOSE_OVERRIDES PIPESHUB_ENGINES HARNESS_ENGINE_RUNS
  PIPESHUB_APP_PINNED PIPESHUB_SANDBOX_PINNED PIPESHUB_MIGRATE_PINNED ARANGO_MEMORY_LIMIT PROJECT_NAME
)

# Settings the template writes with a fixed or empty value, or as a comment to uncomment, because neither the wizard
# nor the installer decides them. A value the old .env holds for one wins over the template's (the carry-over below).
SAVED_FIRST_ENV_KEYS=(
  NODE_ENV LOG_LEVEL LOG_MAX_SIZE LOG_MAX_FILE OMP_NUM_THREADS
  ARANGO_DB_NAME ARANGO_USERNAME NEO4J_USERNAME NEO4J_DATABASE REDIS_STREAMS_MAXLEN
  INDEXING_SPLIT_LEASE_POOLS GOVERNOR_HEAVY_PARSE_SLOTS_PER_CPU GOVERNOR_LIGHT_PARSE_SLOTS_PER_CPU
  GOVERNOR_LIGHT_PARSE_MAX GOVERNOR_INDEX_HEADROOM GOVERNOR_INDEX_MAX GOVERNOR_INDEX_HEAVY_WORKING_SET_GB
  GOVERNOR_INDEX_LIGHT_WORKING_SET_GB GOVERNOR_HEAVY_PARSE_WORKING_SET_GB
  INDEXING_UVICORN_WORKERS PARSING_UVICORN_WORKERS DOCLING_UVICORN_WORKERS QUERY_UVICORN_WORKERS
  LOCAL_DOCLING_PARSE_WORKERS PDF_OCR_DETECTION_WORKERS
  PIPESHUB_AGENT_TRANSPORT PIPESHUB_AGENT_MAX_TURN_OUTPUT_CHARS PIPESHUB_AGENT_MAX_TURNS
  PIPESHUB_AGENT_MAX_TURNS_DEEP_RESEARCH PIPESHUB_ACCESSIBLE_RECORDS_CACHE PIPESHUB_ACCESSIBLE_RECORDS_CACHE_TTL
  PIPESHUB_SIGNED_URL_CACHE_SECONDS
  SLACK_SIGNING_SECRET BOT_TOKEN AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_DEFAULT_REGION OPIK_API_KEY OPIK_WORKSPACE
)

# Render an optional knob for .env: the operator's value when one is set,
# otherwise a commented hint. .env is rewritten from scratch whenever the wizard
# runs, so a knob documented only in env.template is invisible after a fresh
# install and is dropped by --reconfigure. Callers must pass a value already
# resolved by get_existing_val -- .env is being truncated by the time the
# here-document that calls this is expanded.
# Memory the sibling containers (graph DB, vector DB, Mongo, broker) plus the
# host OS need alongside the app. Sized from what those services actually use
# at rest -- Neo4j dominates at 1.5-2 GB -- not from their compose limits,
# which are ceilings none of them reach simultaneously.
_SIBLING_MEMORY_RESERVE_MB=4096
# Never derive below this: it is the historical default, and the governor's
# ceilings need somewhere to grow into.
_APP_MEMORY_FLOOR_MB=6144
# Past this the app stops converting RAM into throughput -- the ceilings are
# CPU-derived and the extra only widens buffers nothing fills.
_APP_MEMORY_CAP_MB=32768
# Swap headroom kept above the memory limit, matching the shipped 10G/16G
# pair. Lets the kernel page out an idle co-located service instead of
# OOM-killing the container.
_APP_SWAP_HEADROOM_MB=6144

# A setting as the launch will read it, for code that runs before .env is written and sourced over the shell's
# variables: the saved .env's value (the wizard keeps it), else the PIPESHUB_ENV_EXTRA file's (appended to a new .env,
# and refused there for a key the installer writes), else the shell's.
# A key written with no value (KEY=) is set to empty there and wins as such: the caller applies its own default.
launch_env_val() {
  local line
  if [[ -n "${ENV_FILE:-}" ]] && _saved_env_has "$1"; then
    _unquote "$(_saved_env_val "$1")"
    return 0
  fi
  if [[ -n "${PIPESHUB_ENV_EXTRA:-}" && -f "$PIPESHUB_ENV_EXTRA" ]]; then
    # Through env_assignments: a line inside a multi-line quoted value is part of that value, not a setting.
    line="$(env_assignments "$PIPESHUB_ENV_EXTRA" | LC_ALL=C grep -E "^$1=" | LC_ALL=C tail -1 || true)"
    if [[ -n "$line" ]]; then
      _unquote "${line#*=}"
      return 0
    fi
  fi
  printf '%s' "${!1:-}"
}

# The bundled local model server's memory limit in MB when it runs on this host (profile local-ai, as opt_in_profiles
# decides), else 0. It keeps its weights in memory with no swap, so none of it is the app's. A limit of 0 (none) still
# holds the model's resident size; a size Compose cannot read counts as the default, which apply_ai_mode then refuses.
local_llm_memory_mb() {
  if [[ "$(ai_mode_floor)" != cpu ]] || ! ai_mode_uses_bundled_server; then echo 0; return 0; fi
  local limit model mb
  limit="$(launch_env_val LOCAL_LLM_MEMORY_LIMIT)"; limit="${limit:-12G}"
  model="$(launch_env_val LOCAL_LLM_MODEL_FILE)"; model="${model:-gemma-4-E4B_q4_0-it.gguf}"
  mb="$(_parse_mem_mb "$limit")" || mb="$(_parse_mem_mb 12G)"
  (( mb > 0 )) || mb="$(local_llm_resident_mb "$model")"
  echo "$mb"
}

# Refuse a local model memory limit the server cannot run under (args: limit model_file). No swap: a limit below what
# the server holds restarts it in a loop, and a host smaller than the limit takes memory from the other services or
# kills them. A size this cannot read is refused, so the floor always holds. 0 is no limit, and passes.
check_local_llm_memory_limit() {
  local limit_mb floor_mb
  floor_mb="$(local_llm_resident_mb "$2")"
  limit_mb="$(_parse_mem_mb "$1")" || die "LOCAL_LLM_MEMORY_LIMIT ($1) is not a size Compose reads (a number, then \
optionally b, k, m, g, t or p, with or without i and b, such as 12G or 12GiB). Fix it in .env or unset it (default 12G)."
  [[ "$limit_mb" == 0 ]] && return 0
  (( limit_mb >= floor_mb )) || die "LOCAL_LLM_MEMORY_LIMIT ($1) is below the ${floor_mb} MB $2 holds in memory (it \
gets no swap). Raise it in .env, or unset it (default 12G) for the default model."
  (( ${TOTAL_RAM_MB:-0} == 0 || TOTAL_RAM_MB >= limit_mb )) || die "This machine has ${TOTAL_RAM_MB} MB of RAM, less \
than the local model's LOCAL_LLM_MEMORY_LIMIT ($1), which it keeps in memory with no swap. Use a larger machine, \
or run the model on its own machine (deployment/model-server, --model-url)."
}

# Largest APP_MEMORY_LIMIT this machine can give the app container, in MB.
# Echoes nothing when the available memory cannot be determined, so the caller
# falls back to the compose default rather than guessing.
recommended_app_memory_mb() {
  local available_mb=0 derived llm_mb
  # On Docker Desktop the VM is the real ceiling, not host RAM: the host may
  # have 64 GB while the VM is capped at 8.
  if $IS_MACOS || $IS_WINDOWS; then
    available_mb="$(docker_vm_mem_mb)"
  fi
  if (( available_mb <= 0 )); then
    available_mb="${TOTAL_RAM_MB:-0}"
  fi
  (( available_mb > 0 )) || return 0

  llm_mb="$(local_llm_memory_mb)"
  derived=$(( available_mb - _SIBLING_MEMORY_RESERVE_MB - llm_mb ))
  if (( derived < _APP_MEMORY_FLOOR_MB )); then
    # Without the local model the floor is the historical default and says nothing; with it the limits add up to more
    # than the machine has, and the kernel kills one of them under load.
    (( llm_mb > 0 )) && warn "This machine has ${available_mb} MB of memory, less than the $(( _APP_MEMORY_FLOOR_MB \
+ _SIBLING_MEMORY_RESERVE_MB + llm_mb )) MB the app (at least ${_APP_MEMORY_FLOOR_MB} MB), the local model \
(${llm_mb} MB, LOCAL_LLM_MEMORY_LIMIT) and the datastores (${_SIBLING_MEMORY_RESERVE_MB} MB) need together. Use a larger \
machine, or run the model on its own machine (deployment/model-server, --model-url)." >&2
    derived=$_APP_MEMORY_FLOOR_MB
  fi
  (( derived > _APP_MEMORY_CAP_MB )) && derived=$_APP_MEMORY_CAP_MB
  # Whole gigabytes: the value goes into .env for humans to read and edit.
  echo $(( derived / 1024 * 1024 ))
}

# Whole MiB in a size as Compose reads it (go-units RAMInBytes): a decimal number (a fraction or exponent allowed), an
# optional space, then optionally b, or k, m, g, t or p followed by nothing, b or ib, in any case; binary multiples; a
# bare number is bytes. 0 means no limit and prints 0; any other size under 1 MiB prints 1. Status 1 for anything
# Compose refuses: no number, a negative one, another suffix, or more bytes than fit in 64 bits.
# shortcut: hexadecimal floats (0x1p4g), which Go also parses, are refused; nobody writes a memory size so.
_parse_mem_mb() {
  local v="$1" num sfx mul
  [[ "$v" == *[0-9.\ ]* ]] || return 1
  sfx="${v##*[0-9. ]}"
  num="${v%"$sfx"}"
  [[ "$num" == *" " ]] && num="${num% }"
  [[ "$num" =~ ^[+-]?([0-9]+\.?[0-9]*|\.[0-9]+)([eE][+-]?[0-9]+)?$ ]] || return 1
  sfx="$(printf '%s' "$sfx" | tr 'A-Z' 'a-z')"
  case "$sfx" in
    ""|b) mul=1 ;;
    k|kb|kib) mul=1024 ;;
    m|mb|mib) mul=1048576 ;;
    g|gb|gib) mul=1073741824 ;;
    t|tb|tib) mul=1099511627776 ;;
    p|pb|pib) mul=1125899906842624 ;;
    *) return 1 ;;
  esac
  awk -v n="$num" -v m="$mul" 'BEGIN {
    b = n * m
    if (b < 0 || b > 9223372036854775808) exit 1
    b = int(b); mib = int(b / 1048576)
    if (mib == 0 && b > 0) mib = 1
    printf "%.0f\n", mib
  }'
}

optional_env_line() {
  local key="$1" val="$2" hint="$3"
  if [[ -n "$val" ]]; then
    printf '%s=%s' "$key" "$val"
  else
    printf '# %s=%s' "$key" "$hint"
  fi
}

# Whether an address may serve a Private AI mode's model to another machine: RFC 1918, carrier-grade NAT (100.64/10)
# or IPv6 unique-local (fc00::/7), written plainly (IPv4 as four decimal numbers without leading zeros, no IPv6 zone).
# Loopback and link-local cannot be reached from another machine, a cloud metadata address never serves a model, and
# anything public would leave the network. install.sh and model-server/install-model-server.sh hold the same copy.
private_model_address() {
  python3 -I -c '
import ipaddress, re, sys
text = sys.argv[1]
try:
    ip = ipaddress.ip_address(text)
except ValueError:
    sys.exit(1)
if ip.version == 4 and not re.fullmatch(r"(0|[1-9][0-9]{0,2})(\.(0|[1-9][0-9]{0,2})){3}", text):
    sys.exit(1)
if ip.version == 6:
    if getattr(ip, "scope_id", None):
        sys.exit(1)
    ip = ip.ipv4_mapped or ip
private = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "100.64.0.0/10", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")]
metadata = {ipaddress.ip_address(a) for a in ("100.100.100.200", "fd00:ec2::254")}
sys.exit(0 if ip not in metadata and any(ip.version == n.version and ip in n for n in private) else 1)
' "$1" 2>/dev/null
}

# Whether group $1 may read the model server's key: this user is in it, no other account is (as a member or by its
# primary group), and it is no common group. A group that cannot be looked up counts as shared.
# shortcut: accounts a directory service does not list (getent passwd) are not seen; ask for sudo if that matters.
group_is_only_mine() {
  local gid="$1" me line m accounts
  me="$(id -un)" || return 1
  [[ " $(id -G) " == *" ${gid} "* ]] || return 1
  line="$(getent group "$gid" 2>/dev/null)" || return 1
  case "${line%%:*}" in ""|users|staff|wheel|admin|adm|sudo|docker|everyone) return 1 ;; esac
  for m in $(printf '%s' "${line##*:}" | tr ',' ' '); do [[ "$m" == "$me" ]] || return 1; done
  accounts="$(getent passwd 2>/dev/null)" || return 1
  printf '%s\n' "$accounts" | awk -F: -v g="$gid" -v me="$me" '$4 == g && $1 != me { o = 1 } END { exit !o }' && return 1
  return 0
}

# Every address a host name resolves to here, one per line (nothing when it does not resolve).
resolve_model_host() {
  if command -v getent >/dev/null 2>&1; then getent ahosts "$1" 2>/dev/null | awk '{print $1}' | sort -u
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c 'import socket,sys
try: print("\n".join(sorted({a[4][0] for a in socket.getaddrinfo(sys.argv[1], None)})))
except OSError: pass' "$1"
  fi
}

# Why the model server URL is refused (printed), or nothing (status 0). URL parsers disagree on user info, backslashes,
# percent-encoding and numbers not written as four plain decimals, so those are refused; the host is then read with
# python3's urllib.parse. A name is resolved here, and every address it has must be private. The app checks the address
# again whenever it connects; this catches a wrong URL before anything is written.
model_url_refusal() {
  local url="$1" host addrs a
  host="$(python3 -I -c '
import re, sys
from urllib.parse import urlsplit
def refuse(why):
    print(why)
    sys.exit(1)
url = sys.argv[1]
if not re.fullmatch(r"[\x21-\x7e]+", url) or "\\" in url or "@" in url:
    refuse("it may hold only printable ASCII, with no space, backslash or @ (no user name or password)")
authority = re.match(r"(?i)https?://([^/?#]*)", url)
if authority is None:
    refuse("it must start with http:// or https://")
if not authority.group(1) or "%" in authority.group(1):
    refuse("its host must be written out, with no percent-encoding or zone")
try:
    parts = urlsplit(url)
    host = parts.hostname or ""
    parts.port
except ValueError:
    refuse("its host or port does not parse")
host = host[:-1] if host.endswith(".") else host
if ":" not in host:
    if re.fullmatch(r"0x[0-9a-f]*|[0-9]+", host.split(".")[-1]) \
            and not re.fullmatch(r"(0|[1-9][0-9]{0,2})(\.(0|[1-9][0-9]{0,2})){3}", host):
        refuse("write its address as four decimal numbers without leading zeros")
    if not re.fullmatch(r"[a-z0-9_-]+(\.[a-z0-9_-]+)*", host):
        refuse("it names no valid host")
print(host)
' "$url" 2>/dev/null)" || { echo "${host:-it could not be checked: python3 is needed on this host}"; return 1; }
  if [[ "$host" == *:* || "$host" =~ ^[0-9.]+$ ]]; then
    addrs="$host"
  else
    addrs="$(resolve_model_host "$host")"
    [[ -n "$addrs" ]] || { echo "${host} does not resolve on this host, so its address cannot be checked; use its private IP"; return 1; }
  fi
  for a in $addrs; do
    private_model_address "$a" || { echo "${host} is not on a private network (${a}); the model server must be reached on a private address"; return 1; }
  done
  return 0
}

# Whether a value can be saved in .env as written. The installer sources .env with Bash and Compose reads it as an env
# file; unquoted, both read these characters literally. No quoting reads the same in both (Compose escapes a quote
# inside single quotes, Bash cannot; Compose interpolates $ unquoted and in double quotes), so any other is refused.
ENV_STORABLE_HINT="it holds a character that cannot be saved in .env as written (only letters, digits and . _ : / ? = % + , @ [ ] - are read the same by this installer and by Compose)"
env_value_storable() { local re='^[][A-Za-z0-9._:/?=%+,@-]*$'; [[ "$1" =~ $re ]]; }

# Creating the first organisation needs this token, so nobody else can claim a new instance. `ensure` saves one in
# .env before the app starts (an exported PIPESHUB_SETUP_TOKEN wins over a new one) and refuses one the app would
# refuse; `show` prints it at the end while there is no organisation yet. The app trims the value, so it is trimmed here.
# Taken now: sourcing .env later overwrites the exported value with the file's, blank line included.
SETUP_TOKEN_EXPORTED="${PIPESHUB_SETUP_TOKEN:-}"
# A token without the bytes 0x09 to 0x0D and 0x20 at its ends: what the app, the chart and bootstrap-first-run.sh
# strip, and nothing else, whatever the locale.
setup_token_strip() { # args: token
  local LC_ALL=C value="$1" blank=$' \t\n\v\f\r'
  value="${value#"${value%%[!$blank]*}"}"
  printf '%s' "${value%"${value##*[!$blank]}"}"
}
# Why a stripped token is not one (16 to 256 printable ASCII characters, as the app has it); empty if it is.
setup_token_fault() { # args: token
  local LC_ALL=C other='[! -~]'
  if [[ "$1" == *[[:cntrl:]]* ]]; then
    echo "holds a control character (a tab or line break, for example), which a setup token may not"
  elif [[ "$1" == *$other* ]]; then
    echo "holds a character outside ASCII (an accented letter, a non-breaking space or a byte order mark, for example), which a setup token may not"
  elif (( ${#1} < 16 )); then
    echo "is shorter than 16 characters"
  elif (( ${#1} > 256 )); then
    echo "is longer than 256 characters"
  fi
}
setup_token() { # args: ensure|show
  local value saved answer fault exported
  saved="$(setup_token_strip "$(env_unquoted PIPESHUB_SETUP_TOKEN)")"
  if [[ "$1" == ensure ]]; then
    value="${saved:-${SETUP_TOKEN_EXPORTED:-${PIPESHUB_SETUP_TOKEN:-}}}"
    value="$(setup_token_strip "$value")"
    [[ -n "$value" ]] || value="$(gen_secret 16)"
    fault="$(setup_token_fault "$value")"
    [[ -z "$fault" ]] \
      || die "PIPESHUB_SETUP_TOKEN${saved:+ in ${ENV_FILE}} ${fault}. Set another (openssl rand -hex 16), or unset it and leave the .env line empty to have one generated."
    if [[ -n "$saved" ]]; then
      exported="$(setup_token_strip "${SETUP_TOKEN_EXPORTED:-}")"
      [[ -z "$exported" || "$exported" == "$saved" ]] \
        || info "An exported PIPESHUB_SETUP_TOKEN is ignored: the one saved in ${ENV_FILE} is kept (edit that line to change it)."
      return 0
    fi
    env_value_storable "$value" || die "PIPESHUB_SETUP_TOKEN: ${ENV_STORABLE_HINT}"
    persist_env_var PIPESHUB_SETUP_TOKEN "$value"
    return 0
  fi
  [[ -n "$saved" ]] || return 0
  # Only an instance that answers that it has an organisation is known not to need it.
  # Read into a variable first: a pipe into `grep -q` can fail under pipefail although the answer matched.
  answer="$(compose_app_exec curl -sf http://localhost:3000/api/v1/org/exists 2>/dev/null)" || answer=""
  if [[ "$answer" == *'"exists":true'* ]]; then
    return 0
  fi
  printf "\n  ${BOLD}Setup token${RESET} (asked for when you create the first account)\n"
  printf "  ${DIM}%s${RESET}\n" "$(printf '─%.0s' {1..53})"
  printf "  %s\n" "$saved"
  printf "  ${DIM}Also saved as PIPESHUB_SETUP_TOKEN in %s${RESET}\n" "$ENV_FILE"
}

# The bundled server's key file, as Compose mounts it: LOCAL_LLM_API_KEY_FILE, read from this directory (the project's)
# when relative.
local_llm_key_file() {
  local f="${LOCAL_LLM_API_KEY_FILE:-./local-ai/api-key}"
  [[ "$f" == /* ]] || f="${SCRIPT_DIR}/${f#./}"
  printf '%s' "$f"
}
# What the bundled server's key file held when its container was last removed to be created again (cksum).
LOCAL_LLM_KEY_STARTED="${SCRIPT_DIR}/local-ai/.key-started"

# Whether this install runs its own model server (profile local-ai) rather than one on another machine.
ai_mode_uses_bundled_server() {
  local url="$CLI_MODEL_URL"
  # The saved URL is compared as apply_ai_mode reads it (no trailing slash); an explicit --model-url is taken as given.
  [[ -z "$url" && -z "$CLI_AI_MODE" ]] && url="$(_unquote "$(_saved_env_val PIPESHUB_LOCAL_LLM_URL)")" && url="${url%/}"
  [[ -z "$url" || "$url" == "http://local-llm:8080/v1" ]]
}

# docker-compose.postgres-only.yml removes the sandbox broker (it reads its component document from Redis or etcd): code runs
# go through the Docker API proxy (SANDBOX_MODE=docker), hardened or not.
pg_only_override() { [[ "${PIPESHUB_COMPOSE_OVERRIDES:-}" == *docker-compose.postgres-only.yml* ]]; }

# Overrides under which the sandbox broker cannot run: PostgreSQL alone (above), and an external Redis, which the
# broker's egress proxy has no route to and whose bundled service it starts after. Code then stays on SANDBOX_MODE=docker.
no_broker_override() { pg_only_override || [[ "${PIPESHUB_COMPOSE_OVERRIDES:-}" == *docker-compose.external-redis.yml* ]]; }

# A store on the operator's own server (docker-compose.external-<store>.yml): the bundled one does not run, so none of
# the installer's maintenance of it, even with its old volume still there.
external_store_override() { [[ "${PIPESHUB_COMPOSE_OVERRIDES:-}" == *"docker-compose.external-$1.yml"* ]]; } # args: store

# Documents and graph on PostgreSQL, vectors on Qdrant, key-value store and broker on Redis: what a new install runs unless
# it asks for MongoDB and a graph server (PIPESHUB_STORES=classic). The one-line installer downloads the files named here
# (store_override_files), so a folder it filled from an earlier release lacks them.
PG_STORES_OVERRIDES="docker-compose.postgres-docstore.yml:docker-compose.postgres-graph.yml"
pg_stores_files_here() {
  local f
  for f in ${PG_STORES_OVERRIDES//:/ }; do [[ -f "${SCRIPT_DIR}/$f" ]] || return 1; done
}
# Why a new install here cannot start on PostgreSQL; fails when it can.
pg_stores_blocked() {
  if [[ -n "$OFFLINE_BUNDLE" ]]; then
    echo "needs the PostgreSQL and migration images, which the offline bundle does not carry."
  elif ! pg_stores_files_here; then
    echo "needs ${PG_STORES_OVERRIDES//:/ and } beside install.sh: install a release that ships them, or run the installer from a repository checkout."
  elif volume_exists "${PROJECT_NAME}_mongodb_data" || volume_exists "${PROJECT_NAME}_neo4j_data" || volume_exists "${PROJECT_NAME}_arango_data"; then
    echo "would start on an empty PostgreSQL beside the MongoDB or graph data volumes of project ${PROJECT_NAME}, which it does not read. Remove those volumes (./install.sh --uninstall) or install under another PIPESHUB_PROJECT."
  else
    return 1
  fi
}
# Decide whether to refresh the prebuilt image from the registry before starting.
# Pure decision (no side effects) so it is unit-testable in isolation.
# `docker compose up -d` only pulls an image that is ABSENT locally, so a cached
# :latest is reused forever — that is how a host ends up on a weeks-old build.
# Refreshing by default fixes that, with deliberate opt-outs for the cases where
# someone wants their current/specific image instead.
should_pull_image() { # args: use_build flag_no_pull env_no_pull -> "true"|"false"
  local use_build="$1" flag_no_pull="$2" env_no_pull="$3"
  # Local build owns the image; nothing to pull.
  [[ "$use_build" == true ]] && { echo false; return; }
  # Explicit opt-out: keep a known-good/old cached image, or air-gapped host.
  [[ "$flag_no_pull" == true ]] && { echo false; return; }
  case "$env_no_pull" in 1|true|yes) echo false; return ;; esac
  echo true
}
# The migration job's image. Releases tag it as the app's, so one IMAGE_TAG names both images of a release.
DEFAULT_MIGRATE_IMAGE_REPO="pipeshubai/pipeshub-migrate"
migrate_image() { printf '%s:%s' "${PIPESHUB_MIGRATE_IMAGE:-$DEFAULT_MIGRATE_IMAGE_REPO}" "${IMAGE_TAG:-latest}"; }
# Whether the release IMAGE_TAG names comes with the migration image; releases before 2.0 do not. An image the operator
# names, or one on this host, is enough. When the registry cannot be asked the answer is yes: the pull then says what is
# wrong before anything starts, while a wrong no would put the data on the older stores for good.
release_has_migrate_image() {
  local out
  [[ -z "${PIPESHUB_MIGRATE_IMAGE:-}" ]] || return 0
  # Another repository's app has a migration image of its own, which the default name is not.
  [[ "$APP_IMAGE_REPO" == "$DEFAULT_APP_IMAGE_REPO" ]] || return 1
  docker image inspect "$(migrate_image)" >/dev/null 2>&1 && return 0
  [[ "$(should_pull_image false "$FLAG_NO_PULL" "${PIPESHUB_NO_PULL:-}")" == true ]] || return 1
  out="$(docker manifest inspect "$(migrate_image)" 2>&1 >/dev/null)" && return 0
  # Docker Hub's words for a tag, and for a repository, that does not exist.
  ! grep -qiE 'no such manifest|manifest unknown|requested access to the resource is denied' <<<"$out"
}
# What Compose hands the app (or another service) for KEY (an environment name, or image) once every file is read: a later override
# wins over an earlier one. Nothing when Compose cannot say. Before .env is written (a new install) nothing has the passwords
# the files require nor the profiles that start their services, so the files are read with a stand-in for each the caller has not set, and every profile on.
app_service_config() { # args: key [service]
  local -a options=() required=()
  local name
  if [[ -f "$ENV_FILE" ]]; then options=(--env-file "$ENV_FILE")
  else
    options=(--profile '*')
    while IFS= read -r name; do [[ -n "$(printenv "$name")" ]] || required+=("${name}=unset"); done < <(
      for name in "${COMPOSE_FILES[@]}"; do [[ "$name" == -f ]] || cat "$name" 2>/dev/null; done \
        | grep -oE '\$\{[A-Za-z_][A-Za-z0-9_]*:?\?' | grep -oE '[A-Za-z_][A-Za-z0-9_]*' | sort -u)
  fi
  env ${required[@]+"${required[@]}"} docker compose "${COMPOSE_FILES[@]}" -p "${PROJECT_NAME:-pipeshub-ai}" "${options[@]}" config 2>/dev/null | awk -v key="$1:" -v svc="${2:-pipeshub-ai}:" '
    /^  [^ ]/ { app = ($1 == svc) }
    app && $1 == key && !found { found = 1; sub(/^[^:]*: */, ""); gsub(/"/, ""); print }' || true
}
# Overrides that already say where documents or the graph live: the installer then adds no store override of its own, or a
# later file's DATA_STORE would name a graph server the PostgreSQL graph override removed.
store_layout_override() {
  case "${PIPESHUB_COMPOSE_OVERRIDES:-}" in
    *docker-compose.postgres-only.yml*|*docker-compose.postgres-docstore.yml*|*docker-compose.postgres-graph.yml*) return 0 ;;
    *docker-compose.docstore-shadow.yml*|*docker-compose.external-mongodb.yml*|*docker-compose.external-neo4j.yml*) return 0 ;;
  esac
  override_sets_store
}
# Whether a file in the list other than the PostgreSQL store overrides shipped here sets DATA_STORE or DOC_STORE as an entry of its own (a
# file of the operator's, for one): a block entry (- KEY=v, KEY: v) or one in a flow map or list ({KEY: v}, [KEY=v]), quoted
# or not. A reference to the variable sets nothing, and one read from an env_file is not seen.
override_sets_store() { # args: [DATA_STORE|DOC_STORE] (either by default)
  local f key="${1:-DATA_STORE|DOC_STORE}"
  local -a list=()
  IFS=':' read -r -a list <<< "${PIPESHUB_COMPOSE_OVERRIDES:-}"
  for f in ${list[@]+"${list[@]}"}; do
    case "${f##*/}" in docker-compose.postgres-docstore.yml|docker-compose.postgres-graph.yml|docker-compose.postgres-only.yml|docker-compose.postgres-only.parsing.yml) continue ;; esac
    [[ -n "$f" && -f "$f" ]] || continue
    grep -Eq '(^[[:space:]]*(-[[:space:]]*)?|(^|[^$])[{[,][[:space:]]*)["'"'"']?('"$key"')["'"'"']?[[:space:]]*[:=]' "$f" && return 0
  done
  return 1
}
# Where the files this run hands Compose put documents and the graph: postgres (both on PostgreSQL), classic (MongoDB and a graph server,
# bundled or the operator's) or other (one of them on PostgreSQL, or the shadow docstore). A file that sets them itself is
# judged by what Compose hands the app once every file is read; unknown when Compose cannot say.
store_layout() {
  local docs graph i files=""
  # Judged as the override list is: with engines, a file can also come from the COMPOSE_FILE saved in .env.
  for ((i = 1; i < ${#COMPOSE_FILES[@]}; i += 2)); do
    [[ "${COMPOSE_FILES[i]}" -ef "${BASE_COMPOSE_FILES[1]}" ]] || files+="${files:+:}${COMPOSE_FILES[i]}"
  done
  local PIPESHUB_COMPOSE_OVERRIDES="$files"
  if [[ "${PIPESHUB_COMPOSE_OVERRIDES:-}" == *docker-compose.docstore-shadow.yml* ]]; then echo other
  elif override_sets_store; then
    docs="$(app_service_config DOC_STORE)" graph="$(app_service_config DATA_STORE)"
    if [[ -z "$docs" || -z "$graph" ]]; then echo unknown
    elif [[ "$docs" == postgres && "$graph" == postgres ]]; then echo postgres
    elif [[ "$docs" == mongo && ( "$graph" == neo4j || "$graph" == arangodb ) ]]; then echo classic
    else echo other; fi
  elif pg_only_override || { pg_graph_override && pg_docstore_override; }; then echo postgres
  elif pg_graph_override || pg_docstore_override; then echo other
  else echo classic; fi
}
pg_graph_override() { pg_only_override || [[ "${PIPESHUB_COMPOSE_OVERRIDES:-}" == *docker-compose.postgres-graph.yml* ]]; }
pg_docstore_override() { pg_only_override || [[ "${PIPESHUB_COMPOSE_OVERRIDES:-}" == *docker-compose.postgres-docstore.yml* ]]; }
# The document store as the app gets it, named with the override that put it on PostgreSQL; by the file names when Compose cannot say.
docs_store_shown() {
  local docs
  docs="$(app_service_config DOC_STORE)"
  [[ -n "$docs" ]] || { pg_docstore_override && docs=postgres || docs=mongo; }
  case "$docs" in
    mongo) echo mongodb ;;
    postgres)
      if pg_only_override; then echo "postgres (docker-compose.postgres-only.yml)"
      elif pg_docstore_override; then echo "postgres (docker-compose.postgres-docstore.yml)"
      else echo postgres; fi ;;
    *) echo "$docs" ;;
  esac
}
runs_migration_job() { pg_docstore_override || [[ ",${COMPOSE_PROFILES:-}," == *",postgres-migrate,"* ]]; }

# Said on every launch while a store is on the operator's server and its bundled volume is still here: nothing is copied.
# Not only in the run that moves it: .env naming the file is no sign of an earlier launch (--print-env-only saves it and
# launches nothing, --stop leaves no container to ask). Removing the volume ends it.
warn_moved_stores() {
  local pair store volume
  for pair in mongodb:mongodb_data redis:redis_data qdrant:qdrant_storage neo4j:neo4j_data; do
    store="${pair%%:*}" volume="${PROJECT_NAME}_${pair#*:}"
    external_store_override "$store" && volume_exists "$volume" || continue
    warn "${store} is on your server; the bundled data is still in the volume ${volume}, and none of it was copied. This note ends when you delete that old data, once you are sure you no longer need it: docker compose -p ${PROJECT_NAME} rm -sf ${store} && docker volume rm ${volume}"
    [[ "$store" != mongodb ]] \
      || warn "Accounts are in MongoDB: if PipesHub comes up empty, the first account created on it is its administrator. Creating it asks for PIPESHUB_SETUP_TOKEN, except on releases 1.3.0 and earlier, where anyone who reaches the sign-up page can."
  done
}

# The opt-in PostgreSQL profiles are not derived from a selector: keep the ones already set (in the shell or in the saved .env), and
# postgres and postgres-migrate whenever the document-store override is in use, since it depends on services of both. The backup
# service has the postgres profile, so its override turns it on too: the server would archive with nothing taking backups.
# postgres-metrics is on wherever PostgreSQL runs (the postgres profile, or either PostgreSQL override) unless PIPESHUB_PG_METRICS=off.
opt_in_profiles() {
  local o have="${COMPOSE_PROFILES:-},$(_unquote "$(_saved_env_val COMPOSE_PROFILES)")"
  for o in postgres postgres-migrate; do
    if [[ ",${have}," == *",${o},"* || "${PIPESHUB_COMPOSE_OVERRIDES:-}" == *docker-compose.postgres-docstore.yml* \
       || ( "$o" == postgres && "${PIPESHUB_COMPOSE_OVERRIDES:-}" == *docker-compose.postgres-backup.yml* ) ]]; then
      echo "$o"
    fi
  done
  # The bundled local model server runs while the install is held to cpu (--ai-mode cpu).
  if [[ "$(ai_mode_floor)" == cpu ]] && ai_mode_uses_bundled_server; then echo "local-ai"; fi
  # The edge collector's Compose profile: its one switch is OTEL_COLLECTOR_ENABLED=1.
  if [[ "${OTEL_CHOICE:-$(env_unquoted OTEL_COLLECTOR_ENABLED)}" == 1 ]]; then echo otel; fi
  [[ "${PG_METRICS_CHOICE:-}" == off ]] && return 0
  if [[ ",${have}," == *,postgres,* || ",${have}," == *,postgres-metrics,* \
     || "${PIPESHUB_COMPOSE_OVERRIDES:-}" == *docker-compose.postgres-docstore.yml* \
     || "${PIPESHUB_COMPOSE_OVERRIDES:-}" == *docker-compose.postgres-only.yml* ]]; then
    echo postgres-metrics
  fi
}

# The AI mode the install is held to (blank: none, the admin's choice): this run's --ai-mode, else the one saved in .env.
# Read from the flag, not PIPESHUB_AI_MODE: the saved .env is loaded over the shell's variables.
ai_mode_floor() {
  case "$CLI_AI_MODE" in
    "") _unquote "$(_saved_env_val PIPESHUB_AI_MODE)" ;;
    cloud) ;;
    *) printf '%s' "$CLI_AI_MODE" ;;
  esac
}

# --model-url is checked before anything is written.
if [[ -n "$CLI_MODEL_URL" || -n "$CLI_MODEL_KEY_FILE" ]]; then
  case "$CLI_AI_MODE" in cpu|gpu_small|gpu_large) ;; *) die "--model-url needs --ai-mode cpu, gpu_small or gpu_large" ;; esac
  [[ -n "$CLI_MODEL_URL" ]] || die "--model-key-file needs --model-url"
  [[ -n "$CLI_MODEL_KEY_FILE" ]] || die "--model-url needs --model-key-file (the key install-model-server.sh wrote)"
  [[ -r "$CLI_MODEL_KEY_FILE" && -s "$CLI_MODEL_KEY_FILE" ]] || die "cannot read the model key file ${CLI_MODEL_KEY_FILE}"
  CLI_MODEL_KEY_FILE="$(cd "$(dirname "$CLI_MODEL_KEY_FILE")" && pwd)/$(basename "$CLI_MODEL_KEY_FILE")"
  _refusal="$(model_url_refusal "$CLI_MODEL_URL")" || die "refusing --model-url ${CLI_MODEL_URL}: ${_refusal}"
  env_value_storable "$CLI_MODEL_URL" || die "refusing --model-url ${CLI_MODEL_URL}: ${ENV_STORABLE_HINT}"
  # The app sends the file's first line, as the key the server reads from its own copy. Read once: the value checked
  # here is the one saved, whatever happens to the file meanwhile.
  CLI_MODEL_KEY="$(head -n 1 "$CLI_MODEL_KEY_FILE" | tr -d '\r\n')"
  [[ -n "$CLI_MODEL_KEY" ]] || die "refusing ${CLI_MODEL_KEY_FILE}: it holds no key on its first line, which is the key the app sends"
  env_value_storable "$CLI_MODEL_KEY" || die "refusing the key in ${CLI_MODEL_KEY_FILE}: ${ENV_STORABLE_HINT}"
fi

# Write the AI mode's settings to .env (--ai-mode). cpu also gets the bundled model server: its key (only the app and
# the server hold it), its size, and its weights, which are downloaded and checked against their pinned checksum.
# The local model server's own user and group: not a login user's, so no user's `pkill` can stop it.
LOCAL_LLM_SERVER_UID=10001
# The bundled server's weights and both slots' KV cache, held in memory (it gets no swap). Measured for Gemma 4 E4B
# Q4_0 with 2 x 8K slots, both near full: 5.6 GiB of anonymous memory.
LOCAL_LLM_RESIDENT_MB=6144
# -> the MB the bundled server holds for this model file. The 26B weights alone are 14,439,363,584 bytes (13,771 MiB).
# shortcut: the 26B floor is its weights plus 2.6 GiB for the KV cache and buffers, not measured; measure it as E4B's was.
local_llm_resident_mb() {
  case "$1" in
    gemma-4-26B_q4_0-it.gguf) echo 16384 ;;
    *) echo "$LOCAL_LLM_RESIDENT_MB" ;;
  esac
}

# The CPU embedder (OpenVINO int8 weights, a 384-token window, the cores the same-host model server and the reranker
# leave, at least 2), for a new install only: one with no .env yet, as the security profile reads it. The runtime
# decides the stored vectors' precision, so changing it on an existing install means re-indexing; an existing install
# is never switched here. The embedding server also never runs more threads than its container's CPUs.
cpu_embedder_for_new_install() { # args: env_existed(true|false; anything else counts as true) host_cores model_server_threads(on this host, 0 if none)
  local rerank left llm="${3:-0}"
  if [[ "$1" != false ]]; then
    info "Embedder runtime left as it is: changing it on an existing install means re-indexing (EMBEDDING_SERVER_RUNTIME)."
    return 0
  fi
  ai_mode_set_env EMBEDDING_SERVER_RUNTIME "${EMBEDDING_SERVER_RUNTIME:-openvino}"
  ai_mode_set_env EMBEDDING_SERVER_MAX_SEQ_LENGTH "${EMBEDDING_SERVER_MAX_SEQ_LENGTH:-384}"
  rerank="${EMBEDDING_SERVER_RERANK_THREADS:-4}"
  ai_mode_set_env EMBEDDING_SERVER_RERANK_THREADS "$rerank"
  [[ "$rerank" =~ ^[1-9][0-9]*$ ]] || rerank=4
  # An unreadable model server size reserves every core, so the embedder never oversubscribes it.
  [[ "$llm" =~ ^[0-9]+$ ]] || llm="$2"
  # Indexing must not slow a chat turn: the model server's threads and the reranker's are left free.
  left=$(( $2 - 10#$llm - rerank ))  # 10#: a leading zero ("08") is not octal
  ai_mode_set_env EMBEDDING_SERVER_THREADS "${EMBEDDING_SERVER_THREADS:-$(( left > 2 ? left : 2 ))}"
}

# Writes KEY=VALUE to .env and to the shell's copy: .env was sourced with `set -a`, and Compose prefers the exported
# value to --env-file's, so a changed setting written to .env alone would not reach this launch.
ai_mode_set_env() { # args: key value
  printf -v "$1" '%s' "$2"
  export "${1?}"
  persist_env_var "$1" "$2"
}

apply_ai_mode() { # args: env_existed(true|false), as security_profile_choice takes it
  local mode="$CLI_AI_MODE" url="$CLI_MODEL_URL" key threads cpus key_file gid
  if [[ -z "$mode" ]]; then
    # No --ai-mode: the mode this install was given is applied again, with the model server it was given.
    mode="$(ai_mode_floor)"
    [[ -n "$mode" ]] || return 0
    url="$(_unquote "$(_saved_env_val PIPESHUB_LOCAL_LLM_URL)")"
    [[ "${url%/}" == "http://local-llm:8080/v1" ]] && url=""
    # A saved URL gets the check --model-url gets (a hand edit of .env could point it anywhere), before any request.
    # Cloud uses no model server: its stale URL is blanked below, as it always was.
    if [[ -n "$url" && "$mode" != cloud ]]; then
      local refusal
      refusal="$(model_url_refusal "$url")" || die "refusing the saved PIPESHUB_LOCAL_LLM_URL ${url}: ${refusal}"
      env_value_storable "$url" || die "refusing the saved PIPESHUB_LOCAL_LLM_URL ${url}: ${ENV_STORABLE_HINT}"
    fi
  fi
  # An image from before the Private AI modes ignores the floor and calls any model: such a mode is not applied or
  # reported on it (a cached image under --no-pull included). Cloud needs nothing of the image.
  if [[ "$mode" != cloud ]] && ! image_can ai-mode "$(app_image_capabilities)"; then
    die "${APP_IMAGE_REPO}:${IMAGE_TAG:-latest} predates the Private AI modes, so it would not hold model calls to local \
models. Use a release that has them (without --no-pull, a cached image is refreshed), or --ai-mode cloud. For a mirror \
whose image labels cannot be read, set PIPESHUB_IMAGE_CAPABILITIES."
  fi
  # The bundled server reads its key with this group: checked before anything is written.
  if [[ "$mode" == cpu && -z "$url" ]]; then
    # The key lives in a 0600 file the server reads as a Compose file secret (a read-only service takes no other kind),
    # and in .env for the app. An existing key is kept: the file's, else the one an earlier install put in .env.
    key_file="$(local_llm_key_file)"
    key=""
    [[ -s "$key_file" ]] && key="$(head -n 1 "$key_file" | tr -d '\r\n')"
    [[ -n "$key" ]] || key="$(_unquote "$(_saved_env_val LOCAL_LLM_API_KEY)")"
    env_value_storable "$key" || die "The local model's key (${key_file}, else LOCAL_LLM_API_KEY in .env): ${ENV_STORABLE_HINT}"
    # The model directory and key file this launch uses are saved below, so a run without them in the shell uses the
    # same ones. Compose reads a bare directory name as a named volume: it is saved ./NAME, the directory it means.
    case "${LOCAL_LLM_MODELS_DIR:-/}" in /*|./*|../*) ;; *) LOCAL_LLM_MODELS_DIR="./${LOCAL_LLM_MODELS_DIR}" ;; esac
    local v
    for v in LOCAL_LLM_MODELS_DIR LOCAL_LLM_API_KEY_FILE; do
      env_value_storable "${!v:-}" || die "${v} (${!v}): ${ENV_STORABLE_HINT}"
    done
    if [[ "$(id -u)" == 0 ]]; then
      gid="$LOCAL_LLM_SERVER_UID"
    else
      gid="${LOCAL_LLM_GID:-$(id -g)}"
      group_is_only_mine "$gid" || die "The local model's key would be readable by group ${gid}, which other accounts share, \
which you are not in, or which cannot be checked. Re-run with sudo (the key then belongs to the model server's own \
user, 0600), or set LOCAL_LLM_GID to a group only you are in."
    fi
    check_local_llm_memory_limit "${LOCAL_LLM_MEMORY_LIMIT:-12G}" "${LOCAL_LLM_MODEL_FILE:-gemma-4-E4B_q4_0-it.gguf}"
    if [[ "$(_parse_mem_mb "${LOCAL_LLM_MEMORY_LIMIT:-12G}")" == 0 ]]; then
      # Compose reads 0 as no limit: nothing can restart the server for its size, but its memory may be swapped out.
      warn "LOCAL_LLM_MEMORY_LIMIT=${LOCAL_LLM_MEMORY_LIMIT} sets no memory limit on the local model, so its weights \
may be swapped out and answers slow to a crawl. Set a size (default 12G) to keep it in memory."
    fi
  fi
  ai_mode_set_env PIPESHUB_AI_MODE "$(ai_mode_floor)"
  if [[ "$mode" == cloud ]]; then
    ai_mode_set_env PIPESHUB_LOCAL_LLM_URL ""
    success "AI mode: cloud (the admin chooses the models)"
    return 0
  fi
  # Turned on by --ai-mode; applying the saved mode again keeps whatever the admin set since.
  [[ -n "$CLI_AI_MODE" ]] && ai_mode_set_env PIPESHUB_PRIVATE_AI_MODES true
  if [[ -n "$url" ]]; then
    # The app sends this key to that URL alone; .env is 0600. Without --model-key-file the saved key stays.
    ai_mode_set_env PIPESHUB_LOCAL_LLM_URL "$url"
    [[ -n "$CLI_MODEL_KEY" ]] && ai_mode_set_env LOCAL_LLM_API_KEY "$CLI_MODEL_KEY"
    # The embedder still runs here on the CPU; the model server is on another machine, so it takes no core of this one.
    [[ "$mode" == cpu ]] && cpu_embedder_for_new_install "${1:-true}" "$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 8)" 0
    local root="${url%/}"; root="${root%/v1}"
    if curl -fsS --max-time 5 "${root}/health" >/dev/null 2>&1; then
      success "The model server at ${url} answers its health check"
    else
      warn "The model server at ${url} does not answer yet (firewall, or still loading); the app retries."
    fi
    success "AI mode: ${mode}, with the model server at ${url} (add it in Workspace -> AI Models as an OpenAI-compatible model at that URL, declared local)"
    return 0
  fi
  if [[ "$mode" != cpu ]]; then
    ai_mode_set_env PIPESHUB_LOCAL_LLM_URL ""
    success "AI mode: ${mode}. Add your GPU model server in Workspace -> AI Models, declared local."
    return 0
  fi
  [[ -n "$key" ]] || key="$(openssl rand -hex 32 2>/dev/null || head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  mkdir -p "$(dirname "$key_file")"
  (umask 077 && printf '%s\n' "$key" > "$key_file")
  # The server runs as its own user (LOCAL_LLM_SERVER_UID), never a login user, whose shell could signal it. As root
  # the key file goes to that user, 0600; otherwise it stays the installer's, 0640, readable by a group only the
  # installer is in (checked above), which the server runs with.
  if [[ "$(id -u)" == 0 ]]; then
    chown "${LOCAL_LLM_SERVER_UID}:${gid}" "$key_file"
    chmod 600 "$key_file"
  else
    chgrp "$gid" "$key_file" || die "Cannot give the local model's key file to group ${gid}."
    chmod 640 "$key_file"
  fi
  ai_mode_set_env LOCAL_LLM_GID "$gid"
  cpus="$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 8)"
  threads=$(( cpus > 16 ? 16 : cpus ))
  ai_mode_set_env LOCAL_LLM_API_KEY "$key"
  ai_mode_set_env PIPESHUB_LOCAL_LLM_URL "http://local-llm:8080/v1"
  ai_mode_set_env LOCAL_LLM_MODEL_FILE "${LOCAL_LLM_MODEL_FILE:-gemma-4-E4B_q4_0-it.gguf}"
  ai_mode_set_env LOCAL_LLM_SLOTS "${LOCAL_LLM_SLOTS:-2}"
  ai_mode_set_env LOCAL_LLM_CTX "${LOCAL_LLM_CTX:-16384}"
  ai_mode_set_env LOCAL_LLM_THREADS "${LOCAL_LLM_THREADS:-$threads}"
  [[ -n "${LOCAL_LLM_MODELS_DIR:-}" ]] && ai_mode_set_env LOCAL_LLM_MODELS_DIR "$LOCAL_LLM_MODELS_DIR"
  [[ -n "${LOCAL_LLM_API_KEY_FILE:-}" ]] && ai_mode_set_env LOCAL_LLM_API_KEY_FILE "$LOCAL_LLM_API_KEY_FILE"
  # The limit accepted above, kept for later runs and for a plain `docker compose up`; without the space Compose allows
  # before the unit ("12 G"), which would break the .env this script sources.
  [[ -n "${LOCAL_LLM_MEMORY_LIMIT:-}" ]] && ai_mode_set_env LOCAL_LLM_MEMORY_LIMIT "${LOCAL_LLM_MEMORY_LIMIT// /}"
  cpu_embedder_for_new_install "${1:-true}" "$cpus" "${LOCAL_LLM_THREADS:-$threads}"
  # The helper does not read .env: it is given the directory Compose mounts, in the printed command and the download.
  local models_dir="${LOCAL_LLM_MODELS_DIR:-./local-ai/models}"
  if $FLAG_PRINT_ENV_ONLY; then
    info "Download the local model before starting: ${SCRIPT_DIR}/scripts/local-ai-model.sh $(printf '%q' "$models_dir") ${LOCAL_LLM_MODEL_FILE}"
  else
    # The server runs as its own user (10001): the weights must be readable by it, whatever this shell's umask.
    (umask 022 && "${SCRIPT_DIR}/scripts/local-ai-model.sh" "$models_dir" \
      "$LOCAL_LLM_MODEL_FILE") || die "The local model could not be downloaded or checked; see above. Run the install again when it can be."
  fi
  success "AI mode: cpu, with a local chat model at http://local-llm:8080/v1 (add it in Workspace -> AI Models, declared local)"
}

# A Private AI mode loads its models only from the model volume (app/ai_mode/prefetch.py): fetch them with the app
# image before the stack starts, so the first embed does not fail. Skipped when the volume already holds them.
# Exit 2 from the prefetch: the rest is there, but the saved embedding model could not be looked up (the settings
# store is not running), so it is reported, not certified. Only a new install's store is known to hold none, so an
# existing one says so (false): unset, the prefetch would take no stack and cover the default model.
# Args: --build for a source install, so the fetch runs this checkout's code, not an older local image.
manual_prefetch_command() { # the fetch an operator runs by hand, through the image's entrypoint and not held offline
  printf "docker compose -p %s run --rm --no-deps --entrypoint /usr/local/bin/docker-entrypoint.sh -e HF_HUB_OFFLINE= -e TRANSFORMERS_OFFLINE= pipeshub-ai sh -c '%s'" \
    "$PROJECT_NAME" "cd /app/python && python -m app.ai_mode.prefetch"
}

prefetch_private_models() {
  local mode rc=0 new_install=false checked="" fetch="cd /app/python && python -m app.ai_mode.prefetch"
  [[ "${_ai_mode_env_existed:-true}" != false ]] || new_install=true
  # The service's own entrypoint starts the app whatever the command: the image's runs the command given, after it
  # hands the model volume to the app user and drops to that user.
  local run=(docker compose "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE" run --rm --no-deps
    --entrypoint /usr/local/bin/docker-entrypoint.sh "$@" -e HF_HUB_OFFLINE= -e TRANSFORMERS_OFFLINE=
    -e "PIPESHUB_PREFETCH_NEW_INSTALL=${new_install}" pipeshub-ai sh -c)
  mode="$(ai_mode_floor)"
  [[ -n "$mode" && "$mode" != cloud ]] || return 0
  # Kept for the failure message: the check also loads Docling's PDF models and names a damaged directory.
  checked="$("${run[@]}" "$fetch --check" 2>&1 >/dev/null)" || rc=$?
  if [[ "$rc" == 0 ]]; then
    success "AI mode ${mode}: its models are already in the model volume"
    return 0
  fi
  # Exit 3: Docling's PDF models are where Docling reads them but do not load, and a fetch cannot change that (the
  # operator's DOCLING_ARTIFACTS_PATH, or a load that ran out of memory or did not finish): say so now, fetch nothing.
  if [[ "$rc" == 3 ]]; then
    [[ -z "$checked" ]] || printf '%s\n' "$checked" >&2
    die "AI mode ${mode}: Docling's PDF models do not load, and fetching the models would not change that; the stack was not started.
  Fix what the message above names, then re-run install.sh."
  fi
  if [[ "$rc" != 2 ]]; then
    info "AI mode ${mode}: fetching its models into the model volume (about 3 to 5 GB, once)..."
    rc=0
    "${run[@]}" "$fetch" || rc=$?
    if [[ "$rc" == 0 ]]; then
      success "AI mode ${mode}: models fetched"
      return 0
    fi
  fi
  if [[ "$rc" == 2 ]]; then
    warn "AI mode ${mode}: the pinned models are in the model volume, but the saved embedding model was not checked: the settings store is not running. If the app then logs ai_mode.model_missing, run the command it names."
    return 0
  fi
  [[ -z "$checked" ]] || printf '%s\n' "$checked" >&2
  die "Could not fetch the AI mode's models (this needs a route to huggingface.co); the stack was not started.
  Where huggingface.co is reachable, re-run install.sh, or run:
    $(manual_prefetch_command)
  Air-gapped: run '${fetch}' on a connected machine with HF_HOME set to an empty folder, copy that folder into
  the volume ${PROJECT_NAME}_pipeshub_hf_cache, then re-run install.sh (it checks the volume and downloads nothing)."
}

# Derive the COMPOSE_PROFILES that the *currently configured* services require,
# from the canonical selectors persisted in .env. The app talks to whatever
# DATA_STORE / MESSAGE_BROKER / KV_STORE_TYPE say, so the profiles that start the
# matching containers must agree with them. A stale or hand-edited
# COMPOSE_PROFILES (e.g. from an older installer that used different profile
# names) otherwise silently leaves the graph DB or broker container down.
derive_compose_profiles() {
  local p=()
  # docker-compose.postgres-only.yml removes these stores, so it needs none of their profiles.
  if [[ "${PIPESHUB_COMPOSE_OVERRIDES:-}" != *docker-compose.postgres-only.yml* ]]; then
    # docker-compose.postgres-graph.yml removes the graph servers: DATA_STORE in .env names no service that runs.
    [[ "${PIPESHUB_COMPOSE_OVERRIDES:-}" == *docker-compose.postgres-graph.yml* ]] || case "${DATA_STORE:-}" in
      arangodb) p+=("graph-arango") ;;
      neo4j)    p+=("graph-neo4j") ;;
    esac
    # As the app reads it: any case, blank is redis, and a name it does not know is etcd.
    case "${KV_STORE_TYPE:-redis}" in
      [Rr][Ee][Dd][Ii][Ss]|[Pp][Oo][Ss][Tt][Gg][Rr][Ee][Ss]) [[ "${ETCD_COPY_PENDING:-false}" != true ]] || p+=("kv-etcd") ;;
      *) p+=("kv-etcd") ;;
    esac
    [[ "${MESSAGE_BROKER:-}" == "kafka" ]] && p+=("broker-kafka")
  fi
  # Code execution: the sandbox image and the Docker API proxy. Eval skips it
  # (Neo4j stays: search ACLs live there; run_code is the cut); e2b/local need
  # none of it. The broker and egress proxy run on the broker and while an install
  # migrates to it; an install that stays on docker starts neither, whatever the
  # harness switch says (its engines then report no sandbox).
  case "${SANDBOX_MODE:-}" in broker|docker) p+=("sandbox") ;; esac
  if [[ "${SANDBOX_MODE:-}" == broker || "${SANDBOX_PLAN:-}" == migrate ]]; then
    p+=("sandbox-broker")
  fi
  local o
  while IFS= read -r o; do [[ -n "$o" ]] && p+=("$o"); done < <(opt_in_profiles)
  # Guard the empty-array case: on bash 3.2 under `set -u`, "${p[*]}" on an empty
  # array is an unbound-variable error.
  if (( ${#p[@]} == 0 )); then echo ""; return; fi
  # Joined without touching IFS: each name gets a trailing comma, and the last one is dropped.
  local joined
  printf -v joined '%s,' "${p[@]}"
  echo "${joined%,}"
}

# The key-value store a store record names, or nothing where the app would not take the record (store-record.ts): no
# final newline, no format line first, a newer format, or a value that names no store. Its names are the app's; the last
# line of a key counts.
record_kv_store() { # args: file
  [[ -s "$1" && -z "$(tail -c 1 "$1")" ]] || return 0
  awk '
    function trim(s) { sub(/^[[:space:]]+/, "", s); sub(/[[:space:]]+$/, "", s); return s }
    NR == 1 { if ($0 !~ /^format=[0-9]+[[:space:]]*$/ || substr($0, 8) + 0 > 1) bad = 1; next }
    { at = index($0, "="); if (at > 1) value[trim(substr($0, 1, at - 1))] = trim(substr($0, at + 1)) }
    END {
      names["documents"] = " mongo postgres "
      names["graph"] = " arangodb neo4j postgres "
      names["vectors"] = " qdrant opensearch redis pgvector "
      names["key-value"] = " redis postgres etcd "
      for (kind in names)
        if (kind in value && (value[kind] ~ /[[:space:]]/ || index(names[kind], " " value[kind] " ") == 0 || value[kind] == "")) bad = 1
      if (!bad && "key-value" in value) print value["key-value"]
    }' "$1"
}

# A .env value as the containers get it, references in it resolved; empty where no line sets it. env_unquoted gives the
# text of the line.
env_resolved() { # args: name
  ([[ -f "$ENV_FILE" ]] || exit 0
   load_env_file "$ENV_FILE" lenient >/dev/null 2>&1
   [[ "$_ENV_SEEN" != *" $1 "* ]] || printf '%s' "${!1-}")
}

# The key-value store this install last ran on, from its store record; nothing when no record can be read. The app
# writes the record to the data volume once an etcd install's settings are in Redis.
recorded_kv_store() {
  local id file volume="${PROJECT_NAME}_pipeshub_data" image reader="" pin repo tag dir
  file="$(mktemp)" || return 0
  # This runs in a subshell of its own ($(...)), so the trap ends with it.
  trap 'rm -f "${file:?}"; [[ -z "$reader" ]] || docker rm -v "$reader" >/dev/null 2>&1; builtin exit 130' INT TERM HUP
  # The folder the app keeps it in, as Compose would hand it over. One that is not a plain absolute path is not read,
  # and the default folder is never read in place of another.
  dir="$(env_resolved PIPESHUB_DATA_DIR)"; dir="${dir:-${PIPESHUB_DATA_DIR:-/data/pipeshub}}"; dir="${dir%/}"
  if [[ "$dir" =~ ^(/[A-Za-z0-9._-]+)+$ && "$dir/" != */../* ]]; then
    id="$(docker ps -aq --filter "label=com.docker.compose.project=${PROJECT_NAME}" \
      --filter "label=com.docker.compose.service=pipeshub-ai" 2>/dev/null | sed -n 1p)" || id=""
    # From the app's container, running or not. Without one, through a container made from the image .env names and never
    # started, so nothing from an image whose signature is not checked yet runs; none is made under --print-env-only.
    if [[ -z "$id" ]] || ! docker cp "${id}:${dir}/stores.record" "$file" >/dev/null 2>&1; then
      : >"$file"
      pin="$_PRE_APP_PIN"; repo="$_PRE_IMAGE"; tag="$_PRE_TAG"
      # The text of the line is kept elsewhere; docker needs what it refers to.
      [[ "$pin" != *'$'* ]] || pin="$(env_resolved PIPESHUB_APP_PINNED)"
      [[ "$repo" != *'$'* ]] || repo="$(env_resolved PIPESHUB_IMAGE)"
      [[ "$tag" != *'$'* ]] || tag="$(env_resolved IMAGE_TAG)"
      image="${pin:-${repo:-pipeshubai/pipeshub-ai}:${tag:-latest}}"
      # The volume is the app's /data/pipeshub: a folder outside it has no record there.
      if ! ${FLAG_PRINT_ENV_ONLY:-false} && [[ "$dir/" == /data/pipeshub/* ]] && volume_exists "$volume"; then
        # nocopy: Docker would fill an empty volume from the image, read-only or not. Named, so that one a stopped run left
        # behind, which would hold the volume, is removed by the next read.
        reader="${PROJECT_NAME}-store-record-reader"
        docker rm -v "$reader" >/dev/null 2>&1 || true
        if docker create --name "$reader" --pull=never --network none -v "${volume}:/data:ro,nocopy" "$image" >/dev/null 2>&1; then
          docker cp "${reader}:/data${dir#/data/pipeshub}/stores.record" "$file" >/dev/null 2>&1 || : >"$file"
          docker rm -v "$reader" >/dev/null 2>&1 || true
        fi
      fi
    fi
  fi
  record_kv_store "$file"
  rm -f "${file:?}"
}

# An install that kept its settings in etcd and now says Redis needs etcd until the app has copied them: without it
# the new app finds no etcd and starts on an empty Redis. Decided by the store record, and without one by the etcd
# volume and what .env said before this run. Sets ETCD_COPY_PENDING, and ETCD_CAN_GO when the copy is recorded and
# this .env still asked for etcd.
etcd_copy_state() {
  local recorded used=false
  ETCD_COPY_PENDING=false; ETCD_CAN_GO=false
  [[ "${KV_STORE_TYPE:-redis}" == [Rr][Ee][Dd][Ii][Ss] && "${PIPESHUB_COMPOSE_OVERRIDES:-}" != *docker-compose.postgres-only.yml* ]] || return 0
  volume_exists "${PROJECT_NAME}_etcd_data" || return 0
  [[ ",${_PRE_PROFILES:-}," != *,kv-etcd,* ]] || used=true
  case "${_PRE_KV:-redis}" in [Rr][Ee][Dd][Ii][Ss]|[Pp][Oo][Ss][Tt][Gg][Rr][Ee][Ss]) ;; *) used=true ;; esac
  recorded="$(recorded_kv_store)"
  case "$recorded" in
    etcd) ETCD_COPY_PENDING=true ;;
    redis) if [[ "$used" == true ]]; then ETCD_CAN_GO=true; fi ;;
    postgres) ;;
    *) # No record, or a value this installer does not know.
      if [[ "$used" == true ]]; then ETCD_COPY_PENDING=true
      else
        warn "There is an etcd volume (${PROJECT_NAME}_etcd_data) and nothing says whether its settings were copied to Redis, so etcd is not started."
        warn "If this install's settings are still in etcd: add kv-etcd to COMPOSE_PROFILES in ${ENV_FILE} and run this again. Do it before PipesHub's first start on Redis: such a start records Redis (where there is an organisation), and from then on nothing is copied from etcd and there is no automatic way to do it. The settings are then only in that volume."
      fi ;;
  esac
  if [[ "$ETCD_COPY_PENDING" == true ]]; then
    if ${ENGINES_ONLY:-false}; then
      info "Your settings are still in etcd, which this run does not start: run ./install.sh, which keeps it, with TLS, until PipesHub has copied them to Redis."
    else
      info "Your settings are still in etcd: it is started, with TLS, until PipesHub has copied them to Redis. Its volume is kept."
    fi
  fi
}

say_etcd_can_go() {
  info "PipesHub runs on Redis and no longer needs etcd; the next run does not start it. Before you remove its container, sign in and check that your settings (AI models, connectors) are there."
  info "To remove it (the volume ${PROJECT_NAME}_etcd_data is kept either way):"
  info "  docker compose ${COMPOSE_FILES_SHOWN} -p ${PROJECT_NAME} rm -sf etcd"
}

# Update KEY=VALUE in .env in place (replacing an existing line or appending),
# without sed/awk so it works identically on macOS and Linux.
persist_env_var() {
  # _SAVE_FOR: the file the user knows, when ENV_FILE is a temporary copy of it.
  local key="$1" val="$2" tmp line found=false n=0 skip=0 spans first last steps name="${_SAVE_FOR:-$ENV_FILE}"
  local -a ends=()
  # A copy an earlier release left behind may be the only whole .env: nothing is saved until it is settled.
  if steps="$(env_copy_left)"; then die "$steps"; fi
  [[ -f "$ENV_FILE" ]] || return 0
  # A line inside a quoted value is that value's text (env_assignments), whatever it looks like: never replaced. A
  # replaced assignment goes whole, with the later lines of its value. Checked before anything is written.
  spans="$(env_assignments "$ENV_FILE" lines)" || die "${ENV_FILE} has a quoted value that never closes, so ${key} cannot be saved in it. Close the quote, then run again."
  while read -r first last; do [[ -z "$first" ]] || ends[first]="$last"; done <<< "$spans"
  tmp="$(mktemp)" || die "Cannot create a temporary file; ${name} was left unchanged."
  # The copy holds secrets and is written by a subshell, every write checked. bash 3.2 keeps what a failed write could not
  # put out and prints it with the next output: in a subshell that goes with it, and nowhere else.
  if ! (
    # Bytes, not characters, as in env_assignments: in a UTF-8 locale, bash 5's `read` joins a line that ends in half a
    # character (a Latin-1 letter) with the next one.
    LC_ALL=C
    while IFS= read -r line || [[ -n "$line" ]]; do
      n=$((n + 1))
      (( n > skip )) || continue
      # Only a line that starts an assignment, or the installer's "# KEY=" hint for it: a KEY= line inside another
      # quoted value is that value's text.
      # An `export KEY=` line, indented or not, is the key's assignment too (`. .env` and Compose read it): replaced,
      # not left to win over the new value.
      if [[ -n "${ends[n]:-}" ]] && [[ "$line" == "# ${key}="* || "$line" =~ ^[[:blank:]]*(export[[:blank:]]+)?${key}= ]]; then
        printf '%s=%s\n' "$key" "$val" || exit 1
        found=true; skip="${ends[n]}"
      else
        printf '%s\n' "$line" || exit 1
      fi
    done < "$ENV_FILE" || exit 1
    # A read that fails part way ends the loop as the end of the file does.
    [[ "$n" == "$(LC_ALL=C awk 'END { print NR }' "$ENV_FILE")" ]] || exit 1
    $found || printf '%s=%s\n' "$key" "$val" || exit 1
  ) >"$tmp" 2>/dev/null; then
    rm -f "${tmp:?}"
    die "Cannot make a temporary copy of ${name} (it could not be read, or the disk that holds $(dirname "$tmp") is full); ${name} was left unchanged."
  fi
  if ! write_env_file "$ENV_FILE" <"$tmp"; then
    rm -f "${tmp:?}"
    die "Saving ${key} in ${name} failed (is the disk full?); ${name} was left unchanged."
  fi
  rm -f "${tmp:?}"
}

# Docker Desktop VM memory in MB, or 0 when unknown. Guards against docker info
# emitting an empty or non-numeric MemTotal, which would otherwise make the
# arithmetic below fail and abort the whole installer under `set -e`.
docker_vm_mem_mb() {
  local bytes
  bytes="$(docker info --format '{{.MemTotal}}' 2>/dev/null || echo 0)"
  [[ "$bytes" =~ ^[0-9]+$ ]] || bytes=0
  echo $(( bytes / 1024 / 1024 ))
}

# Whether the Docker daemon runs on this machine, by DOCKER_HOST or the Docker context in use.
docker_is_local() {
  case "$(docker context inspect --format '{{.Endpoints.docker.Host}}' 2>/dev/null || true)" in
    ""|unix://*|npipe://*) return 0 ;;
  esac
  return 1
}

# Free kilobytes on the filesystem that holds a path, or nothing when this machine cannot see it.
free_disk_kb() { # args: path
  local kb=""
  { read -r _ || true; read -r _ _ _ kb _ || true; } < <(df -Pk "$1" 2>/dev/null) || true
  [[ ! "$kb" =~ ^[0-9]+$ ]] || echo "$kb"
}

# ── Code execution: sandbox broker, legacy socket, gVisor ─────────────────────
# What this run does about code execution, from DEPLOY_TYPE and SANDBOX_MODE as
# .env has them ("__unset__" when the key is absent, which every .env written
# before the sandbox broker existed is: Compose then defaulted to docker with
# the socket in the app container).
#   disabled  eval, or SANDBOX_MODE= (blank): run_code off, no sandbox profile
#   broker    already on the broker
#   migrate   docker, or absent on slim/full, on a hardened install or when this run asks for the agent harness
#             (PIPESHUB_AGENT_HARNESS=on): start the broker, switch once healthy
#   docker    the same under the compatibility profile otherwise, or when the app image cannot run the broker (an
#             image older than it): the app keeps creating sandboxes through the Docker API proxy, as the release it
#             came from did (ADR-OPS-07), even with the harness switch on by default
#   keep      e2b, local or anything else the operator chose: left alone
sandbox_plan() { # args: deploy_type sandbox_mode [hardened] [harness_requested] [image_runs_broker] -> plan
  local deploy_type="$1" mode="$2" hardened="${3:-true}" harness="${4:-false}" broker_ok="${5:-true}"
  if [[ "$deploy_type" == "eval" && ( "$mode" == "__unset__" || -z "$mode" ) ]]; then
    echo disabled; return
  fi
  case "$mode" in
    broker)           echo broker ;;
    docker|__unset__)
      if [[ "$broker_ok" == true && ( "$hardened" == true || "$harness" == true ) ]]; then echo migrate; else echo docker; fi ;;
    "")               echo disabled ;;
    *)                echo keep ;;
  esac
}

# The Compose files this run uses. docker-compose.yml carries SANDBOX_MODE=docker itself (the app reaches the Docker
# API policy proxy on sandbox-control), so docker-compose.sandbox-legacy.yml is no longer added.
COMPOSE_FILES=("${BASE_COMPOSE_FILES[@]}")

# Health of a project service's container: healthy, starting, unhealthy, none
# (no healthcheck) or missing (no container yet).
service_health() { # args: service
  local cid
  cid="$(docker compose "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE" ps -q "$1" 2>/dev/null | sed -n 1p)"
  [[ -n "$cid" ]] || { echo missing; return; }
  docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$cid" 2>/dev/null || echo missing
}

wait_service_healthy() { # args: service timeout_secs [poll_secs]
  local service="$1" timeout="$2" poll="${3:-3}" waited=0
  while (( waited < timeout )); do
    [[ "$(service_health "$service")" == "healthy" ]] && return 0
    sleep "$poll"
    waited=$(( waited + poll ))
  done
  [[ "$(service_health "$service")" == "healthy" ]]
}

SANDBOX_BROKER_WAIT_SECS="${SANDBOX_BROKER_WAIT_SECS:-180}"

# SOCKPROXY-1: once the broker serves, no container of the legacy layout may stay up holding the Docker
# socket. Its proxy is the one on the app's sandbox-control network (only the legacy overlay puts it there), whether
# Compose left it as an orphan (a layout that named it differently) or could not recreate it; the broker's front, on
# sandbox_docker, is kept.
remove_legacy_socket_proxies() {
  local proxy
  for proxy in $(docker ps -aq --no-trunc --filter "label=com.docker.compose.project=${PROJECT_NAME}" \
                   --filter "network=${PROJECT_NAME}_sandbox-control" 2>/dev/null); do
    [[ "$(docker inspect --format '{{range .Mounts}}{{.Destination}} {{end}}' "$proxy" 2>/dev/null)" == *"/var/run/docker.sock"* ]] \
      || continue
    # This run's proxy is on sandbox-control too (docker mode lives in the base file); it is the one on sandbox_docker.
    [[ "$(docker inspect --format '{{range $n, $_ := .NetworkSettings.Networks}}{{$n}} {{end}}' "$proxy" 2>/dev/null)" \
      == *"${PROJECT_NAME}_sandbox_docker"* ]] && continue
    docker rm -f "$proxy" >/dev/null 2>&1 || true
    info "Removed a legacy Docker API proxy container that still held the Docker socket."
  done
}

# An install on SANDBOX_MODE=docker keeps running code until the broker is
# healthy: start the broker and the egress proxy first, then switch; if the
# broker does not come up (an older pinned image, no socket on this host), the
# app keeps Docker through the legacy overlay and the next run retries.
migrate_sandbox_to_broker() {
  info "Starting the sandbox broker before the app container gives up Docker access..."
  # docker-socket-proxy is named so Compose recreates it from this run's files: the broker's front, not the legacy
  # layout's (root, on the app's network).
  if compose_up docker-socket-proxy sandbox-broker egress-proxy \
      && wait_service_healthy sandbox-broker "$SANDBOX_BROKER_WAIT_SECS"; then
    SANDBOX_MODE=broker
    persist_env_var SANDBOX_MODE broker
    sync_docker_proxy_app_token broker
    remove_legacy_socket_proxies
    success "Sandbox broker is healthy; SANDBOX_MODE=broker. The app container no longer reaches Docker."
    return 0
  fi
  SANDBOX_MODE=docker
  persist_env_var SANDBOX_MODE docker
  sync_docker_proxy_app_token docker
  warn "The sandbox broker did not become healthy within ${SANDBOX_BROKER_WAIT_SECS}s."
  warn "Code execution stays on SANDBOX_MODE=docker (the app creates sandboxes through the Docker API proxy) for now;"
  warn "re-run ./install.sh to retry the switch. Broker logs:"
  warn "  docker compose ${COMPOSE_FILES_SHOWN} -p ${PROJECT_NAME} logs --tail 50 sandbox-broker"
  return 0
}

# gVisor (runsc) gives sandboxes their own kernel. Installed only on a Linux
# Docker Engine this installer can administer; everywhere else sandboxes run on
# hardened runc, which the summary labels as reduced isolation.
# The release floor coding engines run on, and the releases with a published
# sandbox escape (Dec 2026: release-20261019.0 to 20261109.0 escape to host root;
# the systrap fixes ship in 20261130.0). Releases are YYYYMMDD.N, as runsc reports
# them. The run-time engine floor reads the same policy data. Any floor from
# 20261005 also lets a sandbox with a disk write bound (SANDBOX_DATA_DEVICE) start
# under Docker's systemd cgroup driver: older runsc hands systemd block I/O limits
# it rejects.
# >>> generated from contracts/harness/core/policy/release.json (engineIsolation.gvisor) by contracts/harness/generate.sh; do not edit
GVISOR_MIN_RELEASE=20261130.0
GVISOR_KNOWN_BAD=(20261019.0-20261123.2)
GVISOR_RELEASE_ENV=SANDBOX_RUNSC_RELEASE
# <<< generated
GVISOR_RELEASE="${PIPESHUB_GVISOR_RELEASE:-20261130}"
GVISOR_BASE_URL="${PIPESHUB_GVISOR_BASE_URL:-https://storage.googleapis.com/gvisor/releases/release}"
GVISOR_BIN_DIR="${PIPESHUB_GVISOR_BIN_DIR:-/usr/local/bin}"
# The SHA-512 of another release's tarball, for whoever sets PIPESHUB_GVISOR_RELEASE.
GVISOR_SHA512="${PIPESHUB_GVISOR_SHA512:-}"
GVISOR_STATE="skip:not_checked"
# The pinned release download_gvisor fetched and checked this run, and for which release/arch.
GVISOR_FETCHED=""
GVISOR_FETCHED_FOR=""
# Registered with runsc: Docker's seccomp profile then filters each sandbox's syscalls inside gVisor's kernel too
# (defence in depth; without it the guest has no filter of its own and may make user and network namespaces).
GVISOR_RUNTIME_ARGS=(--oci-seccomp)

gvisor_arch() { # args: uname -m -> gVisor's arch name, or empty
  case "$1" in
    x86_64|amd64)  echo x86_64 ;;
    aarch64|arm64) echo aarch64 ;;
    *)             echo "" ;;
  esac
}

# The pinned release's checksums: the .sha512 beside the tarball comes from the
# same bucket, so it proves the transfer, not the bytes.
gvisor_sha512() { # args: release arch -> the tarball's SHA-512, or empty
  if [[ -n "$GVISOR_SHA512" ]]; then echo "$GVISOR_SHA512"; return; fi
  case "$1/$2" in
    20261130/x86_64)  echo 8f8f9763dc3dc7df0962ad1cd694d06542154f9b56bfc5d385d94efb698a55e5bef9835841840f173725c3a8f029c33d786f6902225dbd05edeb5984fa2c2a55 ;;
    20261130/aarch64) echo a4b84d18a5908a9aecf9fc4267d0832d8232a7cb199bd0b29a71c7f08aace9935a2fc98f543b29ac1479524a59a2837ba5e1716d2cf81cf1d0714cb83d07c617 ;;
  esac
}

# The runsc entry's runtimeArgs in `docker info`'s Runtimes JSON, one per line.
runsc_runtime_args() { # args: runtimes_json
  local listed
  listed="$(printf '%s' "$1" | sed -n 's/.*"runsc":{[^{}]*"runtimeArgs":\[\([^]]*\)\].*/\1/p')"
  [[ -n "$listed" ]] || return 0
  printf '%s\n' "$listed" | tr ',' '\n' | sed 's/^ *"//; s/" *$//'
}

# The runsc binary the daemon runs, from the same JSON.
runsc_runtime_path() { # args: runtimes_json
  printf '%s' "$1" | sed -n 's/.*"runsc":{[^{}]*"path":"\([^"]*\)".*/\1/p'
}

# Whether the daemon's runsc carries --oci-seccomp, as Go reads its flags: a
# bare flag or =true|1|t is on, =false|0|f is off, and the last one wins.
runsc_filters_syscalls() { # args: runtimes_json
  local arg on=false
  while IFS= read -r arg; do
    case "$(printf '%s' "$arg" | tr '[:upper:]' '[:lower:]')" in
      -oci-seccomp|--oci-seccomp|-oci-seccomp=true|--oci-seccomp=true|-oci-seccomp=1|--oci-seccomp=1|-oci-seccomp=t|--oci-seccomp=t) on=true ;;
      -oci-seccomp=false|--oci-seccomp=false|-oci-seccomp=0|--oci-seccomp=0|-oci-seccomp=f|--oci-seccomp=f) on=false ;;
    esac
  done < <(runsc_runtime_args "$1")
  [[ "$on" == true ]]
}

# args: choice(auto|skip) sandbox_on(true|false) os(linux|darwin|windows|other)
#       is_wsl(true|false) arch runtimes_json daemon_os security_json docker_host
#       privilege(root|sudo|none)
# -> present | harden (runsc registered without its syscall filter) | install | skip:<reason>
gvisor_plan() {
  local choice="$1" sandbox_on="$2" os="$3" is_wsl="$4" arch="$5" runtimes="$6" \
        daemon_os="$7" security="$8" docker_host="$9" privilege="${10}"
  [[ "$choice" == "skip" ]] && { echo "skip:disabled"; return; }
  [[ "$sandbox_on" == "true" ]] || { echo "skip:sandbox_off"; return; }
  if [[ "$runtimes" == *'"runsc"'* ]]; then
    if runsc_filters_syscalls "$runtimes" || [[ "$privilege" == "none" ]]; then echo present; else echo harden; fi
    return
  fi
  [[ "$os" == "linux" ]] || { echo "skip:not_linux"; return; }
  [[ "$is_wsl" == "true" ]] && { echo "skip:wsl"; return; }
  [[ "$daemon_os" == *"Docker Desktop"* ]] && { echo "skip:docker_desktop"; return; }
  [[ "$security" == *rootless* ]] && { echo "skip:rootless"; return; }
  case "$docker_host" in
    ""|unix://*) ;;
    *) echo "skip:remote_daemon"; return ;;
  esac
  [[ -n "$(gvisor_arch "$arch")" ]] || { echo "skip:arch"; return; }
  [[ "$privilege" == "none" ]] && { echo "skip:no_root"; return; }
  echo install
}

# The release a runsc binary reports ("runsc version release-20261130.0") as
# YYYYMMDD.N, or empty when it reports none.
runsc_release() { # args: runsc_path
  gvisor_release_normal "$("$1" --version 2>/dev/null | sed -n 's/^runsc version release-\([0-9.]*\).*/\1/p' | sed -n 1p)"
}

# A release as YYYYMMDD.N (a bare YYYYMMDD is its .0), or empty when it is not one.
gvisor_release_normal() { # args: release
  [[ "$1" =~ ^([0-9]{8})(\.([0-9]{1,4}))?$ ]] || return 0
  printf '%s.%s\n' "${BASH_REMATCH[1]}" "$((10#${BASH_REMATCH[3]:-0}))"
}

# A release as one integer that sorts as the releases do; fails for a malformed one.
gvisor_release_key() { # args: release
  [[ "$1" =~ ^([0-9]{8})(\.([0-9]{1,4}))?$ ]] || return 1
  echo $(( 10#${BASH_REMATCH[1]} * 10000 + 10#${BASH_REMATCH[3]:-0} ))
}

# Whether coding engines may run on a gVisor release: ok, unknown (none or
# malformed), known_bad:<first>-<last> (a published escape) or below_minimum.
gvisor_release_verdict() { # args: release
  local key range
  key="$(gvisor_release_key "$1")" || { echo unknown; return 0; }
  for range in "${GVISOR_KNOWN_BAD[@]}"; do
    if (( key >= $(gvisor_release_key "${range%-*}") && key <= $(gvisor_release_key "${range#*-}") )); then
      echo "known_bad:${range}"; return 0
    fi
  done
  (( key >= $(gvisor_release_key "$GVISOR_MIN_RELEASE") )) || { echo below_minimum; return 0; }
  echo ok
}

# The verdict in words, after "gVisor <release> ".
gvisor_release_problem() { # args: verdict
  case "$1" in
    unknown)       echo "reports no release this installer can read; coding engines need ${GVISOR_MIN_RELEASE} or later" ;;
    known_bad:*)   local range="${1#known_bad:}"
                   echo "is in ${range%-*} to ${range#*-}, releases with a published sandbox escape to the host; coding engines need ${GVISOR_MIN_RELEASE} or later" ;;
    below_minimum) echo "is older than ${GVISOR_MIN_RELEASE}, the oldest release coding engines run on" ;;
  esac
}

# Download the pinned release, verify its checksum and unpack runsc and its
# containerd shim into GVISOR_FETCHED, a temporary directory, once per run:
# nothing on the host changes, so it can run before anything is stopped.
download_gvisor() { # args: arch(uname -m)
  local arch dir url sum verdict
  arch="$(gvisor_arch "$1")"
  [[ -n "$arch" ]] || return 1
  if [[ -n "${GVISOR_FETCHED:-}" && "$GVISOR_FETCHED_FOR" == "${GVISOR_RELEASE}/${arch}" && -f "${GVISOR_FETCHED}/runsc" ]]; then
    return 0
  fi
  verdict="$(gvisor_release_verdict "$GVISOR_RELEASE")"
  if [[ "$verdict" != ok ]]; then
    warn "gVisor ${GVISOR_RELEASE} $(gvisor_release_problem "$verdict"). Nothing was installed."
    return 1
  fi
  sum="$(gvisor_sha512 "$GVISOR_RELEASE" "$arch")"
  if [[ -z "$sum" ]]; then
    warn "No pinned checksum for gVisor ${GVISOR_RELEASE} (${arch}); set PIPESHUB_GVISOR_SHA512 to its tarball's SHA-512. Nothing was installed."
    return 1
  fi
  dir="$(mktemp -d)"
  url="${GVISOR_BASE_URL}/${GVISOR_RELEASE}/${arch}"
  if ! curl -fsSL -o "${dir}/gvisor.tar.bz2" "${url}/gvisor.tar.bz2"; then
    warn "Could not download gVisor ${GVISOR_RELEASE} (${arch})."
    rm -rf "$dir"; return 1
  fi
  if ! printf '%s  %s\n' "$sum" "${dir}/gvisor.tar.bz2" | sha512sum -c --status - 2>/dev/null; then
    warn "gVisor download failed its checksum; nothing was installed."
    rm -rf "$dir"; return 1
  fi
  if ! tar -xjf "${dir}/gvisor.tar.bz2" -C "$dir" runsc containerd-shim-runsc-v1; then
    warn "Could not unpack gVisor (needs tar and bzip2); nothing was installed."
    rm -rf "$dir"; return 1
  fi
  rm -f "${dir}/gvisor.tar.bz2"
  GVISOR_FETCHED="$dir"
  GVISOR_FETCHED_FOR="${GVISOR_RELEASE}/${arch}"
}

# download_gvisor (or what it already fetched this run), then install runsc and
# its shim into GVISOR_BIN_DIR. Binaries are moved into place only after the
# checksum passed; Docker runs the new ones for new containers.
fetch_gvisor() { # args: arch(uname -m) sudo_prefix("" | sudo)
  local sudo="$2" rc=0
  download_gvisor "$1" || return 1
  if ! $sudo install -m 0755 "${GVISOR_FETCHED}/runsc" "${GVISOR_FETCHED}/containerd-shim-runsc-v1" "${GVISOR_BIN_DIR}/"; then
    warn "Could not install gVisor into ${GVISOR_BIN_DIR}."
    rc=1
  fi
  rm -rf "$GVISOR_FETCHED"
  GVISOR_FETCHED="" GVISOR_FETCHED_FOR=""
  return "$rc"
}

# fetch_gvisor, then register the runtime in /etc/docker/daemon.json (runsc
# install is idempotent) and reload the daemon (running containers keep
# running).
install_gvisor() { # args: arch(uname -m) sudo_prefix("" | sudo)
  local sudo="$2"
  fetch_gvisor "$1" "$sudo" || return 1
  if ! $sudo "${GVISOR_BIN_DIR}/runsc" install -- "${GVISOR_RUNTIME_ARGS[@]}" >/dev/null 2>&1; then
    warn "runsc is installed but could not register itself in /etc/docker/daemon.json."
    return 1
  fi
  if command -v systemctl >/dev/null 2>&1; then
    $sudo systemctl reload docker >/dev/null 2>&1 || true
  fi
  if ! docker info --format '{{json .Runtimes}}' 2>/dev/null | grep '"runsc"' >/dev/null; then
    warn "runsc is registered, but Docker does not list it yet: restart Docker to pick it up (sudo systemctl restart docker)."
    return 1
  fi
}

# A registered runsc below the release floor (GVISOR_MIN_RELEASE, GVISOR_KNOWN_BAD):
# the runsc this installer put in GVISOR_BIN_DIR is replaced in place with the
# pinned release, its registration unchanged; one installed some other way is left
# to its owner, and gvisor_engines_gate then refuses to turn coding engines on.
refresh_gvisor() { # args: runtimes_json sudo_prefix("" | sudo) privilege(root|sudo|none)
  local runtimes="$1" sudo="$2" privilege="$3" path release verdict
  path="$(runsc_runtime_path "$runtimes")"
  [[ -n "$path" ]] || path="$(command -v runsc || true)"
  [[ -n "$path" ]] || return 0
  release="$(runsc_release "$path")"
  verdict="$(gvisor_release_verdict "$release")"
  [[ "$verdict" == ok ]] && return 0
  if [[ "$path" != "${GVISOR_BIN_DIR%/}/runsc" ]]; then
    warn "Docker's runsc (${path}): gVisor ${release:-of an unknown release} $(gvisor_release_problem "$verdict"). It was not installed by this script, so it is left as is: upgrade it (GVISOR.md), then re-run ./install.sh."
    return 1
  fi
  if [[ "$privilege" == "none" ]]; then
    warn "runsc in ${GVISOR_BIN_DIR}: gVisor ${release:-of an unknown release} $(gvisor_release_problem "$verdict"). Re-run ./install.sh with sudo to upgrade it."
    return 1
  fi
  info "Upgrading gVisor ${release:-of an unknown release} in ${GVISOR_BIN_DIR} to ${GVISOR_RELEASE}..."
  fetch_gvisor "$ARCH" "$sudo" || return 1
  success "gVisor upgraded to ${GVISOR_RELEASE}; new sandboxes run on it."
}

# The release of the runsc Docker runs, as YYYYMMDD.N (empty when it cannot be
# read), into GVISOR_RUNSC_RELEASE and exported as GVISOR_RELEASE_ENV for the
# sandbox broker: Docker does not report a runtime's version, so this is how the
# run-time engine floor learns it. Read whenever the daemon registers runsc, not
# only when this run installs or checks it: the broker offers a registered runsc
# even when --skip-gvisor skipped the installer's own steps.
# persist_gvisor_release writes it to .env once the run goes on.
record_gvisor_release() {
  local runtimes path
  GVISOR_RUNSC_RELEASE=""
  GVISOR_RUNSC_REGISTERED=false
  runtimes="$(docker info --format '{{json .Runtimes}}' 2>/dev/null || true)"
  if [[ "$runtimes" == *'"runsc"'* ]]; then
    GVISOR_RUNSC_REGISTERED=true
    path="$(runsc_runtime_path "$runtimes")"
    [[ -n "$path" ]] || path="$(command -v runsc || true)"
    [[ -n "$path" ]] && GVISOR_RUNSC_RELEASE="$(runsc_release "$path")"
  fi
  printf -v "$GVISOR_RELEASE_ENV" '%s' "$GVISOR_RUNSC_RELEASE"
  export "${GVISOR_RELEASE_ENV?}"
}

# A release recorded earlier is cleared once runsc is gone, so .env never keeps
# one the daemon no longer runs.
persist_gvisor_release() {
  if ${GVISOR_RUNSC_REGISTERED:-false} || [[ -n "$(get_existing_val "$GVISOR_RELEASE_ENV" "")" ]]; then
    persist_env_var "$GVISOR_RELEASE_ENV" "$GVISOR_RUNSC_RELEASE"
  fi
}

# Whether ensure_gvisor will replace the registered runsc with the pinned
# release: the installer's own, with root or sudo, gVisor steps not skipped.
gvisor_upgrades_in_place() {
  [[ "$(gvisor_choice)" == skip ]] && return 1
  [[ "$(runsc_runtime_path "$(docker info --format '{{json .Runtimes}}' 2>/dev/null || true)")" == "${GVISOR_BIN_DIR%/}/runsc" ]] \
    || return 1
  [[ "$(gvisor_privilege)" != none ]]
}

# Coding engines on a registered runsc below the release floor are refused here,
# not only at run time: the run stops before engines are turned on, with what to
# do. No runsc at all stays a warning (engines_warn_without_gvisor), and the
# dev/test override (PIPESHUB_ENGINES_WITHOUT_GVISOR=true) lets the run go on.
gvisor_engines_gate() { # args: engines_wanted(true|false) -> 0 to go on, 1 with GVISOR_GATE_REASON
  local verdict
  GVISOR_GATE_REASON=""
  [[ "$1" == true ]] || return 0
  ${GVISOR_RUNSC_REGISTERED:-false} || return 0
  verdict="$(gvisor_release_verdict "${GVISOR_RUNSC_RELEASE:-}")"
  [[ "$verdict" == ok ]] && return 0
  if [[ "${PIPESHUB_ENGINES_WITHOUT_GVISOR:-}" == true ]]; then
    warn "gVisor ${GVISOR_RUNSC_RELEASE:-of an unknown release} $(gvisor_release_problem "$verdict"). PIPESHUB_ENGINES_WITHOUT_GVISOR=true (dev and test only): coding engines run on hardened runc instead."
    return 0
  fi
  GVISOR_GATE_REASON="Docker's gVisor (runsc) ${GVISOR_RUNSC_RELEASE:-of an unknown release} $(gvisor_release_problem "$verdict"). Upgrade runsc to ${GVISOR_MIN_RELEASE} or later (deployment/docker-compose/GVISOR.md) and re-run, or turn coding engines off with ./install.sh --disable-engines"
  return 1
}

# Before anything is stopped (the Qdrant walk stops the app): a registered runsc
# this run will not upgrade, at a release the engine floor refuses, stops the
# run here, with the running stack untouched. One the installer upgrades in place
# goes on, and prepare_sandbox_plane gates on the release it upgraded to.
preflight_gvisor_engines() {
  case "${SANDBOX_PLAN:-}" in broker|migrate) ;; *) return 0 ;; esac
  [[ "$(engines_wanted)" == true ]] || return 0
  record_gvisor_release
  [[ "$(gvisor_release_verdict "${GVISOR_RUNSC_RELEASE:-}")" == ok ]] && return 0
  if gvisor_upgrades_in_place; then
    # The upgrade itself comes after the walk (runsc does not change before a
    # prompt that can still be declined); its download, the step that can fail,
    # is done and checked now.
    download_gvisor "$ARCH" && return 0
    # The dev/test override goes on without the upgrade, as it does on a runsc the installer does not upgrade.
    gvisor_engines_gate true && return 0
    refuse_gvisor_engines "the installer's gVisor needs upgrading to ${GVISOR_RELEASE} and its download failed (see above)" \
      "Nothing was stopped or changed."
  fi
  gvisor_engines_gate true || refuse_gvisor_engines "${GVISOR_GATE_REASON}" "Nothing was stopped or changed."
}

# Re-registers an installed runsc with its syscall filter, keeping the
# arguments it already has, and reloads Docker: a reload applies the new
# runtime arguments to new containers and leaves running ones alone.
harden_gvisor() { # args: runtimes_json sudo_prefix("" | sudo)
  local runtimes="$1" sudo="$2" path arg
  local args=()
  path="$(runsc_runtime_path "$runtimes")"
  [[ -n "$path" ]] || path="$(command -v runsc || true)"
  [[ -n "$path" ]] || { warn "Could not find the runsc Docker runs."; return 1; }
  while IFS= read -r arg; do
    case "$arg" in -oci-seccomp*|--oci-seccomp*|"") ;; *) args+=("$arg") ;; esac
  done < <(runsc_runtime_args "$runtimes")
  if ! $sudo "$path" install --runtime=runsc -- ${args[@]+"${args[@]}"} "${GVISOR_RUNTIME_ARGS[@]}" >/dev/null 2>&1; then
    warn "Could not register runsc with its syscall filter in /etc/docker/daemon.json."
    return 1
  fi
  if command -v systemctl >/dev/null 2>&1; then
    $sudo systemctl reload docker >/dev/null 2>&1 || true
  fi
  if ! runsc_filters_syscalls "$(docker info --format '{{json .Runtimes}}' 2>/dev/null || true)"; then
    warn "runsc is registered with --oci-seccomp, but Docker has not picked it up yet: reload Docker (sudo systemctl reload docker)."
    return 1
  fi
}

# What this run was asked to do about gVisor: auto, install or skip.
gvisor_choice() {
  local choice="${PIPESHUB_GVISOR:-auto}"
  $FLAG_INSTALL_GVISOR && choice=install
  $FLAG_SKIP_GVISOR && choice=skip
  echo "$choice"
}

# What this run may administer the host with: root, sudo or none.
gvisor_privilege() {
  if [[ $EUID -eq 0 ]]; then
    echo root
  elif command -v sudo >/dev/null 2>&1 && { sudo -n true 2>/dev/null || ! $FLAG_YES; }; then
    echo sudo
  else
    echo none
  fi
}

# Gathers the host facts for gvisor_plan, asks when interactive, installs.
# Never fails the install: without gVisor sandboxes run on hardened runc.
ensure_gvisor() { # args: sandbox_on(true|false)
  local os=other privilege sudo="" plan runtimes choice
  choice="$(gvisor_choice)"
  if $IS_LINUX; then os=linux; elif $IS_MACOS; then os=darwin; elif $IS_WINDOWS; then os=windows; fi
  privilege="$(gvisor_privilege)"
  [[ "$privilege" == sudo ]] && sudo=sudo
  runtimes="$(docker info --format '{{json .Runtimes}}' 2>/dev/null || true)"
  plan="$(gvisor_plan "$choice" "$1" "$os" "$IS_WSL" "$ARCH" "$runtimes" \
    "$(docker info --format '{{.OperatingSystem}}' 2>/dev/null || true)" \
    "$(docker info --format '{{json .SecurityOptions}}' 2>/dev/null || true)" \
    "${DOCKER_HOST:-}" "$privilege")"
  case "$plan" in
    present|harden) refresh_gvisor "$runtimes" "$sudo" "$privilege" || true ;;
  esac
  case "$plan" in
    present)
      GVISOR_STATE=present
      runsc_filters_syscalls "$runtimes" || GVISOR_STATE="present:unfiltered"
      ;;
    harden)
      GVISOR_STATE="present:unfiltered"
      # The same host-wide change as an install (daemon.json, a Docker reload): an explicit yes only.
      if $FLAG_YES && [[ "$choice" != install ]]; then
        info "gVisor runs without its own syscall filter; pass --install-gvisor to register runsc with --oci-seccomp."
        return 0
      fi
      if ! $FLAG_YES && [[ "$choice" != install ]]; then
        printf '\n  %sTurn on gVisor'"'"'s own syscall filter (runsc --oci-seccomp; reloads Docker, running containers keep running)?%s [Y/n]: ' "$BOLD" "$RESET"
        read -r _gvisor_reply
        [[ "${_gvisor_reply:-Y}" =~ ^[Yy] ]] || return 0
      fi
      info "Registering runsc with --oci-seccomp..."
      if harden_gvisor "$runtimes" "$sudo"; then
        GVISOR_STATE=present
        success "gVisor now filters each sandbox's syscalls with Docker's seccomp profile too."
      fi
      ;;
    install)
      # Installing edits /etc/docker/daemon.json and reloads the host's Docker: a
      # change outside this stack that --yes (accept the defaults) must not make.
      if $FLAG_YES && [[ "$choice" != install ]]; then
        GVISOR_STATE="skip:not_requested"
        info "gVisor not installed (non-interactive); pass --install-gvisor to install it. Sandboxes use hardened runc."
        return 0
      fi
      if ! $FLAG_YES && [[ "$choice" != install ]]; then
        printf '\n  %sInstall gVisor (runsc) so code sandboxes get their own kernel?%s [Y/n]: ' "$BOLD" "$RESET"
        read -r _gvisor_reply
        [[ "${_gvisor_reply:-Y}" =~ ^[Yy] ]] || { GVISOR_STATE="skip:declined"; return 0; }
      fi
      # Only a run that asked for coding engines installs host packages; elsewhere a missing bzip2 stays a warning.
      if [[ "${ENGINES_HOST_OK:-false}" == true ]] && ! ensure_gvisor_tools "$sudo"; then
        GVISOR_STATE="skip:missing_packages"
        return 0
      fi
      info "Installing gVisor ${GVISOR_RELEASE} and registering the runsc runtime with Docker..."
      if install_gvisor "$ARCH" "$sudo"; then
        GVISOR_STATE=present
        success "gVisor installed; the sandbox broker will run sandboxes on runsc."
      else
        GVISOR_STATE="skip:install_failed"
      fi
      ;;
    *) GVISOR_STATE="$plan" ;;
  esac
}

# The isolation sandboxes get on this host, for the summary.
sandbox_isolation_label() { # args: plan gvisor_state
  case "$1" in
    disabled) echo "off (run_code unavailable)"; return ;;
    keep)     echo "SANDBOX_MODE=${SANDBOX_MODE:-} (unchanged)"; return ;;
    docker)   echo "hardened Docker (runc) through the Docker API proxy (SANDBOX_MODE=docker): reduced isolation, shared host kernel"; return ;;
  esac
  if [[ "$2" == "present" ]]; then
    echo "gVisor (runsc) via the sandbox broker"
  elif [[ "$2" == "present:unfiltered" ]]; then
    echo "gVisor (runsc) via the sandbox broker, without its own syscall filter (see GVISOR.md, \"Syscall filter\")"
  else
    echo "hardened Docker (runc) via the sandbox broker: reduced isolation, shared host kernel"
  fi
}

# Whether this run starts coding engines: asked for now, or already on in .env.
engines_wanted() {
  if ${ENGINES_REQUESTED:-false} || [[ "$(env_unquoted HARNESS_ENGINE_RUNS)" == true ]]; then echo true; else echo false; fi
}

# Before the main `up`, with the app image current: gVisor where it applies,
# then the broker switch for an install still on docker.
prepare_sandbox_plane() {
  case "${SANDBOX_PLAN:-}" in
    broker|migrate)
      ensure_gvisor true
      record_gvisor_release
      gvisor_engines_gate "$(engines_wanted)" || refuse_gvisor_engines "${GVISOR_GATE_REASON}" ""
      persist_gvisor_release
      if [[ "$SANDBOX_PLAN" == "migrate" ]]; then
        migrate_sandbox_to_broker
      fi
      info "Code isolation: $(sandbox_isolation_label "$SANDBOX_PLAN" "$GVISOR_STATE")"
      ;;
    *) info "Code isolation: $(sandbox_isolation_label "${SANDBOX_PLAN:-}" "")" ;;
  esac
}

# ── Coding engines (--enable-engines / --disable-engines) ─────────────────────
# Engines run in the agent harness, in sandboxes the broker starts (under gVisor in production), from the images
# backend/python/harness_engines/allowlist.json pins. These steps touch only what engines need, so an install that
# does not use them runs as before, and none of them recreates a data store.
ENGINE_KINDS=(opencode codex)
ENGINES_SRC_DIR="${SCRIPT_DIR}/.engines-src"
ENGINES_PLANE_SERVICES=(docker-socket-proxy egress-proxy sandbox-broker)
# Set when engines_prepare_for_launch turns engines on for a launch whose broker no earlier step saw healthy: before
# the launch the broker cannot be checked (it needs the stores the launch starts), so engines_check_broker_after_launch
# checks it once the stack is up.
ENGINES_CHECK_BROKER_AFTER_LAUNCH=false
STATEFUL_SERVICES=(mongodb redis postgres qdrant neo4j arango etcd)

# Why this install cannot run coding engines, or nothing when it can.
engines_unsupported_reason() { # args: capabilities harness_switch(true|false) deploy_type sandbox_mode("__unset__" when absent)
  if no_broker_override; then
    echo "coding engines need the sandbox broker, which cannot run with an external Redis or on PostgreSQL alone (PIPESHUB_COMPOSE_OVERRIDES)"; return
  fi
  if ! image_can sandbox-broker "$1" || ! image_can agent-harness "$1"; then
    echo "this app version has no coding engines; upgrade first (./install.sh --upgrade)"; return
  fi
  if [[ "$2" != true ]]; then
    echo "the agent harness is off on this install (AGENT_HARNESS_WORKER_ENABLED=false in .env or the environment, or PIPESHUB_AGENT_HARNESS=off) and coding engines run in it; turn both on in one run: PIPESHUB_AGENT_HARNESS=on ./install.sh --upgrade --enable-engines"
    return
  fi
  case "$4" in
    broker|docker|__unset__)
      if [[ "$3" == eval && "$4" == __unset__ ]]; then
        echo "an eval deployment has no code execution; coding engines need the sandbox broker (./install.sh --reconfigure, slim or full)"
      fi ;;
    "") echo "code execution is off on this install (SANDBOX_MODE is blank); coding engines need the sandbox broker (./install.sh --reconfigure, slim or full)" ;;
    *)  echo "this install runs code on SANDBOX_MODE=$4; coding engines need the sandbox broker (set SANDBOX_MODE=broker in .env and re-run)" ;;
  esac
}

# The wizard's default answer: on when PIPESHUB_ENGINES (the environment or .env) says so, or .env already runs them.
engines_saved_choice() { # -> on|off
  local v
  v="$(printf '%s' "${PIPESHUB_ENGINES:-$(env_unquoted PIPESHUB_ENGINES)}" | tr '[:upper:]' '[:lower:]')"
  case "$v" in
    on|true|yes|1) echo on; return ;;
    off|false|no|0) echo off; return ;;
  esac
  if [[ "$(env_unquoted HARNESS_ENGINE_RUNS)" == true ]]; then echo on; else echo off; fi
}

# On in .env, or in the shell's HARNESS_ENGINE_RUNS: an exported value wins over .env's when Compose restarts the app.
engines_on_at_restart() {
  engines_previously_on || [[ "${HARNESS_ENGINE_RUNS:-false}" != false ]]
}

# Where an app image keeps its release's engine allowlist.
ENGINES_IMAGE_ALLOWLIST=/app/python/harness_engines/allowlist.json

# What .env (the file the stack was started with) says about coding engines, for the summaries. Whether the release has
# arm64 engines takes running its app image, so only the summary after the signature check asks (arg: verified).
engines_state_line() { # args: [verified]
  local pins=""
  if [[ "$(env_unquoted HARNESS_ENGINE_RUNS)" == true ]]; then
    echo "on (HARNESS_ENGINE_RUNS=true)"; return
  fi
  if [[ "${1:-}" == verified && "$(engines_build_arch)" == arm64 ]]; then
    pins="$(engines_allowlist_in_image "$(engines_app_image)" "$ENGINES_IMAGE_ALLOWLIST" </dev/null 2>/dev/null || true)"
  fi
  if [[ -n "$(engines_build_arch_gap "$pins")" ]]; then
    echo "off (their images need x86_64)"
  else
    echo "off (./install.sh --enable-engines turns them on)"
  fi
}

engines_previously_on() {
  [[ "$(env_unquoted PIPESHUB_ENGINES)" == on || "$(env_unquoted HARNESS_ENGINE_RUNS)" == true ]]
}

# The harness switch the app's restart would run with. Compose prefers the environment's AGENT_HARNESS_WORKER_ENABLED
# to .env's, and .env was sourced over the environment, so the shell's copy is what the app gets; PIPESHUB_AGENT_HARNESS
# changes .env only on an install or an upgrade.
engines_restart_harness() { # -> true|false
  case "$(printf '%s' "${PIPESHUB_AGENT_HARNESS:-}" | tr '[:upper:]' '[:lower:]')" in
    off|false|no|0) echo false; return ;;
  esac
  if [[ "${AGENT_HARNESS_WORKER_ENABLED:-true}" == true ]]; then echo true; else echo false; fi
}

# The .env lines the wizard writes for coding engines: none unless engines were turned on or off.
engines_env_block() { # args: on|off|""
  case "$1" in
    on)  printf '%s\n' "# Coding engines (./install.sh --enable-engines / --disable-engines): the worker runs them in broker sandboxes." \
           "PIPESHUB_ENGINES=on" "HARNESS_ENGINE_RUNS=true" ;;
    off) printf '%s\n' "# Coding engines (./install.sh --enable-engines / --disable-engines): off." \
           "PIPESHUB_ENGINES=off" "HARNESS_ENGINE_RUNS=false" ;;
  esac
}

# Writes KEY=VALUE only when .env says otherwise, and keeps the shell's copy (exported when .env was sourced) equal,
# since Compose prefers the shell's value to --env-file's.
engines_set_env() { # args: key value
  printf -v "$1" '%s' "$2"
  export "${1?}"
  [[ "$(env_unquoted "$1")" == "$2" ]] && return 0
  persist_env_var "$1" "$2"
  ENGINES_ENV_CHANGED=true
  info "${1}=${2} written to ${ENV_FILE}."
}

# The files the engine steps hand Compose: COMPOSE_FILE from .env when it names any (as a bare `docker compose`
# here would read them), then every PIPESHUB_COMPOSE_OVERRIDES file it does not name; else the installer's own list.
# "no-ca" leaves the CA override out and as it is, for a check that can still refuse the run (apply_ca_settings adds it back).
engines_compose_files() { # args: [no-ca]
  local sep="${SAVED_COMPOSE_PATH_SEPARATOR:-:}" entry f have i
  local files=() entries=()
  [[ -n "${SAVED_COMPOSE_FILE:-}" ]] || return 0
  IFS="$sep" read -r -a entries <<< "$SAVED_COMPOSE_FILE"
  for entry in "${entries[@]}"; do
    [[ -n "$entry" ]] || continue
    [[ -f "$entry" ]] || die "COMPOSE_FILE in ${ENV_FILE} names ${entry}, which is not in ${SCRIPT_DIR}."
    [[ "${1:-}" != no-ca || ! "$entry" -ef "$CA_COMPOSE_FILE" ]] || continue
    files+=(-f "$entry")
  done
  for (( i = 3; i < ${#BASE_COMPOSE_FILES[@]}; i += 2 )); do
    f="${BASE_COMPOSE_FILES[i]}"; have=false
    for entry in "${entries[@]}"; do [[ "$entry" == "$f" ]] && have=true; done
    $have || files+=(-f "$f")
  done
  # The CA override is not in BASE_COMPOSE_FILES; without it an engine restart recreates the app with no custom CAs.
  if (( ${#files[@]} > 0 )) && [[ "${1:-}" != no-ca && -f "$CA_COMPOSE_FILE" ]]; then
    have=false
    for entry in "${entries[@]}"; do [[ "$entry" -ef "$CA_COMPOSE_FILE" ]] && have=true; done
    $have || files+=(-f "$CA_COMPOSE_FILE")
  fi
  (( ${#files[@]} > 0 )) || return 0
  COMPOSE_FILES=("${files[@]}")
  COMPOSE_FILES_SHOWN="$(printf '%q ' "${files[@]}")"
  COMPOSE_FILES_SHOWN="${COMPOSE_FILES_SHOWN% }"
  # These files can hold a parsing service the installer's own list does not, which then needs the CAs too.
  [[ "${1:-}" == no-ca || ! -f "$CA_COMPOSE_FILE" ]] || write_ca_compose_file "$CA_COMPOSE_FILE"
}

engines_compose() { docker compose "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE" "$@"; }

# SERVICE's running container id, or nothing when it is not running. A lookup that fails is not "not running": the run
# stops, since nothing after it can tell what the stack runs. Call it outside a command substitution, which would only
# end the subshell: it sets ENGINES_CID.
engines_container_id() { # args: service
  ENGINES_CID="$(engines_compose ps -q "$1" 2>/dev/null)" \
    || die "Could not read how ${1} was started (docker compose ps failed); coding engines stay off. Re-run ./install.sh --enable-engines once Docker answers."
  ENGINES_CID="${ENGINES_CID%%$'\n'*}"
}

engines_service_running() { # args: service
  engines_container_id "$1"
  [[ -n "$ENGINES_CID" ]]
}

# A data store's container must keep the image it runs: when the files this run reads would give it another one (an
# override left out, a pin changed), stop before any `up`, so nothing can recreate it on that image. A stopped one
# counts too (-a): the combined upgrade's `up` would start it on the new image.
check_stateful_images() {
  local svc cid running want
  for svc in "${STATEFUL_SERVICES[@]}"; do
    cid="$(engines_compose ps -aq "$svc" 2>/dev/null | sed -n 1p)"
    [[ -n "$cid" ]] || continue
    running="$(docker inspect --format '{{.Config.Image}}' "$cid" 2>/dev/null)" || continue
    want="$(engines_compose config --images "$svc" 2>/dev/null | sed -n 1p)" || want=""
    [[ -n "$want" && -n "$running" ]] || continue
    if [[ "$want" != "$running" ]]; then
      die "${svc} runs ${running}, but the compose files this run reads (${COMPOSE_FILES_SHOWN}) would run ${want}. Nothing was changed: the installer does not recreate a data store on another image. Make COMPOSE_FILE or PIPESHUB_COMPOSE_OVERRIDES in .env name the files this stack was started with, then re-run."
    fi
  done
}

# --upgrade --enable-engines, before anything is written (the requested tag included): whether the release it moves
# to can run engines, and the compose files and data-store guard the engine-only path uses, so the upgrade reads the
# admin's COMPOSE_FILE and cannot recreate a store on another image.
engines_check_upgrade() {
  local IMAGE_TAG="${CLI_VERSION:-${PIPESHUB_VERSION:-${IMAGE_TAG:-}}}" reason
  reason="$(engines_unsupported_reason "$(app_image_capabilities)" "$(_unquote "$(agent_harness_switch)")" \
    "${DEPLOY_TYPE:-}" "${SANDBOX_MODE-__unset__}")"
  [[ -z "$reason" ]] || die "Coding engines: ${reason}. Nothing was changed."
  engines_compose_files no-ca
  check_stateful_images
}

# Whether the app container must be recreated to run with HARNESS_ENGINE_RUNS=<value> (and, on, on the broker).
engines_app_env_differs() { # args: true|false
  local cid env
  cid="$(engines_compose ps -q pipeshub-ai 2>/dev/null | sed -n 1p)"
  [[ -n "$cid" ]] || return 0
  env="$(docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$cid" 2>/dev/null)" || return 0
  env=$'\n'"${env}"$'\n'
  [[ "$env" == *$'\n'"HARNESS_ENGINE_RUNS=$1"$'\n'* ]] || return 0
  if [[ "$1" == true && "$env" != *$'\n'"SANDBOX_MODE=broker"$'\n'* ]]; then return 0; fi
  return 1
}

# SERVICE's container environment (one VAR=value a line) in ENGINES_ENV, "" when SERVICE is not running. A lookup or
# an inspect that fails stops the run: an outage is not "not running", and nothing after it could tell what runs.
engines_service_env() { # args: service
  engines_container_id "$1"
  ENGINES_ENV=""
  [[ -n "$ENGINES_CID" ]] || return 0
  ENGINES_ENV="$(docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$ENGINES_CID" 2>/dev/null)" \
    || die "Could not read how ${1} was started (docker inspect failed); coding engines stay off. Re-run ./install.sh --enable-engines once Docker answers."
}

# KEY's value in an ENGINES_ENV listing, "" when absent. Read into a variable, never printed: it can be a credential.
engines_env_get() { # args: env key
  local line val=""
  while IFS= read -r line; do
    [[ "$line" == "$2="* ]] && val="${line#*=}"
  done <<< "$1"
  printf '%s' "$val"
}

# A refused release stops the run, but a broker started with another one would go on stamping the sandboxes it
# starts on this runsc with that release, and adopt them once runsc is upgraded. So a running broker that reports
# another release is first recreated, on the image it runs, with the refused one, which takes gVisor from engines.
# A broker whose image predates the release floor (no gvisor-release-floor capability) offers gVisor whatever the
# release: it is stopped instead.
refuse_gvisor_engines() { # args: reason tail(what the run left as it was)
  local image caps
  engines_service_env sandbox-broker
  [[ -n "$ENGINES_CID" ]] || die "Coding engines: $1.${2:+ $2}"
  caps="$(docker inspect --format "{{ index .Config.Labels \"${APP_IMAGE_CAPABILITIES_LABEL}\" }}" "$ENGINES_CID" 2>/dev/null)" || caps=""
  if [[ ",${caps}," != *",gvisor-release-floor,"* ]]; then
    engines_compose stop sandbox-broker \
      || die "Coding engines: $1. The sandbox broker runs an image that does not check the gVisor release and could not be stopped (output above): stop it (docker compose ${COMPOSE_FILES_SHOWN:-} -p ${PROJECT_NAME:-} stop sandbox-broker) until runsc is upgraded."
    die "Coding engines: $1. Only the sandbox broker was stopped: its image does not check the gVisor release. Code execution and coding engines wait until runsc is upgraded and this installer is run again."
  fi
  [[ "$(engines_env_get "$ENGINES_ENV" "$GVISOR_RELEASE_ENV")" != "${GVISOR_RUNSC_RELEASE:-}" ]] || die "Coding engines: $1.${2:+ $2}"
  persist_gvisor_release
  image="$(docker inspect --format '{{.Image}}' "$ENGINES_CID" 2>/dev/null)" || image=""
  if [[ -n "$image" ]] && PIPESHUB_APP_PINNED="$image" engines_compose up -d --no-deps sandbox-broker; then
    die "Coding engines: $1. Only the sandbox broker was restarted, with ${GVISOR_RELEASE_ENV}=${GVISOR_RUNSC_RELEASE:-}, so it starts no engine on that gVisor."
  fi
  die "Coding engines: $1. The sandbox broker still reports another gVisor release and could not be restarted (output above): stop it (docker compose ${COMPOSE_FILES_SHOWN:-} -p ${PROJECT_NAME:-} stop sandbox-broker) until runsc is upgraded."
}

# Whether SERVICE's running container was started with KEY at another value than VALUE (a missing KEY reads as empty).
# Not running: nothing to recreate. A failed lookup stops the run (engines_service_env).
engines_env_differs() { # args: service key value
  engines_service_env "$1"
  [[ -n "$ENGINES_CID" ]] || return 1
  [[ "$(engines_env_get "$ENGINES_ENV" "$2")" != "$3" ]]
}

# The EXIT trap of --enable-engines once the move to the broker has written SANDBOX_MODE=broker and the proxy may no
# longer admit the app's Docker API credential. Any failing exit after that point (a die in any helper, a lookup that
# fails) restarts the app the way .env now says, with coding engines explicitly off, so an app still running as
# SANDBOX_MODE=docker does not lose code execution. A successful run clears the trap first.
engines_recover_after_move() {
  local status="${1-$?}" steps
  trap 'release_upgrade_lock "$SCRIPT_DIR"' EXIT
  (( status == 0 )) && exit 0
  # After a save that could not be put back, .env may be partial: neither saved over the copy nor started from.
  if steps="$(env_copy_left "run ./install.sh --upgrade (or --disable-engines) again")"; then
    error "$steps"
    exit "$status"
  fi
  warn "Code execution has moved to the sandbox broker (SANDBOX_MODE=broker in ${ENV_FILE}); restarting the app that way, with coding engines off..."
  # Written and exported: Compose prefers an exported value to .env, and .env may not name the key yet.
  engines_set_env HARNESS_ENGINE_RUNS false
  engines_set_env PIPESHUB_ENGINES off
  engines_compose up -d --no-deps pipeshub-ai \
    || warn "Could not restart pipeshub-ai either; start it with: docker compose ${COMPOSE_FILES_SHOWN} -p ${PROJECT_NAME} up -d --no-deps pipeshub-ai"
  exit "$status"
}

# The broker reaches Docker only through the proxy, and --no-deps waits for nothing, so each one is started and
# checked in turn; the stores they depend on are already running and are left alone.
engines_start_plane() {
  local svc
  for svc in "${ENGINES_PLANE_SERVICES[@]}"; do
    engines_compose up -d --no-deps "$svc" || return 1
    [[ "$svc" == sandbox-broker ]] || wait_service_healthy "$svc" 60 || true
  done
  wait_service_healthy sandbox-broker "$SANDBOX_BROKER_WAIT_SECS"
}

engines_app_image() { printf '%s' "${PIPESHUB_APP_PINNED:-${APP_IMAGE_REPO}:${IMAGE_TAG:-latest}}"; }

# Prints "image<TAB>entry" for each kind named, in that order: the kind's first entry (its default version) and that
# entry as canonical JSON, so two allowlists print the same exactly when they pin the same images the same way.
# Exit 3: no allowlist at that path ("-" reads stdin).
ENGINES_ALLOWLIST_PY='
import json, sys
path, kinds = sys.argv[1], sys.argv[2:]
try:
    data = sys.stdin.read() if path == "-" else open(path).read()
except FileNotFoundError:
    sys.exit(3)
engines = json.loads(data)["engines"]
for kind in kinds:
    entry = next((e for e in engines if e.get("kind") == kind), None)
    if entry is None or not entry.get("image"):
        sys.exit(f"{kind} is not in the allowlist")
    print(entry["image"] + "\t" + json.dumps(entry, sort_keys=True, separators=(",", ":")))
'

# The allowlist read with the app image's own python, so the host needs none: --pull=never, since a pull would fetch
# an image other than the one this install runs (or need a network an air-gapped host lacks). args: image path|-
engines_allowlist_in_image() {
  docker run --rm -i --pull=never --network none --entrypoint python "$1" -I -c "$ENGINES_ALLOWLIST_PY" "$2" \
    "${ENGINE_KINDS[@]}"
}

# ADR-OPS-01 D9: with HARNESS_ENGINE_IMAGE_REGISTRY set the worker asks for, and the broker allows, {registry}/{name}
# (harness_engines/release.py run_image: the value stripped of blanks and trailing slashes); else the bare name.
engines_registry() {
  local r="${HARNESS_ENGINE_IMAGE_REGISTRY:-}"
  r="${r#"${r%%[![:space:]]*}"}"
  r="${r%"${r##*[![:space:]]}"}"
  while [[ "$r" == */ ]]; do r="${r%/}"; done
  printf '%s' "$r"
}

engines_effective_images() { # args: newline-separated allowlist images -> the names the worker runs
  local reg img
  reg="$(engines_registry)"
  while IFS= read -r img; do
    [[ -n "$img" ]] || continue
    if [[ -n "$reg" ]]; then printf '%s/%s\n' "$reg" "$img"; else printf '%s\n' "$img"; fi
  done <<< "$1"
}

engines_missing_images() { # args: newline-separated images -> the ones this Docker host lacks
  local img
  while IFS= read -r img; do
    [[ -n "$img" ]] || continue
    docker image inspect "$img" >/dev/null 2>&1 || printf '%s\n' "$img"
  done <<< "$1"
}

# The checkout's root when this installer runs from one, or nothing (a curl install).
engines_repo_root() {
  local root
  root="$(cd "${SCRIPT_DIR}/../.." 2>/dev/null && pwd)" || return 0
  if [[ "$root/deployment/docker-compose" -ef "$SCRIPT_DIR" && -f "$root/deployment/sandbox-images/engine-build.sh" \
        && -f "$root/backend/python/harness_engines/allowlist.json" ]]; then
    printf '%s' "$root"
  fi
}

# The architecture Docker builds images for here, by Docker's name (amd64 when it does not say). Docker is asked, not
# uname: a daemon can run on another machine. DOCKER_DEFAULT_PLATFORM=linux/amd64 builds under emulation.
engines_build_arch() {
  local arch="${DOCKER_DEFAULT_PLATFORM:-}"
  if [[ -n "$arch" ]]; then arch="${arch#linux/}"; arch="${arch%%/*}"
  else arch="$(docker info --format '{{.Architecture}}' 2>/dev/null || true)"; fi
  case "$arch" in ""|x86_64|amd64) echo amd64 ;; aarch64|arm64) echo arm64 ;; *) echo "$arch" ;; esac
}

# That architecture when the release has no engine images for it, or nothing. The release's own allowlist says (each
# entry's `platforms`): this installer also installs older releases, whose engines are x86_64 only. Without the allowlist
# (the app image is not here, or its signature is not checked yet) arm64 counts as supported; engines_ensure_images
# reads it later.
engines_build_arch_gap() { # args: [allowlist lines, as ENGINES_ALLOWLIST_PY prints them]
  local arch pins="${1:-}"
  arch="$(engines_build_arch)"
  [[ "$arch" != amd64 ]] || return 0
  if [[ "$arch" == arm64 ]]; then
    if [[ -z "$pins" ]] || ! grep -qv '"platforms":{.*"arm64":{' <<< "$pins"; then return 0; fi
  fi
  echo "$arch"
}

# Why the wizard does not offer coding engines on this machine, or nothing. Only what no answer to its questions can
# change: a Linux Docker Engine without gVisor is offered it. An app image already here may be one this run replaces, so
# whether the release has arm64 engines is left to engines_ensure_images.
engines_host_reason() {
  local arch
  arch="$(engines_build_arch)"
  case "$arch" in
    amd64|arm64) ;;
    *) echo "their images are built for x86_64 and arm64 only, and Docker here runs ${arch}"; return ;;
  esac
  [[ "${PIPESHUB_ENGINES_WITHOUT_GVISOR:-$(env_unquoted PIPESHUB_ENGINES_WITHOUT_GVISOR)}" == true ]] && return 0
  if $IS_MACOS || $IS_WINDOWS || $IS_WSL \
      || [[ "$(docker info --format '{{.OperatingSystem}}' 2>/dev/null || true)" == *"Docker Desktop"* ]] \
      || [[ "$(docker info --format '{{json .SecurityOptions}}' 2>/dev/null || true)" == *rootless* ]]; then
    [[ "$(docker info --format '{{json .Runtimes}}' 2>/dev/null || true)" == *'"runsc"'* ]] \
      || echo "they run under gVisor, which needs a Linux server with Docker Engine, not rootless"
  fi
}

# Prints the one thing missing to build the engine images here, or nothing. engine-build.sh reads the allowlist with
# python3, checks the downloads with sha256sum and unpacks them with tar on the host.
engines_build_host_gap() {
  local host code tool
  command -v curl >/dev/null 2>&1 || { echo "curl"; return; }
  docker build --help >/dev/null 2>&1 || { echo "docker build"; return; }
  python3 -c 'import json' >/dev/null 2>&1 || { echo "python3"; return; }
  for tool in sha256sum tar; do
    command -v "$tool" >/dev/null 2>&1 || { echo "$tool"; return; }
  done
  for host in github.com pypi.org registry.npmjs.org; do
    code="$(curl -s -o /dev/null -m 15 -w '%{http_code}' "https://${host}/" 2>/dev/null || true)"
    [[ "$code" =~ ^[1-5][0-9][0-9]$ ]] || { echo "a route to ${host}"; return; }
  done
}

# A curl install has only docker-compose.yml and this script: copy the engine build files out of the pinned app image
# (which carries them from engine-build-files on) into ENGINES_SRC_DIR, in the repository's layout engine-build.sh reads
# from its own ../.. (the allowlist and the pipeshub/ package). Nothing is downloaded, so the files are the release's
# own, verified with the image; docker cp keeps codex/tools the symlink to opencode/tools it is.
engines_copy_source() { # args: app image -> 0, 1 (not copied) or 2 (copied, but a build file is missing)
  local image="$1" id cid tmp ok=true
  id="$(docker image inspect "$image" --format '{{.Id}}' 2>/dev/null || true)"
  [[ -n "$id" ]] || return 1
  if [[ "$(cat "${ENGINES_SRC_DIR}/SOURCE_IMAGE" 2>/dev/null || true)" == "$id" \
        && -f "${ENGINES_SRC_DIR}/deployment/sandbox-images/engine-build.sh" ]]; then
    return 0
  fi
  tmp="$(mktemp -d "${SCRIPT_DIR}/.engines-src.XXXXXX")" || return 1
  cid="$(docker create --pull=never --network none "$image" 2>/dev/null || true)"
  [[ -n "$cid" ]] || { rm -rf "$tmp"; return 1; }
  mkdir -p "${tmp}/src/deployment" "${tmp}/src/backend/python/harness_engines"
  docker cp "${cid}:/app/engine-src/deployment/sandbox-images" "${tmp}/src/deployment/" >/dev/null 2>&1 || ok=false
  docker cp "${cid}:${ENGINES_IMAGE_ALLOWLIST}" "${tmp}/src/backend/python/harness_engines/" >/dev/null 2>&1 || ok=false
  docker cp "${cid}:/app/python/harness_engines/pipeshub" "${tmp}/src/backend/python/harness_engines/" >/dev/null 2>&1 || ok=false
  docker rm -f "$cid" >/dev/null 2>&1 || true
  if ! $ok || [[ ! -f "${tmp}/src/deployment/sandbox-images/engine-build.sh" ]]; then
    rm -rf "$tmp"; return 1
  fi
  # An image whose build dropped some of them (a .dockerignore pattern) would fail half-way through a build.
  if [[ ! -f "${tmp}/src/deployment/sandbox-images/check-build-files.sh" ]] \
      || ! sh "${tmp}/src/deployment/sandbox-images/check-build-files.sh" "${tmp}/src/backend/python/harness_engines" \
        "${ENGINE_KINDS[@]}" </dev/null; then
    rm -rf "$tmp"; return 2
  fi
  printf '%s\n' "$id" >"${tmp}/src/SOURCE_IMAGE"
  rm -rf "$ENGINES_SRC_DIR"
  mv "${tmp}/src" "$ENGINES_SRC_DIR" || { rm -rf "$tmp"; return 1; }
  rm -rf "$tmp"
}

# Whether engines can run on Docker's architecture here, asked before gVisor is installed for them: the images can be
# built, or are loaded, or come from a registry. What it cannot read, engines_ensure_images reports.
engines_arch_ready() { # args: [build] when the app image is built from this checkout next -> 0, or 1 with the reason in ENGINES_FAIL
  local arch pins
  [[ "$(engines_build_arch)" != amd64 && -z "$(engines_registry)" ]] || return 0
  if [[ "${1:-}" == build ]]; then
    pins="$(python3 -I -c "$ENGINES_ALLOWLIST_PY" "$(engines_repo_root)/backend/python/harness_engines/allowlist.json" \
      "${ENGINE_KINDS[@]}" </dev/null 2>/dev/null)" || return 0
  else
    pins="$(engines_allowlist_in_image "$(engines_app_image)" "$ENGINES_IMAGE_ALLOWLIST" </dev/null 2>/dev/null)" || return 0
  fi
  arch="$(engines_build_arch_gap "$pins")"
  [[ -n "$arch" ]] || return 0
  [[ -n "$(engines_missing_images "$(printf '%s\n' "$pins" | cut -f1)")" ]] || return 0
  ENGINES_FAIL="$(engines_arch_refusal "$arch")"
  return 1
}

# Before a launch sets gVisor up: engines that cannot run here do not get it installed for them, nor its host packages.
# --install-gvisor given by itself still does. engines_prepare_for_launch then says why engines stay off.
engines_gvisor_request() { # args: [build], as for engines_arch_ready
  $ENGINES_REQUESTED || return 0
  engines_arch_ready "${1:-}" && return 0
  ENGINES_HOST_OK=false
  if $GVISOR_FOR_ENGINES; then FLAG_INSTALL_GVISOR=false; fi
}

engines_arch_refusal() { # args: arch
  echo "this release builds the engine images for x86_64 only, and Docker here runs $1; upgrade PipesHub, or run coding engines on an x86_64 server"
}

# Every engine's run image on this Docker host, as the worker names it: present ones are kept (an air-gapped host
# loads them first), the missing ones pulled from HARNESS_ENGINE_IMAGE_REGISTRY when it is set, else built with
# engine-build.sh. Which images is the app image's allowlist (the one its worker reads), except for a local build
# whose app image is built from this checkout (arg "build", or IMAGE_SOURCE=local with no app image yet). The build
# files are a checkout that pins exactly those images, else the app image's own (engine-build-files); anything else is
# refused before a setting changes. 0, or 1 with the reason in ENGINES_FAIL. Sets ENGINE_IMAGES, ENGINES_BUILT,
# ENGINES_PULLED, and ENGINES_ARCH_GAP (engines_build_arch_gap of the release it read).
engines_ensure_images() { # args: [build]
  local root image pins="" checkout="" wanted effective absent src="" gap arch img kind i=0 rc=0 tags
  ENGINES_FAIL=""; ENGINE_IMAGES=""; ENGINES_BUILT=""; ENGINES_PULLED=""; ENGINES_ARCH_GAP=""
  root="$(engines_repo_root)"
  image="$(engines_app_image)"
  if [[ "${1:-}" == build ]] || { [[ "${IMAGE_SOURCE:-prebuilt}" == local ]] && ! docker image inspect "$image" >/dev/null 2>&1; }; then
    [[ -n "$root" ]] || { ENGINES_FAIL="IMAGE_SOURCE=local builds the app from a clone of the repository, and ${SCRIPT_DIR} is not in one"; return 1; }
    # No app image to read it with yet: building from source needs the host's python3 anyway (engine-build.sh).
    python3 -c 'import json' >/dev/null 2>&1 \
      || { ENGINES_FAIL="python3 is needed to read ${root}/backend/python/harness_engines/allowlist.json before the app image is built from it; install it, or build the app first (./install.sh --upgrade) and re-run"; return 1; }
    pins="$(python3 -I -c "$ENGINES_ALLOWLIST_PY" "${root}/backend/python/harness_engines/allowlist.json" \
      "${ENGINE_KINDS[@]}" </dev/null)" \
      || { ENGINES_FAIL="could not read ${root}/backend/python/harness_engines/allowlist.json"; return 1; }
    src="$root"
  else
    if ! docker image inspect "$image" >/dev/null 2>&1; then
      ENGINES_FAIL="the app image ${image} is not present locally, and its allowlist names the engine images its worker runs; pull or load it first (./install.sh --upgrade)"
      return 1
    fi
    pins="$(engines_allowlist_in_image "$image" "$ENGINES_IMAGE_ALLOWLIST" </dev/null 2>/dev/null)" || rc=$?
    if (( rc == 3 )); then
      ENGINES_FAIL="${image} has no engine allowlist (${ENGINES_IMAGE_ALLOWLIST}); upgrade PipesHub (./install.sh --upgrade)"
      return 1
    elif (( rc != 0 )) || [[ -z "$pins" ]]; then
      ENGINES_FAIL="could not read the engine allowlist in ${image} with its own python"
      return 1
    fi
  fi
  wanted="$(printf '%s\n' "$pins" | cut -f1)"
  effective="$(engines_effective_images "$wanted")"
  absent="$(engines_missing_images "$effective")"
  if [[ -z "$absent" ]]; then
    ENGINE_IMAGES="$effective"
    return 0
  fi
  arch="$(engines_build_arch_gap "$pins")"
  ENGINES_ARCH_GAP="$arch"
  if [[ -n "$(engines_registry)" ]]; then
    # A build makes the bare name, which the worker does not run once a registry is set.
    while IFS= read -r img; do
      [[ -n "$img" ]] || continue
      info "Pulling ${img} from HARNESS_ENGINE_IMAGE_REGISTRY..."
      if ! docker pull "$img" >/dev/null 2>&1; then
        ENGINES_FAIL="HARNESS_ENGINE_IMAGE_REGISTRY is set, so the worker runs ${img}, which is neither on this host nor pullable from that registry; push the engine images there under those names, or docker load them here (air-gapped-install.md)${arch:+. This release builds them for x86_64 only, and Docker here runs ${arch}}"
        return 1
      fi
      ENGINES_PULLED="${ENGINES_PULLED:+$ENGINES_PULLED }${img}"
    done <<< "$absent"
    ENGINE_IMAGES="$effective"
    return 0
  fi
  if [[ -n "$arch" ]]; then
    ENGINES_FAIL="$(engines_arch_refusal "$arch")"
    return 1
  fi
  if [[ -z "$src" && -n "$root" ]]; then
    checkout="$(engines_allowlist_in_image "$image" - <"${root}/backend/python/harness_engines/allowlist.json" 2>/dev/null || true)"
    [[ "$checkout" == "$pins" ]] && src="$root"
  fi
  if [[ -z "$src" ]] && ! image_can engine-build-files "$(app_image_capabilities)"; then
    tags="$(printf '%s' "$wanted" | tr '\n' ' ')"
    if [[ -n "$root" ]]; then
      ENGINES_FAIL="the checkout at ${root} pins other engine images than ${image} runs (${tags% }), and ${image} does not carry its own build files; check out the release the app runs, or build those images elsewhere and docker load them (air-gapped-install.md)"
    else
      ENGINES_FAIL="${image} does not carry the engine build files; upgrade PipesHub, run --enable-engines from a clone of the repository at the release the app runs, or build the images elsewhere and docker load them (air-gapped-install.md)"
    fi
    return 1
  fi
  gap="$(engines_build_host_gap)"
  if [[ -n "$gap" ]]; then
    ENGINES_FAIL="building the engine images needs ${gap}, which this host lacks; or build them on a connected host and docker load them here (air-gapped-install.md)"
    return 1
  fi
  if [[ -z "$src" ]]; then
    engines_copy_source "$image" || rc=$?
    if (( rc == 2 )); then
      ENGINES_FAIL="${image} lacks some of the engine build files (listed above), so the engine images cannot be built from it; build them on a host with a clone of the repository at the release the app runs and docker load them here (air-gapped-install.md)"
      return 1
    elif (( rc != 0 )); then
      ENGINES_FAIL="could not copy the engine build files out of ${image}"; return 1
    fi
    src="$ENGINES_SRC_DIR"
  fi
  while IFS= read -r img; do
    kind="${ENGINE_KINDS[i]}"; i=$(( i + 1 ))
    docker image inspect "$img" >/dev/null 2>&1 && continue
    info "Building ${img} with engine-build.sh ${kind} (downloads the pinned ${kind} release; a few minutes)..."
    if ! sh "${src}/deployment/sandbox-images/engine-build.sh" "$kind" </dev/null; then
      ENGINES_FAIL="engine-build.sh ${kind} failed (output above)"; return 1
    fi
    docker image inspect "$img" >/dev/null 2>&1 || { ENGINES_FAIL="engine-build.sh ${kind} did not produce ${img}"; return 1; }
    ENGINES_BUILT="${ENGINES_BUILT:+$ENGINES_BUILT }${img}"
  done <<< "$wanted"
  ENGINE_IMAGES="$effective"
}

# CC-VERSIONS: the Claude Code versions an allowlist accepts (`supply: admin`, D29), newest first, one per line:
# "version<TAB>binaryDigest<TAB>image<TAB>entry as canonical JSON". Exit 3: no allowlist at that path ("-" reads stdin).
CLAUDE_CODE_ACCEPTED_PY='
import json, sys
path = sys.argv[1]
try:
    data = sys.stdin.read() if path == "-" else open(path).read()
except FileNotFoundError:
    sys.exit(3)
for entry in json.loads(data)["engines"]:
    if entry.get("kind") == "claude_code" and entry.get("supply") == "admin":
        print("\t".join((entry["version"], entry["binaryDigest"], entry["image"],
                         json.dumps(entry, sort_keys=True, separators=(",", ":")))))
'

# Finds the admin's claude binary and hashes it; never runs it. The accepted versions on stdin (CLAUDE_CODE_ACCEPTED_PY's
# lines). args: PATH or "" (then the newest file named as a version in the versions folder, preferring one accepted).
# Prints "ok version path digest" (the digest is an accepted one), "digest version path digest" (named as an accepted
# version, another digest), "version name path digest" (no accepted version; name "?" when the file is not named as a
# version), "missing path" or "none folder", tab-separated.
CLAUDE_CODE_PICK_PY='
import hashlib, os, re, sys
given = sys.argv[1]
accepted = [line.split("\t")[:2] for line in sys.stdin.read().splitlines() if line.strip()]
names = [version for version, _ in accepted]
VERSION = re.compile(r"[0-9]+(\.[0-9]+)*")
def out(*fields):
    print("\t".join(fields))
    sys.exit(0)
def order(name):
    return tuple(int(part) for part in name.split("."))
if given:
    path = given
    if not os.path.isfile(path):
        out("missing", given)
else:
    # Under sudo the binary is the invoking user'"'"'s, not root'"'"'s.
    user = os.environ.get("SUDO_USER") if hasattr(os, "geteuid") and os.geteuid() == 0 else None
    home = os.path.expanduser("~" + user) if user else os.path.expanduser("~")
    folder = os.path.join(home, ".local", "share", "claude", "versions")
    try:
        found = [n for n in os.listdir(folder) if VERSION.fullmatch(n) and os.path.isfile(os.path.join(folder, n))]
    except OSError:
        found = []
    if not found:
        out("none", folder)
    path = os.path.join(folder, max([n for n in found if n in names] or found, key=order))
real = os.path.realpath(path)
digest = hashlib.sha256()
with open(real, "rb") as handle:
    for chunk in iter(lambda: handle.read(1 << 20), b""):
        digest.update(chunk)
sha = "sha256:" + digest.hexdigest()
name = os.path.basename(real)
matched = [version for version, pinned in accepted if pinned == sha]
if matched:
    out("ok", matched[0], real, sha)
if name in names:
    out("digest", name, real, sha)
out("version", name if VERSION.fullmatch(name) else "?", real, sha)
'

claude_code_arch_refusal() { # args: arch
  echo "PipesHub has tested only the x86_64 Claude Code, and Docker here runs $1; run it on an x86_64 server"
}

# CC-VERSIONS (--add-claude-code): builds Claude Code's run image from the admin's own binary. The accepted versions are
# the app image's allowlist (the one its worker reads), read with its own python as --enable-engines reads it; the
# binary must hash to one of them, and engine-build.sh checks the digest again before docker build. The build files are a
# checkout that pins exactly those versions, else the app image's own. 0, or 1 with the reason in ENGINES_FAIL.
claude_code_add() { # args: [binary path]
  local given="$1" root image pins="" checkout="" src="" rc=0 line status version path digest accepted newest img effective arch
  ENGINES_FAIL=""
  python3 -c 'import json' >/dev/null 2>&1 \
    || { ENGINES_FAIL="--add-claude-code needs python3 on this host: it hashes your claude binary, and engine-build.sh reads the allowlist with it"; return 1; }
  root="$(engines_repo_root)"
  image="$(engines_app_image)"
  if docker image inspect "$image" >/dev/null 2>&1; then
    pins="$(docker run --rm -i --pull=never --network none --entrypoint python "$image" -I -c "$CLAUDE_CODE_ACCEPTED_PY" \
      "$ENGINES_IMAGE_ALLOWLIST" </dev/null 2>/dev/null)" || rc=$?
    if (( rc == 3 )); then
      ENGINES_FAIL="${image} has no engine allowlist (${ENGINES_IMAGE_ALLOWLIST}); upgrade PipesHub (./install.sh --upgrade)"; return 1
    elif (( rc != 0 )); then
      ENGINES_FAIL="could not read the engine allowlist in ${image} with its own python"; return 1
    fi
  elif [[ -n "$root" && "${IMAGE_SOURCE:-prebuilt}" == local ]]; then
    pins="$(python3 -I -c "$CLAUDE_CODE_ACCEPTED_PY" "${root}/backend/python/harness_engines/allowlist.json" </dev/null)" \
      || { ENGINES_FAIL="could not read ${root}/backend/python/harness_engines/allowlist.json"; return 1; }
    src="$root"
  else
    ENGINES_FAIL="the app image ${image} is not present locally, and its allowlist names the Claude Code versions its worker accepts; pull or load it first (./install.sh --upgrade)"
    return 1
  fi
  if [[ -z "$pins" ]]; then
    ENGINES_FAIL="${image} accepts no Claude Code version you supply; upgrade PipesHub (./install.sh --upgrade)"; return 1
  fi
  accepted="$(printf '%s\n' "$pins" | cut -f1 | tr '\n' ' ')"
  accepted="${accepted% }"
  newest="${accepted%% *}"
  line="$(printf '%s\n' "$pins" | python3 -I -c "$CLAUDE_CODE_PICK_PY" "$given")" \
    || { ENGINES_FAIL="could not read the claude binary${given:+ at ${given}}"; return 1; }
  IFS=$'\t' read -r status version path digest <<< "$line"
  [[ "$version" != "?" ]] || version=""
  case "$status" in
    ok) ;;
    missing)
      ENGINES_FAIL="${version} is not a file. Pass the claude binary itself, e.g. ~/.local/share/claude/versions/${newest}" ;;
    none)
      ENGINES_FAIL="no Claude Code binary in ${version}. Install a version this release accepts (${accepted}) with: claude install ${newest}; or pass the binary: ./install.sh --add-claude-code PATH" ;;
    digest)
      ENGINES_FAIL="${path} is named Claude Code ${version} but is not the binary PipesHub tested (its ${digest} is not the pinned one). Reinstall it from Anthropic with: claude install ${version}" ;;
    *)
      ENGINES_FAIL="${path} is ${version:+Claude Code ${version}, }not a version this release accepts (${digest}). Accepted: ${accepted}. Install one with: claude install ${newest}, then re-run ./install.sh --add-claude-code" ;;
  esac
  # On another architecture the host's own claude is never the tested x86_64 binary: reinstalling it would not help.
  arch="$(engines_build_arch)"
  if [[ "$arch" != amd64 && "$status" =~ ^(digest|version)$ ]]; then
    ENGINES_FAIL="$(claude_code_arch_refusal "$arch")"
  fi
  [[ "$status" == ok ]] || return 1
  success "${path} is Claude Code ${version}, the binary PipesHub tested (${digest})"
  img="$(printf '%s\n' "$pins" | awk -F '\t' -v v="$version" '$1 == v && !n++ {print $3}')"
  effective="$(engines_effective_images "$img")"
  if docker image inspect "$effective" >/dev/null 2>&1; then
    success "${effective} is already on this Docker host; nothing to build."
  else
    if [[ "$arch" != amd64 ]]; then
      ENGINES_FAIL="$(claude_code_arch_refusal "$arch")"
      return 1
    fi
    if [[ -z "$src" && -n "$root" ]]; then
      checkout="$(python3 -I -c "$CLAUDE_CODE_ACCEPTED_PY" "${root}/backend/python/harness_engines/allowlist.json" </dev/null 2>/dev/null || true)"
      [[ "$checkout" == "$pins" ]] && src="$root"
    fi
    if [[ -z "$src" ]]; then
      if ! image_can engine-build-files "$(app_image_capabilities)"; then
        ENGINES_FAIL="${image} does not carry the engine build files; upgrade PipesHub, or run --add-claude-code from a clone of the repository at the release the app runs"
        return 1
      fi
      rc=0
      engines_copy_source "$image" || rc=$?
      if (( rc != 0 )); then
        ENGINES_FAIL="could not copy the engine build files out of ${image}"; return 1
      fi
      src="$ENGINES_SRC_DIR"
    fi
    sh "${src}/deployment/sandbox-images/check-build-files.sh" "${src}/backend/python/harness_engines" claude_code </dev/null \
      || { ENGINES_FAIL="the Claude Code build files are incomplete (listed above)"; return 1; }
    docker build --help >/dev/null 2>&1 || { ENGINES_FAIL="building Claude Code's image needs docker build, which this host lacks"; return 1; }
    info "Building ${img} from your claude binary with engine-build.sh (nothing is downloaded but the image's base layers; a few minutes)..."
    if ! sh "${src}/deployment/sandbox-images/engine-build.sh" claude_code --version "$version" --binary "$path" </dev/null; then
      ENGINES_FAIL="engine-build.sh claude_code failed (output above)"; return 1
    fi
    docker image inspect "$img" >/dev/null 2>&1 || { ENGINES_FAIL="engine-build.sh claude_code did not produce ${img}"; return 1; }
    if [[ "$effective" != "$img" ]]; then
      docker tag "$img" "$effective" || { ENGINES_FAIL="could not tag ${img} as ${effective}"; return 1; }
      info "Tagged it ${effective}, the name HARNESS_ENGINE_IMAGE_REGISTRY makes the worker run; push it there for other hosts."
    fi
    success "Built ${effective}."
  fi
  # Informational, as at the end of --enable-engines: the image is built either way, and the lines say what is left.
  engines_doctor_after_run 0
}

# gVisor's download is a .tar.bz2: install what unpacks it with the host's package manager, or say what is missing.
ensure_gvisor_tools() { # args: sudo_prefix("" | sudo)
  local sudo="$1" pkg missing=()
  for pkg in bzip2 tar; do command -v "$pkg" >/dev/null 2>&1 || missing+=("$pkg"); done
  (( ${#missing[@]} == 0 )) && return 0
  info "gVisor's download unpacks with ${missing[*]}; installing them with the system package manager..."
  if command -v apt-get >/dev/null 2>&1; then
    { $sudo apt-get update -qq && $sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${missing[@]}"; } >/dev/null 2>&1 || true
  elif command -v dnf >/dev/null 2>&1; then $sudo dnf install -y -q "${missing[@]}" >/dev/null 2>&1 || true
  elif command -v yum >/dev/null 2>&1; then $sudo yum install -y -q "${missing[@]}" >/dev/null 2>&1 || true
  elif command -v zypper >/dev/null 2>&1; then $sudo zypper --non-interactive install "${missing[@]}" >/dev/null 2>&1 || true
  elif command -v apk >/dev/null 2>&1; then $sudo apk add --no-cache "${missing[@]}" >/dev/null 2>&1 || true
  elif command -v pacman >/dev/null 2>&1; then $sudo pacman -S --noconfirm --needed "${missing[@]}" >/dev/null 2>&1 || true
  fi
  for pkg in "${missing[@]}"; do
    command -v "$pkg" >/dev/null 2>&1 && continue
    if [[ "${ENGINES_STRICT:-false}" == true ]]; then
      die "gVisor needs ${missing[*]}, which this host lacks and the installer could not install; install them and re-run."
    fi
    warn "gVisor needs ${missing[*]}, which this host lacks; install them and re-run ./install.sh --enable-engines. gVisor was not installed."
    return 1
  done
}

# What the gVisor step left, in one line for the engines summary.
engines_gvisor_line() { # args: gvisor_state
  local refused="engine runs are refused until this server has gVisor (GVISOR.md)"
  case "$1" in
    present)              echo "gVisor (runsc) registered with Docker" ;;
    present:unfiltered)   echo "gVisor (runsc) registered without its own syscall filter (GVISOR.md, \"Syscall filter\")" ;;
    skip:docker_desktop)  echo "not installed: Docker Desktop cannot run gVisor; ${refused}" ;;
    skip:wsl)             echo "not installed: WSL cannot run gVisor; ${refused}" ;;
    skip:rootless)        echo "not installed: rootless Docker cannot run gVisor; ${refused}" ;;
    skip:remote_daemon)   echo "not installed: the Docker daemon is on another host (DOCKER_HOST); install gVisor there (GVISOR.md)" ;;
    skip:not_linux)       echo "not installed: gVisor needs a Linux Docker Engine; ${refused}" ;;
    skip:arch)            echo "not installed: gVisor supports x86_64 and aarch64 only; ${refused}" ;;
    skip:no_root)         echo "not installed: needs root or sudo (re-run with sudo); ${refused}" ;;
    skip:disabled)        echo "not installed (--skip-gvisor or PIPESHUB_GVISOR=skip); ${refused}" ;;
    skip:not_requested)   echo "not installed (pass --enable-engines or --install-gvisor to install it); ${refused}" ;;
    skip:declined)        echo "not installed (declined); ${refused}" ;;
    skip:missing_packages) echo "not installed: bzip2 or tar is missing (see above); ${refused}" ;;
    *)                    echo "not installed (see above); ${refused}" ;;
  esac
}

# A run that asked for engines and ends before the stack starts leaves them off in .env: say how to finish.
engines_pending_hint() {
  if $ENGINES_REQUESTED && [[ "$(env_unquoted HARNESS_ENGINE_RUNS)" != true && -z "$(engines_build_arch_gap)" ]]; then
    info "Coding engines are off in ${ENV_FILE} until their images are ready: start PipesHub, then run ./install.sh --enable-engines."
  fi
}

# Engine settings go on even when gVisor could not be installed (its download failed, no root, Docker Desktop): say so
# where it is seen, since every engine run is then refused until gVisor is there.
engines_warn_without_gvisor() {
  case "$GVISOR_STATE" in present|present:unfiltered) return 0 ;; esac
  [[ "${PIPESHUB_ENGINES_WITHOUT_GVISOR:-}" == true ]] && return 0
  warn "Coding engines are on, but gVisor is $(engines_gvisor_line "$GVISOR_STATE")."
}

# --upgrade --enable-engines and a fresh install that turns them on: the images before the stack starts. A failure
# does not stop the install: the stack starts with engines off in .env, and the line says how to finish.
engines_prepare_for_launch() { # args: [build] when the app image is built from this checkout next
  # The move to the broker fell back to SANDBOX_MODE=docker (migrate_sandbox_to_broker): engines would have no sandbox.
  if [[ "${SANDBOX_MODE:-}" != broker ]]; then
    warn "Coding engines: the sandbox broker is not running code on this install (SANDBOX_MODE=${SANDBOX_MODE:-}, see the broker lines above), and engines run only in its sandboxes."
    engines_set_env HARNESS_ENGINE_RUNS false
    engines_set_env PIPESHUB_ENGINES off
    warn "PipesHub starts with coding engines off; once the broker is healthy, ./install.sh --enable-engines turns them on."
    return 0
  fi
  if engines_ensure_images "${1:-}"; then
    success "Engine images ready: $(printf '%s' "$ENGINE_IMAGES" | tr '\n' ' ')"
    if [[ "${SANDBOX_PLAN:-}" == migrate ]]; then
      # migrate_sandbox_to_broker switched to the broker only once it was healthy.
      engines_set_env HARNESS_ENGINE_RUNS true
      engines_set_env PIPESHUB_ENGINES on
      engines_warn_without_gvisor
    else
      # No step has seen this broker healthy, and it cannot be checked before the launch starts the stores it needs:
      # the stack starts with engines off, and engines_check_broker_after_launch turns them on once it is healthy. A
      # launch that fails or a broker that never gets healthy leaves them off.
      engines_set_env HARNESS_ENGINE_RUNS false
      engines_set_env PIPESHUB_ENGINES off
      ENGINES_CHECK_BROKER_AFTER_LAUNCH=true
    fi
  else
    warn "Coding engines: ${ENGINES_FAIL}."
    engines_set_env HARNESS_ENGINE_RUNS false
    engines_set_env PIPESHUB_ENGINES off
    if [[ -n "$ENGINES_ARCH_GAP" ]]; then
      warn "PipesHub starts with coding engines off; everything else works without them."
    else
      warn "PipesHub starts with coding engines off; finish with ./install.sh --enable-engines."
    fi
  fi
}


# After the launch: engines engines_prepare_for_launch held off go on once the broker reports healthy, and only the
# app restarts to take them. A broker that never gets healthy leaves them off; the launch goes on.
engines_check_broker_after_launch() {
  $ENGINES_CHECK_BROKER_AFTER_LAUNCH || return 0
  ENGINES_CHECK_BROKER_AFTER_LAUNCH=false
  if ! wait_service_healthy sandbox-broker "$SANDBOX_BROKER_WAIT_SECS"; then
    warn "Coding engines: the sandbox broker did not become healthy within ${SANDBOX_BROKER_WAIT_SECS}s, and engines run only in its sandboxes. Broker logs: docker compose ${COMPOSE_FILES_SHOWN} -p ${PROJECT_NAME} logs --tail 50 sandbox-broker"
    warn "PipesHub runs with coding engines off; once the broker is healthy, ./install.sh --enable-engines turns them on."
    return 0
  fi
  engines_set_env HARNESS_ENGINE_RUNS true
  engines_set_env PIPESHUB_ENGINES on
  engines_compose up -d --no-deps pipeshub-ai || die "Could not restart pipeshub-ai with coding engines on (output above)."
  engines_warn_without_gvisor
}

# ── Coding engines doctor (--doctor) ──────────────────────────────────────────
# The app's readiness CLI (engine-readiness.ts) runs in the app container and its JSON is read there by the image's own
# python, so the host needs no python and never handles a credential: the CLI reads the worker credential itself and
# prints none. The reply, one record a line, fields split by tabs and never empty ("-"): "line MARK LABEL TEXT FIX"
# (MARK ok, fail, unknown or skip), "ready 0|1 ENGINES" and "reason TEXT" (the CLI's own one-line error). Its first line
# is "pxh-doctor 1", so compose's own failure is never read as the CLI's exit code. Exit: 0 ready, 1 not ready, 3 the
# app could not be asked, 4 no readiness CLI in this image (a release before it), 5 an answer it cannot read.
# A fix is shown as a server command only when this installer takes it; any other points to the admin guide. The one
# exception is the second argument, engine-build.sh's path from a checkout ("-" without one), for the ACP images this
# installer never builds, tagged under the HARNESS_ENGINE_IMAGE_REGISTRY the running app has, as the worker runs them; the
# third is the one .env names, told apart when it differs (the app takes it only once restarted); the fourth is the
# checkout's allowlist ("-" without one), whose pins must be the app image's for that build to help.
ENGINES_DOCTOR_PY='
import json, os, shlex, subprocess, sys
print("pxh-doctor\t1", flush=True)
allowlist, builder, env_registry, checkout, cli = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5:]
# Read as harness_engines/release.py reads it: this runs in the app container, so it is what the worker asks for.
registry = os.environ.get("HARNESS_ENGINE_IMAGE_REGISTRY", "").strip().rstrip("/")
if not os.path.isfile(cli[1]):
    sys.exit(4)
GUIDE = "https://github.com/pipeshub-ai/pipeshub-ai/blob/main/docs/agent-harness-v2/guides/admin-guide.md"
ACP_GUIDE = GUIDE + "#acp-engines-on-a-source-build"
# The engines whose image --enable-engines builds (acp-opencode runs on the opencode image); Claude Code has its own line.
BUILT_HERE = ("opencode", "codex", "acp-opencode")
COMMANDS = ("./install.sh --enable-engines", "./install.sh --install-gvisor", "./install.sh --add-claude-code")
def clean(text):
    return "".join(ch for ch in str(text) if ch.isprintable() and ch != "\t")[:300] or "-"
try:
    done = subprocess.run(cli + ["--json"], capture_output=True, text=True, timeout=120)
except (OSError, subprocess.SubprocessError):
    print("reason\tthe readiness check did not run to its end")
    sys.exit(3)
if done.returncode not in (0, 1):
    said = [line.strip() for line in done.stderr.splitlines() if line.strip()]
    if said:
        print("reason\t" + clean(said[0]))
    sys.exit(3 if done.returncode == 3 else 5)
try:
    answer = json.loads(done.stdout)
    setup = answer["setup"]
    checks = {check["id"]: check for check in setup["checks"]}
    ready = setup["ready"] is True
    ready_engines = ", ".join(clean(kind) for kind in setup["readyEngines"])
except (ValueError, KeyError, TypeError):
    sys.exit(5)
# An allowlist of another shape (engines null or not a list, an entry that is no object or names no kind) reads as no list
# at all: engine-build.sh reads every entry up to its own, and stops at such a one.
def engines_of(data):
    engines = data.get("engines") if isinstance(data, dict) else None
    whole = isinstance(engines, list) and all(isinstance(e, dict) and "kind" in e for e in engines)
    return engines if whole else None
def pins_of(engines):
    pins = {}
    for entry in engines:
        pins.setdefault(entry.get("kind"), []).append(json.dumps(entry, sort_keys=True, separators=(",", ":")))
    return pins
versions, run_images, run_pins = {}, {}, {}
try:
    with open(allowlist) as handle:
        engines = engines_of(json.load(handle)) or []
    for entry in engines:
        versions.setdefault(entry.get("kind"), entry.get("version"))
        run_images.setdefault(entry.get("kind"), entry.get("image"))
    run_pins = pins_of(engines)
except (OSError, ValueError):
    pass
checkout_pins = None
if checkout != "-":
    try:
        found = engines_of(json.loads(checkout))
    except ValueError:
        found = None
    checkout_pins = None if found is None else pins_of(found)
views = {e.get("kind"): e for e in (answer.get("engines") or []) if isinstance(e, dict)}
def fix(check):
    found = check.get("fix") or {}
    kind, value = found.get("kind"), clean(found.get("value", ""))
    if kind == "server_command":
        return value if value in COMMANDS else "see " + GUIDE
    if kind == "app_link" and value.startswith("/"):
        return "open " + value + " in PipesHub"
    if kind == "doc_link" and value.startswith("https://"):
        return "see " + value
    return "see " + GUIDE
def emit(mark, label, text, how="-"):
    print("\t".join(("line", mark, label, text, how)))
def worst(states):
    return "action_needed" if "action_needed" in states else "unknown" if "unknown" in states else "ok"
WORDS = {
    "engine_sandbox": ("Sandbox broker and egress proxy", "ready", "no engine sandbox on this server", "the sandbox broker could not be asked"),
    "engine_runs": ("Engine runs", "on", "off", "no worker has reported yet (it may still be starting)"),
    "isolation": ("gVisor", "installed", "not installed", "could not be read"),
    "images": ("Engine images", "", "missing", "could not be read"),
    "models": ("Model access", "ok", "the configured models reach no engine", "could not be read"),
    "labs": ("Labs: Agent harness", "on", "off", "could not be read"),
}
images = checks.get("images") or {}
claude = [e for e in (images.get("engines") or []) if e.get("kind") == "claude_code"]
# Claude Code is built from a claude binary the admin supplies, never by this installer: while its image is missing it
# has its own line, and the other lines speak for the engines the installer can set up.
skip = ("claude_code",) if claude and claude[0].get("state") == "action_needed" else ()
# An engine failing images only because no key here signed its profile, or one whose image this installer never builds,
# is not fixed by --enable-engines: each group gets its own line and its own fix, instead of a command that changes nothing.
# The images check says why each engine fails it (its reasonCode). A Node older than that says nothing, and the cause
# is read from the picker instead: an untrusted profile is listed with its reason; an ACP engine with no image is left
# out of it, or (older still) listed as unavailable with no finer reason. While images waits on the engine sandbox its
# failures say nothing of images, and an engine with any other cause keeps the images line.
def cause_of(entry):
    if "reasonCode" in entry:
        return entry["reasonCode"]
    kind = entry.get("kind")
    if "engines" not in answer:
        return None
    if kind not in views:
        return "engine_image_missing"
    reason = views[kind].get("reason") or {}
    if reason.get("reasonCode") == "engine_profile_untrusted":
        return "engine_profile_untrusted"
    return "engine_image_missing" if reason.get("code") == "ENGINE_UNAVAILABLE" and not reason.get("reasonCode") else None
blocked = images.get("reasonCode") == "needs_engine_sandbox"
failing_images = [] if blocked else [e for e in (images.get("engines") or []) if e.get("state") == "action_needed" and e.get("kind") not in skip]
untrusted = [e.get("kind") for e in failing_images if cause_of(e) == "engine_profile_untrusted"]
unbuilt = [e.get("kind") for e in failing_images if e.get("kind") not in BUILT_HERE and cause_of(e) == "engine_image_missing"]
aside = tuple(untrusted) + tuple(unbuilt)
def build_how():
    if builder == "-":
        return "see " + ACP_GUIDE
    # engine-build.sh builds what the checkout pins; the worker runs what the app image pins.
    other = [k for k in unbuilt if checkout_pins is None or not run_pins.get(k) or checkout_pins.get(k) != run_pins.get(k)]
    if other:
        return "the checkout pins other images than the app runs for " + ", ".join(clean(k) for k in other) + ": check out the release the app runs, then build them (see " + ACP_GUIDE + ")"
    commands = []
    for kind in unbuilt:
        command = shlex.quote(builder) + " " + shlex.quote(kind)
        if registry:
            # The worker runs {registry}/{image}, not the name the build gives by default.
            if not run_images.get(kind):
                return "see " + ACP_GUIDE
            command += " --tag " + shlex.quote(registry + "/" + run_images[kind])
        commands.append(command)
    if env_registry != registry:
        return "; ".join(commands) + " (the names the app runs now: .env names another HARNESS_ENGINE_IMAGE_REGISTRY, which ./install.sh applies)"
    return "; ".join(commands)
if not any(check.get("engines") for check in checks.values()):
    emit("fail", "Engine profile", "allows no coding engine", "see " + GUIDE)
for cid in ("engine_sandbox", "engine_runs", "isolation", "images", "models", "labs"):
    label, ok_word, bad_word, unknown_word = WORDS[cid]
    check = checks.get(cid)
    if check is None:
        emit("unknown", label, "not reported by this PipesHub version")
        continue
    state, listed, failing_kinds = check.get("state"), None, []
    if "engines" in check:
        # Only images leaves the engines above out: what else they lack (gVisor, model access) is not fixed with them.
        listed = [e for e in check.get("engines") or [] if e.get("kind") not in (skip + aside if cid == "images" else skip)]
        if not listed:
            continue
        state = worst([e.get("state") for e in listed])
        failing_kinds = [e.get("kind") for e in listed if e.get("state") == "action_needed"]
        failing = ", ".join(clean(kind) for kind in failing_kinds)
        if cid == "images":
            ok_word = ", ".join(clean(e.get("kind")) + (" " + clean(versions[e.get("kind")]) if versions.get(e.get("kind")) else "") for e in listed)
            bad_word += ": " + failing
        elif any(e.get("state") == "ok" for e in listed):
            bad_word += " for " + failing
    if state == "ok":
        emit("ok", label, ok_word)
    elif state == "action_needed":
        # Failing only for engines one may add, it does not fail an install with an engine ready.
        emit("skip" if ready and set(failing_kinds) <= set(aside) and failing_kinds else "fail", label, bad_word, fix(check))
    else:
        emit("unknown", label, unknown_word)
# With an engine ready these are engines one may add, not a setup that failed.
optional = "skip" if ready else "fail"
if untrusted:
    emit(optional, "ACP engine profiles", "not signed for this install: " + ", ".join(clean(k) for k in untrusted),
         "dev only: PIPESHUB_ACP_PROFILES_UNSIGNED=true in .env, then ./install.sh (see " + ACP_GUIDE + ")")
if unbuilt:
    emit(optional, "ACP engine images", "not built by this installer: " + ", ".join(clean(k) for k in unbuilt),
         build_how())
if "claude_code" in skip:
    version = (views.get("claude_code") or {}).get("version") or versions.get("claude_code")
    emit("skip", "Claude Code", "needs your own claude binary" + (" " + clean(version) if version else ""), "./install.sh --add-claude-code")
print("\t".join(("ready", "1" if ready else "0", ready_engines or "-")))
sys.exit(0 if ready else 1)
'
ENGINES_DOCTOR_CLI=dist/scripts/engine-readiness.js

engines_doctor_line() { # args: mark label text fix("-": none)
  local sym color how=""
  case "$1" in
    ok)   sym="✓"; color="$GREEN" ;;
    fail) sym="✗"; color="$RED" ;;
    skip) sym="–"; color="$DIM" ;;
    *)    sym="?"; color="$YELLOW" ;;
  esac
  [[ "${4:--}" == - ]] || how=" → $4"
  printf "  %s%s%s %-32s %s%s\n" "$color" "$sym" "$RESET" "$2" "$3" "$how"
}

# One line per readiness check, with its fix. args: seconds to keep asking an app that does not answer yet (0: once).
# Returns 0 ready, 1 not ready, 2 not asked (the app not running, too old, or not answering).
engines_doctor() { # args: wait_secs
  local wait="${1:-0}" started=$SECONDS out rc cid kind mark label text how ready="" ready_engines="" reason="" builder="-" root
  local checkout="-"
  # How an ACP image the installer does not build is built: from a checkout only (a curl install has no build files),
  # by its absolute path, as the doctor runs from the repository root or from here.
  root="$(engines_repo_root)"
  if [[ -n "$root" ]]; then
    builder="$root/deployment/sandbox-images/engine-build.sh"
    checkout="$(cat "$root/backend/python/harness_engines/allowlist.json" 2>/dev/null)" || checkout="-"
  fi
  if [[ "$(env_unquoted AGENT_HARNESS_WORKER_ENABLED true)" == false ]]; then
    engines_doctor_line fail "Agent harness" "off" "PIPESHUB_AGENT_HARNESS=on ./install.sh --upgrade --enable-engines"
    warn "Coding engines are not ready: they run in the agent harness, which is off on this install."
    return 1
  fi
  if ! cid="$(engines_compose ps -q pipeshub-ai 2>/dev/null)"; then
    warn "Docker did not say whether PipesHub is running (docker compose ps failed); check Docker, then re-run ./install.sh --doctor."
    return 2
  fi
  if [[ -z "$cid" ]]; then
    warn "PipesHub is not running in ${SCRIPT_DIR} (project ${PROJECT_NAME}): start it with ./install.sh, then run ./install.sh --doctor."
    return 2
  fi
  while :; do
    rc=0
    out="$(engines_compose exec -T -w /app/backend pipeshub-ai \
      python3 -I -c "$ENGINES_DOCTOR_PY" "$ENGINES_IMAGE_ALLOWLIST" "$builder" "$(engines_registry)" "${checkout:--}" node "$ENGINES_DOCTOR_CLI" 2>/dev/null)" || rc=$?
    [[ "$out" == "pxh-doctor"$'\t'"1"* ]] || rc=255
    if (( rc == 3 || rc == 255 )) && (( SECONDS - started < wait )); then sleep 5; continue; fi
    break
  done
  case "$rc" in
    0|1) ;;
    3)
      while IFS=$'\t' read -r kind text; do [[ "$kind" == reason ]] && reason="$text"; done <<< "$out"
      warn "The app could not be asked whether coding engines are ready${reason:+: ${reason}}"
      warn "It may still be starting: re-run ./install.sh --doctor in a minute (logs: docker compose ${COMPOSE_FILES_SHOWN} -p ${PROJECT_NAME} logs --tail 50 pipeshub-ai)."
      return 2 ;;
    4) warn "This PipesHub version has no readiness check; upgrade with ./install.sh --upgrade."; return 2 ;;
    5) warn "The app's readiness answer could not be read; upgrade with ./install.sh --upgrade."; return 2 ;;
    *) warn "The app container did not run the readiness check; it may still be starting (logs: docker compose ${COMPOSE_FILES_SHOWN} -p ${PROJECT_NAME} logs --tail 50 pipeshub-ai)."; return 2 ;;
  esac
  while IFS=$'\t' read -r kind mark label text how; do
    case "$kind" in
      line)  engines_doctor_line "$mark" "$label" "$text" "$how" ;;
      ready) ready="$mark"; ready_engines="$label" ;;
    esac
  done <<< "$out"
  if [[ "$rc" == 0 && "$ready" == 1 ]]; then
    success "Coding engines are ready: ${ready_engines}"
    return 0
  fi
  warn "Coding engines are not ready: fix the ✗ lines above, then re-run ./install.sh --doctor."
  return 1
}

# The doctor at the end of a run that leaves engines on: informational, so it never fails a run that otherwise
# succeeded. In a subshell, so nothing it calls can end the run.
engines_doctor_after_run() { # args: wait_secs
  printf "\n  %sCoding engines check%s\n" "$BOLD" "$RESET"
  ( engines_doctor "${1:-0}" ) || true
}

# List working directories of RUNNING containers in a Compose project that were
# launched from a directory other than this one. Compose stamps each container
# with com.docker.compose.project.working_dir. The same project name shares
# volumes; launching from here manages that stack unless the user picks a new name.
compose_other_working_dirs() {
  local project="${1:-$PROJECT_NAME}"
  docker ps \
    --filter "label=com.docker.compose.project=${project}" \
    --format '{{.Label "com.docker.compose.project.working_dir"}}' 2>/dev/null \
    | grep -v '^$' | sort -u | grep -vxF "$SCRIPT_DIR" || true
}

# Compose project names: lowercase letter or digit, then [a-z0-9_-]*.
valid_compose_project_name() {
  [[ "$1" =~ ^[a-z0-9][a-z0-9_-]*$ ]]
}

sanitize_compose_project_name() {
  local raw
  raw="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]' | tr -cs 'a-z0-9_-' '-')"
  while [[ "$raw" == -* || "$raw" == _* ]]; do
    raw="${raw#-}"
    raw="${raw#_}"
  done
  raw="${raw%-}"
  raw="${raw%_}"
  printf '%s' "$raw"
}

# Default name for a second copy: this directory, or the repo root, or pipeshub-2.
suggest_separate_project_name() {
  local base candidate
  candidate="$(basename "$SCRIPT_DIR")"
  base="$(sanitize_compose_project_name "$candidate")"
  if [[ -z "$base" || "$base" == "docker-compose" || "$base" == "$DEFAULT_PROJECT" ]]; then
    if [[ -f "${SCRIPT_DIR}/../../Dockerfile" ]]; then
      candidate="$(basename "$(cd "${SCRIPT_DIR}/../.." && pwd)")"
      base="$(sanitize_compose_project_name "$candidate")"
    fi
  fi
  if [[ -z "$base" || "$base" == "$DEFAULT_PROJECT" || "$base" == "docker-compose" ]] \
      || ! valid_compose_project_name "$base"; then
    base="pipeshub-2"
  fi
  printf '%s' "$base"
}

# Where to cd before ./install.sh after a successful install.
# Dockerfile + install.sh two levels up is not enough: any containerized app
# can look like that, including a copy of this installer at
# <project>/deployment/docker-compose. Only treat as clone when the root
# install.sh is the PipesHub wrapper (the thing clone users should re-run).
# Sets BANNER_IN_CLONE (true|false) and BANNER_CLI_DIR.
resolve_banner_dirs() {
  local clone_root="" compose_in_clone=""
  BANNER_IN_CLONE=false
  BANNER_CLI_DIR="$SCRIPT_DIR"

  if [[ -f "${SCRIPT_DIR}/../../Dockerfile" && -f "${SCRIPT_DIR}/../../install.sh" ]]; then
    clone_root="$(cd "${SCRIPT_DIR}/../.." && pwd)" || true
    if [[ -n "$clone_root" ]] \
        && grep -q 'INNER_SUBPATH="deployment/docker-compose"' "${clone_root}/install.sh" 2>/dev/null; then
      # Missing compose dir must not abort: this runs after the stack is up.
      compose_in_clone="$(cd "${clone_root}/deployment/docker-compose" 2>/dev/null && pwd)" || true
      if [[ -n "$compose_in_clone" && "$SCRIPT_DIR" == "$compose_in_clone" ]]; then
        BANNER_IN_CLONE=true
        BANNER_CLI_DIR="$clone_root"
      fi
    fi
  fi
}

# Compose --progress tty|plain from a TTY flag. Keep this explicit instead of
# `--progress auto`: auto is the same split inside Compose, but would re-detect
# independently of the health-wait spinner. One _is_tty drives both.
resolve_compose_progress() { # args: is_tty (true|false) -> tty|plain
  [[ "$1" == true ]] && { echo tty; return; }
  echo plain
}

# PIPESHUB_PROJECT wins. Else COMPOSE_PROJECT_NAME in this directory's .env so
# --stop / --uninstall only tear down this copy. Else the default name.
resolve_project_name() {
  if [[ -n "${PIPESHUB_PROJECT:-}" ]]; then
    printf '%s' "$PIPESHUB_PROJECT"
    return
  fi
  local from_env=""
  if [[ -f "${ENV_FILE:-}" ]]; then
    from_env="$(env_unquoted COMPOSE_PROJECT_NAME)"
  fi
  if [[ -n "$from_env" ]]; then
    printf '%s' "$from_env"
    return
  fi
  printf '%s' "${DEFAULT_PROJECT:-pipeshub-ai}"
}

require_valid_project_name() {
  valid_compose_project_name "$1" || die "Compose project name must be lowercase letters, digits, hyphens, or underscores, starting with a letter or digit (got: $1)."
}

# True when this project still has the old pinned container_name values
# (pipeshub-ai, mongodb, …). The next compose up recreates them as
# {project}-{service}-1.
project_has_pinned_container_names() {
  docker ps -a \
    --filter "label=com.docker.compose.project=${PROJECT_NAME}" \
    --format '{{.Names}}' 2>/dev/null \
    | grep -xE 'pipeshub-ai|mongodb|redis|qdrant|sandbox-image|arango|neo4j|etcd|zookeeper|kafka-1' >/dev/null
}

warn_pinned_container_rename() {
  info "Containers are being renamed to ${PROJECT_NAME}-<service>-1 (Compose default)."
  info "Data volumes are unchanged. From now on use:"
  info "  docker compose -p ${PROJECT_NAME} exec -T pipeshub-ai …"
  info "  docker compose -p ${PROJECT_NAME} logs -f pipeshub-ai"
  info "Replace docker exec / docker logs of the old container name in any scripts or runbooks."
  if docker network ls --format '{{.Name}}' 2>/dev/null | grep -x 'pipeshub-ai_network' >/dev/null; then
    info "The old network pipeshub-ai_network may remain unused after this start. Remove it with: docker network rm pipeshub-ai_network"
  fi
}

# Exec in the app service (Compose name, not a pinned container_name).
compose_app_exec() {
  docker compose "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE" exec -T pipeshub-ai "$@"
}

# One readiness probe: the core services must all report healthy. Runs inside the
# container so the host needs no curl/python. embedding is intentionally excluded
# — on first run it downloads its model and can sit 'unhealthy' for minutes
# without blocking core usability (mirrors the compose healthcheck).
app_is_healthy() {
  compose_app_exec \
    curl -sf http://localhost:3000/api/v1/health/services \
    -o /tmp/pipeshub_hc.json 2>/dev/null || return 1
  compose_app_exec python3 -c "
import json, sys
d = json.load(open('/tmp/pipeshub_hc.json'))
s = d.get('services', {}) or {}
required = ('query', 'connector', 'indexing', 'docling')
sys.exit(0 if all(s.get(k) == 'healthy' for k in required) else 1)
" 2>/dev/null
}

# Ends a run whose app did not come up healthy: status 1, so that automation does not report success for a dead
# stack. PIPESHUB_ALLOW_UNHEALTHY=1 ends with 0 instead, except for the one-click helper and rollback.sh, which report
# success only for a healthy run.
exit_unhealthy() {
  [[ "${PIPESHUB_UPDATER_RUN:-}" != 1 && "${PIPESHUB_REQUIRE_HEALTHY:-}" != 1 \
      && "${PIPESHUB_ALLOW_UNHEALTHY:-}" =~ ^(1|true|yes)$ ]] && exit 0
  exit 1
}

# True when every CERTIFICATE block in the file parses. Without openssl on the
# host this cannot be told here; the bundle build checks again inside the image.
pem_certs_parse() { # args: file
  command -v openssl >/dev/null 2>&1 || return 0
  local want got
  want="$(grep -c -- '-----BEGIN CERTIFICATE-----' "$1")"
  got="$(openssl crl2pkcs7 -nocrl -certfile "$1" 2>/dev/null \
    | openssl pkcs7 -print_certs -noout 2>/dev/null | grep -c '^subject=' || true)"
  [[ "$want" == "$got" ]]
}

# Write the certificates from each file to out_file as PEM. Only CERTIFICATE
# blocks are copied, so a key that shares the file never reaches the container.
collect_ca_certs() { # args: out_file cert_file...
  local out="$1"; shift
  local f
  : >"$out"
  for f in "$@"; do
    [[ -f "$f" && -r "$f" ]] || { error "CA certificate not found or not readable: $f"; return 1; }
    if grep -q -- '-----BEGIN CERTIFICATE-----' "$f"; then
      if ! pem_certs_parse "$f"; then
        error "$f has a CERTIFICATE block that is not a valid certificate."
        return 1
      fi
      awk '{sub(/\r$/, "")} /-----BEGIN CERTIFICATE-----/{p=1} p{print} /-----END CERTIFICATE-----/{p=0}' "$f" >>"$out"
    elif command -v openssl >/dev/null 2>&1 && openssl x509 -inform der -in "$f" -outform pem >>"$out" 2>/dev/null; then
      :
    else
      error "$f is not a PEM or DER certificate. A PEM file contains -----BEGIN CERTIFICATE-----."
      return 1
    fi
  done
}

# Whether a compose file defines the parsing service: 0 yes, 1 no, 2 written in a way this cannot read.
parsing_in_file() { # args: file
  # A key of the services mapping, at whatever indentation the file uses; a network or volume may share the name.
  LC_ALL=C awk '
    NR == 1 { sub(/^\357\273\277/, "") }
    { sub(/\r$/, "") }
    # Services brought in from another file, or merged in from an anchor, are not read here.
    /^(["\047]?include["\047]?[ \t]*:|<<[ \t]*:)/ { unread = 1 }
    /^[^ \t#]/ {
      in_services = /^["\047]?services["\047]?[ \t]*:([ \t]+&[^ \t]+)?[ \t]*(#.*)?$/; depth = 0
      if (!in_services && /^["\047]?services["\047]?[ \t]*:/) unread = 1
      next }
    !in_services || /^[ \t]*(#.*)?$/ { next }
    { match($0, /^ */); if (!depth) depth = RLENGTH }
    RLENGTH == depth && /^ *["\047]?parsing["\047]?[ \t]*:([ \t]|$)/ { found = 1 }
    RLENGTH == depth && /^ *(<<[ \t]*:|\?([ \t]|$))/ { unread = 1 }
    END { exit found ? 0 : unread ? 2 : 1 }' "$1"
}

# True when a compose file of this run defines the separate parsing service.
stack_has_parsing() {
  local f files=(${COMPOSE_FILES[@]+"${COMPOSE_FILES[@]}"})
  (( ${#files[@]} > 0 )) || files=(${BASE_COMPOSE_FILES[@]+"${BASE_COMPOSE_FILES[@]}"})
  for f in ${files[@]+"${files[@]}"}; do
    [[ "$f" != -f ]] && parsing_in_file "$f" && return 0
  done
  return 1
}

# The installer's own `up` does not read COMPOSE_FILE, so the CA override cannot name a parsing service found only there.
warn_if_parsing_only_in_compose_file() {
  local entry entries=() status
  ! stack_has_parsing || return 0
  for entry in ${BASE_COMPOSE_FILES[@]+"${BASE_COMPOSE_FILES[@]}"}; do
    [[ "$entry" != -f ]] || continue
    status=0; parsing_in_file "$entry" || status=$?
    (( status != 2 )) || warn "Cannot tell whether ${entry} defines a parsing service: if it does, give that service the custom CA settings of ${CA_COMPOSE_FILE:-docker-compose.ca.yml} by hand."
  done
  [[ -n "${SAVED_COMPOSE_FILE:-}" ]] || return 0
  IFS="${SAVED_COMPOSE_PATH_SEPARATOR:-:}" read -r -a entries <<< "$SAVED_COMPOSE_FILE"
  for entry in "${entries[@]}"; do
    [[ -f "$entry" ]] || continue
    local COMPOSE_FILES=(-f "$entry")
    if stack_has_parsing; then
      warn "COMPOSE_FILE in .env names a parsing service that install.sh does not run: add ${entry} to PIPESHUB_COMPOSE_OVERRIDES so parsing gets the custom CAs too."
      return 0
    fi
  done
}

write_ca_compose_file() { # args: path
  local service services=(pipeshub-ai) checksum
  stack_has_parsing && services+=(parsing)
  # In the container config, so `up` recreates, once, a service still running with other CAs, also after an
  # interrupted run. The bundle is part of it: the CAs can be new while the bundle on disk is not yet.
  checksum="$({ cat "$CA_DIR/custom-ca.pem" "$CA_DIR/ca-bundle.pem" 2>/dev/null || true; } | cksum | tr ' ' '-')"
  cat >"$1" <<'EOF'
# Generated by install.sh --ca-cert; remove with ./install.sh --remove-ca-certs.
# Do not edit: install.sh overwrites it.
services:
EOF
  for service in "${services[@]}"; do
    printf '  %s:\n    labels:\n      - com.pipeshub.ca-checksum=%s\n' "$service" "$checksum" >>"$1"
    cat >>"$1" <<'EOF'
    environment:
      # Python TLS clients (httpx, aiohttp, requests) use this bundle instead of
      # their own list, so it holds the public CAs as well as the custom ones.
      - SSL_CERT_FILE=/etc/pipeshub/certs/ca-bundle.pem
      - REQUESTS_CA_BUNDLE=/etc/pipeshub/certs/ca-bundle.pem
      # Node adds these to its built-in list.
      - NODE_EXTRA_CA_CERTS=/etc/pipeshub/certs/custom-ca.pem
      # The application points the libraries with a CA setting of their own (httplib2, gRPC) at the bundle.
      - PIPESHUB_CA_CERT_FILE=/etc/pipeshub/certs/custom-ca.pem
    volumes:
      - ./certs:/etc/pipeshub/certs:ro
EOF
  done
}

# Reads the custom CAs on stdin, refuses any the image's TLS stack cannot load,
# and prints the image's public CA list followed by them.
CA_BUNDLE_PY='import certifi, ssl, sys; custom = sys.stdin.read(); ssl.create_default_context().load_verify_locations(cadata=custom); sys.stdout.write(open(certifi.where()).read() + "\n" + custom)'

# Rebuild ca_dir/ca-bundle.pem from the image's public CA list plus
# ca_dir/custom-ca.pem, so an upgraded image's CA list is picked up too.
build_ca_bundle() { # args: image ca_dir
  local image="$1" dir="$2"
  local tmp="$dir/ca-bundle.pem.tmp"
  if ! docker run --rm -i --network none --entrypoint python3 "$image" -c "$CA_BUNDLE_PY" \
      <"$dir/custom-ca.pem" >"$tmp" 2>/dev/null \
      || ! grep -q -- '-----BEGIN CERTIFICATE-----' "$tmp"; then
    rm -f "$tmp"
    return 1
  fi
  chmod 644 "$tmp"
  mv "$tmp" "$dir/ca-bundle.pem"
  cp "$dir/custom-ca.pem" "$dir/ca-bundle.src.pem"
}

# True when ca_dir/ca-bundle.pem was built from the current custom-ca.pem.
# Compared against a copy taken at build time, not the bundle's tail: dropping
# the first of two CAs leaves a file the old bundle still ends with.
ca_bundle_is_current() { # args: ca_dir
  local dir="$1"
  [[ -f "$dir/ca-bundle.pem" && -f "$dir/custom-ca.pem" ]] || return 1
  cmp -s "$dir/custom-ca.pem" "$dir/ca-bundle.src.pem"
}

remove_ca_files() {
  rm -f "$CA_DIR/custom-ca.pem" "$CA_DIR/ca-bundle.pem" "$CA_DIR/ca-bundle.src.pem"
  rmdir "$CA_DIR" 2>/dev/null || true
}

# Make sure the bundle the CA compose file points at exists before the app starts:
# SSL_CERT_FILE naming a missing file breaks every HTTPS call the app makes.
ensure_ca_bundle() { # args: image
  [[ -f "$CA_COMPOSE_FILE" ]] || return 0
  info "Building the CA bundle from $1 and the custom CAs in ${CA_DIR}..."
  if build_ca_bundle "$1" "$CA_DIR"; then
    write_ca_compose_file "$CA_COMPOSE_FILE"  # its checksum covers the bundle
    success "CA bundle ready (${CA_DIR}/ca-bundle.pem)"
  elif ca_bundle_is_current "$CA_DIR"; then
    warn "Could not rebuild the CA bundle; keeping the existing ${CA_DIR}/ca-bundle.pem."
  elif [[ -f "$CA_DIR/ca-bundle.pem" ]]; then
    die "Could not rebuild the CA bundle for the changed CA certificates, and the existing bundle holds the previous ones. Re-run once $1 is available, or run ./install.sh --remove-ca-certs."
  else
    die "Could not build the CA bundle: $1 is not available locally. Re-run once the image can be pulled, or run ./install.sh --remove-ca-certs."
  fi
}

app_service_is_running() {
  docker ps \
    --filter "label=com.docker.compose.project=${PROJECT_NAME}" \
    --filter "label=com.docker.compose.service=pipeshub-ai" \
    --format '{{.ID}}' 2>/dev/null | grep . >/dev/null
}

# Return 0 if a RUNNING container in our project already publishes the given host
# port (i.e. the port is "in use" by our own stack, so a restart is fine).
port_owned_by_project() {
  local port="$1"
  docker ps \
    --filter "label=com.docker.compose.project=${PROJECT_NAME}" \
    --format '{{.Ports}}' 2>/dev/null | grep ":${port}->" >/dev/null
}

# Self-heal a reused/legacy .env that is missing a valid DATA_STORE (older
# installers did not write it). Resolve it the same way the wizard does — from
# existing data volumes, otherwise the product default (Neo4j) — so users are not
# forced into a manual --reconfigure. We only stop when the choice is genuinely
# unsafe: ambiguous data (both DBs have volumes) or an existing volume whose
# password was lost (a fresh password would fail authentication).
repair_graph_store() {
  case "${DATA_STORE:-}" in
    arangodb|neo4j) ;;   # already valid — nothing to heal
    *)
    _has_arango=false; _has_neo4j=false
    volume_exists "${PROJECT_NAME}_arango_data" && _has_arango=true
    volume_exists "${PROJECT_NAME}_neo4j_data"  && _has_neo4j=true

    if $_has_arango && $_has_neo4j; then
      die "DATA_STORE is unset in ${ENV_FILE}, but data volumes for BOTH graph
  databases exist (${PROJECT_NAME}_arango_data and ${PROJECT_NAME}_neo4j_data).
  Cannot safely choose one. Pick explicitly with:
    ./install.sh --reconfigure
  or set DATA_STORE=arangodb|neo4j in ${ENV_FILE}."
    elif $_has_arango; then
      DATA_STORE="arangodb"
      warn "DATA_STORE was unset; reusing the existing ArangoDB data volume (DATA_STORE=arangodb)."
    elif $_has_neo4j; then
      DATA_STORE="neo4j"
      warn "DATA_STORE was unset; reusing the existing Neo4j data volume (DATA_STORE=neo4j)."
    else
      # What every release so far ran when .env named none: not the default for new installs, should that change.
      DATA_STORE="neo4j"
      warn "DATA_STORE was unset; defaulting to Neo4j (no existing graph data found)."
    fi

    # The chosen DB needs a password. Keep an existing one; otherwise generate a
    # fresh one only when there is no volume yet. If a volume already exists but
    # its password is gone, a new one would fail auth — stop and let the user
    # reconfigure or reset.
    if [[ "$DATA_STORE" == "arangodb" ]]; then
      _graph_pw="$(get_existing_val ARANGO_PASSWORD "")"
      if [[ -z "$_graph_pw" ]]; then
        $_has_arango && die "The ArangoDB data volume (${PROJECT_NAME}_arango_data) exists but ARANGO_PASSWORD
  is missing from ${ENV_FILE}; its original password cannot be recovered, and a
  new one would fail authentication against the existing volume. Either:
    - set the known ARANGO_PASSWORD in ${ENV_FILE}, or
    - discard the data and start fresh:  ./install.sh --uninstall
      (or: docker volume rm ${PROJECT_NAME}_arango_data)"
        _graph_pw="$(gen_secret 16)"
      fi
      ARANGO_PASSWORD="$_graph_pw"
      persist_env_var ARANGO_PASSWORD "$ARANGO_PASSWORD"
    else
      _graph_pw="$(get_existing_val NEO4J_PASSWORD "")"
      if [[ -z "$_graph_pw" ]]; then
        $_has_neo4j && die "The Neo4j data volume (${PROJECT_NAME}_neo4j_data) exists but NEO4J_PASSWORD
  is missing from ${ENV_FILE}; its original password cannot be recovered, and a
  new one would fail authentication against the existing volume. Either:
    - set the known NEO4J_PASSWORD in ${ENV_FILE}, or
    - discard the data and start fresh:  ./install.sh --uninstall
      (or: docker volume rm ${PROJECT_NAME}_neo4j_data)"
        _graph_pw="$(gen_secret 16)"
      fi
      NEO4J_PASSWORD="$_graph_pw"
      persist_env_var NEO4J_PASSWORD "$NEO4J_PASSWORD"
    fi

    persist_env_var DATA_STORE "$DATA_STORE"
    success "Repaired graph DB configuration in .env (DATA_STORE=${DATA_STORE})."
    ;;
  esac
}

# Check if a Docker volume (by exact name) exists.
volume_exists() {
  # an exact lookup, not `volume ls | grep -q`: under pipefail grep's early exit can SIGPIPE docker and read as "absent"
  docker volume inspect "$1" >/dev/null 2>&1
}

# A store keeps the password it was first started with, so a new one for a volume that exists would lock the app out of
# it, and take down the install that uses it now (a second directory, or a lost .env).
# args: volume, the store's name
refuse_volume_without_password() {
  volume_exists "$1" || return 0
  die "The ${2} data volume ${1} exists, but its password is not in ${ENV_FILE},
  and a new password would not open it. Nothing was changed. Either:
    - run install.sh in the directory that has this install's .env, or copy that .env here, or
    - install a separate copy:  PIPESHUB_PROJECT=my-copy PIPESHUB_PORT=3200 ./install.sh, or
    - if you do not need that data, delete it and run this again:  docker volume rm ${1}"
}

# The project's mongodb container ids, one per line.
mongo_container_ids() {
  docker ps -aq \
    --filter "label=com.docker.compose.project=${PROJECT_NAME}" \
    --filter "label=com.docker.compose.service=mongodb" 2>/dev/null
}

# Whether this project has a mongodb service: docker-compose.postgres-only.yml removes it, and a MongoDB volume left by an
# earlier install is then not this project's to open. Yes when Compose cannot say, so that a caller stops on the error.
project_has_mongodb() {
  local services
  services="$(docker compose "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE" config --services 2>/dev/null)" || return 0
  [[ -z "$services" ]] || grep -qx mongodb <<<"$services"
}

MONGO_PROBE_WAIT_SECS=60

mongo_probe_name() { printf '%s-mongodb-rs-migrate' "$PROJECT_NAME"; }

stop_mongo_probe() {
  docker stop -t 60 "$(mongo_probe_name)" >/dev/null 2>&1 || true
  docker rm -f "$(mongo_probe_name)" >/dev/null 2>&1 || true
}

# Opens the data volume with a throwaway mongod that has no --auth and listens
# only on its own loopback, so reading it needs neither credentials nor a port.
start_mongo_probe() {
  local volume="$1" image="$2" probe i
  probe="$(mongo_probe_name)"
  stop_mongo_probe
  docker run -d --name "$probe" -v "${volume}:/data/db" \
    -e "GLIBC_TUNABLES=${MONGO_GLIBC_TUNABLES:-glibc.pthread.rseq=0}" \
    "$image" mongod --bind_ip 127.0.0.1 --wiredTigerCacheSizeGB 0.25 >/dev/null || return 1
  for (( i = 0; i < MONGO_PROBE_WAIT_SECS; i++ )); do
    if docker exec "$probe" mongosh --quiet --eval 'quit(db.adminCommand({ping: 1}).ok ? 0 : 1)' >/dev/null 2>&1; then
      return 0
    fi
    [[ "$(docker inspect -f '{{.State.Running}}' "$probe" 2>/dev/null)" == "true" ]] || return 1
    sleep 1
  done
  return 1
}

# How many users named $2 MongoDB container $1 holds in admin (it must run without --auth).
mongo_user_count() {
  docker exec -e PXH_MONGO_USER="$2" "$1" mongosh --quiet --eval \
    'print(db.getSiblingDB("admin").system.users.countDocuments({user: process.env.PXH_MONGO_USER, db: "admin"}))' 2>/dev/null
}

# What this project's MongoDB volume says about its root user while .env has no MONGO_PASSWORD; prints none, user,
# unreadable or unchecked. The hardened profile's MongoDB refuses to start with a user and no password, and no password
# can be made for a user that exists. Asked of a running mongodb container of this project (without a password it runs
# without --auth; one started with a password has its root user, and refuses the anonymous count), else of a throwaway
# mongod on the volume, never both: a running mongod holds the volume. --print-env-only starts no container, so with
# none running it answers unchecked: ensure_mongo_root_user checks at launch. Writes nothing.
mongo_root_user_state() {
  local volume="${PROJECT_NAME}_mongodb_data" user id image count=""
  user="$(env_unquoted MONGO_USERNAME admin)"
  if [[ -n "$(env_unquoted MONGO_PASSWORD)" || -n "${MONGO_URI:-}" ]] || ! volume_exists "$volume" || ! project_has_mongodb; then
    echo none; return 0
  fi
  id="$(docker ps -q --filter "label=com.docker.compose.project=${PROJECT_NAME}" \
    --filter "label=com.docker.compose.service=mongodb" 2>/dev/null | sed -n 1p)"
  if [[ -n "$id" ]]; then
    count="$(mongo_user_count "$id" "$user")" || count=""
    # The value is only tested, never printed: a non-empty root password means the volume holds the root user.
    if [[ ! "$count" =~ ^[0-9]+$ ]] && docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$id" 2>/dev/null \
         | grep '^MONGO_INITDB_ROOT_PASSWORD=.' >/dev/null; then
      echo user; return 0
    fi
  elif ${FLAG_PRINT_ENV_ONLY:-false}; then
    echo unchecked; return 0
  else
    image="$(docker compose "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE" config --images mongodb 2>/dev/null | sed -n 1p)"
    if [[ -n "$image" ]] && start_mongo_probe "$volume" "$image"; then
      count="$(mongo_user_count "$(mongo_probe_name)" "$user")" || count=""
    fi
    stop_mongo_probe
  fi
  if [[ ! "$count" =~ ^[0-9]+$ ]]; then echo unreadable
  elif (( count > 0 )); then echo user
  else echo none
  fi
}

# Whether MongoDB's start refuses an empty password, as the compose entrypoint decides it: on the hardened profile
# unless STORE_AUTH_CHECK=warn. With warn it starts without authentication, so the installer warns and goes on too.
mongo_auth_enforced() { # args: hardened(true|false)
  local check
  check="$(printf '%s' "$(env_unquoted STORE_AUTH_CHECK)" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')"
  [[ "$1" == true && "$check" != warn ]]
}

# Whether the bundled MongoDB would refuse to start for want of a password: it is enforced, .env has no MONGO_PASSWORD
# (read as Compose reads it), and no external MONGO_URI replaces it.
mongo_password_missing() {
  [[ -z "$(env_unquoted MONGO_PASSWORD)" && -z "${MONGO_URI:-}" ]] && mongo_auth_enforced "${PIPESHUB_HARDENED:-false}"
}

# A MongoDB volume's first start creates its root user from MONGO_PASSWORD, so one without a volume yet needs only a
# password in .env: generated as the wizard does, never shown.
generate_mongo_password() {
  MONGO_PASSWORD="$(gen_secret 16)"
  export MONGO_PASSWORD
  persist_env_var MONGO_PASSWORD "$MONGO_PASSWORD"
  info "Generated MONGO_PASSWORD in ${ENV_FILE}: the new MongoDB volume creates its root user with it."
}

# Check if a TCP port is bound on localhost.
# Priority:
#   1. ss (iproute2) — server-side listen check; present on all modern Linux,
#      including hardened builds where /dev/tcp is compiled out.
#   2. bash /dev/tcp — fast, zero-dependency; requires --enable-net-redirections
#      (absent in macOS system bash 3.2 and some hardened Linux builds).
#   3. nc -z — connection probe; ships on macOS and most Linux distros.
# If none of the above can determine state, assume free; Docker will surface a
# clear bind error if the port is actually taken.
port_in_use() {
  local port="$1"
  # ss: Linux (iproute2) — server-side listening check, most reliable
  if command -v ss >/dev/null 2>&1; then
    ss -tln 2>/dev/null | grep ":${port}\b" >/dev/null && return 0
    return 1
  fi
  # bash /dev/tcp: GNU/Linux bash, Homebrew bash on macOS
  ( : <>/dev/tcp/127.0.0.1/"$port" ) 2>/dev/null && return 0
  # nc -z: macOS system bash, Git Bash, Alpine, BusyBox
  if command -v nc >/dev/null 2>&1; then
    nc -z 127.0.0.1 "$port" 2>/dev/null && return 0
  fi
  return 1
}

# semver_gte <version> <minimum>: 0 if version >= minimum, 1 if older, 2 if the version has no leading number. Pure bash, as
# BusyBox and macOS sort lack -V or -C. A leading v and everything from the first character other than a digit or dot are
# dropped (2.29.1-desktop.1 is 2.29.1); major, minor and patch compare as numbers, a missing part as 0. The root install.sh
# has a copy; installer_test.sh checks that both agree.
semver_gte() {
  local a="${1#v}" b="${2#v}" i x y
  local -a av bv
  a="${a%%[!0-9.]*}"; b="${b%%[!0-9.]*}"
  [[ "$a" == [0-9]* ]] || return 2
  IFS=. read -r -a av <<<"$a"; IFS=. read -r -a bv <<<"$b"
  for i in 0 1 2; do
    x="${av[i]:-0}"; y="${bv[i]:-0}"
    if ((10#$x != 10#$y)); then ((10#$x > 10#$y)); return; fi
  done
}

# prompt_choice VAR "Question?" "default" opt1 opt2 ...
prompt_choice() {
  local var="$1" question="$2" default="$3"
  shift 3
  local opts=("$@")
  if $FLAG_YES; then printf -v "$var" '%s' "$default"; return; fi
  printf "\n  ${BOLD}%s${RESET}\n" "$question"
  local i=1
  for opt in "${opts[@]}"; do
    if [[ "$opt" == "$default" ]]; then
      printf "  ${GREEN}[%d] %s (default)${RESET}\n" "$i" "$opt"
    else
      printf "  [%d] %s\n" "$i" "$opt"
    fi
    (( i++ ))
  done
  printf "  Choice [${CYAN}1-%d${RESET}, press Enter for default]: " "${#opts[@]}"
  local reply; read -r reply
  if [[ -z "$reply" ]]; then
    printf -v "$var" '%s' "$default"
  elif [[ "$reply" =~ ^[0-9]+$ ]] && (( reply >= 1 && reply <= ${#opts[@]} )); then
    printf -v "$var" '%s' "${opts[$((reply-1))]}"
  else
    warn "Invalid choice, using default: $default"
    printf -v "$var" '%s' "$default"
  fi
}

# prompt_input VAR "Question?" "default"
prompt_input() {
  local var="$1" question="$2" default="$3"
  if $FLAG_YES; then printf -v "$var" '%s' "$default"; return; fi
  printf "\n  ${BOLD}%s${RESET} [${CYAN}%s${RESET}]: " "$question" "$default"
  local reply; read -r reply
  printf -v "$var" '%s' "${reply:-$default}"
}

# ==============================================================================
# RELEASE FILES (standalone installs)
# The root install.sh writes .pipeshub-release beside the files it downloads. A run that changes the version moves
# those files to the new version's release first, then runs that release's installer with the same arguments.
# A checkout has no such file: git moves its files.
# ==============================================================================
# The same three lists as the root install.sh (installer_day2_test.sh keeps them equal).
compose_download_files() { # args: the compose file -> the paths beside it to download, one per line
  { grep -oE 'seccomp=\./[A-Za-z0-9_./-]+' "$1" | sed 's|^seccomp=\./||'
    # Neo4j's memory wrapper, which docker-compose.yml bind-mounts as the container's entrypoint (a missing source is created as a directory).
    grep -oE '^[[:space:]]*-[[:space:]]+\./neo4j/[A-Za-z0-9_./-]+:' "$1" | sed -E 's|^[[:space:]]*-[[:space:]]+\./||; s|:$||'
  } | sort -u
}
installer_download_files() { # args: the installer -> the scripts it runs beside it, one per line
  grep -oE '/scripts/[A-Za-z0-9_.-]+\.sh' "$1" | sed 's|^/||' | sort -u
}
store_override_files() { # args: the installer -> the Compose files beside it that a new install's stores need, one per line
  sed -n 's/^PG_STORES_OVERRIDES="\(.*\)"$/\1/p' "$1" | tr ':' '\n'
}

# The files these installers download, with their checksums as written, so that a file edited since is noticed.
FILES_MANIFEST=".pipeshub-files.cksum"
record_files() { # args: dir file... -> notes each file as it is now
  local dir="$1" file; shift
  for file in "$@"; do printf '%s\t%s\n' "$(cksum <"$dir/$file")" "$file"; done >"$dir/$FILES_MANIFEST"
}
# Copies every file that differs from what was written here aside, and says so. args: dir copy-folder file...
keep_edited_files() {
  local dir="$1" to="$2" file was; shift 2
  [[ -f "$dir/$FILES_MANIFEST" ]] || return 0
  for file in "$@"; do
    [[ -f "$dir/$file" ]] || continue
    was="$(awk -F'\t' -v f="$file" '$2 == f { print $1 }' "$dir/$FILES_MANIFEST")"
    [[ -n "$was" && "$was" != "$(cksum <"$dir/$file")" ]] || continue
    mkdir -p "$(dirname "$to/$file")" && cp -p "$dir/$file" "$to/$file" || return 1
    echo "! You edited $file. The release's copy replaces it; yours is kept as $to/$file."
  done
}

# Pulls what a new version runs before anything is changed. An image that is already here counts when the registry does
# not answer; any that is neither stops the run, all named at once. args: tag compose-args...
pull_before_change() {
  local tag="$1" images image absent="" sandbox profiles; shift
  sandbox="$(_unquote "$(_saved_env_val SANDBOX_DOCKER_IMAGE)")"
  [[ "$sandbox" != pipeshubai/pipeshub-sandbox:* ]] || sandbox="pipeshubai/pipeshub-sandbox:${tag}"
  profiles="${COMPOSE_PROFILES:-$(_unquote "$(_saved_env_val COMPOSE_PROFILES)")}"
  new_compose() {
    IMAGE_TAG="$tag" PIPESHUB_APP_PINNED="" PIPESHUB_SANDBOX_PINNED="" PIPESHUB_MIGRATE_PINNED="" SANDBOX_DOCKER_IMAGE="$sandbox" \
      PIPESHUB_IMAGE="${PIPESHUB_IMAGE:-$DEFAULT_APP_IMAGE_REPO}" COMPOSE_PROFILES="$profiles" \
      docker compose "${_PULL_ARGS[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE" "$@"
  }
  _PULL_ARGS=("$@")
  # A configuration Compose cannot read says so itself, before a pull fails for it and blames the image.
  new_compose config -q \
    || die "Docker Compose cannot read this configuration (its message is above). Nothing was changed."
  info "Pulling the images of ${tag} before anything is changed..."
  new_compose pull --ignore-pull-failures || true
  # A service made on this host (pull_policy: build) or scaled to 0 needs no image from a registry.
  images="$(new_compose config | awk '
    /^[^ ]/ { in_services = ($0 == "services:") }
    in_services && /^  [^ ]/ { if (image != "" && !skip) print image; skip = 0; image = "" }
    in_services && /^    image: / { image = $2; gsub(/"/, "", image) }
    in_services && /^    [^ ]/ { in_deploy = ($0 == "    deploy:") }
    in_services && (/^    (pull_policy: build|scale: 0)$/ || (in_deploy && /^      replicas: 0$/)) { skip = 1 }
    END { if (image != "" && !skip) print image }')" \
    || die "Docker Compose cannot read the new version's configuration (output above). Nothing was changed."
  for image in $(printf '%s\n' $images | sort -u); do
    docker image inspect "$image" >/dev/null 2>&1 || absent="${absent} ${image}"
  done
  [[ -z "$absent" ]] \
    || die "These images could not be pulled and are not on this machine:${absent}. Nothing was changed: the files, ${ENV_FILE} and a running stack are as they were."
}

RELEASE_MARKER="${SCRIPT_DIR}/.pipeshub-release"
RELEASES_DIR="${SCRIPT_DIR}/.pipeshub-releases"
_RELEASE_STAGE=""
_RELEASE_FILES=()

stage_release_file() { # args: ref path -> 0 when downloaded into the stage
  mkdir -p "$(dirname "$_RELEASE_STAGE/$2")" \
    && curl -fsSL --max-time 300 "https://raw.githubusercontent.com/pipeshub-ai/pipeshub-ai/$1/deployment/docker-compose/$2" \
      -o "$_RELEASE_STAGE/$2" && [[ -s "$_RELEASE_STAGE/$2" ]]
}

# Downloads and checks the whole set of release $1; nothing outside the stage changes. args: ref
stage_release() {
  local ref="$1" file files
  _RELEASE_FILES=()
  for file in docker-compose.yml install.sh; do
    stage_release_file "$ref" "$file" || { error "Could not download ${file} of ${ref}."; return 1; }
    _RELEASE_FILES+=("$file")
  done
  files="$(compose_download_files "$_RELEASE_STAGE/docker-compose.yml"; installer_download_files "$_RELEASE_STAGE/install.sh"
    store_override_files "$_RELEASE_STAGE/install.sh")"
  while IFS= read -r file; do
    [[ -n "$file" ]] || continue
    case "/$file/" in */../*) error "${ref} names a file outside the install folder (${file})."; return 1 ;; esac
    stage_release_file "$ref" "$file" || { error "Could not download ${file} of ${ref}."; return 1; }
    _RELEASE_FILES+=("$file")
  done <<< "$files"
  if stage_release_file "$ref" rollback.sh; then _RELEASE_FILES+=(rollback.sh); else warn "rollback.sh could not be downloaded for ${ref}; the one here stays."; fi
  for file in "${_RELEASE_FILES[@]}"; do
    [[ ! -d "${SCRIPT_DIR}/$file" ]] || { error "${SCRIPT_DIR}/$file is a directory, but the release has a file there."; return 1; }
    case "$file" in
      *.sh) bash -n "$_RELEASE_STAGE/$file" || { error "${file} of ${ref} is not a complete script."; return 1; }
            chmod +x "$_RELEASE_STAGE/$file" ;;
    esac
  done
  # An error page or a cut download in place of the file.
  grep -q '^services:' "$_RELEASE_STAGE/docker-compose.yml" || { error "${ref}'s docker-compose.yml is not a Compose file."; return 1; }
}

# Moves $1 over $2 by rename, so a script that is being read (this one) is never rewritten under its reader.
replace_file() { # args: source destination
  mkdir -p "$(dirname "$2")" && cp -p "$1" "$2.pipeshub-new" && mv -f "$2.pipeshub-new" "$2"
}

restore_release() { # args: kept-folder ref
  local file rc=0
  for file in "${_RELEASE_FILES[@]}"; do
    if [[ -f "$1/$file" ]]; then replace_file "$1/$file" "${SCRIPT_DIR}/$file" || rc=1; else remove_added_file "$SCRIPT_DIR" "$file" || rc=1; fi
  done
  printf '%s\n' "$2" >"$RELEASE_MARKER" || rc=1
  if [[ -f "$1/$FILES_MANIFEST" ]]; then replace_file "$1/$FILES_MANIFEST" "${SCRIPT_DIR}/$FILES_MANIFEST" || rc=1
  else rm -f "${SCRIPT_DIR:?}/$FILES_MANIFEST" || rc=1; fi
  return "$rc"
}

# Files a run with sudo writes go to the owner of the install folder, so that their next run can replace them.
give_to_dir_owner() { # args: path...
  [[ "$(id -u)" == 0 ]] || return 0
  chown -R "$(stat -c '%u:%g' "$SCRIPT_DIR" 2>/dev/null || stat -f '%u:%g' "$SCRIPT_DIR")" "$@" 2>/dev/null || true
}

# The release that last opened the volume, kept in the volume itself. The storage guard in the qdrant command
# (deployment/helm/pipeshub-ai/files/qdrant-storage-guard.sh) reads and rewrites it on every start; this installer
# writes it before each release it runs on the volume.
QDRANT_MARKER="/qdrant/storage/.pipeshub-qdrant-version"
# The release that last finished opening it (the guard's watcher writes it once Qdrant answers /readyz; this installer
# after each step). A release that started and never finished is opened again before anything newer.
QDRANT_OPENED="/qdrant/storage/.pipeshub-qdrant-opened"

# A file of the volume, read in a throwaway container. It prints nothing for a missing file, and fails only when the
# image cannot be run.
qdrant_volume_read() { # args: volume image path
  docker run --rm --network none --cap-drop ALL --security-opt no-new-privileges:true \
    -v "$1:/qdrant/storage:ro" --entrypoint sh "$2" -c '[ ! -f "$1" ] || cat "$1"' _ "$3"
}

# A release a file of the volume names (its first line), nothing when there is none.
qdrant_volume_release() { # args: volume image path
  local out
  out="$(qdrant_volume_read "$1" "$2" "$3")" || return 1
  printf '%s\n' "$out" | sed -n 1p | tr -d '[:space:]'
}

# The saved pin of tag $1, or nothing. A run that was given another repository drops the pin (apply_requested_image_repo).
saved_app_pin() { # args: tag
  local pin
  pin="$(_unquote "$(_saved_env_val PIPESHUB_APP_PINNED)")"
  [[ "$pin" == *":${1}@"* ]] || return 0
  ! repo_changes || return 0
  printf '%s' "$pin"
}

# Whether this run was given another image repository than the install's. The images here are then not what it starts:
# the launch pulls the new repository's.
repo_changes() {
  local saved
  [[ -n "${_ASKED_IMAGE:-}" ]] || return 1
  saved="$(_unquote "$(_saved_env_val PIPESHUB_IMAGE)")"
  [[ "$saved" != *'$'* ]] || saved="$(env_resolved PIPESHUB_IMAGE)"
  [[ "$_ASKED_IMAGE" != "${saved:-$DEFAULT_APP_IMAGE_REPO}" ]]
}

# The app image a run of version $1 starts here: the saved pin of that tag, else the tag in the install's repository.
app_ref() { # args: tag
  local pin repo
  pin="$(saved_app_pin "$1")"
  [[ -z "$pin" ]] || { printf '%s' "$pin"; return 0; }
  repo="${PIPESHUB_IMAGE:-$(_unquote "$(_saved_env_val PIPESHUB_IMAGE)")}"
  # A saved line may name another setting, as Compose reads it.
  [[ "$repo" != *'$'* ]] || repo="$(env_resolved PIPESHUB_IMAGE)"
  printf '%s:%s' "${repo:-$DEFAULT_APP_IMAGE_REPO}" "$1"
}

# "version|capabilities" of an image here; fails when its labels cannot be read.
image_labels() { # args: image
  local out
  out="$(docker image inspect "$1" --format "labels:{{ index .Config.Labels \"org.opencontainers.image.version\" }}|{{ index .Config.Labels \"${APP_IMAGE_CAPABILITIES_LABEL}\" }}" 2>/dev/null)" || return 1
  [[ "$out" == labels:*"|"* ]] || return 1
  out="${out#labels:}"; printf '%s' "${out//<no value>/}"
}

# Whether an image's own labels say which PipesHub it is: yes, no, or nothing when they cannot be read. A version label
# alone can be a base image's (24.04), so without the capabilities label only one of 0.x or 1.x counts.
names_a_release() { # args: image
  local out
  out="$(image_labels "$1")" || return 0
  if [[ -n "${out#*|}" || "${out%%|*}" =~ ^v?[01]\. ]]; then echo yes; else echo no; fi
}

# The major release a version is of. Its image says it first: every image from 2.0 on carries ai.pipeshub.capabilities,
# whatever it is tagged or labelled. A version label is only believed when it says 0.x or 1.x (some 1.x ones have an
# empty label): another can be a base image's, like 24.04. Else the tag, when that is a version. An image with labels
# that say neither is taken as 1.x; nothing is printed when they cannot be read and the tag is no version.
release_major() { # args: tag [image]
  local out="" number="" image="${2:-}"
  [[ ! "$1" =~ ^v?([0-9]+)\.[0-9] ]] || number="${BASH_REMATCH[1]}"
  # A tag that names no release says nothing about an image not named yet: the local one may be about to be pulled over.
  [[ -n "$image" || -z "$number" ]] || image="$(app_ref "${1#v}")"
  if [[ -n "$image" ]]; then
    # A registry of the operator's own may number its builds itself, so its image is asked before the number is believed;
    # an upgrade asks for the one it would start, which may be newer than the copy here.
    if [[ "$number" == [01] && "${image%:*}" != "$DEFAULT_APP_IMAGE_REPO" && "$image" != "${DEFAULT_APP_IMAGE_REPO}:"* ]] \
        && may_pull && { $FLAG_UPGRADE || repo_changes || ! docker image inspect "$image" >/dev/null 2>&1; }; then
      docker pull "$image" >&2 || true
    fi
    if out="$(image_labels "$image")"; then
      [[ -z "${out#*|}" ]] || { printf 2; return 0; }
      [[ ! "${out%%|*}" =~ ^v?([01])\. ]] || { printf '%s' "${BASH_REMATCH[1]}"; return 0; }
    fi
  fi
  if [[ -n "$number" ]]; then printf '%s' "$number"
  elif [[ "$out" == *"|"* ]]; then printf 1
  fi
}

# What the Qdrant volume's own record says opened it: "2x", "1x" (1.x ran Qdrant 1.15), "silent" (no volume, no record,
# or an external Qdrant) or "unreadable". VOLUME_NOTE says what could not be read.
VOLUME_SAYS=""
VOLUME_NOTE=""
read_volume_record() {
  local volume names image id records compose_image record
  local -a images=()
  [[ -z "$VOLUME_SAYS" ]] || return 0
  VOLUME_SAYS=silent
  ! external_store_override qdrant || return 0
  volume="$(resolve_project_name)_qdrant_storage"
  if ! names="$(docker volume ls -q 2>/dev/null)"; then
    VOLUME_SAYS=unreadable; VOLUME_NOTE="the list of Docker volumes"; return 0
  fi
  grep -qxF "$volume" <<<"$names" || return 0
  # Any image here that has a shell can read it: the project's Qdrant, the one the Compose file names, the app's.
  id="$(docker ps -aq --filter "label=com.docker.compose.project=$(resolve_project_name)" \
    --filter "label=com.docker.compose.service=qdrant" 2>/dev/null | sed -n 1p)"
  [[ -z "$id" ]] || images+=("$(docker inspect -f '{{.Config.Image}}' "$id" 2>/dev/null)")
  compose_image="$(sed -n 's/^ *image: *\(qdrant\/qdrant:[^ }"]*\).*/\1/p' "$COMPOSE_FILE" 2>/dev/null | sed -n 1p)"
  images+=("$compose_image" "$(app_ref "$(_unquote "$(_saved_env_val IMAGE_TAG)")")")
  VOLUME_SAYS=unreadable; VOLUME_NOTE="the record of the volume ${volume}"
  local qdrant_read_local=1
  for image in "${images[@]}" pull; do
    if [[ "$image" == pull ]]; then
      image="$compose_image"; qdrant_read_local=""
      [[ -n "$image" ]] && may_pull && docker pull "$image" >&2 || return 0
    fi
    [[ -n "$image" ]] || continue
    # A line "r:<release>" for each record that is there. One that is there and names nothing (a power cut can leave a
    # file empty or full of zeros) is not the same as none: only 2.x writes them.
    records="$(docker run --rm ${qdrant_read_local:+--pull=never} --network none --cap-drop ALL --security-opt no-new-privileges:true \
      -v "$volume:/qdrant/storage:ro" --entrypoint sh "$image" \
      -c 'for f; do [ ! -e "$f" ] || printf "r:%s\n" "$(head -n 1 "$f" | tr -d "\000 \t\r")"; done' _ \
      "$QDRANT_MARKER" "$QDRANT_OPENED" 2>/dev/null)" || continue
    VOLUME_SAYS=silent; VOLUME_NOTE=""
    while IFS= read -r record; do
      [[ "$record" == r:* ]] || continue
      record="${record#r:}"
      if [[ "$record" =~ ^v?1\.15(\.|$) ]]; then [[ "$VOLUME_SAYS" == 2x ]] || VOLUME_SAYS=1x
      elif [[ "$record" =~ ^v?[0-9]+\.[0-9]+ ]]; then VOLUME_SAYS=2x
      else VOLUME_SAYS=unreadable; VOLUME_NOTE="the record of the volume ${volume}, which names no Qdrant release"; return 0
      fi
    done <<<"$records"
    return 0
  done
}

# The release this installer is of, to name in an upgrade: what the one-line installer wrote beside the files it
# downloaded, else the tag a checkout is on. "latest", the newest release, when neither says.
own_release() {
  local ref=""
  [[ ! -f "$RELEASE_MARKER" ]] || ref="$(sed -n 1p "$RELEASE_MARKER")"
  resolve_banner_dirs
  # Only a checkout's tags are PipesHub's: an install folder can lie inside a repository of the operator's own.
  if [[ -z "$ref" ]] && $BANNER_IN_CLONE; then ref="$(git -C "$SCRIPT_DIR" describe --tags --exact-match 2>/dev/null)" || ref=""; fi
  if [[ "$ref" =~ ^v([2-9]|[1-9][0-9]+)\.[0-9]+\.[0-9]+(-(alpha|beta|rc)\.[0-9]+)?$ ]]; then printf '%s' "${ref#v}"
  else printf latest
  fi
}

# The command that upgrades this install to 2.x. An install folder's own install.sh may be 1.x's again by the time it is
# run (the one-line installer puts the old files back after a refusal), so a folder gets the one-line installer's, which
# is downloaded before it runs.
upgrade_command() { # args: "-slim" or nothing [the version to name as it is]
  local to="${2:-}" pre="" move="--upgrade "
  if [[ -z "$to" ]]; then
    to="$(own_release)"
    if [[ -n "$1" ]]; then [[ "$to" == latest ]] && to=slim || to+="$1"; fi
  fi
  # Without an .env there is no install to upgrade, only one to begin.
  [[ -f "$ENV_FILE" ]] || move=""
  [[ -z "${PIPESHUB_PROJECT:-}" ]] || pre="PIPESHUB_PROJECT=$(printf '%q' "$PIPESHUB_PROJECT") "
  resolve_banner_dirs
  if $BANNER_IN_CLONE; then
    printf '%s%q %s--version %s' "$pre" "${SCRIPT_DIR}/install.sh" "$move" "$to"
  else
    printf 'd="$(mktemp -d)" && curl -fsSL https://get.pipeshub.com/install -o "$d/install.sh" && %sPIPESHUB_DIR=%q bash "$d/install.sh" %s--version %s' \
      "$pre" "$SCRIPT_DIR" "$move" "$to"
  fi
}

# The git commands that bring a checkout to the files of tag $1, by whatever name it knows this project's repository.
checkout_command() { # args: tag
  local root remote="" name url _
  root="$(printf '%q' "$BANNER_CLI_DIR")"
  if ! git -C "$BANNER_CLI_DIR" rev-parse -q --verify "refs/tags/$1" >/dev/null 2>&1; then
    while read -r name url _; do
      [[ "$url" != *pipeshub-ai/pipeshub-ai* ]] || { remote="$name"; break; }
      [[ -n "$remote" && "$name" != origin ]] || remote="$name"
    done < <(git -C "$BANNER_CLI_DIR" remote -v 2>/dev/null)
    printf 'git -C %s fetch %s tag %s && ' "$root" "${remote:-origin}" "$1"
  fi
  printf 'git -C %s checkout %s' "$root" "$1"
}

# The saved override files that 1.x releases do not ship (1.3.0 had only these), for a way back to say so.
overrides_1x_lacks() {
  local file out=""
  local -a saved=()
  IFS=: read -r -a saved <<<"${PIPESHUB_COMPOSE_OVERRIDES:-}"
  for file in ${saved[@]+"${saved[@]}"}; do
    [[ "$file" == docker-compose.*.yml && "$file" != */* ]] || continue
    case "$file" in
      docker-compose.override.yml|docker-compose.build.neo4j.yml|docker-compose.parsing.yml|docker-compose.postgres-docstore.yml|docker-compose.prod-legacy.yml) ;;
      *) out+="${out:+ }${file}" ;;
    esac
  done
  printf '%s' "$out"
}

GUIDE_URL="https://github.com/pipeshub-ai/pipeshub-ai/blob/main/deployment/docker-compose/ADVANCED_DEPLOYMENT.md"

# PIPESHUB_DATA_2X (mark_started): true once this 2.x installer started the data; any other value says nothing.
# Installs from before that line name the Qdrant that opened their data (1.x ran 1.15 and records nothing), or a 2.x release.
refuse_return_to_1x() { # args: the version asked for [its image, which says the release of a tag that is not a version]
  local here opened data major to="${1#v}" env2x=""
  here="$(_unquote "$(_saved_env_val IMAGE_TAG)")"; opened="$(_unquote "$(_saved_env_val QDRANT_STORAGE_VERSION)")"
  data="$(_unquote "$(_saved_env_val PIPESHUB_DATA_2X)")"
  [[ -n "$1" ]] || return 0
  [[ ! ( "$data" == true || ( -n "$opened" && "$opened" != 1.15* ) || "$here" =~ ^([2-9]|[1-9][0-9]+)\. ) ]] || env2x=yes
  major="$(release_major "$1" "${2:-}")"
  [[ -z "$major" || "$major" == 0 || "$major" == 1 ]] || return 0
  # The volume's own record says whether 2.x opened the data; .env counts where the volume says nothing.
  if [[ -n "$major" ]]; then
    read_volume_record
    case "$VOLUME_SAYS" in
      2x) ;;
      1x) return 0 ;;
      *)
        if [[ -z "$env2x" ]]; then
          # Any other run is refused by refuse_1x; the command this one prints would start the release it saves.
          [[ "$VOLUME_SAYS" == unreadable && "$here" != "${1#v}" ]] && $FLAG_PRINT_ENV_ONLY || return 0
          die "Could not read ${VOLUME_NOTE}, so whether 2.x has converted the search data is not known, and a 1.x release must not run on converted data. Nothing was changed. Run this again when it can be read."
        fi ;;
    esac
  else
    # With no image named yet, the check comes again once it is pulled.
    [[ -n "${2:-}" ]] || return 0
    local known="Nothing shows that it is 2.x, and this installer runs 2.x only."
    [[ -z "$env2x" ]] || known="2.0 has opened the data of this install, which a 1.x release must not run."
    die "Cannot tell which release '${1}' is: the image ${2} has no labels that can be read here. ${known} Nothing was started. $(way_on_2x "$2" "$env2x")"
  fi
  [[ "$1" =~ ^v?[0-9]+\.[0-9] ]] || to="${1} (a 1.x release)"
  [[ -z "$here" || "$here" == "${1#v}" ]] || to="from ${here} to ${to}"
  [[ "$to" == from\ * ]] || to="to ${to}"
  local on="" image="${2:-}"
  # Each command on a line of its own, to be copied as it stands.
  local unlabelled=""
  [[ -z "$image" || "$1" =~ ^v?[0-9]+\.[0-9] || "$(names_a_release "$image")" != no ]] || unlabelled=yes
  if [[ "$here" =~ ^v?[01]\.[0-9] ]] || { [[ -n "$unlabelled" ]] && ! own_build "$image"; }; then
    on="
To go on with 2.x instead:
  $(upgrade_command "$([[ "$here" != slim && "$here" != *-slim ]] || printf -- -slim)")"
  fi
  # A build with no labels at all looks like a 1.x one. PipesHub's own without them are of 1.x.
  if [[ -n "$unlabelled" ]] && own_build "$image"; then
    on+="
The image ${image} has no labels of a PipesHub release. $(name_it_2x "$image")"
  fi
  die "This install cannot go back ${to}. 2.0 converts the search data (Qdrant), and a 1.x release opens converted data without an error, so search could be wrong with nothing to show it. Nothing was changed. To run 1.x again, restore the backup from before the upgrade: ${GUIDE_URL}#going-back-to-1x${on}"
}

# Whether an image is a build of the operator's own, and not PipesHub's from Docker Hub.
own_build() { # args: image
  local ref="${1#docker.io/}"
  [[ "$ref" != "$DEFAULT_APP_IMAGE_REPO" && "$ref" != "${DEFAULT_APP_IMAGE_REPO}:"* && "$ref" != "${DEFAULT_APP_IMAGE_REPO}@"* ]]
}

# What runs 2.x when an image cannot be read. PipesHub's own images are never to be tagged as another release.
way_on_2x() { # args: image "yes" when 2.0 has opened the data
  local cmd
  ! own_build "$1" || { name_it_2x "$1"; return; }
  cmd="$(upgrade_command "")"
  # "latest" is the tag that could not be read.
  printf 'Name a release of 2.x by its number, and upgrade to it after a backup of your data:\n  %s' "${cmd/--version latest/--version X.Y.Z}"
  [[ -n "$2" ]] || printf '\nOr stay on 1.x with the steps under "Stay on 1.x": %s#stay-on-1x' "$GUIDE_URL"
}

# How to go on with a 2.x build whose image does not say so: a tag that names its release, which any registry can hold.
name_it_2x() { # args: image
  local repo="${1%@*}" release
  [[ "${repo##*/}" != *:* ]] || repo="${repo%:*}"
  release="$(own_release)"
  [[ "$release" != latest ]] || release="X.Y.Z"
  printf 'If it is a 2.x build, give it a tag that names its release and run that: docker tag %s %s:%s && ./install.sh --version %s --no-pull' \
    "$1" "$repo" "$release" "$release"
}

# This installer's Compose files start Qdrant 1.20.2 and 2.x settings whatever the app is, so it starts 2.x only: no 1.x
# release was tested with them, and search data converted under one could not go back. Each 1.x has an installer of its own.
refuse_1x() { # args: the version this run starts, its image (for a tag that is not a version), whether there is an install
  local major what="PipesHub ${1}" version="${1#v}" here suffix="" stay lacks
  major="$(release_major "$1" "${2:-}")"
  [[ "$major" == 0 || "$major" == 1 ]] || return 0
  [[ "$1" =~ ^v?[0-9]+\.[0-9] ]] || what="'${1}'"
  [[ "$version" != slim && "$version" != *-slim ]] || suffix="-slim"
  # A tag that names no release leads back to the last 1.x.
  [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+(-(alpha|beta|rc)\.[0-9]+)?(-slim)?$ ]] || version="1.3.0${suffix}"
  # Also for a new install: its volume can be one that is already here.
  read_volume_record
  if ! $3; then
    stay="Install it with its own installer: curl -fsSL https://get.pipeshub.com/install | PIPESHUB_REF=v${version%-slim} bash -s -- --version ${version}"
    [[ "$VOLUME_SAYS" != unreadable ]] \
      || stay="Could not read ${VOLUME_NOTE}, which may hold data that 2.x has converted, so no command for 1.x is given. Run this again when it can be read."
    [[ "$VOLUME_SAYS" != 2x ]] \
      || stay="A Qdrant volume of this project is here that 2.x has converted, and a 1.x release must not run on it, so no command for 1.x is given. To run 1.x again, restore the backup from before the upgrade: ${GUIDE_URL}#going-back-to-1x"
    die "${what} is a ${major}.x release, and this is the installer of 2.x, which installs 2.x only. Nothing was written here. ${stay}"
  fi
  here="$(_unquote "$(_saved_env_val IMAGE_TAG)")"
  [[ "$here" != slim && "$here" != *-slim ]] || suffix="-slim"
  resolve_banner_dirs
  if [[ "$VOLUME_SAYS" == unreadable ]]; then
    die "${what} is a ${major}.x release, and this is the installer of 2.x, which runs 2.x only. Nothing was changed. Could not read ${VOLUME_NOTE}, so whether 2.x has converted the search data is not known, and staying on 1.x is not offered. To upgrade to 2.x, after a backup of your data:
  $(upgrade_command "$suffix")"
  fi
  if $BANNER_IN_CLONE; then
    stay="or stay on 1.x, with that release's own files and installer:
  $(checkout_command "v${version%-slim}") && ${PIPESHUB_PROJECT:+PIPESHUB_PROJECT=$(printf '%q' "$PIPESHUB_PROJECT") }$(printf '%q' "${SCRIPT_DIR}/install.sh") --upgrade --version ${version}"
  else
    stay="or stay on 1.x (release ${version}) with the steps under \"Stay on 1.x\": ${GUIDE_URL}#stay-on-1x"
  fi
  lacks="$(overrides_1x_lacks)"
  [[ -z "$lacks" ]] || stay+="
  1.x does not ship ${lacks}: unless that is a file of yours, take it out of PIPESHUB_COMPOSE_OVERRIDES in ${ENV_FILE} before going to 1.x."
  if [[ -n "${2:-}" && ! "$1" =~ ^v?[0-9]+\.[0-9] && "$(names_a_release "$2")" == no ]] && own_build "$2"; then
    stay+="
The image ${2} has no labels of a PipesHub release. $(name_it_2x "$2")"
  fi
  die "${what} is a ${major}.x release, and this is the installer of 2.x, which runs 2.x only. Nothing was changed. Either upgrade to 2.x, after a backup of your data:
  $(upgrade_command "$suffix")
${stay}"
}

# Whether this run starts the files that COMPOSE_FILE in .env names (engines_compose_files): the runs that switch engines.
reads_saved_compose_file() {
  [[ -n "${SAVED_COMPOSE_FILE:-}" ]] || return 1
  if $FLAG_UPGRADE; then $FLAG_ENABLE_ENGINES; return; fi
  { $FLAG_ENABLE_ENGINES || $FLAG_DISABLE_ENGINES; } && ! $FLAG_RECONFIGURE
}

# The app's image when a file this run reads beside docker-compose.yml names one of its own, which the saved tag then says
# nothing about; nothing otherwise. Compose is asked with a made-up pin: the base file's image comes back as that.
app_image_of_overrides() { # args: tag
  local image probe="pipeshub.invalid/app:probe"
  # Judged before the engine steps select these files; one that is missing is reported there (this runs in a subshell).
  if reads_saved_compose_file; then engines_compose_files no-ca >/dev/null 2>&1
  else [[ -n "${PIPESHUB_COMPOSE_OVERRIDES:-}" ]] || return 0; fi
  image="$(PIPESHUB_APP_PINNED="$probe" IMAGE_TAG="$1" docker compose "${COMPOSE_FILES[@]}" --env-file "$ENV_FILE" config pipeshub-ai 2>/dev/null \
    | awk '/^  [^ ]/ { service = $1 } service == "pipeshub-ai:" && /^    image: / { gsub(/["\047]/, "", $2); print $2 }')" || return 0
  [[ "$image" == "$probe" ]] || printf '%s' "$image"
}

# Judges the image that such a file names; fails when there is none. An image of the operator's own that names no release
# is their affair. PipesHub's own without labels are of 1.x.
_OVERRIDE_PULLED=""
judge_override_image() { # args: tag
  local image tag="" major named_in=PIPESHUB_COMPOSE_OVERRIDES
  # It starts nothing, and reads the image of the saved tag (engines_app_image).
  ! $FLAG_ADD_CLAUDE_CODE || return 1
  ! reads_saved_compose_file || named_in="COMPOSE_FILE or PIPESHUB_COMPOSE_OVERRIDES"
  image="$(app_image_of_overrides "$1")"
  [[ -n "$image" ]] || return 1
  tag="${image%@*}"; tag="${tag##*/}"
  if [[ "$tag" == *:* ]]; then tag="${tag##*:}"; else tag=""; fi
  # An upgrade starts what the registry has now, not the copy here (release_major does the same for a number).
  if $FLAG_UPGRADE && [[ ! "$tag" =~ ^v?[0-9]+\.[0-9] && "$image" != "$_OVERRIDE_PULLED" ]] && may_pull; then
    docker pull "$image" >&2 || true
    _OVERRIDE_PULLED="$image"
  fi
  [[ "$tag" =~ ^v?[0-9]+\.[0-9] || "$(names_a_release "$image")" == yes ]] || ! own_build "$image" || return 0
  major="$(release_major "$tag" "$image")"
  [[ "$major" == 0 || "$major" == 1 ]] || return 0
  die "The app image ${image}, which a file in ${named_in} names, is of ${major}.x, and this is the installer of 2.x, which runs 2.x only. Nothing was started. Name a 2.x image in that file, or take the image out of it."
}

# refuse_1x for an existing install, before anything of it changes: the version asked for, else the saved tag. A tag that
# is not a version says its release by the image this run would start, which is pulled first when the run moves it.
refuse_1x_install() {
  local asked="${CLI_VERSION:-${PIPESHUB_VERSION:-}}" want moved="" repo ref pin
  want="$asked"
  # A bundle's own version does not move an install: that takes --upgrade.
  if [[ -n "$OFFLINE_BUNDLE" ]] && ! $FLAG_UPGRADE; then
    [[ -z "$asked" ]] || refuse_return_to_1x "$asked"
    want=""
  fi
  # Set when this run takes the tag to whatever it leads to now.
  ! $FLAG_UPGRADE || moved=yes
  [[ -z "$want" ]] || moved=yes
  ! repo_changes || moved=yes
  want="${want:-$(_unquote "$(_saved_env_val IMAGE_TAG)")}"; want="${want:-latest}"
  # A version asked for is judged as well: the other services of this project come from it.
  if judge_override_image "$want" && [[ -z "$asked" ]]; then return 0; fi
  # Writes the settings and starts nothing: only a return to 1.x is refused, by what is here.
  if $FLAG_PRINT_ENV_ONLY; then refuse_return_to_1x "${asked:-$want}"; return 0; fi
  repo="${PIPESHUB_IMAGE:-$(_unquote "$(_saved_env_val PIPESHUB_IMAGE)")}"
  ref="${repo:-$DEFAULT_APP_IMAGE_REPO}:${want}"
  if [[ ! "$want" =~ ^v?[0-9]+\.[0-9] ]]; then
    pin="$(saved_app_pin "$want")"
    if [[ -z "$moved" && -n "$pin" ]]; then ref="$pin"; fi
    # Without a pin, pulling a tag that was not asked to move could bring a newer release than the one installed.
    if { [[ -n "$moved" ]] || { [[ "$ref" == "$pin" ]] && ! docker image inspect "$ref" >/dev/null 2>&1; }; } && may_pull; then
      docker pull "$ref" || true
    fi
  else
    ref="$(app_ref "${want#v}")"
  fi
  # Data that 2.x has opened has no way back to 1.x, so that is what is said of it.
  if [[ "$(release_major "$want" "$ref")" == [01] ]]; then refuse_return_to_1x "$want" "$ref"; fi
  refuse_1x "$want" "$ref" true
}

# Also asked before .env is loaded, whose PIPESHUB_NO_PULL counts for the launch.
may_pull() {
  [[ -z "$OFFLINE_BUNDLE" ]] && ! $FLAG_NO_PULL && ! $FLAG_PRINT_ENV_ONLY && [[ ! "${PIPESHUB_NO_PULL:-}" =~ ^(1|true|yes)$ ]] \
    && [[ ! "$(_unquote "$(_saved_env_val PIPESHUB_NO_PULL)")" =~ ^(1|true|yes)$ ]]
}

# Whether the Compose file here is a 1.x release's: it runs PipesHub and has neither the line x-pipeshub-files, which every
# later release keeps, nor one of three names that 2.0 and 2.1, which lack that line, have and no 1.x does.
compose_is_1x() { # args: [the file's text; the Compose file here without]
  local text="${1:-}"
  [[ -n "$text" ]] || text="$(cat "$COMPOSE_FILE" 2>/dev/null)" || return 1
  grep -qE '^[[:space:]]+pipeshub-ai:' <<<"$text" && ! grep -qE '^x-pipeshub-files:|APP_BIND_ADDRESS|DOC_STORE|pipeshub-qdrant-version' <<<"$text"
}

# The command that gives this folder the files of one 2.x release: the one asked for, else the one .env names, else the
# newest. args: nothing
one_release_command() {
  local want="${CLI_VERSION:-${PIPESHUB_VERSION:-}}" saved suffix="" root file tag text undo
  saved="$(_unquote "$(_saved_env_val IMAGE_TAG)")"
  [[ "$saved" != slim && "$saved" != *-slim ]] || suffix="-slim"
  want="${want#v}"
  [[ "$want" =~ ^([2-9]|[1-9][0-9]+)\. || "$want" == slim || "$want" == latest ]] || want="${saved#v}"
  [[ "$want" =~ ^([2-9]|[1-9][0-9]+)\. || "$want" == slim || "$want" == latest ]] || want=""
  resolve_banner_dirs
  if $BANNER_IN_CLONE; then
    # The clone's own installer fetches no files: git has them. A stash keeps the owner's edits, however often this is run.
    file="${COMPOSE_FILE##*/}"; root="$(printf '%q' "$BANNER_CLI_DIR")"
    text="$(git -C "$BANNER_CLI_DIR" show "HEAD:deployment/docker-compose/${file}" 2>/dev/null)" || text=""
    if [[ -n "$text" ]] && ! compose_is_1x "$text"; then
      printf 'git -C %s stash push -- deployment/docker-compose/%s' "$root" "$file"
    else
      tag="$(own_release)"; [[ "$tag" != latest ]] || tag="${want%-slim}"
      [[ "$tag" =~ ^[0-9]+\.[0-9]+\.[0-9]+ ]] || tag="X.Y.Z"
      # The whole release: its Compose file mounts files that 1.x does not have.
      # Fetched first, and undone when the checkout fails: the stash brings back 1.x's own install.sh, which would start 1.x's
      # Qdrant on data that a newer one may have opened. Undone only where there is something to stash now, so that it can
      # not take an older stash of the owner's.
      text="$(checkout_command "v${tag}")"; undo=""
      git -C "$BANNER_CLI_DIR" diff --quiet HEAD -- deployment/docker-compose 2>/dev/null || undo=" || { git -C ${root} stash pop; false; }"
      [[ "$text" != *" && "* ]] || printf '%s && ' "${text%% && *}"
      printf 'git -C %s stash push -- deployment/docker-compose && { %s%s; }' "$root" "${text##* && }" "$undo"
    fi
    return 0
  fi
  upgrade_command "$suffix" "$want"
}

# This installer has no reason to go on beside such a file, whatever .env and the data say: it would run the 2.x app on
# 1.x's services and mark the install as 2.x.
refuse_mixed_files() {
  local offline="" cmd then=""
  compose_is_1x || return 0
  resolve_banner_dirs
  cmd="$(one_release_command)"
  if $BANNER_IN_CLONE; then
    then="
Then run ./install.sh again. Your own edits are in git stash."
    [[ "$cmd" != *vX.Y.Z* ]] || then="
Put the 2.x release you want in place of X.Y.Z.${then}"
  fi
  # In a checkout only a tag that is not there yet needs the network.
  may_pull || { $BANNER_IN_CLONE && [[ "$cmd" != *" fetch "* ]]; } || offline="
Without internet access, copy the deployment/docker-compose files of the release you want here instead, from a machine that has them. They replace yours, so keep a copy of your own."
  die "${SCRIPT_DIR} holds files of two releases: this installer is of 2.x, and ${COMPOSE_FILE##*/} is a 1.x release's, which lacks services and settings 2.x needs. Nothing was changed. Get one release's files, after a backup of your data:
  ${cmd}${then}${offline}
If you wrote that file yourself for 2.x, add this line to it: x-pipeshub-files: 2"
}

update_release_files() {
  [[ -f "$RELEASE_MARKER" && -f "$ENV_FILE" && -z "${PIPESHUB_KEEP_FILES:-}" ]] || return 0
  # Whoever is replacing the files now has chosen them.
  ! swap_is_live "$SCRIPT_DIR" || return 0
  local want="${CLI_VERSION:-${PIPESHUB_VERSION:-}}" ref old keep file tag app_pin sandbox_pin migrate_pin rc=0 mark
  if [[ -z "$want" ]]; then
    $FLAG_UPGRADE || return 0
    # A pinned release stays on its image, so on its files too.
    want="$(_unquote "$(_saved_env_val IMAGE_TAG)")"
    [[ "$want" == slim || "$want" == latest ]] || return 0
  fi
  ref="${want%-slim}"
  if [[ "$ref" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    ref="v${ref}"
  else
    case "$want" in
      slim|latest)
        ref="$(curl -fsSL --max-time 30 https://api.github.com/repos/pipeshub-ai/pipeshub-ai/releases/latest 2>/dev/null \
          | awk -F'"' '/"tag_name"/ && !n++ { print $4 }')" || ref=""
        [[ "$ref" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] \
          || die "Could not read the latest release from GitHub, so the deployment files cannot move with the image. Nothing was changed. Name the release: ./install.sh --upgrade --version X.Y.Z" ;;
      *) warn "'${want}' is not a release, so the deployment files here stay as they are."; return 0 ;;
    esac
  fi
  old="$(sed -n 1p "$RELEASE_MARKER")"
  # A folder whose Compose file is not of the release it names is fetched again.
  [[ "$ref" != "$old" ]] || compose_is_1x || return 0
  if [[ -n "$OFFLINE_BUNDLE" ]] || $FLAG_NO_PULL || [[ "${PIPESHUB_NO_PULL:-}" =~ ^(1|true|yes)$ ]]; then
    warn "Nothing is downloaded on this run, so the deployment files stay at ${old}. Copy ${ref}'s deployment/docker-compose files here to move them with the image."
    return 0
  fi
  # A 2.x build numbered 0.x or 1.x by the operator's own registry names no PipesHub release to take files from.
  if [[ "$want" =~ ^v?[01]\.[0-9] && "$(release_major "$want" "$(app_ref "${want#v}")")" == 2 ]]; then
    warn "'${want}' is a build of 2.x under a number of your own, so the deployment files here stay as they are."
    return 0
  fi
  # Also when a rolling tag led here: the latest release can be a 1.x while this install runs a candidate of 2.0.
  refuse_return_to_1x "$ref"
  header "Deployment files: ${old} -> ${ref}"
  _RELEASE_STAGE="$(mktemp -d "${SCRIPT_DIR}/.download.XXXXXX")" || die "Cannot write to ${SCRIPT_DIR}."
  if ! stage_release "$ref"; then
    rm -rf "${_RELEASE_STAGE:?}"
    die "The deployment files of ${ref} could not be fetched and checked. Nothing was changed."
  fi
  if [[ "${IMAGE_SOURCE:-$(_unquote "$(_saved_env_val IMAGE_SOURCE)")}" != local ]]; then
    PROJECT_NAME="$(resolve_project_name)"
    local -a pull_args=(-f "$_RELEASE_STAGE/docker-compose.yml" --project-directory "$SCRIPT_DIR")
    local i
    for (( i = 3; i < ${#BASE_COMPOSE_FILES[@]}; i += 2 )); do
      file="${BASE_COMPOSE_FILES[i]}"
      # The new release's copy of an override it ships replaces the one here.
      [[ "$file" == */* || ! -f "$_RELEASE_STAGE/$file" ]] || file="$_RELEASE_STAGE/$file"
      pull_args+=(-f "$file")
    done
    # A subshell, so that a refusal leaves the stage to be removed here.
    (pull_before_change "$want" "${pull_args[@]}") \
      || { rm -rf "${_RELEASE_STAGE:?}"; die "Nothing was changed."; }
  fi
  keep="${RELEASES_DIR}/$(kept_name "$old")"
  keep_release "$keep" "$SCRIPT_DIR" "${_RELEASE_FILES[@]}" \
    || { rm -rf "${_RELEASE_STAGE:?}"; die "Cannot keep a copy of the files of ${old}. Nothing was changed."; }
  keep_edited_files "$SCRIPT_DIR" "${RELEASES_DIR}/edited-$(date -u +%Y%m%dT%H%M%SZ)" "${_RELEASE_FILES[@]}" \
    || { rm -rf "${_RELEASE_STAGE:?}"; die "Cannot keep a copy of your edited files. Nothing was changed."; }
  # install.sh moves last: a swap cut off earlier leaves this installer, which knows how to undo it.
  local -a ordered=()
  for file in "${_RELEASE_FILES[@]}"; do [[ "$file" == install.sh ]] || ordered+=("$file"); done
  _RELEASE_FILES=("${ordered[@]}" install.sh)
  mark="${SCRIPT_DIR}/.pipeshub-started.$$"
  rm -f "$mark"
  begin_swap "$SCRIPT_DIR" "$old" "${keep##*/}" "${mark##*/}" "" "${_RELEASE_FILES[@]}" \
    || { rm -rf "${_RELEASE_STAGE:?}"; die "Cannot write to ${SCRIPT_DIR}. Nothing was changed."; }
  for file in "${_RELEASE_FILES[@]}"; do
    if ! replace_file "$_RELEASE_STAGE/$file" "${SCRIPT_DIR}/$file"; then
      if restore_release "$keep" "$old"; then rm -f "${SCRIPT_DIR}/.pipeshub-swap"
      else warn "Could not put every file back; they are in ${keep}."; fi
      rm -rf "${_RELEASE_STAGE:?}"
      die "Could not replace ${SCRIPT_DIR}/$file. The files of ${old} are back."
    fi
  done
  printf '%s\n' "$ref" >"$RELEASE_MARKER"
  record_files "$SCRIPT_DIR" "${_RELEASE_FILES[@]}" || warn "Could not record the files' checksums."
  rm -rf "${_RELEASE_STAGE:?}"
  give_to_dir_owner "$RELEASES_DIR" "$RELEASE_MARKER" "${SCRIPT_DIR}/$FILES_MANIFEST"
  for file in "${_RELEASE_FILES[@]}"; do give_to_dir_owner "${SCRIPT_DIR}/$file"; done
  success "Files of ${ref} are in place; the ones of ${old} are kept in ${keep}."

  tag="$(_saved_env_val IMAGE_TAG)"
  app_pin="$(saved_line "$ENV_FILE" PIPESHUB_APP_PINNED)"; sandbox_pin="$(saved_line "$ENV_FILE" PIPESHUB_SANDBOX_PINNED)"
  migrate_pin="$(saved_line "$ENV_FILE" PIPESHUB_MIGRATE_PINNED)"
  (cd "$INVOKED_DIR" && PIPESHUB_KEEP_FILES=1 PIPESHUB_STARTED_MARK="$mark" \
    bash "${SCRIPT_DIR}/install.sh" ${ORIG_ARGS[@]+"${ORIG_ARGS[@]}"}) || rc=$?
  # A run that stopped before it started anything leaves the old image running, so the old files go back with it.
  if (( rc != 0 )) && [[ ! -e "$mark" && "$(_saved_env_val IMAGE_TAG)" == "$tag" ]]; then
    if restore_release "$keep" "$old"; then
      put_pins_back "$ENV_FILE" "$app_pin" "$sandbox_pin" "$migrate_pin" || warn "Could not put the image digests back in ${ENV_FILE}."
      warn "Nothing was started, so the files of ${old} are back."
    else warn "Could not put every file back; they are in ${keep}."; fi
  fi
  # The child's word is checked: the files of $ref and the version asked for, or this was not an upgrade.
  if (( rc == 0 )); then
    local asked="${CLI_VERSION:-${PIPESHUB_VERSION:-}}"
    if [[ "$(sed -n 1p "$RELEASE_MARKER" 2>/dev/null)" != "$ref" \
          || ( -n "$asked" && "$(_unquote "$(_saved_env_val IMAGE_TAG)")" != "$asked" ) ]]; then
      error "The upgrade to ${asked:-$ref} did not take: this install still has other files or another version. Run it again, and if it repeats, ./install.sh --status."
      rc=1
    fi
  fi
  rm -f "$mark" "${SCRIPT_DIR}/.pipeshub-swap"
  exit "$rc"
}

# ==============================================================================
# DAY-2 COMMANDS (--status, --logs, --support-bundle)
# They read an existing install and change nothing; a Docker that does not answer is reported, not fatal.
# ==============================================================================
# Every profile of the Compose files: --stop, --uninstall and the commands below enable them all, or a service of a profile left out (the
# bundled model server, the sandbox broker, web search) keeps running and holding its memory, since Compose skips a
# disabled profile's services in `down` and in orphan removal. installer_test.sh checks it against the files.
ALL_COMPOSE_PROFILES="graph-arango,graph-neo4j,kv-etcd,broker-kafka,sandbox,sandbox-broker,postgres,postgres-migrate,postgres-metrics,pg-restore-copy,search-searxng,fetch-crawl4ai,local-ai,otel,bundled-mongodb,bundled-neo4j,bundled-qdrant,bundled-redis"

day2_compose() {
  COMPOSE_PROFILES="$ALL_COMPOSE_PROFILES" docker compose "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE" "$@"
}

show_status() {
  local health
  printf 'Install folder:  %s\n' "$SCRIPT_DIR"
  printf 'Image tag:       %s\n' "$(env_unquoted IMAGE_TAG latest)"
  [[ ! -f "$RELEASE_MARKER" ]] || printf 'Files release:   %s\n' "$(sed -n 1p "$RELEASE_MARKER")"
  printf '\n'
  day2_compose ps -a || { error "Docker did not answer (output above)."; return 4; }
  printf '\n'
  health="$(day2_compose exec -T pipeshub-ai curl -sf --max-time 10 http://localhost:3000/api/v1/health/services 2>/dev/null)" || health=""
  if [[ -n "$health" ]]; then printf 'Services: %s\n' "$health"; fi
  # The install's last lines print it too, but they scroll away before the first account is created.
  setup_token show
  if app_is_healthy >/dev/null; then success "PipesHub is healthy."; return 0; fi
  error "PipesHub is not healthy. Look at: ./install.sh --logs pipeshub-ai"
  return 1
}

json_string() { # args: value -> a quoted JSON string
  printf '"%s"' "$(printf '%s' "$1" | tr -d '\000-\037' | sed 's/\\/\\\\/g; s/"/\\"/g')"
}

# One JSON object for scripts. It names the version, the containers and each service's health, and no setting's value.
# Returns 0 healthy, 1 not healthy, 4 when Docker does not answer ("healthy" is then null).
status_json() {
  local rows line svc state containers="" health services="" healthy=false docker_ok=true rc=1
  rows="$(docker ps -a --filter "label=com.docker.compose.project=${PROJECT_NAME}" \
    --format '{{.Label "com.docker.compose.service"}} {{.State}}' 2>/dev/null)" || docker_ok=false
  while read -r svc state; do
    [[ -n "$svc" ]] || continue
    containers="${containers:+$containers,}{\"service\":$(json_string "$svc"),\"state\":$(json_string "$state")}"
  done <<< "$rows"
  health="$(day2_compose exec -T pipeshub-ai curl -sf --max-time 10 http://localhost:3000/api/v1/health/services 2>/dev/null)" || health=""
  for line in $(printf '%s' "$health" | grep -oE '"[A-Za-z_]+": *"(healthy|unhealthy)"' | tr -d ' '); do
    services="${services:+$services,}$line"
  done
  if ! $docker_ok; then healthy=null; rc=4
  elif app_is_healthy >/dev/null; then healthy=true; rc=0; fi
  printf '{"installed":true,"healthy":%s,"dockerAnswers":%s,"project":%s,"directory":%s,"imageTag":%s,"filesRelease":%s,"containers":[%s],"services":{%s}}\n' \
    "$healthy" "$docker_ok" "$(json_string "$PROJECT_NAME")" "$(json_string "$SCRIPT_DIR")" \
    "$(json_string "$(env_unquoted IMAGE_TAG latest)")" "$(json_string "$(sed -n 1p "$RELEASE_MARKER" 2>/dev/null)")" \
    "$containers" "$services"
  return "$rc"
}

# The settings whose value only names a choice. Every other setting of .env is shown as set or empty, and a value of
# these that holds anything but a plain name (an @, a space, a quote) is too. Nothing else of .env, no rendered Compose
# configuration and no log text goes into a support bundle: they can hold any secret in any form.
SHOWN_SETTINGS="IMAGE_TAG IMAGE_SOURCE DEPLOY_TYPE DATA_STORE KV_STORE_TYPE MESSAGE_BROKER COMPOSE_PROFILES \
COMPOSE_PROJECT_NAME APP_PORT APP_BIND_ADDRESS SANDBOX_MODE VECTOR_DB_TYPE DOC_STORE NODE_ENV LOG_LEVEL \
PIPESHUB_HARDENED PIPESHUB_IMAGE PIPESHUB_COMPOSE_OVERRIDES"

safe_settings() {
  env_assignments "$ENV_FILE" | LC_ALL=C awk -v shown=" $(echo $SHOWN_SETTINGS) " '
    { i = index($0, "="); k = substr($0, 1, i - 1); v = substr($0, i + 1); sub(/\r$/, "", v) }
    v ~ /^".*"$/ || v ~ /^\047.*\047$/ { v = substr(v, 2, length(v) - 2) }
    v == "" { print k "=<empty>"; next }
    index(shown, " " k " ") && length(v) <= 200 && v !~ /[^A-Za-z0-9._,:\/-]/ { print k "=" v; next }
    { print k "=<set>" }'
}

support_bundle() {
  local work dir name out ids
  work="$(mktemp -d)" || die "Cannot create a temporary folder."
  # Global: the trap runs after this function's locals are gone.
  _BUNDLE_WORK="$work"
  _AT_EXIT='rm -rf "${_BUNDLE_WORK:?}"'
  name="pipeshub-support-$(date -u +%Y%m%dT%H%M%SZ)"
  dir="$work/$name"
  mkdir -p "$dir"
  # Error output is dropped throughout: a tool's message can quote the value it could not read.
  { date -u; uname -srm; docker --version; docker compose version
    docker info --format "server={{.ServerVersion}} cpus={{.NCPU}} memory={{.MemTotal}} driver={{.Driver}}"
    df -h "$SCRIPT_DIR"
    echo "installer=${INSTALLER_VERSION} files=$(sed -n 1p "$RELEASE_MARKER" 2>/dev/null)"
  } >"$dir/summary.txt" 2>/dev/null || true
  safe_settings >"$dir/settings.txt" || die "Could not read ${ENV_FILE}; no bundle was written."
  { day2_compose config --services 2>/dev/null || echo "(not available)"; } | { grep -E '^[A-Za-z0-9_.() -]+$' || true; } >"$dir/services.txt"
  { day2_compose config --images 2>/dev/null || echo "(not available)"; } | { grep -E '^[A-Za-z0-9_.:/@() -]+$' || true; } >"$dir/images.txt"
  docker ps -a --filter "label=com.docker.compose.project=${PROJECT_NAME}" \
    --format '{{.Label "com.docker.compose.service"}} {{.State}} ({{.Status}}) {{.Image}}' >"$dir/containers.txt" 2>/dev/null \
    || echo "(Docker did not answer)" >"$dir/containers.txt"
  ids="$(docker ps -aq --filter "label=com.docker.compose.project=${PROJECT_NAME}" 2>/dev/null)" || ids=""
  if [[ -n "$ids" ]]; then
    # shellcheck disable=SC2086
    docker inspect --format '{{.Name}} restarts={{.RestartCount}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}}' $ids \
      >"$dir/restarts.txt" 2>/dev/null || true
  fi
  status_json >"$dir/status.json" 2>/dev/null || true
  out="${INVOKED_DIR}/${name}.tar.gz"
  (umask 077 && tar -C "$work" -czf "$out" "$name") || die "Could not write ${out}."
  [[ -z "${SUDO_UID:-}" ]] || chown "${SUDO_UID}:${SUDO_GID:-$SUDO_UID}" "$out" || true
  success "Wrote ${out}"
  info "Nothing was sent anywhere. It holds:"
  tar -tzf "$out" | sed 's/^/      /'
  info "Logs and the rendered configuration are left out: they can hold anything. Read logs with ./install.sh --logs and attach what you have checked."
}

if $FLAG_STATUS || $FLAG_LOGS || $FLAG_SUPPORT_BUNDLE; then
  # 3: not installed, so that a script can tell it from an install that is down.
  if $FLAG_STATUS && [[ ! -f "$ENV_FILE" ]]; then
    if $FLAG_JSON; then echo '{"installed":false}'; else warn "PipesHub is not installed in ${SCRIPT_DIR} (no .env)."; fi
    exit 3
  fi
  [[ -f "$ENV_FILE" ]] || die "PipesHub is not installed in ${SCRIPT_DIR} (no .env)."
  command -v docker >/dev/null 2>&1 || die_unread "Docker is not installed." "$@"
  [[ ! -f "$CA_COMPOSE_FILE" ]] || COMPOSE_FILES+=(-f "$CA_COMPOSE_FILE")
  PROJECT_NAME="$(resolve_project_name)"
  require_valid_project_name "$PROJECT_NAME"
  if $FLAG_STATUS && $FLAG_JSON; then
    status_json || exit $?
  elif $FLAG_STATUS; then
    show_status || exit $?
  elif $FLAG_LOGS; then
    day2_compose logs --tail 200 ${LOGS_SERVICE:+"$LOGS_SERVICE"}
  else
    support_bundle
  fi
  exit 0
fi

# The one-click helper and scripts/pipeshub-backup.sh change the same files and containers, so one runs at a time. A
# lock held by this process or one above it (the helper, rollback.sh, the installer that fetched this one) is this run's.
own_upgrade_lock() {
  local owner at=$$
  owner="$(sed -n 1p "${SCRIPT_DIR}/.pipeshub-upgrade.lock/owner" 2>/dev/null)" || return 1
  while [[ "$at" =~ ^[0-9]+$ ]] && (( at > 1 )); do
    [[ "$at" != "$owner" ]] || return 0
    at="$(ps -o ppid= -p "$at" 2>/dev/null | tr -d ' ')" || return 1
  done
  return 1
}
take_upgrade_lock() {
  local updater="${SCRIPT_DIR}/scripts/pipeshub-updater.sh" rc=2
  # Given back on any exit, when this process is the one that holds it.
  _AT_EXIT='release_upgrade_lock "$SCRIPT_DIR"'
  if own_upgrade_lock; then return 0; fi
  if [[ -f "$updater" ]]; then rc=0; bash "$updater" --hold "$$" || rc=$?; fi
  (( rc != 0 )) || return 0
  # 1 is "held". A helper that is missing or cannot run must not stop the run that replaces it, unless a lock is there.
  if (( rc != 1 )) && [[ ! -d "${SCRIPT_DIR}/.pipeshub-upgrade.lock" ]]; then return 0; fi
  die_locked "$SCRIPT_DIR" "${1:-}"
}
# --uninstall takes the lock itself, after its question.
if ! $FLAG_UNINSTALL && ! $FLAG_DOCTOR; then
  take_upgrade_lock
  # This run's files were merged with the list .env had before the lock. Another run that saved its own list since (a new
  # install's store overrides, say) would be overwritten by this one, and the stores it set up would be left out.
  if [[ "$(_unquote "$(_saved_env_val PIPESHUB_COMPOSE_OVERRIDES)")" != "$_saved_overrides" ]]; then
    die "Another run of the installer changed PIPESHUB_COMPOSE_OVERRIDES in ${ENV_FILE} while this one started. Nothing was changed: run this one again."
  fi
fi
# Looked at with the lock held: a restore that began meanwhile cannot be missed.
if [[ -e "${SCRIPT_DIR}/.restore-incomplete" ]] && ! $FLAG_STOP && ! $FLAG_UNINSTALL && ! $FLAG_PRINT_ENV_ONLY \
    && ! $FLAG_DOCTOR; then
  die "A restore did not finish, so nothing is started or upgraded. Run scripts/pipeshub-backup.sh restore <backup> --overwrite first."
fi
if [[ -z "${PIPESHUB_KEEP_FILES:-}" ]] && ! $FLAG_STOP && ! $FLAG_UNINSTALL && ! $FLAG_DOCTOR && finish_cut_swap "$SCRIPT_DIR"; then
  warn "An upgrade was cut off; the files that were there before it are back."
  cd "$INVOKED_DIR" && exec bash "${SCRIPT_DIR}/install.sh" ${ORIG_ARGS[@]+"${ORIG_ARGS[@]}"}
fi

# A .env line that would change a value is refused here, before anything is replaced, rewritten or started; so is one
# PIPESHUB_ENV_EXTRA would add. Stopping and removing go on.
if [[ -f "$ENV_FILE" ]] && ! $FLAG_STOP && ! $FLAG_UNINSTALL && ! $FLAG_DOCTOR; then
  (load_env_file "$ENV_FILE"
   [[ -z "${PIPESHUB_ENV_EXTRA:-}" || ! -f "${PIPESHUB_ENV_EXTRA}" ]] || load_env_file "$PIPESHUB_ENV_EXTRA" append)
fi

# Stopping, removing and --doctor change neither the version nor the files. The tag of an image built here can be any name.
if ! $FLAG_STOP && ! $FLAG_UNINSTALL && ! $FLAG_DOCTOR; then
  $FLAG_BUILD || [[ "${PIPESHUB_IMAGE_SOURCE:-$(_unquote "$(_saved_env_val IMAGE_SOURCE)")}" == local ]] \
    || { if [[ -f "$ENV_FILE" ]]; then refuse_1x_install
         else
           refuse_return_to_1x "${CLI_VERSION:-${PIPESHUB_VERSION:-}}"
           refuse_1x "${CLI_VERSION:-${PIPESHUB_VERSION:-}}" "" false
         fi; }
  update_release_files
  $FLAG_PRINT_ENV_ONLY || refuse_mixed_files
fi

# ==============================================================================
# 1. BANNER
# Do not clear the screen: curl | bash has just printed which git ref was
# downloaded, and that line must stay visible above the ASCII banner.
# ==============================================================================
cat <<'BANNER'

  ██████╗ ██╗██████╗ ███████╗███████╗██╗  ██╗██╗   ██╗██████╗
  ██╔══██╗██║██╔══██╗██╔════╝██╔════╝██║  ██║██║   ██║██╔══██╗
  ██████╔╝██║██████╔╝█████╗  ███████╗███████║██║   ██║██████╔╝
  ██╔═══╝ ██║██╔═══╝ ██╔══╝  ╚════██║██╔══██║██║   ██║██╔══██╗
  ██║     ██║██║     ███████╗███████║██║  ██║╚██████╔╝██████╔╝
  ╚═╝     ╚═╝╚═╝     ╚══════╝╚══════╝╚═╝  ╚═╝ ╚═════╝ ╚═════╝
                        AI Platform Installer
BANNER
printf "  ${DIM}v%s${RESET}\n" "$INSTALLER_VERSION"
if [[ -n "${PIPESHUB_INSTALL_REF:-}" ]]; then
  printf "  ${DIM}Git ref: %s${RESET}\n" "$PIPESHUB_INSTALL_REF"
fi
printf "\n"

# ==============================================================================
# 2. PRE-FLIGHT CHECKS
# ==============================================================================
header "Pre-flight checks"

# Detect environment
OS_TYPE="$(uname -s)"
ARCH="$(uname -m)"
IS_WSL=false
IS_LINUX=false
IS_MACOS=false
IS_WINDOWS=false

case "$OS_TYPE" in
  Linux*)
    IS_LINUX=true
    if grep -qi microsoft /proc/version 2>/dev/null; then
      IS_WSL=true
      info "Detected Windows Subsystem for Linux (WSL)"
    else
      info "Detected Linux ($ARCH)"
    fi
    ;;
  Darwin*)
    IS_MACOS=true
    info "Detected macOS ($ARCH)"
    ;;
  MINGW*|MSYS*|CYGWIN*)
    IS_WINDOWS=true
    info "Detected Windows / Git Bash"
    warn "Git Bash has limited feature parity; WSL is recommended for Windows."
    ;;
  *)
    warn "Unrecognised OS: $OS_TYPE. Proceeding; some checks may not work."
    ;;
esac

# Docker binary — use --version (no daemon required)
if ! command -v docker >/dev/null 2>&1; then
  die "Docker is not installed. Install it from https://docs.docker.com/get-docker/ and re-run."
fi
DOCKER_VERSION="$(docker --version 2>/dev/null || echo "unknown")"
success "Docker found: $DOCKER_VERSION"

# Docker Compose v2 plugin — use version (no daemon required)
if ! docker compose version >/dev/null 2>&1; then
  die "Docker Compose v2 (plugin) is required. Update Docker Desktop or install the plugin: https://docs.docker.com/compose/install/"
fi
COMPOSE_VERSION="$(docker compose version --short 2>/dev/null || echo "unknown")"
COMPOSE_VERSION="${COMPOSE_VERSION#v}"
success "Docker Compose found: ${COMPOSE_VERSION:-unknown}"

# The oldest Compose that reads every shipped compose file (an older one refuses the interpolated pids limit in
# docker-compose.yml, so nothing would start). tests/compose_floor_test.sh renders them with exactly this release.
MIN_COMPOSE="2.29.1"
_compose_rc=0
semver_gte "$COMPOSE_VERSION" "$MIN_COMPOSE" || _compose_rc=$?
if [[ "$_compose_rc" -eq 2 ]]; then
  warn "Could not read the Docker Compose version (${COMPOSE_VERSION:-none}). ${MIN_COMPOSE} or later is required to read docker-compose.yml."
elif [[ "$_compose_rc" -ne 0 ]]; then
  _compose_old="Docker Compose ${COMPOSE_VERSION} cannot read docker-compose.yml: ${MIN_COMPOSE} or later is required. Update Docker Desktop, or upgrade the Compose plugin: https://docs.docker.com/compose/install/linux/"
  # --stop and --uninstall start nothing, and --uninstall must still take the one-click upgrade helper away before its
  # Compose teardown (which may then fail on its own). Every other run starts or upgrades the stack.
  if $FLAG_STOP || $FLAG_UNINSTALL; then warn "$_compose_old"; else die "$_compose_old"; fi
fi

# compose.yml must be present
if [[ ! -f "$COMPOSE_FILE" ]]; then
  die "docker-compose.yml not found at $COMPOSE_FILE. Run this script from the deployment/docker-compose/ directory."
fi
success "docker-compose.yml found"

# Docker daemon reachable
if ! docker info >/dev/null 2>&1; then
  if [[ -S /var/run/docker.sock ]]; then
    # Socket exists but inaccessible — user not in docker group (and sudo re-exec didn't help)
    die "Cannot access the Docker socket. Options:
  1. Add your user to the docker group (requires logout/login):
       sudo usermod -aG docker \$USER && newgrp docker
  2. Run this installer as root:
       sudo $0"
  else
    die "Docker daemon is not running.
  Linux:   sudo systemctl start docker
  macOS:   start Docker Desktop
  Windows: start Docker Desktop (or use WSL)"
  fi
fi
success "Docker daemon is running"

# Resolve which Compose project this directory manages (needed for --stop too).
PROJECT_NAME="$(resolve_project_name)"
require_valid_project_name "$PROJECT_NAME"
if [[ "$PROJECT_NAME" != "$DEFAULT_PROJECT" && -z "${PIPESHUB_PORT:-}" ]]; then
  DEFAULT_APP_PORT=3200
fi

# ==============================================================================
# 2a. CUSTOM CA CERTIFICATES (--ca-cert, --remove-ca-certs)
# The app container trusts the CAs through docker-compose.ca.yml, which every
# compose call below includes while it exists.
# ==============================================================================
# The commands that exit below (they take no CA flag) use the CA settings as they are. Every other run writes, rewrites or
# removes the CA override only once it can no longer be refused before it changes anything (apply_ca_settings, after .env is
# read), and its compose calls until then leave the override out: a stale one may name a service the run no longer has.
_ca_early_exit=false
{ $FLAG_DOCTOR || $FLAG_STOP || $FLAG_UNINSTALL || $FLAG_ADD_CLAUDE_CODE; } && _ca_early_exit=true
if $_ca_early_exit && [[ -f "$CA_COMPOSE_FILE" ]]; then
  # Rewritten each run: the parsing service may have been added or removed since.
  write_ca_compose_file "$CA_COMPOSE_FILE"
  warn_if_parsing_only_in_compose_file
  COMPOSE_FILES+=(-f "$CA_COMPOSE_FILE")
fi
COMPOSE_FILES_SHOWN="$(printf '%q ' "${COMPOSE_FILES[@]}")"
COMPOSE_FILES_SHOWN="${COMPOSE_FILES_SHOWN% }"

# ==============================================================================
# 2b. EARLY-EXIT COMMANDS (--doctor, --stop, --uninstall)
# These run without resource checks since they operate on an existing deployment.
# ==============================================================================
if $FLAG_DOCTOR; then
  header "Coding engines"
  if [[ ! -f "$ENV_FILE" ]]; then
    warn "PipesHub is not installed in ${SCRIPT_DIR} (no .env): install it with ./install.sh, then run ./install.sh --doctor."
    exit 2
  fi
  load_env_file "$ENV_FILE" lenient
  engines_compose_files
  export COMPOSE_PROFILES="${COMPOSE_PROFILES:-}"
  _doctor_rc=0
  engines_doctor 0 || _doctor_rc=$?
  exit "$_doctor_rc"
fi

# The one-click upgrade's host helper (scripts/pipeshub-updater.sh): it runs ./install.sh --upgrade when an admin
# asks from the update notice. Set up after a healthy start; taken away when UPDATE_CHECK or PIPESHUB_UPDATE_HELPER
# is off, and on --uninstall. Never fails the run: without it the notice shows the upgrade command instead.
update_helper() { # args: [--remove | --remove-if-off] (default: set it up, or remove it when it is turned off)
  local helper="${SCRIPT_DIR}/scripts/pipeshub-updater.sh" mode="${1:---install}" v
  [[ -f "$helper" ]] || return 0
  for v in "${PIPESHUB_UPDATE_HELPER:-}" "${UPDATE_CHECK:-$(_unquote "$(_saved_env_val UPDATE_CHECK)")}"; do
    case "$(printf '%s' "$v" | tr '[:upper:]' '[:lower:]')" in off|false|0|no|disabled) mode=--remove ;; esac
  done
  [[ "$mode" != --remove-if-off ]] || return 0
  if [[ "$mode" == --install ]]; then
    bash "$helper" --install || warn "One-click upgrades could not be set up; the update notice shows the upgrade command instead."
  else
    bash "$helper" --remove >/dev/null 2>&1 || true
  fi
}

if $FLAG_STOP; then
  header "Stopping PipesHub"
  if [[ -f "$ENV_FILE" ]]; then load_env_file "$ENV_FILE" lenient; fi
  PROJECT_NAME="$(resolve_project_name)"
  require_valid_project_name "$PROJECT_NAME"
  # Enable ALL profiles so `down` removes every profile-gated container
  # (ArangoDB, Neo4j, etcd, Kafka/Zookeeper) regardless of which profile this
  # .env currently selects. Otherwise a container started under a different
  # profile stays attached to the network and blocks its removal
  # ("Resource is still in use"). --remove-orphans clears containers left by a
  # previously-active profile too.
  export COMPOSE_PROFILES="$ALL_COMPOSE_PROFILES"
  docker compose "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" down --remove-orphans
  update_helper --remove-if-off
  success "PipesHub stopped (project ${PROJECT_NAME}). Data volumes are preserved."
  info "To start again: ./install.sh"
  exit 0
fi

if $FLAG_UNINSTALL; then
  header "Uninstalling PipesHub"
  warn "This will PERMANENTLY DELETE all PipesHub data volumes (database, vectors, files)."
  if ! $FLAG_YES; then
    printf "\n  ${BOLD}%s${RESET} [y/N]: " "Are you absolutely sure?"
    read -r _confirm
    [[ "${_confirm:-N}" =~ ^[Yy]$ ]] || { info "Aborted — nothing was changed."; exit 0; }
  fi
  if [[ -f "$ENV_FILE" ]]; then load_env_file "$ENV_FILE" lenient; fi
  PROJECT_NAME="$(resolve_project_name)"
  require_valid_project_name "$PROJECT_NAME"
  # A one-click upgrade still running would start the stack again once this has removed it. Holding the helper's lock
  # for this run also keeps one from starting meanwhile.
  take_upgrade_lock "A one-click upgrade is running (see .pipeshub-upgrade.log); uninstall once it has finished. Nothing was changed."
  update_helper --remove
  # Enable ALL profiles so down -v includes every profile-gated service's
  # volume (ArangoDB, Neo4j, etcd, Kafka/Zookeeper) regardless of which
  # profile was active for this deployment.  Without this, volumes from a
  # previously-used profile (e.g. arango_data after switching to neo4j) would
  # be silently left behind.
  export COMPOSE_PROFILES="$ALL_COMPOSE_PROFILES"
  # `down -v` with the postgres profile would delete the database with everything else: keep it unless asked.
  _keep_pg=false
  _pg_vol=""
  if ! $FLAG_DELETE_POSTGRES; then
    # A failed lookup must not read as "no PostgreSQL volume": down -v would then delete it.
    _pg_vol="$(docker volume ls -q --filter "name=^${PROJECT_NAME}_postgres_data$" 2>&1)" \
      || { error "Could not list Docker volumes (${_pg_vol}). Nothing was changed."; exit 1; }
  fi
  if [[ -n "$_pg_vol" ]]; then
    if $FLAG_YES; then
      _keep_pg=true
      info "Keeping the PostgreSQL data volume and what its data needs; pass --delete-postgres to remove everything."
    else
      info "If you keep the PostgreSQL data volume, the files, settings and search index its data needs are kept too."
      printf "\n  ${BOLD}%s${RESET} [y/N]: " "Also delete the PostgreSQL data volume?"
      read -r _confirm_pg
      [[ "${_confirm_pg:-N}" =~ ^[Yy]$ ]] || _keep_pg=true
    fi
  fi
  if $_keep_pg; then
    # The database points to the stored files, the settings and secrets, the vectors and the graph: kept without them,
    # a reinstall lists files that cannot be opened. A store that an override moved to PostgreSQL is not needed.
    _keep_vols=" postgres_data pg_backup_repo pipeshub_data pipeshub_root_local redis_data "
    pg_only_override || _keep_vols+="qdrant_storage etcd_data kafka_data zookeeper_data zookeeper_log "
    case "${PIPESHUB_COMPOSE_OVERRIDES:-}" in
      *docker-compose.postgres-only.yml*|*docker-compose.postgres-graph.yml*) ;;
      *docker-compose.postgres-docstore.yml*) _keep_vols+="neo4j_data arango_data " ;;
      *) _keep_vols+="neo4j_data arango_data mongodb_data mongodb_replset_key " ;;
    esac
    _kept=""; _removed=""
    # Stop and remove every container (all profiles), then every other volume of the project.
    docker compose "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" down --remove-orphans
    while IFS= read -r _vol; do
      [[ -n "$_vol" ]] || continue
      if [[ "$_keep_vols" == *" ${_vol#"${PROJECT_NAME}_"} "* ]]; then _kept="${_kept:+$_kept, }$_vol"; continue; fi
      if docker volume rm "$_vol" >/dev/null; then _removed="${_removed:+$_removed, }$_vol"; else warn "Could not remove volume $_vol"; fi
    done < <(docker volume ls -q --filter "label=com.docker.compose.project=${PROJECT_NAME}")
    success "PipesHub stopped and removed (project ${PROJECT_NAME}). Your data is kept in these volumes: ${_kept}."
    info "Removed volumes: ${_removed:-none}."
    info "Keep ${ENV_FILE} too: it holds their passwords and the encryption key. ./install.sh starts PipesHub again with this data."
    info "To delete it all: ./install.sh --uninstall --delete-postgres"
    exit 0
  fi
  docker compose "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" down -v --remove-orphans
  # There is no data left for an unfinished restore or upgrade to be about.
  rm -f "${SCRIPT_DIR}/.restore-incomplete" "${SCRIPT_DIR}/.pipeshub-swap"
  success "PipesHub stopped and all data volumes removed (project ${PROJECT_NAME})."
  exit 0
fi

# An exported metrics password is saved to .env when .env has none: refuse one the server would refuse, before anything is written.
# Kept apart because sourcing a .env with an empty PG_MONITOR_PASSWORD= line below would clear it.
PG_MONITOR_EXPORTED="${PG_MONITOR_PASSWORD:-}"
if [[ -n "$PG_MONITOR_EXPORTED" && -z "$(env_unquoted PG_MONITOR_PASSWORD)" ]] && ! pg_password_ok "$PG_MONITOR_EXPORTED"; then
  die "PG_MONITOR_PASSWORD may contain only letters, digits and . _ ~ - (it goes into connection URLs). Change or unset the exported value."
fi

# ==============================================================================
# 2c. EXISTING DEPLOYMENT
# Fresh install (nothing running as pipeshub-ai): unchanged, that project, port 3000.
# Default project already running from another directory: update it, start a
# separate named copy here, or abort. --yes never invents a second stack.
# ==============================================================================
_warn_takeover() {
  warn "The same Compose project name shares data volumes, so launching from here"
  warn "manages that stack rather than starting an independent one."
  warn "If this directory has a different .env, its secrets may not match the existing"
  warn "data volumes and can cause database auth failures."
  warn "Recommended: manage PipesHub from one directory, or run --uninstall there first."
}

_OTHER_DIRS="$(compose_other_working_dirs)"
if [[ -n "$_OTHER_DIRS" && -z "${PIPESHUB_PROJECT:-}" && "$PROJECT_NAME" == "$DEFAULT_PROJECT" ]]; then
  header "Existing deployment detected"
  warn "PipesHub (project '${DEFAULT_PROJECT}') is already running from another directory:"
  while IFS= read -r _d; do [[ -n "$_d" ]] && warn "    $_d"; done <<< "$_OTHER_DIRS"
  if $FLAG_YES; then
    _warn_takeover
    warn "Non-interactive (--yes): managing the existing '${PROJECT_NAME}' stack from here."
    warn "To install a separate copy instead: PIPESHUB_PROJECT=my-copy PIPESHUB_PORT=3200 $0 --yes"
  else
    printf "\n  ${BOLD}What do you want to do?${RESET}\n"
    printf "  [1] Update the existing stack (same data, same port)\n"
    printf "  [2] Install a separate instance here (new data, different port)\n"
    printf "  [3] Abort (default)\n"
    printf "  Choice [${CYAN}1-3${RESET}, press Enter to abort]: "
    read -r _reply
    case "${_reply:-3}" in
      1)
        _warn_takeover
        ;;
      2)
        warn "A second instance is a full extra copy (databases and RAM)."
        warn "On a machine that is already running PipesHub, prefer the slim deployment type."
        INSTALL_SEPARATE=true
        DEFAULT_APP_PORT=3200
        _suggest="$(suggest_separate_project_name)"
        while true; do
          prompt_input PROJECT_NAME "Compose project name?" "$_suggest"
          PROJECT_NAME="$(printf '%s' "$PROJECT_NAME" | tr '[:upper:]' '[:lower:]')"
          if ! valid_compose_project_name "$PROJECT_NAME"; then
            warn "Use lowercase letters, digits, hyphens, or underscores, starting with a letter or digit."
            continue
          fi
          if [[ "$PROJECT_NAME" == "$DEFAULT_PROJECT" ]]; then
            warn "That name is the stack that is already running. Pick a different name, or choose [1] to update it."
            continue
          fi
          break
        done
        success "Separate instance project: ${PROJECT_NAME} (default port ${DEFAULT_APP_PORT})"
        ;;
      *)
        die "Aborted to avoid clashing with the deployment in the directory above."
        ;;
    esac
  fi
elif [[ -n "$_OTHER_DIRS" ]]; then
  header "Existing deployment detected"
  warn "PipesHub (project '${PROJECT_NAME}') is already running from another directory:"
  while IFS= read -r _d; do [[ -n "$_d" ]] && warn "    $_d"; done <<< "$_OTHER_DIRS"
  _warn_takeover
  if ! $FLAG_YES; then
    printf "\n  ${BOLD}Continue and manage the existing deployment from here?${RESET} [y/N]: "
    read -r _reply
    [[ "${_reply:-N}" =~ ^[Yy]$ ]] || die "Aborted to avoid clashing with the deployment in the directory above."
  fi
fi

# --enable-engines / --disable-engines on an install that is already set up (no --upgrade, no wizard): only the
# engine steps run (section 4b), and the resource checks do not apply.
ENGINES_ONLY=false
if $FLAG_ADD_CLAUDE_CODE; then
  [[ -f "$ENV_FILE" ]] || die "--add-claude-code builds Claude Code for an existing install, and ${ENV_FILE} is not there; run ./install.sh first."
  $INSTALL_SEPARATE && die "--add-claude-code builds Claude Code for the install this directory manages; run it from the separate instance's own directory."
  ENGINES_ONLY=true
fi
if { $FLAG_ENABLE_ENGINES || $FLAG_DISABLE_ENGINES; } && [[ -f "$ENV_FILE" ]] \
    && ! $FLAG_UPGRADE && ! $FLAG_RECONFIGURE && ! $INSTALL_SEPARATE; then
  ENGINES_ONLY=true
fi

# ==============================================================================
# 3. RESOURCE CHECKS (skip for --upgrade / --rotate-signing-secrets / the engine
# steps alone; resources are already allocated)
# ==============================================================================
if ! $FLAG_UPGRADE && ! $FLAG_ROTATE_SIGNING_SECRETS && ! $ENGINES_ONLY; then

  # System RAM — 16 GB-class machine recommended (15000 MB floor; see below)
  TOTAL_RAM_MB=0
  if $IS_LINUX || $IS_WSL; then
    if [[ -r /proc/meminfo ]]; then
      while IFS=' :' read -r _key _val _unit; do
        if [[ "$_key" == "MemTotal" ]]; then
          TOTAL_RAM_MB=$(( _val / 1024 ))
          break
        fi
      done < /proc/meminfo
    fi
  elif $IS_MACOS; then
    _mem_bytes="$(sysctl -n hw.memsize 2>/dev/null || echo 0)"
    TOTAL_RAM_MB=$(( _mem_bytes / 1024 / 1024 ))
  fi

  # WSL caps its VM at whatever the user sets in .wslconfig (default ≈ 50–80% of
  # host RAM). 10 GB in the VM is sufficient; requiring 16 GB would block most
  # WSL users even on well-resourced Windows machines.
  #
  # Native Linux/macOS: a machine marketed as "16 GB" reports less than 16384 MB
  # of MemTotal because firmware, the kernel, and (on iGPU systems) shared video
  # memory are reserved before user space sees it — commonly ~15.3–15.7 GiB. Use
  # a 16 GB-class floor (15000 MB) so genuine 16 GB machines are not warned.
  # Eval is an 8 GB-class laptop demo (Neo4j stays; coding sandbox is omitted).
  if [[ "${PIPESHUB_DEPLOY_TYPE:-}" == "eval" ]]; then
    _RAM_MIN_MB=7500
    _RAM_MIN_LABEL="8 GB"
  elif $IS_WSL; then
    _RAM_MIN_MB=10240
    _RAM_MIN_LABEL="10 GB"
  else
    _RAM_MIN_MB=15000
    _RAM_MIN_LABEL="16 GB"
  fi

  if (( TOTAL_RAM_MB > 0 && TOTAL_RAM_MB < _RAM_MIN_MB )); then
    warn "Low RAM: ${TOTAL_RAM_MB} MB detected. PipesHub recommends a ${_RAM_MIN_LABEL}-class machine."
    warn "Slim and full want ~16 GB. Eval (PIPESHUB_DEPLOY_TYPE=eval) is the 8 GB-class laptop demo."
    if ! $FLAG_YES; then
      printf "\n  ${BOLD}Proceed with installation anyway?${RESET} [y/N]: "
      read -r _proceed
      [[ "${_proceed:-N}" =~ ^[Yy]$ ]] || die "Installation aborted due to insufficient RAM."
    fi
  elif (( TOTAL_RAM_MB >= _RAM_MIN_MB )); then
    success "System RAM: ${TOTAL_RAM_MB} MB"
  fi

  # Docker-allocated RAM check — only relevant on macOS where Docker Desktop runs
  # a Linux VM. On native Linux, docker info reports host RAM (already checked above).
  # Docker Desktop doesn't need 16 GB; 8 GB in the VM is sufficient for PipesHub.
  if $IS_MACOS; then
    _docker_mem_mb="$(docker_vm_mem_mb)"
    if (( _docker_mem_mb > 0 && _docker_mem_mb < 8192 )); then
      warn "Docker Desktop has only ${_docker_mem_mb} MB allocated to its VM. Recommend at least 8 GB in Docker Desktop → Settings → Resources → Memory."
    fi
  fi

  # Docker Desktop on Windows (Git Bash) — host RAM is not readable from Git Bash,
  # so probe the Docker Desktop VM allocation directly (same approach as macOS).
  if $IS_WINDOWS; then
    _docker_mem_mb="$(docker_vm_mem_mb)"
    if (( _docker_mem_mb > 0 && _docker_mem_mb < 8192 )); then
      warn "Docker Desktop has only ${_docker_mem_mb} MB allocated to its VM. Recommend at least 8 GB in Docker Desktop → Settings → Resources → Memory."
    elif (( _docker_mem_mb >= 8192 )); then
      success "Docker Desktop memory: ${_docker_mem_mb} MB"
    fi
  fi

  # CPU cores — minimum 4 required
  TOTAL_CORES=0
  if $IS_LINUX || $IS_WSL; then
    TOTAL_CORES="$(grep -c '^processor' /proc/cpuinfo 2>/dev/null || echo 0)"
  elif $IS_MACOS; then
    TOTAL_CORES="$(sysctl -n hw.logicalcpu 2>/dev/null || echo 0)"
  fi

  if (( TOTAL_CORES > 0 && TOTAL_CORES < 4 )); then
    die "Insufficient CPU cores: ${TOTAL_CORES} detected. PipesHub requires at least 4 CPU cores."
  elif (( TOTAL_CORES >= 4 )); then
    success "CPU cores: ${TOTAL_CORES}"
  fi

  # Free disk where Docker keeps its data — warn if < 20 GB. On macOS that folder is inside Docker's VM, whose disk
  # is a file on the Mac's own disk (every APFS volume of a disk shares its free space).
  DOCKER_DATA_ROOT="$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || echo "")"
  if [[ -n "$DOCKER_DATA_ROOT" ]]; then
    _disk_path="$DOCKER_DATA_ROOT"
    $IS_MACOS && _disk_path=/
    FREE_KB=""
    docker_is_local && FREE_KB="$(free_disk_kb "$_disk_path")"
    if [[ -z "$FREE_KB" ]]; then
      info "Free disk not checked: Docker keeps its data in ${DOCKER_DATA_ROOT}, which is not visible from here. Recommend at least 20 GB."
    elif (( FREE_KB / 1024 / 1024 < 20 )); then
      warn "Only $(( FREE_KB / 1024 / 1024 )) GB free on ${_disk_path}. Recommend at least 20 GB."
    else
      success "Free disk: $(( FREE_KB / 1024 / 1024 )) GB"
    fi
  fi

fi  # end resource checks

# ==============================================================================
# 4. EXISTING .env HANDLING
# ==============================================================================
header "Configuration"

ENV_EXISTS=false
[[ -f "$ENV_FILE" ]] && ENV_EXISTS=true

# --version / PIPESHUB_VERSION are normally applied inside the configuration
# wizard, which --upgrade skips. Without this, `--upgrade --version X` sources
# the old IMAGE_TAG back out of .env and restarts the very version the user was
# trying to move off, reporting success.
# A run asked for a version ends well only if that is the one saved. Args: none; reads --version / PIPESHUB_VERSION.
verify_requested_version() {
  local want="${CLI_VERSION:-${PIPESHUB_VERSION:-}}" saved pin
  [[ -n "$want" ]] || return 0
  saved="$(_unquote "$(_saved_env_val IMAGE_TAG)")"
  pin="$(_unquote "$(_saved_env_val PIPESHUB_APP_PINNED)")"; pin="${pin%@*}"
  [[ "$saved" == "$want" && ( "${pin##*/}" != *:* || "${pin##*:}" == "$want" ) ]] \
    || die "Version ${want} was asked for, but this install still names ${saved:-no version}${pin:+ (pinned: ${pin})}. It was not upgraded."
}

apply_requested_tag() {
  local requested="${CLI_VERSION:-${PIPESHUB_VERSION:-}}"
  [[ -n "$requested" ]] || return 0

  if [[ "$requested" == "${IMAGE_TAG:-}" ]]; then
    info "Already on image tag ${IMAGE_TAG}; re-pulling and restarting."
    return 0
  fi

  info "Image tag: ${IMAGE_TAG:-latest} -> ${requested}"
  IMAGE_TAG="$requested"

  # Saved with the image source (persist_requested_image_source), once the run can no longer be refused, so a later
  # plain --upgrade, or a direct `docker compose up`, agrees with what is actually running.
  _REQUESTED_SOURCE_VARS+=("IMAGE_TAG=$IMAGE_TAG")

  # Move the sandbox image to the new tag only when it is the default
  # pipeshubai image tracking IMAGE_TAG. A value pointing anywhere else — an
  # air-gapped mirror or a private registry — was set deliberately, and its
  # tag is the operator's to manage, so it is left untouched. An empty value
  # is also left alone: compose then derives the image from IMAGE_TAG.
  if [[ "${SANDBOX_DOCKER_IMAGE:-}" == pipeshubai/pipeshub-sandbox:* ]]; then
    SANDBOX_DOCKER_IMAGE="pipeshubai/pipeshub-sandbox:${IMAGE_TAG}"
    if grep -qE '^SANDBOX_DOCKER_IMAGE=' "$ENV_FILE"; then
      _REQUESTED_SOURCE_VARS+=("SANDBOX_DOCKER_IMAGE=$SANDBOX_DOCKER_IMAGE")
    fi
  fi
  export_requested_image_source
}

# --build and PIPESHUB_IMAGE_SOURCE are likewise read only inside the wizard. Without this, `--upgrade --build` sources
# the old IMAGE_SOURCE (or none, which means prebuilt) back out of .env, then pulls and starts the release image
# instead of building the checkout it was asked to build.
_REQUESTED_SOURCE_VARS=()
apply_requested_image_source() {
  local requested=""
  if $FLAG_BUILD || [[ "${PIPESHUB_IMAGE_SOURCE:-}" == local ]]; then
    requested=local
  elif [[ "${PIPESHUB_IMAGE_SOURCE:-}" == prebuilt ]]; then
    requested=prebuilt
  fi
  [[ -n "$requested" && "$requested" != "${IMAGE_SOURCE:-prebuilt}" ]] || return 0
  # The engine steps alone never start the app on another image, so the switch would only be saved for a later run.
  if $ENGINES_ONLY; then
    die "Switching the image source (--build or PIPESHUB_IMAGE_SOURCE) needs a run that starts the app. Add --upgrade to this command to switch it and change the engines in one run."
  fi
  if [[ "$requested" == local && ! -f "${SCRIPT_DIR}/../../Dockerfile" ]]; then
    die "Dockerfile not found at ${SCRIPT_DIR}/../../Dockerfile. Run install.sh from deployment/docker-compose/ inside the repository."
  fi
  # A local build is tagged "local", which no registry has: pulling it would fail and start the cached build again.
  # Only --upgrade applies --version to a reused .env, so elsewhere the saved tag is the one that would be pulled.
  local tag="${IMAGE_TAG:-}"
  if $FLAG_UPGRADE; then tag="${CLI_VERSION:-${PIPESHUB_VERSION:-$tag}}"; fi
  if [[ "$requested" == prebuilt && "$tag" == local ]]; then
    die "This install's image tag is \"local\", which only a build makes. Pass --upgrade --version with the release to pull, e.g. --upgrade --version latest."
  fi
  info "Image source: ${IMAGE_SOURCE:-prebuilt} -> ${requested}"
  _REQUESTED_SOURCE_VARS=("IMAGE_SOURCE=$requested")
  if [[ "$requested" == local ]]; then
    # A build has no digest to pin; Compose tags it with the service's image, where a digest is a tag Docker refuses.
    _REQUESTED_SOURCE_VARS+=(PIPESHUB_APP_PINNED= PIPESHUB_SANDBOX_PINNED= PIPESHUB_MIGRATE_PINNED=)
    # Compose also tags the build with IMAGE_TAG, so on a release tag it would overwrite the pulled release image, which
    # a later switch back to prebuilt falls back to when its pull fails. A first --build tags "local" for the same reason.
    if ! $FLAG_UPGRADE || [[ -z "${CLI_VERSION:-${PIPESHUB_VERSION:-}}" ]]; then
      _REQUESTED_SOURCE_VARS+=(IMAGE_TAG=local)
      if [[ "${SANDBOX_DOCKER_IMAGE:-}" == pipeshubai/pipeshub-sandbox:* ]]; then
        _REQUESTED_SOURCE_VARS+=(SANDBOX_DOCKER_IMAGE=pipeshubai/pipeshub-sandbox:local)
      fi
    fi
  fi
  export_requested_image_source
}

# PIPESHUB_IMAGE given to a run that reuses .env: re-reading .env would hand Compose the saved repository while the
# image checks use the new one (APP_IMAGE_REPO), so it is re-applied and saved with the image source, like a new tag.
# After apply_requested_image_source, which starts the list afresh.
apply_requested_image_repo() {
  local saved
  # Given none, the repository is the one `. .env` just read and expanded, as Compose reads it.
  [[ -n "$_ASKED_IMAGE" ]] || APP_IMAGE_REPO="${PIPESHUB_IMAGE:-$DEFAULT_APP_IMAGE_REPO}"
  # A saved line (an `export` one too) counts as `. .env`, just run, expanded it: what Compose runs. No line, or an
  # empty one, is the default repository (the installer writes the line only for another one), not a change from it.
  saved="$DEFAULT_APP_IMAGE_REPO"
  [[ -z "$(env_unquoted PIPESHUB_IMAGE "")" ]] || saved="${PIPESHUB_IMAGE:-$DEFAULT_APP_IMAGE_REPO}"
  [[ -n "$_ASKED_IMAGE" && "$_ASKED_IMAGE" != "$saved" ]] || return 0
  # The engine steps alone restart the app and exit before the save, so the new repository would run without being saved.
  if $ENGINES_ONLY; then
    die "Changing the app image (PIPESHUB_IMAGE) needs a run that starts the app. Add --upgrade to this command to change it and the engines in one run."
  fi
  info "Image repository: ${saved} -> ${_ASKED_IMAGE}"
  # The pin names a digest in the old repository, and Compose prefers it to PIPESHUB_IMAGE. A launch that pins the new
  # repository's digest drops this entry (pin_release_images), so the save keeps that digest.
  _REQUESTED_SOURCE_VARS+=("PIPESHUB_IMAGE=$_ASKED_IMAGE" PIPESHUB_APP_PINNED=)
  export_requested_image_source
}
# The same for the migration image's repository, which moves with the app's (a mirror has both) or alone.
apply_requested_migrate_repo() {
  local saved="$DEFAULT_MIGRATE_IMAGE_REPO"
  [[ -z "$(env_unquoted PIPESHUB_MIGRATE_IMAGE "")" ]] || saved="${PIPESHUB_MIGRATE_IMAGE:-$saved}"
  [[ -n "$_ASKED_MIGRATE_IMAGE" && "$_ASKED_MIGRATE_IMAGE" != "$saved" ]] || return 0
  if $ENGINES_ONLY; then
    die "Changing the migration image (PIPESHUB_MIGRATE_IMAGE) needs a run that starts the app. Add --upgrade to this command to change it and the engines in one run."
  fi
  info "Migration image repository: ${saved} -> ${_ASKED_MIGRATE_IMAGE}"
  _REQUESTED_SOURCE_VARS+=("PIPESHUB_MIGRATE_IMAGE=$_ASKED_MIGRATE_IMAGE" PIPESHUB_MIGRATE_PINNED=)
  export_requested_image_source
}

# Files given to a run that reuses .env are saved with the ones it has (merge_compose_overrides), or the next run without
# the variable would plan other stores, or drop HTTPS.
apply_requested_overrides() { # args: the value this run was started with
  [[ -n "$1" ]] || $REPLACE_OVERRIDES || return 0
  [[ "$1" != "$(env_unquoted PIPESHUB_COMPOSE_OVERRIDES)" ]] || return 0
  env_line_value PIPESHUB_COMPOSE_OVERRIDES "$1" >/dev/null || exit 1
  _REQUESTED_SOURCE_VARS+=("PIPESHUB_COMPOSE_OVERRIDES=$1")
  export_requested_image_source
}

# Re-applied after every re-read of .env, which still holds the old values until the save below.
export_requested_image_source() {
  local kv
  for kv in ${_REQUESTED_SOURCE_VARS[@]+"${_REQUESTED_SOURCE_VARS[@]}"}; do export "${kv%%=*}=${kv#*=}"; done
}

# Saved only once the run can no longer be refused or declined (the launch question, Qdrant's backup prompt,
# MongoDB's checks), so a stopped run leaves .env as it was, and a later plain --upgrade does what this run did.
# All of them in one write of .env: a run stopped between two writes would leave one version's tag beside another's
# image digest.
persist_requested_image_source() {
  local kv env="$ENV_FILE" staged steps at_exit _SAVE_FOR="$ENV_FILE"
  if [[ -z "${_REQUESTED_SOURCE_VARS[0]+set}" || ! -f "$env" ]]; then _REQUESTED_SOURCE_VARS=(); return 0; fi
  if steps="$(env_copy_left)"; then die "$steps"; fi
  env_assignments "$env" lines >/dev/null \
    || die "${env} has a quoted value that never closes, so the image settings cannot be saved in it. Close the quote, then run again."
  staged="$(mktemp)" || die "Cannot create a temporary file; ${env} was left unchanged."
  at_exit="${_AT_EXIT:-}"
  _AT_EXIT="rm -f $(printf '%q' "$staged")${at_exit:+; $at_exit}"
  cat "$env" >"$staged" \
    || die "Cannot copy ${env} to a temporary file (is the disk that holds $(dirname "$staged") full?); ${env} was left unchanged."
  for kv in "${_REQUESTED_SOURCE_VARS[@]}"; do
    kv="${kv%%=*}=$(env_line_value "${kv%%=*}" "${kv#*=}")" || exit 1
    ENV_FILE="$staged" persist_env_var "${kv%%=*}" "${kv#*=}"
  done
  write_env_file "$env" <"$staged" \
    || die "Saving the image settings in ${env} failed (is the disk full?); ${env} was left unchanged."
  rm -f "${staged:?}"
  _AT_EXIT="$at_exit"
  _REQUESTED_SOURCE_VARS=()
}

# --upgrade always reuses the existing .env. --rotate-signing-secrets does too
# unless --reconfigure was also passed (wizard still runs, then we rotate).
if $FLAG_ROTATE_SIGNING_SECRETS && ! $ENV_EXISTS; then
  die ".env not found. Signing-secret rotation requires an existing install."
fi
# What the install runs before this run touches .env: a start that changes no version keeps these images.
_PRE_TAG=""; _PRE_IMAGE=""; _PRE_APP_PIN=""; _PRE_SANDBOX_PIN=""; _PRE_MIGRATE_IMAGE=""; _PRE_MIGRATE_PIN=""; _PRE_KV=""; _PRE_PROFILES=""
if $ENV_EXISTS; then
  _PRE_KV="$(env_resolved KV_STORE_TYPE)"
  _PRE_PROFILES="$(env_resolved COMPOSE_PROFILES)"
  _PRE_TAG="$(env_unquoted IMAGE_TAG)"
  _PRE_IMAGE="$(env_unquoted PIPESHUB_IMAGE)"
  _PRE_APP_PIN="$(env_unquoted PIPESHUB_APP_PINNED)"
  _PRE_SANDBOX_PIN="$(env_unquoted PIPESHUB_SANDBOX_PINNED)"
  _PRE_MIGRATE_IMAGE="$(env_unquoted PIPESHUB_MIGRATE_IMAGE)"
  _PRE_MIGRATE_PIN="$(env_unquoted PIPESHUB_MIGRATE_PINNED)"
fi
# A pin names the tag it was taken for. An IMAGE_TAG edited since asks for another version, but the files beside it are
# the old version's, so it is said rather than followed or ignored.
if $ENV_EXISTS && ! $INSTALL_SEPARATE && ! $FLAG_UPGRADE && ! $FLAG_BUILD && [[ -z "$OFFLINE_BUNDLE" \
    && -z "${CLI_VERSION}${PIPESHUB_VERSION:-}" && -n "$_PRE_TAG" && "$_PRE_APP_PIN" =~ :([A-Za-z0-9._-]+)@ \
    && "${BASH_REMATCH[1]}" != "$_PRE_TAG" ]]; then
  die "IMAGE_TAG in .env is ${_PRE_TAG}, but PIPESHUB_APP_PINNED there is the image of ${BASH_REMATCH[1]}, so which to run is not clear. Nothing was changed. To run ${BASH_REMATCH[1]}: set IMAGE_TAG=${BASH_REMATCH[1]} in .env. To move to ${_PRE_TAG}: ./install.sh --upgrade --version ${_PRE_TAG}."
fi
_overrides_given="$PIPESHUB_COMPOSE_OVERRIDES"
if $FLAG_UPGRADE; then
  $ENV_EXISTS || die ".env not found. Run ./install.sh (without --upgrade) to set up first."
  info "Upgrade mode — reusing existing .env."
  load_env_file "$ENV_FILE"
  SKIP_WIZARD=true
  # Before the engine check, which reads the capabilities of the image this run will start.
  apply_requested_image_source
  apply_requested_image_repo
  apply_requested_migrate_repo
  apply_requested_overrides "$_overrides_given"
  if $FLAG_ENABLE_ENGINES; then engines_check_upgrade; fi
  apply_requested_tag
elif $ENV_EXISTS && ! $FLAG_RECONFIGURE && ! $INSTALL_SEPARATE; then
  # .env exists and --reconfigure was not requested: always reuse without prompting.
  # Use --reconfigure to overwrite. A newly chosen separate instance must not
  # inherit the original stack's project name or port from this file.
  info "Existing .env found — reusing. Pass --reconfigure to overwrite."
  load_env_file "$ENV_FILE"
  SKIP_WIZARD=true
  apply_requested_image_source
  apply_requested_image_repo
  apply_requested_migrate_repo
  apply_requested_overrides "$_overrides_given"
  # The engine steps alone restart the app as it is. A bundle's own version does not move an install: that takes --upgrade.
  if ! $ENGINES_ONLY && [[ -z "$OFFLINE_BUNDLE" ]]; then apply_requested_tag; fi
else
  SKIP_WIZARD=false
  if $INSTALL_SEPARATE && $ENV_EXISTS; then
    info "Separate instance — existing .env will be backed up and rewritten."
  fi
fi
# PIPESHUB_STORES asks for stores; a run that would keep others (an existing install's, or the ones its overrides set) stops
# before it changes anything instead of going on with stores it was not asked for.
refuse_unapplied_stores_request() {
  local asked="$_STORES_ASKED" kept why
  [[ -n "$asked" ]] || return 0
  case "$asked" in postgres|classic) ;; *) die "PIPESHUB_STORES must be postgres or classic, not '${asked}'." ;; esac
  if $ENV_EXISTS && ! $INSTALL_SEPARATE; then
    why="this install keeps the stores its data is in (scripts/migrate-to-postgres.sh moves the document store)"
  elif store_layout_override; then
    why="PIPESHUB_COMPOSE_OVERRIDES already says where the stores are"
  else
    [[ "$asked" == postgres ]] || return 0
    why="$(pg_stores_blocked)" || return 0
    die "PIPESHUB_STORES=postgres ${why} Nothing was changed."
  fi
  # The engine steps read the admin's COMPOSE_FILE, which they otherwise select only later.
  if $ENGINES_ONLY; then engines_compose_files no-ca; fi
  kept="$(store_layout)"
  [[ "$kept" != "$asked" ]] || return 0
  [[ "$kept" != unknown ]] \
    || die "PIPESHUB_STORES=${asked} cannot be checked: ${why}, and Compose could not read which (docker compose config failed). Nothing was changed. Fix the files, or run without PIPESHUB_STORES to keep the stores they set."
  [[ "$kept" != other ]] || kept="the ones its overrides set"
  die "PIPESHUB_STORES=${asked} cannot be applied: ${why}, and they are ${kept}. Nothing was changed. Run without PIPESHUB_STORES to keep them."
}
# Reads which services to cover (stack_has_parsing) from the run's files without the CA override, which would name its own
# stale entries, then adds the override back while it exists.
apply_ca_settings() {
  local i entry
  local -a kept=() entries=()
  for ((i = 0; i < ${#COMPOSE_FILES[@]}; i++)); do
    if [[ "${COMPOSE_FILES[i]}" == -f && "${COMPOSE_FILES[i + 1]:-}" -ef "$CA_COMPOSE_FILE" ]]; then i=$((i + 1)); continue; fi
    kept+=("${COMPOSE_FILES[i]}")
  done
  COMPOSE_FILES=("${kept[@]}")
  if $FLAG_REMOVE_CA_CERTS && [[ -f "$CA_COMPOSE_FILE" && -n "${SAVED_COMPOSE_FILE:-}" ]]; then
    IFS="${SAVED_COMPOSE_PATH_SEPARATOR:-:}" read -r -a entries <<< "$SAVED_COMPOSE_FILE"
    for entry in ${entries[@]+"${entries[@]}"}; do
      # Deleting it would leave .env naming a missing file, which the next engine step and every bare `docker compose` stop on.
      [[ ! "$entry" -ef "$CA_COMPOSE_FILE" ]] \
        || die "COMPOSE_FILE in ${ENV_FILE} names ${entry}, the file --remove-ca-certs deletes. Nothing was changed. Take it out of COMPOSE_FILE, then run ./install.sh --remove-ca-certs again."
    done
  fi
  if [[ ${#CLI_CA_CERTS[@]} -gt 0 ]]; then
    mkdir -p "$CA_DIR"
    chmod 755 "$CA_DIR"
    if ! collect_ca_certs "$CA_DIR/custom-ca.pem.tmp" "${CLI_CA_CERTS[@]}"; then
      rm -f "$CA_DIR/custom-ca.pem.tmp"
      die "No CA settings were changed."
    fi
    chmod 644 "$CA_DIR/custom-ca.pem.tmp"
    mv "$CA_DIR/custom-ca.pem.tmp" "$CA_DIR/custom-ca.pem"
    write_ca_compose_file "$CA_COMPOSE_FILE"
    success "Trusting $(grep -c -- '-----BEGIN CERTIFICATE-----' "$CA_DIR/custom-ca.pem") custom CA certificate(s) (${CA_DIR}/custom-ca.pem)"
  elif $FLAG_REMOVE_CA_CERTS; then
    # The running app still has the certificates mounted; they are deleted once
    # it has been recreated without the override (remove_ca_files).
    rm -f "$CA_COMPOSE_FILE"
    success "Removed the custom CA certificates from the configuration; the app will use the default CA list."
  elif [[ -f "$CA_COMPOSE_FILE" ]]; then
    # Rewritten each run: the parsing service may have been added or removed since.
    write_ca_compose_file "$CA_COMPOSE_FILE"
  fi
  if [[ -f "$CA_COMPOSE_FILE" ]]; then
    warn_if_parsing_only_in_compose_file
    COMPOSE_FILES+=(-f "$CA_COMPOSE_FILE")
  fi
  COMPOSE_FILES_SHOWN="$(printf '%q ' "${COMPOSE_FILES[@]}")"
  COMPOSE_FILES_SHOWN="${COMPOSE_FILES_SHOWN% }"
}

# Before the wizard, which a run that reuses .env skips: such a run would otherwise go on with the stores it has. Before the
# CA changes too, so a refused run leaves those files as they were.
refuse_unapplied_stores_request
apply_ca_settings

# Before this run writes anything to .env or restarts anything: the new version's images are here, or the run stops.
if ${SKIP_WIZARD:-false} && ! $ENGINES_ONLY && ! $FLAG_ADD_CLAUDE_CODE && ! $FLAG_PRINT_ENV_ONLY && ! $FLAG_NO_PULL \
    && [[ ! "${PIPESHUB_NO_PULL:-}" =~ ^(1|true|yes)$ && "${IMAGE_SOURCE:-prebuilt}" != local ]] && ! $FLAG_BUILD \
    && { $FLAG_UPGRADE || [[ "${IMAGE_TAG:-}" != "$(env_unquoted IMAGE_TAG)" ]]; }; then
  pull_before_change "${IMAGE_TAG:-latest}" "${COMPOSE_FILES[@]}"
fi

# ==============================================================================
# 4a. CLAUDE CODE FROM THE ADMIN'S OWN BINARY (--add-claude-code)
# Builds its run image only: no .env change and no restart (the broker finds the image when a run asks for it).
# ==============================================================================
if $FLAG_ADD_CLAUDE_CODE; then
  header "Claude Code"
  engines_compose_files
  export COMPOSE_PROFILES="${COMPOSE_PROFILES:-}"
  claude_code_add "$CLAUDE_CODE_BINARY" || die "$ENGINES_FAIL"
  exit 0
fi

# The engine steps restart the app with .env as it is, so a graph store it does not name is written first.
if $ENGINES_ONLY && ! $FLAG_ADD_CLAUDE_CODE; then
  PROJECT_NAME="$(resolve_project_name)"
  repair_graph_store
  etcd_copy_state
  [[ "$ETCD_CAN_GO" != true ]] || say_etcd_can_go
fi

if $FLAG_ENABLE_ENGINES; then
  ENGINES_REQUESTED=true
  ENGINES_HOST_OK=true
  [[ "${PIPESHUB_GVISOR:-auto}" == skip ]] || $FLAG_SKIP_GVISOR || $FLAG_INSTALL_GVISOR \
    || { FLAG_INSTALL_GVISOR=true; GVISOR_FOR_ENGINES=true; }
fi

# ==============================================================================
# 4b. CODING ENGINES ON AN EXISTING INSTALL (--enable-engines / --disable-engines)
# Changes only what engines need and restarts only what changed: the sandbox
# broker and its proxies first, the app last. A second run changes nothing.
# ==============================================================================
if $ENGINES_ONLY; then
  header "Coding engines"
  engines_compose_files
  export COMPOSE_PROFILES="${COMPOSE_PROFILES:-}"
  _engines_app_running=false
  engines_service_running pipeshub-ai && _engines_app_running=true

  if $FLAG_DISABLE_ENGINES; then
    if engines_on_at_restart; then
      engines_set_env HARNESS_ENGINE_RUNS false
      engines_set_env PIPESHUB_ENGINES off
    fi
    if ! $_engines_app_running; then
      _engines_app_line="not running here; it starts with engines off"
    elif engines_app_env_differs false; then
      check_stateful_images
      info "Restarting the app so it stops taking engine runs..."
      engines_compose up -d --no-deps pipeshub-ai || die "Could not restart pipeshub-ai (output above)."
      _engines_app_line="restarted with HARNESS_ENGINE_RUNS=false"
    else
      _engines_app_line="unchanged"
    fi
    printf "\n  %-16s %s\n" "Coding engines:" "off (HARNESS_ENGINE_RUNS=false); gVisor and the engine images are kept"
    printf "  %-16s %s\n\n" "App:" "$_engines_app_line"
    if ! $ENGINES_ENV_CHANGED && [[ "$_engines_app_line" == unchanged ]]; then
      success "Nothing changed: coding engines were already off."
    else
      success "Coding engines are off. ./install.sh --enable-engines turns them on again."
    fi
    exit 0
  fi

  _engines_reason="$(engines_unsupported_reason "$(app_image_capabilities)" "$(engines_restart_harness)" \
    "${DEPLOY_TYPE:-}" "${SANDBOX_MODE-__unset__}")"
  [[ -z "$_engines_reason" ]] || die "Coding engines: ${_engines_reason}. Nothing was changed."
  $_engines_app_running || die "PipesHub is not running in ${SCRIPT_DIR} (project ${PROJECT_NAME}); start it with ./install.sh, then re-run with --enable-engines. Nothing was changed."
  check_stateful_images
  ENGINES_STRICT=true
  ENGINES_REQUESTED=true

  # Everything the run decides on is read here, before gVisor, an image build or any write to .env: a lookup that fails
  # stops the run with nothing changed. Only checks of what this run itself restarted look again later.
  engines_service_env pipeshub-ai
  _engines_app_env="$ENGINES_ENV"
  _engines_app_ok=false
  [[ "$(engines_env_get "$_engines_app_env" HARNESS_ENGINE_RUNS)" == true \
     && "$(engines_env_get "$_engines_app_env" SANDBOX_MODE)" == broker \
     && "$(engines_env_get "$_engines_app_env" HARNESS_ENGINE_IMAGE_REGISTRY)" == "${HARNESS_ENGINE_IMAGE_REGISTRY:-}" ]] \
    && _engines_app_ok=true
  engines_service_env docker-socket-proxy
  _engines_proxy_has_token=false
  [[ -n "$(engines_env_get "$ENGINES_ENV" DOCKER_PROXY_TOKEN)" ]] && _engines_proxy_has_token=true
  engines_service_env sandbox-broker
  _engines_broker_env="$ENGINES_ENV"
  _engines_broker_cid="$ENGINES_CID"
  _engines_broker_registry_differs=false
  [[ -n "$ENGINES_CID" && "$(engines_env_get "$ENGINES_ENV" HARNESS_ENGINE_IMAGE_REGISTRY)" != "${HARNESS_ENGINE_IMAGE_REGISTRY:-}" ]] \
    && _engines_broker_registry_differs=true
  _engines_plane_down=false
  for _svc in "${ENGINES_PLANE_SERVICES[@]}"; do
    engines_container_id "$_svc"
    [[ -n "$ENGINES_CID" ]] || _engines_plane_down=true
  done

  engines_arch_ready || die "Coding engines: ${ENGINES_FAIL}. Nothing was changed."
  # Before any image is built: a runsc below the release floor stops the run with
  # nothing changed.
  ensure_gvisor true
  record_gvisor_release
  gvisor_engines_gate true || refuse_gvisor_engines "${GVISOR_GATE_REASON}" "Coding engines stay as they were."

  engines_ensure_images || die "Coding engines: ${ENGINES_FAIL}. No setting was changed."
  if [[ -n "$ENGINES_BUILT" ]]; then success "Built ${ENGINES_BUILT}."; fi
  # The broker reports the release it was started with: a recorded release it does not have restarts it below.
  _engines_broker_release_differs=false
  [[ -n "$_engines_broker_cid" && "$(engines_env_get "$_engines_broker_env" "$GVISOR_RELEASE_ENV")" != "${GVISOR_RUNSC_RELEASE:-}" ]] \
    && _engines_broker_release_differs=true

  _engines_plane_changed=false
  _engines_broker_started=false
  _engines_migrated=false
  if [[ "${SANDBOX_MODE-}" != broker ]]; then
    # The broker starts with credentials an .env from before it may lack (SEC-D-06, ADR-KEY-02).
    heal_regenerable_credentials
    SANDBOX_PLAN=migrate
    COMPOSE_PROFILES="$(derive_compose_profiles)"
    export COMPOSE_PROFILES
    info "Starting the sandbox broker before the app moves code execution to it..."
    engines_start_plane || die "The sandbox broker did not become healthy within ${SANDBOX_BROKER_WAIT_SECS}s. Code execution stays on SANDBOX_MODE=${SANDBOX_MODE:-docker} and coding engines stay off. Broker logs: docker compose ${COMPOSE_FILES_SHOWN} -p ${PROJECT_NAME} logs --tail 50 sandbox-broker"
    _AT_EXIT='engines_recover_after_move "$st"'
    engines_set_env SANDBOX_MODE broker
    sync_docker_proxy_app_token broker
    remove_legacy_socket_proxies
    _engines_plane_changed=true
    _engines_broker_started=true
    _engines_migrated=true
  fi
  SANDBOX_PLAN=broker
  COMPOSE_PROFILES="$(derive_compose_profiles)"
  export COMPOSE_PROFILES
  _engines_broker_line="The sandbox broker did not become healthy within ${SANDBOX_BROKER_WAIT_SECS}s; coding engines stay off. Broker logs: docker compose ${COMPOSE_FILES_SHOWN} -p ${PROJECT_NAME} logs --tail 50 sandbox-broker"
  if ! $_engines_plane_changed; then
    if $_engines_plane_down; then
      info "Starting the sandbox broker and its proxies..."
      engines_start_plane || die "$_engines_broker_line"
      _engines_plane_changed=true
      _engines_broker_started=true
    fi
    # Containers that already run are not proof the broker serves: engines would be on with no sandbox to run in.
    $_engines_plane_changed || wait_service_healthy sandbox-broker "$SANDBOX_BROKER_WAIT_SECS" || die "$_engines_broker_line"
  fi
  engines_set_env COMPOSE_PROFILES "$COMPOSE_PROFILES"
  # The proxy dropped the app's credential with the move (SEC-A-04): recreate it from the new .env. The running proxy
  # is what counts: a run that stopped after writing SANDBOX_MODE=broker left it holding the old credential.
  if $_engines_migrated || $_engines_proxy_has_token; then
    engines_compose up -d --no-deps docker-socket-proxy \
      || die "Could not restart docker-socket-proxy (output above); it may still admit the app's old Docker API credential. Coding engines stay off; re-run ./install.sh --enable-engines."
    if engines_env_differs docker-socket-proxy DOCKER_PROXY_TOKEN ""; then
      die "docker-socket-proxy still runs with the app's Docker API credential after its restart; coding engines stay off. Check DOCKER_PROXY_TOKEN in the compose files this run reads (${COMPOSE_FILES_SHOWN}), then re-run."
    fi
    _engines_plane_changed=true
  fi
  # The broker allows only the engine image names the worker asks for, and each reads HARNESS_ENGINE_IMAGE_REGISTRY when
  # it starts: a changed value restarts the broker here and the app below.
  # A proxy restart above is not a broker restart: only a broker this run started already has this registry.
  if { $_engines_broker_registry_differs || $_engines_broker_release_differs; } && ! $_engines_broker_started; then
    if $_engines_broker_registry_differs; then
      info "Restarting the sandbox broker with this HARNESS_ENGINE_IMAGE_REGISTRY..."
    else
      info "Restarting the sandbox broker with the gVisor release Docker runs (${GVISOR_RELEASE_ENV}=${GVISOR_RUNSC_RELEASE:-})..."
    fi
    engines_compose up -d --no-deps sandbox-broker || die "$_engines_broker_line"
    wait_service_healthy sandbox-broker "$SANDBOX_BROKER_WAIT_SECS" || die "$_engines_broker_line"
    _engines_plane_changed=true
  fi

  # Exported above, so Compose already started the broker with it; .env keeps it for later runs.
  persist_gvisor_release
  engines_set_env HARNESS_ENGINE_RUNS true
  engines_set_env PIPESHUB_ENGINES on

  # The app is restarted only at the end, so the snapshot of it still holds.
  if ! $_engines_app_ok; then
    info "Restarting the app with coding engines on..."
    engines_compose up -d --no-deps pipeshub-ai || die "Could not restart pipeshub-ai (output above)."
    if wait_service_healthy pipeshub-ai "$HEALTH_WAIT_SECS" 5; then
      _engines_app_line="restarted with HARNESS_ENGINE_RUNS=true, healthy"
    else
      _engines_app_line="restarted with HARNESS_ENGINE_RUNS=true, not healthy yet (docker compose ${COMPOSE_FILES_SHOWN} -p ${PROJECT_NAME} logs -f pipeshub-ai)"
    fi
  else
    _engines_app_line="unchanged"
  fi

  printf "\n  %-16s %s\n" "Coding engines:" "on (HARNESS_ENGINE_RUNS=true)"
  printf "  %-16s %s\n" "Engine images:" "$(printf '%s' "$ENGINE_IMAGES" | tr '\n' ' ')${ENGINES_BUILT:+(built: ${ENGINES_BUILT})}"
  printf "  %-16s %s\n" "gVisor:" "$(engines_gvisor_line "$GVISOR_STATE")"
  printf "  %-16s %s\n" "Code execution:" "sandbox broker (SANDBOX_MODE=broker)$($_engines_plane_changed && echo ", started")"
  printf "  %-16s %s\n\n" "App:" "$_engines_app_line"
  if ! $ENGINES_ENV_CHANGED && ! $_engines_plane_changed && [[ -z "$ENGINES_BUILT" && "$_engines_app_line" == unchanged ]]; then
    success "Nothing changed: coding engines were already on."
  else
    success "Coding engines are on."
  fi
  engines_warn_without_gvisor
  info "An org admin turns on Workspace > Labs > Agent harness (Beta), then gives an agent an engine profile."
  _AT_EXIT='release_upgrade_lock "$SCRIPT_DIR"'
  engines_doctor_after_run "${ENGINES_DOCTOR_WAIT_SECS:-60}"
  [[ "$_engines_app_line" != *"not healthy"* ]] || exit_unhealthy
  verify_requested_version
  exit 0
fi

# ==============================================================================
# 5–13. CONFIGURATION WIZARD (skipped when reusing existing .env or upgrading)
# ==============================================================================
if ! ${SKIP_WIZARD:-false}; then

  # ── 5. EXISTING VOLUME DETECTION ────────────────────────────────────────────
  header "Existing data detection"

  # What the .env being rewritten says for KEY, so that rewriting the settings does not change what the install runs. A
  # separate copy starts from the defaults. args: key [default]
  saved_choice() {
    if $INSTALL_SEPARATE; then printf '%s' "${2:-}"; else env_unquoted "$1" "${2:-}"; fi
  }
  # The same for a setting that names a store: by what the line resolves to, since another name would be an empty store.
  saved_store() { # args: key
    $INSTALL_SEPARATE || env_resolved "$1"
  }

  DETECTED_ARANGO=false; DETECTED_NEO4J=false; DETECTED_ETCD=false; DETECTED_KAFKA=false; DETECTED_POSTGRES=false
  DETECTED_MONGO=false

  if volume_exists "${PROJECT_NAME}_arango_data"; then
    DETECTED_ARANGO=true
    success "Found existing ArangoDB volume: ${PROJECT_NAME}_arango_data"
  fi
  if volume_exists "${PROJECT_NAME}_neo4j_data"; then
    DETECTED_NEO4J=true
    success "Found existing Neo4j volume: ${PROJECT_NAME}_neo4j_data"
  fi
  if volume_exists "${PROJECT_NAME}_etcd_data"; then
    DETECTED_ETCD=true
    success "Found existing etcd volume: ${PROJECT_NAME}_etcd_data"
  fi
  if volume_exists "${PROJECT_NAME}_kafka_data" || volume_exists "${PROJECT_NAME}_zookeeper_data"; then
    DETECTED_KAFKA=true
    success "Found existing Kafka volume: ${PROJECT_NAME}_kafka_data"
  fi
  if volume_exists "${PROJECT_NAME}_postgres_data"; then
    DETECTED_POSTGRES=true
    success "Found existing PostgreSQL volume: ${PROJECT_NAME}_postgres_data"
  fi
  if volume_exists "${PROJECT_NAME}_mongodb_data"; then
    DETECTED_MONGO=true
    success "Found existing MongoDB volume: ${PROJECT_NAME}_mongodb_data"
  fi
  if ! $DETECTED_ARANGO && ! $DETECTED_NEO4J && ! $DETECTED_POSTGRES; then
    info "No existing graph database volumes found — starting fresh."
  fi

  # ── 5b. DATA STORES ─────────────────────────────────────────────────────────
  # Only a new install gets the PostgreSQL default: an existing one (--reconfigure) keeps the stores its data is in, and a
  # MongoDB or graph volume here is data that PostgreSQL would not see.
  STORES_CHOICE="$_STORES_ASKED"
  # A graph server named in the environment asks for the classic stores.
  [[ -n "$STORES_CHOICE" || -z "${PIPESHUB_GRAPH_DB:-}" ]] || STORES_CHOICE=classic
  _stores_new=false
  { ! $ENV_EXISTS || $INSTALL_SEPARATE; } && _stores_new=true
  # refuse_unapplied_stores_request has stopped a request for other stores than these keep, or for PostgreSQL where it cannot start.
  if store_layout_override || ! $_stores_new; then
    STORES_CHOICE=""
  elif pg_stores_blocked >/dev/null; then
    ! $DETECTED_MONGO && ! $DETECTED_NEO4J && ! $DETECTED_ARANGO \
      || info "Keeping MongoDB and the graph database: this project already has their data volumes."
    STORES_CHOICE=classic
  fi
  # Asked, and applied, once the deployment type and the image are known: eval keeps Neo4j unless asked, and so does a
  # release that has no migration image.
  _pg_default_ok=false
  [[ "$STORES_CHOICE" == classic ]] || ! $_stores_new || store_layout_override || _pg_default_ok=true
  # The store lines of the menu below: what the overrides set, else what a new install gets.
  _graph_label="Neo4j"; _eval_graph_label="Neo4j"; _kv_label="Redis"; _broker_label="Redis Streams"
  if pg_graph_override || { $_pg_default_ok && [[ "$STORES_CHOICE" == postgres ]]; }; then
    _graph_label="PostgreSQL"; _eval_graph_label="PostgreSQL"
  elif $_pg_default_ok; then
    _graph_label="PostgreSQL"
  fi
  if pg_only_override; then _kv_label="PostgreSQL"; _broker_label="PostgreSQL"; fi
  # A file of the operator's that sets the graph: what Compose hands the app, for the menu here and the graph server below.
  _custom_graph=""
  ! override_sets_store DATA_STORE || _custom_graph="$(app_service_config DATA_STORE)"
  case "$_custom_graph" in
    neo4j) _graph_label="Neo4j" ;;
    arangodb) _graph_label="ArangoDB" ;;
    postgres) _graph_label="PostgreSQL" ;;
  esac
  [[ -z "$_custom_graph" ]] || _eval_graph_label="$_graph_label"

  # ── 6. DEPLOYMENT TYPE ──────────────────────────────────────────────────────
  header "Deployment type"

  printf "\n  ${BOLD}Choose a deployment type:${RESET}\n\n"
  printf "  ${GREEN}[1] Slim${RESET}  — Smaller image (model downloads on first use), fewer containers.\n"
  printf "         Broker: %s  |  KV store: %s  |  Graph: %s  |  Sandbox: yes\n" "$_broker_label" "$_kv_label" "$_graph_label"
  printf "         Recommended for: laptops, low-resource servers.\n\n"
  printf "  [2] Full  — Larger image with the embedding model bundled.\n"
  printf "         Broker: %s  |  KV store: %s  |  Graph: %s  |  Sandbox: yes\n" \
    "$(pg_only_override && echo PostgreSQL || echo "Redis Streams (Kafka kept if already installed)")" "$_kv_label" "$_graph_label"
  printf "         Recommended for: production servers, air-gapped deployments.\n\n"
  printf "  [3] Eval  — Slim image without the coding-sandbox pull or Slack bot.\n"
  printf "         Broker: %s  |  KV store: %s  |  Graph: %s  |  Sandbox: no\n" "$_broker_label" "$_kv_label" "$_eval_graph_label"
  printf "         %s stays (search ACLs live there). run_code is unavailable.\n" "$_eval_graph_label"
  printf "         Recommended for: 8 GB-class laptops, MCP search/ask demos.\n\n"

  if [[ -n "${PIPESHUB_DEPLOY_TYPE:-}" ]]; then
    DEPLOY_TYPE="$PIPESHUB_DEPLOY_TYPE"
    info "Using PIPESHUB_DEPLOY_TYPE=$DEPLOY_TYPE"
  else
    prompt_choice DEPLOY_TYPE "Deployment type?" "$(saved_choice DEPLOY_TYPE slim)" "slim" "full" "eval"
  fi

  case "$DEPLOY_TYPE" in
    full) DEFAULT_IMAGE_TAG="latest"; DEFAULT_GRAPH="neo4j";  DEFAULT_BROKER="redis"; DEFAULT_KV="redis" ;;
    eval) DEFAULT_IMAGE_TAG="slim";   DEFAULT_GRAPH="neo4j";  DEFAULT_BROKER="redis"; DEFAULT_KV="redis" ;;
    *)    DEPLOY_TYPE="slim"
          DEFAULT_IMAGE_TAG="slim";   DEFAULT_GRAPH="neo4j";  DEFAULT_BROKER="redis"; DEFAULT_KV="redis" ;;
  esac

  # An install that names no graph store has been running Neo4j, the default of every release so far: it keeps it,
  # whatever a new install gets.
  if ${ENV_EXISTS:-false} && ! ${INSTALL_SEPARATE:-false} && [[ -z "$(saved_store DATA_STORE)" ]]; then DEFAULT_GRAPH="neo4j"; fi

  # Volume detection overrides graph/kv defaults
  if $DETECTED_ARANGO && ! $DETECTED_NEO4J; then
    DEFAULT_GRAPH="arango"; info "Defaulting graph DB to ArangoDB to reuse existing data volume."
  elif $DETECTED_NEO4J && ! $DETECTED_ARANGO; then
    DEFAULT_GRAPH="neo4j";  info "Defaulting graph DB to Neo4j to reuse existing data volume."
  fi
  if $DETECTED_KAFKA; then
    DEFAULT_BROKER="kafka"; info "Keeping Kafka to reuse the existing broker volume."
  fi
  if $DETECTED_ETCD; then
    DEFAULT_KV="etcd"; info "Defaulting KV store to etcd to reuse existing data volume."
  fi
  # The stores the install already names win over a volume left from an earlier choice: another store would start empty.
  case "$(saved_store DATA_STORE)" in arangodb) DEFAULT_GRAPH="arango" ;; neo4j) DEFAULT_GRAPH="neo4j" ;; esac
  case "$(saved_store MESSAGE_BROKER)" in redis) DEFAULT_BROKER="redis" ;; kafka) DEFAULT_BROKER="kafka" ;; esac
  case "$(saved_store KV_STORE_TYPE)" in [Rr][Ee][Dd][Ii][Ss]) DEFAULT_KV="redis" ;; [Ee][Tt][Cc][Dd]) DEFAULT_KV="etcd" ;; esac

  if [[ "$DEPLOY_TYPE" == "eval" && "$DEFAULT_GRAPH" != "neo4j" ]] && ! pg_graph_override; then
    warn "Eval requires Neo4j (search ACLs live in the graph). Using neo4j instead of $DEFAULT_GRAPH."
    DEFAULT_GRAPH="neo4j"
  fi

  # ── 7. IMAGE SOURCE & VERSION ───────────────────────────────────────────────
  header "Image source & version"

  # Resolve image source: CLI flag > env override > interactive prompt
  if $FLAG_BUILD; then
    IMAGE_SOURCE="local"
  elif [[ "${PIPESHUB_IMAGE_SOURCE:-}" == "local" ]]; then
    IMAGE_SOURCE="local"
    FLAG_BUILD=true
  elif [[ "${PIPESHUB_IMAGE_SOURCE:-}" == "prebuilt" ]]; then
    IMAGE_SOURCE="prebuilt"
  else
    # Interactive — only ask if no env override and not --yes
    IMAGE_SOURCE="$(saved_choice IMAGE_SOURCE prebuilt)"
    [[ "$IMAGE_SOURCE" == "local" ]] || IMAGE_SOURCE="prebuilt"
    if ! $FLAG_YES; then
      printf "\n  ${BOLD}Image source:${RESET}\n\n"
      printf "  ${GREEN}[1] Prebuilt${RESET}  — Pull from Docker Hub (recommended, fast).\n"
      printf "  [2] Build from source — Compile locally from the repository\n"
      printf "         (developer / contributor option, takes 10–30+ minutes).\n\n"
      prompt_choice IMAGE_SOURCE "Image source?" "$IMAGE_SOURCE" "prebuilt" "local"
    fi
    if [[ "$IMAGE_SOURCE" == "local" ]]; then FLAG_BUILD=true; fi
  fi

  # The saved tag is the default while the image source stays, so an install pinned to a release is not upgraded here.
  # A change between the full and the slim image keeps the release and takes its other image.
  _saved_tag=""
  if [[ "$IMAGE_SOURCE" == "$(saved_choice IMAGE_SOURCE prebuilt)" ]]; then _saved_tag="$(saved_choice IMAGE_TAG)"; fi
  _saved_type="$(saved_choice DEPLOY_TYPE)"
  if [[ "$IMAGE_SOURCE" == "prebuilt" && "$_saved_type" != "$DEPLOY_TYPE" ]]; then
    case "$_saved_type:$DEPLOY_TYPE:$_saved_tag" in
      *:full:slim|full:*:latest) _saved_tag="" ;;
      *:full:*-slim) _saved_tag="${_saved_tag%-slim}" ;;
      full:*:*-slim) ;;
      full:*:[0-9]*.[0-9]*.[0-9]*) _saved_tag="${_saved_tag}-slim" ;;
    esac
  fi

  if [[ "$IMAGE_SOURCE" == "local" ]]; then
    # Verify the Dockerfile is reachable (repo root is two levels up from the compose dir)
    REPO_ROOT="$(cd "${SCRIPT_DIR}/../../" && pwd)"
    [[ ! -f "${REPO_ROOT}/Dockerfile" ]] && \
      die "Dockerfile not found at ${REPO_ROOT}/Dockerfile. Run install.sh from deployment/docker-compose/ inside the repository."
    if [[ ! -f "${REPO_ROOT}/deployment/sandbox/Dockerfile" ]]; then
      warn "deployment/sandbox/Dockerfile not found — sandbox container build will fail."
    fi

    # When building locally, IMAGE_TAG is the tag applied to the built image.
    # Default: "local". Can be overridden with --version for versioned dev builds.
    if [[ -n "$CLI_VERSION" ]]; then
      IMAGE_TAG="$CLI_VERSION"
      info "Building from source, image will be tagged: ${APP_IMAGE_REPO}:${IMAGE_TAG}"
    elif [[ -n "${PIPESHUB_VERSION:-}" ]]; then
      IMAGE_TAG="$PIPESHUB_VERSION"
    else
      IMAGE_TAG="${_saved_tag:-local}"
      info "Building from source — image will be tagged: ${APP_IMAGE_REPO}:${IMAGE_TAG}"
    fi
    SANDBOX_DOCKER_IMAGE="pipeshubai/pipeshub-sandbox:${IMAGE_TAG}"
    warn "First local build can take 10–30+ minutes depending on your machine."

  else
    IMAGE_SOURCE="prebuilt"
    # Empty lets compose.yml default apply: pipeshubai/pipeshub-sandbox:${IMAGE_TAG}. A mirror (an air-gapped
    # install) names its own copy, which a later --upgrade then leaves alone.
    SANDBOX_DOCKER_IMAGE="${PIPESHUB_SANDBOX_IMAGE:-$(saved_choice SANDBOX_DOCKER_IMAGE)}"
    if [[ "$SANDBOX_DOCKER_IMAGE" == pipeshubai/pipeshub-sandbox:* ]]; then SANDBOX_DOCKER_IMAGE="${PIPESHUB_SANDBOX_IMAGE:-}"; fi
    if [[ -n "$CLI_VERSION" ]]; then
      IMAGE_TAG="$CLI_VERSION"
      info "Using pinned version from --version flag: $IMAGE_TAG"
    elif [[ -n "${PIPESHUB_VERSION:-}" ]]; then
      IMAGE_TAG="$PIPESHUB_VERSION"
      info "Using PIPESHUB_VERSION: $IMAGE_TAG"
    else
      printf "\n  ${BOLD}Image tag:${RESET}\n"
      printf "  - ${GREEN}%s${RESET} (rolling tag — always the latest published release)\n" "$DEFAULT_IMAGE_TAG"
      printf "  - A specific version (e.g. 2.0.0) for reproducible deployments.\n"
      printf "    Available tags: https://hub.docker.com/r/pipeshubai/pipeshub-ai/tags\n\n"
      prompt_input IMAGE_TAG "Image tag to deploy?" "${_saved_tag:-$DEFAULT_IMAGE_TAG}"
    fi
    # The saved tag, kept: what an override starts in its place is judged. A version asked for is judged in any case.
    if $ENV_EXISTS && ! $INSTALL_SEPARATE && [[ -z "${CLI_VERSION:-${PIPESHUB_VERSION:-}}" && "$IMAGE_TAG" == "${_saved_tag:-}" ]] \
        && judge_override_image "$IMAGE_TAG"; then :
    else
      refuse_return_to_1x "$IMAGE_TAG"
      if ! $ENV_EXISTS || $INSTALL_SEPARATE; then refuse_1x "$IMAGE_TAG" "" false
      elif ! $FLAG_PRINT_ENV_ONLY; then refuse_1x "$IMAGE_TAG" "" true
      fi
    fi
  fi

  if $_pg_default_ok; then
    if [[ "$DEPLOY_TYPE" == eval && -z "$STORES_CHOICE" ]]; then
      # Search on eval is proven on Neo4j only (ADVANCED_DEPLOYMENT.md); PIPESHUB_STORES=postgres asks for PostgreSQL anyway.
      STORES_CHOICE=classic
      info "Eval keeps MongoDB and Neo4j. PIPESHUB_STORES=postgres puts documents and graph on PostgreSQL."
    elif [[ "$IMAGE_SOURCE" != local ]] && ! release_has_migrate_image; then
      # Never built from a checkout instead: under a released app image it would apply whatever schema the checkout holds.
      [[ "$STORES_CHOICE" != postgres ]] \
        || die "PIPESHUB_STORES=postgres needs the migration image that goes with ${APP_IMAGE_REPO}:${IMAGE_TAG:-latest}, and none was found. PipesHub releases from 2.0 have one (pipeshubai/pipeshub-migrate, under the app's tag). Pick such a release, build from source (--build), or name your own repository of it with PIPESHUB_MIGRATE_IMAGE."
      STORES_CHOICE=classic
      info "No PostgreSQL migration image goes with ${APP_IMAGE_REPO}:${IMAGE_TAG:-latest} (PipesHub releases from 2.0 have one), so this install keeps MongoDB and Neo4j."
    elif [[ -z "$STORES_CHOICE" ]]; then
      STORES_CHOICE=postgres
      if ! $FLAG_YES; then
        header "Data stores"
        printf "\n  ${GREEN}[1] postgres${RESET} — Documents and graph in PostgreSQL; vectors in Qdrant; KV store and broker in Redis.\n"
        printf "  [2] classic  — Documents in MongoDB; graph in Neo4j; vectors in Qdrant; KV store and broker in Redis.\n"
        prompt_choice STORES_CHOICE "Data stores?" postgres postgres classic
      fi
    fi
    if [[ "$STORES_CHOICE" == postgres ]]; then
      PIPESHUB_COMPOSE_OVERRIDES="$(merge_compose_overrides "$PG_STORES_OVERRIDES" "${PIPESHUB_COMPOSE_OVERRIDES:-}")"
      use_compose_overrides
      [[ ! -f "$CA_COMPOSE_FILE" ]] || COMPOSE_FILES+=(-f "$CA_COMPOSE_FILE")
      COMPOSE_FILES_SHOWN="$(printf '%q ' "${COMPOSE_FILES[@]}")"
      COMPOSE_FILES_SHOWN="${COMPOSE_FILES_SHOWN% }"
      info "Documents and graph on PostgreSQL (${PG_STORES_OVERRIDES//:/, }). PIPESHUB_STORES=classic keeps MongoDB and Neo4j."
    fi
  fi

  # ── 8. COMPONENT SELECTION ──────────────────────────────────────────────────
  header "Component selection"

  GRAPH_DB="${PIPESHUB_GRAPH_DB:-}"
  BROKER="${PIPESHUB_BROKER:-}"
  KV_STORE="${PIPESHUB_KV_STORE:-}"

  # What an override fixes is shown as it is and not asked: the app runs it whatever .env says.
  _graph_fixed=""
  # A file that sets the graph wins over the file names: a later one can put back what an earlier one moved.
  if [[ -n "$_custom_graph" ]]; then _graph_fixed="${_custom_graph} (PIPESHUB_COMPOSE_OVERRIDES)"
  elif pg_only_override; then _graph_fixed="postgres (docker-compose.postgres-only.yml)"
  elif pg_graph_override; then _graph_fixed="postgres (docker-compose.postgres-graph.yml)"; fi

  if pg_only_override; then
    GRAPH_DB="$DEFAULT_GRAPH"; BROKER="$DEFAULT_BROKER"; KV_STORE="$DEFAULT_KV"
    info "docker-compose.postgres-only.yml puts documents, graph, vectors, KV store and broker on PostgreSQL: nothing to choose."
  elif [[ -z "$GRAPH_DB" ]] && [[ -z "$BROKER" ]] && [[ -z "$KV_STORE" ]]; then
    if ! $FLAG_YES; then
      printf "\n  ${BOLD}Default configuration for '%s':${RESET}\n" "$DEPLOY_TYPE"
      printf "    Documents: %s\n" "$(docs_store_shown)"
      printf "    Graph DB : %s\n" "${_graph_fixed:-$DEFAULT_GRAPH}"
      printf "    Broker   : %s\n" "$DEFAULT_BROKER"
      printf "    KV store : %s\n\n" "$DEFAULT_KV"
      printf "  [1] Use defaults (recommended)\n"
      printf "  [2] Customize each component\n"
      printf "  Choice [1]: "
      read -r _cust_reply
      [[ "${_cust_reply:-1}" == "2" ]] && DO_CUSTOMIZE=true || DO_CUSTOMIZE=false
    else
      DO_CUSTOMIZE=false
    fi

    if $DO_CUSTOMIZE; then
      # ArangoDB is offered only where it runs already or left its data: with both stores' data and an .env that names neither, its
      # owner is sent here to choose.
      if [[ -n "$_graph_fixed" ]] || { [[ "$DEFAULT_GRAPH" != arango ]] && ! $DETECTED_ARANGO; }; then
        GRAPH_DB="$DEFAULT_GRAPH"
      else
        printf "\n  ${BOLD}Graph database:${RESET}\n"
        printf "  neo4j    — graph-first DB, lighter footprint, plugin ecosystem. Copies nothing from ArangoDB.\n"
        printf "  arango   — keeps the graph an ArangoDB install has; planned to be removed in PipesHub 3.0.\n"
        prompt_choice GRAPH_DB "Graph DB?" "$DEFAULT_GRAPH" "neo4j" "arango"
      fi

      printf "\n  ${BOLD}Message broker:${RESET}\n"
      printf "  redis  — Redis Streams; no extra containers, lower overhead.\n"
      printf "  kafka  — Apache Kafka; higher throughput, replay, distributed consumers.\n"
      prompt_choice BROKER "Message broker?" "$DEFAULT_BROKER" "redis" "kafka"

      printf "\n  ${BOLD}Key-value / config store:${RESET}\n"
      printf "  redis — uses the always-on Redis instance; no extra overhead.\n"
      printf "  etcd  — purpose-built distributed config store.\n"
      prompt_choice KV_STORE "KV store?" "$DEFAULT_KV" "redis" "etcd"
    else
      GRAPH_DB="$DEFAULT_GRAPH"; BROKER="$DEFAULT_BROKER"; KV_STORE="$DEFAULT_KV"
    fi
  else
    GRAPH_DB="${GRAPH_DB:-$DEFAULT_GRAPH}"
    BROKER="${BROKER:-$DEFAULT_BROKER}"
    KV_STORE="${KV_STORE:-$DEFAULT_KV}"
    [[ -z "$_graph_fixed" || -z "${PIPESHUB_GRAPH_DB:-}" ]] || warn "PIPESHUB_GRAPH_DB is ignored: the graph is on ${_graph_fixed}."
    info "Using component overrides: graph=${_graph_fixed:-$GRAPH_DB} broker=$BROKER kv=$KV_STORE"
  fi
  # The graph server the operator's file names is the one that starts, and the one .env names, whatever was picked above.
  case "$_custom_graph" in
    neo4j) GRAPH_DB=neo4j ;;
    arangodb) GRAPH_DB=arango ;;
  esac

  # The security profile and the harness switch decide defaults below (code execution, the bind address, the key).
  _env_existed="$ENV_EXISTS"
  ${INSTALL_SEPARATE:-false} && _env_existed=false
  PIPESHUB_HARDENED="$(security_profile_choice "$_env_existed")"
  AGENT_HARNESS_WORKER_ENABLED="$(agent_harness_switch)"
  explain_security_profile "$PIPESHUB_HARDENED"

  # ── 9. RESOLVE COMPOSE_PROFILES ─────────────────────────────────────────────
  PROFILES=()
  # docker-compose.postgres-only.yml removes these stores, so it needs none of their profiles.
  if ! pg_only_override; then
    pg_graph_override || case "$GRAPH_DB" in
      arango*) PROFILES+=("graph-arango") ;;
      neo4j*)  PROFILES+=("graph-neo4j") ;;
    esac
    [[ "$KV_STORE"  == "etcd"  ]] && PROFILES+=("kv-etcd")
    [[ "$BROKER"    == "kafka" ]] && PROFILES+=("broker-kafka")
  fi
  # Code execution. --reconfigure keeps an explicit choice; docker stays docker
  # so the launch below moves it to the broker only once the broker is healthy.
  SANDBOX_MODE="$(env_unquoted SANDBOX_MODE)"
  SANDBOX_DATA_DEVICE="$(existing_or_new SANDBOX_DATA_DEVICE "$(sandbox_data_device)")"
  if [[ "$DEPLOY_TYPE" == "eval" ]]; then
    SANDBOX_MODE=""
  else
    # Hardened, a fresh install with the harness, or the harness asked for: the broker. Otherwise (an existing .env
    # under the compatibility profile) docker, as the release it comes from ran code.
    if no_broker_override && [[ "$SANDBOX_MODE" == broker ]]; then SANDBOX_MODE=docker; fi
    case "$SANDBOX_MODE" in
      broker|docker|e2b|local) ;;
      *) if no_broker_override || ! image_can sandbox-broker "$(app_image_capabilities)"; then SANDBOX_MODE=docker
         elif [[ "$PIPESHUB_HARDENED" == true || "$(agent_harness_requested)" == true ]] \
           || [[ "$AGENT_HARNESS_WORKER_ENABLED" == true && "$_env_existed" != true ]]; then SANDBOX_MODE=broker
         else SANDBOX_MODE=docker; fi ;;
    esac
  fi
  case "$SANDBOX_MODE" in broker|docker) PROFILES+=("sandbox") ;; esac
  if [[ "$SANDBOX_MODE" == broker ]]; then PROFILES+=("sandbox-broker"); fi
  # --reconfigure rebuilds the profiles from the choices above: the opt-in ones must survive it (the saved override needs them).
  while IFS= read -r _opt; do [[ -n "$_opt" ]] && PROFILES+=("$_opt"); done < <(opt_in_profiles)
  # Written with KV_STORE_TYPE: a stop before the check further down must not leave a .env that starts on an empty Redis.
  KV_STORE_TYPE="$KV_STORE" etcd_copy_state >/dev/null
  [[ "$ETCD_COPY_PENDING" != true ]] || PROFILES+=("kv-etcd")
  COMPOSE_PROFILES="$(IFS=','; echo "${PROFILES[*]}")"

  # Without an .env a data volume of this project is another directory's install, or one whose .env was lost.
  if ! $ENV_EXISTS || $INSTALL_SEPARATE; then
    refuse_volume_without_password "${PROJECT_NAME}_postgres_data" PostgreSQL
    case ",${COMPOSE_PROFILES}," in
      *,graph-neo4j,*)  refuse_volume_without_password "${PROJECT_NAME}_neo4j_data" Neo4j ;;
      *,graph-arango,*) refuse_volume_without_password "${PROJECT_NAME}_arango_data" ArangoDB ;;
    esac
  elif { pg_only_override || [[ ",${COMPOSE_PROFILES}," == *,postgres,* ]]; } && [[ -z "$(env_unquoted PG_MIGRATE_PASSWORD)" ]]; then
    refuse_volume_without_password "${PROJECT_NAME}_postgres_data" PostgreSQL
  fi

  # Coding engines: asked only where this app image, the harness and code execution can run them. Off unless
  # PIPESHUB_ENGINES=on (the environment or the .env being rewritten) or --enable-engines; --yes takes that default.
  ENGINES_WRITE=""
  _engines_reason="$(engines_unsupported_reason "$(app_image_capabilities)" "$AGENT_HARNESS_WORKER_ENABLED" \
    "$DEPLOY_TYPE" "${SANDBOX_MODE:-}")"
  if $FLAG_ENABLE_ENGINES && [[ -n "$_engines_reason" ]]; then
    die "Coding engines: ${_engines_reason}. Nothing was changed."
  fi
  if $FLAG_DISABLE_ENGINES; then
    ENGINES_WRITE=off
  elif $FLAG_ENABLE_ENGINES; then
    ENGINES_WRITE=on
  elif [[ -z "$_engines_reason" ]]; then
    _engines_default="$(engines_saved_choice)"
    _engines_reply="$_engines_default"
    _engines_host_reason=""
    # Engines asked for before (PIPESHUB_ENGINES=on) are still asked about; the image step says what stops them.
    $FLAG_YES || [[ "$_engines_default" == on ]] || _engines_host_reason="$(engines_host_reason)"
    if [[ -n "$_engines_host_reason" ]]; then
      header "Coding engines"
      info "Coding engines (Codex, OpenCode) are not offered on this machine: ${_engines_host_reason}."
      info "PipesHub works without them. To use them, install PipesHub on a Linux server with Docker Engine."
    elif ! $FLAG_YES; then
      header "Coding engines"
      printf "  Coding engines (Codex, OpenCode) let agents write and run code in a sandbox. They need gVisor on\n"
      printf "  this host (installed now on a Linux Docker Engine) and build two engine images (a few minutes,\n"
      printf "  needs github.com, pypi.org and registry.npmjs.org). ./install.sh --enable-engines turns them on later.\n"
      printf "\n  ${BOLD}Enable coding engines (Codex, OpenCode)?${RESET} [%s]: " "$([[ "$_engines_default" == on ]] && echo Y/n || echo y/N)"
      read -r _engines_answer
      case "${_engines_answer:-}" in
        [Yy]*) _engines_reply=on; ENGINES_HOST_OK=true ;;
        [Nn]*) _engines_reply=off ;;
        *) [[ "$_engines_default" == on ]] && ENGINES_HOST_OK=true ;;
      esac
    fi
    if [[ "$_engines_reply" == on ]]; then ENGINES_WRITE=on
    elif engines_previously_on; then ENGINES_WRITE=off
    fi
  elif engines_previously_on; then
    ENGINES_WRITE=off
    warn "Coding engines: ${_engines_reason}. They are turned off in the new .env."
  fi
  [[ "$ENGINES_WRITE" == on ]] && ENGINES_REQUESTED=true
  if [[ "$ENGINES_WRITE" == on && -z "$REPO_MAX_MB_ASKED" ]] && ! $FLAG_YES; then
    _repo_max_default="$(env_unquoted HARNESS_REPO_MAX_MB 1024)"
    repo_max_mb_valid "$_repo_max_default" || _repo_max_default=1024
    while true; do
      printf "\n  ${BOLD}Largest repository an agent may clone, in MB (up to 4096; held in memory while in use)?${RESET} [%s]: " "$_repo_max_default"
      read -r _repo_max_answer || _repo_max_answer=""
      [[ -n "$_repo_max_answer" ]] || break
      if repo_max_mb_valid "$_repo_max_answer"; then REPO_MAX_MB_ASKED="$_repo_max_answer"; break; fi
      warn "Give a whole number from 1 to 4096."
    done
  fi
  # On is written only once the images are ready (engines_prepare_for_launch, before the stack starts): until then a
  # new choice stays pending, so an .env written without a launch (--print-env-only, a declined launch) has them off.
  # An install that already ran them keeps its lines.
  ENGINES_ENV_BLOCK="$ENGINES_WRITE"
  if [[ "$ENGINES_WRITE" == on ]] && ! engines_previously_on; then ENGINES_ENV_BLOCK=""; fi

  case "$GRAPH_DB" in
    arango*) DATA_STORE="arangodb" ;;
    neo4j*)  DATA_STORE="neo4j" ;;
  esac

  # ── 10. PORT SELECTION ──────────────────────────────────────────────────────
  header "Port selection"

  if [[ -n "${PIPESHUB_PORT:-}" ]]; then
    DESIRED_PORT="$PIPESHUB_PORT"
  elif $FLAG_RECONFIGURE && $ENV_EXISTS && ! ${INSTALL_SEPARATE:-false}; then
    # Keep the port this stack already publishes; the scan below would
    # otherwise treat our own listener as busy and walk to DESIRED+1.
    DESIRED_PORT="$(env_unquoted APP_PORT "$DEFAULT_APP_PORT")"
  else
    DESIRED_PORT="$DEFAULT_APP_PORT"
  fi
  if ! $FLAG_YES; then
    prompt_input DESIRED_PORT "Port to expose PipesHub on?" "$DESIRED_PORT"
  fi

  # 10#: a leading zero (080) is not octal.
  [[ "$DESIRED_PORT" =~ ^[0-9]{1,5}$ ]] && (( 10#$DESIRED_PORT >= 1 && 10#$DESIRED_PORT <= 65535 )) \
    || die "Invalid port: $DESIRED_PORT. Use a number from 1 to 65535."
  DESIRED_PORT=$(( 10#$DESIRED_PORT ))
  APP_PORT="$DESIRED_PORT"
  MAX_PORT=$(( DESIRED_PORT + 20 > 65535 ? 65535 : DESIRED_PORT + 20 ))

  while port_in_use "$APP_PORT" 2>/dev/null && ! port_owned_by_project "$APP_PORT" && (( APP_PORT < MAX_PORT )); do
    warn "Port ${APP_PORT} is in use, trying $(( APP_PORT + 1 ))..."
    APP_PORT=$(( APP_PORT + 1 ))
  done

  if port_in_use "$APP_PORT" 2>/dev/null && ! port_owned_by_project "$APP_PORT"; then
    die "No free port found in range ${DESIRED_PORT}–${MAX_PORT}. Free a port or set PIPESHUB_PORT."
  fi

  if (( APP_PORT != DESIRED_PORT )); then
    info "Port ${DESIRED_PORT} was in use. Using port ${APP_PORT} instead."
  else
    success "Port ${APP_PORT} is available."
  fi

  # ── 11. SECRET GENERATION ───────────────────────────────────────────────────
  header "Generating secrets"

  # Preserve any secrets that already exist in .env so that --reconfigure does
  # not rotate credentials for already-initialised database volumes.
  SECRET_KEY="$(get_existing_val SECRET_KEY "$(gen_secret 32)")"
  SECRET_KEY_PREVIOUS="$(existing_or_new SECRET_KEY_PREVIOUS "")"
  # SEC-D-05: a hardened install moves a weak key to SECRET_KEY_PREVIOUS (still read) and generates a new one.
  secure_secret_key "$PIPESHUB_HARDENED" || true
  # ADR-KEY-02 (SEC-D-03): the egress proxy's and the sandbox broker's own keys. They never hold SECRET_KEY.
  EGRESS_PROXY_COMPONENT_KEY="$(existing_or_new EGRESS_PROXY_COMPONENT_KEY "$(gen_secret 32)")"
  SANDBOX_BROKER_COMPONENT_KEY="$(existing_or_new SANDBOX_BROKER_COMPONENT_KEY "$(gen_secret 32)")"
  # The app's credential at the Docker API proxy (SEC-A-04), shared by the app and the proxy only, and held only in
  # docker mode: on the broker the proxy admits the app to nothing.
  if [[ "$SANDBOX_MODE" == docker ]]; then
    DOCKER_PROXY_TOKEN="$(existing_or_new DOCKER_PROXY_TOKEN "$(gen_secret 32)")"
  else
    DOCKER_PROXY_TOKEN=""
  fi
  # The sandbox broker's credential at the same proxy (R38IDENT-FU-1): the broker holds no Docker socket.
  DOCKER_PROXY_BROKER_TOKEN="$(existing_or_new DOCKER_PROXY_BROKER_TOKEN "$(gen_secret 32)")"
  # Kept across --reconfigure so a previous --rotate-signing-secrets id is not
  # dropped. A new rotate run overwrites it after the wizard writes .env.
  ROTATE_SIGNING_SECRETS="$(get_existing_val ROTATE_SIGNING_SECRETS "")"
  MONGO_USERNAME="$(get_existing_val MONGO_USERNAME "admin")"
  # MongoDB keeps its root user on its volume: there an empty password is left to ensure_mongo_root_user, which adds
  # the user and writes its password. A new one here would not match the volume.
  _mongo_pw_new="$(gen_secret 16)"
  volume_exists "${PROJECT_NAME}_mongodb_data" && _mongo_pw_new=""
  MONGO_PASSWORD="$(existing_or_new MONGO_PASSWORD "$_mongo_pw_new")"
  REDIS_PASSWORD="$(existing_or_new REDIS_PASSWORD "$(gen_secret 16)")"
  QDRANT_API_KEY="$(existing_or_new QDRANT_API_KEY "$(gen_secret 20)")"
  # Generated whatever the broker: Compose refuses to render without it (SEC-D-06), even with the Kafka profile off.
  KAFKA_PASSWORD="$(existing_or_new KAFKA_PASSWORD "$(gen_secret 24)")"
  # PostgreSQL profile (opt-in): kept across --reconfigure like the other credentials.
  PG_MAJOR="$(get_existing_val PG_MAJOR "18")"
  for _pg in ADMIN NODE CONNECTORS INDEXING QUERY KV JOBS MIGRATE BACKUP MONITOR; do
    _pw="$(gen_secret 16)"
    # The metrics login was set by hand before the installer wrote it, so an exported value may be what its role already holds.
    [[ "$_pg" == MONITOR ]] && _pw="${PG_MONITOR_EXPORTED:-$_pw}"
    printf -v "PG_${_pg}_PASSWORD" '%s' "$(get_existing_val "PG_${_pg}_PASSWORD" "$_pw")"
  done
  PG_MONITOR_PASSWORD="$(_unquote "$PG_MONITOR_PASSWORD")"
  # A saved '' or "" is no password: the quotes made it look set above.
  [[ -n "$PG_MONITOR_PASSWORD" ]] || PG_MONITOR_PASSWORD="${PG_MONITOR_EXPORTED:-$(gen_secret 16)}"

  # Optional MongoDB knobs from env.template. The wizard never asks about these,
  # but .env is rewritten in full below, so read back anything the operator set
  # by hand -- otherwise --reconfigure silently reverts their tuning and MongoDB
  # goes back to the defaults that made them set it in the first place.
  MONGO_GLIBC_TUNABLES="$(get_existing_val MONGO_GLIBC_TUNABLES "${MONGO_GLIBC_TUNABLES:-}")"
  MONGO_IMAGE_TAG="$(get_existing_val MONGO_IMAGE_TAG "${MONGO_IMAGE_TAG:-}")"
  MONGO_CACHE_GB="$(get_existing_val MONGO_CACHE_GB "${MONGO_CACHE_GB:-}")"
  MONGO_MEMORY_LIMIT="$(get_existing_val MONGO_MEMORY_LIMIT "${MONGO_MEMORY_LIMIT:-}")"
  MONGO_MEMORY_RESERVATION="$(get_existing_val MONGO_MEMORY_RESERVATION "${MONGO_MEMORY_RESERVATION:-}")"
  # Datastore memory sizing (docs/deployment/vector-db-sizing.md): an operator
  # lowers these on a small machine, so a rewrite must not put the defaults back.
  NEO4J_HEAP_INITIAL="$(get_existing_val NEO4J_HEAP_INITIAL "${NEO4J_HEAP_INITIAL:-}")"
  NEO4J_HEAP_MAX="$(get_existing_val NEO4J_HEAP_MAX "${NEO4J_HEAP_MAX:-}")"
  NEO4J_PAGECACHE="$(get_existing_val NEO4J_PAGECACHE "${NEO4J_PAGECACHE:-}")"
  NEO4J_MEMORY_LIMIT="$(get_existing_val NEO4J_MEMORY_LIMIT "${NEO4J_MEMORY_LIMIT:-}")"
  NEO4J_MEMORY_RESERVATION="$(get_existing_val NEO4J_MEMORY_RESERVATION "${NEO4J_MEMORY_RESERVATION:-}")"
  QDRANT_MEMORY_RESERVATION="$(get_existing_val QDRANT_MEMORY_RESERVATION "${QDRANT_MEMORY_RESERVATION:-}")"
  PG_MEMORY_LIMIT="$(get_existing_val PG_MEMORY_LIMIT "${PG_MEMORY_LIMIT:-}")"
  PG_SHARED_BUFFERS="$(get_existing_val PG_SHARED_BUFFERS "${PG_SHARED_BUFFERS:-}")"
  PG_EFFECTIVE_CACHE_SIZE="$(get_existing_val PG_EFFECTIVE_CACHE_SIZE "${PG_EFFECTIVE_CACHE_SIZE:-}")"
  PG_SHM="$(get_existing_val PG_SHM "${PG_SHM:-}")"
  # Qdrant's memory limit decides search speed once the index grows
  # (docs/deployment/vector-db-sizing.md); keep an operator's value.
  QDRANT_MEMORY_LIMIT="$(get_existing_val QDRANT_MEMORY_LIMIT "${QDRANT_MEMORY_LIMIT:-}")"
  # The Qdrant release that last opened the volume; upgrade_qdrant_storage steps from it.
  QDRANT_STORAGE_VERSION="$(get_existing_val QDRANT_STORAGE_VERSION "")"
  PIPESHUB_DATA_2X="$(get_existing_val PIPESHUB_DATA_2X "")"
  # The operator's word for an unmarked volume's release (read by the storage guard and upgrade_qdrant_storage).
  PIPESHUB_QDRANT_STORAGE_VERSION="$(get_existing_val PIPESHUB_QDRANT_STORAGE_VERSION "${PIPESHUB_QDRANT_STORAGE_VERSION:-}")"

  # Same for the private-address switch: dropping it on --reconfigure would let AI
  # model endpoints reach internal addresses again without anyone noticing.
  PIPESHUB_BLOCK_PRIVATE_ADDRESSES="$(get_existing_val PIPESHUB_BLOCK_PRIVATE_ADDRESSES "${PIPESHUB_BLOCK_PRIVATE_ADDRESSES:-}")"
  # And for the page-fetch proxy switch: dropping it would send pages the assistant reads
  # straight out again, past a proxy that still sees the model and search traffic.
  PIPESHUB_WEB_FETCH_VIA_PROXY="$(get_existing_val PIPESHUB_WEB_FETCH_VIA_PROXY "${PIPESHUB_WEB_FETCH_VIA_PROXY:-}")"

  # And every Private AI mode setting --ai-mode wrote or the admin set since: the mode and its switch, the model
  # server's URL, key, key file, group and size, and the embedder the stored vectors were indexed with (changing it
  # means re-indexing). Saved values only, so that changing the mode takes --ai-mode; apply_ai_mode applies it again.
  AI_MODE_ENV_LINES=""
  for _k in PIPESHUB_AI_MODE PIPESHUB_PRIVATE_AI_MODES PIPESHUB_LOCAL_LLM_URL LOCAL_LLM_API_KEY LOCAL_LLM_API_KEY_FILE \
            LOCAL_LLM_GID LOCAL_LLM_MODEL_FILE LOCAL_LLM_MODELS_DIR LOCAL_LLM_SLOTS LOCAL_LLM_CTX LOCAL_LLM_THREADS \
            LOCAL_LLM_MEMORY_LIMIT EMBEDDING_SERVER_RUNTIME EMBEDDING_SERVER_MAX_SEQ_LENGTH EMBEDDING_SERVER_RERANK_THREADS \
            EMBEDDING_SERVER_THREADS; do
    if _saved_env_has "$_k"; then
      AI_MODE_ENV_LINES="${AI_MODE_ENV_LINES}${_k}=$(get_existing_val "$_k" "")"$'\n'
    fi
  done
  [[ -n "$AI_MODE_ENV_LINES" ]] && AI_MODE_ENV_LINES="# ── Private AI mode (install.sh --ai-mode) ──"$'\n'"${AI_MODE_ENV_LINES}"

  # App container memory. An explicit APP_MEMORY_LIMIT always wins -- from the
  # environment for scripted installs, or from an existing .env so
  # --reconfigure never silently resizes a tuned deployment. Only a fresh
  # install with neither derives from what this machine actually has, so a
  # 32 GB host stops being held to the 10 GB default while a small one is not
  # over-committed into the OOM/thrash the governor then has to brake around.
  APP_MEMORY_LIMIT="$(env_unquoted APP_MEMORY_LIMIT "${APP_MEMORY_LIMIT:-}")"
  APP_MEMSWAP_LIMIT="$(env_unquoted APP_MEMSWAP_LIMIT "${APP_MEMSWAP_LIMIT:-}")"
  if [[ -z "$APP_MEMORY_LIMIT" ]]; then
    # The size leaves room for the local model's limit: one apply_ai_mode would refuse later is refused here, before
    # anything is written, so no app limit sized for it is saved.
    if [[ "$(local_llm_memory_mb)" != 0 ]]; then
      _llm_limit="$(launch_env_val LOCAL_LLM_MEMORY_LIMIT)"; _llm_model="$(launch_env_val LOCAL_LLM_MODEL_FILE)"
      check_local_llm_memory_limit "${_llm_limit:-12G}" "${_llm_model:-gemma-4-E4B_q4_0-it.gguf}"
    fi
    _derived_app_mem_mb="$(recommended_app_memory_mb)"
    if [[ -n "$_derived_app_mem_mb" ]] && (( _derived_app_mem_mb > 0 )); then
      APP_MEMORY_LIMIT="$(( _derived_app_mem_mb / 1024 ))G"
      _llm_mem_mb="$(local_llm_memory_mb)"
      info "Sizing app container memory: APP_MEMORY_LIMIT=${APP_MEMORY_LIMIT} (reserving $(( _SIBLING_MEMORY_RESERVE_MB / 1024 ))G for the datastores and OS$( (( _llm_mem_mb > 0 )) && printf ', and %sM for the local model' "$_llm_mem_mb")). Override by setting APP_MEMORY_LIMIT before running, or edit .env."
      info "The memory limits of all containers can add up to more than this machine has: each is a maximum, not memory set aside."
      if [[ -z "$APP_MEMSWAP_LIMIT" ]]; then
        APP_MEMSWAP_LIMIT="$(( (_derived_app_mem_mb + _APP_SWAP_HEADROOM_MB) / 1024 ))G"
      fi
    fi
  fi

  # The Docker socket's group as the Docker API proxy sees it (docker_socket_gid): the proxy joins that
  # group instead of running as root (SEC-D-02). It is read fresh on every run.
  DOCKER_GID="$(docker_socket_gid)"

  if [[ "$DATA_STORE" == "arangodb" ]]; then
    ARANGO_PASSWORD="$(get_existing_val ARANGO_PASSWORD "$(gen_secret 16)")"; NEO4J_PASSWORD=""
  else
    NEO4J_PASSWORD="$(get_existing_val NEO4J_PASSWORD "$(gen_secret 16)")";  ARANGO_PASSWORD=""
  fi
  store_user_credentials "$FLAG_STORE_USERS" "$MONGO_PASSWORD"

  success "Secrets ready (existing values preserved; new ones generated for any that were missing)."

  # ── 12. PUBLIC URL ──────────────────────────────────────────────────────────
  header "Public URL"

  printf "\n  ${BOLD}Public HTTPS URL${RESET} (optional — required for cloud / external deployments)\n\n"
  printf "  When hosting PipesHub on a server with a public domain name, set this to\n"
  printf "  your HTTPS URL (e.g. https://pipeshub.yourdomain.com). This enables:\n"
  printf "    • OAuth callbacks from Google, Microsoft, Slack, etc.\n"
  printf "    • Webhook notifications from external services\n"
  printf "    • Correct browser security (prevents white-screen on plain HTTP)\n\n"
  if [[ -n "$(saved_choice FRONTEND_PUBLIC_URL)" ]]; then
    printf "  Press Enter to keep the current one; to remove it, clear FRONTEND_PUBLIC_URL in .env.\n\n"
  else
    printf "  Leave blank for local / localhost-only access.\n\n"
  fi

  FRONTEND_PUBLIC_URL="${PIPESHUB_PUBLIC_URL:-}"
  if [[ -z "$FRONTEND_PUBLIC_URL" ]]; then
    prompt_input FRONTEND_PUBLIC_URL "Public HTTPS URL?" "$(saved_choice FRONTEND_PUBLIC_URL)"
  fi
  FRONTEND_PUBLIC_URL="${FRONTEND_PUBLIC_URL%/}"  # strip trailing slash
  require_https_url "$FRONTEND_PUBLIC_URL" "$(saved_choice FRONTEND_PUBLIC_URL)"

  if [[ -n "$FRONTEND_PUBLIC_URL" ]]; then
    success "Public URL: $FRONTEND_PUBLIC_URL"
  else
    info "No public URL set."
  fi
  if [[ "$PIPESHUB_HARDENED" == true ]]; then
    APP_BIND_ADDRESS="$(app_bind_address "${PIPESHUB_BIND_ADDRESS:-$(env_unquoted APP_BIND_ADDRESS)}" "$FRONTEND_PUBLIC_URL")"
  else
    # Compatibility: an explicit choice, else unset, which Compose publishes on every interface as before.
    APP_BIND_ADDRESS="${PIPESHUB_BIND_ADDRESS:-$(env_unquoted APP_BIND_ADDRESS)}"
  fi
  explain_bind_address "${APP_BIND_ADDRESS:-0.0.0.0}" "$APP_PORT" "$FRONTEND_PUBLIC_URL"
  # Values read without their quotes go back in a form `. .env` and Compose read the same (the source below restores them).
  for _k in APP_BIND_ADDRESS AGENT_HARNESS_WORKER_ENABLED APP_MEMORY_LIMIT APP_MEMSWAP_LIMIT PIPESHUB_IMAGE PIPESHUB_COMPOSE_OVERRIDES; do
    _v="$(env_line_value "$_k" "${!_k:-}")" || exit 1
    printf -v "$_k" '%s' "$_v"
  done

  # A rolling tag says its release only by the image's labels, so a new install pulls it before .env is written: refused
  # any later, the next run would take that .env for an install and go on.
  if [[ "$IMAGE_SOURCE" == prebuilt && ! "$IMAGE_TAG" =~ ^v?[0-9]+\.[0-9] ]] && { ! $ENV_EXISTS || $INSTALL_SEPARATE; }; then
    _new_image="${APP_IMAGE_REPO}:${IMAGE_TAG}"
    if may_pull; then
      info "Pulling ${_new_image} to see which release it is..."
      # A pull that fails is reported by the one before the start, which also says what to do.
      docker pull "$_new_image" || true
    fi
    refuse_1x "$IMAGE_TAG" "$_new_image" false
  fi

  # ── 13. WRITE .env ──────────────────────────────────────────────────────────
  header "Writing .env"

  # Backup existing .env before overwriting. The backup holds the same secrets,
  # so lock it down to owner-only too (don't rely on the caller's umask).
  if [[ -f "$ENV_FILE" ]]; then
    _backup="${ENV_FILE}.bak.$(date +%Y%m%d%H%M%S)"
    cp "$ENV_FILE" "$_backup"
    chmod 600 "$_backup" 2>/dev/null || true
    info "Backed up existing .env to $(basename "$_backup")"
  fi

  # The new file is put together beside .env and renamed over it once it is whole.
  _ENV_STAGE="$(mktemp "${ENV_FILE}.new.XXXXXX")" || die "Could not write beside ${ENV_FILE}. It was not changed."
  _AT_EXIT='rm -f "${_ENV_STAGE:?}" "${_ENV_STAGE:?}.kept"; release_upgrade_lock "$SCRIPT_DIR"'
  cat > "$_ENV_STAGE" <<ENVFILE
# ======================================================================
# PipesHub AI — generated by install.sh v${INSTALLER_VERSION} on $(date -u '+%Y-%m-%d %H:%M UTC')
# Edit this file to customise the deployment.
# DO NOT commit this file — it contains secrets.
# Re-run install.sh --reconfigure to regenerate.
# ======================================================================

# ── Deployment meta ─────────────────────────────────────────────────────────
DEPLOY_TYPE=${DEPLOY_TYPE}
IMAGE_TAG=${IMAGE_TAG}
# prebuilt = pull from Docker Hub | local = build from source (--build)
IMAGE_SOURCE=${IMAGE_SOURCE}
# Override sandbox image tag for local builds; leave blank to use compose default
SANDBOX_DOCKER_IMAGE=${SANDBOX_DOCKER_IMAGE}
# Eval skips the in-container Slack bot. Slim/full leave this false.
PIPESHUB_SKIP_SLACKBOT=$([ "${DEPLOY_TYPE}" = "eval" ] && echo true || echo false)

# ── Compose project (isolates volumes/network from other copies on this host) ─
COMPOSE_PROJECT_NAME=${PROJECT_NAME}

# ── Compose profiles (controls which optional containers start) ──────────────
# Values: graph-arango | graph-neo4j | kv-etcd | broker-kafka | sandbox  (comma-separated)
COMPOSE_PROFILES=${COMPOSE_PROFILES}

# ── Code execution ──────────────────────────────────────────────────────────
# broker: sandboxes run through the sandbox-broker container, the only one with
# the Docker socket (needs the sandbox profile). Blank: run_code off (eval).
# docker: the app creates sandboxes through the Docker API policy proxy, kept only until the broker is healthy.
SANDBOX_MODE=${SANDBOX_MODE}
# The Docker socket's group id; the Docker API proxy joins it and runs as uid 1000.
DOCKER_GID=${DOCKER_GID}
# The disk under Docker's volumes: the broker caps each sandbox's writes to it (SANDBOX_WRITE_MBPS, default 32 MiB/s).
SANDBOX_DATA_DEVICE=${SANDBOX_DATA_DEVICE}

# ── Core ─────────────────────────────────────────────────────────────────────
NODE_ENV=production
LOG_LEVEL=info
SECRET_KEY=${SECRET_KEY}
# Set only while SECRET_KEY is rotated (guides/runbooks.md "Rotating SECRET_KEY"): read, never written under.
SECRET_KEY_PREVIOUS=${SECRET_KEY_PREVIOUS}
# The egress proxy's and the sandbox broker's own keys (ADR-KEY-02): they hold these instead of SECRET_KEY.
EGRESS_PROXY_COMPONENT_KEY=${EGRESS_PROXY_COMPONENT_KEY}
SANDBOX_BROKER_COMPONENT_KEY=${SANDBOX_BROKER_COMPONENT_KEY}
# The Docker API proxy's caller credentials: the app's (SANDBOX_MODE=docker) and the sandbox broker's.
DOCKER_PROXY_TOKEN=${DOCKER_PROXY_TOKEN}
DOCKER_PROXY_BROKER_TOKEN=${DOCKER_PROXY_BROKER_TOKEN}
# One-shot id for ./install.sh --rotate-signing-secrets. Changing it rotates
# JWT/cookie signing secrets on next app start (logs everyone out).
ROTATE_SIGNING_SECRETS=${ROTATE_SIGNING_SECRETS}

# Public URL — HTTPS domain for cloud/external deployments (leave blank for localhost)
# Required for OAuth callbacks, webhook integrations, and browser security.
# Example: https://pipeshub.yourdomain.com
FRONTEND_PUBLIC_URL=${FRONTEND_PUBLIC_URL}

# Host port PipesHub is exposed on
APP_PORT=${APP_PORT}
# Host address the port is published on (SEC-D-08). 127.0.0.1: this machine only. 0.0.0.0 (or blank, the
# compatibility default): every interface, for an HTTPS proxy or load balancer on another machine (Docker's
# published ports bypass ufw and firewalld).
APP_BIND_ADDRESS=${APP_BIND_ADDRESS}

# ── Graph database ──────────────────────────────────────────────────────────
# DATA_STORE: "arangodb" or "neo4j"
DATA_STORE=${DATA_STORE}

# ArangoDB (active when DATA_STORE=arangodb)
ARANGO_DB_NAME=es
ARANGO_USERNAME=root
ARANGO_PASSWORD=${ARANGO_PASSWORD}
# The app's own login (no access to _system) and the fencer a move to PostgreSQL uses; arango-users creates both. Empty: the app
# signs in as root (an install from before them; ./install.sh --upgrade --store-users sets them).
ARANGO_APP_USERNAME=${ARANGO_APP_USERNAME}
ARANGO_APP_PASSWORD=${ARANGO_APP_PASSWORD}
ARANGO_FENCER_PASSWORD=${ARANGO_FENCER_PASSWORD}

# Neo4j (active when DATA_STORE=neo4j)
NEO4J_USERNAME=neo4j
NEO4J_PASSWORD=${NEO4J_PASSWORD}
# A login apart from the app's, for a move to PostgreSQL (neo4j-users creates pipeshub_migrator).
NEO4J_MIGRATOR_PASSWORD=${NEO4J_MIGRATOR_PASSWORD}
NEO4J_DATABASE=neo4j
# Neo4j memory. The heap, page cache and transaction memory are derived from NEO4J_MEMORY_LIMIT when
# Neo4j starts (at least 3977M). Set one of the three below only to pin it; the rest is derived from what
# remains. The initial heap must be no larger than the maximum.
$(optional_env_line NEO4J_HEAP_INITIAL "$NEO4J_HEAP_INITIAL" "")
$(optional_env_line NEO4J_HEAP_MAX "$NEO4J_HEAP_MAX" "")
$(optional_env_line NEO4J_PAGECACHE "$NEO4J_PAGECACHE" "")
$(optional_env_line NEO4J_MEMORY_LIMIT "$NEO4J_MEMORY_LIMIT" "4G")
$(optional_env_line NEO4J_MEMORY_RESERVATION "$NEO4J_MEMORY_RESERVATION" "2G")

# ── Key-value / config store ─────────────────────────────────────────────────
# "redis" (default, uses always-on Redis) | "etcd" (dedicated container)
KV_STORE_TYPE=${KV_STORE}

# ── Message broker ──────────────────────────────────────────────────────────
# "redis" (Redis Streams, default) | "kafka" (Kafka + Zookeeper)
MESSAGE_BROKER=${BROKER}
REDIS_STREAMS_MAXLEN=500000

# ── Redis ────────────────────────────────────────────────────────────────────
# Required (SEC-D-06): Redis starts only with it, and the app refuses a Redis that answers without one.
REDIS_PASSWORD=${REDIS_PASSWORD}

# ── Kafka (MESSAGE_BROKER=kafka) ─────────────────────────────────────────────
# The SCRAM-SHA-512 login kafka-init writes and every client uses (SEC-D-06). Generated even when Kafka is off.
KAFKA_PASSWORD=${KAFKA_PASSWORD}
# ── PostgreSQL (opt-in profile "postgres"; unused unless it is in COMPOSE_PROFILES) ──
# The major is pinned so --upgrade never swaps it under an existing data directory.
PG_MAJOR=${PG_MAJOR}
PG_ADMIN_PASSWORD=${PG_ADMIN_PASSWORD}
PG_NODE_PASSWORD=${PG_NODE_PASSWORD}
PG_CONNECTORS_PASSWORD=${PG_CONNECTORS_PASSWORD}
PG_INDEXING_PASSWORD=${PG_INDEXING_PASSWORD}
PG_QUERY_PASSWORD=${PG_QUERY_PASSWORD}
PG_KV_PASSWORD=${PG_KV_PASSWORD}
PG_JOBS_PASSWORD=${PG_JOBS_PASSWORD}
PG_MIGRATE_PASSWORD=${PG_MIGRATE_PASSWORD}
PG_BACKUP_PASSWORD=${PG_BACKUP_PASSWORD}
# The login of the postgres-metrics exporters (pg_monitor only, reads no data).
PG_MONITOR_PASSWORD='${PG_MONITOR_PASSWORD}'
# Server memory: the container limit, shared_buffers (about a quarter of the limit), effective_cache_size (unset: three quarters
# of the limit) and /dev/shm for parallel index builds.
$(optional_env_line PG_MEMORY_LIMIT "$PG_MEMORY_LIMIT" "4G")
$(optional_env_line PG_SHARED_BUFFERS "$PG_SHARED_BUFFERS" "1GB")
$(optional_env_line PG_EFFECTIVE_CACHE_SIZE "$PG_EFFECTIVE_CACHE_SIZE" "3GB")
$(optional_env_line PG_SHM "$PG_SHM" "1g")

# ── MongoDB ──────────────────────────────────────────────────────────────────
MONGO_USERNAME=${MONGO_USERNAME}
MONGO_PASSWORD=${MONGO_PASSWORD}
# The app's own login, readWrite on its database only; mongodb-users creates it. Empty: the app signs in as the administrator
# above (an install from before it; ./install.sh --upgrade --store-users sets it).
MONGO_APP_USERNAME=${MONGO_APP_USERNAME}
MONGO_APP_PASSWORD=${MONGO_APP_PASSWORD}
# If MongoDB crash-loops with a segfault (exit 139) on a newer host kernel, try
# the rseq tunable first so the supported MongoDB version can stay pinned.
$(optional_env_line MONGO_GLIBC_TUNABLES "$MONGO_GLIBC_TUNABLES" "glibc.pthread.rseq=1")
# Pin the MongoDB image. The value below is the tag compose already defaults to,
# so uncommenting it changes nothing on its own -- set an older tag here only to
# recover from a version-specific bug. MongoDB 8.x data is not readable by 7.x,
# so wipe the mongo volume before downgrading.
$(optional_env_line MONGO_IMAGE_TAG "$MONGO_IMAGE_TAG" "8.0.17")
# WiredTiger cache cap and container memory limit. Raise both together on
# larger or dedicated hosts; avoid dropping the cache below 1 GB.
$(optional_env_line MONGO_CACHE_GB "$MONGO_CACHE_GB" "1")
$(optional_env_line MONGO_MEMORY_LIMIT "$MONGO_MEMORY_LIMIT" "2G")
$(optional_env_line MONGO_MEMORY_RESERVATION "$MONGO_MEMORY_RESERVATION" "512M")

# App container memory ceiling and its combined memory+swap ceiling. Derived
# from this machine on a fresh install; set them yourself to pin. The governor
# sizes indexing/parsing concurrency from whatever APP_MEMORY_LIMIT allows, so
# raising it raises throughput until CPU becomes the bound. APP_MEMSWAP_LIMIT
# must stay >= APP_MEMORY_LIMIT.
$(optional_env_line APP_MEMORY_LIMIT "$APP_MEMORY_LIMIT" "10G")
$(optional_env_line APP_MEMSWAP_LIMIT "$APP_MEMSWAP_LIMIT" "16G")

# Set to true when organisations that don't trust each other share this deployment:
# AI model endpoints on private or internal addresses are then refused.
$(optional_env_line PIPESHUB_BLOCK_PRIVATE_ADDRESSES "$PIPESHUB_BLOCK_PRIVATE_ADDRESSES" "true")
# Set to true to send pages the assistant reads, and the Web and RSS connectors' fetches,
# through HTTP(S)_PROXY as well (see env.template).
$(optional_env_line PIPESHUB_WEB_FETCH_VIA_PROXY "$PIPESHUB_WEB_FETCH_VIA_PROXY" "true")

${AI_MODE_ENV_LINES}

# ── Qdrant ───────────────────────────────────────────────────────────────────
QDRANT_API_KEY=${QDRANT_API_KEY}
# Qdrant's container memory limit, also given to the app for the Services page
# warning. Search stays fast only while the index fits; size it from
# docs/deployment/vector-db-sizing.md.
$(optional_env_line QDRANT_MEMORY_LIMIT "$QDRANT_MEMORY_LIMIT" "6G")
$(optional_env_line QDRANT_MEMORY_RESERVATION "$QDRANT_MEMORY_RESERVATION" "2G")
# The Qdrant release that last opened its volume. install.sh keeps it; it decides which
# intermediate releases an upgrade walks through (Qdrant migrates one minor at a time).
$(optional_env_line QDRANT_STORAGE_VERSION "$QDRANT_STORAGE_VERSION" "1.20.2")
# Written when 2.x first starts on this data. It cannot go back to 1.x after that.
$(optional_env_line PIPESHUB_DATA_2X "$PIPESHUB_DATA_2X" "true")
# Only for a volume with collections and no record of its own: the release that last opened it, if not 1.15.
$(optional_env_line PIPESHUB_QDRANT_STORAGE_VERSION "$PIPESHUB_QDRANT_STORAGE_VERSION" "1.19.2")

# ── Indexing concurrency ─────────────────────────────────────────────────────
# Do not write MAX_CONCURRENT_* / EMBEDDING_*_CONCURRENCY here. Empty values
# crash Hub slim (int("")); omitting them lets slim use built-in defaults and
# lets new images size from CPU. Set an integer in .env only to cap.
# Governor tuning knobs stay empty: each is derived from the container's
# own CPU/memory limits unless pinned.
INDEXING_SPLIT_LEASE_POOLS=
GOVERNOR_HEAVY_PARSE_SLOTS_PER_CPU=
GOVERNOR_LIGHT_PARSE_SLOTS_PER_CPU=
GOVERNOR_LIGHT_PARSE_MAX=
GOVERNOR_INDEX_HEADROOM=
GOVERNOR_INDEX_MAX=
GOVERNOR_INDEX_HEAVY_WORKING_SET_GB=
GOVERNOR_INDEX_LIGHT_WORKING_SET_GB=
GOVERNOR_HEAVY_PARSE_WORKING_SET_GB=
# Uncomment to pin the query worker count. Left unset so WEB_CONCURRENCY,
# which uvicorn honours by default, still applies if you use it.
# QUERY_UVICORN_WORKERS=1

INDEXING_UVICORN_WORKERS=1
PARSING_UVICORN_WORKERS=1
DOCLING_UVICORN_WORKERS=1
LOCAL_DOCLING_PARSE_WORKERS=1
PDF_OCR_DETECTION_WORKERS=1

# Query-service runtime tuning. These defaults reproduce current behaviour.
# PIPESHUB_AGENT_TRANSPORT: langchain (default) | direct
PIPESHUB_AGENT_TRANSPORT=langchain
# Accessible-records cache is ON unless set to a disabled value; leave blank to keep it on.
PIPESHUB_ACCESSIBLE_RECORDS_CACHE=
PIPESHUB_ACCESSIBLE_RECORDS_CACHE_TTL=300
# 0 disables the signed-URL cache. Keep well under the 3600s signing lifetime.
PIPESHUB_SIGNED_URL_CACHE_SECONDS=0
# Most characters one agent turn may stream (text, reasoning and tool-call
# arguments together) before it is stopped as a runaway. Blank keeps the
# built-in 1000000; 0 removes the limit.
PIPESHUB_AGENT_MAX_TURN_OUTPUT_CHARS=
# Model turns one agent chat may take before it answers (deep research has its
# own cap). Blank keeps the built-in 15 and 30; at most 200.
PIPESHUB_AGENT_MAX_TURNS=
PIPESHUB_AGENT_MAX_TURNS_DEEP_RESEARCH=

# ── Agent harness ────────────────────────────────────────────────────────────
# The agent harness (Beta) and its switch (ADR-OPS-06), on by default: true starts the worker and its gateways,
# idle until an org admin turns on Agent harness in Labs (off by default). false: no harness process, route, Labs
# flag or UI, and the install runs as a release without it.
AGENT_HARNESS_WORKER_ENABLED=${AGENT_HARNESS_WORKER_ENABLED}
$(engines_env_block "$ENGINES_ENV_BLOCK")

# ── Security profile ─────────────────────────────────────────────────────────
# ADR-OPS-07. true: the hardened defaults (stores require credentials, a weak SECRET_KEY is refused, the CSP is
# enforced, refresh tokens rotate, ...). false: the behaviour of a release without them, for an upgraded install;
# set true and run ./install.sh --upgrade to adopt them (guides/HARNESS-OFF.md lists each behaviour).
PIPESHUB_HARDENED=${PIPESHUB_HARDENED}

# ── ML performance ───────────────────────────────────────────────────────────
# Caps PyTorch / OpenBLAS / MKL thread fan-out per operation.
OMP_NUM_THREADS=2

# ── Logging ──────────────────────────────────────────────────────────────────
LOG_MAX_SIZE=20m
LOG_MAX_FILE=15

# ── Optional integrations ────────────────────────────────────────────────────
SLACK_SIGNING_SECRET=
BOT_TOKEN=
AWS_ACCESS_KEY_ID=
AWS_SECRET_ACCESS_KEY=
AWS_DEFAULT_REGION=
OPIK_API_KEY=
OPIK_WORKSPACE=
ENVFILE

  # Restrict to owner read/write — .env holds database passwords and the app
  # secret key in plain text. Guarantee this regardless of the caller's umask
  # (a permissive umask would otherwise leave it world-readable).

  if [[ -n "${PIPESHUB_IMAGE:-}" ]]; then
    printf 'PIPESHUB_IMAGE=%s\n' "$PIPESHUB_IMAGE" >> "$_ENV_STAGE"
  fi
  if [[ -n "${PIPESHUB_MIGRATE_IMAGE:-}" ]]; then
    printf 'PIPESHUB_MIGRATE_IMAGE=%s\n' "$PIPESHUB_MIGRATE_IMAGE" >> "$_ENV_STAGE"
  fi
  if [[ -n "${PIPESHUB_COMPOSE_OVERRIDES:-}" ]]; then
    printf 'PIPESHUB_COMPOSE_OVERRIDES=%s\n' "$PIPESHUB_COMPOSE_OVERRIDES" >> "$_ENV_STAGE"
  fi
  _own_lines="$(LC_ALL=C grep -c '' "$_ENV_STAGE")" # what follows is the operator's text
  if [[ -n "${PIPESHUB_ENV_EXTRA:-}" ]]; then
    [[ -f "$PIPESHUB_ENV_EXTRA" ]] || die "PIPESHUB_ENV_EXTRA: $PIPESHUB_ENV_EXTRA not found"
    # A key the installer already wrote would appear twice and be read back wrong.
    while IFS= read -r _extra_line; do
      _extra_key="${_extra_line%%=*}"
      [[ "$_extra_line" == *=* && "$_extra_key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
      if LC_ALL=C grep -qE "^${_extra_key}=" "$_ENV_STAGE"; then
        die "PIPESHUB_ENV_EXTRA sets ${_extra_key}, which the installer already writes; remove it from $PIPESHUB_ENV_EXTRA"
      fi
    done < "$PIPESHUB_ENV_EXTRA"
    { printf '\n# From %s\n' "$PIPESHUB_ENV_EXTRA"; cat "$PIPESHUB_ENV_EXTRA"; } >> "$_ENV_STAGE"
  fi
  # Keys added to the old .env by hand (SEARXNG_SECRET, CRAWL4AI_API_TOKEN, ...) are not in the template above: carry
  # them over, last value wins. After PIPESHUB_ENV_EXTRA, so a key set there is already in the new .env and wins.
  if [[ -n "${_backup:-}" ]]; then
    _carried="" _replaced="" _saved=""
    # A multi-line value of the old .env has a quote, so it is refused below; the lines inside it are not keys.
    _old_lines="$(env_assignments "$_backup")"
    _new_lines="$(env_assignments "$_ENV_STAGE")"
    _extra_lines=""; [[ -z "${PIPESHUB_ENV_EXTRA:-}" ]] || _extra_lines="$(env_assignments "$PIPESHUB_ENV_EXTRA")"
    _old_type="$(env_unquoted DEPLOY_TYPE)"
    for _old_key in $(printf '%s\n' "$_old_lines" | LC_ALL=C grep -oE '^[A-Za-z_][A-Za-z0-9_]*=' | LC_ALL=C tr -d = | LC_ALL=C awk '!seen[$0]++'); do
      [[ " ${INSTALLER_OWNED_ENV_KEYS[*]} " != *" ${_old_key} "* ]] || continue
      ! LC_ALL=C grep -qE "^${_old_key}=" <<<"$_extra_lines" || continue
      _saved_first=""; [[ " ${SAVED_FIRST_ENV_KEYS[*]} " != *" ${_old_key} "* ]] || _saved_first=1
      case "$_old_key" in
        # An external Neo4j's login and database do not exist in the bundled one, which this run goes back to.
        NEO4J_USERNAME|NEO4J_DATABASE)
          if ! external_store_override neo4j && [[ "$(env_unquoted PIPESHUB_COMPOSE_OVERRIDES)" == *docker-compose.external-neo4j.yml* ]]; then
            [[ "$(env_unquoted "$_old_key")" == neo4j ]] || warn "${_old_key} is neo4j again, as docker-compose.external-neo4j.yml is no longer used; the old value is in $(basename "$_backup")."
            continue
          fi ;;
        # Decided by the deployment type, so the saved value counts only while that stays.
        PIPESHUB_SKIP_SLACKBOT) [[ "$_old_type" != "$DEPLOY_TYPE" ]] || _saved_first=1 ;;
      esac
      if [[ -z "$_saved_first" ]]; then
        ! LC_ALL=C grep -qE "^${_old_key}=" <<<"$_new_lines" && ! LC_ALL=C grep -qE "^# ${_old_key}=" "$_ENV_STAGE" || continue
      fi
      # A name this shell already holds (PATH, UID, the installer's own FLAG_* and settings, ...): the summary sources
      # the new .env, so the old value would replace the installer's, or stop it for a readonly name.
      # Not the setup token: the saved one wins over an exported one (setup_token), so it is carried whatever the shell holds.
      # Nor the settings of the template: the summary reads those lines from the new .env in any case.
      if [[ "$_old_key" != PIPESHUB_SETUP_TOKEN && -z "$_saved_first" ]] && declare -p "$_old_key" >/dev/null 2>&1; then
        warn "${_old_key} was not carried over to the new .env (the installer uses that name itself); copy it from $(basename "$_backup") by hand if you need it."
        continue
      fi
      _old_val="$(printf '%s\n' "$_old_lines" | LC_ALL=C grep -E "^${_old_key}=" | LC_ALL=C tail -1 | LC_ALL=C cut -d= -f2-)"
      if ! _old_val="$(sourceable_env_value "$_old_val")"; then
        # Never print the value: these are secrets.
        warn "${_old_key} was not carried over to the new .env (its value has a quote, \$, backtick, comment or trailing backslash); copy it from $(basename "$_backup") by hand."
        continue
      fi
      [[ -n "$_old_val" ]] && [[ -z "$_saved_first" || "$_old_val" != "''" ]] || continue
      # The template's own value: its line stays where it is explained.
      [[ -z "$_saved_first" ]] || ! LC_ALL=C grep -qxF -- "${_old_key}=${_old_val}" <<<"$_new_lines" || continue
      case "$_old_key" in
        # Kept, as they may have been added to the bundled Neo4j, but named: the external one may have gone in an earlier run.
        NEO4J_USERNAME|NEO4J_DATABASE)
          if [[ "$DATA_STORE" == neo4j && "$(env_unquoted "$_old_key")" != neo4j ]] && ! external_store_override neo4j; then
            warn "${_old_key} was kept and is not neo4j, the only one that the bundled Neo4j starts with. If the app cannot use that database, set ${_old_key} to neo4j in .env."
          fi ;;
        PIPESHUB_SKIP_SLACKBOT)
          [[ "$(env_unquoted PIPESHUB_SKIP_SLACKBOT)" != true ]] || info "The Slack bot stays off (PIPESHUB_SKIP_SLACKBOT=true in .env)." ;;
      esac
      if [[ -n "$_saved_first" ]]; then
        _replaced+="|${_old_key}"; _saved+="${_old_key}=${_old_val}"$'\n'
      else
        _carried+="${_old_key}=${_old_val}"$'\n'
      fi
    done
    # The template's own lines go, so that each setting stands in .env once. The saved ones come before the operator's
    # text, whose lines may refer to them.
    if [[ -n "$_replaced" ]]; then
      (umask 077; { head -n "$_own_lines" "$_ENV_STAGE" | LC_ALL=C grep -vE "^(# )?(${_replaced#|})=" \
        && printf '\n# Settings kept from the previous .env\n%s' "$_saved" \
        && LC_ALL=C sed "1,${_own_lines}d" "$_ENV_STAGE"; } >"$_ENV_STAGE.kept") 2>/dev/null \
        && mv -f "$_ENV_STAGE.kept" "$_ENV_STAGE" \
        || die "Could not write beside ${ENV_FILE} (is the disk full?). It was not changed."
    fi
    # These are secrets too: written by a subshell, as in persist_env_var.
    [[ -z "$_carried" ]] || (printf '\n# Kept from the previous .env\n%s' "$_carried") >>"$_ENV_STAGE" 2>/dev/null \
      || die "Could not write beside ${ENV_FILE} (is the disk full?). It was not changed."
  fi

  write_env_file "$ENV_FILE" <"$_ENV_STAGE" || die "Could not write ${ENV_FILE} (is the disk full?). It was not changed."
  rm -f "${_ENV_STAGE:?}"
  _AT_EXIT='release_upgrade_lock "$SCRIPT_DIR"'

  success ".env written to $ENV_FILE (permissions: owner read/write only)"

fi  # end wizard

# Reused .env files from older installs may still be 644. Always lock them
# before we print secrets in the summary or start containers.
if [[ -f "$ENV_FILE" ]] && ! chmod 600 "$ENV_FILE"; then
  die "Could not restrict permissions on $ENV_FILE"
fi

# ADR-OPS-07: a reused .env's security profile, decided before this run writes anything to it (the heal below writes the
# marks security_profile_choice reads), so a refusal here leaves .env and the running services as they were.
if ${SKIP_WIZARD:-false}; then
  _profile="$(security_profile_choice true)"
  if $FLAG_UPGRADE && [[ "$_profile" == false ]] && offer_hardened_profile; then _profile=true; fi
  if [[ "$_profile" == true ]]; then
    case "$(mongo_root_user_state)" in
      user)
        mongo_auth_enforced true && die "MongoDB already has a user '$(env_unquoted MONGO_USERNAME admin)' but MONGO_PASSWORD in ${ENV_FILE} is empty, and the hardened profile needs it. Nothing was changed. Set that user's password as MONGO_PASSWORD (or PIPESHUB_HARDENED=false) and run ./install.sh --upgrade again."
        warn "MongoDB already has a user but MONGO_PASSWORD in ${ENV_FILE} is empty: STORE_AUTH_CHECK=warn starts it without"
        warn "authentication. Set that user's password as MONGO_PASSWORD to require a login." ;;
      unreadable)
        mongo_auth_enforced true && die "Could not read the MongoDB volume ${PROJECT_NAME}_mongodb_data to check for its root user, which the hardened profile needs before it adds one. Nothing was changed. Check that Docker can start the MongoDB image (docker compose logs mongodb), then run ./install.sh --upgrade again."
        warn "Could not read the MongoDB volume ${PROJECT_NAME}_mongodb_data to check for its root user; STORE_AUTH_CHECK=warn"
        warn "lets MongoDB start without authentication. Run ./install.sh --upgrade again to add the user." ;;
      unchecked) info "MongoDB's root user is checked when PipesHub is launched (--print-env-only starts no container)." ;;
    esac
  fi
fi

# Keep .env and -p in sync so later --stop / --uninstall only tear down this copy.
persist_env_var "COMPOSE_PROJECT_NAME" "$PROJECT_NAME"
setup_token ensure
# A .env written before the metrics login existed (reused, or --upgrade) gets its password once: the exported one, if any, as
# pg-roles.sh may have created the role with it; else a new one. A value already in .env is kept. Single-quoted, as in the writer
# above: bash, which reads .env back, expands a leading ~ (an allowed character), and Compose reads quotes as literal.
[[ -n "$(env_unquoted PG_MONITOR_PASSWORD)" ]] || persist_env_var PG_MONITOR_PASSWORD "'${PG_MONITOR_EXPORTED:-$(gen_secret 16)}'"
# Written here, not in the wizard's .env, so that --reconfigure (which rewrites .env) and a reused .env both keep the choice.
[[ -z "$PG_METRICS_CHOICE" ]] || persist_env_var PIPESHUB_PG_METRICS "$PG_METRICS_CHOICE"
if [[ -n "$REPO_MAX_MB_ASKED" ]]; then
  persist_env_var HARNESS_REPO_MAX_MB "$REPO_MAX_MB_ASKED"
  export HARNESS_REPO_MAX_MB="$REPO_MAX_MB_ASKED"
fi
[[ -z "$OTEL_CHOICE" ]] || persist_env_var OTEL_COLLECTOR_ENABLED "$OTEL_CHOICE"

# ==============================================================================
# 14. DEPLOYMENT SUMMARY
# ==============================================================================
header "Deployment summary"

# PROJECT_NAME is this script's: a line of that name in .env must not change the -p the launch uses (.env records it
# as COMPOSE_PROJECT_NAME, persisted above), so it is put back after the source below.
_project_name="$PROJECT_NAME"
# Source .env so all variables are available for display (and for launch)
load_env_file "$ENV_FILE"
export_requested_image_source
PROJECT_NAME="$_project_name"

# Docker requires memswap_limit >= memory (or -1 for unlimited swap); if a user
# raises APP_MEMORY_LIMIT without also raising APP_MEMSWAP_LIMIT, that would
# otherwise only surface as a cryptic Docker error at container start. Only
# checked for sizes _parse_mem_mb reads — anything else (e.g. -1) is left to
# Docker's own validation.
_app_mem_mb="$(_parse_mem_mb "${APP_MEMORY_LIMIT:-10G}")" || _app_mem_mb=""
_app_memswap_mb="$(_parse_mem_mb "${APP_MEMSWAP_LIMIT:-16G}")" || _app_memswap_mb=""
# 0 is Docker's "not set" (no swap limit of its own): only a positive swap limit is compared.
if [[ -n "$_app_mem_mb" && -n "$_app_memswap_mb" ]] && (( _app_memswap_mb != 0 && _app_memswap_mb < _app_mem_mb )); then
  die "APP_MEMSWAP_LIMIT (${APP_MEMSWAP_LIMIT:-16G}) must be >= APP_MEMORY_LIMIT (${APP_MEMORY_LIMIT:-10G}). Raise APP_MEMSWAP_LIMIT in .env (or raise both together) before launching."
fi
# Resolve APP_PORT from .env when wizard was skipped (upgrade / reuse)
APP_PORT="${APP_PORT:-3000}"

# An .env from before SEC-D-06 / ADR-KEY-02 may lack a credential the hardened profile requires.
if ${SKIP_WIZARD:-false}; then
  # ADR-OPS-07: decided above, before this run wrote to .env; always written down, so an upgraded install says which
  # profile it runs.
  if [[ "$(get_existing_val PIPESHUB_HARDENED "")" != "$_profile" ]]; then
    persist_env_var PIPESHUB_HARDENED "$_profile"
    info "Security profile: PIPESHUB_HARDENED=${_profile} written to ${ENV_FILE}."
  fi
  PIPESHUB_HARDENED="$_profile"
  explain_security_profile "$PIPESHUB_HARDENED"
  SECRET_KEY_PREVIOUS="$(env_unquoted SECRET_KEY_PREVIOUS)"
  if secure_secret_key "$PIPESHUB_HARDENED"; then
    persist_env_var SECRET_KEY_PREVIOUS "$SECRET_KEY_PREVIOUS"
    persist_env_var SECRET_KEY "$SECRET_KEY"
  fi
  # Read fresh on every run (an .env from before it has none: the proxy could not open the socket).
  _docker_gid="$(docker_socket_gid)"
  if [[ "$(get_existing_val DOCKER_GID "")" != "$_docker_gid" ]]; then
    DOCKER_GID="$_docker_gid"
    persist_env_var DOCKER_GID "$DOCKER_GID"
  fi
  # A reused .env that names the switch is left as it is unless PIPESHUB_AGENT_HARNESS says otherwise.
  _harness_switch="$(agent_harness_switch)"
  if [[ "$(get_existing_val AGENT_HARNESS_WORKER_ENABLED "")" != "$_harness_switch" ]]; then
    AGENT_HARNESS_WORKER_ENABLED="$_harness_switch"
    _v="$(env_line_value AGENT_HARNESS_WORKER_ENABLED "$AGENT_HARNESS_WORKER_ENABLED")" || exit 1
    persist_env_var AGENT_HARNESS_WORKER_ENABLED "$_v"
    info "Agent harness: AGENT_HARNESS_WORKER_ENABLED=${AGENT_HARNESS_WORKER_ENABLED} written to ${ENV_FILE}."
  fi
  heal_regenerable_credentials
  # An .env from before SEC-D-08 has no bind address; that install published the port on every interface, and keeps
  # doing so under the compatibility profile (Compose reads unset as 0.0.0.0). A hardened install applies the rule a
  # fresh install follows, writes it down, and says what changed and how to open it again.
  if [[ -z "${APP_BIND_ADDRESS:-}" && "$PIPESHUB_HARDENED" != true ]]; then
    if [[ -n "${PIPESHUB_BIND_ADDRESS:-}" ]]; then
      APP_BIND_ADDRESS="$PIPESHUB_BIND_ADDRESS"
      persist_env_var APP_BIND_ADDRESS "$APP_BIND_ADDRESS"
    fi
    explain_bind_address "${APP_BIND_ADDRESS:-0.0.0.0}" "$APP_PORT" "${FRONTEND_PUBLIC_URL:-}"
  elif [[ -z "${APP_BIND_ADDRESS:-}" ]]; then
    # It published on every interface, and a public URL set in the admin UI is not in .env: moving it to 127.0.0.1
    # could cut off the people who reach it by address, so it stays as it was, now written down.
    APP_BIND_ADDRESS="${PIPESHUB_BIND_ADDRESS:-0.0.0.0}"
    persist_env_var APP_BIND_ADDRESS "$APP_BIND_ADDRESS"
    [[ "$APP_BIND_ADDRESS" == 0.0.0.0 ]] && _bind_kept=true
    explain_bind_address "$APP_BIND_ADDRESS" "$APP_PORT" "${FRONTEND_PUBLIC_URL:-}"
  fi
fi
HEALTH_URL="http://localhost:${APP_PORT}/api/v1/health/services"

repair_graph_store

# After the DATA_STORE repair above, which picks the graph store whose logins these are.
if ${SKIP_WIZARD:-false}; then
  store_user_credentials "$FLAG_STORE_USERS" "$(env_unquoted MONGO_PASSWORD)"
  _added=""
  for _k in "${STORE_USER_ENV_KEYS[@]}"; do
    _saved="$(get_existing_val "$_k" "")"
    [[ -n "${!_k}" && "$_saved" != "${!_k}" ]] || continue
    persist_env_var "$_k" "${!_k}"
    [[ "$_k" != *_PASSWORD || -n "$(_unquote "$_saved")" ]] || _added+=" $_k"   # a saved one put in quotes is not new
  done
  # .env keeps the saved form; Compose prefers the exported value to --env-file's, so it gets the one Compose would read from
  # .env, as sourcing .env gives it: quotes removed, a variable reference expanded unquoted and in double quotes, none in single.
  for _k in "${STORE_USER_ENV_KEYS[@]}"; do
    printf -v "$_k" '%s' "$(load_env_file "$ENV_FILE"; printf '%s' "${!_k-}")"; export "${_k?}"
  done
  [[ -z "$_added" ]] || info "Generated${_added} in ${ENV_FILE}: the stores' own logins are written at this start."
  [[ -n "$MONGO_APP_PASSWORD" || -n "${MONGO_URI:-}" ]] || \
    info "The app signs in to its stores as their administrator; ./install.sh --upgrade --store-users gives it logins of its own."
fi

# Code execution (D1): an .env from before the sandbox broker has no
# SANDBOX_MODE, which then meant docker with the socket in the app container.
# The harness switch's default does not move an install: only this run's request does (agent_harness_requested).
APP_IMAGE_CAPABILITIES="$(app_image_capabilities)"
_image_runs_broker=false
image_can sandbox-broker "$APP_IMAGE_CAPABILITIES" && _image_runs_broker=true
if no_broker_override; then
  _image_runs_broker=false
  if [[ "${SANDBOX_MODE-__unset__}" == broker ]]; then SANDBOX_MODE=docker; fi
fi
SANDBOX_PLAN="$(sandbox_plan "${DEPLOY_TYPE:-}" "${SANDBOX_MODE-__unset__}" "${PIPESHUB_HARDENED:-false}" \
  "$(agent_harness_requested)" "$_image_runs_broker")"
if [[ "$_image_runs_broker" != true ]] && ! no_broker_override; then
  case "${SANDBOX_MODE-__unset__}" in
    broker) warn "${APP_IMAGE_REPO}:${IMAGE_TAG:-latest} cannot run the sandbox broker that SANDBOX_MODE=broker names: code execution will not work until the image is upgraded." ;;
    *) [[ "$SANDBOX_PLAN" == docker ]] && info "${APP_IMAGE_REPO}:${IMAGE_TAG:-latest} predates the sandbox broker: code execution stays on SANDBOX_MODE=docker." ;;
  esac
fi
case "$SANDBOX_PLAN" in
  disabled)
    if [[ -n "${SANDBOX_MODE-__unset__}" ]]; then
      SANDBOX_MODE=""
      persist_env_var SANDBOX_MODE ""
    fi
    ;;
  # Not persisted until the broker is healthy (migrate_sandbox_to_broker).
  migrate) SANDBOX_MODE=docker ;;
  # Compatibility: the app keeps creating sandboxes through the Docker API proxy, written down so it is visible.
  docker)
    SANDBOX_MODE=docker
    [[ "$(get_existing_val SANDBOX_MODE "")" == docker ]] || persist_env_var SANDBOX_MODE docker
    if [[ "${AGENT_HARNESS_WORKER_ENABLED:-true}" == true && "$_image_runs_broker" == true ]]; then
      info "Coding engines need the sandbox broker; this install keeps SANDBOX_MODE=docker. To move to the broker, run"
      info "  PIPESHUB_AGENT_HARNESS=on ./install.sh --upgrade   (or PIPESHUB_HARDENED=true ./install.sh --upgrade)"
      info "  or ./install.sh --enable-engines, which also turns the engines on."
    fi
    ;;
esac
case "$SANDBOX_PLAN" in
  docker|migrate) sync_docker_proxy_app_token docker ;;
  broker|disabled) sync_docker_proxy_app_token "${SANDBOX_MODE:-}" ;;
esac

# No broker, no engines (engines_unsupported_reason): an install moved onto such files stops saying they are on.
if no_broker_override && engines_on_at_restart; then
  engines_set_env HARNESS_ENGINE_RUNS false
  engines_set_env PIPESHUB_ENGINES off
  warn "Coding engines are off: they need the sandbox broker, which cannot run with these Compose files."
fi

# --upgrade --disable-engines; --enable-engines writes its keys once the engine images are ready (launch below), and an
# upgrade without either writes nothing here.
if $FLAG_UPGRADE && $FLAG_DISABLE_ENGINES && engines_on_at_restart; then
  engines_set_env HARNESS_ENGINE_RUNS false
  engines_set_env PIPESHUB_ENGINES off
fi

# Byte size in Neo4j's setting syntax (plain bytes, or k/m/g/t with an optional
# B or iB suffix, any case; all binary) -> bytes. Returns 1 if not recognised.
_parse_neo4j_bytes() {
  local v n unit
  # tr, not ${1,,}: the installer supports bash 3.2 (macOS), which lacks it.
  v="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')"
  [[ "$v" =~ ^([0-9]+)([kmgt]?)(ib|b)?$ ]] || return 1
  # 10#: a leading zero (010G) would otherwise be read as octal.
  n=$(( 10#${BASH_REMATCH[1]} )); unit="${BASH_REMATCH[2]}"
  case "$unit" in
    k) n=$(( n * 1024 )) ;;
    m) n=$(( n * 1024 ** 2 )) ;;
    g) n=$(( n * 1024 ** 3 )) ;;
    t) n=$(( n * 1024 ** 4 )) ;;
  esac
  echo "$n"
}

# ARANGO_MEMORY_LIMIT used to size the ArangoDB container. The limit and the memory ArangoDB reports (ARANGODB_OVERRIDE_DETECTED_TOTAL_MEMORY, which
# reads whole numbers only: 4.5G stops it) are now one literal in docker-compose.yml, so the variable is no longer read. Say so instead of ignoring it.
if [[ -n "${ARANGO_MEMORY_LIMIT_WAS:-}" ]]; then
  warn "ARANGO_MEMORY_LIMIT in .env is no longer read: ArangoDB's container limit and the memory it reports are fixed at 4G in docker-compose.yml. To change them, edit the arango service's memory limit and ARANGODB_OVERRIDE_DETECTED_TOTAL_MEMORY together there."
fi

# The JVM refuses to start when the initial heap exceeds the maximum, and Neo4j
# would then restart in a loop with only a JVM error in its log. Only Neo4j
# reads these settings, so an ArangoDB deployment is not held to them.
if [[ "$DATA_STORE" == "neo4j" ]]; then
  # Only when the operator set BOTH: an unset one is derived by the wrapper from the container's limit (and the wrapper refuses an
  # initial heap above the derived maximum itself), so there is no default to compare an initial heap with.
  if [[ -n "${NEO4J_HEAP_INITIAL:-}" && -n "${NEO4J_HEAP_MAX:-}" ]]; then
    _neo4j_heap_init="$(_parse_neo4j_bytes "$NEO4J_HEAP_INITIAL")" || _neo4j_heap_init=""
    _neo4j_heap_max="$(_parse_neo4j_bytes "$NEO4J_HEAP_MAX")" || _neo4j_heap_max=""
    if [[ -z "$_neo4j_heap_init" || -z "$_neo4j_heap_max" ]]; then
      warn "Could not read NEO4J_HEAP_INITIAL ($NEO4J_HEAP_INITIAL) or NEO4J_HEAP_MAX ($NEO4J_HEAP_MAX) as a size; not checking that the initial heap fits the maximum."
    elif (( _neo4j_heap_init > _neo4j_heap_max )); then
      die "NEO4J_HEAP_INITIAL ($NEO4J_HEAP_INITIAL) must be <= NEO4J_HEAP_MAX ($NEO4J_HEAP_MAX). Lower NEO4J_HEAP_INITIAL (or raise NEO4J_HEAP_MAX) in .env before launching."
    fi
  fi
fi

_ai_mode_env_existed="$ENV_EXISTS"
${INSTALL_SEPARATE:-false} && _ai_mode_env_existed=false
apply_ai_mode "$_ai_mode_env_existed"
# Repair COMPOSE_PROFILES if it disagrees with the configured services. Without
# this, reusing an .env written by an older installer (or hand-edited) can start
# the app while leaving its graph DB / broker container down, so the health
# check can never pass. Derive the correct set, fix it in memory, and persist it.
etcd_copy_state
_EXPECTED_PROFILES="$(derive_compose_profiles)"
if [[ "${COMPOSE_PROFILES:-}" != "$_EXPECTED_PROFILES" ]]; then
  warn "COMPOSE_PROFILES in .env ('${COMPOSE_PROFILES:-}') does not match the configured services"
  warn "  (DATA_STORE=${DATA_STORE:-unset}, MESSAGE_BROKER=${MESSAGE_BROKER:-unset}, KV_STORE_TYPE=${KV_STORE_TYPE:-unset})."
  warn "Repairing to '${_EXPECTED_PROFILES:-(none)}' so the required containers start."
  COMPOSE_PROFILES="$_EXPECTED_PROFILES"
  persist_env_var "COMPOSE_PROFILES" "$COMPOSE_PROFILES"
fi

# The exporters are on by default now, so a host port another program (or a second copy of PipesHub) holds must not stop the start:
# move to the next free one and save it. A port saved in .env, or held by this project, is kept.
if [[ ",${COMPOSE_PROFILES:-}," == *",postgres-metrics,"* ]] && ! $FLAG_PRINT_ENV_ONLY; then
  # pg-backup's metrics port is left to it even while free (it may not be started yet).
  _ep_skip="${PG_BACKUP_EXPORTER_PORT:-$(env_unquoted PG_BACKUP_EXPORTER_PORT 9188)}"
  _ep_taken() { [[ "$1" == "$_ep_skip" ]] || { port_in_use "$1" 2>/dev/null && ! port_owned_by_project "$1"; }; }
  for _ep in PG_EXPORTER_PORT:9187 PGBOUNCER_EXPORTER_PORT:9127; do
    _ep_name="${_ep%%:*}"; _ep_port="${_ep#*:}"
    [[ -z "${!_ep_name:-}" && -z "$(env_unquoted "$_ep_name")" ]] || continue
    _ep_max=$(( _ep_port + 20 ))
    while _ep_taken "$_ep_port" && (( _ep_port < _ep_max )); do _ep_port=$(( _ep_port + 1 )); done
    # Saving a port that is still taken would keep the bind failure on every later run.
    if _ep_taken "$_ep_port"; then
      die "No free port for the metrics exporter in ${_ep#*:}–${_ep_max}. Free one, set ${_ep_name}, or run with PIPESHUB_PG_METRICS=off."
    fi
    if (( _ep_port != ${_ep#*:} )); then
      warn "Port ${_ep#*:} is in use; the metrics exporter uses port ${_ep_port} instead (${_ep_name} in .env)."
      persist_env_var "$_ep_name" "$_ep_port"
      # .env was sourced above: a saved "" is exported empty and would win over the new line in this run's Compose.
      export "${_ep_name}=${_ep_port}"
    fi
  done
fi

# On reuse/upgrade the wizard's interactive port scan was skipped. Confirm the
# app port is free — or already held by our own stack (a restart) — and otherwise
# fail clearly instead of letting docker emit a cryptic bind error mid-launch.
# Skipped under --print-env-only: that mode resolves and prints the config
# without launching, so whether a port is free is not yet relevant and probing
# it would make a non-launching command fail on the host's unrelated services.
if ${SKIP_WIZARD:-false} && ! $FLAG_PRINT_ENV_ONLY; then
  if port_in_use "$APP_PORT" 2>/dev/null && ! port_owned_by_project "$APP_PORT"; then
    die "Port ${APP_PORT} is already in use by another process.
  Free it, stop the conflicting service, or change APP_PORT in:
    ${ENV_FILE}
  then re-run ./install.sh."
  fi
fi


printf "\n"
printf "  %-22s %s\n" "Compose project:" "$PROJECT_NAME"
printf "  %-22s %s\n" "Image source:"  "${IMAGE_SOURCE:-prebuilt}"
printf "  %-22s %s\n" "Image tag:"     "${IMAGE_TAG:-latest}"
# This override puts every store on PostgreSQL, whatever the selections in .env say.
_pg_only=""; _kv_shown=""; _broker_shown=""
if pg_only_override; then
  _pg_only="postgres (docker-compose.postgres-only.yml)"
  # An override after it may put these two back on another store.
  _kv_shown="$(app_service_config KV_STORE_TYPE)"; [[ "${_kv_shown:-postgres}" != postgres ]] || _kv_shown="$_pg_only"
  _broker_shown="$(app_service_config MESSAGE_BROKER)"; [[ "${_broker_shown:-postgres}" != postgres ]] || _broker_shown="$_pg_only"
fi
# The graph as the app gets it once every file is read (a later override can put it back), named with the override that put
# it on PostgreSQL; by the file names when Compose cannot say. docs_store_shown does the same for the documents.
_graph_db="$(app_service_config DATA_STORE)"
if [[ -z "$_graph_db" ]]; then
  _graph_db="${DATA_STORE:-(unset)}"
  ! pg_graph_override || _graph_db=postgres
fi
if [[ -n "$_pg_only" ]]; then
  [[ "$_graph_db" != postgres ]] || _graph_db="$_pg_only"
else
  [[ "$_graph_db" != postgres ]] || ! pg_graph_override || _graph_db="postgres (docker-compose.postgres-graph.yml)"
fi
printf "  %-22s %s\n" "Documents:"     "$(docs_store_shown)"
printf "  %-22s %s\n" "Graph DB:"      "$_graph_db"
printf "  %-22s %s\n" "KV store:"      "${_kv_shown:-${KV_STORE_TYPE:-redis}}"
printf "  %-22s %s\n" "Broker:"        "${_broker_shown:-${MESSAGE_BROKER:-redis}}"
printf "  %-22s %s\n" "Profiles:"      "${COMPOSE_PROFILES:-(none)}"
printf "  %-22s %s\n" "Code execution:" "$(case "$SANDBOX_PLAN" in (migrate) echo "moving to the sandbox broker (from SANDBOX_MODE=docker)" ;; (broker) echo "sandbox broker" ;; (docker) echo "SANDBOX_MODE=docker (the app, through the Docker API proxy)" ;; (*) sandbox_isolation_label "$SANDBOX_PLAN" "" ;; esac)"
# The engine images are checked just before the stack starts, so the state it starts with is printed at the end.
if $ENGINES_REQUESTED; then
  printf "  %-22s %s\n" "Coding engines:" "requested; on once their images are ready (checked before the stack starts)"
elif [[ -n "$(env_unquoted PIPESHUB_ENGINES)$(env_unquoted HARNESS_ENGINE_RUNS)" ]]; then
  printf "  %-22s %s\n" "Coding engines:" "$(engines_state_line)"
fi
printf "  %-22s %s\n" "Security profile:" "$([[ "${PIPESHUB_HARDENED:-false}" == true ]] && echo "hardened (PIPESHUB_HARDENED=true)" || echo "compatibility (PIPESHUB_HARDENED=false; PIPESHUB_HARDENED=true ./install.sh --upgrade to adopt)")"
printf "  %-22s %s\n" "Local URL:"     "http://localhost:${APP_PORT}"
printf "  %-22s %s\n" "Listens on:"    "${APP_BIND_ADDRESS:-0.0.0.0}:${APP_PORT}$(case "${APP_BIND_ADDRESS:-0.0.0.0}" in (127.0.0.1|localhost|::1) echo " (this machine only)" ;; (*) echo " (every interface, plain HTTP)" ;; esac)"
${_bind_kept:-false} && printf "  %-22s %s\n" "" "kept as before the hardened profile (APP_BIND_ADDRESS=0.0.0.0 in .env; 127.0.0.1 keeps it on this machine)"
if [[ -n "${FRONTEND_PUBLIC_URL:-}" ]]; then
  printf "  %-22s %s\n" "Public URL:"  "${FRONTEND_PUBLIC_URL}"
fi
printf "\n"
if [[ "$_graph_db" == arangodb ]]; then
  warn "This install keeps its graph in ArangoDB, which PipesHub plans to remove in 3.0. It keeps working on every 2.x release, with fixes for security, permissions and data loss only. One command moves it to PostgreSQL. Do that before then: https://github.com/pipeshub-ai/pipeshub-ai/blob/main/deployment/docker-compose/ADVANCED_DEPLOYMENT.md#arangodb-is-being-retired"
fi

# ==============================================================================
# 14b. SIGNING-SECRET ROTATION (--rotate-signing-secrets)
# Writes a new one-shot id into .env. The app replaces jwtSecret / scopedJwtSecret
# / cookieSecret only when this id differs from the value stored in the KV store.
# ==============================================================================
if $FLAG_ROTATE_SIGNING_SECRETS; then
  header "Rotate signing secrets"
  warn "This replaces JWT, scoped JWT, and cookie signing secrets."
  warn "Every signed-in user will be logged out. Refresh tokens, password-reset"
  warn "links, and in-flight service-to-service tokens will stop working."
  warn "All personal access tokens and OAuth access tokens stop working too, so scripts and"
  warn "MCP clients that use one lose access: users must create new tokens and sign in again."
  if ! $FLAG_YES; then
    printf "\n  ${BOLD}Type ROTATE to confirm:${RESET} "
    read -r _rotate_confirm
    [[ "${_rotate_confirm}" == "ROTATE" ]] || { info "Aborted — signing secrets were not changed."; exit 0; }
  fi
  ROTATE_SIGNING_SECRETS="$(gen_secret 16)"
  persist_env_var ROTATE_SIGNING_SECRETS "$ROTATE_SIGNING_SECRETS"
  load_env_file "$ENV_FILE"
  export_requested_image_source
  success "Wrote a new ROTATE_SIGNING_SECRETS id. The app will rotate secrets on next start."
fi

# --print-env-only: show the compose command and exit
if $FLAG_PRINT_ENV_ONLY; then
  persist_requested_image_source
  # The image the printed command starts: the digest .env pins, else the tag.
  _ca_image="$(env_resolved PIPESHUB_APP_PINNED)"
  _ca_image="${_ca_image:-${APP_IMAGE_REPO}:${IMAGE_TAG:-latest}}"
  _ca_bundle_step=""
  if [[ -f "$CA_COMPOSE_FILE" ]] && ! ca_bundle_is_current "$CA_DIR"; then
    if docker image inspect "$_ca_image" >/dev/null 2>&1; then
      ensure_ca_bundle "$_ca_image"
    else
      # This mode starts nothing, so it does not pull either; the bundle is
      # built by the printed command once the image is on this host.
      _ca_bundle_step="docker run --rm -i --network none --entrypoint python3 $(printf '%q' "$_ca_image") -c '${CA_BUNDLE_PY}' <${CA_DIR}/custom-ca.pem >${CA_DIR}/ca-bundle.pem.tmp && chmod 644 ${CA_DIR}/ca-bundle.pem.tmp && mv ${CA_DIR}/ca-bundle.pem.tmp ${CA_DIR}/ca-bundle.pem && cp ${CA_DIR}/custom-ca.pem ${CA_DIR}/ca-bundle.src.pem || { rm -f ${CA_DIR}/ca-bundle.pem.tmp; false; }"
    fi
  fi
  _build_flag=""
  [[ "${IMAGE_SOURCE:-prebuilt}" == "local" ]] && _build_flag=" --build"
  printf "\n"
  if [[ -n "$_ca_bundle_step" ]]; then
    warn "${_ca_image} is not on this host, so the CA bundle is not built yet. Once the image is pulled or loaded, build it first:"
    printf "\n  ${BOLD}%s${RESET}\n\n" "$_ca_bundle_step"
    warn "Run the CA bundle command before the \"up\" command below: a container started first keeps the old bundle until install.sh runs again."
  fi
  _pf_mode="$(ai_mode_floor)"
  if [[ -n "$_pf_mode" && "$_pf_mode" != cloud ]]; then
    # process_monitor.sh holds the hub clients offline in a Private mode: without its models in the volume, the first embed fails.
    info "AI mode ${_pf_mode} loads its models only from the model volume. First fetch them (needs a route to huggingface.co; about 3 to 5 GB, once):"
    printf "\n  ${BOLD}%s${RESET}\n\n" "$(manual_prefetch_command)"
  fi
  # The hardened MongoDB would refuse an empty password. Without a volume yet, a password in .env is all it needs; a
  # volume with data needs its root user added (ensure_mongo_root_user), which a plain `docker compose up` skips.
  if mongo_password_missing && ! volume_exists "${PROJECT_NAME}_mongodb_data"; then generate_mongo_password; fi
  if mongo_password_missing; then
    info "Run the following to start PipesHub. It sets up MongoDB's root user first, which docker compose up does not:"
    printf "\n  ${BOLD}cd %q && ./install.sh --upgrade${RESET}\n\n" "$SCRIPT_DIR"
  else
    info "Run the following to start PipesHub:"
    printf "\n  ${BOLD}COMPOSE_PROFILES=%s \\\\\n    docker compose %s -p %s up -d%s${RESET}\n\n" \
      "${COMPOSE_PROFILES:-}" "$COMPOSE_FILES_SHOWN" "$PROJECT_NAME" "$_build_flag"
  fi
  success "Done (--print-env-only mode; not launching)."
  engines_pending_hint
  if $FLAG_ROTATE_SIGNING_SECRETS; then
    warn "ROTATE_SIGNING_SECRETS is set. Recreate the app container so secrets rotate:"
    warn "  docker compose ${COMPOSE_FILES_SHOWN} -p ${PROJECT_NAME} --env-file ${ENV_FILE} up -d --force-recreate --no-deps pipeshub-ai"
  fi
  exit 0
fi

# Confirm before launching (skip for --upgrade / --rotate-signing-secrets which
# already confirmed intent)
if ! $FLAG_YES && ! $FLAG_UPGRADE && ! $FLAG_ROTATE_SIGNING_SECRETS; then
  printf "  ${BOLD}Launch PipesHub with the above configuration? [Y/n]: ${RESET}"
  read -r _launch_reply
  case "${_launch_reply:-Y}" in
    [Yy]*|"") ;;
    *) info "Aborted. Edit .env if needed, then re-run install.sh."; engines_pending_hint; exit 0 ;;
  esac
fi

# MongoDB 8.x segfaults (exit 139) on some newer host kernels because of a glibc
# rseq/TCMalloc interaction. env.template documents MONGO_GLIBC_TUNABLES for
# exactly this case, but an operator only discovers it after the install has
# already failed -- and the generic exit-139 advice points at recreating the data
# volume, which destroys data without addressing this cause.
#
# Reacting to the observed crash rather than pre-screening the host kernel keeps
# rseq=0 -- the faster TCMalloc default that #2677 deliberately preserved -- on
# every machine that does not need the workaround, and needs no list of affected
# kernel versions to stay accurate.
MONGO_RSEQ_HEAL_TRIED=false
MONGO_HEAL_GRACE_SECS=180
MONGO_RSEQ_PROBE_SECS=12

# The last exit code Docker recorded for this mongodb container, from the
# daemon's own event log.
#
# `docker inspect .State.ExitCode` cannot answer this on its own: it reports 0
# whenever the container is in one of its up windows, so the true code is only
# visible while it happens to be `restarting`. A slow flap -- up for ~25s, crash,
# restart -- hides it from any single sample and from a short probe. The event
# log records every `die` with its code, and filtering by the current container
# id means a recreated container starts with a clean history.
mongo_last_die_code() {
  local id
  id="$(mongo_container_ids | sed -n 1p)"
  [[ -n "$id" ]] || return 0
  docker events --since 1h --until "$(date +%s)" \
    --filter "container=$id" --filter "event=die" \
    --format '{{.Actor.Attributes.exitCode}}' 2>/dev/null | tail -1
}

# True when this project's mongodb is crash-looping on exit 139.
mongo_rseq_crashed() {
  local id exit_code restarts elapsed=0
  # No mongodb container means the failure was something else entirely -- a build
  # error, a missing image, another service. Do not spend any time on it.
  if [[ -z "$(mongo_container_ids)" ]]; then return 1; fi

  # Authoritative and race-free: what the daemon recorded when it last died.
  if [[ "$(mongo_last_die_code)" == "139" ]]; then return 0; fi

  # Fallback for a daemon whose event history is unavailable or trimmed. Only
  # catches a fast loop, where the container is restarting most of the time.
  while (( elapsed < MONGO_RSEQ_PROBE_SECS )); do
    for id in $(mongo_container_ids); do
      restarts="$(docker inspect "$id" --format '{{.RestartCount}}' 2>/dev/null || echo 0)"
      exit_code="$(docker inspect "$id" --format '{{.State.ExitCode}}' 2>/dev/null || echo '')"
      if [[ "$exit_code" == "139" ]] && (( ${restarts:-0} >= 1 )); then return 0; fi
    done
    sleep 1
    elapsed=$(( elapsed + 1 ))
  done
  return 1
}

# Docker's RestartCount is a lifetime counter on the container, so a stack that
# crash-looped weeks ago and was fixed still reports those restarts on every
# later run. Snapshot before starting and compare afterwards, so the checks below
# measure only what happened during this install.
_MONGO_RESTART_BASELINE=""

snapshot_mongo_restarts() {
  local id n
  _MONGO_RESTART_BASELINE=""
  for id in $(mongo_container_ids); do
    n="$(docker inspect "$id" --format '{{.RestartCount}}' 2>/dev/null || echo 0)"
    _MONGO_RESTART_BASELINE="${_MONGO_RESTART_BASELINE}${id} ${n:-0}
"
  done
}

# Every container's RestartCount, running state and start time before this run starts anything. The count is a
# lifetime one, so a container that crash-looped weeks ago would read as looping now and end the health wait early;
# only restarts since then count. Docker resets the count when a stopped container is started, hence the state.
_RESTART_BASELINE=""
snapshot_restarts() {
  local id
  _RESTART_BASELINE=""
  for id in $(docker ps -aq --filter "label=com.docker.compose.project=${PROJECT_NAME}" 2>/dev/null); do
    _RESTART_BASELINE="${_RESTART_BASELINE}${id} $(docker inspect "$id" \
      --format '{{.RestartCount}} {{.State.Running}} {{.State.StartedAt}}' 2>/dev/null || echo 0 false -)
"
  done
}

# How many of a container's restarts happened since the snapshot. args: id restart-count started-at. The id may be
# longer than the snapshot's: `docker compose ps` prints it whole, `docker ps` shortened.
restarts_this_run() {
  local base_count base_running base_started
  # A container this run created or recreated is not in the snapshot, so all of its restarts are this run's.
  read -r base_count base_running base_started < <(printf '%s' "${_RESTART_BASELINE:-}" \
    | awk -v i="$1" 'index(i, $1)==1 && !n++{print $2, $3, $4}') || true
  if [[ -n "${base_started:-}" && "$3" == "$base_started" ]]; then
    echo 0  # not started during this run, so none of its restarts are this run's
  elif [[ "${base_running:-}" == true ]]; then
    echo $(( ${2:-0} - ${base_count:-0} ))
  else
    echo "${2:-0}"
  fi
}

# Restarts accumulated since the snapshot. An id absent from the baseline is a
# container this run created or recreated, so all of its restarts are ours.
# Cheap -- one inspect per container, no probing -- so the healthy path can call
# it on every install.
mongo_restart_delta() {
  local id n base total=0
  for id in $(mongo_container_ids); do
    n="$(docker inspect "$id" --format '{{.RestartCount}}' 2>/dev/null || echo 0)"
    base="$(printf '%s' "${_MONGO_RESTART_BASELINE:-}" | awk -v i="$id" '$1==i && !n++{print $2}')"
    total=$(( total + ${n:-0} - ${base:-0} ))
  done
  if (( total < 0 )); then total=0; fi
  printf '%s' "$total"
}

# Write the documented tunable, once per run, and never over a value the operator
# chose. Returns 0 when it changed something, so the caller can retry the start.
apply_mongo_rseq_tunable() {
  if $MONGO_RSEQ_HEAL_TRIED; then return 1; fi
  if [[ -n "$(env_unquoted MONGO_GLIBC_TUNABLES)" ]]; then return 1; fi
  if ! mongo_rseq_crashed; then return 1; fi

  MONGO_RSEQ_HEAL_TRIED=true
  warn "MongoDB is crash-looping on exit 139 (segfault)."
  warn "That is the known glibc rseq/TCMalloc crash on newer host kernels."
  info "Setting MONGO_GLIBC_TUNABLES=glibc.pthread.rseq=1 in .env and retrying..."
  persist_env_var MONGO_GLIBC_TUNABLES "glibc.pthread.rseq=1"
  # The retry reads the environment first, where a sourced MONGO_GLIBC_TUNABLES="" would still be empty.
  export MONGO_GLIBC_TUNABLES="glibc.pthread.rseq=1"
  return 0
}

# docker-compose.yml runs MongoDB as a single-node replica set (rs0). A volume
# written by a standalone mongod converts in place: mongod restarts with
# --replSet and the service healthcheck runs rs.initiate. Before that first
# start the installer offers a backup and records per-collection counts, then
# checks them against the converted member.
MONGO_BACKUP_DIR="${SCRIPT_DIR}/backups"

# Redis writes every change to an append-only log. A host that loses power or crashes mid-write can leave a damaged
# entry at its end; Redis then refuses to start ("Bad file format reading the append only file"), and all Compose
# reports is that redis is unhealthy.
REDIS_AOF_HEAL_TRIED=false
# What a repair of the log did, for the report of a start that still fails: the copy made before the cut, and its size.
_REDIS_AOF_BACKUP=""
_REDIS_AOF_CUT=""
REDIS_AOF_MANIFEST=/data/appendonlydir/appendonly.aof.manifest

# True when no running container mounts the volume; otherwise says why the log is being left alone.
redis_volume_unused() {
  local holders
  if ! holders="$(docker ps -q --filter "volume=$1" 2>/dev/null)"; then
    warn "Could not list the containers using $1 (docker ps); its log was left as it is."
    return 1
  fi
  if [[ -n "$holders" ]]; then
    warn "Another running container uses $1; its log was left as it is."
    return 1
  fi
}

# Offered once per run, and only when Redis's own log names a damaged append-only file. The log is copied to the
# backups folder, then redis-check-aof cuts it at the first bad entry. What is cut is lost, so --yes never does it.
# Returns 0 when it repaired the log, so the caller can retry the start.
repair_redis_aof() {
  if $REDIS_AOF_HEAL_TRIED || external_store_override redis; then return 1; fi
  local id started logs image volume report line file size cut backup reply
  id="$(docker ps -aq --filter "label=com.docker.compose.project=${PROJECT_NAME}" \
    --filter "label=com.docker.compose.service=redis" 2>/dev/null | sed -n 1p)" || id=""
  [[ -n "$id" ]] || return 1
  # Only since its last start: a container keeps its log across restarts, so an error from before a repair would
  # otherwise stop a Redis that now starts. Read in full before matching: grep -q closing the pipe early fails
  # `docker logs` under pipefail.
  started="$(docker inspect -f '{{.State.StartedAt}}' "$id" 2>/dev/null)" || started=""
  [[ -n "$started" ]] || return 1
  logs="$(docker logs --since "$started" "$id" 2>&1)" || logs=""
  [[ "$logs" == *"Bad file format reading the append only file"* ]] || return 1

  REDIS_AOF_HEAL_TRIED=true
  image="$(docker inspect -f '{{.Config.Image}}' "$id" 2>/dev/null)" || image=""
  volume="$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}' "$id" 2>/dev/null)" || volume=""
  [[ -n "$image" && -n "$volume" ]] || return 1
  warn "Redis will not start: the end of its append-only log in ${volume} is damaged."
  warn "This usually follows a power loss or crash while Redis was writing."
  docker stop "$id" >/dev/null 2>&1 || { warn "Could not stop Redis to check its log."; return 1; }
  redis_volume_unused "$volume" || return 1

  # Exits non-zero on a damaged log, which is the case being handled. It needs the volume writable even to check.
  report="$(docker run --rm --network none -v "${volume}:/data" --entrypoint redis-check-aof "$image" \
    "$REDIS_AOF_MANIFEST" </dev/null 2>&1)" || true
  line="$(grep 'AOF analyzed:.*diff=[1-9]' <<<"$report" | tail -1)" || line=""
  file="${line#*filename=}"; file="${file%%,*}"
  size="${line#*size=}"; size="${size%%,*}"
  cut="${line##*diff=}"
  if ! [[ "$cut" =~ ^[0-9]+$ && "$size" =~ ^[0-9]+$ ]]; then
    warn "redis-check-aof found no damaged entry it can cut. Its report:"
    printf '%s\n' "$report" | tail -5
    return 1
  fi
  if $FLAG_YES; then
    warn "Cutting the last ${cut} bytes of ${file}, from its first damaged entry on, removes data, so --yes does not do it."
    warn "Run install.sh again without --yes to be asked."
    return 1
  fi
  backup="${MONGO_BACKUP_DIR}/redis-aof-${PROJECT_NAME}-$(date +%Y%m%d%H%M%S).tar"
  # The cut runs from the first damaged entry to the end, so valid entries after it go too; the sizes let the operator
  # see a torn last entry (a few bytes) from damage further back.
  warn "Repairing cuts ${file} from its first damaged entry to the end: ${cut} of its ${size} bytes."
  warn "If that is more than a small part of the file, answer n, keep the volume as it is, and ask for help."
  printf "\n  ${BOLD}Cut those %s bytes? A copy of the log goes to %s first. [Y/n]: ${RESET}" "$cut" "$backup"
  # A closed stdin (no terminal under curl | bash, or </dev/null) makes read fail with an empty reply: that is a no,
  # not the default. Only Enter or an explicit yes goes on; this runs from `if`, so set -e would not stop it.
  if ! read -r reply; then
    printf '\n'
    warn "No answer could be read, so the log was left as it is. Run install.sh again from a terminal to repair it."
    return 1
  fi
  [[ "$reply" =~ ^([Yy]|[Yy][Ee][Ss])?$ ]] || return 1

  mkdir -p "$MONGO_BACKUP_DIR"
  # --log-driver none: Docker would otherwise also keep the streamed copy in the container's log, a second, larger
  # copy on Docker's own disk.
  if ! (umask 077; docker run --rm --log-driver none --network none -v "${volume}:/data:ro" --entrypoint tar "$image" \
      -C /data -cf - appendonlydir >"$backup"); then
    rm -f "$backup"
    warn "Could not copy the log to ${backup}; nothing was changed. Free disk space and run install.sh again."
    return 1
  fi
  # Checked again: the prompt can wait for minutes, and a container started meanwhile would be appending while --fix
  # cuts. shortcut: one can still start between this check and --fix; Docker has no volume lock to close that.
  redis_volume_unused "$volume" || return 1
  _REDIS_AOF_BACKUP="$backup"
  # --fix asks before it truncates; the answer was given above.
  if ! printf 'y\n' | docker run --rm -i --network none -v "${volume}:/data" --entrypoint redis-check-aof "$image" \
      --fix "$REDIS_AOF_MANIFEST" >/dev/null 2>&1; then
    warn "redis-check-aof --fix failed. The original log is in ${backup}."
    return 1
  fi
  _REDIS_AOF_CUT="$cut"
  success "Cut the last ${cut} bytes of ${file}. The original log is in ${backup}."
  return 0
}

# "db.collection count" per line. Authenticates only when the container carries
# the root credentials (the compose service does; the throwaway probe does not).
# MongoDB deletes expired documents by itself, during a conversion too, so the counts leave out what a TTL index could
# delete before the deadline (milliseconds since the epoch, the same for the counts before and after): what is left must
# all be there. An expiring collection's line ends in "ttl".
mongo_counts_js() { # args: [deadline]
  printf 'const deadline = %s;\n' "${1:-0}"
  cat <<'JS'
  const pass = process.env.MONGO_INITDB_ROOT_PASSWORD;
  if (pass) db.getSiblingDB("admin").auth(process.env.MONGO_INITDB_ROOT_USERNAME, pass);
  const lines = [];
  // $lte on a date matches dates only, and any date of an array, as the TTL monitor reads them; a missing field never
  // expires and is not matched. A deadline of 0 leaves nothing out.
  const expiry = (field, seconds) => ({[field]: {$lte: new Date(Math.max(0, deadline - seconds * 1000))}});
  const expiring = (info, coll) => {
    const clauses = coll.getIndexes().filter((index) => index.expireAfterSeconds !== undefined).map((index) => {
      const clause = expiry(Object.keys(index.key)[0], Number(index.expireAfterSeconds));
      return index.partialFilterExpression ? {$and: [index.partialFilterExpression, clause]} : clause;
    });
    // A clustered collection expires by _id.
    if (info.options.expireAfterSeconds !== undefined) clauses.push(expiry("_id", Number(info.options.expireAfterSeconds)));
    return clauses;
  };
  for (const info of db.adminCommand({listDatabases: 1, nameOnly: true}).databases) {
    if (info.name === "local" || info.name === "config") continue;
    const target = db.getSiblingDB(info.name);
    for (const coll of target.getCollectionInfos({type: "collection"})) {
      if (coll.name.startsWith("system.") && coll.name !== "system.users") continue;
      const data = target.getCollection(coll.name);
      const clauses = expiring(coll, data);
      lines.push(info.name + "." + coll.name + " " + data.countDocuments(clauses.length ? {$nor: clauses} : {})
        + (clauses.length ? " ttl" : ""));
    }
  }
  print(lines.sort().join("\n"));
JS
}

# The app's own MongoDB login once MongoDB gets its root user at launch (ensure_mongo_root_user): store_user_credentials gives
# MongoDB none without MONGO_PASSWORD, so a --store-users run (or a new volume) that only now has one would leave the app on the
# administrator's login. A saved login is kept. Saved password first, then name (see STORE_USER_ENV_KEYS). args: asked(true|false)
give_mongo_app_login() {
  [[ "$1" == true && -z "${MONGO_APP_PASSWORD:-}" ]] || return 0
  MONGO_APP_PASSWORD="$(gen_secret 16)"; MONGO_APP_USERNAME="${MONGO_APP_USERNAME:-pipeshub_app}"
  persist_env_var MONGO_APP_PASSWORD "$MONGO_APP_PASSWORD"; persist_env_var MONGO_APP_USERNAME "$MONGO_APP_USERNAME"
  export MONGO_APP_PASSWORD MONGO_APP_USERNAME
  info "Generated MONGO_APP_PASSWORD in ${ENV_FILE}: the app signs in to MongoDB with a login of its own from this start."
}

# R50OFF-FU-2: an install whose MONGO_PASSWORD was empty has no root user, and MongoDB ran without authentication.
# The replica-set key turns authentication on, which would lock everyone out, so before anything starts MongoDB with a
# password this creates the root user on the existing volume (through the probe, which runs without --auth) and writes
# the new password to .env. The app reads its URI from that password, so nothing else changes. A volume that already
# has the user but no password in .env is left without authentication (Compose's compatibility fallback) and named.
ensure_mongo_root_user() {
  local volume="${PROJECT_NAME}_mongodb_data" image probe user password count
  local -a compose_cmd=(docker compose "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE")
  # Compose reads .env's quotes away: MONGO_PASSWORD="" is an empty password, as an absent one is.
  [[ -z "$(env_unquoted MONGO_PASSWORD)" ]] || return 0
  [[ -z "${MONGO_URI:-}" ]] || return 0
  if ! volume_exists "$volume"; then
    # The hardened MongoDB refuses an empty password; with warn, or on the compatibility profile, it starts without one.
    if mongo_auth_enforced "${PIPESHUB_HARDENED:-false}"; then generate_mongo_password; give_mongo_app_login true; fi
    return 0
  fi
  project_has_mongodb || return 0
  user="${MONGO_USERNAME:-admin}"
  info "MONGO_PASSWORD is empty and MongoDB holds data: creating its root user '${user}' so it can require a login"
  info "(R50OFF-FU-2). The data is not changed."
  if [[ -n "$(mongo_container_ids)" ]]; then
    "${compose_cmd[@]}" stop pipeshub-ai mongodb >/dev/null 2>&1 || true
  fi
  # || true: a Compose error must reach the message below, not end the installer silently (set -e, pipefail).
  image="$("${compose_cmd[@]}" config --images mongodb 2>/dev/null | sed -n 1p)" || true
  [[ -n "$image" ]] || die "Could not resolve the MongoDB image from ${COMPOSE_FILE}."
  probe="$(mongo_probe_name)"
  if ! start_mongo_probe "$volume" "$image"; then
    docker logs --tail 30 "$probe" 2>&1 || true
    stop_mongo_probe
    die "Could not open the MongoDB volume ${volume} to add its root user. Nothing was changed."
  fi
  count="$(mongo_user_count "$probe" "$user")" || count=""
  if [[ ! "$count" =~ ^[0-9]+$ ]]; then
    stop_mongo_probe
    # Unknown is not "a user exists": no password advice, which would stop this run from ever adding the user.
    ! mongo_auth_enforced "${PIPESHUB_HARDENED:-false}" || die "Could not read the users on the MongoDB volume ${volume}. MONGO_PASSWORD was not changed; MongoDB and the app are stopped. Check the MongoDB image (docker logs), then run ./install.sh --upgrade again."
    warn "Could not read the users on the MongoDB volume ${volume}: it keeps running without authentication"
    warn "(compatibility). Run ./install.sh --upgrade again to add its root user."
    return 0
  fi
  if (( count > 0 )); then
    stop_mongo_probe
    # The hardened MongoDB container refuses an empty password, so starting it would only fail later.
    ! mongo_auth_enforced "${PIPESHUB_HARDENED:-false}" || die "MongoDB already has a user '${user}' but MONGO_PASSWORD in ${ENV_FILE} is empty, and the hardened profile needs it. Nothing was changed. Set that user's password as MONGO_PASSWORD (or PIPESHUB_HARDENED=false) and run ./install.sh --upgrade again."
    warn "MongoDB already has a user '${user}' but MONGO_PASSWORD in ${ENV_FILE} is empty: it keeps running without"
    warn "authentication (compatibility). Set its password as MONGO_PASSWORD and run ./install.sh --upgrade again."
    return 0
  fi
  password="$(gen_secret 24)"
  if ! docker exec -e PXH_MONGO_USER="$user" -e PXH_MONGO_PASSWORD="$password" "$probe" mongosh --quiet --eval       'db.getSiblingDB("admin").createUser({user: process.env.PXH_MONGO_USER, pwd: process.env.PXH_MONGO_PASSWORD, roles: [{role: "root", db: "admin"}]})'       >/dev/null 2>&1; then
    stop_mongo_probe
    die "Could not create MongoDB's root user. Nothing was changed; MongoDB still runs without authentication."
  fi
  stop_mongo_probe
  MONGO_PASSWORD="$password"
  persist_env_var MONGO_PASSWORD "$MONGO_PASSWORD"
  success "Created MongoDB's root user '${user}'; its password is MONGO_PASSWORD in ${ENV_FILE}."
  give_mongo_app_login "${FLAG_STORE_USERS:-false}"
}

# How long the one start of a conversion may take, longer than other starts: a run that gives up does not count the
# documents again.
MONGO_CONVERT_WAIT_SECS=660
# 0 once the MongoDB being converted is healthy; 1 when it has stopped, keeps restarting, or the time is up. Asked for
# itself, not with `up --wait`, which gives up as soon as the health check's own start period has passed.
wait_for_converted_mongo() {
  local began=$SECONDS next=30 id state health restarts
  while true; do
    [[ -z "${_SIGNALLED:-}" ]] || return 1
    id="$(mongo_container_ids | sed -n 1p)"
    state=""; health=""; restarts=""
    [[ -z "$id" ]] || read -r state health restarts <<<"$(docker inspect -f '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} {{.RestartCount}}' "$id" 2>/dev/null)" || true
    [[ "$health" != healthy ]] || return 0
    [[ "$state" != exited && "$state" != dead ]] || return 1
    [[ ! "$restarts" =~ ^[0-9]+$ ]] || (( restarts < 4 )) || return 1
    (( SECONDS - began < MONGO_CONVERT_WAIT_SECS )) || return 1
    if (( SECONDS - began >= next )); then
      info "Waiting for MongoDB: $(( (SECONDS - began) / 60 )) of up to $(( MONGO_CONVERT_WAIT_SECS / 60 )) minutes."
      next=$(( next + 30 ))
    fi
    sleep 2
  done
}

# Converts this project's standalone MongoDB volume to replica set rs0 in place.
# No-op for a fresh install (no volume) and for a volume that is already a
# replica-set member, so re-running the installer is safe.
migrate_mongo_to_replset() {
  local volume="${PROJECT_NAME}_mongodb_data" id image probe before after missing deadline names line unsure=""
  local backup="" do_backup=true reply
  local -a compose_cmd=(docker compose "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE")
  ! external_store_override mongodb || return 0
  volume_exists "$volume" || return 0
  project_has_mongodb || return 0

  id="$(mongo_container_ids | sed -n 1p)"
  if [[ -n "$id" ]]; then
    if docker inspect -f '{{join .Config.Cmd " "}}' "$id" 2>/dev/null | grep -- '--replSet' >/dev/null; then
      return 0
    fi
    # The standalone mongod holds the data directory lock; the app must not
    # write while the counts are taken.
    info "Stopping the app and the standalone MongoDB to check its data volume..."
    "${compose_cmd[@]}" stop pipeshub-ai mongodb >/dev/null 2>&1 || true
  fi

  # || true: a Compose error must reach the message below, not end the installer silently (set -e, pipefail).
  image="$("${compose_cmd[@]}" config --images mongodb 2>/dev/null | sed -n 1p)" || true
  [[ -n "$image" ]] || die "Could not resolve the MongoDB image from ${COMPOSE_FILE}."
  probe="$(mongo_probe_name)"
  if ! start_mongo_probe "$volume" "$image"; then
    docker logs --tail 30 "$probe" 2>&1 || true
    stop_mongo_probe
    die "Could not open the MongoDB volume ${volume} to check it. Nothing was changed."
  fi
  if [[ "$(docker exec "$probe" mongosh --quiet --eval 'print(db.getSiblingDB("local").system.replset.countDocuments())' 2>/dev/null)" != "0" ]]; then
    stop_mongo_probe
    return 0
  fi

  info "MongoDB now runs as a single-node replica set (rs0) so the app can use"
  info "multi-document transactions. The data in volume ${volume} is converted in place."
  backup="${MONGO_BACKUP_DIR}/mongodb-${PROJECT_NAME}-$(date +%Y%m%d%H%M%S).archive.gz"
  info "Backup command: docker exec ${probe} mongodump --archive --gzip > ${backup}"
  if ! $FLAG_YES; then
    printf "\n  ${BOLD}Back up MongoDB before converting? [Y/n]: ${RESET}"
    read -r reply
    [[ "${reply:-Y}" =~ ^[Nn] ]] && do_backup=false
  fi
  if $do_backup; then
    mkdir -p "$MONGO_BACKUP_DIR"
    if ! (umask 077; docker exec "$probe" mongodump --archive --gzip --quiet >"$backup"); then
      rm -f "$backup"
      stop_mongo_probe
      die "mongodump failed; MongoDB was not converted. Free disk space in ${MONGO_BACKUP_DIR} and re-run install.sh."
    fi
    success "Backup written to ${backup}"
    info "Restore it, if ever needed, into the running mongodb service with:"
    info "  docker compose ${COMPOSE_FILES_SHOWN} -p ${PROJECT_NAME} exec -T mongodb mongorestore --archive --gzip --drop --username ${MONGO_USERNAME:-admin} --password <MONGO_PASSWORD from .env> --authenticationDatabase admin < ${backup}"
  else
    warn "Converting without a backup."
  fi

  # Far enough ahead for the wait and both counts.
  deadline=$(( ($(date +%s) + MONGO_CONVERT_WAIT_SECS + 3600) * 1000 ))
  before="$(docker exec "$probe" mongosh --quiet --eval "$(mongo_counts_js "$deadline")")" || {
    stop_mongo_probe
    die "Could not count MongoDB documents before converting. Nothing was changed."
  }
  stop_mongo_probe

  info "Starting MongoDB as replica set rs0..."
  local started=0
  # From here MongoDB runs with this release's files: a failure or a cut must not put the earlier ones back.
  mark_started
  _SIGNALLED=""
  trap '_SIGNALLED=130' INT
  trap '_SIGNALLED=143' TERM
  "${compose_cmd[@]}" up -d mongodb || started=$?
  (( started != 0 )) || wait_for_converted_mongo || started=1
  trap - INT TERM
  stop_if_interrupted "$started"
  if (( started != 0 )); then
    "${compose_cmd[@]}" logs --tail 40 mongodb 2>&1 || true
    die "MongoDB did not become a writable replica-set primary. The data volume is unchanged apart from the replica-set config; the backup (if taken) is ${backup}."
  fi
  after="$("${compose_cmd[@]}" exec -T mongodb mongosh --quiet --eval "$(mongo_counts_js "$deadline")")" \
    || die "Could not count MongoDB documents after converting."
  missing="$(printf '%s\n' "$before" | grep -Fxv -f <(printf '%s\n' "$after") || true)"
  # Past the deadline, what expires may be gone because it expired: an expiring collection that is still there cannot
  # be judged, so it is named and not reported as a loss.
  if [[ -n "$missing" ]] && (( $(date +%s) * 1000 >= deadline )); then
    names="$(printf '%s\n' "$after" | sed -E 's/ [0-9]+( ttl)?$//')"
    while IFS= read -r line; do
      [[ "$line" == *" ttl" ]] && grep -Fxq -- "${line% * ttl}" <<<"$names" && unsure+="${line% ttl}"$'\n'
    done <<<"$missing"
    missing="$(while IFS= read -r line; do
      [[ "$line" == *" ttl" ]] && grep -Fxq -- "${line% * ttl}" <<<"$names" || printf '%s\n' "$line"
    done <<<"$missing")"
  fi
  if [[ -n "$unsure" ]]; then
    warn "The count ran past the moment expiring documents were counted up to, so these collections could not be compared:"
    printf '%s' "$unsure" >&2
  fi
  if [[ -n "$missing" ]]; then
    error "These collections differ after the conversion (db.collection count before):"
    printf '%s\n' "$missing" >&2
    die "Stop here and restore ${backup:-from your own backup} before using PipesHub."
  fi
  success "MongoDB converted to replica set rs0; $(( $(printf '%s\n' "$before" | grep -c . || true) - $(printf '%s' "$unsure" | grep -c . || true) )) collections verified."
}

# Qdrant converts its storage one minor release at a time and cannot open storage a newer release wrote: 1.17
# refuses storage 1.16 never moved off RocksDB, and RocksDB is gone from 1.18. A volume last opened by an older
# minor is opened by the latest patch of every minor in between, each run to ready, before the pinned image
# starts. https://qdrant.tech/documentation/upgrades/
QDRANT_UPGRADE_STEPS=(1.16.3 1.17.1 1.18.3 1.19.2)
# What install.sh ran before the volume or .env recorded the release.
QDRANT_UNRECORDED_VERSION="1.15.5"
QDRANT_STEP_READY_SECS="${QDRANT_STEP_READY_SECS:-7200}"
# The 1.16 release whose move off RocksDB a successful scan found finished (the guard writes it, and this installer once
# its 1.16 step's scan finds no RocksDB data): the guard's readiness probe reads it, not the opened record, for 1.16.
QDRANT_DRAINED="/qdrant/storage/.pipeshub-qdrant-drained"
# An upgrade's point counts under the release it started from, kept on the volume until the pinned release has counted
# the same, so a rerun after an interruption or a stopped comparison still compares against the original counts.
QDRANT_BASELINE="/qdrant/storage/.pipeshub-qdrant-upgrade-baseline"
# The release upgrade_qdrant_storage leaves the volume for; record_qdrant_storage_version checks Qdrant took it.
QDRANT_TARGET_VERSION=""

qdrant_minor() { [[ "$1" =~ ^v?1\.([0-9]+)(\.|$) ]] && printf '%s' "${BASH_REMATCH[1]}"; }
qdrant_image_version() { [[ "$1" =~ :v?(1\.[0-9]+(\.[0-9]+)?) ]] && printf '%s' "${BASH_REMATCH[1]}"; }
qdrant_probe_name() { printf '%s-qdrant-upgrade' "$PROJECT_NAME"; }

# Whether a container's "<entrypoint JSON> <cmd JSON>" starts the Qdrant server, as Compose files from before the
# storage guard did: ./qdrant or the image's own ./entrypoint.sh. Anything else (the guard, a shell) is no evidence of
# which release opened the volume, and neither is a flag that returns before storage opens (--stacktrace, --version).
qdrant_command_runs_qdrant() { # args: command
  local start='"(\./|/qdrant/)(qdrant|entrypoint\.sh)"'
  [[ "$1" =~ ^(null|\[\])\ \[$start ]] || [[ "$1" =~ ^\[$start ]] || return 1
  [[ ! "$1" =~ \"(--stacktrace|--version|-V|--help|-h)\" ]]
}

# Whether a container that started Qdrant has finished opening its storage: it is running and its /readyz answers 200,
# which Qdrant gives only once every collection has loaded. Nothing else proves it: a container still starting is
# running too, and one stopped (exit 0 or 143 from SIGTERM), crashed (a newer image refusing older storage) or caught in
# a restart loop may never have got that far. Args: container id, "<status> <exit code> <restart count> <restarting>".
qdrant_container_served() {
  local status code restarts restarting env
  read -r status code restarts restarting <<<"$2"
  [[ "$status" == running && "$restarting" != true ]] || return 1
  # Recovery mode answers /readyz on dummy shards without opening the collections. The image's entrypoint enters it on
  # its own after a kill during start-up when QDRANT_ALLOW_RECOVERY_MODE is true, so either setting voids the evidence,
  # and so does an environment that cannot be read.
  env="$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$1" 2>/dev/null)" || return 1
  ! grep -qE '^(QDRANT__STORAGE__RECOVERY_MODE=.+|QDRANT_ALLOW_RECOVERY_MODE=true)$' <<<"$env" || return 1
  # From inside the container, on the port its own environment sets: the image has bash but no curl, and /readyz needs
  # no API key.
  docker exec "$1" bash -c 'port="$(printenv QDRANT__SERVICE__HTTP_PORT || echo 6333)" && exec 3<>"/dev/tcp/127.0.0.1/$port" &&
    printf "GET /readyz HTTP/1.0\r\nHost: localhost\r\n\r\n" >&3 && head -n 1 <&3' 2>/dev/null | grep ' 200' >/dev/null
}

# One upgrade of a project's Qdrant volume at a time. Docker refuses a second container with the same name, so creating
# this one is atomic across installer runs; it never runs, it only holds the name, and carries a token so a run only
# ever removes its own.
qdrant_lock_name() { printf '%s-qdrant-upgrade-lock' "$PROJECT_NAME"; }
QDRANT_LOCK_TOKEN=""
acquire_qdrant_lock() { # args: image
  local token since
  token="$$-$(date +%s)-$(hostname 2>/dev/null)"
  if docker create --name "$(qdrant_lock_name)" --label "com.pipeshub.qdrant-upgrade-lock=${token}" \
      --network none --entrypoint true "$1" >/dev/null 2>&1; then
    QDRANT_LOCK_TOKEN="$token"
    return 0
  fi
  since="$(docker inspect -f '{{.Created}}' "$(qdrant_lock_name)" 2>/dev/null)" \
    || die "Could not run ${1} to lock this project's Qdrant upgrade. On an air-gapped host, docker load it first. Nothing was changed."
  die "Another install.sh run is upgrading this project's Qdrant volume (lock $(qdrant_lock_name), created ${since}). Wait for it to finish. If no installer is running, remove the lock (docker rm $(qdrant_lock_name)) and run install.sh again. Nothing was changed."
}
release_qdrant_lock() {
  [[ -n "$QDRANT_LOCK_TOKEN" ]] || return 0
  if [[ "$(docker inspect -f '{{index .Config.Labels "com.pipeshub.qdrant-upgrade-lock"}}' "$(qdrant_lock_name)" 2>/dev/null)" == "$QDRANT_LOCK_TOKEN" ]]; then
    docker rm -f "$(qdrant_lock_name)" >/dev/null 2>&1 || true
  fi
  QDRANT_LOCK_TOKEN=""
}

# A file of the volume, written (atomically) or removed in a throwaway container of the Qdrant image; qdrant_volume_read
# reads one. Each fails only when the image cannot be run.
qdrant_volume_write() { # args: volume image path content
  docker run --rm --network none --cap-drop ALL --security-opt no-new-privileges:true \
    -v "$1:/qdrant/storage" --entrypoint sh "$2" -c 'printf "%s\n" "$1" >"$2.tmp" && mv -f "$2.tmp" "$2"' \
    _ "$4" "$3" >/dev/null
}

qdrant_volume_remove() { # args: volume image path
  docker run --rm --network none --cap-drop ALL --security-opt no-new-privileges:true \
    -v "$1:/qdrant/storage" --entrypoint rm "$2" -f "$3" >/dev/null
}

stop_qdrant_probe() {
  docker stop -t 300 "$(qdrant_probe_name)" >/dev/null 2>&1 || true
  docker rm -f "$(qdrant_probe_name)" >/dev/null 2>&1 || true
}

# When run_qdrant_step must give up (SECONDS); empty outside a step. Each probe request gets at most what is left of it,
# and at most QDRANT_PROBE_REQUEST_SECS, so a Qdrant that accepts a connection and never answers cannot hold the step.
QDRANT_STEP_DEADLINE=""
QDRANT_PROBE_REQUEST_SECS=30
qdrant_probe_request_secs() {
  local left="$QDRANT_PROBE_REQUEST_SECS"
  if [[ -n "$QDRANT_STEP_DEADLINE" ]]; then
    left=$(( QDRANT_STEP_DEADLINE - SECONDS ))
    (( left <= QDRANT_PROBE_REQUEST_SECS )) || left="$QDRANT_PROBE_REQUEST_SECS"
  fi
  (( left > 0 )) || return 1
  printf '%s' "$left"
}

# What is left of the step for work that may rightly take most of it (a scan of the whole volume), with no per-request
# cap: QDRANT_STEP_READY_SECS outside a step. Fails when nothing is left.
qdrant_step_secs_left() {
  local left="$QDRANT_STEP_READY_SECS"
  [[ -z "$QDRANT_STEP_DEADLINE" ]] || left=$(( QDRANT_STEP_DEADLINE - SECONDS ))
  (( left > 0 )) || return 1
  printf '%s' "$left"
}

# HTTP on the probe's own loopback: the image has bash but no curl, and the probe has no network.
qdrant_probe_http() {
  local secs
  secs="$(qdrant_probe_request_secs)" || return 1
  docker exec "$(qdrant_probe_name)" timeout "$secs" bash -c \
    'exec 3<>/dev/tcp/127.0.0.1/6333 &&
     printf "%s %s HTTP/1.0\r\nHost: localhost\r\nContent-Type: application/json\r\nContent-Length: %s\r\n\r\n%s" \
       "$1" "$2" "${#3}" "$3" >&3 && cat <&3' \
    _ "$1" "$2" "${3:-}" 2>/dev/null
}
qdrant_probe_get() { qdrant_probe_http GET "$1"; }

# The collection names of a /collections reply, one per line, each as the JSON spells it (its escapes kept). Scanned, not
# grepped: a name may hold an escaped quote, a backslash or a tab, and a JSON string holds no raw newline, so each line is
# one whole name. The same spelling on every release, so the counts of two releases are compared name for name.
qdrant_json_names() { # args: body
  local rest="$1" name c
  while [[ "$rest" == *'"name":"'* ]]; do
    rest="${rest#*\"name\":\"}"
    name=""
    while [[ -n "$rest" ]]; do
      c="${rest:0:1}"
      if [[ "$c" == '\' ]]; then
        name+="${rest:0:2}"
        rest="${rest:2}"
        continue
      fi
      [[ "$c" != '"' ]] || break
      name+="$c"
      rest="${rest:1}"
    done
    rest="${rest:1}"
    printf '%s\n' "$name"
  done
}

# The UTF-8 bytes of a code point, percent-encoded.
qdrant_utf8_percent() { # args: code point
  local cp="$1"
  if (( cp < 0x80 )); then
    printf '%%%02X' "$cp"
  elif (( cp < 0x800 )); then
    printf '%%%02X%%%02X' $(( 0xC0 | cp >> 6 )) $(( 0x80 | (cp & 0x3F) ))
  elif (( cp < 0x10000 )); then
    printf '%%%02X%%%02X%%%02X' $(( 0xE0 | cp >> 12 )) $(( 0x80 | (cp >> 6 & 0x3F) )) $(( 0x80 | (cp & 0x3F) ))
  else
    printf '%%%02X%%%02X%%%02X%%%02X' $(( 0xF0 | cp >> 18 )) $(( 0x80 | (cp >> 12 & 0x3F) )) \
      $(( 0x80 | (cp >> 6 & 0x3F) )) $(( 0x80 | (cp & 0x3F) ))
  fi
}

# A collection name, as qdrant_json_names spells it, as one URL path segment: its JSON escapes decoded (\uXXXX and
# surrogate pairs to UTF-8) and every byte a path does not carry as is percent-encoded. Fails on an escape JSON has not.
qdrant_url_segment() { # args: JSON-escaped name
  local LC_ALL=C s="$1" out="" c i=0 cp lo hex
  while (( i < ${#s} )); do
    c="${s:i:1}"
    if [[ "$c" != '\' ]]; then
      case "$c" in
        [A-Za-z0-9._~-]) out+="$c" ;;
        *) printf -v c '%%%02X' "'$c"; out+="$c" ;;
      esac
      (( i += 1 ))
      continue
    fi
    c="${s:i+1:1}"
    case "$c" in
      '"' | '\' | /) printf -v c '%%%02X' "'$c"; out+="$c"; (( i += 2 )) ;;
      b) out+=%08; (( i += 2 )) ;;
      f) out+=%0C; (( i += 2 )) ;;
      n) out+=%0A; (( i += 2 )) ;;
      r) out+=%0D; (( i += 2 )) ;;
      t) out+=%09; (( i += 2 )) ;;
      u)
        hex="${s:i+2:4}"
        [[ "$hex" =~ ^[0-9A-Fa-f]{4}$ ]] || return 1
        cp=$(( 16#$hex ))
        (( i += 6 ))
        if (( cp >= 0xD800 && cp <= 0xDBFF )); then
          hex="${s:i+2:4}"
          [[ "${s:i:2}" == '\u' && "$hex" =~ ^[0-9A-Fa-f]{4}$ ]] || return 1
          lo=$(( 16#$hex ))
          (( lo >= 0xDC00 && lo <= 0xDFFF )) || return 1
          cp=$(( 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00) ))
          (( i += 6 ))
        elif (( cp >= 0xDC00 && cp <= 0xDFFF )); then
          return 1  # a low surrogate with no high one before it: not a character, and UTF-8 cannot encode it
        fi
        out+="$(qdrant_utf8_percent "$cp")"
        ;;
      *) return 1 ;;
    esac
  done
  printf '%s' "$out"
}

# "collection points" per line, sorted, by exact count; fails while a collection is red or not yet loaded. Names are
# read whole, one per line (Qdrant allows spaces in one), and sent as one path segment each.
qdrant_probe_counts() {
  local body names name path reply status count out=""
  body="$(qdrant_probe_get /collections)" || return 1
  [[ "$body" == *'"status":"ok"'* ]] || return 1
  names="$(qdrant_json_names "$body")"
  while IFS= read -r name; do
    [[ -n "$name" ]] || continue
    path="$(qdrant_url_segment "$name")" || return 1
    # Each reply is kept whole and its request's own status checked: in a pipeline, a request that printed part of a
    # reply and then timed out would still yield the number in it, and a count from a failed request is no count.
    reply="$(qdrant_probe_get "/collections/${path}")" || return 1
    status="$(grep -o '"result":{"status":"[a-z]*"' <<<"$reply" | cut -d'"' -f6)" || true
    [[ -n "$status" && "$status" != "red" ]] || return 1
    reply="$(qdrant_probe_http POST "/collections/${path}/points/count" '{"exact":true}')" || return 1
    count="$(grep -o '"count":[0-9]*' <<<"$reply" | sed -n 1p | cut -d: -f2)" || true
    [[ -n "$count" ]] || return 1
    out+="${name} ${count}"$'\n'
  done <<<"$names"
  printf '%s' "$out" | sort
}

# The storage guard's rocksdb_state (deployment/helm/pipeshub-ai/files/qdrant-storage-guard.sh), word for word, so the
# installer and the guard finish 1.16 by one rule; the installer tests keep the two equal.
QDRANT_ROCKSDB_STATE="$(cat <<'ROCKSDB'
rocksdb_state() {
  [ -d "$storage/collections" ] || { echo none; return 0; }
  # With $scan_timeout set, each scan runs under timeout, which ends its whole process group (the nested finds too), so
  # a hung scan fails ("could not inspect") instead of holding the caller for ever. Unset, the scans run as they are.
  sst="$(${scan_timeout:+timeout "$scan_timeout"} find "$storage/collections" -path '*/segments/*' -name '*.sst' -print)" || return 2
  [ -z "$sst" ] || { echo data; return 0; }
  # Each MANIFEST's directory is scanned with its path passed whole (a collection name may hold a newline). With -exec
  # ... {} + find's own status fails when any scan it runs fails, so a failed scan is "could not inspect", never "none".
  logs="$(${scan_timeout:+timeout "$scan_timeout"} find "$storage/collections" -path '*/segments/*' -name 'MANIFEST-*' -exec sh -c '
    for manifest do find "${manifest%/*}" -maxdepth 1 -name "[0-9]*.log" -size +0c -print || exit 1; done' sh {} +)" || return 2
  if [ -z "$logs" ]; then echo none; else echo data; fi
}
ROCKSDB
)"

# Runs it in the probe: returns 0 while RocksDB holds data, 1 once it holds none, and 2 when the storage could not be
# inspected (the exec, or any scan in it, failed), which is not "none": 1.17 cannot open storage 1.16 has not moved off
# RocksDB.
# The scan gets everything left of the step (not the HTTP probes' per-request cap: a large volume can take longer than
# that to walk, and would then time out on every try), so a slow or stalled find cannot hold the step past its deadline,
# and one that runs out of time fails (2), which the step treats as not yet inspected.
qdrant_probe_rocksdb_state() {
  local state secs
  secs="$(qdrant_step_secs_left)" || return 2
  state="$(docker exec "$(qdrant_probe_name)" timeout "$secs" sh -c "${QDRANT_ROCKSDB_STATE}"'
storage=/qdrant/storage
rocksdb_state' 2>/dev/null)" || return 2
  case "$state" in
    data) return 0 ;;
    none) return 1 ;;
    *) return 2 ;;
  esac
}

# Opens the volume with one release, without a network or an API key, until every collection has loaded. On 1.16
# that includes its move off RocksDB, which 1.17 needs finished. The volume records the release before it opens
# it: a step cut short may already have converted the storage, so a rerun must not go back to the release before.
run_qdrant_step() { # args: volume version [image]
  local volume="$1" version="$2" image="${3:-qdrant/qdrant:v$2}" probe rocksdb left
  probe="$(qdrant_probe_name)"
  stop_qdrant_probe
  info "Opening the Qdrant volume with Qdrant ${version}..."
  qdrant_volume_write "$volume" "$image" "$QDRANT_MARKER" "$version" \
    || die "Could not run ${image}. On an air-gapped host, docker load it first; the volume is unchanged."
  docker run -d --name "$probe" --init --network none --cap-drop ALL --security-opt no-new-privileges:true \
    --ulimit nofile=50000:50000 --memory "${QDRANT_MEMORY_LIMIT:-6G}" \
    -v "${volume}:/qdrant/storage" "$image" ./qdrant >/dev/null \
    || die "Could not start ${image}. On an air-gapped host, docker load it first."
  # A wall-clock deadline: the time the probe requests take counts, and each is cut off at what is left of it.
  QDRANT_STEP_DEADLINE=$(( SECONDS + QDRANT_STEP_READY_SECS ))
  while (( SECONDS < QDRANT_STEP_DEADLINE )); do
    [[ "$(docker inspect -f '{{.State.Running}}' "$probe" 2>/dev/null)" == "true" ]] || break
    if qdrant_probe_get /readyz | sed -n 1p | grep ' 200' >/dev/null && qdrant_probe_counts >/dev/null; then
      rocksdb=1
      # Status captured in an if: under set -e a bare call that returns 1 or 2 would end the installer.
      if (( $(qdrant_minor "$version") == 16 )); then
        if qdrant_probe_rocksdb_state; then rocksdb=0; else rocksdb=$?; fi
      fi
      # Only a successful inspection that found nothing finishes 1.16; a failed one is tried again until the timeout.
      if (( rocksdb == 1 )); then
        # The caller counts on the probe still running; Qdrant ignores the record files.
        if (( $(qdrant_minor "$version") == 16 )); then
          qdrant_volume_write "$volume" "$image" "$QDRANT_DRAINED" "$version" \
            || die "Could not record on ${volume} that Qdrant ${version} finished moving it off RocksDB; run install.sh again."
        fi
        qdrant_volume_write "$volume" "$image" "$QDRANT_OPENED" "$version" \
          || die "Could not record on ${volume} that Qdrant ${version} finished opening it; run install.sh again."
        QDRANT_STEP_DEADLINE=""
        return 0
      fi
    fi
    # Never past the deadline: the wait between tries is cut to what is left of it, and skipped once nothing is.
    left=$(( QDRANT_STEP_DEADLINE - SECONDS ))
    (( left > 0 )) || break
    sleep "$(( left < 5 ? left : 5 ))"
  done
  QDRANT_STEP_DEADLINE=""
  docker logs --tail 40 "$probe" 2>&1 || true
  stop_qdrant_probe
  return 1
}

# Walks this project's Qdrant volume from the release that last opened it to the pinned one. No-op for a fresh
# install and for a volume one minor behind or less. Point counts are compared between the release the volume
# came from and the pinned release, both opened here: an intermediate release can report a different exact count
# (1.18.3 counted fewer points than 1.17.1 and 1.19.2 on the same storage) and the next release reports them
# again, so a step's difference is shown and the walk goes on; a difference that is still there under the pinned
# release stops the install.
# The walk below under this project's Qdrant upgrade lock, held until the installer exits, after it has started Qdrant:
# released at the walk's end, another run could pass its checks before this one's Compose starts Qdrant on the volume.
# A die, a failure set -e ends the installer on, and a normal exit all release it through the trap (the installer's only
# EXIT trap). Called plainly, not in an || list, which would turn set -e off inside it.
upgrade_qdrant_storage() {
  _AT_EXIT='release_qdrant_lock; release_upgrade_lock "$SCRIPT_DIR"'
  upgrade_qdrant_storage_locked
}

upgrade_qdrant_storage_locked() {
  local volume="${PROJECT_NAME}_qdrant_storage" image target from from_minor target_minor step id ran from_src state command
  local unproven image_ran marker_read marker_now opened_now
  local before after backup="" reply do_backup=true need free differed="" opened baseline pending="" base_from=""
  local -a compose_cmd=(docker compose "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE")
  # An external Qdrant: Compose still names the image of the service it left out.
  ! external_store_override qdrant || return 0
  # A project without a Qdrant service (docker-compose.postgres-only.yml) has no storage to upgrade; Compose fails there.
  image="$("${compose_cmd[@]}" config --images qdrant 2>/dev/null | sed -n 1p)" || return 0
  [[ -n "$image" ]] || return 0
  target="$(qdrant_image_version "$image")"
  target_minor="$(qdrant_minor "$target")"
  [[ -n "$target_minor" ]] || return 0
  QDRANT_TARGET_VERSION="$target"
  volume_exists "$volume" || return 0
  acquire_qdrant_lock "$image"

  from="$(qdrant_volume_release "$volume" "$image" "$QDRANT_MARKER")" \
    && opened="$(qdrant_volume_release "$volume" "$image" "$QDRANT_OPENED")" \
    && baseline="$(qdrant_volume_read "$volume" "$image" "$QDRANT_BASELINE")" \
    || die "Could not run ${image} to read ${volume}'s Qdrant release. On an air-gapped host, docker load it first."
  marker_read="$from"
  from_src="the volume's record"
  id="$(docker ps -aq --filter "label=com.docker.compose.project=${PROJECT_NAME}" \
    --filter "label=com.docker.compose.service=qdrant" | sed -n 1p)"
  ran="" unproven=""
  if [[ -n "$id" ]]; then
    # The container's image says which release opened the volume only if its command is the Qdrant server (an install
    # from before the guard) and it shows it served. A guarded command writes the record before it execs Qdrant, so
    # with no record on the volume it never opened it, whatever its state: Docker resets the exit code each time a
    # restart policy starts the refused guard again, so the state cannot tell.
    state="$(docker inspect -f '{{.State.Status}} {{.State.ExitCode}} {{.RestartCount}} {{.State.Restarting}}' "$id" 2>/dev/null)" || state=""
    command="$(docker inspect -f '{{json .Config.Entrypoint}} {{json .Config.Cmd}}' "$id" 2>/dev/null)" || command=""
    if [[ -n "$state" ]] && qdrant_command_runs_qdrant "$command"; then
      image_ran="$(qdrant_image_version "$(docker inspect -f '{{.Config.Image}}' "$id" 2>/dev/null)")"
      # Never started (created): no evidence either way, as with no container.
      if qdrant_container_served "$id" "$state"; then ran="$image_ran"; elif [[ "${state%% *}" != created ]]; then unproven="$image_ran"; fi
    fi
  fi
  # Without a record on the volume: what the operator says opened it (PIPESHUB_QDRANT_STORAGE_VERSION, which the
  # guard reads too), then what this installer last recorded in .env.
  if [[ -z "$from" ]]; then
    # Unquoted, as Compose and the guard read it: PIPESHUB_QDRANT_STORAGE_VERSION="1.19.2" names 1.19.2.
    from="$(env_unquoted PIPESHUB_QDRANT_STORAGE_VERSION "${PIPESHUB_QDRANT_STORAGE_VERSION:-}")"
    from_src="PIPESHUB_QDRANT_STORAGE_VERSION"
  fi
  if [[ -z "$from" ]]; then
    from="$(env_unquoted QDRANT_STORAGE_VERSION "")"
    from_src="QDRANT_STORAGE_VERSION in ${ENV_FILE}"
  fi
  if [[ -z "$from" && -n "$ran" ]]; then
    from="$ran"
    from_src="the image of this project's Qdrant container"
  fi
  if [[ -z "$from" && -n "$unproven" ]] && [[ "$(qdrant_minor "$unproven")" != "$(qdrant_minor "$QDRANT_UNRECORDED_VERSION")" ]]; then
    # Neither the shipped release nor proof of another: a newer image that crashed on older storage looks like this, and
    # so does one that opened it and was then killed. A wrong guess either way opens storage with the wrong release.
    die "No record of the Qdrant release that last opened ${volume}, and this project's Qdrant container (${unproven}, $(cut -d' ' -f1-2 <<<"$state")) shows no run that opened it. Set PIPESHUB_QDRANT_STORAGE_VERSION in ${ENV_FILE} to the release that last opened it (docker logs of that container say which) and run install.sh again. Nothing was changed."
  fi
  local guessed=false
  if [[ -z "$from" ]]; then
    from="$QDRANT_UNRECORDED_VERSION"
    from_src="the release PipesHub shipped before it recorded one"
    guessed=true
    warn "No record of the Qdrant release that last opened ${volume}; taking ${from}, the one PipesHub shipped."
    warn "If it was a different release, set PIPESHUB_QDRANT_STORAGE_VERSION in ${ENV_FILE} and run install.sh again."
  fi
  # `|| from_minor=""`: under set -e a failing assignment would end the installer before the message below.
  from_minor="$(qdrant_minor "$from")" || from_minor=""
  [[ -n "$from_minor" ]] || die "${from_src} names ${from}, which is not a Qdrant release (for example 1.15.5)."
  if [[ -n "$ran" ]] && (( $(qdrant_minor "$ran") < from_minor )); then
    warn "This project's Qdrant container runs ${ran}, older than ${from}, the release that last opened ${volume}."
    warn "If it ran on that volume, compare its point counts with what you indexed; Qdrant has no downgrade."
  fi
  if (( from_minor > target_minor )) || {
    (( from_minor == target_minor )) && [[ "$from" =~ \.([0-9]+)$ && "$target" =~ \.([0-9]+)$ ]] &&
      (( ${from##*.} > ${target##*.} ))
  }; then
    die "Qdrant ${from} last opened ${volume} (${from_src}); ${target} cannot open it (Qdrant has no downgrade). Pin ${from} or newer."
  fi
  if [[ -n "$baseline" ]]; then
    pending="An earlier upgrade of ${volume} has not yet confirmed its point counts under ${target}"
  elif [[ "$from_src" == "the volume's record" && "$opened" != "$from" ]]; then
    pending="Qdrant ${from} started on ${volume} but never finished opening it"
  fi
  # 1.16 is the release that moves the storage off RocksDB, after /readyz already answers; only run_qdrant_step waits
  # for that, so a volume on 1.16 is walked even when the pinned release is the next minor.
  # A guessed source (no record, no setting, no container to tell) is opened by the walk before anything trusts it: the
  # shortcut would write it down as the release that opened the volume without ever opening it.
  if (( target_minor - from_minor <= 1 )) && [[ -z "$pending" ]] && ! $guessed && (( from_minor != 16 || target_minor == 16 )); then
    # The guard in the qdrant command refuses a volume with collections and no record, and the next minor after a start
    # that never finished; give it the release found here, which is what the operator or PipesHub says opened it.
    if [[ "$from_src" != "the volume's record" ]]; then
      qdrant_volume_write "$volume" "$image" "$QDRANT_MARKER" "$from" \
        && qdrant_volume_write "$volume" "$image" "$QDRANT_OPENED" "$from" \
        || die "Could not run ${image} to record ${volume}'s Qdrant release. On an air-gapped host, docker load it first."
    fi
    return 0
  fi
  [[ -z "$pending" ]] || warn "${pending}: ${volume} is opened again from Qdrant ${from} before ${target} starts."
  (( from_minor >= 15 )) || die "Qdrant ${from} is older than this installer upgrades from (1.15); upgrade it to 1.15.5 by hand first."

  info "Qdrant ${from} (${from_src}) -> ${target}: Qdrant upgrades one minor release at a time, so ${volume} is"
  info "opened by each release in between first. This takes a few minutes per release on a large collection."
  local -a walk=()
  for step in "${QDRANT_UPGRADE_STEPS[@]}"; do
    (( $(qdrant_minor "$step") > from_minor && $(qdrant_minor "$step") < target_minor )) && walk+=("$step")
  done
  # Every image the walk runs is on this host before anything stops: a docker run that cannot get one halfway would leave
  # the app and Qdrant down. (The pinned one has run already, to read the records; bash 3.2: an empty array is unbound.)
  local missing="" do_pull
  do_pull="$(should_pull_image false "$FLAG_NO_PULL" "${PIPESHUB_NO_PULL:-}")"
  for step in "$from" ${walk[@]+"${walk[@]}"}; do
    docker image inspect "qdrant/qdrant:v${step}" >/dev/null 2>&1 && continue
    if [[ "$do_pull" == true ]]; then
      info "Pulling qdrant/qdrant:v${step}..."
      docker pull -q "qdrant/qdrant:v${step}" >/dev/null && continue
    fi
    missing+=" qdrant/qdrant:v${step}"
  done
  [[ -z "$missing" ]] || die "The Qdrant upgrade needs images this host does not have$([[ "$do_pull" == true ]] && echo " and could not pull" || echo " (--no-pull)"):${missing}. docker pull them, or docker load them on an air-gapped host, and run install.sh again. Nothing was stopped or changed."
  # 1.x ran Qdrant 1.15: from here on that install cannot go back (refuse_return_to_1x).
  if (( from_minor == 15 )); then
    warn "After this upgrade PipesHub cannot go back to 1.x without a backup of all its volumes and this folder from before it."
    warn "If you have none, stop here (Ctrl-C) and make one: https://github.com/pipeshub-ai/pipeshub-ai/blob/main/deployment/docker-compose/ADVANCED_DEPLOYMENT.md#going-back-to-1x"
  fi
  # Sized and asked before anything is stopped: an operator who declines here leaves PipesHub running as it was.
  # (Sizing a running volume read-only is only an estimate of the copy, which is taken once it is stopped.)
  need="$(docker run --rm --network none -v "${volume}:/qdrant/storage:ro" --entrypoint du "qdrant/qdrant:v${from}" \
    -sk /qdrant/storage 2>/dev/null | cut -f1)" || need=""
  mkdir -p "$MONGO_BACKUP_DIR"
  free="$(df -Pk "$MONGO_BACKUP_DIR" | awk 'NR==2 {print $4}')"
  backup="${MONGO_BACKUP_DIR}/qdrant-${PROJECT_NAME}-${from}-$(date +%Y%m%d%H%M%S).tar"
  if [[ -z "$need" || -z "$free" ]] || (( need * 11 / 10 > free )); then
    do_backup=false
    backup=""
    warn "Not enough free space in ${MONGO_BACKUP_DIR} for a copy of ${volume} (${need:-?} KiB); upgrading without one."
    warn "A failed step leaves the volume to re-index; stop now (Ctrl-C) to free space first."
    # A one-click upgrade's confirmation did not cover going on without a copy.
    [[ "${PIPESHUB_UPDATER_RUN:-}" != 1 ]] || die "Stopped: a one-click upgrade does not upgrade Qdrant without a backup; free space and run ./install.sh --upgrade. Nothing was changed."
    $FLAG_YES || { printf "\n  ${BOLD}Upgrade Qdrant without a backup? [y/N]: ${RESET}"; read -r reply; [[ "$reply" =~ ^[Yy] ]] || die "Stopped; nothing was changed."; }
  elif ! $FLAG_YES; then
    printf "\n  ${BOLD}Copy %s (%s MiB) to %s first? [Y/n]: ${RESET}" "$volume" "$(( need / 1024 ))" "$backup"
    read -r reply
    [[ "${reply:-Y}" =~ ^[Nn] ]] && { do_backup=false; backup=""; }
  fi
  info "Stopping the app and Qdrant while the storage is upgraded..."
  "${compose_cmd[@]}" stop pipeshub-ai qdrant >/dev/null 2>&1 \
    || die "Could not stop PipesHub and Qdrant (docker compose -p ${PROJECT_NAME} stop); nothing was changed."
  # An interrupted run can leave its own probe running on the volume, which Compose does not manage. The copy and
  # every step below must be of a volume nothing has open: no running container of this project's app or Qdrant, and
  # no running container of any project that mounts the volume.
  stop_qdrant_probe
  # Each lookup on its own, its failure fatal: piped together, one that failed read as "nothing running".
  local holders="" ids filter
  for filter in "service=qdrant" "service=pipeshub-ai" "volume"; do
    if [[ "$filter" == volume ]]; then
      ids="$(docker ps -q --filter "volume=${volume}" 2>/dev/null)" || ids="!"
    else
      ids="$(docker ps -q --filter "label=com.docker.compose.project=${PROJECT_NAME}" \
        --filter "label=com.docker.compose.${filter}" 2>/dev/null)" || ids="!"
    fi
    [[ "$ids" != "!" ]] \
      || die "Could not list the containers running on ${volume} (docker ps); nothing was changed. Run install.sh again once Docker answers."
    holders+="${ids//$'\n'/ } "
  done
  [[ -z "${holders// /}" ]] \
    || die "Containers still running on ${volume} after docker compose stop (${holders% }); stop them (docker ps --filter volume=${volume}) and run install.sh again. Nothing was changed."

  # Agreed to go on: an unmarked volume gets the release this walk starts from, just before it is copied, so the copy
  # says what it holds and, restored, its own record wins over .env. Not as a finished open: that release may be a
  # guess (1.15.5), so the walk opens it again first, here and after a restore. Not before the prompts: a run stopped
  # there must leave the volume unmarked, so PIPESHUB_QDRANT_STORAGE_VERSION can still name its release.
  # The prompts can wait a long time, and another install.sh run on this project may have walked the volume meanwhile.
  # Go on only while the volume's records are the ones this run read: never write an older release over a newer one.
  marker_now="$(qdrant_volume_release "$volume" "$image" "$QDRANT_MARKER")" \
    && opened_now="$(qdrant_volume_release "$volume" "$image" "$QDRANT_OPENED")" \
    || die "Could not run ${image} to read ${volume}'s Qdrant release again. On an air-gapped host, docker load it first."
  # One change is expected, not a race: the Qdrant still running during the prompts finished opening the volume, so its
  # watcher recorded the started release as opened. Taken as the new state; any other change stops the run.
  if [[ -n "$marker_read" && "$marker_now" == "$marker_read" && "$opened_now" != "$opened" && "$opened_now" == "$marker_read" ]]; then
    opened="$opened_now"
  fi
  [[ "$marker_now" == "$marker_read" && "$opened_now" == "$opened" ]] \
    || die "${volume}'s Qdrant record changed while this run waited (it now says ${marker_now:-nothing}; another install.sh run?). This run changed nothing; run install.sh again."
  local marked_here=false
  if [[ "$from_src" != "the volume's record" ]]; then
    qdrant_volume_write "$volume" "$image" "$QDRANT_MARKER" "$from" \
      || die "Could not run ${image} to record ${volume}'s Qdrant release. On an air-gapped host, docker load it first."
    marked_here=true
  fi
  if $do_backup; then
    info "Copying ${volume} to ${backup}..."
    # --log-driver none keeps the stream out of the container's log, which would hold a second, JSON-encoded copy
    # on Docker's disk. -S: Qdrant's files are sparse; without it their holes are written out, many times the size
    # du measured above.
    if ! (umask 077; docker run --rm --log-driver none --network none -v "${volume}:/qdrant/storage:ro" \
        --entrypoint tar "qdrant/qdrant:v${from}" -C /qdrant/storage -S -cf - . >"$backup"); then
      rm -f "$backup"
      ! $marked_here || qdrant_volume_remove "$volume" "$image" "$QDRANT_MARKER" \
        || die "The copy of ${volume} failed, and the record of ${from} written on it could not be removed. Free disk space in ${MONGO_BACKUP_DIR} and run install.sh again."
      die "The copy of ${volume} failed; nothing was changed. Free disk space in ${MONGO_BACKUP_DIR} and run install.sh again."
    fi
    success "Qdrant volume copied to ${backup}"
    info "To restore it: stop Qdrant, empty ${volume}, untar the copy into it (it records ${from} itself), and run install.sh again."
  fi

  run_qdrant_step "$volume" "$from" \
    || die "Qdrant ${from} (${from_src}) could not open ${volume} to count its points. If another release last opened it, write that release into ${QDRANT_MARKER} on the volume and run install.sh again."
  if [[ -n "$baseline" ]]; then
    # The original counts: a rerun compares against them, not against what an interrupted upgrade left.
    base_from="$(printf '%s\n' "$baseline" | sed -n 1p)"
    before="$(printf '%s\n' "$baseline" | tail -n +2)"
    from="${base_from:-$from}"
    info "Qdrant ${from}: $(printf '%s\n' "$before" | grep -c . || true) collections counted when this upgrade began."
  else
    # Stopped before the message: set -e on a bare assignment would leave the probe running on the volume, silently.
    before="$(qdrant_probe_counts)" \
      || { stop_qdrant_probe; die "Qdrant ${from} opened ${volume} but did not answer every point count; nothing was upgraded. Run install.sh again."; }
    qdrant_volume_write "$volume" "$image" "$QDRANT_BASELINE" "${from}"$'\n'"${before}" \
      || die "Could not record ${volume}'s point counts before upgrading it; nothing was upgraded. Run install.sh again."
    info "Qdrant ${from}: $(printf '%s\n' "$before" | grep -c . || true) collections counted before upgrading."
  fi
  stop_qdrant_probe
  # bash 3.2 under set -u calls an empty array unbound.
  mark_started
  for step in ${walk[@]+"${walk[@]}"} "$target"; do
    if [[ "$step" == "$target" ]]; then
      run_qdrant_step "$volume" "$target" "$image" \
        || die "Qdrant ${target} did not open ${volume} within ${QDRANT_STEP_READY_SECS}s; run install.sh again to retry${backup:+, or restore ${backup}}."
    else
      run_qdrant_step "$volume" "$step" \
        || die "Qdrant ${step} did not open ${volume} within ${QDRANT_STEP_READY_SECS}s. The volume records ${step}; run install.sh again to resume from it${backup:+, or restore ${backup}}."
    fi
    after="$(qdrant_probe_counts)" \
      || { stop_qdrant_probe; die "Qdrant ${step} opened ${volume} but did not answer every point count. The volume records ${step}; run install.sh again to resume from it${backup:+, or restore ${backup}}."; }
    stop_qdrant_probe
    if [[ "$after" == "$before" ]]; then
      success "Qdrant storage opened by ${step}: $(printf '%s\n' "$after" | grep -c . || true) collections, point counts unchanged."
      continue
    fi
    if [[ "$step" == "$target" ]]; then
      error "Qdrant ${target} counts different points than ${from} did (collection points under ${from}, then ${target}):"
      diff <(printf '%s\n' "$before") <(printf '%s\n' "$after") >&2 || true
      die "Stopped before starting PipesHub${backup:+; restore ${backup}} or re-index the collections that differ."
    fi
    differed+="${step} "
    warn "Qdrant ${step} counts different points than ${from} (collection points under ${from}, then ${step}):"
    diff <(printf '%s\n' "$before") <(printf '%s\n' "$after") || true
    warn "Continuing: the counts are compared again under ${target}, which is what PipesHub runs."
  done
  # Before PipesHub writes again: a record left behind would compare the next run's counts with these old ones.
  qdrant_volume_remove "$volume" "$image" "$QDRANT_BASELINE" \
    || die "Could not clear the upgrade's count record on ${volume} (the counts matched); run install.sh again to finish."
  # Only now, with the pinned release's counts confirmed: .env must never be ahead of the volume (a copy restored after
  # a failed walk carries its own, older, record).
  persist_env_var QDRANT_STORAGE_VERSION "$target"
  [[ -z "$differed" ]] || success "Qdrant ${target} counts the same points as ${from}; ${differed% } differed only on the way."
}

# The guard in the qdrant command rewrites the volume's record as Qdrant starts; .env follows it once it has.
record_qdrant_storage_version() {
  [[ -n "$QDRANT_TARGET_VERSION" ]] || return 0
  local i opened=""
  # The opened record, not the marker: the guard writes the marker before Qdrant opens the volume, so a start that then
  # fails would leave .env naming a release that never finished opening it. Until it appears, .env keeps what it had.
  for (( i = 0; i < 120; i++ )); do
    opened="$(docker compose "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE" exec -T qdrant \
      cat "$QDRANT_OPENED" 2>/dev/null | tr -d '[:space:]')" || opened=""
    if [[ "$opened" == "$QDRANT_TARGET_VERSION" ]]; then
      persist_env_var QDRANT_STORAGE_VERSION "$opened"
      return 0
    fi
    sleep 1
  done
  warn "Qdrant ${QDRANT_TARGET_VERSION} has not recorded a finished open of its volume yet; ${ENV_FILE} keeps the release it had. Its storage guard may have refused to start it."
  warn "Its reason: docker compose -p ${PROJECT_NAME} logs qdrant"
}

# ==============================================================================
# 15. LAUNCH
# ==============================================================================
header "$(
  if $FLAG_ROTATE_SIGNING_SECRETS && $FLAG_UPGRADE; then echo 'Upgrading PipesHub and rotating signing secrets'
  elif $FLAG_ROTATE_SIGNING_SECRETS; then echo 'Rotating signing secrets'
  elif $FLAG_UPGRADE; then echo 'Upgrading PipesHub'
  else echo 'Launching PipesHub'
  fi
)"

export COMPOSE_PROFILES="${COMPOSE_PROFILES:-}"

# Determine whether to pass --build to compose up.
# IMAGE_SOURCE is read from the sourced .env (covers reuse / upgrade paths too).
_USE_BUILD=false
[[ "${IMAGE_SOURCE:-prebuilt}" == "local" ]] && _USE_BUILD=true

# One TTY check for Compose pull/up progress and the health-wait spinner below.
# curl | bash pipes stdin only; stdout stays on the terminal, so in-place
# progress is the majority install path. Forced `--progress plain` on a TTY
# prints a new line per layer tick and floods the log. Captured stdout (CI,
# tee, redirect) still gets plain so cursor-escape frames do not explode.
_is_tty=false; [[ -t 1 ]] && _is_tty=true
_PROGRESS=(--progress "$(resolve_compose_progress "$_is_tty")")

# The bundled model server, just before the start of a real launch (once the images are verified). Compose leaves a
# running service of a profile that is no longer selected: a launch without the bundled server removes this project's
# local-llm container if Docker still has one, so it does not keep the model in memory. Docker is asked, not the saved
# profiles: a --print-env-only run or a --reconfigure drops local-ai from .env with the server still running, and a
# removal that failed must be tried again on the next launch. llama.cpp reads its key once, at start, and Compose
# recreates a container for a changed configuration, not for a changed secret file: a server not started with this
# key file's contents is removed, so `up` creates it again.
prepare_local_model_server() {
  local key_sum existing profile saved=() profiles=()
  if [[ ",${COMPOSE_PROFILES:-}," != *",local-ai,"* ]]; then
    # --profile replaces COMPOSE_PROFILES, and without the saved profiles the app depends on services that are not
    # there, so Compose refuses the whole project.
    IFS=, read -r -a saved <<< "${COMPOSE_PROFILES:-}"
    for profile in ${saved[@]+"${saved[@]}"} local-ai; do [[ -z "$profile" ]] || profiles+=(--profile "$profile"); done
    # A failed lookup is tried as a removal, which says if it fails.
    existing="$(docker compose "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE" "${profiles[@]}" \
      ps -a -q local-llm 2>/dev/null)" || existing=unknown
    [[ -n "$existing" ]] || return 0
    docker compose "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE" "${profiles[@]}" rm -f -s local-llm \
      >/dev/null 2>&1 || warn "Could not remove the bundled model server (local-llm); remove it with docker compose rm -f -s local-llm."
    return 0
  fi
  key_sum="$(cksum <"$(local_llm_key_file)" 2>/dev/null)"
  [[ "$key_sum" != "$(cat "$LOCAL_LLM_KEY_STARTED" 2>/dev/null)" ]] || return 0
  if docker compose "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE" rm -f -s local-llm >/dev/null 2>&1; then
    mkdir -p "$(dirname "$LOCAL_LLM_KEY_STARTED")" && (umask 077 && printf '%s\n' "$key_sum" >"$LOCAL_LLM_KEY_STARTED")
  else
    warn "Could not replace the bundled model server (local-llm) for its new key; run docker compose up -d --force-recreate local-llm."
  fi
}

# Called before the first thing of the new version runs: a Qdrant storage upgrade, which has no way back, or the
# containers. .env names that version first, so a run that stops from here on leaves the new files and the new tag, and
# the next ./install.sh finishes it. Then tells a run that replaced the files (install.sh, rollback.sh) not to put the
# old ones back.
mark_started() {
  persist_requested_image_source
  # Before anything of 2.x opens the data: a start or a conversion that stops part way has changed it too.
  [[ "$(_unquote "$(_saved_env_val PIPESHUB_DATA_2X)")" == true ]] || persist_env_var PIPESHUB_DATA_2X true
  [[ -z "${PIPESHUB_STARTED_MARK:-}" ]] || : >"$PIPESHUB_STARTED_MARK"
}

# Every start goes through here, so none can take a stopped one (Ctrl-C, or TERM) for a failed one and carry on.
# --quiet, first: Compose's output is thrown away, and what is said about a stopped start is not.
compose_up() {
  local rc=0
  # Docker's status does not always say it was interrupted (early on it answers with an error of its own), so the
  # shell notes the signal itself.
  _SIGNALLED=""
  trap '_SIGNALLED=130' INT
  trap '_SIGNALLED=143' TERM
  if [[ "${1:-}" == --quiet ]]; then
    shift
    _compose_start "$@" >/dev/null 2>&1 || rc=$?
  else
    _compose_start "$@" || rc=$?
  fi
  trap - INT TERM
  stop_if_interrupted "$rc"
  return "$rc"
}
# The one-click upgrade folders exist before Compose mounts them, owned by whoever runs this, not created by Docker as root.
_compose_start() {
  mkdir -p "${SCRIPT_DIR}/updates/inbox" "${SCRIPT_DIR}/updates/outbox"
  mark_started
  local progress=("${_PROGRESS[@]}")
  # On a terminal Compose redraws its display, and nothing can be said beside it. So the images and containers come
  # first, with that display, and the start itself, which is what waits, prints line by line. A `create` that fails
  # leaves `up` as it was, to report the failure itself. Compose handles Ctrl-C itself and exits 130, so the shell goes
  # on: compose_up ends the run on that status.
  if [[ "${_PROGRESS[*]}" == *tty* ]]; then
    local rc=0
    docker compose "${_PROGRESS[@]}" "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE" create ${_UP_ARGS[@]+"${_UP_ARGS[@]}"} "$@" || rc=$?
    [[ -z "${_SIGNALLED:-}" ]] || return "$_SIGNALLED"
    case $rc in
      0) progress=(--progress plain) ;;
      130 | 143) return "$rc" ;;
      *) warn "Creating the containers failed (above). Trying once more as part of the start, which says what is wrong." ;;
    esac
  fi
  with_store_watch docker compose "${progress[@]}" "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE" up -d ${_UP_ARGS[@]+"${_UP_ARGS[@]}"} "$@"
}
_UP_ARGS=()
# "IMAGE PLATFORM CONTEXT DOCKERFILE PULL_POLICY" for each service Compose would start, tab-separated (a checkout's path
# may hold spaces), "-" for a blank field: PLATFORM is the service's own, and CONTEXT and DOCKERFILE its build's. A service with
# no image is the one Compose builds and names PROJECT-SERVICE. The canonical `config` output is read: service names
# at two spaces under `services:`, their keys at four, the build's at six, and a long path folded at a space onto
# lines indented deeper, which YAML joins with one space.
compose_images_and_platforms() {
  local config
  config="$(docker compose "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE" config 2>/dev/null)" || return 1
  awk -v project="$PROJECT_NAME" -v OFS='\t' '
    function value(line) { sub(/^ +[a-z_]+: */, "", line); gsub(/^["\047]|["\047]$/, "", line); return line }
    function or_dash(v) { return v != "" ? v : "-" }
    function flush() {
      if (svc != "") print (img != "" ? img : project "-" svc), or_dash(plat), or_dash(ctx), or_dash(df), or_dash(pull)
      svc = ""; img = ""; plat = ""; ctx = ""; df = ""; pull = ""; in_build = 0; fold = ""
    }
    /^[^ ]/ { flush(); in_services = ($0 == "services:"); next }
    !in_services { next }
    /^  [^ ]/ { flush(); svc = $1; sub(/:$/, "", svc); next }
    /^    [^ ]/ { in_build = ($0 == "    build:"); fold = "" }
    /^    image:/ { img = value($0) }
    /^    platform:/ { plat = value($0) }
    /^    pull_policy:/ { pull = value($0) }
    in_build && /^      [^ ]/ { fold = "" }
    in_build && /^      context:/ { ctx = value($0); fold = "ctx" }
    in_build && /^      dockerfile:/ { df = value($0); fold = "df" }
    in_build && fold != "" && /^        +[^ ]/ { line = $0; sub(/^ +/, "", line); if (fold == "ctx") ctx = ctx " " line; else df = df " " line }
    END { flush() }' <<<"$config"
}

# Whether two OS/ARCH[/VARIANT] platforms name the same one. The kernel's names for an architecture are Docker's, and
# the default variant is dropped as containerd does (amd64 v1, arm64 v8), so an image with no recorded variant is the
# default one, never any variant: an amd64 image is not amd64/v3.
platforms_match() { # args: wanted have
  local p os arch var keys=()
  for p in "$1" "$2"; do
    IFS=/ read -r os arch var <<<"$(printf '%s' "$p" | tr '[:upper:]' '[:lower:]')"
    case "$arch" in x86_64 | x86-64) arch=amd64 ;; aarch64) arch=arm64 ;; esac
    case "$arch/$var" in amd64/v1 | arm64/8 | arm64/v8 | arm64/v8.0) var="" ;; esac
    keys+=("$os/$arch/$var")
  done
  [[ "${keys[0]}" == "${keys[1]}" ]]
}

# Whether IMAGE is on this host for PLATFORM (any platform when blank). A tag inspects fine when it holds only another
# platform's image, which Compose then refuses to start for a service that asks for its own. Docker 28.1 (API 1.49)
# answers for one platform, and its answer stands. Only a CLI without the flag ("unknown flag") or an engine before
# API 1.49 ("requires API version") has the image's own platform compared instead. args: image platform
image_on_host() {
  local have err
  [[ -n "$2" ]] || { docker image inspect "$1" >/dev/null 2>&1; return; }
  err="$(docker image inspect --platform "$2" "$1" 2>&1 >/dev/null)" && return 0
  [[ "$err" == *"unknown flag"* || "$err" == *"requires API version"* ]] || return 1
  have="$(docker image inspect --format '{{.Os}}/{{.Architecture}}/{{.Variant}}' "$1" 2>/dev/null)" || return 1
  platforms_match "$2" "$have"
}

# PATH with its folder resolved (".", "..", "//" and links), relative to DIR unless absolute. args: dir path
resolved_path() {
  local p="$2" d
  [[ "$p" == /* ]] || p="$1/$p"
  d="$(CDPATH='' cd -- "$(dirname -- "$p")" 2>/dev/null && pwd -P)" || return 1
  printf '%s/%s\n' "$d" "$(basename -- "$p")"
}

# Whether the migration image IMAGE was built from this checkout: the digest its build stamped (backend/db/Dockerfile)
# is the one db/source-digest.sh gives the files the Dockerfile's source stage takes from CONTEXT. The tag alone is
# shared by every project on the Docker host and by older checkouts. Returns 2 when this checkout's digest cannot be
# taken (exporting the source stage needs BuildKit and a readable checkout), which reloading the image cannot fix.
# args: image platform context dockerfile-path
migrate_image_is_this_checkouts() {
  local out want have cid
  out="$(mktemp -d)" || return 2
  want="$(docker build --quiet --file "$4" --target source --output "type=local,dest=$out" "$3" </dev/null >/dev/null 2>&1 \
    && sh "$3/backend/db/source-digest.sh" "$out/app" 2>/dev/null)"
  rm -rf "$out"
  [[ -n "$want" ]] || return 2
  # The stamp is copied out of a created, never started, container: no process from an image not yet trusted runs.
  cid="$(docker create --pull=never --network none ${2:+--platform "$2"} "$1" </dev/null 2>/dev/null)" || return 1
  have="$(docker cp "$cid:/app/source-sha256" - </dev/null 2>/dev/null | tar -xOf - 2>/dev/null)"
  docker rm "$cid" </dev/null >/dev/null 2>&1 || true
  [[ -n "$have" && "$have" == "$want" ]]
}

# args: pulled(true|false). A run that pulled nothing starts the images on this host: with every one of them here, for
# the platform its service runs on (its own, else DOCKER_DEFAULT_PLATFORM, as Compose picks it), it builds none. An
# override may set pull_policy: build, which Compose rebuilds on every up, from the internet, which an offline host lacks:
# --no-build is then passed only when every such image is the migration image built from this checkout (each platform's,
# as one tag holds an image per platform). The shipped files set none: the migration image is the app release's. An
# image that is missing, or one of those from another checkout or not checked, is still pulled or built.
no_build_when_images_cached() {
  _UP_ARGS=()
  [[ "$1" != true ]] || return 0
  local images img platform ctx df pull key recipe rc checked="" missing="" other="" unread="" unchecked=""
  images="$(compose_images_and_platforms)" || return 0
  while IFS=$'\t' read -r img platform ctx df pull; do
    [[ "$platform" != - ]] || platform=""
    platform="${platform:-${DOCKER_DEFAULT_PLATFORM:-}}"
    [[ -n "$img" ]] || continue
    key="$img${platform:+ ($platform)}"
    if ! image_on_host "$img" "$platform"; then missing+=" $key"; continue; fi
    [[ "$df" != - ]] || df=Dockerfile
    recipe=""; [[ "$ctx" == - ]] || recipe="$(resolved_path "$ctx" "$df")" || recipe=""
    if [[ "$pull" == build && -n "$recipe" && "$recipe" == "$(resolved_path "$ctx" backend/db/Dockerfile)" ]]; then
      # the migration job and its workers run one image: checked once per platform
      [[ " $checked " != *" $img@$platform "* ]] || continue
      checked+=" $img@$platform"
      rc=0; migrate_image_is_this_checkouts "$img" "$platform" "$ctx" "$recipe" || rc=$?
      case "$rc" in 0) ;; 2) unread+=" $key" ;; *) other+=" $key" ;; esac
    elif [[ "$pull" == build ]]; then
      unchecked+=" $key"
    fi
  done <<<"$images"
  [[ -z "$missing" ]] || warn "Not on this host:${missing}. Compose pulls or builds them, which needs the internet; on an air-gapped host, docker load them first (air-gapped-install.md)."
  [[ -z "$other" ]] || warn "Built from another checkout:${other}. Compose builds it from this one, which needs the internet; on an air-gapped host, build it from this checkout and docker load it first (air-gapped-install.md)."
  [[ -z "$unread" ]] || warn "Could not check that${unread} was built from this checkout: exporting its source needs BuildKit (the docker buildx plugin) and a readable checkout, not the internet. Compose builds it, which needs the internet; on an air-gapped host, install the buildx plugin (and do not set DOCKER_BUILDKIT=0) and run again (air-gapped-install.md)."
  [[ -z "$unchecked" ]] || warn "Cannot check that${unchecked} was built from this checkout: Compose rebuilds it on every up (pull_policy: build), and only the migration image records its source. Compose builds it, which needs the internet; on an air-gapped host, set its pull_policy to missing in your override so the loaded image is used (air-gapped-install.md)."
  [[ -n "$missing$other$unread$unchecked" ]] || _UP_ARGS=(--no-build)
}
# `docker compose` for this install, to be pasted into a shell.
compose_shown() { printf 'docker compose %s -p %s --env-file %q' "$COMPOSE_FILES_SHOWN" "$PROJECT_NAME" "$ENV_FILE"; }
say_database_wait() {
  info "Each database gets up to $(( STORE_START_SECONDS / 60 )) minutes to start. A normal start takes no longer for it, and one that crashes is reported sooner."
}
# "service state health restarts-this-run exit-code", one line for each store of this project that has a container.
store_states() {
  local stores="arango etcd kafka-1 mongodb neo4j postgres qdrant redis zookeeper"
  local svc cid state health restarts code started
  for svc in $stores; do
    # A Docker that does not answer must not end the script here: the caller still has to say what to do.
    cid="$(docker compose "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE" ps -a -q "$svc" 2>/dev/null | sed -n 1p)" || cid=""
    [[ -n "$cid" ]] || continue
    state=""; health=""; restarts=""; code=""; started=""
    read -r state health restarts code started <<<"$(docker inspect --format '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} {{.RestartCount}} {{.State.ExitCode}} {{.State.StartedAt}}' "$cid" 2>/dev/null)" || true
    [[ -n "$state" ]] || continue
    printf '%s %s %s %s %s\n' "$svc" "$state" "$health" "$(restarts_this_run "$cid" "$restarts" "$started")" "$code"
  done
}

# After a failed start: which stores are why. One that is running and has not restarted may only need longer, and a
# second run then succeeds; one that exited or restarts has failed, and waiting will not help it.
report_unready_stores() {
  local svc state health restarts code how compose slow="" other=""
  compose="$(compose_shown)"
  while read -r svc state health restarts code; do
    # A paused container keeps the health it had, so it is asked about first.
    if [[ "$state" == paused ]]; then
      warn "${svc} is paused. Resume it, then run the same command again: ${compose} unpause ${svc}"
      other=1
      continue
    fi
    [[ "$health" != healthy ]] || continue
    how=""
    if [[ "$state" == restarting ]] || (( restarts > 0 )); then
      how="restarted ${restarts} times"
      [[ "$state" == running ]] || how="${how}, last exit code ${code}"
    elif [[ "$state" == exited || "$state" == dead ]]; then
      how="exit code ${code}"
    fi
    if [[ -n "$how" ]]; then
      other=1
      error "${svc} keeps stopping (${how}): it is failing, not only slow. Fix what its log shows, then run again:"
      error "  ${compose} logs ${svc}"
    elif [[ "$state" == created && "$code" != 0 ]]; then
      # A container Docker could not start stays created, with the failure's exit code; one that only waits has 0.
      other=1
      error "Docker could not start ${svc} (exit code ${code}): the message above says why. Fix that, then run the same command again."
    elif [[ "$state" == created ]]; then
      warn "${svc} was created but never started: it was waiting for another service when the start ended."
    elif [[ "$state" == running && "$health" != none ]]; then
      # One still "starting" has not failed `up`: something else did.
      [[ "$health" != unhealthy ]] || slow=1
      warn "${svc} is not ready yet. It has not stopped; a large store, or a slow disk, can need more than the $(( STORE_START_SECONDS / 60 )) minutes it gets."
      [[ "$svc" == redis && -n "${_REDIS_AOF_BACKUP:-}" ]] || warn "Nothing was deleted: its data is where it was."
      warn "When \`docker compose -p ${PROJECT_NAME} ps ${svc}\` shows healthy, run the same command again: it carries on from here."
      warn "Its progress (look there for errors too): ${compose} logs -f ${svc}"
    fi
  done < <(store_states)
  _ONLY_SLOW_STORES=""
  [[ -z "$slow" || -n "$other" ]] || _ONLY_SLOW_STORES=1
  # The one thing a start here changes in a store's data, and only when asked to: said again, after everything else.
  if [[ -n "${_REDIS_AOF_CUT:-}" ]]; then
    warn "This run repaired Redis's append-only log: the last ${_REDIS_AOF_CUT} bytes of it were cut."
    warn "The log as it was is in ${_REDIS_AOF_BACKUP:-}"
  elif [[ -n "${_REDIS_AOF_BACKUP:-}" ]]; then
    warn "This run tried to repair Redis's append-only log, and that failed. The log as it was is in ${_REDIS_AOF_BACKUP}"
  fi
}
duration_shown() { printf '%dm%02ds' $(( $1 / 60 )) $(( $1 % 60 )); }
# While a start waits: how long each store that is not healthy has been at it. Names and commands only; a log line can
# hold a secret. Called again and again by one shell, which remembers what it has said.
report_waiting_stores() { # args: seconds since the start began
  local svc state health restarts code compose since took limit
  compose="$(compose_shown)"
  limit="$(duration_shown "$STORE_START_SECONDS")"
  while read -r svc state health restarts code; do
    # One that waits for another store has not begun: its time is counted from the last look that found it so.
    if [[ "$state" == created ]]; then
      _NOT_STARTED=" ${svc}=$1${_NOT_STARTED-}"
      continue
    fi
    since=0
    if [[ "${_NOT_STARTED-}" == *" ${svc}="* ]]; then
      since="${_NOT_STARTED#*" ${svc}="}"
      since="${since%% *}"
    fi
    took=$(( $1 - since ))
    if [[ "$state" == paused ]]; then
      warn "${svc} is paused, and the start waits for it. Resume it: ${compose} unpause ${svc}"
      continue
    fi
    [[ "$health" != healthy ]] || continue
    if [[ "$state" == restarting ]] || (( restarts > 0 )); then
      warn "Waiting for ${svc}: it keeps restarting (restarted ${restarts} times, $(duration_shown "$took") so far)."
    elif [[ "$state" == exited || "$state" == dead ]]; then
      warn "Waiting for ${svc}: it has stopped (exit code ${code})."
    elif [[ "$state" != running || "$health" == none ]]; then
      continue
    elif (( took < STORE_START_SECONDS )); then
      warn "Waiting for ${svc}: $(duration_shown "$took") of up to ${limit}"
    else
      warn "Waiting for ${svc}: $(duration_shown "$took"), over its ${limit}. The start will fail soon unless it answers."
    fi
    [[ "${_LOG_SHOWN-}" != *" ${svc} "* ]] || continue
    _LOG_SHOWN="${_LOG_SHOWN- } ${svc} "
    info "  Its log: ${compose} logs -f ${svc}"
  done < <(store_states)
}

# Says, every 30 seconds, what a start is still waiting for, until it is killed or the script is gone: a background job
# ignores Ctrl-C, so it looks for the script itself.
watch_stores() {
  local after=30 every=30 began=$SECONDS next
  trap - EXIT
  # What it has said and seen is its own, whatever it inherited.
  _NOT_STARTED=""; _LOG_SHOWN=""
  set +e
  next=$after
  while kill -0 "$$" 2>/dev/null; do
    sleep 1
    (( SECONDS - began >= next )) || continue
    next=$(( next + every ))
    report_waiting_stores $(( SECONDS - began ))
  done
}

# Ends the watch and whatever it is running: a Docker that does not answer would otherwise go on holding the output of
# whoever called the installer. Only the watch and what descends from it: each is stopped, which runs no trap, before its
# children are looked for, so none can start another unseen. KILL for all: a job that has only just started still has
# this script's traps, and any other signal would run them.
stop_watch() { # args: pid
  local tree="$1" found="$1" pid
  while [[ -n "${found// /}" ]]; do
    for pid in $found; do kill -STOP "$pid" 2>/dev/null || true; done
    # Slim images have no ps; Linux says the same in /proc.
    found="$({ ps -A -o pid= -o ppid= 2>/dev/null || sed 's/^\([0-9]*\) .*) . \([0-9]*\) .*/\1 \2/' /proc/[0-9]*/stat 2>/dev/null; } \
      | awk -v tree=" $tree " 'index(tree, " " $2 " ") && !index(tree, " " $1 " ") { print $1 }' | tr '\n' ' ')" || found=""
    tree="$tree $found"
  done
  for pid in $tree; do kill -KILL "$pid" 2>/dev/null || true; done
}

# A watch whose script was killed may be waiting for a Docker that never answers, and would not look: ended from outside.
guard_watch() { # args: pid of the watch
  trap - EXIT
  set +e
  while kill -0 "$1" 2>/dev/null; do
    if ! kill -0 "$$" 2>/dev/null; then stop_watch "$1"; return 0; fi
    sleep 1
  done
}

# Runs a command that waits for the stores, with the watch beside it. The command's status and output are untouched;
# the watch writes to stderr. Only with plain progress: a display Compose redraws would wipe the lines or be torn by
# them.
with_store_watch() { # args: command...
  local watch="" guard="" rc=0
  if [[ " $* " == *" --progress plain "* ]]; then
    watch_stores </dev/null >&2 &
    watch=$!
    guard_watch "$watch" </dev/null >/dev/null 2>&1 &
    guard=$!
  fi
  "$@" || rc=$?
  if [[ -n "$watch" ]]; then
    # The guard first: it has nothing left to guard.
    # Waited for at once, or bash 5 can report the kill on the screen while stop_watch runs.
    { kill -KILL "$guard"; wait "$guard"; } 2>/dev/null || true
    stop_watch "$watch"
    wait "$watch" 2>/dev/null || true
  fi
  return "$rc"
}
# The last line of a failed start.
start_failed_advice() {
  if [[ -n "${_ONLY_SLOW_STORES:-}" ]]; then
    echo "Run the same command again once they show healthy."
  else
    echo "Fix the error above and re-run install.sh."
  fi
}
compose_logs_tail() { docker compose "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE" logs --tail 30 2>&1 || true; }

# Start the stack, healing a MongoDB rseq segfault or a damaged Redis log once if
# that is what stopped it. A segfault fails `up` within seconds rather than later: the app's
# `depends_on: mongodb: condition: service_healthy` is never satisfied, so
# compose reports "dependency failed to start" and exits non-zero long before the
# health poll could react.
#
# The retry is a full `up -d` so dependents that were created but never started
# come up too, with the caller's flags: a retry without --build would start the
# cached image after a failed build and report success. Callers `die` on a non-zero return; every failure
# message is emitted here so the prebuilt and build paths cannot drift apart.
# A start that was stopped (Ctrl-C, or TERM) has not failed: nothing is repaired and nothing is started again.
stop_if_interrupted() { # args: status of a start
  local status="${_SIGNALLED:-$1}"
  case $status in
    130 | 143)
      [[ -z "${RELEASED_NOTE:-}" ]] || warn "$RELEASED_NOTE"
      warn "Stopped. Run the same command again to carry on."
      exit "$status" ;;
  esac
}

compose_up_with_mongo_heal() {
  local label="$1"; shift
  compose_up "$@" && return 0

  local mongo_tuned=false
  if apply_mongo_rseq_tunable; then
    if compose_up "$@"; then
      success "Startup recovered after applying the MongoDB rseq tunable."
      return 0
    fi
    # A damaged Redis log may be what still stops it, so that repair is offered before giving up.
    mongo_tuned=true
  fi

  if repair_redis_aof; then
    if compose_up "$@"; then
      success "Startup recovered after repairing Redis's append-only log."
      return 0
    fi
    error "docker compose up failed again after repairing Redis's append-only log."
    compose_logs_tail
    return 1
  fi

  if $mongo_tuned; then
    error "docker compose up failed again after applying the MongoDB tunable."
    compose_logs_tail
    warn "MongoDB is still not starting, so something else is wrong. Read the logs"
    warn "above first. Do not recreate the mongo data volume yet — that destroys"
    warn "your data and will not fix a crash the tunable did not resolve."
    return 1
  fi

  error "docker compose ${label} failed. Last 30 lines of container logs:"
  compose_logs_tail
  return 1
}

# Version and commit of the checkout, as build args for the image. The running
# container has no git history, so they are read here, on the host. The version
# is the release tag on HEAD itself, empty for any other commit (the commit then
# names the build). A value already in the environment wins; a checkout without
# git leaves them empty.
export_build_info() { # args: repo_root
  local repo_root="$1" tag
  tag="$(git -C "$repo_root" describe --tags --exact-match --match 'v*' HEAD 2>/dev/null || true)"
  export APP_VERSION="${APP_VERSION:-${tag#v}}"
  export GIT_COMMIT="${GIT_COMMIT:-$(git -C "$repo_root" rev-parse HEAD 2>/dev/null || true)}"
}

# ── Image signatures and digest pins (SEC-D-04, ADR-SEC-05) ──────────────────
# Each release image is signed in CI by release-publish.yml (keyless Sigstore:
# the certificate names that workflow at a v* tag). The installer runs cosign verify on the
# exact digest it pulled and writes that digest to .env, so the
# stack runs the image it checked; a tag re-pushed on the registry changes
# nothing until the next --upgrade checks the new one.
PIPESHUB_COSIGN_IMAGE="ghcr.io/sigstore/cosign/cosign:v2.4.1@sha256:b03690aa52bfe94054187142fba24dc54137650682810633901767d8a3e15b31"
PIPESHUB_SIGNER_IDENTITY='^https://github\.com/pipeshub-ai/pipeshub-ai/\.github/workflows/release-publish\.yml@refs/tags/v[0-9]'
PIPESHUB_SIGNER_ISSUER="https://token.actions.githubusercontent.com"
# A distribution that publishes its own images names its release workflow here:
# PIPESHUB_SIGNER_REPOSITORY=owner/repo and, if it is not release-publish.yml,
# PIPESHUB_SIGNER_WORKFLOW=file.yml. They are names, not a pattern: the identity
# stays that one workflow at a v* tag under the same issuer, so no value widens it.
# warn until the first signed release is published, then require: releases
# before signing have no signature to check (RELEASE-CHECKLIST.md, SEC-D-04).
IMAGE_VERIFY_DEFAULT="warn"

image_verify_mode() { # args: requested -> require|warn|off; anything else fails closed
  local mode="${1:-$IMAGE_VERIFY_DEFAULT}"
  case "$mode" in
    require|warn|off) printf '%s\n' "$mode" ;;
    *) printf 'require\n' ;;
  esac
}

# The registry digest of a pulled image, kept with its tag for people reading
# .env: repo:tag@sha256:... Nothing when the image was built or loaded locally.
image_pinned_ref() { # args: image ref
  local ref="$1" repo line
  if [[ "$ref" == *@sha256:* ]]; then printf '%s\n' "$ref"; return 0; fi
  repo="$ref"
  [[ "${repo##*/}" == *:* ]] && repo="${repo%:*}"
  while IFS= read -r line; do
    case "${line%@*}" in
      "$repo"|"docker.io/$repo"|"docker.io/library/$repo")
        printf '%s@%s\n' "$ref" "${line#*@}"; return 0 ;;
    esac
  done < <(docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$ref" 2>/dev/null)
  return 0
}

cosign_run() { # args: cosign arguments; a host cosign if there is one, else the pinned cosign image
  if command -v cosign >/dev/null 2>&1; then cosign "$@"; return; fi
  local -a mounts=()
  [[ -n "${PIPESHUB_IMAGE_PUBKEY:-}" ]] && mounts=(-v "${PIPESHUB_IMAGE_PUBKEY}:/pipeshub-release.pub:ro")
  # bash 3.2 (macOS) stops the run on an empty "${mounts[@]}" under set -u.
  docker run --rm ${mounts[@]+"${mounts[@]}"} "$PIPESHUB_COSIGN_IMAGE" "$@"
}

signer_identity() { # -> the certificate identity regexp; fails on a malformed distribution signer
  local repo="${PIPESHUB_SIGNER_REPOSITORY:-}" workflow="${PIPESHUB_SIGNER_WORKFLOW:-release-publish.yml}"
  if [[ -z "$repo" && -z "${PIPESHUB_SIGNER_WORKFLOW:-}" ]]; then printf '%s\n' "$PIPESHUB_SIGNER_IDENTITY"; return 0; fi
  repo="${repo:-pipeshub-ai/pipeshub-ai}"
  if [[ ! "$repo" =~ ^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+$ || "$repo" == */.* || ! "$workflow" =~ ^[A-Za-z0-9_-][A-Za-z0-9_.-]*\.ya?ml$ ]]; then
    error "PIPESHUB_SIGNER_REPOSITORY must be owner/repo and PIPESHUB_SIGNER_WORKFLOW a workflow file name (got '$repo', '$workflow')."
    return 1
  fi
  printf '^https://github\\.com/%s/\\.github/workflows/%s@refs/tags/v[0-9]\n' "${repo//./\\.}" "${workflow//./\\.}"
}

verify_image_signature() { # args: repo:tag@sha256:... -> 0 when a PipesHub release signature verifies
  local ref="$1" key="${PIPESHUB_IMAGE_PUBKEY:-}" identity err
  local -a args=(verify)
  if [[ -n "$key" ]]; then
    if command -v cosign >/dev/null 2>&1; then args+=(--key "$key"); else args+=(--key /pipeshub-release.pub); fi
    # A key-signed mirror or air-gapped registry may keep no transparency log.
    [[ "${PIPESHUB_IMAGE_VERIFY_NO_TLOG:-}" == 1 ]] && args+=(--insecure-ignore-tlog=true)
  else
    identity="$(signer_identity)" || return 1
    args+=(--certificate-identity-regexp "$identity" --certificate-oidc-issuer "$PIPESHUB_SIGNER_ISSUER")
  fi
  cosign_run "${args[@]}" "$ref" >/dev/null 2>"${_COSIGN_ERR:-/dev/null}" && return 0
  # A host cosign 3 reads only the bundle format it signs with, and releases are signed with cosign 2: ask it again for
  # that format, with the same identity or key. cosign 2.4 does not know the flag, and has already given the reason.
  command -v cosign >/dev/null 2>&1 || return 1
  err="$(cosign "${args[@]}" --new-bundle-format=false "$ref" 2>&1 >/dev/null)" && return 0
  [[ "$err" == *"unknown flag"* ]] || printf '%s\n' "$err" >>"${_COSIGN_ERR:-/dev/null}"
  return 1
}

refuse_image() { # args: label ref reason
  error "Refusing to start PipesHub: the $1 image $2 $3."
  error "This run started nothing; a stack that is already running keeps its current images and your data is untouched."
  error "A failed signature check can mean the image on the registry was replaced. Do not run it."
  error "What to do: re-run install.sh in a few minutes (a release may still be publishing). If it fails again, send this output to contact@pipeshub.com."
  error "Your own build or mirror: set PIPESHUB_IMAGE_PUBKEY to the public key you signed it with, or PIPESHUB_IMAGE_VERIFY=off to skip the check."
  exit 1
}

# Prints the reference .env should pin, or nothing. Exits (refuse_image) when
# the check fails and the mode is require.
pin_release_image() { # args: label image_ref mode check(true|false)
  local label="$1" ref="$2" mode="$3" check="$4" pinned
  pinned="$(image_pinned_ref "$ref")"
  if [[ -z "$pinned" ]]; then
    [[ "$mode" == require && "$check" == true ]] && refuse_image "$label" "$ref" "has no registry digest (it was built or loaded locally), so its signature cannot be checked"
    warn "The $label image $ref has no registry digest; it runs by tag." >&2
    return 0
  fi
  if [[ "$check" != true || "$mode" == off ]]; then
    printf '%s\n' "$pinned"; return 0
  fi
  if verify_image_signature "$pinned"; then
    success "Signature verified: $label image ${pinned##*@}" >&2
  elif [[ "$mode" == require ]]; then
    [[ -s "${_COSIGN_ERR:-}" ]] && tail -n 3 "$_COSIGN_ERR" >&2
    refuse_image "$label" "$pinned" "has no valid PipesHub release signature"
  else
    warn "The $label image ${pinned} has no valid PipesHub release signature; running it because PIPESHUB_IMAGE_VERIFY=warn." >&2
  fi
  printf '%s\n' "$pinned"
}

# The shell's copy follows: .env was sourced with `set -a`, and Compose and the engine steps (engines_app_image) prefer
# the exported value to .env's, so a stale one would pull and launch the previous pin.
# persist_env_var writes .env in place, so a symlinked .env stays one and keeps its owner, and it replaces only a real
# assignment (env_assignments). Created first when absent, as the filter this replaced did.
env_file_set() { # args: key value; written as persist_env_var writes it, mode 600, and the shell's copy
  [[ -f "$ENV_FILE" ]] || : >"$ENV_FILE"
  persist_env_var "$1" "$2"
  chmod 600 "$ENV_FILE"
  printf -v "$1" '%s' "$2"
  export "${1?}"
}

# Checks the two PostgreSQL images as Compose will start them and prints the migration image's digest, to pin.
check_pg_images() { # args: mode check(true|false)
  local image pinned
  image="$(app_service_config image pipeshub-migrate)"
  pinned="$(pin_release_image migration "${image:-$(migrate_image)}" "$1" "$2")" || return 1
  # An override that names its own migration image decides what runs, so there is no digest to save for it.
  if [[ -z "$image" || "${image%%@*}" == "$(migrate_image)" ]]; then printf '%s\n' "$pinned"; fi
  # Checked, not pinned: its tag names one revision of the image, which a release never publishes again.
  image="$(app_service_config image postgres)"
  [[ -z "$image" ]] || pin_release_image PostgreSQL "$image" "$1" "$2" >/dev/null
}

# Check the pulled images and pin their digests in .env. A run that did not
# pull (--no-pull, air-gapped) pins what is cached; with --offline-bundle the
# bundle's signature and image IDs were checked before the load. A local build
# pins nothing.
pin_release_images() { # args: pulled(true|false) with_sandbox(true|false)
  local mode check="$1" app sandbox="" migrate=""
  mode="$(image_verify_mode "${PIPESHUB_IMAGE_VERIFY:-}")"
  [[ "$mode" == off ]] && warn "Image signature checks are off (PIPESHUB_IMAGE_VERIFY=off)."
  [[ "$check" != true && "$mode" != off && -z "${OFFLINE_BUNDLE:-}" ]] && warn "Images were not pulled, so their signatures were not checked here."
  _COSIGN_ERR="$(mktemp)"
  app="$(pin_release_image app "$_APP_IMAGE" "$mode" "$check")" || exit 1
  if [[ "$2" == true ]]; then
    sandbox="$(pin_release_image sandbox "$_SANDBOX_IMAGE" "$mode" "$check")" || exit 1
  fi
  if runs_migration_job; then
    # ensure_pg_images fetches one that is absent on a --no-pull run too.
    ! ${_PG_PULLED:-false} || check=true
    migrate="$(check_pg_images "$mode" "$check")" || exit 1
  fi
  rm -f "$_COSIGN_ERR"
  # Exported now, for Compose and the engine steps. Saved with the tag (persist_requested_image_source): a run that
  # stops before then must not leave one version's digest beside another's tag.
  export PIPESHUB_APP_PINNED="$app" PIPESHUB_SANDBOX_PINNED="$sandbox" PIPESHUB_MIGRATE_PINNED="$migrate"
  # These digests are the ones to keep: a pin queued to be cleared (a changed repository) would replace them at the save.
  local kv kept=()
  for kv in ${_REQUESTED_SOURCE_VARS[@]+"${_REQUESTED_SOURCE_VARS[@]}"}; do [[ "$kv" == PIPESHUB_*_PINNED=* ]] || kept+=("$kv"); done
  _REQUESTED_SOURCE_VARS=(${kept[@]+"${kept[@]}"} "PIPESHUB_APP_PINNED=$app" "PIPESHUB_SANDBOX_PINNED=$sandbox" "PIPESHUB_MIGRATE_PINNED=$migrate")
}

# ── Offline bundle (R41SUPPLY-FU-7, ADR-SEC-06 D2) ───────────────────────────
# An air-gapped host cannot ask a registry for signatures, so the release signs
# the bundle instead: a manifest naming each archive part by SHA-256 and the
# image tags it holds, signed keyless by release-publish.yml at the tag. Its Sigstore
# bundle carries the transparency-log proof, so cosign checks it with no network
# against the Sigstore trusted root this installer pins (sigstore-trusted-root.json,
# beside this script or the manifest). Nothing is loaded before every check passes.
PIPESHUB_SIGSTORE_ROOT_SHA256="6494e21ea73fa7ee769f85f57d5a3e6a08725eae1e38c755fc3517c9e6bc0b66"
OFFLINE_BUNDLE_SCHEMA="pipeshub-offline-bundle 1"

sha256_file() { # args: file -> its SHA-256
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1
  else shasum -a 256 "$1" | cut -d' ' -f1; fi
}

offline_bundle_trusted_root() { # args: manifest -> the pinned Sigstore trusted root, or nothing
  local f
  for f in "${SCRIPT_DIR}/sigstore-trusted-root.json" "$(dirname "$1")/sigstore-trusted-root.json"; do
    if [[ -f "$f" && "$(sha256_file "$f")" == "$PIPESHUB_SIGSTORE_ROOT_SHA256" ]]; then printf '%s\n' "$f"; return 0; fi
  done
  return 0
}

verify_offline_bundle_signature() { # args: manifest trusted_root -> 0 when the release's signature verifies
  local manifest="$1" root="$2" key="${PIPESHUB_IMAGE_PUBKEY:-}"
  local -a args=(verify-blob --bundle "${manifest}.sigstore.json" --new-bundle-format --offline)
  # Also with a key: without it cosign fetches Sigstore's root, and this host may have no network.
  [[ -z "$root" ]] || args+=(--trusted-root "$root")
  if [[ -n "$key" ]]; then
    args+=(--key "$key")
  else
    args+=(--certificate-identity-regexp "$PIPESHUB_SIGNER_IDENTITY" --certificate-oidc-issuer "$PIPESHUB_SIGNER_ISSUER")
  fi
  cosign "${args[@]}" "$manifest" >/dev/null 2>"${_COSIGN_ERR:-/dev/null}"
}

refuse_bundle() { # args: manifest reason
  error "Refusing the offline bundle $1: $2."
  error "Nothing was loaded and this run started nothing; a stack that is already running keeps its images and your data is untouched."
  error "What to do: copy the bundle again from the release page (the .manifest, its .sigstore.json and every part it names, into one folder) and re-run."
  error "A bundle you built and signed yourself: set PIPESHUB_IMAGE_PUBKEY to your cosign public key. PIPESHUB_IMAGE_VERIFY=off skips the signature (the checksums are still checked)."
  exit 1
}

# Verifies, then loads. Under PIPESHUB_IMAGE_VERIFY=warn a bundle is still
# required to be signed: the release signs every bundle it publishes, so an
# unsigned one did not come from it. Only off skips the signature.
load_offline_bundle() { # args: manifest mode
  local manifest="$1" mode="$2" dir root="" line name sum ref version
  [[ -f "$manifest" ]] || refuse_bundle "$manifest" "the manifest file does not exist"
  [[ "$(head -1 "$manifest")" == "$OFFLINE_BUNDLE_SCHEMA" ]] || refuse_bundle "$manifest" "it is not a PipesHub offline bundle manifest"
  dir="$(cd "$(dirname "$manifest")" && pwd)"
  if [[ "$mode" == off ]]; then
    warn "The offline bundle's signature is not checked (PIPESHUB_IMAGE_VERIFY=off); its checksums are."
  else
    [[ -f "${manifest}.sigstore.json" ]] || refuse_bundle "$manifest" "it is not signed (${manifest##*/}.sigstore.json is missing)"
    command -v cosign >/dev/null 2>&1 \
      || refuse_bundle "$manifest" "checking its signature needs cosign on this host (cosign v2.4 or newer from github.com/sigstore/cosign/releases, checked against its published checksum)"
    root="$(offline_bundle_trusted_root "$manifest")"
    [[ -n "$root" || -n "${PIPESHUB_IMAGE_PUBKEY:-}" ]] \
      || refuse_bundle "$manifest" "sigstore-trusted-root.json is missing or is not the one this installer pins (sha256 ${PIPESHUB_SIGSTORE_ROOT_SHA256})"
    _COSIGN_ERR="$(mktemp)"
    if ! verify_offline_bundle_signature "$manifest" "$root"; then
      [[ -s "$_COSIGN_ERR" ]] && tail -n 3 "$_COSIGN_ERR" >&2
      rm -f "$_COSIGN_ERR"
      refuse_bundle "$manifest" "its signature is not a PipesHub release signature"
    fi
    rm -f "$_COSIGN_ERR"
    success "Signature verified: offline bundle ${manifest##*/}"
  fi
  version="$(sed -n 's/^version \([A-Za-z0-9._-]*\)$/\1/p' "$manifest" | sed -n 1p)"
  [[ -n "$version" ]] || refuse_bundle "$manifest" "it names no version"
  [[ -z "${IMAGE_TAG:-}" || "$IMAGE_TAG" == "$version" ]] \
    || refuse_bundle "$manifest" "it holds version ${version}, but this install asks for ${IMAGE_TAG}"
  local -a parts=()
  while read -r line name sum; do
    [[ "$line" == part ]] || continue
    [[ "$name" =~ ^[A-Za-z0-9._-]+$ ]] || refuse_bundle "$manifest" "it names a part outside its folder ($name)"
    [[ -f "$dir/$name" ]] || refuse_bundle "$manifest" "the part $name is missing"
    [[ "$(sha256_file "$dir/$name")" == "$sum" ]] || refuse_bundle "$manifest" "the part $name does not match its checksum"
    parts+=("$dir/$name")
  done <"$manifest"
  [[ ${#parts[@]} -gt 0 ]] || refuse_bundle "$manifest" "it names no archive"
  info "Loading the offline bundle (${#parts[@]} part(s), version ${version})..."
  cat "${parts[@]}" | gzip -dc | docker load >/dev/null || refuse_bundle "$manifest" "docker load failed"
  # The parts are the signed bytes, so what docker loaded is what the release saved; an image ID is not compared
  # because it depends on the host's image store (classic or containerd).
  while read -r line ref; do
    [[ "$line" == image ]] || continue
    docker image inspect "$ref" >/dev/null 2>&1 || refuse_bundle "$manifest" "the archive did not hold $ref"
    success "Loaded from the signed bundle: $ref"
  done <"$manifest"
}

_DO_PULL="$(should_pull_image "$_USE_BUILD" "$FLAG_NO_PULL" "${PIPESHUB_NO_PULL:-}")"
# Rotation without --upgrade must not refresh images; the operator asked only
# to replace signing secrets.
if $FLAG_ROTATE_SIGNING_SECRETS && ! $FLAG_UPGRADE; then
  _DO_PULL=false
fi
# Pinning a specific tag (--version / PIPESHUB_VERSION) still benefits from the
# pull: it fetches exactly that immutable tag rather than a moving :latest, so
# reproducibility is preserved while a stale local copy is corrected.
_APP_IMAGE="${APP_IMAGE_REPO}:${IMAGE_TAG:-latest}"
_SANDBOX_IMAGE="${SANDBOX_DOCKER_IMAGE:-pipeshubai/pipeshub-sandbox:${IMAGE_TAG:-latest}}"

# Only --upgrade or --version moves an install to another image. Any other run of an existing install pulls nothing
# and keeps the digests .env pins, or a rolling tag (slim, latest) would cross a release on a restart.
_KEEP_VERSION=false
if $ENV_EXISTS && ! $INSTALL_SEPARATE && ! $FLAG_UPGRADE && ! $_USE_BUILD && [[ -z "$OFFLINE_BUNDLE" \
    && -z "${CLI_VERSION}${PIPESHUB_VERSION:-}" && -n "$_PRE_TAG" && "$_PRE_TAG" == "${IMAGE_TAG:-}" \
    && "${_PRE_IMAGE:-$DEFAULT_APP_IMAGE_REPO}" == "$APP_IMAGE_REPO" \
    && "${_PRE_MIGRATE_IMAGE:-$DEFAULT_MIGRATE_IMAGE_REPO}" == "${PIPESHUB_MIGRATE_IMAGE:-$DEFAULT_MIGRATE_IMAGE_REPO}" ]]; then
  _KEEP_VERSION=true
  _DO_PULL=false
  # A rewritten .env (--reconfigure) has no pins; the ones it had still name the images that run.
  [[ -z "$_PRE_APP_PIN" ]] || env_file_set PIPESHUB_APP_PINNED "$_PRE_APP_PIN"
  [[ -z "$_PRE_SANDBOX_PIN" ]] || env_file_set PIPESHUB_SANDBOX_PINNED "$_PRE_SANDBOX_PIN"
  [[ -z "$_PRE_MIGRATE_PIN" ]] || env_file_set PIPESHUB_MIGRATE_PINNED "$_PRE_MIGRATE_PIN"
  info "Keeping the installed version (${IMAGE_TAG}). To move to a newer one: ./install.sh --upgrade"
fi

if project_has_pinned_container_names; then
  warn_pinned_container_rename
fi

# The app image, or another the start needs, is neither pulled nor on this machine, so nothing could start: stop before its
# tag is saved and before anything runs. A .env this run rewrote is put back, as is the digest an earlier run pinned.
refuse_missing_app_image() { # args: image [what it is]
  if [[ -n "${_backup:-}" ]]; then
    write_env_file "$ENV_FILE" <"$_backup" || die "Could not put ${ENV_FILE} back: copy ${_backup} over it."
    info "${ENV_FILE} is back as it was before this run."
  else
    env_file_set PIPESHUB_APP_PINNED "$_app_pin_before"
    env_file_set PIPESHUB_SANDBOX_PINNED "$_sandbox_pin_before"
    env_file_set PIPESHUB_MIGRATE_PINNED "$_migrate_pin_before"
  fi
  error "The ${2:-app} image $1 could not be pulled and is not on this machine."
  error "This run started nothing; a stack that is already running keeps its version and your data is untouched."
  error "What to do: check the version and the network, then run ./install.sh --upgrade --version TAG."
  error "Tags: https://hub.docker.com/r/pipeshubai/pipeshub-ai/tags. On an air-gapped host, load the image first (docker load) and add --no-pull."
  exit 1
}

# The PostgreSQL images a prebuilt install starts are the release's. Left to `up`, one that is absent would be built from
# whatever checkout is here, and the migration job would then apply that checkout's schema under a released app.
ensure_pg_images() { # sets _PG_PULLED when it pulled one
  local svc image
  _PG_PULLED=false
  runs_migration_job || return 0
  for svc in pipeshub-migrate postgres; do
    image="$(app_service_config image "$svc")"
    [[ -n "$image" ]] && ! docker image inspect "$image" >/dev/null 2>&1 || continue
    # A checkout ahead of the last release builds its own PostgreSQL revision: the tag names what is in it.
    [[ "$svc" != postgres || ! -f "${SCRIPT_DIR}/postgres/Dockerfile" ]] || continue
    # As for the app image: a rolling tag is the newest release's, whose schema the app that is here may not know.
    if $_KEEP_VERSION && [[ "$image" == "$(migrate_image)" && "${IMAGE_TAG:-latest}" =~ ^(latest|slim)$ ]]; then
      die "The migration image of this install (${image}) is no longer on this machine, and pulling '${IMAGE_TAG:-latest}' may give a newer release. Nothing was started. Run ./install.sh --upgrade, or ./install.sh --version X.Y.Z for a particular one."
    fi
    info "The ${svc} image ${image} is not on this machine; pulling it..."
    docker compose "${_PROGRESS[@]}" "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE" pull "$svc" 2>&1 \
      || refuse_missing_app_image "$image" "$svc"
    _PG_PULLED=true
  done
}

# Notes the release running now in .pipeshub-image-history before another one replaces it, so that rollback.sh can go
# back to it (a one-click upgrade does the same in pipeshub-updater.sh). A rolling tag (slim, latest) would not go
# back, so the release itself is written. Without a running app: the tag still saved in .env.
record_previous_image() {
  local cid ref version="" next prev history="${SCRIPT_DIR}/.pipeshub-image-history"
  local label='{{ index .Config.Labels "org.opencontainers.image.version" }}'
  prev="$(env_unquoted IMAGE_TAG)"
  cid="$(docker ps -q --filter "label=com.docker.compose.project=${PROJECT_NAME}" \
    --filter "label=com.docker.compose.service=pipeshub-ai" 2>/dev/null | sed -n 1p)" || cid=""
  if [[ -n "$cid" ]]; then
    [[ "$(docker inspect "$cid" --format '{{.Image}}' 2>/dev/null)" != "$(docker image inspect "$_APP_IMAGE" --format '{{.Id}}' 2>/dev/null)" ]] || return 0
    version="$(docker inspect "$cid" --format "$label" 2>/dev/null)" || version=""
    [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || version=""
    next="$(docker image inspect "$_APP_IMAGE" --format "$label" 2>/dev/null)" || next=""
    [[ -z "$version" || "$version" != "$next" ]] || return 0
    ref="$(docker inspect "$cid" --format '{{.Config.Image}}' 2>/dev/null)" || ref=""
    ref="${ref%%@*}"
    if [[ "${ref##*/}" == *:* ]]; then prev="${ref##*:}"; fi
  fi
  case "$prev" in
    slim) prev="${version:+${version}-slim}" ;;
    latest) prev="$version" ;;
  esac
  [[ -n "$prev" && "$prev" != "${IMAGE_TAG:-latest}" ]] || return 0
  [[ "$(tail -n 1 "$history" 2>/dev/null | cut -d' ' -f2)" != "$prev" ]] || return 0
  printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$prev" >> "$history" \
    || warn "Could not write ${history}; ./rollback.sh will need the version to go back to (${prev})."
}

# A service this run's files no longer run keeps the container an earlier run started, ports and all: `up` leaves it.
# The HTTPS proxy goes when its file does, and the sandbox broker's services when the files rule the broker out. A caddy
# that docker-compose.https.yml did not create is the operator's own and stays, and so do volumes.
# With "before-start": only those holding a host port this run publishes, which the start would otherwise fail on, on
# every run. The rest wait for a start that succeeded, so a failed one does not also take HTTPS away.
RELEASED_NOTE=""
remove_withdrawn_containers() { # args: [before-start]
  local services svc ids wanted="" id
  local -a withdrawn=(caddy)
  ! no_broker_override || withdrawn+=(sandbox-broker egress-proxy)
  services="$(docker compose "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE" config --services 2>/dev/null)" \
    || return 0
  [[ -n "$services" ]] || return 0
  if [[ "${1:-}" == before-start ]]; then
    wanted="$(docker compose "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE" config 2>/dev/null \
      | sed -n 's/^ *published: "\{0,1\}\([0-9][0-9]*\)"\{0,1\}$/\1/p')" || return 0
    [[ -n "$wanted" ]] || return 0
  fi
  for svc in "${withdrawn[@]}"; do
    ! grep -qxF -- "$svc" <<<"$services" || continue
    ids="$(docker ps -a --filter "label=com.docker.compose.project=${PROJECT_NAME}" \
      --filter "label=com.docker.compose.service=${svc}" \
      --format '{{.ID}} {{.Label "com.docker.compose.project.config_files"}}' 2>/dev/null)" || ids=""
    [[ "$svc" != caddy ]] || ids="$(sed -n '/docker-compose\.https\.yml/p' <<<"$ids")"
    ids="$(cut -d' ' -f1 <<<"$ids")"
    if [[ -n "$wanted" ]]; then
      ids="$(for id in $ids; do
        ! docker port "$id" 2>/dev/null | sed 's/.*://' | grep -xF -f <(printf '%s\n' "$wanted") >/dev/null || echo "$id"
      done)"
    fi
    [[ -n "$ids" ]] || continue
    if [[ -n "$wanted" ]]; then
      # --build has not built yet: nothing goes for images that do not exist.
      ! $_USE_BUILD || docker compose "${_PROGRESS[@]}" "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE" build \
        || die "Fix the build error above and re-run install.sh. Nothing was removed."
      RELEASED_NOTE="The ${svc} container was removed before the start, because it held a port this run publishes."
      [[ "$svc" != caddy ]] \
        || RELEASED_NOTE+=" HTTPS is off. To get it back, move APP_PORT off 80 and 443 and add docker-compose.https.yml to PIPESHUB_COMPOSE_OVERRIDES."
      warn "$RELEASED_NOTE"
    fi
    # shellcheck disable=SC2086 # one id per line
    if docker rm -f $ids >/dev/null 2>&1; then info "Removed the ${svc} container: this run's Compose files do not run it."
    else warn "Could not remove the ${svc} container, which this run's Compose files do not run; remove it with docker rm -f."; fi
  done
}

# PIPESHUB_PG_METRICS=off drops the exporters' profile, but Compose leaves the containers of a profile that is off
# running: this project's own are removed here.
remove_metrics_exporters_if_off() {
  [[ "$PG_METRICS_CHOICE" == off ]] || return 0
  local svc ids
  for svc in postgres-exporter pgbouncer-exporter; do
    ids="$(docker ps -aq --filter "label=com.docker.compose.project=${PROJECT_NAME}" \
      --filter "label=com.docker.compose.service=${svc}" 2>/dev/null)" || ids=""
    [[ -n "$ids" ]] || continue
    # shellcheck disable=SC2086 # one id per line
    if docker rm -f $ids >/dev/null 2>&1; then info "Removed ${svc} (PIPESHUB_PG_METRICS=off)."
    else warn "Could not remove ${svc}, which PIPESHUB_PG_METRICS=off turns off; remove it with docker rm -f."; fi
  done
}

# MongoDB's one-time fixes, which can stop the app and change its data: run once the images are verified, so a refused
# image leaves a running deployment and its data as they were (refuse_image says so), and before anything starts.
prepare_mongo_for_launch() {
  ensure_mongo_root_user
  migrate_mongo_to_replset
  # Baseline before anything starts, so the post-start checks below can tell a
  # crash loop from restarts this run had nothing to do with.
  snapshot_mongo_restarts
  snapshot_restarts
}

# A value the files require and .env does not have stops every compose call: said once, with Compose's own message,
# before a pull or a build fails for it and blames the image.
if ! docker compose "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE" config -q; then
  die "Compose cannot read this configuration (its message is above). This run pulled and started nothing; a stack that is already running is left as it is."
fi
warn_moved_stores

if $_USE_BUILD; then
  $FLAG_UPGRADE && info "Rebuilding image from source for tag: ${IMAGE_TAG:-local}..."
  info "Building image from source and starting containers..."
  info "(This may take 10–30+ minutes on first run)"
  export_build_info "$(cd "${SCRIPT_DIR}/../../" && pwd)"
  # A local build has no registry digest or release signature to pin. Cleared before any build: Compose tags the
  # build with the service's image, and a pinned digest there is a tag Docker refuses. Saved with the tag, once the run
  # can no longer be declined.
  export PIPESHUB_APP_PINNED="" PIPESHUB_SANDBOX_PINNED="" PIPESHUB_MIGRATE_PINNED=""
  _REQUESTED_SOURCE_VARS+=(PIPESHUB_APP_PINNED= PIPESHUB_SANDBOX_PINNED= PIPESHUB_MIGRATE_PINNED=)
  # The broker runs from the app image, and the CA bundle is cut from it, so build it before anything starts.
  if [[ "$SANDBOX_PLAN" == "migrate" || -f "$CA_COMPOSE_FILE" ]]; then
    docker compose "${_PROGRESS[@]}" "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE" build pipeshub-ai \
      || die "Fix the build error above and re-run install.sh."
    ensure_ca_bundle "$_APP_IMAGE"
  fi
  engines_gvisor_request build
  # Before anything starts: Compose would start the pinned Qdrant on storage the walk has not yet upgraded. Before
  # MongoDB's fixes too: the walk can still be declined at its backup prompt, and MongoDB's cannot be undone.
  preflight_gvisor_engines
  upgrade_qdrant_storage
  say_database_wait
  prepare_mongo_for_launch
  persist_requested_image_source
  prepare_sandbox_plane
  if $ENGINES_REQUESTED; then engines_prepare_for_launch build; fi
  prefetch_private_models --build
  prepare_local_model_server
  remove_withdrawn_containers before-start
  if ! compose_up_with_mongo_heal "up --build" --build; then
    [[ -z "$RELEASED_NOTE" ]] || warn "$RELEASED_NOTE"
    report_unready_stores
    die "$(start_failed_advice)"
  fi
else
  _app_pin_before="$(env_unquoted PIPESHUB_APP_PINNED)"
  _sandbox_pin_before="$(env_unquoted PIPESHUB_SANDBOX_PINNED)"
  _migrate_pin_before="$(env_unquoted PIPESHUB_MIGRATE_PINNED)"
  _KEEP_PINS=false
  if $_KEEP_VERSION && [[ -n "$_app_pin_before" ]]; then _KEEP_PINS=true; fi
  if ! $_KEEP_PINS; then
    # The pull must fetch the tag, not the digest an earlier run pinned.
    export PIPESHUB_APP_PINNED="" PIPESHUB_SANDBOX_PINNED="" PIPESHUB_MIGRATE_PINNED=""
  fi
  if [[ "$_DO_PULL" == true ]]; then
    info "Refreshing the PipesHub images ($_APP_IMAGE$([ "${DEPLOY_TYPE:-}" = "eval" ] || echo ", $_SANDBOX_IMAGE"))... (pass --no-pull to keep cached images)"
    # App and sandbox images share the moving IMAGE_TAG (often :latest). Infra
    # images use pinned tags and are fetched by `up -d` when absent.
    # A pull failure is non-fatal when an image is already cached, so a flaky
    # network or a temporary registry outage does not block a working install.
    # Eval does not start the sandbox profile, so skip that pull.
    _PULL_SERVICES=(pipeshub-ai)
    [[ ",${COMPOSE_PROFILES:-}," == *",sandbox,"* ]] && _PULL_SERVICES+=(sandbox-image)
    ! runs_migration_job || _PULL_SERVICES+=(pipeshub-migrate postgres)
    if ! docker compose "${_PROGRESS[@]}" \
        "${COMPOSE_FILES[@]}" \
        -p "$PROJECT_NAME" \
        --env-file "$ENV_FILE" \
        pull "${_PULL_SERVICES[@]}" 2>&1; then
      _app_image_used="$(app_service_config image)"
      docker image inspect "${_app_image_used:-$_APP_IMAGE}" >/dev/null 2>&1 \
        || refuse_missing_app_image "${_app_image_used:-$_APP_IMAGE}"
      _cached=true
      docker image inspect "$_APP_IMAGE" >/dev/null 2>&1 || _cached=false
      if [[ ",${COMPOSE_PROFILES:-}," == *",sandbox,"* ]]; then
        docker image inspect "$_SANDBOX_IMAGE" >/dev/null 2>&1 || _cached=false
      fi
      if $_cached; then
        warn "Could not refresh images; continuing with cached copies if present."
      else
        warn "Could not pull a required image and it is not cached locally — the next step may fail."
        warn "On an air-gapped host, preload the image (docker load) and re-run with --no-pull."
      fi
    fi
  else
    if [[ -n "$OFFLINE_BUNDLE" ]]; then
      load_offline_bundle "$OFFLINE_BUNDLE" "$(image_verify_mode "${PIPESHUB_IMAGE_VERIFY:-}")"
    elif $_KEEP_VERSION; then
      info "Using the installed images; nothing is pulled."
    elif $FLAG_ROTATE_SIGNING_SECRETS && ! $FLAG_UPGRADE; then
      info "Skipping image refresh; rotating signing secrets only."
    else
      info "Skipping image refresh; using locally cached images (--no-pull)."
    fi
    # Compose would pull an absent app image itself while starting; here a pull that fails still leaves everything as it was.
    _app_image_used="$(app_service_config image)"
    if ! docker image inspect "${_app_image_used:-$_APP_IMAGE}" >/dev/null 2>&1; then
      # A pinned digest is the same image wherever it is pulled from; a rolling tag alone is whatever is newest.
      if $_KEEP_VERSION && ! $_KEEP_PINS && [[ "${IMAGE_TAG:-latest}" =~ ^(latest|slim)$ ]]; then
        die "The image of this install (${_APP_IMAGE}) is no longer on this machine, and pulling '${IMAGE_TAG:-latest}' may give a newer release. Nothing was started. Run ./install.sh --upgrade, or ./install.sh --version X.Y.Z for a particular one."
      fi
      info "The app image ${_app_image_used:-$_APP_IMAGE} is not on this machine; pulling it..."
      docker compose "${_PROGRESS[@]}" "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE" pull pipeshub-ai 2>&1 \
        || refuse_missing_app_image "${_app_image_used:-$_APP_IMAGE}"
    fi
  fi
  # The image that is about to start: a rolling tag, pulled or cached, can turn out to be of 1.x.
  if ! judge_override_image "${IMAGE_TAG:-latest}" || [[ -n "${CLI_VERSION:-${PIPESHUB_VERSION:-}}" ]]; then
    refuse_return_to_1x "${IMAGE_TAG:-latest}" "${PIPESHUB_APP_PINNED:-$_APP_IMAGE}"
    [[ "${IMAGE_SOURCE:-}" == local ]] || refuse_1x "${IMAGE_TAG:-latest}" "${PIPESHUB_APP_PINNED:-$_APP_IMAGE}" true
  fi
  ensure_pg_images
  if ! $_KEEP_PINS; then
    pin_release_images "$_DO_PULL" "$([[ ",${COMPOSE_PROFILES:-}," == *",sandbox,"* ]] && echo true || echo false)"
  else
    _verify_mode="$(image_verify_mode "${PIPESHUB_IMAGE_VERIFY:-}")"
    [[ "$_verify_mode" != require ]] || pin_release_image app "$_app_pin_before" require true >/dev/null || exit 1
    if runs_migration_job && { $_PG_PULLED || [[ "$_verify_mode" == require ]]; }; then
      _migrate_pin="$(check_pg_images "$_verify_mode" true)" || exit 1
      _REQUESTED_SOURCE_VARS+=("PIPESHUB_MIGRATE_PINNED=$_migrate_pin")
      export_requested_image_source
    fi
  fi
  # After the signature check, so the bundle is never cut from an image that failed it.
  ensure_ca_bundle "${PIPESHUB_APP_PINNED:-$_APP_IMAGE}"
  # After the images are verified (a refused image must leave the running deployment and its storage untouched) and
  # before anything starts (Compose would start the pinned Qdrant on storage the walk has not yet upgraded). Before
  # MongoDB's fixes too: the walk can still be declined at its backup prompt, and MongoDB's conversion cannot be undone.
  engines_gvisor_request
  preflight_gvisor_engines
  # While the app still runs, which says what it is on; a storage upgrade stops it.
  record_previous_image
  upgrade_qdrant_storage
  say_database_wait
  prepare_mongo_for_launch
  persist_requested_image_source
  prepare_sandbox_plane
  if $ENGINES_REQUESTED; then engines_prepare_for_launch; fi
  prefetch_private_models
  info "Starting containers..."
  no_build_when_images_cached "$_DO_PULL"
  prepare_local_model_server
  remove_withdrawn_containers before-start
  if ! compose_up_with_mongo_heal "up"; then
    [[ -z "$RELEASED_NOTE" ]] || warn "$RELEASED_NOTE"
    update_helper --remove-if-off
    report_unready_stores
    die "$(start_failed_advice)"
  fi
fi
remove_metrics_exporters_if_off
remove_withdrawn_containers
engines_check_broker_after_launch

if $FLAG_UPGRADE && ! $ENGINES_REQUESTED && ! $FLAG_DISABLE_ENGINES && [[ "$(env_unquoted PIPESHUB_ENGINES)" == on ]]; then
  info "Coding engines are on. When a release pins new engine versions, ./install.sh --enable-engines builds their images."
fi

# Node loads signing secrets at process start. Force-recreate the app container
# so a running stack cannot keep the old JWT/cookie keys in memory.
if $FLAG_ROTATE_SIGNING_SECRETS; then
  info "Recreating the app container so it applies the new signing secrets..."
  if ! docker compose "${_PROGRESS[@]}" \
      "${COMPOSE_FILES[@]}" \
      -p "$PROJECT_NAME" \
      --env-file "$ENV_FILE" \
      up -d --force-recreate --no-deps pipeshub-ai; then
    die "Failed to recreate pipeshub-ai after writing ROTATE_SIGNING_SECRETS. Signing secrets may not have rotated."
  fi
fi
if $FLAG_REMOVE_CA_CERTS; then
  remove_ca_files
fi
record_qdrant_storage_version

# ==============================================================================
# 16. HEALTH WAIT
# Uses compose exec so curl and python3 run inside the app service — no host deps.
# ==============================================================================
header "Waiting for PipesHub to become healthy"

printf "  (May take up to %ds on first start — embedding model may need to download)\n\n" "$HEALTH_WAIT_SECS"

CONTAINER_HEALTHY=false
HOST_REACHABLE=false

# Confirm the app port is reachable from the host — not just healthy inside the
# container. This catches port-publish, firewall, and reverse-proxy problems
# that leave the UI unreachable even though every service reports healthy.
# If neither curl nor wget is available we cannot verify, so we do not block.
check_host_reachable() {
  if command -v curl >/dev/null 2>&1; then
    curl -sf "http://localhost:${APP_PORT}/api/v1/health/services" -o /dev/null 2>/dev/null
  elif command -v wget >/dev/null 2>&1; then
    wget -q -O /dev/null "http://localhost:${APP_PORT}/api/v1/health/services" 2>/dev/null
  else
    return 0
  fi
}

# A container that has restarted several times is broken in a way the stack can't
# recover from on its own — it is crashing (e.g. SIGSEGV) or being killed (e.g.
# OOM). Report any such container (by the compose project label, so profile-gated
# services are included) with its restart count and last exit code so the failure
# names the actual symptom instead of guessing a cause. exit 137 = killed (often
# OOM), 139 = segfault. Output is one indented line per offending container.
CRASH_LOOP_THRESHOLD=4
crash_looping_containers() {
  local id name count started exit_code
  for id in $(docker ps -aq --filter "label=com.docker.compose.project=${PROJECT_NAME}" 2>/dev/null); do
    read -r count started < <(docker inspect "$id" --format '{{.RestartCount}} {{.State.StartedAt}}' 2>/dev/null \
      || echo 0 -)
    count="$(restarts_this_run "$id" "${count:-0}" "$started")"
    if [[ "${count:-0}" -ge "$CRASH_LOOP_THRESHOLD" ]]; then
      name="$(docker inspect "$id" --format '{{.Name}}' 2>/dev/null | sed 's#^/##')"
      exit_code="$(docker inspect "$id" --format '{{.State.ExitCode}}' 2>/dev/null || echo '?')"
      printf '    - %s (%s restarts, last exit %s)\n' "$name" "$count" "${exit_code:-?}"
    fi
  done
}

# Poll until healthy or the deadline passes. Uses _is_tty from launch (same
# flag as Compose progress). On a TTY, redraw a single spinner line in place;
# when stdout is captured (CI, tee, redirect) emit a sparse heartbeat instead.
ELAPSED=0
CHECK_EVERY=5
HEARTBEAT_EVERY=30
START_TS=$SECONDS
_spinner=('⠋' '⠙' '⠹' '⠸' '⠼' '⠴' '⠦' '⠧' '⠇' '⠏')
_spin=0
_CRASH_REPORT=""

while (( ELAPSED < HEALTH_WAIT_SECS )); do
  if (( ELAPSED % CHECK_EVERY == 0 )) && app_is_healthy; then
    CONTAINER_HEALTHY=true
    break
  fi
  # After a grace period for normal startup churn (e.g. Kafka waiting on
  # Zookeeper), give up early if a container is clearly restart-looping — it will
  # not recover on its own, so there is no point waiting out the full timeout.
  if (( ELAPSED >= 90 && ELAPSED % 15 == 0 )); then
    _CRASH_REPORT="$(crash_looping_containers)"
    # A MongoDB rseq segfault has a known one-line fix. Apply it and keep
    # waiting instead of failing an install that is one restart from working.
    if [[ -n "$_CRASH_REPORT" ]] && apply_mongo_rseq_tunable; then
      # Full `up -d`, not `--force-recreate mongodb`: dependents that never
      # started will not appear just because mongodb was recreated.
      if compose_up --quiet; then
        _CRASH_REPORT=""
        # Extend the deadline, never shorten it: at t=90 a bare ELAPSED+180
        # would cut the default 420s wait down to 270.
        _healed_deadline=$(( ELAPSED + MONGO_HEAL_GRACE_SECS ))
        if (( _healed_deadline > HEALTH_WAIT_SECS )); then
          HEALTH_WAIT_SECS=$_healed_deadline
        fi
        success "MongoDB restarted with the rseq tunable; waiting for it to settle."
      fi
    fi
    [[ -n "$_CRASH_REPORT" ]] && break
  fi
  if $_is_tty; then
    printf "\r  ${CYAN}%s${RESET} Starting services… ${BOLD}%ds${RESET} elapsed (timeout %ds)  " \
      "${_spinner[_spin]}" "$ELAPSED" "$HEALTH_WAIT_SECS"
    _spin=$(( (_spin + 1) % ${#_spinner[@]} ))
    sleep 1
    ELAPSED=$(( ELAPSED + 1 ))
  else
    (( ELAPSED % HEARTBEAT_EVERY == 0 )) && \
      printf "  … still starting (%ds / %ds)\n" "$ELAPSED" "$HEALTH_WAIT_SECS"
    sleep "$CHECK_EVERY"
    ELAPSED=$(( ELAPSED + CHECK_EVERY ))
  fi
done

# Final probe: the app may have crossed the line within the last interval; do not
# report a false "not ready" verdict if it is in fact serving now.
if ! $CONTAINER_HEALTHY && app_is_healthy; then CONTAINER_HEALTHY=true; fi

# Erase the spinner line so the result prints cleanly.
$_is_tty && printf "\r\033[K"

# Said whether or not this start is healthy: the next run no longer has the profile to say it from. The copy is made as
# the app starts, so the record can name Redis by now.
if [[ "${ETCD_CAN_GO:-false}" == true ]] || { [[ "${ETCD_COPY_PENDING:-false}" == true && "$(recorded_kv_store)" == redis ]]; }; then
  say_etcd_can_go
fi

if $CONTAINER_HEALTHY; then
  success "PipesHub services are healthy (ready in $(( SECONDS - START_TS ))s)."
  if check_host_reachable; then
    HOST_REACHABLE=true
  else
    warn "Services are healthy inside the container, but http://localhost:${APP_PORT} is not reachable from this host."
    warn "This is usually a port-publish, firewall, or reverse-proxy issue."
    warn "  docker compose ${COMPOSE_FILES_SHOWN} -p ${PROJECT_NAME} logs -f pipeshub-ai"
  fi

  # "Healthy" is not the same as "stable". A segfaulting MongoDB is healthy in
  # the gaps between crashes, and those gaps are long enough to satisfy the app's
  # depends_on and to pass the poll above -- so the install reports success and
  # walks away from a database that restarts every ~25s, dropping every
  # connection each time. Restarts are the signal the health check cannot see.
  _mongo_restarts="$(mongo_restart_delta)"
  if (( _mongo_restarts > 0 )); then
    if apply_mongo_rseq_tunable; then
      if compose_up --quiet; then
        # The restart drops the stack briefly. Do not let the banner claim ready
        # while it is still coming back.
        _heal_wait=0
        while (( _heal_wait < 120 )) && ! app_is_healthy; do
          sleep 5
          _heal_wait=$(( _heal_wait + 5 ))
        done
        if app_is_healthy; then
          success "MongoDB restarted ${_mongo_restarts}x on exit 139; applied the tunable and restarted the stack."
        else
          CONTAINER_HEALTHY=false
          warn "Applied the MongoDB tunable and restarted, but the stack has not come back healthy."
          warn "  docker compose ${COMPOSE_FILES_SHOWN} -p ${PROJECT_NAME} logs -f pipeshub-ai"
        fi
      else
        CONTAINER_HEALTHY=false
        warn "Applied the MongoDB tunable, but restarting the stack failed."
        warn "  docker compose ${COMPOSE_FILES_SHOWN} -p ${PROJECT_NAME} logs mongodb"
      fi
    else
      warn "MongoDB restarted ${_mongo_restarts} time(s) during this install."
      warn "The stack is healthy right now, but a database that keeps restarting"
      warn "drops every connection each time it goes. Check why:"
      warn "  docker compose ${COMPOSE_FILES_SHOWN} -p ${PROJECT_NAME} logs --tail 40 mongodb"
      warn "  exit 139 → set MONGO_GLIBC_TUNABLES=glibc.pthread.rseq=1 in .env"
      warn "  exit 137 → out of memory; raise MONGO_CACHE_GB and MONGO_MEMORY_LIMIT together"
    fi
  fi
elif [[ -n "${_CRASH_REPORT:-}" ]]; then
  error "A container keeps restarting, so the stack cannot become healthy:"
  printf "%s\n" "$_CRASH_REPORT"
  _c1="$(printf '%s' "$_CRASH_REPORT" | sed -n '1s/^[[:space:]]*-[[:space:]]*\([^ ]*\).*/\1/p')"
  _c1="${_c1:-<name>}"
  warn "A service that restarts repeatedly is crashing or being killed. Find out why:"
  warn "  docker logs --tail 50 ${_c1}"
  warn "  docker inspect ${_c1} --format 'exit={{.State.ExitCode}} oom={{.State.OOMKilled}}'"
  warn "Read the last exit code above, then:"
  # Memory hint: on Linux/WSL the host figure (free) is what matters; on
  # macOS/Windows containers run in the Docker Desktop VM, so report its
  # allocation instead. free(1)/awk do not exist on macOS in the host sense.
  if $IS_LINUX || $IS_WSL; then
    _free_mb="$(free -m 2>/dev/null | awk '/^Mem:/{print $7}')"
    [[ -n "${_free_mb:-}" ]] && warn "  (available memory right now: ${_free_mb} MB; the full stack wants ~16 GB)"
  else
    _vm_mb="$(docker_vm_mem_mb)"
    (( _vm_mb > 0 )) && warn "  (Docker Desktop VM memory: ${_vm_mb} MB; the full stack wants ~16 GB — raise it in Settings → Resources)"
  fi
  warn "  • exit 137 / oom=true → out of memory. Free RAM, or switch to the lighter"
  warn "      'slim' profile (Redis broker + KV; drops Kafka/Zookeeper): ./install.sh --reconfigure"
  warn "  • exit 139 on mongodb → set MONGO_GLIBC_TUNABLES=glibc.pthread.rseq=1 in .env and"
  warn "      re-run ./install.sh --upgrade. The installer normally applies this for you; if"
  warn "      you are seeing this, it was already set or the restart did not take. Try this"
  warn "      before touching the data volume — recreating the volume destroys your data and"
  warn "      does not fix this cause."
  warn "  • exit 139 elsewhere  → the service crashed (segfault). Usually a corrupted data"
  warn "      volume from an earlier hard kill — recreate it and re-run ./install.sh. If it"
  warn "      recurs on a fresh volume, it is an incompatible host kernel/CPU (see docker logs)."
  warn "  • anything else       → read 'docker logs' above for the specific error"
else
  warn "Health check did not pass within ${HEALTH_WAIT_SECS}s."
  warn "Services may still be starting (first start can be slow while the embedding model downloads). Check logs:"
  warn "  docker compose ${COMPOSE_FILES_SHOWN} -p ${PROJECT_NAME} logs -f pipeshub-ai"
fi

# ==============================================================================
# 16b. OUTBOUND CONNECTIVITY (warn-only — air-gapped installs are valid)
# Cloud LLMs and external connectors need container egress; local models do not.
# ==============================================================================
docker_iptables_disabled() {
  local f="/etc/docker/daemon.json"
  [[ -r "$f" ]] || return 1
  grep -qE '"iptables"[[:space:]]*:[[:space:]]*false' "$f" 2>/dev/null
}

container_has_outbound_internet() {
  app_service_is_running || return 1
  if compose_app_exec sh -c \
      'command -v curl >/dev/null 2>&1 && curl -sf -m 8 -4 -o /dev/null https://1.1.1.1/ 2>/dev/null'; then
    return 0
  fi
  compose_app_exec sh -c \
    'command -v wget >/dev/null 2>&1 && wget -q -T 8 -O /dev/null https://1.1.1.1/ 2>/dev/null'
}

warn_container_outbound_connectivity() {
  if container_has_outbound_internet; then
    return 0
  fi
  warn "PipesHub container cannot reach the public internet."
  warn "  Cloud LLMs (Gemini, OpenAI, …) and external connectors will not work until container egress is fixed."
  warn "  Local models (Ollama, LM Studio, built-in embeddings) still work — air-gapped installs are supported."
  if docker_iptables_disabled; then
    warn "  Detected: /etc/docker/daemon.json has \"iptables\": false (Docker is not managing NAT for containers)."
    warn "    Fix: remove that setting or set \"iptables\": true, then: sudo systemctl restart docker"
  fi
  warn "  Diagnose: docker compose ${COMPOSE_FILES_SHOWN} -p ${PROJECT_NAME} exec -T pipeshub-ai curl -s -o /dev/null -m 6 -w '%{http_code}\\n' https://1.1.1.1/"
  warn "  Docs: deployment/docker-compose/ADVANCED_DEPLOYMENT.md#container-outbound-connectivity"
}

if app_service_is_running; then
  warn_container_outbound_connectivity
fi

# Set up only after a healthy start; turned off whatever happened.
if $CONTAINER_HEALTHY; then update_helper; else update_helper --remove-if-off; fi

# Backups are opt-in and cover PostgreSQL only (docker-compose.postgres-backup.yml), so an install without them says so.
backup_notice() {
  local docs="https://github.com/pipeshub-ai/pipeshub-ai/blob/main/deployment/docker-compose" overrides="${PIPESHUB_COMPOSE_OVERRIDES:-}"
  [[ "$overrides" != *docker-compose.postgres-backup.yml* ]] || return 0
  printf "\n  ${YELLOW}Backups are off:${RESET} nothing copies your data on a schedule.\n"
  if [[ "$overrides" == *docker-compose.postgres-* || ",${COMPOSE_PROFILES:-}," == *,postgres,* ]]; then
    printf "  To turn them on for PostgreSQL, see \"Backups and point-in-time restore\" in\n  %s/postgres/README.md\n" "$docs"
  else
    # The one-line installer does not download the script.
    [[ ! -f scripts/pipeshub-backup.sh ]] || printf "  To back up your data, use scripts/pipeshub-backup.sh.\n"
    printf "  To set up backups, see\n  %s/BACKUP.md\n" "$docs"
  fi
}

# ==============================================================================
# 17. FINAL STATUS BANNER
# Ready only when services are healthy AND the app answers from the host.
# ==============================================================================
READY=false
if $CONTAINER_HEALTHY && $HOST_REACHABLE; then READY=true; fi
_restarting=""
# Looked for again: the wait can end before it first looks.
$CONTAINER_HEALTHY || _restarting="${_CRASH_REPORT:-$(crash_looping_containers)}"

if $READY; then
  printf "\n${BOLD}${GREEN}%s${RESET}\n\n" "$(printf '━%.0s' {1..64})"
  printf "  ${BOLD}${GREEN}PipesHub AI is ready!${RESET}\n\n"
elif [[ -n "$_restarting" ]]; then
  printf "\n${BOLD}${RED}%s${RESET}\n\n" "$(printf '━%.0s' {1..64})"
  printf "  ${BOLD}${RED}PipesHub did not become ready.${RESET}\n"
  # "- NAME (COUNT restarts, ...". The count is what is known: a container may be up again between two restarts.
  while read -r _ _name _count _; do
    printf "  %s restarted %s times during this run. Its log: docker logs --tail 50 %s\n" "$_name" "${_count#(}" "$_name"
  done <<<"$_restarting"
  printf "  Fix what the log names, then run ./install.sh again. While it keeps restarting, waiting will not help.\n\n"
else
  printf "\n${BOLD}${YELLOW}%s${RESET}\n\n" "$(printf '━%.0s' {1..64})"
  printf "  ${BOLD}${YELLOW}PipesHub containers are running, but not confirmed ready yet.${RESET}\n"
  printf "  First start can take several minutes. Open the URL below in a few minutes;\n"
  printf "  if it stays down, check the logs at the bottom of this output.\n\n"
fi
printf "  ${BOLD}URLs${RESET}\n"
printf "  ${DIM}%s${RESET}\n" "$(printf '─%.0s' {1..53})"
printf "  ${CYAN}Local:${RESET}   http://localhost:${APP_PORT}\n"
if [[ -n "${FRONTEND_PUBLIC_URL:-}" ]]; then
  printf "  ${CYAN}Public:${RESET}  %s\n" "${FRONTEND_PUBLIC_URL}"
  if [[ ! "$FRONTEND_PUBLIC_URL" =~ ^https?://(localhost|127\.[0-9.]+|\[::1\])([:/]|$) ]]; then
    printf "\n  ${YELLOW}Note:${RESET} Ensure DNS for %s points to this machine\n" "${FRONTEND_PUBLIC_URL}"
    printf "  and that your reverse proxy (Nginx, Caddy, Cloudflare) is configured.\n"
  fi
fi
setup_token show
# curl | bash leaves the user's shell wherever they started. Clone users can
# re-run the repo-root wrapper; standalone users must use this directory.
resolve_banner_dirs

printf "\n  ${BOLD}This install${RESET}\n"
printf "  ${DIM}%s${RESET}\n" "$(printf '─%.0s' {1..53})"
if [[ "$SCRIPT_DIR" == "$BANNER_CLI_DIR" ]]; then
  printf "  ${CYAN}Directory:${RESET}  %s\n" "$SCRIPT_DIR"
else
  printf "  ${CYAN}Files:${RESET}     %s\n" "$SCRIPT_DIR"
  printf "  ${CYAN}Commands:${RESET}  %s\n" "$BANNER_CLI_DIR"
fi
if $ENGINES_REQUESTED || [[ -n "$(env_unquoted PIPESHUB_ENGINES)$(env_unquoted HARNESS_ENGINE_RUNS)" ]]; then
  printf "  ${CYAN}Coding engines:${RESET} %s\n" "$(engines_state_line verified)"
fi
_ENGINES_ON=false
if [[ "$(env_unquoted HARNESS_ENGINE_RUNS)" == true || "$(env_unquoted PIPESHUB_ENGINES)" == on ]]; then _ENGINES_ON=true; fi
if $_ENGINES_ON; then
  if $CONTAINER_HEALTHY; then
    engines_doctor_after_run "${ENGINES_DOCTOR_WAIT_SECS:-60}"
  else
    printf "\n"
    info "Check coding engines once PipesHub is healthy: ./install.sh --doctor"
  fi
fi

backup_notice

printf "\n  ${BOLD}Useful commands${RESET}\n"
printf "  ${DIM}%s${RESET}\n\n" "$(printf '─%.0s' {1..53})"
printf "  ${DIM}# Check health from this host${RESET}\n"
printf "  curl -fsS http://localhost:%s/api/v1/health/services\n\n" "$APP_PORT"
printf "  ${DIM}# View logs${RESET}\n"
printf "  docker compose %s -p %s logs -f pipeshub-ai\n\n" "$COMPOSE_FILES_SHOWN" "$PROJECT_NAME"
if $BANNER_IN_CLONE; then
  printf "  ${DIM}# From the repository root${RESET}\n"
else
  printf "  ${DIM}# From the install directory (curl | bash does not cd your shell)${RESET}\n"
fi
printf "  cd %q\n\n" "$BANNER_CLI_DIR"
if $_ENGINES_ON; then
  printf "  %s# Check whether coding engines are ready%s\n" "$DIM" "$RESET"
  printf "  ./install.sh --doctor\n\n"
fi
printf "  ${DIM}# Stop (data preserved)${RESET}\n"
printf "  ./install.sh --stop\n\n"
printf "  ${DIM}# Upgrade to latest images (or rebuild from source if IMAGE_SOURCE=local)${RESET}\n"
printf "  ./install.sh --upgrade\n\n"
printf "  ${DIM}# Rotate JWT/cookie signing secrets (logs everyone out)${RESET}\n"
printf "  ./install.sh --rotate-signing-secrets\n\n"
printf "  ${DIM}# Reconfigure (re-run wizard)${RESET}\n"
printf "  ./install.sh --reconfigure\n\n"
printf "  ${DIM}# Uninstall and remove all data (irreversible)${RESET}\n"
printf "  ./install.sh --uninstall\n\n"
if $READY; then
  printf "${BOLD}${GREEN}%s${RESET}\n\n" "$(printf '━%.0s' {1..64})"
else
  printf "${BOLD}${YELLOW}%s${RESET}\n\n" "$(printf '━%.0s' {1..64})"
fi
verify_requested_version
if ! $CONTAINER_HEALTHY; then exit_unhealthy; fi
_FINISHED=true

#!/bin/bash

# Process monitor script with parent-child process management
set -e

# Root here means docker-entrypoint.sh was bypassed (a compose file from before
# it existed), so services may create root-owned files in the data volumes.
# Dropping its markers makes the entrypoint's next start re-run the full pass.
if [ "$(id -u)" = "0" ]; then
    rm -f /data/pipeshub/.pipeshub-ownership-v1 /root/.local/.pipeshub-ownership-v1 \
        /root/.cache/huggingface/.pipeshub-ownership-v1 || true
fi

# Refuses to start on stores other than the ones this install has been running on (the store record in the data
# volume, backend/nodejs/apps/src/libs/config/store-record.ts), before any process opens a store or changes a schema.
# Only that refusal (78) stops the start. The parsing role has no data volume, so only the app checks.
if [ "${PIPESHUB_ROLE:-all}" != "parsing" ] && [ -f /app/backend/dist/scripts/store-record.js ]; then
    store_check=0
    (cd /app/backend 2>/dev/null && timeout 60 node dist/scripts/store-record.js check) || store_check=$?
    if [ "$store_check" = 78 ]; then exit 78; fi
    [ "$store_check" = 0 ] || echo "WARNING: the store record could not be checked (exit ${store_check}); starting anyway" >&2
fi

CHECK_INTERVAL=${CHECK_INTERVAL:-20}
NODEJS_PORT=${NODEJS_PORT:-3000}
EMBEDDING_PORT=${EMBEDDING_SERVER_PORT:-8002}

# PIDs of child processes
NODEJS_PID=""
SLACKBOT_PID=""
EMBEDDING_PID=""
DOCLING_PID=""
INDEXING_PID=""
CONNECTOR_PID=""
KH_READ_PID=""
QUERY_PID=""
AGENT_HARNESS_WORKER_PID=""
MODEL_GATEWAY_PID=""
PAID_CALLS_PID=""
PARSING_PID=""
EXTRACTION_PID=""
# The monitoring loop's sleep, which cleanup stops.
IDLE_PID=""

PARSING_PORT=${PARSING_SERVICE_PORT:-8092}
EXTRACTION_PORT=${EXTRACTION_SERVICE_PORT:-8093}

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1"
}

# The container's CPU and memory facts, read once here and inherited by every Python process, so
# each sizes itself from the same values instead of probing on its own. A failure here is not
# fatal: a process without them reads the cgroup itself. The helper's output is never evaluated:
# only a `KEY=value` line whose key is on the list and whose value is plain JSON text is exported,
# so a banner a library prints, or any other line, cannot stop the boot or run anything.
capacity_facts=$(cd /app/python 2>/dev/null && timeout 30 python -m app.capacity facts --export 2>/dev/null) || capacity_facts=""
while IFS= read -r capacity_line; do
    case "$capacity_line" in
        PIPESHUB_CAPACITY_FACTS=*)
            capacity_value=${capacity_line#PIPESHUB_CAPACITY_FACTS=}
            if [ "${#capacity_value}" -le 16384 ] && [[ "$capacity_value" =~ ^[][{}A-Za-z0-9_.,:\"\ +-]+$ ]]; then
                export "PIPESHUB_CAPACITY_FACTS=$capacity_value"
            fi
            ;;
    esac
done <<< "$capacity_facts"

# PIPESHUB_* proxy and private CA, worked out once and inherited by every service: NODE_USE_ENV_PROXY
# must be set before Node starts. Never evaluated. Standard proxy variables alone are left as they are.
outbound_settings=""
if [ -n "${PIPESHUB_HTTP_PROXY:-}${PIPESHUB_HTTPS_PROXY:-}${PIPESHUB_CA_CERT_FILE:-}" ]; then
    outbound_settings=$(cd /app/python && timeout 30 python -m app.utils.outbound_proxy) || {
        log "Could not apply the proxy or CA settings; see the error above."
        exit 1
    }
fi
while IFS= read -r outbound_line; do
    case "$outbound_line" in
        HTTP_PROXY=*|HTTPS_PROXY=*|ALL_PROXY=*|NO_PROXY=*|http_proxy=*|https_proxy=*|all_proxy=*|no_proxy=*|NODE_USE_ENV_PROXY=*|SSL_CERT_FILE=*|NODE_EXTRA_CA_CERTS=*|REQUESTS_CA_BUNDLE=*|CURL_CA_BUNDLE=*|HTTPLIB2_CA_CERTS=*|GRPC_DEFAULT_SSL_ROOTS_FILE_PATH=*)
            export "${outbound_line?}"
            ;;
    esac
done <<< "$outbound_settings"
unset capacity_facts capacity_line capacity_value

# A Private AI mode calls no public model hub: every Python process loads its models from HF_HOME (the image or
# the model volume) and a missing one fails with the command that fetches it (app/ai_mode/prefetch.py).
# Cloud mode keeps download on first use.
# Only the ends are trimmed, as the app reads it: a value with a space inside names no mode and stays offline.
ai_mode=${PIPESHUB_AI_MODE:-}
ai_mode=${ai_mode#"${ai_mode%%[![:space:]]*}"}
ai_mode=${ai_mode%"${ai_mode##*[![:space:]]}"}
if [ -n "$ai_mode" ] && [ "$ai_mode" != cloud ]; then
    export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 OPENVINO_TELEMETRY_OPTOUT=1
fi
unset ai_mode

# Knowledge Hub read workers (KH_READ_WORKERS, app/capacity/kh_read.py): blank picks by the container's size, 0 runs none.
# Decided before Node starts, so Node is pointed at the read service only when there is one; until it answers, Node
# reads from the connector service. Anything but a plain count runs none.
KH_READ_PORT=8089
KH_READ_COUNT=$(cd /app/python 2>/dev/null && timeout 30 python -m app.capacity kh-read-workers 2>/dev/null) || KH_READ_COUNT=0
case $KH_READ_COUNT in
    ''|*[!0-9]*) KH_READ_COUNT=0 ;;
esac
if [ "$KH_READ_COUNT" -gt 0 ]; then
    export KH_READ_BACKEND="http://localhost:${KH_READ_PORT}"
else
    unset KH_READ_BACKEND
fi

# Startup limits. A service is waited on while it is alive and using CPU, because on a slow machine
# importing the Python services takes minutes and a fixed window kills them half way through. It is
# given up on when it died, when it used no CPU for STARTUP_STALL_SECONDS (hung), or when
# STARTUP_MAX_SECONDS passed (bounded even if something spins).
STARTUP_STALL_SECONDS=${STARTUP_STALL_SECONDS:-120}
STARTUP_MAX_SECONDS=${STARTUP_MAX_SECONDS:-900}
STARTUP_POLL_SECONDS=${STARTUP_POLL_SECONDS:-2}

# A mistyped limit must not disable the wait or turn it into a busy loop, so anything unusable falls back to the default.
check_startup_limits() {
    local name default floor value
    # Each limit is checked against the one before it, which has already been repaired.
    for spec in "STARTUP_POLL_SECONDS 2 1" "STARTUP_STALL_SECONDS 120 STARTUP_POLL_SECONDS" "STARTUP_MAX_SECONDS 900 STARTUP_STALL_SECONDS"; do
        read -r name default floor <<< "$spec"
        [ "$floor" = "1" ] || floor=${!floor}
        value=${!name}
        case $value in
            ''|*[!0-9]*) value=bad ;;
        esac
        if [ "$value" = "bad" ] || [ "$value" -lt "$floor" ]; then
            log "WARNING: ${name}=${!name} is not an integer of at least ${floor}; using ${default}"
            printf -v "$name" '%s' "$default"
        fi
    done
}
check_startup_limits

# process_tree <pid>: "<pid> <cpu ticks> <start time>" for the process, then each of its descendants; nothing once it is gone.
process_tree() {
    # The command name may contain spaces and parentheses, so cut up to the last ") " before splitting fields.
    cat /proc/[0-9]*/stat 2>/dev/null | sed 's/^\([0-9]*\) (.*) \(.*\)/\1 \2/' | awk -v root="$1" '
        { ppid[$1] = $3; t[$1] = $13 + $14 + $15 + $16; st[$1] = $21 }
        END {
            if (!(root in t)) exit
            mark[root] = 1
            do {
                grew = 0
                for (p in ppid) if (!(p in mark) && (ppid[p] in mark)) { mark[p] = 1; grew = 1 }
            } while (grew)
            print root, t[root], st[root]
            for (p in mark) if (p != root) print p, t[p], st[p]
        }'
}

# start_time <pid>: when the process started (/proc/<pid>/stat field 22); a new process given a reused PID has another.
start_time() {
    awk '{ sub(/.*\) /, ""); print $20 }' "/proc/$1/stat" 2>/dev/null || true
}

# CPU ticks (user + system, including reaped children) used by a process and all its live descendants; empty
# when it is gone. Descendants count because a service may sit in a wrapper while a child does the work.
cpu_ticks() {
    process_tree "$1" | awk '{ sum += $2 } END { if (NR) print sum }'
}

# wait_ready <name> <pid> <health url>: 0 once the URL answers, 1 if the process died, hung or took too long.
wait_ready() {
    local name=$1 pid=$2 url=$3
    local began=$SECONDS last_move=$SECONDS last_ticks="" ticks request_limit insecure_loopback=""
    # The paid-call endpoint serves a certificate for its Service name; this check dials its own pod over loopback, so it
    # checks that the port answers, not who does.
    case "$url" in https://localhost[:/]*) insecure_loopback="-k" ;; esac

    log "Waiting for $name health check..."
    while true; do
        # A service that takes the connection and never answers must not hold this past the limits below.
        request_limit=$((STARTUP_MAX_SECONDS - (SECONDS - began)))
        [ "$request_limit" -le "$STARTUP_STALL_SECONDS" ] || request_limit=$STARTUP_STALL_SECONDS
        [ "$request_limit" -ge 1 ] || request_limit=1
        if curl -s -f $insecure_loopback --max-time "$request_limit" "$url" > /dev/null 2>&1; then
            log "$name health check passed after $((SECONDS - began))s!"
            return 0
        fi
        if ! kill -0 "$pid" 2>/dev/null; then
            log "ERROR: $name (PID: $pid) exited before it became healthy"
            return 1
        fi
        ticks=$(cpu_ticks "$pid")
        # Unreadable CPU counters count as progress: only the overall bound applies then.
        if [ -z "$ticks" ] || [ "$ticks" != "$last_ticks" ]; then
            last_ticks=$ticks
            last_move=$SECONDS
        fi
        if [ $((SECONDS - last_move)) -ge "$STARTUP_STALL_SECONDS" ]; then
            log "ERROR: $name (PID: $pid) used no CPU for ${STARTUP_STALL_SECONDS}s and is not healthy"
            return 1
        fi
        if [ $((SECONDS - began)) -ge "$STARTUP_MAX_SECONDS" ]; then
            log "ERROR: $name (PID: $pid) not healthy after ${STARTUP_MAX_SECONDS}s"
            return 1
        fi
        sleep "$STARTUP_POLL_SECONDS"
    done
}

# await_services <name> <pid> <url> ...: waits for every service at once. Returns 1 as soon as one fails, without
# waiting for the others; only the waiters started here are stopped.
await_services() {
    local dir i=0 pids=() names=() done_count=0 total result
    dir=$(mktemp -d)
    while [ $# -ge 3 ]; do
        ( set +e; wait_ready "$1" "$2" "$3"; echo $? > "$dir/$i" ) &      # errexit would end the waiter at its failure, before the status is written
        pids+=($!)
        i=$((i + 1))
        shift 3
    done
    total=$i
    while [ "$done_count" -lt "$total" ]; do
        done_count=0
        for ((i = 0; i < total; i++)); do
            [ -s "$dir/$i" ] || continue
            done_count=$((done_count + 1))
            read -r result < "$dir/$i"
            if [ "$result" != "0" ]; then
                kill "${pids[@]}" 2>/dev/null || true
                wait "${pids[@]}" 2>/dev/null || true
                rm -rf "$dir"
                return 1
            fi
        done
        [ "$done_count" -lt "$total" ] && sleep 0.5
    done
    rm -rf "$dir"
    return 0
}

start_nodejs() {
    log "Starting Node.js service..."
    cd /app/backend
    # AsyncLocalStorage without async hooks (PERF-E3) is Node 24's default, and Node 24
    # refuses --experimental-async-context-frame ("bad option"), so the image starts Node with no flag.
    # NODEJS_WORKERS (2 to 8) runs that many API processes behind the same ports: one uses one CPU for its JavaScript.
    if [[ "${NODEJS_WORKERS:-1}" =~ ^[2-8]$ ]]; then
        node dist/cluster.js &
    else
        [ "${NODEJS_WORKERS:-1}" = 1 ] || log "WARNING: NODEJS_WORKERS=${NODEJS_WORKERS} is not a number from 1 to 8; running one API process"
        node dist/index.js &
    fi
    NODEJS_PID=$!
    log "Node.js started with PID: $NODEJS_PID"
    wait_ready "Node.js" "$NODEJS_PID" "http://localhost:${NODEJS_PORT}/api/v1/health"
}

start_slackbot() {
    log "Starting Slack Bot service..."
    cd /app/backend
    node "${SLACKBOT_ENTRY:-dist/integrations/slack-bot/src/index.js}" &
    SLACKBOT_PID=$!
    log "Slack Bot started with PID: $SLACKBOT_PID"
}

spawn_embedding() {
    log "Starting Embedding service..."
    cd /app/python
    (use_own_pg_login kv; PIPESHUB_SERVICE=embedding exec python -m app.embedding_main) &
    EMBEDDING_PID=$!
    log "Embedding service started with PID: $EMBEDDING_PID"
}

start_embedding() {
    spawn_embedding
    wait_ready "Embedding service" "$EMBEDDING_PID" "http://localhost:${EMBEDDING_PORT}/health"
}

start_docling() {
    log "Starting Docling service..."
    cd /app/python
    (use_own_pg_login kv; PIPESHUB_SERVICE=docling exec python -m app.docling_main) &
    DOCLING_PID=$!
    log "Docling started with PID: $DOCLING_PID"
}

# The per-service logins stay in this shell but are not inherited: a child gets only its own, as PG_CORE_URL.
# All processes here share one user, so this limits what a bug in one service can reach; isolating a compromised
# process from another's login needs separate containers, where each one is given only its own URL.
export -n PG_CORE_QUERY_URL PG_CORE_INDEXING_URL PG_CORE_CONNECTORS_URL PG_CORE_KV_URL PG_CORE_KH_READ_URL
# A process whose own login is set (PG_CORE_<SERVICE>_URL, e.g. PG_CORE_QUERY_URL) connects with it, as its own role,
# with PG_<SERVICE>_POOL_MAX as its pool size when set. Chosen by the process, not the role: a process without its own
# login keeps the shared PG_CORE_URL and role exactly as before. Call it in the subshell that execs the service.
# embedding, docling, parsing and extraction only read their configuration: they take the key-value login (PG_CORE_KV_URL).
use_own_pg_login() {
    local up url_var pool_var
    # Names the process for its capacity plan (app/capacity); the services on the key-value login (kv) set their own on their start line.
    export PIPESHUB_SERVICE="$1"
    up=$(printf '%s' "$1" | tr '[:lower:]' '[:upper:]')
    url_var="PG_CORE_${up}_URL"
    pool_var="PG_${up}_POOL_MAX"
    [ -n "${!url_var:-}" ] || return 0
    # The pgvector store connects with the same login (it reads PGVECTOR_DSN, else a DSN in the configuration store, which every service would share).
    export PG_RUNTIME_SERVICE="$1" PG_CORE_URL="${!url_var}" PGVECTOR_DSN="${!url_var}"
    if [ -n "${!pool_var:-}" ]; then export PG_POOL_MAX="${!pool_var}"; fi
}

# The harness worker's pgvector store: the memory projector writes vectors, and the vector store's write functions (an org's first
# space, its leaf request, a collection's stamp) admit one writer role, indexing. So the worker holds two logins (connectors for
# everything else); a worker moved to a container of its own must be given both URLs.
use_indexing_vector_login() {
    if [ -n "${PG_CORE_INDEXING_URL:-}" ]; then
        export PGVECTOR_DSN="$PG_CORE_INDEXING_URL"
    elif [ "${VECTOR_DB_TYPE:-}" = "pgvector" ]; then
        log "WARNING: PG_CORE_INDEXING_URL is not set: the harness worker writes the memory index on pgvector only if PGVECTOR_DSN names the indexing login"
    fi
}

start_indexing() {
    log "Starting Indexing service..."
    cd /app/python
    (use_own_pg_login indexing; exec python -m app.indexing_main) &
    INDEXING_PID=$!
    log "Indexing started with PID: $INDEXING_PID"
}

spawn_connector() {
    log "Starting Connector service..."
    cd /app/python
    (use_own_pg_login connectors; exec python -m app.connectors_main) &
    CONNECTOR_PID=$!
    log "Connector started with PID: $CONNECTOR_PID"
}

start_connector() {
    spawn_connector
    wait_ready "Connector" "$CONNECTOR_PID" "http://localhost:8088/health"
}

# Started only once the connector is healthy, so it never races the connector's migrations, and never waited on:
# Node reads from the connector service until it answers. Same login and role as the connector; PG_CORE_KH_READ_URL,
# when set, is that login through a PgBouncer pool of its own (the pipeshub_kh alias), so syncs and reads cannot
# starve each other.
spawn_kh_read() {
    log "Starting Knowledge Hub read service (${KH_READ_COUNT} workers, port ${KH_READ_PORT})..."
    cd /app/python
    (
        use_own_pg_login connectors
        if [ -n "${PG_CORE_KH_READ_URL:-}" ]; then export PG_CORE_URL="$PG_CORE_KH_READ_URL" PGVECTOR_DSN="$PG_CORE_KH_READ_URL"; fi
        PIPESHUB_SERVICE=kh_read KH_READ_WORKERS=$KH_READ_COUNT PG_POOL_MAX=${PG_KH_READ_POOL_MAX:-6} \
            exec python -m app.kh_read_main
    ) &
    KH_READ_PID=$!
    log "Knowledge Hub read service started with PID: $KH_READ_PID"
}

start_query() {
    log "Starting Query service..."
    cd /app/python
    (use_own_pg_login query; exec python -m app.query_main) &
    QUERY_PID=$!
    log "Query started with PID: $QUERY_PID"
}

start_agent_harness_worker() {
    log "Starting durable agent harness worker..."
    cd /app/python
    # The worker and the model gateway connect as the connectors role (PG_CORE_CONNECTORS_URL when set): platform_0012 grants that
    # role the harness keys they write; there is no harness role. Each keeps its own capacity name.
    # Its pgvector store alone takes the indexing login (use_indexing_vector_login).
    (use_own_pg_login connectors; use_indexing_vector_login; PIPESHUB_SERVICE=harness exec python -m app.harness_main) &
    AGENT_HARNESS_WORKER_PID=$!
    log "Agent harness worker started with PID: $AGENT_HARNESS_WORKER_PID"
}

# The harness's one boolean parse (F3; backend/python/app/utils/env_flags.py is the same):
# 1/true/yes/on or 0/false/no/off in any case; unset or blank is the default ($2);
# anything else stops the container rather than reading as the default.
env_flag() {
    local value="${!1:-}"
    case "${value,,}" in
        "") [ "$2" = "true" ] ;;
        1|true|yes|on) return 0 ;;
        0|false|no|off) return 1 ;;
        *) log "ERROR: $1='$value' is not a boolean: use one of 1/true/yes/on or 0/false/no/off"; exit 1 ;;
    esac
}

harness_worker_enabled() {
    env_flag AGENT_HARNESS_WORKER_ENABLED true
}

# Engines reach models only through this gateway (E3); it follows the worker
# unless MODEL_GATEWAY_ENABLED says otherwise.
model_gateway_enabled() {
    local follows=false
    harness_worker_enabled && follows=true
    env_flag MODEL_GATEWAY_ENABLED "$follows"
}

# The trusted core's paid-call endpoint (port 8094): the parsing pods' model calls run here when their
# parsing.podMode is remotePaidCore. The chart sets PAID_CALLS_ENABLED=true on the application pods whenever
# parsing.enabled; it is off everywhere else.
paid_calls_enabled() {
    env_flag PAID_CALLS_ENABLED false
}

paid_calls_scheme() {
    if [ -n "${PAID_CALLS_TLS_CERT_FILE:-}" ]; then echo https; else echo http; fi
}

spawn_paid_calls() {
    log "Starting paid-call endpoint (port ${PAID_CALLS_PORT:-8094})..."
    cd /app/python
    (use_own_pg_login kv; PIPESHUB_SERVICE=paid_calls PAID_CALLS_PORT=${PAID_CALLS_PORT:-8094} exec python -m app.paid_calls_main) &
    PAID_CALLS_PID=$!
    log "Paid-call endpoint started with PID: $PAID_CALLS_PID"
}

start_model_gateway() {
    log "Starting model gateway (port ${MODEL_GATEWAY_PORT:-8096})..."
    cd /app/python
    (use_own_pg_login connectors; PIPESHUB_SERVICE=model_gateway exec python -m app.model_gateway_main) &
    MODEL_GATEWAY_PID=$!
    log "Model gateway started with PID: $MODEL_GATEWAY_PID"
}

spawn_parsing() {
    log "Starting Parsing service (port ${PARSING_PORT})..."
    cd /app/python
    # The stop delay (not ready first, serve on, then stop) is for the parsing role, where Docling stays up until the
    # parsing process has exited. In the full application one stop signal stops every service together, so a delay would
    # only keep parsing up while Docling and the rest are gone: it is held at 0 there.
    local drain_delay="${PARSING_DRAIN_DELAY_SECONDS:-0}"
    if [ "${PIPESHUB_ROLE:-all}" != "parsing" ] && [ "$drain_delay" != "0" ]; then
        log "PARSING_DRAIN_DELAY_SECONDS=${drain_delay} is ignored outside PIPESHUB_ROLE=parsing (every service stops together)"
        drain_delay=0
    fi
    export PARSING_DRAIN_DELAY_SECONDS="$drain_delay"
    (use_own_pg_login kv; PIPESHUB_SERVICE=parsing PARSING_SERVICE_PORT=${PARSING_PORT} exec python -m app.parsing_main) &
    PARSING_PID=$!
    log "Parsing service started with PID: $PARSING_PID"
}

start_parsing() {
    spawn_parsing
    wait_ready "Parsing service" "$PARSING_PID" "http://localhost:${PARSING_PORT}/health"
}

spawn_extraction() {
    log "Starting Extraction service (port ${EXTRACTION_PORT})..."
    cd /app/python
    (use_own_pg_login kv; PIPESHUB_SERVICE=extraction EXTRACTION_SERVICE_PORT=${EXTRACTION_PORT} exec python -m app.extraction_main) &
    EXTRACTION_PID=$!
    log "Extraction service started with PID: $EXTRACTION_PID"
}

start_extraction() {
    spawn_extraction
    wait_ready "Extraction service" "$EXTRACTION_PID" "http://localhost:${EXTRACTION_PORT}/health"
}

# Restarts back off as a container runtime's do: the first comes at the next check, then each waits twice as long as the
# one before, up to RESTART_MAX_S; a service that stayed up RESTART_RESET_S since its last start starts over.
RESTART_BASE_S=20
RESTART_MAX_S=300
RESTART_RESET_S=600
declare -A RESTART_TRIES=() RESTART_NOT_BEFORE=() RESTART_STARTED=()

# signal_tree <signal> <"pid start time" lines>: sends the signal to each listed process that still has its start time
# (once a process exits, its PID can go to another one); fails when none of them is left.
signal_tree() {
    local sig=$1 p start left=1
    while read -r p start; do
        if [ -n "$start" ] && [ "$(start_time "$p")" = "$start" ]; then
            kill "-$sig" "$p" 2>/dev/null || true
            left=0
        fi
    done <<<"$2"
    return "$left"
}

# stop_child <pid>: SIGTERM to the process and its tree, parent first, then SIGKILL to whatever of it is left once
# DRAIN_WAIT_S has passed. The tree is read before the SIGTERM: a worker that outlives its parent is no longer its
# descendant, and could keep the port. Each process gets SIGTERM itself, as a child whose parent does not pass it on
# would otherwise hold the stop for the whole drain wait.
stop_child() {
    local pid=$1 until=$((SECONDS + DRAIN_WAIT_S)) tree
    if [ -z "$pid" ] || ! kill -0 "$pid" 2>/dev/null; then return 0; fi
    tree=$(process_tree "$pid" | cut -d' ' -f1,3)
    signal_tree TERM "$tree" || return 0
    while [ "$SECONDS" -lt "$until" ]; do
        signal_tree 0 "$tree" || return 0
        sleep 0.5
    done
    signal_tree KILL "$tree
$(process_tree "$pid" | cut -d' ' -f1,3)" || true
}

# keep_running <name> <pid variable> <start function>: restart the service if it is not running and its backoff is over.
# A restart that does not come back healthy never ends the monitor (errexit does not apply inside an `if` condition), and
# a process it left running is stopped first, so the next try does not meet it on its port.
keep_running() {
    local name=$1 pid_var=$2 start=$3 pid tries delay
    pid=${!pid_var}
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then return 0; fi
    tries=${RESTART_TRIES[$pid_var]:-0}
    if [ "$tries" -gt 0 ] && [ $((SECONDS - ${RESTART_STARTED[$pid_var]:-$SECONDS})) -ge "$RESTART_RESET_S" ]; then tries=0; fi
    if [ "$SECONDS" -lt "${RESTART_NOT_BEFORE[$pid_var]:-0}" ]; then return 0; fi
    log "WARNING: $name (PID: $pid) is not running!"
    delay=$RESTART_MAX_S
    if [ "$tries" -lt 16 ] && [ $((RESTART_BASE_S << tries)) -lt "$delay" ]; then delay=$((RESTART_BASE_S << tries)); fi
    RESTART_TRIES[$pid_var]=$((tries + 1))
    if "$start"; then
        RESTART_STARTED[$pid_var]=$SECONDS
    else
        # Not "up since a good start" any more: only a start that comes up again may reset the backoff.
        unset 'RESTART_STARTED[$pid_var]'
        stop_child "${!pid_var}"
        log "ERROR: $name did not come back healthy; next try in ${delay}s"
    fi
    RESTART_NOT_BEFORE[$pid_var]=$((SECONDS + delay))
}

# Durable agent runs drain on SIGTERM (finish the boundary, commit, yield) and
# commit through Node, so their processes stop first and Node after them. The
# worker's drain is bounded at 30 s plus a release. Indexing drains its records
# for SHUTDOWN_TASK_TIMEOUT and then releases the ones it cut short (up to 10 s),
# so the wait follows that setting. The app's stop grace (compose
# stop_grace_period, Helm terminationGracePeriodSeconds) covers the wait and Node's.
DRAIN_WAIT_S=40

# Reads SHUTDOWN_TASK_TIMEOUT as Python's env_seconds does (float(): sign, decimal point, exponent, "_" between
# digits, surrounding blanks); unset, unreadable, negative or non-finite falls back to its 20 s default.
drain_wait_s() {
    awk -v floor="$DRAIN_WAIT_S" 'BEGIN {
        t = ENVIRON["SHUTDOWN_TASK_TIMEOUT"]
        gsub(/^[ \t\n\r\f\v]+|[ \t\n\r\f\v]+$/, "", t)
        d = "[0-9](_?[0-9])*"
        s = 20
        if (t ~ ("^[+-]?(" d "([.](" d ")?)?|[.]" d ")([eE][+-]?" d ")?$")) {
            gsub(/_/, "", t)
            s = t + 0
            if (s < 0 || (s != 0 && s == s * 2)) s = 20  # s == 2s: an exponent too large is inf
        }
        if (s > 1e9) s = 1e9  # keeps the deadline inside shell arithmetic
        w = int(s) + 20
        printf "%d\n", (w > floor ? w : floor)
    }'
}

# Waits until DRAIN_DEADLINE, which cleanup sets once for every group it drains.
stop_and_wait() {
    local pid live
    for pid in "$@"; do
        [ -n "$pid" ] && kill "$pid" 2>/dev/null || true
    done
    # An earlier group used the wait up, and said so.
    [ "$SECONDS" -lt "$DRAIN_DEADLINE" ] || return 0
    while [ "$SECONDS" -lt "$DRAIN_DEADLINE" ]; do
        live=0
        for pid in "$@"; do
            if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then live=1; fi
        done
        [ "$live" -eq 0 ] && return 0
        sleep 0.5
    done
    log "Drain wait over; stopping the other services"
}

cleanup() {
    log "Shutting down all services..."
    [ -n "$IDLE_PID" ] && kill "$IDLE_PID" 2>/dev/null || true
    DRAIN_DEADLINE=$((SECONDS + $(drain_wait_s)))
    # Indexing writes through Node and reads record content from the connector
    # while it drains, so it stops before both.
    stop_and_wait "$AGENT_HARNESS_WORKER_PID" "$QUERY_PID" "$INDEXING_PID" "$KH_READ_PID"
    stop_and_wait "$CONNECTOR_PID"

    [ -n "$NODEJS_PID" ] && kill "$NODEJS_PID" 2>/dev/null || true
    [ -n "$SLACKBOT_PID" ] && kill "$SLACKBOT_PID" 2>/dev/null || true
    [ -n "$EMBEDDING_PID" ] && kill "$EMBEDDING_PID" 2>/dev/null || true
    [ -n "$DOCLING_PID" ] && kill "$DOCLING_PID" 2>/dev/null || true
    [ -n "$PARSING_PID" ] && kill "$PARSING_PID" 2>/dev/null || true
    [ -n "$EXTRACTION_PID" ] && kill "$EXTRACTION_PID" 2>/dev/null || true
    [ -n "$MODEL_GATEWAY_PID" ] && kill "$MODEL_GATEWAY_PID" 2>/dev/null || true
    [ -n "$PAID_CALLS_PID" ] && kill "$PAID_CALLS_PID" 2>/dev/null || true
    
    # The services only: a stop between the monitoring loop's sleep and the note of its pid leaves that sleep running,
    # and a bare wait would sit it out. An empty pid adds no word here, and a service that has ended counts as waited for.
    local pid
    for pid in $AGENT_HARNESS_WORKER_PID $QUERY_PID $INDEXING_PID $KH_READ_PID $CONNECTOR_PID $NODEJS_PID $SLACKBOT_PID \
        $EMBEDDING_PID $DOCLING_PID $PARSING_PID $EXTRACTION_PID $MODEL_GATEWAY_PID $PAID_CALLS_PID; do
        wait "$pid" 2>/dev/null || true
    done
    log "All services stopped."
    exit 0
}

trap cleanup SIGTERM SIGINT SIGQUIT

# PIPESHUB_ROLE picks what this container runs. "all" (the default) is the full
# application below. "parsing" runs only the stateless Parsing service and the
# Docling service it calls on localhost, so a parse pod can be sized on its own: it
# never starts Node.js, the connectors, query, indexing, the embedding server
# or the UI. Anything else is refused rather than guessed at.
PIPESHUB_ROLE=${PIPESHUB_ROLE:-all}

# SIGTERM on a parse pod: stop the parsing process first and wait for it to
# finish its in-flight requests (it drains on SIGTERM), and only then stop
# Docling, which those requests call. The orchestrator's grace period bounds
# the wait.
cleanup_parsing_role() {
    log "Parsing role: draining in-flight parses..."
    [ -n "$TICK_PID" ] && kill "$TICK_PID" 2>/dev/null || true
    [ -n "$PARSING_PID" ] && kill "$PARSING_PID" 2>/dev/null || true
    [ -n "$PARSING_PID" ] && wait "$PARSING_PID" 2>/dev/null || true
    [ -n "$DOCLING_PID" ] && kill "$DOCLING_PID" 2>/dev/null || true
    [ -n "$DOCLING_PID" ] && wait "$DOCLING_PID" 2>/dev/null || true
    log "All services stopped."
    exit 0
}

run_parsing_role() {
    log "=== Parsing role starting ==="
    trap cleanup_parsing_role SIGTERM SIGINT SIGQUIT
    # A parse pod converts, so Docling loads its models before it answers: the pod's memory is then what the parsing
    # service's memory guard reads, not what the first PDF will add.
    export DOCLING_PRELOAD_MODELS="${DOCLING_PRELOAD_MODELS:-true}"
    # DOCX, PPTX and Markdown convert in a worker that exits when idle, so the parsing process never imports docling.
    export LOCAL_DOCLING_RECYCLED="${LOCAL_DOCLING_RECYCLED:-true}"
    start_docling
    spawn_parsing
    # Docling is waited for too: a parse pod that cannot reach it would take parses and fail them.
    await_services \
        "Docling" "$DOCLING_PID" "http://localhost:8081/health" \
        "Parsing service" "$PARSING_PID" "http://localhost:${PARSING_PORT}/health" || exit 1
    log "Parsing role started. Monitoring (checking every ${CHECK_INTERVAL}s)..."
    while true; do
        # Sleep in the background so a signal is handled at once, not after
        # the interval.
        sleep "$CHECK_INTERVAL" &
        TICK_PID=$!
        wait "$TICK_PID" || true
        keep_running "Docling" DOCLING_PID start_docling
        keep_running "Parsing" PARSING_PID start_parsing
    done
}

case "$PIPESHUB_ROLE" in
    all) ;;
    parsing) run_parsing_role ;;
    *)
        log "ERROR: unknown PIPESHUB_ROLE='${PIPESHUB_ROLE}' (expected all or parsing)"
        exit 1
        ;;
esac

log "=== Process Monitor Starting ==="
start_nodejs
if [ "${PIPESHUB_SKIP_SLACKBOT:-false}" = "true" ]; then
    log "PIPESHUB_SKIP_SLACKBOT=true — skipping Slack Bot"
else
    start_slackbot
fi
# Python services import for minutes on a small machine and the embedding server also loads its model
# before it listens, so start them all first and wait for them together instead of one behind another.
spawn_embedding
spawn_connector
start_query
# Both flags are parsed before anything starts, so a malformed value stops the container now.
model_gateway_enabled || true
if harness_worker_enabled; then
    start_agent_harness_worker
else
    log "AGENT_HARNESS_WORKER_ENABLED=false — skipping durable agent worker"
fi
if model_gateway_enabled; then
    start_model_gateway
fi
# Both flags are parsed here, before anything is waited for, like the two above.
paid_calls_enabled || true
if paid_calls_enabled; then
    spawn_paid_calls
fi
start_docling
# Conditionally start the standalone Parsing and Extraction services.
# Set USE_PARSING_SERVICE=true in the environment to enable them.
# Must be healthy *before* Indexing: on startup Indexing
# recovers in-progress records immediately and, when USE_PARSING_SERVICE=true,
# routes them through the Parsing service — if that service isn't up yet those
# recovery calls fail with connection errors / 503s.
# When PARSING_SERVICE_URL names another host (a separate parsing deployment), the
# local Parsing service would only sit idle, so it is not started; Extraction still is.
RUN_LOCAL_PARSING=true
case "${PARSING_SERVICE_URL:-}" in
    ""|http://localhost[:/]*|http://localhost|http://127.0.0.1[:/]*|http://127.0.0.1) ;;
    *) RUN_LOCAL_PARSING=false ;;
esac
if [ "${USE_PARSING_SERVICE:-false}" = "true" ]; then
    log "USE_PARSING_SERVICE=true — starting Parsing and Extraction services"
    if [ "$RUN_LOCAL_PARSING" = "true" ]; then
        spawn_parsing
    else
        log "PARSING_SERVICE_URL is remote — not starting a local Parsing service"
    fi
    spawn_extraction
else
    log "USE_PARSING_SERVICE not set — skipping Parsing and Extraction services"
fi

# A remote Parsing service has no PID here, so it is polled by URL under the same overall bound. Indexing
# recovers in-progress records the moment it starts, and a recovery call to an unready service would use up
# a delivery attempt of each record.
wait_url_ready() {
    local name=$1 url=$2 began=$SECONDS limit
    log "Waiting for $name health check..."
    while true; do
        limit=$((STARTUP_MAX_SECONDS - (SECONDS - began)))
        [ "$limit" -le "$STARTUP_STALL_SECONDS" ] || limit=$STARTUP_STALL_SECONDS
        [ "$limit" -ge 1 ] || limit=1
        if curl -s -f --max-time "$limit" "$url" > /dev/null 2>&1; then
            log "$name health check passed after $((SECONDS - began))s!"
            return 0
        fi
        if [ $((SECONDS - began)) -ge "$STARTUP_MAX_SECONDS" ]; then
            log "ERROR: $name did not become healthy within ${STARTUP_MAX_SECONDS}s"
            return 1
        fi
        sleep "${STARTUP_POLL_SECONDS:-2}"
    done
}

# The endpoint is waited for here, once, like the services above; it is not part of continuous readiness (a pod
# whose endpoint restarts stays Ready, and the monitor restarts the endpoint below).
if paid_calls_enabled; then
    await_services "Paid-call endpoint" "$PAID_CALLS_PID" "$(paid_calls_scheme)://localhost:${PAID_CALLS_PORT:-8094}/health" || exit 1
fi

# The first failed wait ends the monitor, as it did when the waits were serial.
if [ "${USE_PARSING_SERVICE:-false}" = "true" ]; then
    await_services \
        "Embedding service" "$EMBEDDING_PID" "http://localhost:${EMBEDDING_PORT}/health" \
        "Connector" "$CONNECTOR_PID" "http://localhost:8088/health" \
        ${PARSING_PID:+"Parsing service" "$PARSING_PID" "http://localhost:${PARSING_PORT}/health"} \
        "Extraction service" "$EXTRACTION_PID" "http://localhost:${EXTRACTION_PORT}/health" || exit 1
else
    await_services \
        "Embedding service" "$EMBEDDING_PID" "http://localhost:${EMBEDDING_PORT}/health" \
        "Connector" "$CONNECTOR_PID" "http://localhost:8088/health" || exit 1
fi

if [ "${USE_PARSING_SERVICE:-false}" = "true" ] && [ "$RUN_LOCAL_PARSING" != "true" ]; then
    wait_url_ready "Remote Parsing service" "${PARSING_SERVICE_URL%/}/health/ready" || exit 1
fi

start_indexing
if [ "$KH_READ_COUNT" -gt 0 ]; then
    spawn_kh_read
fi


log "All services started. Beginning monitoring cycle (checking every ${CHECK_INTERVAL}s)..."

# Bash runs a trap only once its foreground command returns, so a stop that landed in a foreground sleep began its
# drain up to CHECK_INTERVAL late, out of the stop grace the drain needs. A wait returns as the signal arrives.
while true; do
    sleep "$CHECK_INTERVAL" &
    IDLE_PID=$!
    wait "$IDLE_PID" || true
    IDLE_PID=""
    
    keep_running "Node.js" NODEJS_PID start_nodejs
    if [ -n "$SLACKBOT_PID" ]; then
        keep_running "Slack Bot" SLACKBOT_PID start_slackbot
    fi
    keep_running "Embedding" EMBEDDING_PID start_embedding
    keep_running "Docling" DOCLING_PID start_docling
    keep_running "Indexing" INDEXING_PID start_indexing
    keep_running "Connector" CONNECTOR_PID start_connector
    keep_running "Query" QUERY_PID start_query
    if [ "$KH_READ_COUNT" -gt 0 ]; then
        keep_running "Knowledge Hub read service" KH_READ_PID spawn_kh_read
    fi
    if harness_worker_enabled; then
        keep_running "Agent harness worker" AGENT_HARNESS_WORKER_PID start_agent_harness_worker
    fi
    if model_gateway_enabled; then
        keep_running "Model gateway" MODEL_GATEWAY_PID start_model_gateway
    fi
    if paid_calls_enabled; then
        keep_running "Paid-call endpoint" PAID_CALLS_PID spawn_paid_calls
    fi
    if [ "${USE_PARSING_SERVICE:-false}" = "true" ]; then
        if [ "$RUN_LOCAL_PARSING" = "true" ]; then
            keep_running "Parsing" PARSING_PID start_parsing
        fi
        keep_running "Extraction" EXTRACTION_PID start_extraction
    fi
done

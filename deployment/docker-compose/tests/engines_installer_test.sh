#!/usr/bin/env bash
# ==============================================================================
# install.sh --enable-engines / --disable-engines -- pure bash, no Docker, no
# network, no root. The installer runs against a recording docker (and curl) on
# PATH that keeps the containers, images and compose config of one fake stack.
#
#   EN-1  enable on an image with the harness: the .env keys, the engine images
#         built with engine-build.sh, the app restarted last, every compose call
#         with the admin's overrides and nothing recreated but app/broker/proxies
#   EN-2  a second enable changes nothing
#   EN-3  disable: keys off, the app restarted, images kept; a second is a no-op
#   EN-4  harness off (.env or PIPESHUB_AGENT_HARNESS=off): refused, nothing changed
#   EN-5  an image without the sandbox broker (v1.3.0 and older): refused
#   EN-6  --upgrade without the flag writes no engine key
#   EN-7  a curl install copies the engine build files out of the pinned app image
#         (no download); an image without them is refused; air-gapped, loaded
#         images need none
#   EN-8  a data store whose image would change stops the run before any `up`
#   EN-9  COMPOSE_FILE in .env is honoured with the overrides
#   EN-10 an install on SANDBOX_MODE=docker moves to the broker first
#   EN-11 a missing build prerequisite stops with one line, nothing changed
#   EN-12 the helpers: who may run engines, gVisor's skip lines, bzip2/tar
#   EN-13 the wizard: off by default, PIPESHUB_ENGINES=on keeps it on
#
# Run: bash deployment/docker-compose/tests/engines_installer_test.sh
# ==============================================================================
# shellcheck disable=SC2016,SC2030,SC2031,SC2034
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
INSTALLER="$COMPOSE_DIR/install.sh"

TMP_ROOT="$(mktemp -d)"
trap 'rm -rf "$TMP_ROOT"' EXIT

PASS_FILE="$TMP_ROOT/.pass"; FAIL_FILE="$TMP_ROOT/.fail"
: >"$PASS_FILE"; : >"$FAIL_FILE"
pass() { printf "  ok   - %s\n" "$1"; echo x >>"$PASS_FILE"; }
fail() { printf "  FAIL - %s\n" "$1"; echo "$1" >>"$FAIL_FILE"; }
eq() { # eq "desc" actual expected
  if [[ "$2" == "$3" ]]; then pass "$1"; else
    fail "$1"; printf "         expected: %s\n         got:      %s\n" "$3" "$2"; fi
}
contains() { # contains "desc" haystack needle
  if [[ "$2" == *"$3"* ]]; then pass "$1"; else
    fail "$1"; printf "         expected to contain: %s\n         in: %s\n" "$3" "$(printf '%s' "$2" | tail -n 15)"; fi
}
lacks() { # lacks "desc" haystack needle
  if [[ "$2" != *"$3"* ]]; then pass "$1"; else
    fail "$1"; printf "         expected not to contain: %s\n" "$3"; fi
}
extract_fn() { awk -v fn="$1" '$0 ~ "^"fn"\\(\\) \\{"{g=1} g{print} g&&/^\}/{exit}' "$2"; }

OPENCODE_IMAGE="pxh-opencode-tools:1.0.0-ph1"
CODEX_IMAGE="pxh-codex-tools:2.0.0-ph1"

allowlist_json() {
  printf '{"engines": [{"kind": "opencode", "version": "1.0.0", "image": "%s"}, {"kind": "codex", "version": "2.0.0", "image": "%s"}, {"kind": "claude_code", "version": "3", "image": "pxh-claude-code-tools:3"}]}\n' \
    "$OPENCODE_IMAGE" "$CODEX_IMAGE"
}

# A fake engine-build.sh: records its kind and "builds" the run image the allowlist beside it names.
write_engine_build() { # args: path
  mkdir -p "$(dirname "$1")"
  cat >"$1" <<'EOF'
#!/bin/sh
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
echo "engine-build $1 from $HERE" >>"$BUILD_LOG"
case "$1" in
  opencode) echo "pxh-opencode-tools:1.0.0-ph1" >>"$STATE/images" ;;
  codex) echo "pxh-codex-tools:2.0.0-ph1" >>"$STATE/images" ;;
esac
EOF
  chmod +x "$1"
}

# The recording docker. State: images (one per line), running ("service cid"), cimage.<cid>, cenv.<cid>,
# config_images ("service image": what the compose files this run reads would give each service).
make_stubs() { # args: bindir
  local bin="$1"
  mkdir -p "$bin"
  cat >"$bin/docker" <<'EOF'
#!/usr/bin/env bash
echo "docker $*" >>"$DOCKER_LOG"
envfile=""
if [[ "$1" == compose ]]; then
  shift
  args=()
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -f|-p|--progress) shift 2 ;;
      --env-file) envfile="$2"; shift 2 ;;
      *) args+=("$1"); shift ;;
    esac
  done
  set -- "${args[@]}"
  case "$1" in
    version) [[ "${2:-}" == --short ]] && echo "2.29.0" || echo "Docker Compose version v2.29.0"; exit 0 ;;
    ps)
      svc="${*: -1}"
      awk -v s="$svc" '$1 == s {print $2}' "$STATE/running"; exit 0 ;;
    config)
      svc="${*: -1}"
      awk -v s="$svc" '$1 == s {print $2}' "$STATE/config_images"; exit 0 ;;
    up)
      for a in "${@:2}"; do
        [[ "$a" == -* ]] && continue
        cid="c-$a"
        awk -v s="$a" '$1 != s' "$STATE/running" >"$STATE/running.tmp"; mv "$STATE/running.tmp" "$STATE/running"
        echo "$a $cid" >>"$STATE/running"
        awk -v s="$a" '$1 == s {print $2}' "$STATE/config_images" >"$STATE/cimage.$cid"
        if [[ "$a" == pipeshub-ai ]]; then
          runs="$(grep -E '^HARNESS_ENGINE_RUNS=' "$envfile" | tail -1 | cut -d= -f2-)"
          mode="$(grep -E '^SANDBOX_MODE=' "$envfile" | tail -1 | cut -d= -f2-)"
          printf 'HARNESS_ENGINE_RUNS=%s\nSANDBOX_MODE=%s\n' "${runs:-false}" "$mode" >"$STATE/cenv.$cid"
        fi
      done
      exit 0 ;;
    *) exit 0 ;;
  esac
fi
case "$1" in
  --version) echo "Docker version 27.0.0"; exit 0 ;;
  info)
    case "$*" in
      *Runtimes*) printf '%s' "${RUNTIMES_JSON:-{\}}" ;;
      *OperatingSystem*) printf '%s' "${DOCKER_OS:-Ubuntu 24.04}" ;;
      *SecurityOptions*) printf '[]' ;;
      *MemTotal*) printf '0' ;;
    esac
    exit 0 ;;
  inspect)
    cid="${*: -1}"
    case "$*" in
      *Health*) echo healthy ;;
      *Config.Image*) cat "$STATE/cimage.$cid" 2>/dev/null ;;
      *Config.Env*) cat "$STATE/cenv.$cid" 2>/dev/null ;;
    esac
    exit 0 ;;
  image)
    img="${*: -1}"
    [[ "$*" == *--format* ]] && { img="$3"; [[ "$*" == *'{{.Id}}'* ]] && { printf '%s' "${APP_IMAGE_ID:-sha256:app}"; exit 0; }; }
    grep -qxF "$img" "$STATE/images" ;;
  create) echo "ctr-app" ;;
  cp)
    # docker cp CONTAINER:PATH DEST, out of the fake app image's filesystem.
    [[ -n "${APP_IMAGE_FS:-}" ]] || exit 1
    src="${2#*:}"
    [[ -e "${APP_IMAGE_FS}${src}" ]] || exit 1
    cp -a "${APP_IMAGE_FS}${src}" "$3" ;;
  run)
    [[ -n "${APP_ALLOWLIST:-}" ]] || exit 1
    cat "$APP_ALLOWLIST" ;;
  build) [[ -z "${NO_DOCKER_BUILD:-}" ]] ;;
  volume|buildx) exit 1 ;;
  *) exit 0 ;;
esac
EOF
  cat >"$bin/curl" <<'EOF'
#!/usr/bin/env bash
out=""; url=""; code=false
args=("$@")
for ((i=0; i<${#args[@]}; i++)); do
  case "${args[$i]}" in
    -o) out="${args[$((i+1))]}" ;;
    -w) code=true ;;
    http://*|https://*) url="${args[$i]}" ;;
  esac
done
echo "$url" >>"$CURL_LOG"
if $code; then
  host="${url#https://}"; host="${host%%/*}"
  [[ ",${UNREACHABLE:-}," == *",$host,"* ]] && { printf '000'; exit 7; }
  printf '200'; exit 0
fi
exit 22
EOF
  # Nothing in these tests may need root: a sudo that is called fails loudly.
  printf '#!/bin/sh\necho "sudo $*" >>"$DOCKER_LOG"\nexit 1\n' >"$bin/sudo"
  printf '#!/bin/sh\necho "runsc version release-20261005.0"\n' >"$bin/runsc"
  chmod +x "$bin/docker" "$bin/curl" "$bin/sudo" "$bin/runsc"
}

# One fake install. layout: repo (the installer in a checkout, engine build files beside it) or curl (the installer
# and docker-compose.yml alone). Sets WORK (the installer's directory), STATE and the logs.
new_install() { # args: name layout
  local root="$TMP_ROOT/$1"
  mkdir -p "$root"
  if [[ "$2" == repo ]]; then
    WORK="$root/deployment/docker-compose"
    write_engine_build "$root/deployment/sandbox-images/engine-build.sh"
    mkdir -p "$root/backend/python/harness_engines"
    allowlist_json >"$root/backend/python/harness_engines/allowlist.json"
  else
    WORK="$root/pipeshub"
  fi
  mkdir -p "$WORK"
  cp "$INSTALLER" "$WORK/install.sh"
  echo "services: {}" >"$WORK/docker-compose.yml"
  echo "services: {}" >"$WORK/docker-compose.custom.yml"
  BIN="$root/bin"; STATE="$root/state"
  DOCKER_LOG="$root/docker.log"; CURL_LOG="$root/curl.log"; BUILD_LOG="$root/build.log"
  mkdir -p "$STATE"
  : >"$DOCKER_LOG"; : >"$CURL_LOG"; : >"$BUILD_LOG"; : >"$STATE/images"
  make_stubs "$BIN"
  cat >"$WORK/.env" <<EOF
COMPOSE_PROJECT_NAME=eng
DEPLOY_TYPE=slim
IMAGE_TAG=1.4.0
IMAGE_SOURCE=prebuilt
COMPOSE_PROFILES=graph-neo4j,sandbox,sandbox-broker
SANDBOX_MODE=broker
DATA_STORE=neo4j
KV_STORE_TYPE=redis
MESSAGE_BROKER=redis
REDIS_PASSWORD=r
QDRANT_API_KEY=q
KAFKA_PASSWORD=k
EGRESS_PROXY_COMPONENT_KEY=e
SANDBOX_BROKER_COMPONENT_KEY=s
DOCKER_PROXY_BROKER_TOKEN=d
DOCKER_PROXY_TOKEN=
AGENT_HARNESS_WORKER_ENABLED=true
PIPESHUB_HARDENED=true
APP_PORT=3000
PIPESHUB_COMPOSE_OVERRIDES=docker-compose.custom.yml
EOF
  chmod 600 "$WORK/.env"
  # The running stack: the app with engines off, the stores, the broker and its proxies.
  local svc
  : >"$STATE/running"
  printf '%s\n' "pipeshub-ai pxh/app:1.4.0" "mongodb mongo:8.0.17" "redis redis:7" "qdrant qdrant/qdrant:v1.20.2" \
    "neo4j neo4j:5" "docker-socket-proxy pxh/app:1.4.0" "egress-proxy pxh/app:1.4.0" "sandbox-broker pxh/app:1.4.0" \
    >"$STATE/config_images"
  while read -r svc _; do
    echo "$svc c-$svc" >>"$STATE/running"
    awk -v s="$svc" '$1 == s {print $2}' "$STATE/config_images" >"$STATE/cimage.c-$svc"
  done <"$STATE/config_images"
  printf 'HARNESS_ENGINE_RUNS=false\nSANDBOX_MODE=broker\n' >"$STATE/cenv.c-pipeshub-ai"
}

run_install() { # args: installer args... ; extra environment in RUN_ENV (array). Sets OUT and RC.
  RC=0
  OUT="$(cd "$WORK" && env PATH="$BIN:$PATH" HOME="$TMP_ROOT" STATE="$STATE" DOCKER_LOG="$DOCKER_LOG" \
    CURL_LOG="$CURL_LOG" BUILD_LOG="$BUILD_LOG" APP_IMAGE_FS="${APP_IMAGE_FS:-}" \
    PIPESHUB_IMAGE_CAPABILITIES="${CAPS-sandbox-broker,secret-key-file,agent-harness,engine-build-files}" \
    RUNTIMES_JSON="{\"runc\":{\"path\":\"runc\"},\"runsc\":{\"path\":\"$BIN/runsc\",\"runtimeArgs\":[\"--oci-seccomp\"]}}" \
    PIPESHUB_GVISOR_BIN_DIR="$BIN" HEALTH_WAIT_SECS=6 SANDBOX_BROKER_WAIT_SECS=6 \
    ${RUN_ENV[@]+"${RUN_ENV[@]}"} bash ./install.sh "$@" </dev/null 2>&1)" || RC=$?
}
RUN_ENV=()

compose_calls() { grep '^docker compose' "$DOCKER_LOG" | grep -v ' version' || true; }
ups() { grep '^docker compose' "$DOCKER_LOG" | grep ' up ' | sed -E 's/.* up //' || true; }

echo "== EN-1 enable on an image with the harness (a checkout) =="
new_install enable repo
run_install --enable-engines
eq "--enable-engines exits 0" "$RC" "0"
env_now="$(cat "$WORK/.env")"
contains ".env has HARNESS_ENGINE_RUNS=true" "$env_now" $'\nHARNESS_ENGINE_RUNS=true'
contains ".env has PIPESHUB_ENGINES=on" "$env_now" $'\nPIPESHUB_ENGINES=on'
eq "both engines are built with engine-build.sh from the checkout" "$(sed -E 's/ from .*//' "$BUILD_LOG" | tr '\n' ' ')" "engine-build opencode engine-build codex "
contains "from the checkout's own sandbox-images" "$(cat "$BUILD_LOG")" "$TMP_ROOT/enable/deployment/sandbox-images"
eq "a checkout downloads nothing (no API or tarball fetch)" "$(grep -cE 'codeload|api.github.com' "$CURL_LOG")" "0"
eq "only the app is restarted (the broker was already up)" "$(ups)" "-d --no-deps pipeshub-ai"
eq "every compose call reads the admin's override" "$(compose_calls | grep -vc -- '-f docker-compose.custom.yml')" "0"
eq "no compose call names docker-compose.yml alone" "$(compose_calls | grep -c -- "-f $WORK/docker-compose.yml -p")" "0"
lacks "no data store is started or recreated" "$(ups)" "mongodb"
contains "the summary says engines are on" "$OUT" "Coding engines:  on (HARNESS_ENGINE_RUNS=true)"
contains "the summary names gVisor" "$OUT" "gVisor (runsc) registered with Docker"
eq "nothing ran under sudo (beyond the installer's sudo -n probe)" "$(grep '^sudo ' "$DOCKER_LOG" | grep -vc '^sudo -n true$')" "0"

echo "== EN-2 a second enable changes nothing =="
cp "$WORK/.env" "$TMP_ROOT/env.after-first"
: >"$DOCKER_LOG"; : >"$BUILD_LOG"
run_install --enable-engines
eq "the second run exits 0" "$RC" "0"
eq ".env is unchanged" "$(cmp -s "$WORK/.env" "$TMP_ROOT/env.after-first" && echo same)" "same"
eq "nothing is started or restarted" "$(ups)" ""
eq "nothing is built" "$(cat "$BUILD_LOG")" ""
contains "and it says so" "$OUT" "Nothing changed: coding engines were already on."

echo "== EN-3 disable =="
: >"$DOCKER_LOG"
run_install --disable-engines
eq "--disable-engines exits 0" "$RC" "0"
env_now="$(cat "$WORK/.env")"
contains ".env has HARNESS_ENGINE_RUNS=false" "$env_now" $'\nHARNESS_ENGINE_RUNS=false'
contains ".env has PIPESHUB_ENGINES=off" "$env_now" $'\nPIPESHUB_ENGINES=off'
eq "only the app is restarted" "$(ups)" "-d --no-deps pipeshub-ai"
eq "the engine images are kept" "$(grep -c pxh- "$STATE/images")" "2"
lacks "nothing is removed" "$(cat "$DOCKER_LOG")" " rmi "
cp "$WORK/.env" "$TMP_ROOT/env.after-disable"; : >"$DOCKER_LOG"
run_install --disable-engines
eq "a second disable leaves .env as it is" "$(cmp -s "$WORK/.env" "$TMP_ROOT/env.after-disable" && echo same)" "same"
eq "and restarts nothing" "$(ups)" ""
contains "and says so" "$OUT" "Nothing changed: coding engines were already off."
: >"$DOCKER_LOG"
run_install --enable-engines
eq "enable after disable restarts only the app" "$(ups)" "-d --no-deps pipeshub-ai"
eq "and builds nothing (the images stayed)" "$(cat "$BUILD_LOG")" ""

echo "== EN-4 harness off: refused, nothing changed =="
new_install harness-off repo
sed -i.bak 's/^AGENT_HARNESS_WORKER_ENABLED=true$/AGENT_HARNESS_WORKER_ENABLED=false/' "$WORK/.env" && rm -f "$WORK/.env.bak"
cp "$WORK/.env" "$TMP_ROOT/env.before"
run_install --enable-engines
lacks "refused (non-zero exit)" "$RC" "0"
contains "says the harness is off" "$OUT" "the agent harness is off on this install"
eq ".env is unchanged" "$(cmp -s "$WORK/.env" "$TMP_ROOT/env.before" && echo same)" "same"
eq "nothing is started" "$(ups)" ""
eq "nothing is built" "$(cat "$BUILD_LOG")" ""
sed -i.bak 's/^AGENT_HARNESS_WORKER_ENABLED=false$/AGENT_HARNESS_WORKER_ENABLED=true/' "$WORK/.env" && rm -f "$WORK/.env.bak"
cp "$WORK/.env" "$TMP_ROOT/env.before"
RUN_ENV=(PIPESHUB_AGENT_HARNESS=off)
run_install --enable-engines
RUN_ENV=()
lacks "PIPESHUB_AGENT_HARNESS=off is refused too" "$RC" "0"
eq "and changes nothing" "$(cmp -s "$WORK/.env" "$TMP_ROOT/env.before" && echo same)" "same"

echo "== EN-5 an image without the sandbox broker (v1.3.0 and older): refused =="
new_install old-image repo
cp "$WORK/.env" "$TMP_ROOT/env.before"
CAPS=none run_install --enable-engines
lacks "refused (non-zero exit)" "$RC" "0"
contains "with the upgrade-first line" "$OUT" "this app version has no coding engines; upgrade first"
eq ".env is unchanged" "$(cmp -s "$WORK/.env" "$TMP_ROOT/env.before" && echo same)" "same"
eq "nothing is started" "$(ups)" ""
eq "nothing is built" "$(cat "$BUILD_LOG")" ""
CAPS="sandbox-broker,secret-key-file" run_install --enable-engines
lacks "an image without the harness is refused too" "$RC" "0"

echo "== EN-6 --upgrade without the flag writes no engine key =="
new_install upgrade repo
run_install --upgrade --print-env-only
eq "--upgrade --print-env-only exits 0" "$RC" "0"
eq "no engine key is written" "$(grep -cE '^(PIPESHUB_ENGINES|HARNESS_ENGINE_RUNS)=' "$WORK/.env")" "0"
lacks "and the summary does not mention engines" "$OUT" "Coding engines:"
printf 'PIPESHUB_ENGINES=off\nHARNESS_ENGINE_RUNS=false\n' >>"$WORK/.env"
run_install --upgrade --print-env-only
eq "an upgrade keeps engines off as .env has them" "$(grep -E '^(PIPESHUB_ENGINES|HARNESS_ENGINE_RUNS)=' "$WORK/.env" | tr '\n' ' ')" "PIPESHUB_ENGINES=off HARNESS_ENGINE_RUNS=false "
run_install --upgrade --print-env-only --enable-engines
lacks "--enable-engines with --print-env-only is refused" "$RC" "0"
eq "and writes nothing" "$(grep -E '^(PIPESHUB_ENGINES|HARNESS_ENGINE_RUNS)=' "$WORK/.env" | tr '\n' ' ')" "PIPESHUB_ENGINES=off HARNESS_ENGINE_RUNS=false "
eq "the upgrade path does not touch the host (no sudo, no build)" "$(grep -c '^sudo ' "$DOCKER_LOG")$(wc -l <"$BUILD_LOG" | tr -d ' ')" "00"

echo "== EN-7 a curl install copies the engine build files out of the app image =="
APP_IMAGE_FS="$TMP_ROOT/app-image-fs"
src="$APP_IMAGE_FS/app/engine-src/deployment/sandbox-images"
write_engine_build "$src/engine-build.sh"
mkdir -p "$src/opencode/tools" "$src/codex" "$APP_IMAGE_FS/app/python/harness_engines/pipeshub"
echo tool >"$src/opencode/tools/requirements.lock"
ln -s ../opencode/tools "$src/codex/tools"
allowlist_json >"$APP_IMAGE_FS/app/python/harness_engines/allowlist.json"
echo ph >"$APP_IMAGE_FS/app/python/harness_engines/pipeshub/ph.py"
echo nope >"$APP_IMAGE_FS/app/python/harness_engines/release.py"
new_install curl-install curl
run_install --enable-engines
eq "a curl install enables engines" "$RC" "0"
eq "and downloads nothing from GitHub" "$(grep -cE 'codeload|api.github.com' "$CURL_LOG")" "0"
contains "the files come out of a container of the app image" "$(cat "$DOCKER_LOG")" "docker create --network none"
eng="$WORK/.engines-src"
eq "the build files keep the repository layout" "$( [[ -f "$eng/deployment/sandbox-images/engine-build.sh" && -f "$eng/backend/python/harness_engines/allowlist.json" && -f "$eng/backend/python/harness_engines/pipeshub/ph.py" ]] && echo yes)" "yes"
eq "codex/tools stays a symlink to opencode/tools" "$(readlink "$eng/deployment/sandbox-images/codex/tools")" "../opencode/tools"
eq "nothing else of the image is copied" "$( [[ ! -e "$eng/backend/python/harness_engines/release.py" ]] && echo yes)" "yes"
eq "the image is recorded" "$(cat "$eng/SOURCE_IMAGE")" "sha256:app"
contains "the container is removed" "$(cat "$DOCKER_LOG")" "docker rm -f ctr-app"
contains "engine-build.sh runs from there" "$(cat "$BUILD_LOG")" "$eng/deployment/sandbox-images"
contains ".env has HARNESS_ENGINE_RUNS=true" "$(cat "$WORK/.env")" $'\nHARNESS_ENGINE_RUNS=true'
# The same image again, after the images were removed: the files on disk are reused.
: >"$DOCKER_LOG"; : >"$BUILD_LOG"; : >"$STATE/images"
run_install --enable-engines
eq "a second build from the same image copies nothing" "$(grep -c 'docker cp' "$DOCKER_LOG")" "0"
eq "and builds both images again" "$(grep -c engine-build "$BUILD_LOG")" "2"
# A newer app image: its own files replace the old copy.
: >"$DOCKER_LOG"; : >"$STATE/images"
RUN_ENV=(APP_IMAGE_ID=sha256:newer)
run_install --enable-engines
RUN_ENV=()
eq "a new app image is copied again" "$(cat "$eng/SOURCE_IMAGE")" "sha256:newer"
# An app image from before engine-build-files: refused, nothing downloaded or built.
new_install old-image curl
CAPS="sandbox-broker,secret-key-file,agent-harness"
run_install --enable-engines
unset CAPS
lacks "an image without the build files is refused" "$RC" "0"
contains "and says how to get them" "$OUT" "does not carry the engine build files"
eq "with nothing downloaded" "$(grep -cE 'codeload|api.github.com' "$CURL_LOG")" "0"
eq "nothing built" "$(wc -l <"$BUILD_LOG" | tr -d ' ')" "0"
lacks "and engines left off" "$(cat "$WORK/.env")" "HARNESS_ENGINE_RUNS=true"
APP_IMAGE_FS=""
# Air-gapped: the images are loaded and the app image lists them; nothing is fetched, nothing needs a network.
new_install airgap curl
allowlist_json >"$TMP_ROOT/app-allowlist.json"
printf '%s\n' "$OPENCODE_IMAGE" "$CODEX_IMAGE" >"$STATE/images"
RUN_ENV=(APP_ALLOWLIST="$TMP_ROOT/app-allowlist.json" "UNREACHABLE=github.com,pypi.org,registry.npmjs.org")
run_install --enable-engines
RUN_ENV=()
eq "air-gapped with the images loaded: exits 0" "$RC" "0"
eq "and makes no network call" "$(wc -l <"$CURL_LOG" | tr -d ' ')" "0"
eq "and builds nothing" "$(cat "$BUILD_LOG")" ""
eq "and fetches no build files" "$( [[ ! -e "$WORK/.engines-src" ]] && echo none)" "none"
contains "and turns engines on" "$(cat "$WORK/.env")" $'\nHARNESS_ENGINE_RUNS=true'

echo "== EN-8 a data store whose image would change stops the run =="
new_install stateful repo
sed -i.bak 's|^qdrant qdrant/qdrant:v1.20.2$|qdrant qdrant/qdrant:v1.17.0|' "$STATE/config_images" && rm -f "$STATE/config_images.bak"
cp "$WORK/.env" "$TMP_ROOT/env.before"
run_install --enable-engines
lacks "refused (non-zero exit)" "$RC" "0"
contains "names the store and both images" "$OUT" "qdrant runs qdrant/qdrant:v1.20.2, but the compose files this run reads"
contains "and the image it would get" "$OUT" "would run qdrant/qdrant:v1.17.0"
eq "nothing is started or recreated" "$(ups)" ""
eq ".env is unchanged" "$(cmp -s "$WORK/.env" "$TMP_ROOT/env.before" && echo same)" "same"
eq "nothing is built" "$(cat "$BUILD_LOG")" ""
: >"$DOCKER_LOG"
run_install --disable-engines
eq "disable on an install whose engines are off does not reach the guard" "$RC" "0"

echo "== EN-9 COMPOSE_FILE in .env is honoured =="
new_install compose-file repo
echo "services: {}" >"$WORK/docker-compose.site.yml"
echo "COMPOSE_FILE=docker-compose.yml:docker-compose.site.yml" >>"$WORK/.env"
run_install --enable-engines
eq "exits 0" "$RC" "0"
eq "every compose call reads the files COMPOSE_FILE names" "$(compose_calls | grep -vc -- '-f docker-compose.yml -f docker-compose.site.yml')" "0"
eq "and the overrides after them" "$(compose_calls | grep -vc -- '-f docker-compose.site.yml -f docker-compose.custom.yml')" "0"

echo "== EN-10 an install on SANDBOX_MODE=docker moves to the broker first =="
new_install docker-mode repo
sed -i.bak -e 's/^SANDBOX_MODE=broker$/SANDBOX_MODE=docker/' -e 's/^COMPOSE_PROFILES=.*/COMPOSE_PROFILES=graph-neo4j,sandbox/' \
  -e 's/^DOCKER_PROXY_TOKEN=$/DOCKER_PROXY_TOKEN=apptoken/' "$WORK/.env" && rm -f "$WORK/.env.bak"
awk '$1 != "sandbox-broker" && $1 != "egress-proxy"' "$STATE/running" >"$STATE/r" && mv "$STATE/r" "$STATE/running"
printf 'HARNESS_ENGINE_RUNS=false\nSANDBOX_MODE=docker\n' >"$STATE/cenv.c-pipeshub-ai"
run_install --enable-engines
eq "exits 0" "$RC" "0"
eq "the broker and its proxies first, the proxy again for its new credential, the app last" "$(ups | tr '\n' '|')" \
  "-d --no-deps docker-socket-proxy|-d --no-deps egress-proxy|-d --no-deps sandbox-broker|-d --no-deps docker-socket-proxy|-d --no-deps pipeshub-ai|"
env_now="$(cat "$WORK/.env")"
contains ".env moves to SANDBOX_MODE=broker" "$env_now" $'\nSANDBOX_MODE=broker'
contains "with the broker's profile" "$env_now" $'\nCOMPOSE_PROFILES=graph-neo4j,sandbox,sandbox-broker'
contains "and the app's proxy credential cleared" "$env_now" $'\nDOCKER_PROXY_TOKEN=\n'
contains "the app runs on the broker with engines on" "$(cat "$STATE/cenv.c-pipeshub-ai")" "SANDBOX_MODE=broker"
new_install e2b repo
sed -i.bak 's/^SANDBOX_MODE=broker$/SANDBOX_MODE=e2b/' "$WORK/.env" && rm -f "$WORK/.env.bak"
run_install --enable-engines
lacks "an install on SANDBOX_MODE=e2b is refused" "$RC" "0"
contains "with what to change" "$OUT" "coding engines need the sandbox broker (set SANDBOX_MODE=broker"

echo "== EN-11 a missing build prerequisite stops with one line =="
new_install no-net repo
cp "$WORK/.env" "$TMP_ROOT/env.before"
RUN_ENV=(UNREACHABLE=pypi.org)
run_install --enable-engines
RUN_ENV=()
lacks "no route to pypi.org: refused" "$RC" "0"
contains "naming it" "$OUT" "building the engine images needs a route to pypi.org"
eq "nothing is changed" "$(cmp -s "$WORK/.env" "$TMP_ROOT/env.before" && echo same)" "same"
RUN_ENV=(NO_DOCKER_BUILD=1)
run_install --enable-engines
RUN_ENV=()
contains "no docker build: refused naming it" "$OUT" "building the engine images needs docker build"
new_install stopped repo
: >"$STATE/running"
run_install --enable-engines
lacks "a stack that is not running is refused" "$RC" "0"
contains "with how to start it" "$OUT" "start it with ./install.sh, then re-run with --enable-engines"

echo "== EN-12 the helpers =="
(
  for fn in image_can engines_unsupported_reason engines_gvisor_line ensure_gvisor_tools engines_env_block; do
    eval "$(extract_fn "$fn" "$INSTALLER")"
  done
  all="sandbox-broker,secret-key-file,agent-harness"
  eq "this release on the broker can" "$(engines_unsupported_reason "$all" true slim broker)" ""
  eq "docker mode can (it moves to the broker)" "$(engines_unsupported_reason "$all" true full docker)" ""
  eq "an .env from before the broker can" "$(engines_unsupported_reason "$all" true slim __unset__)" ""
  eq "an unreadable label is this release's" "$(engines_unsupported_reason unknown true slim broker)" ""
  contains "no label: upgrade first" "$(engines_unsupported_reason none true slim broker)" "upgrade first"
  contains "harness off" "$(engines_unsupported_reason "$all" false slim broker)" "the agent harness is off"
  contains "eval" "$(engines_unsupported_reason "$all" true eval __unset__)" "an eval deployment has no code execution"
  contains "code execution off" "$(engines_unsupported_reason "$all" true slim "")" "SANDBOX_MODE is blank"
  contains "local mode" "$(engines_unsupported_reason "$all" true slim local)" "SANDBOX_MODE=local"
  for state in skip:docker_desktop skip:wsl skip:rootless skip:remote_daemon; do
    line="$(engines_gvisor_line "$state")"
    contains "gVisor skip line for ${state#skip:}" "$line" "not installed"
    eq "one line for ${state#skip:}" "$(printf '%s\n' "$line" | wc -l | tr -d ' ')" "1"
  done
  eq "no engine lines unless engines were turned on or off" "$(engines_env_block "")" ""
  eq "on lines" "$(engines_env_block on | grep -v '^#' | tr '\n' ' ')" "PIPESHUB_ENGINES=on HARNESS_ENGINE_RUNS=true "
  # bzip2/tar: installed with the package manager, or one line naming them.
  info() { :; }; warn() { echo "warn: $*"; }; die() { echo "die: $*"; exit 1; }
  d="$TMP_ROOT/pm"; mkdir -p "$d"
  ln -sf "$(command -v env)" "$d/env"; ln -sf "$(command -v tar)" "$d/tar"
  printf '#!/bin/sh\n[ "$1" = install ] && { printf "#!/bin/sh\\n" >"%s/bzip2"; /bin/chmod +x "%s/bzip2"; }\necho "apt-get $*" >>"%s/apt.log"\nexit 0\n' "$d" "$d" "$d" >"$d/apt-get"
  chmod +x "$d/apt-get"
  ( PATH="$d"; ensure_gvisor_tools "" ) && pass "a missing bzip2 is installed with apt-get" || fail "a missing bzip2 is installed with apt-get"
  contains "apt-get was asked for bzip2 only" "$(cat "$d/apt.log")" "install -y -qq bzip2"
  rm -f "$d/apt-get" "$d/bzip2"
  out="$( PATH="$d"; ENGINES_STRICT=true; ensure_gvisor_tools "" )"
  contains "no package manager: stops with one line naming them" "$out" "die: gVisor needs bzip2, which this host lacks"
  out="$( PATH="$d"; ENGINES_STRICT=false; ensure_gvisor_tools "" )"; rc=$?
  contains "outside --enable-engines it only warns" "$out" "warn: gVisor needs bzip2"
  eq "and returns non-zero so gVisor is skipped" "$rc" "1"
)
inner="$(cat "$INSTALLER")"
contains "the host packages are installed only for a run that asked for engines" "$inner" \
  'if [[ "${ENGINES_HOST_OK:-false}" == true ]] && ! ensure_gvisor_tools "$sudo"; then'
help="$(PATH="$BIN:$PATH" bash "$WORK/install.sh" --help 2>&1)"
contains "--help names --enable-engines" "$help" "--enable-engines"
contains "--help names --disable-engines" "$help" "--disable-engines"

echo "== EN-13 the wizard =="
new_install wizard repo
rm -f "$WORK/.env"
run_install --yes --print-env-only
eq "a fresh --yes install exits 0" "$RC" "0"
eq "and writes no engine key (off by default)" "$(grep -cE '^(PIPESHUB_ENGINES|HARNESS_ENGINE_RUNS)=' "$WORK/.env")" "0"
rm -f "$WORK/.env"
RUN_ENV=(PIPESHUB_ENGINES=on)
run_install --yes --print-env-only
RUN_ENV=()
eq "PIPESHUB_ENGINES=on makes the default on" "$(grep -E '^(PIPESHUB_ENGINES|HARNESS_ENGINE_RUNS)=' "$WORK/.env" | tr '\n' ' ')" "PIPESHUB_ENGINES=on HARNESS_ENGINE_RUNS=true "
run_install --reconfigure --yes --print-env-only
eq "--reconfigure keeps engines on" "$(grep -E '^(PIPESHUB_ENGINES|HARNESS_ENGINE_RUNS)=' "$WORK/.env" | tr '\n' ' ')" "PIPESHUB_ENGINES=on HARNESS_ENGINE_RUNS=true "
rm -f "$WORK/.env"*
RUN_ENV=(PIPESHUB_ENGINES=on PIPESHUB_AGENT_HARNESS=off)
run_install --yes --print-env-only
RUN_ENV=()
eq "with the harness off the wizard never turns engines on" "$(grep -cE '^(PIPESHUB_ENGINES|HARNESS_ENGINE_RUNS)=' "$WORK/.env")" "0"
rm -f "$WORK/.env"*
RUN_ENV=(PIPESHUB_ENGINES=on)
CAPS=none run_install --yes --print-env-only
RUN_ENV=()
eq "an image without engines never gets the keys" "$(grep -cE '^(PIPESHUB_ENGINES|HARNESS_ENGINE_RUNS)=' "$WORK/.env")" "0"

echo "== static =="
if bash -n "$INSTALLER"; then pass "install.sh parses"; else fail "install.sh parses"; fi
if command -v shellcheck >/dev/null 2>&1; then
  if shellcheck -S warning "$0" >/dev/null; then pass "shellcheck (this file)"; else fail "shellcheck (this file)"; fi
else
  pass "shellcheck (skipped: not installed)"
fi

passed=$(wc -l <"$PASS_FILE" | tr -d ' ')
failed=$(wc -l <"$FAIL_FILE" | tr -d ' ')
printf "\nResults: %s passed, %s failed\n" "$passed" "$failed"
[[ "$failed" -eq 0 ]]

#!/usr/bin/env bash
# ==============================================================================
# install.sh --enable-engines / --disable-engines -- no Docker, no network, no
# root. The installer runs against a recording docker (and curl) on PATH that
# keeps the containers, images and compose config of one fake stack; the app
# image's python is played by this host's python3 against a fake image tree.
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
#   EN-14 the app image's allowlist decides, not a checkout that pins other images
#   EN-15 the app image is never pulled to read it; absent and allowlist-less images
#   EN-16 HARNESS_ENGINE_IMAGE_REGISTRY: the names the worker and broker run
#   EN-17 quoted .env values and COMPOSE_PATH_SEPARATOR
#   EN-18 a launch whose engine images fail leaves engines off in .env and says so
#   EN-19 --upgrade --version: a tag without engines is refused before it is saved
#   EN-20 --upgrade --enable-engines reads the saved compose files and guards the stores
#   EN-21 the harness the restart would run must be on
#   EN-22 an unhealthy sandbox broker stops the run before engines are turned on
#   EN-23 an exported HARNESS_ENGINE_RUNS does not override the installer's choice
#   EN-24 an app image that lacks some engine build files is refused; .dockerignore keeps them
#   EN-25 a launch whose move to the broker falls back to docker leaves engines off
#   EN-26 a proxy an earlier run left with the app's credential is recreated before engines go on
#   EN-27 a changed HARNESS_ENGINE_IMAGE_REGISTRY restarts the broker (checked healthy) and the app
#   EN-28 --upgrade --enable-engines reads the allowlist from the app image it launches, not the previous pin
#   EN-29 a stopped data store is guarded too
#   EN-30 engines on without gVisor say so
#   EN-31 a launch turns engines on only once the broker reports healthy
#   EN-32 a failed lookup of the proxy stops the run
#   EN-33 a lookup or inspect that fails stops the run with nothing changed
#   EN-34 a move to the broker whose lookups fail changes nothing
#   EN-35 a step that fails after the move restarts the app the way .env now says
#   EN-36 any failure after the move recovers the app, whichever helper stops the run
#   EN-37 a proxy restart does not stand in for a broker restart
#   CC-1  --add-claude-code: the newest accepted binary in ~/.local/share/claude/versions builds its own image
#   CC-2  a PATH to an older accepted version builds that version's image; a second run builds nothing
#   CC-3  a binary named as an accepted version with another digest is refused, nothing built
#   CC-4  a version the allowlist does not accept is refused naming the accepted ones and `claude install`
#   CC-5  no binary: a missing PATH, an empty versions folder
#   CC-6  --add-claude-code ends with the doctor's lines (ready, not ready, old image, app stopped), never failing
#   CC-7  a curl install builds from the app image's own build files; a registry name is tagged
#   CC-8  --add-claude-code runs on its own and needs an existing install
#   EN-38 --doctor, ready: one line per check, Claude Code its own line, exit 0, nothing changed
#   EN-39 --doctor, not ready: each fix, installer flags only where the installer has them, exit 1
#   EN-40 --doctor, checks that could not be read are unknown, never ok
#   EN-41 --doctor without a running app, without an install, or when Docker does not answer: exit 2
#   EN-42 --doctor on an app image without the readiness CLI: says to upgrade, exit 2
#   EN-43 --doctor when the app could not be asked: its reason, never a credential, exit 2
#   EN-44 the doctor at the end of --enable-engines never fails it
#   EN-45 --doctor with the harness off, --doctor with another action or a failure before parsing (exit 2), --help
#   EN-46 the doctor at the end of --upgrade while engines are on
#   EN-47 Docker on arm64: built where the release has arm64 engines; else refused before a build, with engines off
#   EN-48 the wizard does not offer engines where they cannot run, and says why
#
# Run: bash deployment/docker-compose/tests/engines_installer_test.sh
# ==============================================================================
# shellcheck disable=SC2016,SC2030,SC2031,SC2034
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
INSTALLER="$COMPOSE_DIR/install.sh"
HOST_PYTHON="$(command -v python3 || true)"
[[ -n "$HOST_PYTHON" ]] || { echo "these tests need python3 to play the app image's python" >&2; exit 1; }

TMP_ROOT="$(cd "$(mktemp -d)" && pwd -P)" # macOS: /var is a link, and the installer names the real folder
trap 'rm -rf "$TMP_ROOT"' EXIT
. "$SCRIPT_DIR/roomy_mac.sh"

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
APP_IMAGE="pipeshubai/pipeshub-ai:1.4.0"
# The Claude Code versions the fake allowlist accepts (CC-VERSIONS), newest first: each pinned by the sha256 of a fake
# binary whose content is its own name.
CC_NEW=3.1.0
CC_OLD=3.0.5
cc_digest() { printf 'claude %s\n' "$1" | "$HOST_PYTHON" -c 'import hashlib, sys; print("sha256:" + hashlib.sha256(sys.stdin.buffer.read()).hexdigest())'; }
CC_NEW_DIGEST="$(cc_digest "$CC_NEW")"
CC_OLD_DIGEST="$(cc_digest "$CC_OLD")"

allowlist_json() { # args: [opencode image] [codex image]
  printf '{"engines": [{"kind": "opencode", "version": "1.0.0", "image": "%s"}, {"kind": "codex", "version": "2.0.0", "image": "%s"}, {"kind": "claude_code", "version": "%s", "image": "pxh-claude-code-tools:%s-ph1", "binaryDigest": "%s", "supply": "admin"}, {"kind": "claude_code", "version": "%s", "image": "pxh-claude-code-tools:%s-ph1", "binaryDigest": "%s", "supply": "admin"}]}\n' \
    "${1:-$OPENCODE_IMAGE}" "${2:-$CODEX_IMAGE}" "$CC_NEW" "$CC_NEW" "$CC_NEW_DIGEST" "$CC_OLD" "$CC_OLD" "$CC_OLD_DIGEST"
}

# A fake engine-build.sh: records its arguments and "builds" the run image the allowlist at its ../.. names (with
# --version, that version's; with --binary, only when the binary hashes to that version's binaryDigest, as the real one).
write_engine_build() { # args: path
  mkdir -p "$(dirname "$1")"
  cat >"$1" <<'EOF'
#!/bin/sh
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
echo "engine-build $* from $HERE" >>"$BUILD_LOG"
[ -z "${BUILD_FAILS:-}" ] || exit 1
"$HOST_PYTHON" - "$HERE/../../backend/python/harness_engines/allowlist.json" "$@" >>"$STATE/images" <<'PY'
import hashlib, json, sys
path, kind, args = sys.argv[1], sys.argv[2], sys.argv[3:]
flags = dict(zip(args[::2], args[1::2]))
entry = next(e for e in json.load(open(path))["engines"]
             if e["kind"] == kind and flags.get("--version", e["version"]) == e["version"])
if "--binary" in flags:
    digest = "sha256:" + hashlib.sha256(open(flags["--binary"], "rb").read()).hexdigest()
    if digest != entry["binaryDigest"]:
        sys.exit("binary digest mismatch")
print(entry["image"])
PY
EOF
  chmod +x "$1"
}

# Claude Code's build files beside an engine-build.sh in DIR (the image directory, the relay, the files check).
write_claude_code_files() { # args: sandbox-images dir
  mkdir -p "$1/claude-code/licenses" "$1/opencode/relay"
  printf 'FROM scratch\n' >"$1/claude-code/Dockerfile"
  echo notice >"$1/claude-code/licenses/NOTICE.md"
  echo relay >"$1/opencode/relay/pxh-relay.c"
  cp "$COMPOSE_DIR/../sandbox-images/check-build-files.sh" "$1/"
}

# The app image's files the installer reads: the allowlist, pipeshub/ and the engine build files.
make_app_fs() { # args: dir [opencode image] [codex image]
  local src="$1/app/engine-src/deployment/sandbox-images" name
  write_engine_build "$src/engine-build.sh"
  cp "$COMPOSE_DIR/../sandbox-images/check-build-files.sh" "$src/"
  mkdir -p "$src/opencode/tools/licenses" "$src/opencode/licenses" "$src/opencode/relay" "$src/codex/licenses" \
    "$1/app/python/harness_engines/pipeshub"
  echo tool >"$src/opencode/tools/requirements.lock"
  echo notice >"$src/opencode/tools/licenses/NOTICE.md"
  ln -s ../opencode/tools "$src/codex/tools"
  printf 'FROM scratch\nCOPY tools/licenses/ /l/\n' >"$src/opencode/Dockerfile"
  printf 'FROM scratch\n' >"$src/codex/Dockerfile"
  echo notice >"$src/opencode/licenses/NOTICE.md"
  echo notice >"$src/codex/licenses/NOTICE.md"
  echo relay >"$src/opencode/relay/pxh-relay.c"
  write_claude_code_files "$src"
  allowlist_json "${2:-}" "${3:-}" >"$1/app/python/harness_engines/allowlist.json"
  for name in ph.py AGENTS.md VERSION install.sh; do echo "$name" >"$1/app/python/harness_engines/pipeshub/$name"; done
  echo nope >"$1/app/python/harness_engines/release.py"
  mkdir -p "$1/app/backend/dist/scripts"
  echo "// the readiness CLI; node (the stub) plays it" >"$1/app/backend/dist/scripts/engine-readiness.js"
}

# The readiness CLI's --json answers (engine-readiness.ts: orgId, setup, engines). A field the doctor must never print
# carries CRED_SENTINEL.
CRED_SENTINEL="wkr-cred-7f3a9c"
readiness_ready() {
  cat <<EOF
{"orgId": "o1", "credential": "$CRED_SENTINEL", "setup": {"ready": true, "readyEngines": ["opencode", "codex"], "checks": [
 {"id": "engine_sandbox", "state": "ok"}, {"id": "engine_runs", "state": "ok"},
 {"id": "isolation", "state": "ok", "engines": [{"kind": "opencode", "state": "ok"}, {"kind": "codex", "state": "ok"}, {"kind": "claude_code", "state": "ok"}]},
 {"id": "images", "state": "action_needed", "engines": [{"kind": "opencode", "state": "ok"}, {"kind": "codex", "state": "ok"}, {"kind": "claude_code", "state": "action_needed"}],
  "fix": {"kind": "server_command", "value": "./install.sh --enable-engines"}},
 {"id": "models", "state": "ok", "engines": [{"kind": "opencode", "state": "ok"}, {"kind": "codex", "state": "ok"}, {"kind": "claude_code", "state": "ok"}]},
 {"id": "labs", "state": "ok"}]},
 "engines": [{"kind": "opencode", "available": true}, {"kind": "codex", "available": true},
  {"kind": "claude_code", "available": false, "version": "2.1.7", "reason": {"code": "ENGINE_UNAVAILABLE"}}]}
EOF
}
# Every check needs action; engine_sandbox's fix is a server command this installer does not take (args: that command).
readiness_not_ready() {
  cat <<EOF
{"orgId": "o1", "setup": {"ready": false, "readyEngines": [], "checks": [
 {"id": "engine_sandbox", "state": "action_needed", "fix": {"kind": "server_command", "value": "$1"}},
 {"id": "engine_runs", "state": "action_needed", "fix": {"kind": "server_command", "value": "./install.sh --enable-engines"}},
 {"id": "isolation", "state": "action_needed", "engines": [{"kind": "opencode", "state": "action_needed"}, {"kind": "codex", "state": "action_needed"}],
  "fix": {"kind": "server_command", "value": "./install.sh --install-gvisor"}},
 {"id": "images", "state": "action_needed", "engines": [{"kind": "opencode", "state": "ok"}, {"kind": "codex", "state": "action_needed"}],
  "fix": {"kind": "server_command", "value": "./install.sh --enable-engines"}},
 {"id": "models", "state": "action_needed", "engines": [{"kind": "opencode", "state": "ok"}, {"kind": "codex", "state": "action_needed"}],
  "fix": {"kind": "app_link", "value": "/workspace/ai-models"}},
 {"id": "labs", "state": "action_needed", "fix": {"kind": "app_link", "value": "/workspace/labs"}}]}}
EOF
}
# opencode and codex ready; acp-opencode and acp-gemini signed by no key here, acp-goose without its image (args: ready 1|0).
readiness_acp() {
  local ready=true engines='["opencode", "codex"]' codex=ok codex_cause=""
  [[ "$1" == 1 ]] || { ready=false; engines='[]'; codex=action_needed; codex_cause=', "reasonCode": "engine_image_missing"'; }
  cat <<EOF
{"orgId": "o1", "setup": {"ready": $ready, "readyEngines": $engines, "checks": [
 {"id": "engine_sandbox", "state": "ok"}, {"id": "engine_runs", "state": "ok"},
 {"id": "isolation", "state": "ok", "engines": [{"kind": "opencode", "state": "ok"}, {"kind": "codex", "state": "ok"}, {"kind": "acp-opencode", "state": "ok"}, {"kind": "acp-gemini", "state": "ok"}, {"kind": "acp-goose", "state": "ok"}]},
 {"id": "images", "state": "action_needed", "engines": [{"kind": "opencode", "state": "ok"}, {"kind": "codex", "state": "$codex"$codex_cause},
  {"kind": "acp-opencode", "state": "action_needed", "reasonCode": "engine_profile_untrusted"},
  {"kind": "acp-gemini", "state": "action_needed", "reasonCode": "engine_profile_untrusted"},
  {"kind": "acp-goose", "state": "action_needed", "reasonCode": "engine_image_missing"}],
  "fix": {"kind": "server_command", "value": "./install.sh --enable-engines"}},
 {"id": "models", "state": "ok", "engines": [{"kind": "opencode", "state": "ok"}, {"kind": "codex", "state": "ok"}]},
 {"id": "labs", "state": "ok"}]},
 "engines": [{"kind": "opencode", "available": true}, {"kind": "codex", "available": true},
  {"kind": "acp-opencode", "available": false, "reason": {"code": "ENGINE_UNAVAILABLE", "reasonCode": "engine_profile_untrusted"}},
  {"kind": "acp-gemini", "available": false, "reason": {"code": "ENGINE_UNAVAILABLE", "reasonCode": "engine_profile_untrusted"}}]}
EOF
}
readiness_unknown() {
  cat <<'EOF'
{"orgId": "o1", "setup": {"ready": false, "readyEngines": [], "checks": [
 {"id": "engine_sandbox", "state": "unknown"}, {"id": "engine_runs", "state": "unknown"},
 {"id": "isolation", "state": "unknown", "engines": [{"kind": "opencode", "state": "unknown"}]},
 {"id": "images", "state": "ok", "engines": [{"kind": "opencode", "state": "ok"}]},
 {"id": "models", "state": "unknown", "engines": [{"kind": "opencode", "state": "unknown"}]},
 {"id": "labs", "state": "unknown"}]}}
EOF
}

# The recording docker. State: images (one per line), pullable (images a registry serves), running ("service cid"),
# cimage.<cid>, cenv.<cid>, config_images ("service image": what the compose files this run reads would give each
# service) and config_images.site (what docker-compose.site.yml pins, when a call reads it).
make_stubs() { # args: bindir
  local bin="$1"
  mkdir -p "$bin"
  cat >"$bin/docker" <<'EOF'
#!/usr/bin/env bash
echo "docker $*" >>"$DOCKER_LOG"
is_app_image() { [[ "$1" == pipeshubai/pipeshub-ai:* ]]; }
# What Compose interpolates: the environment's value first, then the env file's (unquoted).
envval() { # args: key envfile default
  if [[ -n "${!1+x}" ]]; then printf '%s' "${!1}"; return; fi
  local v
  v="$(grep -E "^$1=" "$2" | tail -1 | cut -d= -f2- | sed -E 's/^"(.*)"$/\1/')"
  printf '%s' "${v:-$3}"
}
# The image the compose files this call reads give a service: docker-compose.site.yml's pin when it is read.
config_image() { # args: service
  if $site && [[ -n "$(awk -v s="$1" '$1 == s {print $2}' "$STATE/config_images.site" 2>/dev/null)" ]]; then
    awk -v s="$1" '$1 == s {print $2}' "$STATE/config_images.site"; return
  fi
  awk -v s="$1" '$1 == s {print $2}' "$STATE/config_images"
}
envfile=""; site=false
if [[ "$1" == compose ]]; then
  shift
  args=()
  while [[ $# -gt 0 ]]; do
    # After the subcommand every word is its own (`exec … test -f PATH`), not a compose option.
    if (( ${#args[@]} > 0 )); then args+=("$1"); shift; continue; fi
    case "$1" in
      -f) [[ "$2" == docker-compose.site.yml ]] && site=true; shift 2 ;;
      -p|--progress) shift 2 ;;
      --env-file) envfile="$2"; shift 2 ;;
      *) args+=("$1"); shift ;;
    esac
  done
  set -- "${args[@]}"
  case "$1" in
    version) [[ "${2:-}" == --short ]] && echo "2.29.1" || echo "Docker Compose version v2.29.1"; exit 0 ;;
    ps)
      svc="${*: -1}"
      [[ ",${FAIL_PS:-}," != *",$svc,"* ]] || { echo "ps $svc failed" >&2; exit 1; }
      # FAIL_PS_FROM=<service>@<n>: that service's lookups fail from its n-th on.
      if [[ "${FAIL_PS_FROM:-}" == "$svc@"* ]]; then
        echo x >>"$STATE/ps-count.$svc"
        (( $(wc -l <"$STATE/ps-count.$svc") < ${FAIL_PS_FROM#*@} )) || { echo "ps $svc failed" >&2; exit 1; }
      fi
      # -a: stopped containers (STATE/stopped) too.
      [[ " $* " == *" -a"* ]] && awk -v s="$svc" '$1 == s {print $2}' "$STATE/stopped" 2>/dev/null
      awk -v s="$svc" '$1 == s {print $2}' "$STATE/running"; exit 0 ;;
    config)
      config_image "${*: -1}"; exit 0 ;;
    exec)
      shift; wd=""
      while [[ "$1" == -* ]]; do
        case "$1" in -w|--workdir) wd="$2"; shift 2 ;; *) shift ;; esac
      done
      svc="$1"; shift
      # Qdrant has opened its volume. Without an answer the installer asks again for two minutes, at every start.
      if [[ "$svc $*" == "qdrant cat "*/.pipeshub-qdrant-opened ]]; then
        config_image qdrant | sed 's/.*:v//'; exit 0
      fi
      # The readiness check: the app image's python (this host's) in the fake image tree, its CLI played by STATE's node.
      if [[ "${1:-}" == python3 && "$*" == *pxh-doctor* ]]; then
        awk -v s="$svc" '$1 == s' "$STATE/running" | grep . >/dev/null || { echo "service \"$svc\" is not running" >&2; exit 1; }
        [[ -z "${DOCTOR_EXEC_FAILS:-}" ]] || { echo "exec failed" >&2; exit "$DOCTOR_EXEC_FAILS"; }
        shift; pargs=()
        for a in "$@"; do if [[ "$a" == /app/* ]]; then pargs+=("${APP_IMAGE_FS}${a}"); else pargs+=("$a"); fi; done
        cd "${APP_IMAGE_FS}${wd}" || exit 126
        # The container's environment is the one it was started with, not the caller's.
        cid="$(awk -v s="$svc" '$1 == s {print $2}' "$STATE/running" | tail -1)"
        creg="$(sed -n 's/^HARNESS_ENGINE_IMAGE_REGISTRY=//p' "$STATE/cenv.$cid" 2>/dev/null)"
        PATH="$STATE/node-bin:$PATH" HARNESS_ENGINE_IMAGE_REGISTRY="$creg" exec "$HOST_PYTHON" "${pargs[@]}"
      fi
      exit 0 ;;
    up)
      svcs=()
      for a in "${@:2}"; do [[ "$a" == -* ]] || svcs+=("$a"); done
      # A bare `up` starts every service the files define.
      (( ${#svcs[@]} > 0 )) || while read -r a _; do svcs+=("$a"); done <"$STATE/config_images"
      for a in "${svcs[@]}"; do
        [[ ",${FAIL_UP:-}," != *",$a,"* ]] || { echo "up $a failed" >&2; exit 1; }
        # FAIL_UP_FROM=<service>@<n>: that service's starts fail from its n-th on.
        if [[ "${FAIL_UP_FROM:-}" == "$a@"* ]]; then
          echo x >>"$STATE/up-count.$a"
          (( $(wc -l <"$STATE/up-count.$a") < ${FAIL_UP_FROM#*@} )) || { echo "up $a failed" >&2; exit 1; }
        fi
        cid="c-$a"
        awk -v s="$a" '$1 != s' "$STATE/running" >"$STATE/running.tmp"; mv "$STATE/running.tmp" "$STATE/running"
        echo "$a $cid" >>"$STATE/running"
        config_image "$a" >"$STATE/cimage.$cid"
        case "$a" in
          pipeshub-ai)
            printf 'HARNESS_ENGINE_RUNS=%s\nSANDBOX_MODE=%s\nAGENT_HARNESS_WORKER_ENABLED=%s\nHARNESS_ENGINE_IMAGE_REGISTRY=%s\n' \
              "$(envval HARNESS_ENGINE_RUNS "$envfile" false)" "$(envval SANDBOX_MODE "$envfile" docker)" \
              "$(envval AGENT_HARNESS_WORKER_ENABLED "$envfile" true)" \
              "$(envval HARNESS_ENGINE_IMAGE_REGISTRY "$envfile" "")" >"$STATE/cenv.$cid"
            # Every start of the app, in order, with what it ran with.
            grep '^HARNESS_ENGINE_RUNS=' "$STATE/cenv.$cid" >>"$STATE/app-starts" ;;
          sandbox-broker)
            echo "${PIPESHUB_APP_PINNED:-}" >"$STATE/broker-image"
            printf 'HARNESS_ENGINE_IMAGE_REGISTRY=%s\nSANDBOX_RUNSC_RELEASE=%s\n' \
              "$(envval HARNESS_ENGINE_IMAGE_REGISTRY "$envfile" "")" "${SANDBOX_RUNSC_RELEASE-$(envval SANDBOX_RUNSC_RELEASE "$envfile" "")}" \
              >"$STATE/cenv.$cid" ;;
          docker-socket-proxy)
            printf 'DOCKER_PROXY_TOKEN=%s\n' "$(envval DOCKER_PROXY_TOKEN "$envfile" "")" >"$STATE/cenv.$cid" ;;
        esac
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
      *Architecture*) printf '%s' "${DOCKER_ARCH:-x86_64}" ;;
      *DockerRootDir*) printf '%s' "${DOCKER_ROOT:-}" ;;
      *OperatingSystem*) printf '%s' "${DOCKER_OS:-Ubuntu 24.04}" ;;
      *SecurityOptions*) printf '[]' ;;
      *MemTotal*) printf '0' ;;
    esac
    exit 0 ;;
  inspect)
    cid="${*: -1}"
    # FAIL_INSPECT=<service>: inspecting that service's container fails.
    [[ -z "${FAIL_INSPECT:-}" || "$cid" != "c-${FAIL_INSPECT}" ]] || { echo "inspect $cid failed" >&2; exit 1; }
    case "$*" in
      *Health*)
        if [[ "$cid" == c-sandbox-broker && -n "${BROKER_HEALTH:-}" ]]; then echo "$BROKER_HEALTH"; else echo healthy; fi ;;
      *Config.Image*) cat "$STATE/cimage.$cid" 2>/dev/null ;;
      *'{{.Image}}'*) echo "sha256:$cid" ;;
      # BROKER_CAPS: the capabilities label of the running broker's image (default: one that checks the gVisor release).
      *ai.pipeshub.capabilities*) [[ "$cid" != c-sandbox-broker ]] || echo "${BROKER_CAPS-sandbox-broker,gvisor-release-floor}" ;;
      *Config.Env*)
        # FAIL_INSPECT_FROM=<service>@<n>: reading that service's environment fails from the n-th time on.
        if [[ "${FAIL_INSPECT_FROM:-}" == "${cid#c-}@"* ]]; then
          echo x >>"$STATE/inspect-count.$cid"
          (( $(wc -l <"$STATE/inspect-count.$cid") < ${FAIL_INSPECT_FROM#*@} )) || { echo "inspect $cid failed" >&2; exit 1; }
        fi
        cat "$STATE/cenv.$cid" 2>/dev/null ;;
    esac
    exit 0 ;;
  image)
    # docker image inspect IMAGE [--format F]
    img="$3"
    if is_app_image "$img"; then
      [[ -z "${APP_IMAGE_ABSENT:-}" ]] || exit 1
      case "$*" in
        *'{{.Id}}'*) printf '%s' "${APP_IMAGE_ID:-sha256:app}" ;;
        *capabilities*) cat "$STATE/caps.${img##*:}" 2>/dev/null || printf '%s' "sandbox-broker,secret-key-file,agent-harness,engine-build-files" ;;
      esac
      exit 0
    fi
    grep -qxF "$img" "$STATE/images" ;;
  pull)
    if grep -qxF "$2" "$STATE/pullable" 2>/dev/null; then echo "$2" >>"$STATE/images"; exit 0; fi
    exit 1 ;;
  create)
    [[ -z "${APP_IMAGE_ABSENT:-}" ]] || exit 1
    echo "ctr-app" ;;
  cp)
    # docker cp CONTAINER:PATH DEST, out of the fake app image's filesystem.
    [[ -n "${APP_IMAGE_FS:-}" ]] || exit 1
    src="${2#*:}"
    [[ -e "${APP_IMAGE_FS}${src}" ]] || exit 1
    cp -a "${APP_IMAGE_FS}${src}" "$3" ;;
  run)
    # A run that may pull would fetch an image this host does not hold: record it so a test can refuse it.
    [[ " $* " == *" --pull=never "* ]] || echo "IMPLICIT-PULL docker $*" >>"$DOCKER_LOG"
    shift; ep=""; img=""
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --entrypoint) ep="$2"; shift 2 ;;
        --network|-v|-e|--user|-w) shift 2 ;;
        -*) shift ;;
        *) img="$1"; shift; break ;;
      esac
    done
    if is_app_image "$img" && [[ -n "${APP_IMAGE_ABSENT:-}" ]]; then
      echo "docker: Error response from daemon: No such image: $img" >&2; exit 125
    fi
    is_app_image "$img" || { echo "docker: no such image: $img" >&2; exit 125; }
    case "$ep" in
      python)
        pargs=()
        for a in "$@"; do
          if [[ "$a" == /app/* ]]; then pargs+=("${APP_IMAGE_FS}${a}"); else pargs+=("$a"); fi
        done
        exec "$HOST_PYTHON" "${pargs[@]}" ;;
      cat) cat "${APP_IMAGE_FS}$1" ;;
      *) exit 127 ;;
    esac ;;
  build) [[ -z "${NO_DOCKER_BUILD:-}" ]] ;;
  tag) echo "$3" >>"$STATE/images" ;;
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
  # The host's python3: recorded, and refused unless the test allows it (only building the images needs it).
  cat >"$bin/python3" <<'EOF'
#!/bin/sh
echo "host-python3 $*" >>"$DOCKER_LOG"
[ -n "${ALLOW_HOST_PYTHON:-}" ] || exit 1
exec "$HOST_PYTHON" "$@"
EOF
  # The readiness CLI in the app container (never on the host: it is on PATH only inside the exec above). It prints
  # STATE/doctor.json (DOCTOR_JSON names another), DOCTOR_ERR on stderr, and exits DOCTOR_RC.
  mkdir -p "$STATE/node-bin"
  cat >"$STATE/node-bin/node" <<'EOF'
#!/bin/sh
echo "container-node $* (in $(pwd))" >>"$DOCKER_LOG"
[ -z "${DOCTOR_ERR:-}" ] || printf '%s\n' "$DOCTOR_ERR" >&2
cat "${DOCTOR_JSON:-$STATE/doctor.json}" 2>/dev/null
exit "${DOCTOR_RC:-0}"
EOF
  chmod +x "$STATE/node-bin/node"
  # Nothing in these tests may need root: a sudo that is called fails loudly.
  printf '#!/bin/sh\necho "sudo $*" >>"$DOCKER_LOG"\nexit 1\n' >"$bin/sudo"
  # RUNSC_RELEASE: the gVisor release this runsc reports (the release floor's minimum unless a case says otherwise).
  printf '#!/bin/sh\necho "runsc version release-${RUNSC_RELEASE:-20261130.0}"\n' >"$bin/runsc"
  chmod +x "$bin/docker" "$bin/curl" "$bin/python3" "$bin/sudo" "$bin/runsc"
}

# One fake install. layout: repo (the installer in a checkout, engine build files beside it) or curl (the installer
# and docker-compose.yml alone). Sets ROOT, WORK (the installer's directory), STATE, APP_IMAGE_FS and the logs.
new_install() { # args: name layout
  local root="$TMP_ROOT/$1"
  ROOT="$root"
  mkdir -p "$root"
  if [[ "$2" == repo ]]; then
    WORK="$root/deployment/docker-compose"
    write_engine_build "$root/deployment/sandbox-images/engine-build.sh"
    write_claude_code_files "$root/deployment/sandbox-images"
    mkdir -p "$root/backend/python/harness_engines/pipeshub"
    for f in ph.py AGENTS.md VERSION install.sh; do echo "$f" >"$root/backend/python/harness_engines/pipeshub/$f"; done
    allowlist_json >"$root/backend/python/harness_engines/allowlist.json"
  else
    WORK="$root/pipeshub"
  fi
  mkdir -p "$WORK"
  cp "$INSTALLER" "$WORK/install.sh"
  echo "services: {}" >"$WORK/docker-compose.yml"
  echo "services: {}" >"$WORK/docker-compose.custom.yml"
  echo "services: {}" >"$WORK/docker-compose.site.yml"
  BIN="$root/bin"; STATE="$root/state"
  DOCKER_LOG="$root/docker.log"; CURL_LOG="$root/curl.log"; BUILD_LOG="$root/build.log"
  APP_IMAGE_FS="$root/appfs"
  make_app_fs "$APP_IMAGE_FS"
  mkdir -p "$STATE"
  : >"$DOCKER_LOG"; : >"$CURL_LOG"; : >"$BUILD_LOG"; : >"$STATE/images"
  make_stubs "$BIN"
  readiness_ready >"$STATE/doctor.json"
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
  printf 'HARNESS_ENGINE_RUNS=false\nSANDBOX_MODE=broker\nAGENT_HARNESS_WORKER_ENABLED=true\n' >"$STATE/cenv.c-pipeshub-ai"
  printf 'SANDBOX_RUNSC_RELEASE=20261130.0\n' >"$STATE/cenv.c-sandbox-broker"
}

# What a full --upgrade run needs beyond the engine steps: a strong SECRET_KEY, a bind address, a free port.
upgrade_ready() {
  printf 'SECRET_KEY=%s\nAPP_BIND_ADDRESS=127.0.0.1\nMONGO_USERNAME=admin\nMONGO_PASSWORD=m\n' \
    "kD8pQ2vX9mZr4tY7wB1nC6hJ3sL0aF5e" >>"$WORK/.env"
  sed -i.bak 's/^APP_PORT=3000$/APP_PORT=39117/' "$WORK/.env" && rm -f "$WORK/.env.bak"
}

run_install() { # args: installer args... ; extra environment in RUN_ENV (array), answers in RUN_STDIN. Sets OUT and RC.
  local caps=()
  # CAPS=__label__ reads the capabilities from the image's label, as an install without the override does.
  [[ "${CAPS-}" == __label__ ]] || caps=(PIPESHUB_IMAGE_CAPABILITIES="${CAPS-sandbox-broker,secret-key-file,agent-harness,engine-build-files}")
  RC=0
  OUT="$(cd "$WORK" && env PATH="$BIN:$PATH" HOME="$TMP_ROOT" STATE="$STATE" DOCKER_LOG="$DOCKER_LOG" \
    CURL_LOG="$CURL_LOG" BUILD_LOG="$BUILD_LOG" APP_IMAGE_FS="${APP_IMAGE_FS:-}" HOST_PYTHON="$HOST_PYTHON" \
    ALLOW_HOST_PYTHON=1 DOCKER_DEFAULT_PLATFORM= DOCKER_HOST= ${caps[@]+"${caps[@]}"} \
    RUNTIMES_JSON="{\"runc\":{\"path\":\"runc\"},\"runsc\":{\"path\":\"$BIN/runsc\",\"runtimeArgs\":[\"--oci-seccomp\"]}}" \
    PIPESHUB_GVISOR_BIN_DIR="$BIN" HEALTH_WAIT_SECS=6 SANDBOX_BROKER_WAIT_SECS=6 ENGINES_DOCTOR_WAIT_SECS=0 \
    ${RUN_ENV[@]+"${RUN_ENV[@]}"} bash ./install.sh "$@" <"${RUN_STDIN:-/dev/null}" 2>&1)" || RC=$?
}
RUN_ENV=()
RUN_STDIN=""

compose_calls() { grep '^docker compose' "$DOCKER_LOG" | grep -v ' version' || true; }
ups() { grep '^docker compose' "$DOCKER_LOG" | grep ' up ' | sed -E 's/.* up //' || true; }
same_env() { cmp -s "$WORK/.env" "$TMP_ROOT/env.before" && echo same; }
app_env() { cat "$STATE/cenv.c-pipeshub-ai"; }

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
lacks "and warns of no missing gVisor" "$OUT" "but gVisor is"
contains "the allowlist is read with the app image's own python, no pull, no network" "$(cat "$DOCKER_LOG")" \
  "docker run --rm -i --pull=never --network none --entrypoint python $APP_IMAGE"
eq "no docker run may pull" "$(grep -c '^IMPLICIT-PULL' "$DOCKER_LOG")" "0"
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
new_install curl-install curl
run_install --enable-engines
eq "a curl install enables engines" "$RC" "0"
eq "and downloads nothing from GitHub" "$(grep -cE 'codeload|api.github.com' "$CURL_LOG")" "0"
contains "the files come out of a container of the app image, never pulled" "$(cat "$DOCKER_LOG")" "docker create --pull=never --network none"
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
# Air-gapped: the images are loaded and the app image lists them; nothing is fetched, nothing needs a network.
new_install airgap curl
printf '%s\n' "$OPENCODE_IMAGE" "$CODEX_IMAGE" >"$STATE/images"
RUN_ENV=("UNREACHABLE=github.com,pypi.org,registry.npmjs.org" ALLOW_HOST_PYTHON=)
run_install --enable-engines
RUN_ENV=()
eq "air-gapped with the images loaded: exits 0" "$RC" "0"
eq "and makes no network call" "$(wc -l <"$CURL_LOG" | tr -d ' ')" "0"
eq "and builds nothing" "$(cat "$BUILD_LOG")" ""
eq "and fetches no build files" "$( [[ ! -e "$WORK/.engines-src" ]] && echo none)" "none"
contains "and turns engines on" "$(cat "$WORK/.env")" $'\nHARNESS_ENGINE_RUNS=true'
eq "and never runs the host's python3" "$(grep -c '^host-python3' "$DOCKER_LOG")" "0"
eq "and never lets docker pull the app image" "$(grep -c '^IMPLICIT-PULL' "$DOCKER_LOG")" "0"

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
contains "the app runs on the broker" "$(app_env)" $'\nSANDBOX_MODE=broker\n'
contains "with engines on" "$(app_env)" "HARNESS_ENGINE_RUNS=true"$'\n'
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
RUN_ENV=(ALLOW_HOST_PYTHON=)
run_install --enable-engines
RUN_ENV=()
contains "no python3 for engine-build.sh: refused naming it" "$OUT" "building the engine images needs python3"
eq "and nothing is changed" "$(cmp -s "$WORK/.env" "$TMP_ROOT/env.before" && echo same)" "same"
new_install stopped repo
: >"$STATE/running"
run_install --enable-engines
lacks "a stack that is not running is refused" "$RC" "0"
contains "with how to start it" "$OUT" "start it with ./install.sh, then re-run with --enable-engines"

echo "== EN-12 the helpers =="
(
  for fn in image_can pg_only_override no_broker_override engines_unsupported_reason engines_gvisor_line ensure_gvisor_tools engines_env_block \
      _unquote get_existing_val env_unquoted env_assignments; do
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
  # .env read as Compose reads it: a key's last line, quotes and comments off.
  ENV_FILE="$TMP_ROOT/dup.env"
  printf 'K=a\nK=b\nE=x\nE=\nC="a.yml:b.yml" # site\nU=a.yml:b.yml # site\nS=\x27x y\x27 #c\nH=a#b\n' >"$ENV_FILE"
  eq "a key written twice is its last line" "$(get_existing_val K "")" "b"
  eq "a final empty assignment stays empty" "$(get_existing_val E "")$(env_unquoted E)" ""
  eq "a quoted value with a comment after it" "$(env_unquoted C)" "a.yml:b.yml"
  eq "an unquoted value with a comment after it" "$(env_unquoted U)" "a.yml:b.yml"
  eq "a single-quoted value with a comment after it" "$(env_unquoted S)" "x y"
  eq "a # inside a value is kept" "$(env_unquoted H)" "a#b"
  # An exported setting is the operator's value too, and a line inside a quoted value is not a key.
  ENV_FILE="$TMP_ROOT/export.env"
  printf 'export X=on
export	Y=tab
M="line1
Z=inside
line3"
Z=real
' >"$ENV_FILE"
  eq "an exported key is read" "$(get_existing_val X "")" "on"
  eq "export with a tab is read" "$(get_existing_val Y "")" "tab"
  eq "a line inside a quoted value is not a key" "$(get_existing_val Z "")" "real"
  eq "a missing key falls back to the default" "$(get_existing_val NOPE "dflt")" "dflt"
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
contains "PIPESHUB_ENGINES=on makes the default on" "$OUT" "requested; on once their images are ready"
eq "but nothing launches, so no engine key is written before the images are ready" "$(grep -cE '^(PIPESHUB_ENGINES|HARNESS_ENGINE_RUNS)=' "$WORK/.env")" "0"
contains "and it says how to finish" "$OUT" "start PipesHub, then run ./install.sh --enable-engines"
printf 'PIPESHUB_ENGINES=on\nHARNESS_ENGINE_RUNS=true\n' >>"$WORK/.env"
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

echo "== EN-14 the app image's allowlist decides, not the checkout's =="
# The checkout pins other engine images than the app image this install runs.
new_install drift repo
allowlist_json pxh-opencode-tools:0.9.0-ph1 pxh-codex-tools:1.9.0-ph1 >"$ROOT/backend/python/harness_engines/allowlist.json"
printf '%s\n' "$OPENCODE_IMAGE" "$CODEX_IMAGE" >"$STATE/images"
RUN_ENV=("UNREACHABLE=github.com,pypi.org,registry.npmjs.org")
run_install --enable-engines
RUN_ENV=()
eq "the image's tags loaded, no network: exits 0" "$RC" "0"
eq "nothing is built" "$(cat "$BUILD_LOG")" ""
eq "no network is probed" "$(wc -l <"$CURL_LOG" | tr -d ' ')" "0"
contains "the summary names the image's tags" "$OUT" "Engine images:   $OPENCODE_IMAGE $CODEX_IMAGE"
contains "engines are on" "$(cat "$WORK/.env")" $'\nHARNESS_ENGINE_RUNS=true'
new_install drift-old repo
allowlist_json pxh-opencode-tools:0.9.0-ph1 pxh-codex-tools:1.9.0-ph1 >"$ROOT/backend/python/harness_engines/allowlist.json"
cp "$WORK/.env" "$TMP_ROOT/env.before"
CAPS="sandbox-broker,secret-key-file,agent-harness"
run_install --enable-engines
unset CAPS
lacks "images absent, an image without build files: refused" "$RC" "0"
contains "saying the checkout pins other images" "$OUT" "pins other engine images than $APP_IMAGE"
eq "the checkout's tags are not built" "$(cat "$BUILD_LOG")" ""
lacks "nor are any images made" "$(cat "$STATE/images")" "0.9.0"
eq ".env is unchanged" "$(same_env)" "same"
eq "nothing is started" "$(ups)" ""
new_install drift-files repo
allowlist_json pxh-opencode-tools:0.9.0-ph1 pxh-codex-tools:1.9.0-ph1 >"$ROOT/backend/python/harness_engines/allowlist.json"
run_install --enable-engines
eq "an image with its own build files: exits 0" "$RC" "0"
eq "and builds from those files, not the checkout's" "$(sed -E 's/.* from //' "$BUILD_LOG" | sort -u)" "$WORK/.engines-src/deployment/sandbox-images"
eq "the image's tags, not the checkout's" "$(sort "$STATE/images" | tr '\n' ' ')" "$CODEX_IMAGE $OPENCODE_IMAGE "
# A local build whose app image is not built yet: the checkout is what it is built from.
new_install local-unbuilt repo
allowlist_json pxh-opencode-tools:0.9.0-ph1 pxh-codex-tools:1.9.0-ph1 >"$ROOT/backend/python/harness_engines/allowlist.json"
sed -i.bak 's/^IMAGE_SOURCE=prebuilt$/IMAGE_SOURCE=local/' "$WORK/.env" && rm -f "$WORK/.env.bak"
RUN_ENV=(APP_IMAGE_ABSENT=1)
run_install --enable-engines
RUN_ENV=()
eq "IMAGE_SOURCE=local with no app image yet: exits 0" "$RC" "0"
eq "and builds the checkout's tags from the checkout" "$(sed -E 's/ from .*//' "$BUILD_LOG" | tr '\n' ' ')$(sort "$STATE/images" | tr '\n' ' ')" \
  "engine-build opencode engine-build codex pxh-codex-tools:1.9.0-ph1 pxh-opencode-tools:0.9.0-ph1 "

echo "== EN-15 the app image is never pulled to read it =="
new_install absent curl
cp "$WORK/.env" "$TMP_ROOT/env.before"
RUN_ENV=(APP_IMAGE_ABSENT=1)
run_install --enable-engines
RUN_ENV=()
lacks "an app image not on this host: refused" "$RC" "0"
contains "saying it is not present locally" "$OUT" "the app image $APP_IMAGE is not present locally"
eq "no docker run may pull it" "$(grep -c '^IMPLICIT-PULL' "$DOCKER_LOG")" "0"
eq ".env is unchanged" "$(same_env)" "same"
new_install no-allowlist curl
rm -f "$APP_IMAGE_FS/app/python/harness_engines/allowlist.json"
cp "$WORK/.env" "$TMP_ROOT/env.before"
run_install --enable-engines
lacks "an app image without an allowlist: refused" "$RC" "0"
contains "saying the allowlist is missing in the image" "$OUT" "$APP_IMAGE has no engine allowlist"
lacks "which is not the absent-image line" "$OUT" "not present locally"
eq ".env is unchanged" "$(same_env)" "same"

echo "== EN-16 HARNESS_ENGINE_IMAGE_REGISTRY =="
REG="registry.internal:5000/pxh"
new_install registry curl
echo "HARNESS_ENGINE_IMAGE_REGISTRY=${REG}/" >>"$WORK/.env"
printf '%s\n' "$REG/$OPENCODE_IMAGE" "$REG/$CODEX_IMAGE" >"$STATE/images"
RUN_ENV=("UNREACHABLE=github.com,pypi.org,registry.npmjs.org")
run_install --enable-engines
RUN_ENV=()
eq "the images under the registry are present: exits 0" "$RC" "0"
eq "no network is probed" "$(wc -l <"$CURL_LOG" | tr -d ' ')" "0"
eq "nothing is built" "$(cat "$BUILD_LOG")" ""
contains "the summary names what the worker runs" "$OUT" "Engine images:   $REG/$OPENCODE_IMAGE $REG/$CODEX_IMAGE"
new_install registry-bare curl
echo "HARNESS_ENGINE_IMAGE_REGISTRY=$REG" >>"$WORK/.env"
printf '%s\n' "$OPENCODE_IMAGE" "$CODEX_IMAGE" >"$STATE/images"
cp "$WORK/.env" "$TMP_ROOT/env.before"
run_install --enable-engines
lacks "only the bare names on this host, none in the registry: refused" "$RC" "0"
contains "naming the image the worker would run" "$OUT" "$REG/$OPENCODE_IMAGE"
eq "nothing is built (a build makes the bare name)" "$(cat "$BUILD_LOG")" ""
eq ".env is unchanged" "$(same_env)" "same"
printf '%s\n' "$REG/$OPENCODE_IMAGE" "$REG/$CODEX_IMAGE" >"$STATE/pullable"
run_install --enable-engines
eq "the registry serves them: exits 0" "$RC" "0"
contains "after pulling them from it" "$(cat "$DOCKER_LOG")" "docker pull $REG/$OPENCODE_IMAGE"
eq "and builds nothing" "$(cat "$BUILD_LOG")" ""

echo "== EN-17 quoted .env values =="
new_install quoted repo
printf 'HARNESS_ENGINE_RUNS="true"\nPIPESHUB_ENGINES="on"\n' >>"$WORK/.env"
printf 'HARNESS_ENGINE_RUNS=true\nSANDBOX_MODE=broker\nAGENT_HARNESS_WORKER_ENABLED=true\n' >"$STATE/cenv.c-pipeshub-ai"
run_install --disable-engines
eq "disable with quoted keys exits 0" "$RC" "0"
contains "writes HARNESS_ENGINE_RUNS=false" "$(cat "$WORK/.env")" $'\nHARNESS_ENGINE_RUNS=false'
contains "and the app restarts with engines off" "$(app_env)" "HARNESS_ENGINE_RUNS=false"
new_install quoted-files repo
echo 'COMPOSE_FILE="docker-compose.yml:docker-compose.site.yml"' >>"$WORK/.env"
run_install --enable-engines
eq "a quoted COMPOSE_FILE exits 0" "$RC" "0"
eq "and every compose call reads the files it names" "$(compose_calls | grep -vc -- '-f docker-compose.yml -f docker-compose.site.yml -f docker-compose.custom.yml')" "0"
new_install separator repo
printf 'COMPOSE_PATH_SEPARATOR=","\nCOMPOSE_FILE=docker-compose.yml,docker-compose.site.yml\n' >>"$WORK/.env"
run_install --enable-engines
eq "COMPOSE_PATH_SEPARATOR splits COMPOSE_FILE: exits 0" "$RC" "0"
eq "and every compose call reads both files" "$(compose_calls | grep -vc -- '-f docker-compose.yml -f docker-compose.site.yml -f docker-compose.custom.yml')" "0"

echo "== EN-18 a launch whose engine images fail leaves engines off =="
new_install launch-fail repo
upgrade_ready
RUN_ENV=(BUILD_FAILS=1)
run_install --upgrade --enable-engines --no-pull
RUN_ENV=()
eq "the upgrade goes on without the images" "$RC" "0"
env_now="$(cat "$WORK/.env")"
contains ".env keeps HARNESS_ENGINE_RUNS=false" "$env_now" $'\nHARNESS_ENGINE_RUNS=false'
contains "and PIPESHUB_ENGINES=off" "$env_now" $'\nPIPESHUB_ENGINES=off'
contains "the app starts with engines off" "$(app_env)" "HARNESS_ENGINE_RUNS=false"
contains "the summary says they are off" "$OUT" "Coding engines: off"
lacks "and never that they are on" "$OUT" "on (HARNESS_ENGINE_RUNS=true)"
new_install launch-ok repo
upgrade_ready
run_install --upgrade --enable-engines --no-pull
eq "with the images built the upgrade exits 0" "$RC" "0"
contains "the app starts with engines on" "$(app_env)" "HARNESS_ENGINE_RUNS=true"
contains "and the summary says so" "$OUT" "Coding engines: on (HARNESS_ENGINE_RUNS=true)"

echo "== EN-19 --upgrade --version: engine support is checked before the tag is saved =="
new_install upgrade-tag repo
upgrade_ready
echo "sandbox-broker,secret-key-file" >"$STATE/caps.1.2.0"
cp "$WORK/.env" "$TMP_ROOT/env.before"
CAPS=__label__
run_install --upgrade --version 1.2.0 --enable-engines --no-pull
unset CAPS
lacks "a tag without engines is refused" "$RC" "0"
contains "saying so" "$OUT" "this app version has no coding engines"
eq "IMAGE_TAG is not moved" "$(grep '^IMAGE_TAG=' "$WORK/.env")" "IMAGE_TAG=1.4.0"
eq ".env is unchanged" "$(same_env)" "same"
eq "nothing is started" "$(ups)" ""

echo "== EN-20 --upgrade --enable-engines reads the saved compose files and guards the stores =="
# docker-compose.yml alone would give qdrant another image; the site file pins the one it runs.
new_install upgrade-files repo
upgrade_ready
sed -i.bak 's|^qdrant qdrant/qdrant:v1.20.2$|qdrant qdrant/qdrant:v1.17.0|' "$STATE/config_images" && rm -f "$STATE/config_images.bak"
echo "qdrant qdrant/qdrant:v1.20.2" >"$STATE/config_images.site"
cp "$WORK/.env" "$TMP_ROOT/env.before"
run_install --upgrade --enable-engines --no-pull
lacks "without the site file named: refused" "$RC" "0"
contains "naming the store" "$OUT" "qdrant runs qdrant/qdrant:v1.20.2"
eq "before any up" "$(ups)" ""
eq "or any write to .env" "$(same_env)" "same"
lacks "or any MongoDB step" "$(cat "$DOCKER_LOG")" "exec -T mongodb"
echo "COMPOSE_FILE=docker-compose.yml:docker-compose.site.yml" >>"$WORK/.env"
: >"$DOCKER_LOG"
run_install --upgrade --enable-engines --no-pull
eq "with COMPOSE_FILE naming it: exits 0" "$RC" "0"
eq "every compose call reads the saved files and the overrides" "$(compose_calls | grep -vc -- '-f docker-compose.yml -f docker-compose.site.yml -f docker-compose.custom.yml')" "0"
eq "and the store keeps the image the site file pins" "$(cat "$STATE/cimage.c-qdrant")" "qdrant/qdrant:v1.20.2"
# The CA override is this run's to rewrite or remove, by whatever name COMPOSE_FILE gives it, and only once the run goes on.
printf 'services: {}\n' >"$WORK/docker-compose.ca.yml"
sed -i.bak 's|^COMPOSE_FILE=.*|&:./docker-compose.ca.yml|' "$WORK/.env" && rm -f "$WORK/.env.bak"
RUN_ENV=(PIPESHUB_STORES=postgres)
run_install --upgrade --enable-engines --no-pull
RUN_ENV=()
lacks "a refused PIPESHUB_STORES stops it" "$RC" "0"
contains "naming the request" "$OUT" "PIPESHUB_STORES=postgres cannot be applied"
eq "and leaves the CA override as it was" "$(cat "$WORK/docker-compose.ca.yml")" "services: {}"
: >"$DOCKER_LOG"
# Removing it while COMPOSE_FILE still names it would leave .env naming a missing file (the next engine step, and every bare
# `docker compose` here, would stop on it): refused, changing nothing, until COMPOSE_FILE no longer names it.
run_install --upgrade --enable-engines --remove-ca-certs --no-pull
lacks "--remove-ca-certs with COMPOSE_FILE naming the CA override: refused" "$RC" "0"
contains "saying what to change" "$OUT" "names ./docker-compose.ca.yml, the file --remove-ca-certs deletes. Nothing was changed."
eq "and keeps it" "$(cat "$WORK/docker-compose.ca.yml")" "services: {}"
sed -i.bak 's|:./docker-compose.ca.yml$||' "$WORK/.env" && rm -f "$WORK/.env.bak"
: >"$DOCKER_LOG"
run_install --upgrade --enable-engines --remove-ca-certs --no-pull
eq "once COMPOSE_FILE no longer names it: exits 0" "$RC" "0"
eq "and removes it" "$(ls "$WORK/docker-compose.ca.yml" 2>/dev/null)" ""
eq "and no compose call names it" "$(compose_calls | grep -c -- 'docker-compose.ca.yml')" "0"
# The stores a request is judged by are the ones those saved files set, for the upgrade and for the engine steps alone.
new_install upgrade-stores repo
upgrade_ready
printf 'services: {}\n' | tee "$WORK/docker-compose.postgres-docstore.yml" >"$WORK/docker-compose.postgres-graph.yml"
echo "COMPOSE_FILE=docker-compose.yml:docker-compose.postgres-docstore.yml:docker-compose.postgres-graph.yml" >>"$WORK/.env"
for up in "" --upgrade; do
  RUN_ENV=(PIPESHUB_STORES=classic)
  run_install $up --enable-engines --no-pull
  lacks "PIPESHUB_STORES=classic with COMPOSE_FILE naming the PostgreSQL stores: refused ${up}" "$RC" "0"
  contains "naming the stores there are ${up}" "$OUT" "and they are postgres"
  RUN_ENV=(PIPESHUB_STORES=postgres)
  run_install $up --enable-engines --no-pull
  eq "and PIPESHUB_STORES=postgres goes on ${up}" "$RC" "0"
done
RUN_ENV=()
new_install upgrade-plain repo
upgrade_ready
sed -i.bak 's|^qdrant qdrant/qdrant:v1.20.2$|qdrant qdrant/qdrant:v1.17.0|' "$STATE/config_images" && rm -f "$STATE/config_images.bak"
run_install --upgrade --no-pull
eq "a plain --upgrade is unchanged (no guard)" "$RC" "0"
eq "and reads the installer's own files" "$(compose_calls | grep -c -- 'docker-compose.site.yml')" "0"

echo "== EN-21 the harness the restart would run must be on =="
new_install harness-env-off repo
sed -i.bak 's/^AGENT_HARNESS_WORKER_ENABLED=true$/AGENT_HARNESS_WORKER_ENABLED=false/' "$WORK/.env" && rm -f "$WORK/.env.bak"
cp "$WORK/.env" "$TMP_ROOT/env.before"
RUN_ENV=(PIPESHUB_AGENT_HARNESS=on)
run_install --enable-engines
RUN_ENV=()
lacks "PIPESHUB_AGENT_HARNESS=on with .env off: refused" "$RC" "0"
contains "naming the command that turns it on" "$OUT" "PIPESHUB_AGENT_HARNESS=on ./install.sh --upgrade"
eq ".env is unchanged" "$(same_env)" "same"
eq "nothing is restarted" "$(ups)" ""
new_install harness-exported repo
sed -i.bak '/^AGENT_HARNESS_WORKER_ENABLED=/d' "$WORK/.env" && rm -f "$WORK/.env.bak"
cp "$WORK/.env" "$TMP_ROOT/env.before"
RUN_ENV=(AGENT_HARNESS_WORKER_ENABLED=false)
run_install --enable-engines
RUN_ENV=()
lacks "an exported AGENT_HARNESS_WORKER_ENABLED=false Compose would use: refused" "$RC" "0"
eq "and nothing changes" "$(same_env)" "same"
new_install harness-quoted repo
sed -i.bak 's/^AGENT_HARNESS_WORKER_ENABLED=true$/AGENT_HARNESS_WORKER_ENABLED="true"/' "$WORK/.env" && rm -f "$WORK/.env.bak"
run_install --enable-engines
eq "a quoted AGENT_HARNESS_WORKER_ENABLED=\"true\" is on" "$RC" "0"
contains "and the app runs the harness" "$(app_env)" "AGENT_HARNESS_WORKER_ENABLED=true"

echo "== EN-22 an unhealthy sandbox broker stops the run =="
new_install broker-sick repo
cp "$WORK/.env" "$TMP_ROOT/env.before"
RUN_ENV=(BROKER_HEALTH=unhealthy)
run_install --enable-engines
RUN_ENV=()
lacks "refused (non-zero exit)" "$RC" "0"
contains "with the unhealthy-broker line" "$OUT" "The sandbox broker did not become healthy within 6s"
eq "engines stay off in .env" "$(same_env)" "same"
eq "the app is not restarted" "$(ups)" ""

echo "== EN-23 an exported HARNESS_ENGINE_RUNS does not override the installer =="
new_install exported-false repo
RUN_ENV=(HARNESS_ENGINE_RUNS=false)
run_install --enable-engines
RUN_ENV=()
eq "enable with HARNESS_ENGINE_RUNS=false exported exits 0" "$RC" "0"
contains "the app starts with engines on" "$(app_env)" "HARNESS_ENGINE_RUNS=true"
new_install exported-true repo
printf 'HARNESS_ENGINE_RUNS=true\nSANDBOX_MODE=broker\nAGENT_HARNESS_WORKER_ENABLED=true\n' >"$STATE/cenv.c-pipeshub-ai"
RUN_ENV=(HARNESS_ENGINE_RUNS=true)
run_install --disable-engines
RUN_ENV=()
eq "disable with HARNESS_ENGINE_RUNS=true exported exits 0" "$RC" "0"
contains "the app restarts with engines off" "$(app_env)" "HARNESS_ENGINE_RUNS=false"
contains "and .env says so" "$(cat "$WORK/.env")" $'\nHARNESS_ENGINE_RUNS=false'

echo "== EN-24 an app image that lacks some engine build files =="
new_install partial-files curl
rm -f "$APP_IMAGE_FS/app/engine-src/deployment/sandbox-images/codex/Dockerfile" \
  "$APP_IMAGE_FS/app/python/harness_engines/pipeshub/AGENTS.md"
cp "$WORK/.env" "$TMP_ROOT/env.before"
run_install --enable-engines
lacks "refused (non-zero exit)" "$RC" "0"
contains "naming the missing Dockerfile" "$OUT" "codex/Dockerfile"
contains "and pipeshub/AGENTS.md" "$OUT" "pipeshub/AGENTS.md"
contains "saying the image cannot build them" "$OUT" "lacks some of the engine build files"
eq "nothing is built" "$(cat "$BUILD_LOG")" ""
eq ".env is unchanged" "$(same_env)" "same"
eq "the incomplete copy is not kept" "$( [[ ! -e "$WORK/.engines-src" ]] && echo none)" "none"
REPO_ROOT="$(cd "$COMPOSE_DIR/../.." && pwd)"
if sh "$REPO_ROOT/deployment/sandbox-images/check-build-files.sh" "$REPO_ROOT/backend/python/harness_engines" >/dev/null 2>&1; then
  pass "the checkout holds every build file of every engine with an image directory"
else
  fail "the checkout holds every build file of every engine with an image directory"
fi
# Docker applies the last matching .dockerignore line: each exception must follow the patterns that drop its files.
_drop="$(grep -nxE '\*\*/(\*\.md|Dockerfile\*|LICENSE\*|README\*)' "$REPO_ROOT/.dockerignore" | tail -n 1 | cut -d: -f1)"
for _pat in '!deployment/sandbox-images/*/Dockerfile' '!deployment/sandbox-images/*/licenses/**' \
    '!deployment/sandbox-images/opencode/tools/licenses/**' '!backend/python/harness_engines/pipeshub/AGENTS.md'; do
  _n="$(grep -nxF -- "$_pat" "$REPO_ROOT/.dockerignore" | tail -n 1 | cut -d: -f1)"
  if [[ -n "$_n" && -n "$_drop" ]] && (( _n > _drop )); then pass ".dockerignore keeps $_pat"; else fail ".dockerignore keeps $_pat"; fi
done
contains "the app image build runs the check" "$(cat "$REPO_ROOT/Dockerfile")" \
  "RUN sh /app/engine-src/deployment/sandbox-images/check-build-files.sh /app/python/harness_engines"

echo "== EN-25 a launch whose move to the broker falls back to docker leaves engines off =="
new_install migrate-fails repo
upgrade_ready
sed -i.bak -e 's/^SANDBOX_MODE=broker$/SANDBOX_MODE=docker/' -e 's/^COMPOSE_PROFILES=.*/COMPOSE_PROFILES=graph-neo4j,sandbox/' \
  -e 's/^DOCKER_PROXY_TOKEN=$/DOCKER_PROXY_TOKEN=apptoken/' "$WORK/.env" && rm -f "$WORK/.env.bak"
awk '$1 != "sandbox-broker" && $1 != "egress-proxy"' "$STATE/running" >"$STATE/r" && mv "$STATE/r" "$STATE/running"
printf 'HARNESS_ENGINE_RUNS=false\nSANDBOX_MODE=docker\n' >"$STATE/cenv.c-pipeshub-ai"
RUN_ENV=(BROKER_HEALTH=unhealthy)
run_install --upgrade --enable-engines --no-pull
RUN_ENV=()
eq "the upgrade goes on" "$RC" "0"
contains "code execution stays on docker" "$(cat "$WORK/.env")" $'\nSANDBOX_MODE=docker'
contains "engines stay off in .env" "$(cat "$WORK/.env")" $'\nHARNESS_ENGINE_RUNS=false'
contains "the app starts with engines off" "$(app_env)" "HARNESS_ENGINE_RUNS=false"
contains "naming the broker as the reason" "$OUT" "the sandbox broker is not running code on this install"
eq "and builds nothing" "$(cat "$BUILD_LOG")" ""
lacks "and never says they are on" "$OUT" "on (HARNESS_ENGINE_RUNS=true)"

echo "== EN-26 a proxy left with the app's credential by an earlier run is recreated first =="
new_install proxy-retry repo
# An earlier run wrote SANDBOX_MODE=broker and cleared DOCKER_PROXY_TOKEN, then could not recreate the proxy.
printf 'DOCKER_PROXY_TOKEN=apptoken\n' >"$STATE/cenv.c-docker-socket-proxy"
cp "$WORK/.env" "$TMP_ROOT/env.before"
RUN_ENV=(FAIL_UP=docker-socket-proxy)
run_install --enable-engines
RUN_ENV=()
lacks "the proxy cannot be recreated: refused" "$RC" "0"
contains "saying it may still admit the old credential" "$OUT" "may still admit the app's old Docker API credential"
eq "engines stay off in .env" "$(same_env)" "same"
lacks "and the app is not restarted" "$(ups)" "pipeshub-ai"
: >"$DOCKER_LOG"
run_install --enable-engines
eq "a retry exits 0" "$RC" "0"
eq "it recreates the proxy, then the app" "$(ups | tr '\n' '|')" "-d --no-deps docker-socket-proxy|-d --no-deps pipeshub-ai|"
eq "the proxy runs without the app's credential" "$(cat "$STATE/cenv.c-docker-socket-proxy")" "DOCKER_PROXY_TOKEN="
lacks "no credential is printed" "$OUT" "apptoken"

echo "== EN-27 a changed HARNESS_ENGINE_IMAGE_REGISTRY restarts the broker and the app =="
REG2="registry.new:5000/pxh"
new_install registry-change curl
printf 'PIPESHUB_ENGINES=on\nHARNESS_ENGINE_RUNS=true\nHARNESS_ENGINE_IMAGE_REGISTRY=%s\n' "$REG2" >>"$WORK/.env"
printf 'HARNESS_ENGINE_RUNS=true\nSANDBOX_MODE=broker\nAGENT_HARNESS_WORKER_ENABLED=true\nHARNESS_ENGINE_IMAGE_REGISTRY=\n' \
  >"$STATE/cenv.c-pipeshub-ai"
printf 'HARNESS_ENGINE_IMAGE_REGISTRY=\nSANDBOX_RUNSC_RELEASE=20261130.0\n' >"$STATE/cenv.c-sandbox-broker"
printf '%s\n' "$REG2/$OPENCODE_IMAGE" "$REG2/$CODEX_IMAGE" >"$STATE/images"
RUN_ENV=("UNREACHABLE=github.com,pypi.org,registry.npmjs.org")
run_install --enable-engines
eq "exits 0" "$RC" "0"
eq "the broker restarts, then the app" "$(ups | tr '\n' '|')" "-d --no-deps sandbox-broker|-d --no-deps pipeshub-ai|"
contains "the broker allows the new names" "$(cat "$STATE/cenv.c-sandbox-broker")" "HARNESS_ENGINE_IMAGE_REGISTRY=$REG2"
contains "the app asks for them" "$(app_env)" "HARNESS_ENGINE_IMAGE_REGISTRY=$REG2"
: >"$DOCKER_LOG"
run_install --enable-engines
RUN_ENV=()
eq "a second run restarts nothing" "$(ups)" ""
new_install registry-sick curl
printf 'HARNESS_ENGINE_IMAGE_REGISTRY=%s\n' "$REG2" >>"$WORK/.env"
printf '%s\n' "$REG2/$OPENCODE_IMAGE" "$REG2/$CODEX_IMAGE" >"$STATE/images"
cp "$WORK/.env" "$TMP_ROOT/env.before"
RUN_ENV=("UNREACHABLE=github.com,pypi.org,registry.npmjs.org")
run_install --enable-engines
RUN_ENV=()
eq "with a healthy broker the new registry turns engines on" "$RC" "0"
printf 'HARNESS_ENGINE_IMAGE_REGISTRY=old\nSANDBOX_RUNSC_RELEASE=20261130.0\n' >"$STATE/cenv.c-sandbox-broker"
: >"$DOCKER_LOG"
RUN_ENV=("UNREACHABLE=github.com,pypi.org,registry.npmjs.org" BROKER_HEALTH=unhealthy)
run_install --enable-engines
RUN_ENV=()
lacks "a broker that is unhealthy after its restart: refused" "$RC" "0"
lacks "and the app is not restarted" "$(ups)" "pipeshub-ai"

echo "== EN-27b the gVisor release floor: an affected runsc refuses engines; a new release restarts the broker =="
new_install runsc-affected repo
printf 'SANDBOX_RUNSC_RELEASE=20261109.0\n' >"$STATE/cenv.c-sandbox-broker"
cp "$WORK/.env" "$TMP_ROOT/env.before"
# Docker's runsc is one this installer did not put there (a package's, say): it is not replaced.
RUN_ENV=(RUNSC_RELEASE=20261109.0 PIPESHUB_GVISOR_BIN_DIR="$TMP_ROOT/installer-gvisor")
run_install --enable-engines
lacks "--enable-engines on gVisor 20261109.0: refused (non-zero exit)" "$RC" "0"
contains "naming the release and the escape range" "$OUT" \
  "Coding engines: Docker's gVisor (runsc) 20261109.0 is in 20261019.0 to 20261123.2, releases with a published sandbox escape to the host"
contains "and what to do" "$OUT" "Upgrade runsc to 20261130.0 or later"
contains "and that engines stay as they were" "$OUT" "Coding engines stay as they were."
lacks "the runsc it did not install is not replaced" "$(cat "$CURL_LOG")" "gvisor"
eq ".env is unchanged" "$(cmp -s "$WORK/.env" "$TMP_ROOT/env.before" && echo same)" "same"
eq "nothing is built" "$(cat "$BUILD_LOG")" ""
eq "nothing is started or restarted: the broker already reports that release" "$(ups)" ""
# A broker started on 20261130.0 whose runsc was then replaced by an affected one would stamp new sandboxes 20261130.0.
for args in "--enable-engines" "--upgrade --no-pull"; do
  new_install runsc-downgraded repo
  upgrade_ready
  printf 'PIPESHUB_ENGINES=on\nHARNESS_ENGINE_RUNS=true\nSANDBOX_RUNSC_RELEASE=20261130.0\n' >>"$WORK/.env"
  printf 'HARNESS_ENGINE_RUNS=true\nSANDBOX_MODE=broker\nAGENT_HARNESS_WORKER_ENABLED=true\n' >"$STATE/cenv.c-pipeshub-ai"
  # shellcheck disable=SC2086
  run_install $args
  lacks "$args, broker on 20261130.0, runsc now 20261109.0: refused" "$RC" "0"
  eq "and only the broker is recreated" "$(ups)" "-d --no-deps sandbox-broker"
  eq "on the image it runs" "$(cat "$STATE/broker-image")" "sha256:c-sandbox-broker"
  contains "reporting the refused release" "$(cat "$STATE/cenv.c-sandbox-broker")" "SANDBOX_RUNSC_RELEASE=20261109.0"
  eq "which .env records" "$(grep -c '^SANDBOX_RUNSC_RELEASE=20261109.0$' "$WORK/.env")" "1"
  contains "saying so" "$OUT" "Only the sandbox broker was restarted"
done
# A broker from before the release floor ignores SANDBOX_RUNSC_RELEASE: restarting it would not stop engines on gVisor.
new_install runsc-pregate-broker repo
printf 'PIPESHUB_ENGINES=on\nHARNESS_ENGINE_RUNS=true\n' >>"$WORK/.env"
printf 'HARNESS_ENGINE_RUNS=true\nSANDBOX_MODE=broker\nAGENT_HARNESS_WORKER_ENABLED=true\n' >"$STATE/cenv.c-pipeshub-ai"
printf 'HARNESS_ENGINE_IMAGE_REGISTRY=\n' >"$STATE/cenv.c-sandbox-broker"
RUN_ENV=(RUNSC_RELEASE=20261109.0 PIPESHUB_GVISOR_BIN_DIR="$TMP_ROOT/installer-gvisor" BROKER_CAPS=sandbox-broker)
run_install --enable-engines
lacks "a broker image without gvisor-release-floor on 20261109.0: refused" "$RC" "0"
contains "and the broker is stopped" "$(cat "$DOCKER_LOG")" "stop sandbox-broker"
eq "not restarted" "$(ups)" ""
contains "saying why" "$OUT" "Only the sandbox broker was stopped: its image does not check the gVisor release"
RUN_ENV=()
: >"$DOCKER_LOG"
RUN_ENV=(RUNSC_RELEASE=20261109.0 PIPESHUB_GVISOR_BIN_DIR="$TMP_ROOT/installer-gvisor" PIPESHUB_ENGINES_WITHOUT_GVISOR=true)
run_install --enable-engines
RUN_ENV=()
eq "the dev/test override goes on" "$RC" "0"
contains "with a warning" "$OUT" "coding engines run on hardened runc instead"
new_install runsc-upgraded repo
printf 'PIPESHUB_ENGINES=on\nHARNESS_ENGINE_RUNS=true\nSANDBOX_RUNSC_RELEASE=20261109.0\n' >>"$WORK/.env"
printf 'HARNESS_ENGINE_RUNS=true\nSANDBOX_MODE=broker\nAGENT_HARNESS_WORKER_ENABLED=true\n' >"$STATE/cenv.c-pipeshub-ai"
printf 'SANDBOX_RUNSC_RELEASE=20261109.0\n' >"$STATE/cenv.c-sandbox-broker"
printf '%s\n' "$OPENCODE_IMAGE" "$CODEX_IMAGE" >"$STATE/images"
run_install --enable-engines
eq "after runsc is upgraded by hand, --enable-engines exits 0" "$RC" "0"
eq "the new release is recorded" "$(grep -c '^SANDBOX_RUNSC_RELEASE=20261130.0$' "$WORK/.env")" "1"
contains "the broker restarts to report it" "$(ups)" "-d --no-deps sandbox-broker"
contains "and the broker has it" "$(cat "$STATE/cenv.c-sandbox-broker")" "SANDBOX_RUNSC_RELEASE=20261130.0"

echo "== EN-28 --upgrade --enable-engines reads the allowlist from the app image it launches =="
new_install pin-sync repo
upgrade_ready
echo "PIPESHUB_APP_PINNED=pipeshubai/pipeshub-ai:1.3.0@sha256:0ld" >>"$WORK/.env"
run_install --upgrade --enable-engines --no-pull
eq "exits 0" "$RC" "0"
lacks "the previous pin is neither read nor launched" "$(cat "$DOCKER_LOG")" "sha256:0ld"
contains "the allowlist comes from the image the new pin names" "$(cat "$DOCKER_LOG")" \
  "docker run --rm -i --pull=never --network none --entrypoint python $APP_IMAGE"
# A pin saved as `export KEY=` is the pin: the launch replaces it instead of writing a second line beside it.
new_install pin-exported repo
upgrade_ready
echo "export PIPESHUB_APP_PINNED=pipeshubai/pipeshub-ai:1.3.0@sha256:0ld" >>"$WORK/.env"
run_install --upgrade --no-pull
eq "an --upgrade over an exported pin exits 0" "$RC" "0"
eq "and leaves one pin line, not the old one" \
  "$(grep -cE '^(export[[:space:]]+)?PIPESHUB_APP_PINNED=' "$WORK/.env"):$(grep -c 'sha256:0ld' "$WORK/.env")" "1:0"
eq "and .env still sources" "$(env -i bash -c 'set -a; . "$1" && echo ok' _ "$WORK/.env" 2>/dev/null)" "ok"

echo "== EN-29 a stopped data store is guarded too =="
new_install stopped-store repo
upgrade_ready
awk '$1 != "qdrant"' "$STATE/running" >"$STATE/r" && mv "$STATE/r" "$STATE/running"
echo "qdrant c-qdrant" >"$STATE/stopped"
sed -i.bak 's|^qdrant qdrant/qdrant:v1.20.2$|qdrant qdrant/qdrant:v1.17.0|' "$STATE/config_images" && rm -f "$STATE/config_images.bak"
cp "$WORK/.env" "$TMP_ROOT/env.before"
run_install --upgrade --enable-engines --no-pull
lacks "refused (non-zero exit)" "$RC" "0"
contains "naming the stopped store" "$OUT" "qdrant runs qdrant/qdrant:v1.20.2"
eq "before any up" "$(ups)" ""
eq "or any write to .env" "$(same_env)" "same"

echo "== EN-30 engines on without gVisor say so =="
new_install no-gvisor repo
RUN_ENV=('RUNTIMES_JSON={"runc":{"path":"runc"}}' PIPESHUB_GVISOR=skip)
run_install --enable-engines
RUN_ENV=()
eq "exits 0" "$RC" "0"
contains "with a warning that engine runs are refused" "$OUT" "Coding engines are on, but gVisor is not installed"

echo "== EN-31 a launch turns engines on only once the broker reports healthy =="
new_install broker-launch-ok repo
upgrade_ready
: >"$STATE/app-starts"
run_install --upgrade --enable-engines --no-pull
eq "a healthy broker: exits 0" "$RC" "0"
eq "the stack starts with engines off, then the app alone restarts with them on" \
  "$(tr '\n' '|' <"$STATE/app-starts")" "HARNESS_ENGINE_RUNS=false|HARNESS_ENGINE_RUNS=true|"
eq "that restart is the last up" "$(ups | tail -1)" "-d --no-deps pipeshub-ai"
contains "engines are on in .env" "$(cat "$WORK/.env")" $'\nHARNESS_ENGINE_RUNS=true'
contains "and PIPESHUB_ENGINES too" "$(cat "$WORK/.env")" $'\nPIPESHUB_ENGINES=on'
new_install broker-launch repo
upgrade_ready
: >"$STATE/app-starts"
RUN_ENV=(BROKER_HEALTH=unhealthy)
run_install --upgrade --enable-engines --no-pull
RUN_ENV=()
eq "an unhealthy broker: the upgrade goes on" "$RC" "0"
contains "naming the broker" "$OUT" "the sandbox broker did not become healthy within"
eq "the app only ever ran with engines off" "$(sort -u "$STATE/app-starts")" "HARNESS_ENGINE_RUNS=false"
contains "engines are off in .env" "$(cat "$WORK/.env")" $'\nHARNESS_ENGINE_RUNS=false'
contains "and PIPESHUB_ENGINES too" "$(cat "$WORK/.env")" $'\nPIPESHUB_ENGINES=off'
contains "with the finish hint" "$OUT" "./install.sh --enable-engines turns them on"
new_install broker-launch-fails repo
upgrade_ready
RUN_ENV=(FAIL_UP=pipeshub-ai)
run_install --upgrade --enable-engines --no-pull
RUN_ENV=()
lacks "a launch that fails: refused" "$RC" "0"
contains "leaves engines off in .env" "$(cat "$WORK/.env")" $'\nHARNESS_ENGINE_RUNS=false'
contains "and PIPESHUB_ENGINES too" "$(cat "$WORK/.env")" $'\nPIPESHUB_ENGINES=off'
lacks "and never says they are on" "$OUT" "Coding engines are on"

echo "== EN-32 a failed lookup of the proxy stops the run instead of reading as nothing to recreate =="
new_install proxy-lookup repo
printf 'DOCKER_PROXY_TOKEN=apptoken\n' >"$STATE/cenv.c-docker-socket-proxy"
cp "$WORK/.env" "$TMP_ROOT/env.before"
RUN_ENV=(FAIL_PS=docker-socket-proxy)
run_install --enable-engines
RUN_ENV=()
lacks "refused (non-zero exit)" "$RC" "0"
contains "saying the state could not be read" "$OUT" "Could not read how docker-socket-proxy was started"
eq "engines stay off in .env" "$(same_env)" "same"
lacks "and the app is not restarted" "$(ups)" "pipeshub-ai"
lacks "no credential is printed" "$OUT" "apptoken"

echo "== EN-33 a lookup that fails stops the run with nothing changed =="
for from in 1 2 3; do
  new_install "app-lookup-$from" repo
  cp "$WORK/.env" "$TMP_ROOT/env.before"
  : >"$DOCKER_LOG"
  RUN_ENV=("FAIL_PS_FROM=pipeshub-ai@$from")
  # The health wait after the restart looks the app up too. When that fails the run would end 1 (not healthy).
  (( from < 3 )) || RUN_ENV+=(PIPESHUB_ALLOW_UNHEALTHY=1)
  run_install --enable-engines
  RUN_ENV=()
  if (( from < 3 )); then
    lacks "app lookup $from on: refused (non-zero exit)" "$RC" "0"
    contains "app lookup $from on: saying the state could not be read" "$OUT" "Could not read how pipeshub-ai was started"
    eq "app lookup $from on: .env unchanged" "$(same_env)" "same"
    eq "app lookup $from on: nothing restarted" "$(ups)" ""
  else
    # Every lookup the decisions need is in the snapshot: there is no third lookup of the app to fail.
    eq "app lookup 3 on: no later lookup of the app, so the run goes through" "$RC" "0"
  fi
done
for svc in pipeshub-ai docker-socket-proxy sandbox-broker; do
  new_install "inspect-$svc" repo
  cp "$WORK/.env" "$TMP_ROOT/env.before"
  : >"$DOCKER_LOG"
  RUN_ENV=("FAIL_INSPECT=$svc")
  run_install --enable-engines
  RUN_ENV=()
  lacks "inspect of $svc fails: refused" "$RC" "0"
  contains "inspect of $svc fails: saying so" "$OUT" "Could not read how $svc was started (docker inspect failed)"
  eq "inspect of $svc fails: .env unchanged" "$(same_env)" "same"
  eq "inspect of $svc fails: nothing restarted" "$(ups)" ""
done

# An install still on SANDBOX_MODE=docker, with the proxy holding the app's credential: --enable-engines moves it.
docker_mode_install() { # args: name
  new_install "$1" repo
  sed -i.bak -e 's/^SANDBOX_MODE=broker$/SANDBOX_MODE=docker/' -e 's/^DOCKER_PROXY_TOKEN=$/DOCKER_PROXY_TOKEN=apptoken/' \
    "$WORK/.env" && rm -f "$WORK/.env.bak"
  printf 'HARNESS_ENGINE_RUNS=false\nSANDBOX_MODE=docker\nAGENT_HARNESS_WORKER_ENABLED=true\n' >"$STATE/cenv.c-pipeshub-ai"
  printf 'DOCKER_PROXY_TOKEN=apptoken\n' >"$STATE/cenv.c-docker-socket-proxy"
}

echo "== EN-34 a move to the broker whose lookups fail changes nothing =="
docker_mode_install migrate-lookup
cp "$WORK/.env" "$TMP_ROOT/env.before"
: >"$DOCKER_LOG"
RUN_ENV=("FAIL_PS_FROM=pipeshub-ai@2")
run_install --enable-engines
RUN_ENV=()
lacks "refused (non-zero exit)" "$RC" "0"
eq ".env unchanged: still SANDBOX_MODE=docker, the app's credential kept" "$(same_env)" "same"
eq "and nothing was started or recreated" "$(ups)" ""
lacks "no credential is printed" "$OUT" "apptoken"

echo "== EN-35 a step that fails after the move restarts the app the way .env now says =="
docker_mode_install migrate-proxy-fails
: >"$DOCKER_LOG"
rm -f "$STATE/up-count.docker-socket-proxy"
# The first start (the plane, before the move) works; the restart that drops the app's credential fails.
RUN_ENV=(FAIL_UP_FROM=docker-socket-proxy@2)
run_install --enable-engines
RUN_ENV=()
lacks "refused (non-zero exit)" "$RC" "0"
contains "naming the proxy" "$OUT" "Could not restart docker-socket-proxy"
contains "the move is kept in .env" "$(cat "$WORK/.env")" $'\nSANDBOX_MODE=broker'
lacks "engines are not on" "$(cat "$WORK/.env")" $'\nHARNESS_ENGINE_RUNS=true'
eq "the app is restarted last" "$(ups | tail -1)" "-d --no-deps pipeshub-ai"
eq "and runs code on the broker, engines off" "$(app_env | grep -E '^(SANDBOX_MODE|HARNESS_ENGINE_RUNS)=' | sort | tr '\n' ' ')" \
  "HARNESS_ENGINE_RUNS=false SANDBOX_MODE=broker "
contains "saying so" "$OUT" "restarting the app that way, with coding engines off"
lacks "no credential is printed" "$OUT" "apptoken"

echo "== EN-36 any failure after the move recovers the app, whichever helper stops the run =="
# The check of the restarted proxy fails (its second environment read): a die inside the lookup helper.
docker_mode_install migrate-verify-fails
rm -f "$STATE/inspect-count.c-docker-socket-proxy"
: >"$DOCKER_LOG"
RUN_ENV=(FAIL_INSPECT_FROM=docker-socket-proxy@2)
run_install --enable-engines
RUN_ENV=()
lacks "refused (non-zero exit)" "$RC" "0"
contains "naming the failed read" "$OUT" "Could not read how docker-socket-proxy was started (docker inspect failed)"
eq "the app is restarted last" "$(ups | tail -1)" "-d --no-deps pipeshub-ai"
eq "and runs code on the broker, engines off" "$(app_env | grep -E '^(SANDBOX_MODE|HARNESS_ENGINE_RUNS)=' | sort | tr '\n' ' ')" \
  "HARNESS_ENGINE_RUNS=false SANDBOX_MODE=broker "
# The lookup of the restarted proxy fails. A migrating run looks the proxy up twice in the snapshot, once in the plane's
# health wait and then, after its restart, once to verify it: the 4th.
docker_mode_install migrate-lookup-fails
rm -f "$STATE/ps-count.docker-socket-proxy"
: >"$DOCKER_LOG"
RUN_ENV=(FAIL_PS_FROM=docker-socket-proxy@4)
run_install --enable-engines
RUN_ENV=()
lacks "the restarted proxy's lookup fails: refused" "$RC" "0"
eq "the restarted proxy's lookup fails: after its restart" "$(ups | grep -c 'docker-socket-proxy$')" "2"
contains "the restarted proxy's lookup fails: naming it" "$OUT" "Could not read how docker-socket-proxy was started (docker compose ps failed)"
eq "the restarted proxy's lookup fails: the app is restarted last" "$(ups | tail -1)" "-d --no-deps pipeshub-ai"
eq "the restarted proxy's lookup fails: the app runs code on the broker, engines off" \
  "$(app_env | grep -E '^(SANDBOX_MODE|HARNESS_ENGINE_RUNS)=' | sort | tr '\n' ' ')" "HARNESS_ENGINE_RUNS=false SANDBOX_MODE=broker "
# An exported HARNESS_ENGINE_RUNS=true that .env does not name: Compose would prefer it, so recovery writes off.
docker_mode_install migrate-exported-on
sed -i.bak '/^HARNESS_ENGINE_RUNS=/d' "$WORK/.env" && rm -f "$WORK/.env.bak"
rm -f "$STATE/up-count.docker-socket-proxy"
: >"$DOCKER_LOG"
RUN_ENV=(HARNESS_ENGINE_RUNS=true FAIL_UP_FROM=docker-socket-proxy@2)
run_install --enable-engines
RUN_ENV=()
lacks "exported on: refused" "$RC" "0"
contains "exported on: .env says off" "$(cat "$WORK/.env")" $'\nHARNESS_ENGINE_RUNS=false'
eq "exported on: the app runs with engines off" "$(app_env | grep '^HARNESS_ENGINE_RUNS=')" "HARNESS_ENGINE_RUNS=false"
# A run that succeeds after the move does not run the recovery.
docker_mode_install migrate-ok
: >"$DOCKER_LOG"
run_install --enable-engines
eq "a move that succeeds: exits 0" "$RC" "0"
lacks "and does not recover" "$OUT" "restarting the app that way, with coding engines off"
contains "engines are on" "$(cat "$WORK/.env")" $'\nHARNESS_ENGINE_RUNS=true'

echo "== EN-37 a proxy restart does not stand in for a broker restart =="
new_install proxy-and-registry curl
printf 'PIPESHUB_ENGINES=on\nHARNESS_ENGINE_RUNS=true\nHARNESS_ENGINE_IMAGE_REGISTRY=%s\n' "$REG2" >>"$WORK/.env"
printf 'HARNESS_ENGINE_RUNS=true\nSANDBOX_MODE=broker\nAGENT_HARNESS_WORKER_ENABLED=true\nHARNESS_ENGINE_IMAGE_REGISTRY=\n' \
  >"$STATE/cenv.c-pipeshub-ai"
printf 'HARNESS_ENGINE_IMAGE_REGISTRY=\nSANDBOX_RUNSC_RELEASE=20261130.0\n' >"$STATE/cenv.c-sandbox-broker"
printf 'DOCKER_PROXY_TOKEN=apptoken\n' >"$STATE/cenv.c-docker-socket-proxy"
printf '%s\n' "$REG2/$OPENCODE_IMAGE" "$REG2/$CODEX_IMAGE" >"$STATE/images"
: >"$DOCKER_LOG"
RUN_ENV=("UNREACHABLE=github.com,pypi.org,registry.npmjs.org")
run_install --enable-engines
RUN_ENV=()
eq "exits 0" "$RC" "0"
eq "the proxy, then the broker, then the app restart" "$(ups | tr '\n' '|')" \
  "-d --no-deps docker-socket-proxy|-d --no-deps sandbox-broker|-d --no-deps pipeshub-ai|"
contains "the broker allows the new names" "$(cat "$STATE/cenv.c-sandbox-broker")" "HARNESS_ENGINE_IMAGE_REGISTRY=$REG2"
lacks "no credential is printed" "$OUT" "apptoken"

# CC-VERSIONS: the admin's claude binaries, as `claude install` leaves them: one file per version, named as it.
CC_VERSIONS="$TMP_ROOT/.local/share/claude/versions"
cc_versions() { # args: version... (a version=content pair writes other content under that name)
  local v
  rm -rf "$TMP_ROOT/.local/share/claude"
  mkdir -p "$CC_VERSIONS"
  for v in "$@"; do
    if [[ "$v" == *=* ]]; then printf '%s\n' "${v#*=}" >"$CC_VERSIONS/${v%%=*}"; else printf 'claude %s\n' "$v" >"$CC_VERSIONS/$v"; fi
  done
}
cc_built() { grep -c '^pxh-claude-code-tools:' "$STATE/images" || true; }

echo "== CC-1 --add-claude-code: the newest accepted binary in the versions folder builds its own image =="
new_install cc-default repo
cc_versions "$CC_OLD" "$CC_NEW" 9.9.9
cp "$WORK/.env" "$TMP_ROOT/env.before"
run_install --add-claude-code
eq "exits 0" "$RC" "0"
eq "engine-build.sh builds the newest accepted version from that binary" "$(sed -E 's/ from .*//' "$BUILD_LOG")" \
  "engine-build claude_code --version $CC_NEW --binary $CC_VERSIONS/$CC_NEW"
eq "its image, and only it, is built" "$(grep '^pxh-claude-code-tools:' "$STATE/images")" "pxh-claude-code-tools:${CC_NEW}-ph1"
contains "it says which binary matched" "$OUT" "is Claude Code ${CC_NEW}, the binary PipesHub tested (${CC_NEW_DIGEST})"
eq ".env is unchanged" "$(same_env)" "same"
eq "nothing is restarted" "$(ups)" ""
lacks "the admin's binary is never run" "$(cat "$DOCKER_LOG")" "$CC_VERSIONS/$CC_NEW --version"
eq "the accepted versions are read from the app image, never pulled" "$(grep -c 'IMPLICIT-PULL' "$DOCKER_LOG")" "0"

echo "== CC-2 a PATH to an older accepted version builds that version; a second run builds nothing =="
new_install cc-path repo
cc_versions "$CC_OLD"
mkdir -p "$TMP_ROOT/cc-bin"
ln -sf "$CC_VERSIONS/$CC_OLD" "$TMP_ROOT/cc-bin/claude"
run_install --add-claude-code "$TMP_ROOT/cc-bin/claude"
eq "exits 0" "$RC" "0"
eq "the link is followed to the versioned binary" "$(sed -E 's/ from .*//' "$BUILD_LOG")" \
  "engine-build claude_code --version $CC_OLD --binary $CC_VERSIONS/$CC_OLD"
eq "the older version's image is built" "$(grep '^pxh-claude-code-tools:' "$STATE/images")" "pxh-claude-code-tools:${CC_OLD}-ph1"
: >"$BUILD_LOG"
run_install --add-claude-code "$TMP_ROOT/cc-bin/claude"
eq "a second run exits 0" "$RC" "0"
eq "and builds nothing" "$(cat "$BUILD_LOG")" ""
contains "it says the image is there" "$OUT" "pxh-claude-code-tools:${CC_OLD}-ph1 is already on this Docker host"
cp "$CC_VERSIONS/$CC_OLD" "$WORK/claude-copy"
: >"$BUILD_LOG"; : >"$STATE/images"
run_install --add-claude-code claude-copy
eq "a relative PATH is read from where the installer runs" "$RC" "0"
contains "a copy not named as a version is known by its digest" "$OUT" "is Claude Code ${CC_OLD}"

echo "== CC-3 a binary named as an accepted version with another digest is refused =="
new_install cc-digest repo
cc_versions "${CC_NEW}=tampered"
run_install --add-claude-code
eq "exits 1" "$RC" "1"
contains "it says the binary is not the tested one" "$OUT" "is named Claude Code ${CC_NEW} but is not the binary PipesHub tested"
contains "and how to get it" "$OUT" "claude install ${CC_NEW}"
eq "nothing is built" "$(cat "$BUILD_LOG")" ""

echo "== CC-4 a version the allowlist does not accept is refused, naming the accepted ones =="
new_install cc-version repo
cc_versions 9.9.9
run_install --add-claude-code
eq "exits 1" "$RC" "1"
contains "it names the binary's version" "$OUT" "is Claude Code 9.9.9, not a version this release accepts"
contains "every accepted version, newest first" "$OUT" "Accepted: ${CC_NEW} ${CC_OLD}."
contains "and how to install one" "$OUT" "claude install ${CC_NEW}"
eq "nothing is built" "$(cat "$BUILD_LOG")" ""
printf 'something else\n' >"$TMP_ROOT/not-claude"
run_install --add-claude-code "$TMP_ROOT/not-claude"
eq "an unknown file exits 1" "$RC" "1"
contains "it is refused without a version" "$OUT" "not-claude is not a version this release accepts"

echo "== CC-5 no binary: a missing PATH, an empty versions folder =="
new_install cc-missing repo
cc_versions
run_install --add-claude-code "$TMP_ROOT/nowhere/claude"
eq "a missing PATH exits 1" "$RC" "1"
contains "it says it is not a file" "$OUT" "$TMP_ROOT/nowhere/claude is not a file"
run_install --add-claude-code
eq "an empty folder exits 1" "$RC" "1"
contains "it names the folder and the command" "$OUT" "no Claude Code binary in $CC_VERSIONS. Install a version this release accepts (${CC_NEW} ${CC_OLD}) with: claude install ${CC_NEW}"
rm -rf "$TMP_ROOT/.local/share/claude"
run_install --add-claude-code
eq "no folder at all exits 1" "$RC" "1"
eq "nothing is built" "$(cat "$BUILD_LOG")" ""

echo "== CC-6 --add-claude-code ends with the doctor's lines, and never fails on them =="
new_install cc-ready repo
cc_versions "$CC_NEW"
run_install --add-claude-code
eq "exits 0" "$RC" "0"
contains "the doctor runs in the app container" "$(cat "$DOCKER_LOG")" "container-node dist/scripts/engine-readiness.js --json"
contains "its lines are shown" "$OUT" "Coding engines check"
contains "ready" "$OUT" "Coding engines are ready:"
: >"$STATE/images"
readiness_not_ready "./install.sh --enable-engines" >"$STATE/doctor.json"
RUN_ENV=(DOCTOR_RC=1)
run_install --add-claude-code
RUN_ENV=()
eq "not ready still exits 0: the image is built" "$RC" "0"
contains "it says what is left" "$OUT" "Coding engines are not ready: fix the ✗ lines above"
rm -f "$APP_IMAGE_FS/app/backend/dist/scripts/engine-readiness.js"
: >"$STATE/images"
run_install --add-claude-code
eq "an image without the check exits 0" "$RC" "0"
contains "it says to upgrade" "$OUT" "This PipesHub version has no readiness check"
awk '$1 != "pipeshub-ai"' "$STATE/running" >"$STATE/running.tmp" && mv "$STATE/running.tmp" "$STATE/running"
: >"$DOCKER_LOG"; : >"$STATE/images"
run_install --add-claude-code
eq "with the app stopped it exits 0" "$RC" "0"
contains "and says to start it" "$OUT" "PipesHub is not running in"
lacks "nothing is exec'd" "$(cat "$DOCKER_LOG")" " exec "

echo "== CC-7 a curl install builds from the app image's build files; a registry name is tagged =="
new_install cc-curl curl
cc_versions "$CC_NEW"
printf 'HARNESS_ENGINE_IMAGE_REGISTRY=registry.internal:5000\n' >>"$WORK/.env"
run_install --add-claude-code
eq "exits 0" "$RC" "0"
contains "the build files are the app image's" "$(cat "$BUILD_LOG")" "from $WORK/.engines-src/deployment/sandbox-images"
contains "the bare name is built" "$(cat "$STATE/images")" "pxh-claude-code-tools:${CC_NEW}-ph1"
contains "and tagged as the worker runs it" "$(cat "$STATE/images")" "registry.internal:5000/pxh-claude-code-tools:${CC_NEW}-ph1"
eq "no download" "$(grep -c . "$CURL_LOG")" "0"

echo "== CC-8 --add-claude-code runs on its own and needs an existing install =="
new_install cc-alone repo
cc_versions "$CC_NEW"
run_install --add-claude-code --enable-engines
eq "with --enable-engines it exits 1" "$RC" "1"
contains "it says to run them separately" "$OUT" "--add-claude-code runs on its own; run --enable-engines separately."
run_install --upgrade --add-claude-code
eq "with --upgrade it exits 1" "$RC" "1"
rm -f "$WORK/.env"
run_install --add-claude-code
eq "without .env it exits 1" "$RC" "1"
contains "it says to install first" "$OUT" "is not there; run ./install.sh first"
eq "nothing is built" "$(cat "$BUILD_LOG")" ""
GUIDE="https://github.com/pipeshub-ai/pipeshub-ai/blob/main/docs/agent-harness-v2/guides/admin-guide.md"
doctor_lines() { printf '%s\n' "$OUT" | grep -E '^  [✓✗?–] ' | sed -E 's/  +/ /g'; }
doctor_execs() { grep -c '^container-node ' "$DOCKER_LOG"; }

echo "== EN-38 --doctor, ready =="
new_install doctor-ready repo
cp "$WORK/.env" "$TMP_ROOT/env.before"
run_install --doctor
eq "exits 0" "$RC" "0"
eq "one line per check, the image versions from the app image's allowlist, Claude Code on its own" "$(doctor_lines)" \
" ✓ Sandbox broker and egress proxy ready
 ✓ Engine runs on
 ✓ gVisor installed
 ✓ Engine images opencode 1.0.0, codex 2.0.0
 ✓ Model access ok
 ✓ Labs: Agent harness on
 – Claude Code needs your own claude binary 2.1.7 → ./install.sh --add-claude-code"
contains "and the verdict" "$OUT" "Coding engines are ready: opencode, codex"
contains "the CLI runs in the app container, from /app/backend, as JSON" "$(cat "$DOCKER_LOG")" \
  "container-node dist/scripts/engine-readiness.js --json (in $APP_IMAGE_FS/app/backend)"
contains "through the compose files this install reads" "$(grep ' exec ' "$DOCKER_LOG")" \
  "-f docker-compose.custom.yml -p eng --env-file $WORK/.env exec -T -w /app/backend pipeshub-ai python3 -I -c"
eq "the host's python is not used" "$(grep -c '^host-python3' "$DOCKER_LOG")" "0"
eq "nothing is started or restarted" "$(ups)" ""
eq ".env is unchanged" "$(same_env)" "same"
lacks "no credential is printed" "$OUT" "$CRED_SENTINEL"

echo "== EN-39 --doctor, not ready =="
new_install doctor-not-ready repo
OTHER_FLAG="--repair""-everything"
readiness_not_ready "./install.sh $OTHER_FLAG" >"$STATE/doctor.json"
RUN_ENV=(DOCTOR_RC=1)
run_install --doctor
RUN_ENV=()
eq "exits 1" "$RC" "1"
eq "each failing check with its fix" "$(doctor_lines)" \
" ✗ Sandbox broker and egress proxy no engine sandbox on this server → see $GUIDE
 ✗ Engine runs off → ./install.sh --enable-engines
 ✗ gVisor not installed → ./install.sh --install-gvisor
 ✗ Engine images missing: codex → ./install.sh --enable-engines
 ✗ Model access the configured models reach no engine for codex → open /workspace/ai-models in PipesHub
 ✗ Labs: Agent harness off → open /workspace/labs in PipesHub"
lacks "a command this installer does not take is never shown" "$OUT" "$OTHER_FLAG"
contains "and the verdict" "$OUT" "Coding engines are not ready: fix the ✗ lines above, then re-run ./install.sh --doctor."

echo "== EN-40 --doctor, unknown =="
new_install doctor-unknown repo
readiness_unknown >"$STATE/doctor.json"
RUN_ENV=(DOCTOR_RC=1)
run_install --doctor
RUN_ENV=()
eq "exits 1" "$RC" "1"
eq "unread checks are ?, never ok" "$(doctor_lines)" \
" ? Sandbox broker and egress proxy the sandbox broker could not be asked
 ? Engine runs no worker has reported yet (it may still be starting)
 ? gVisor could not be read
 ✓ Engine images opencode 1.0.0
 ? Model access could not be read
 ? Labs: Agent harness could not be read"

# Edits the readiness answer in place. args: python statements on `doc` (the JSON) and `check(id)`.
edit_readiness() {
  "$HOST_PYTHON" - "$STATE/doctor.json" "$1" <<'PYEOF'
import json, sys
path, code = sys.argv[1], sys.argv[2]
doc = json.load(open(path))
def check(cid):
    return next(c for c in doc["setup"]["checks"] if c["id"] == cid)
exec(code)
json.dump(doc, open(path, "w"))
PYEOF
}
# Pins acp-goose in the app image's allowlist and, in a checkout, the checkout's. args: app version [checkout version]
pin_goose() {
  local file version
  for file in "$APP_IMAGE_FS/app/python/harness_engines/allowlist.json" "$ROOT/backend/python/harness_engines/allowlist.json"; do
    [[ "$file" == "$APP_IMAGE_FS"* ]] && version="$1" || version="${2:-$1}"
    [[ -f "$file" ]] || continue
    "$HOST_PYTHON" - "$file" "$version" <<'PYEOF'
import json, sys
doc = json.load(open(sys.argv[1]))
doc["engines"] = [e for e in doc["engines"] if e["kind"] != "acp-goose"]
doc["engines"].append({"kind": "acp-goose", "version": sys.argv[2], "image": "pxh-goose-tools:%s-ph1" % sys.argv[2]})
json.dump(doc, open(sys.argv[1], "w"))
PYEOF
  done
}
BUILD_GOOSE=" – ACP engine images not built by this installer: acp-goose → $TMP_ROOT/doctor-acp/deployment/sandbox-images/engine-build.sh acp-goose"

echo "== EN-40b --doctor names the ACP engines --enable-engines cannot set up, and how =="
new_install doctor-acp repo
pin_goose 1.0.0
readiness_acp 1 >"$STATE/doctor.json"
run_install --doctor
eq "another engine ready: exits 0" "$RC" "0"
eq "an unsigned profile and an image the installer never builds are lines of their own, not a failure" "$(doctor_lines)" \
" ✓ Sandbox broker and egress proxy ready
 ✓ Engine runs on
 ✓ gVisor installed
 ✓ Engine images opencode 1.0.0, codex 2.0.0
 ✓ Model access ok
 ✓ Labs: Agent harness on
 – ACP engine profiles not signed for this install: acp-opencode, acp-gemini → dev only: PIPESHUB_ACP_PROFILES_UNSIGNED=true in .env, then ./install.sh (see $GUIDE#acp-engines-on-a-source-build)
$BUILD_GOOSE"
lacks "--enable-engines is not offered for them" "$OUT" "acp-goose → ./install.sh --enable-engines"
contains "and the verdict" "$OUT" "Coding engines are ready: opencode, codex"
readiness_acp 0 >"$STATE/doctor.json"
RUN_ENV=(DOCTOR_RC=1)
run_install --doctor
RUN_ENV=()
eq "no engine ready: exits 1" "$RC" "1"
eq "the same lines fail, and a native image keeps --enable-engines" "$(doctor_lines | grep -E 'Engine images|ACP')" \
" ✗ Engine images missing: codex → ./install.sh --enable-engines
 ✗ ACP engine profiles not signed for this install: acp-opencode, acp-gemini → dev only: PIPESHUB_ACP_PROFILES_UNSIGNED=true in .env, then ./install.sh (see $GUIDE#acp-engines-on-a-source-build)
${BUILD_GOOSE/ – / ✗ }"
readiness_acp 1 >"$STATE/doctor.json"
edit_readiness '
doc["engines"].append({"kind": "acp-goose", "available": False, "reason": {"code": "ENGINE_RUNS_OFF"}})
'
run_install --doctor
contains "the check's own cause wins over what the picker shows first" "$(doctor_lines)" "$BUILD_GOOSE"
# A Node older than the per-engine cause: read from the picker.
readiness_acp 1 >"$STATE/doctor.json"
edit_readiness '
for e in check("images")["engines"]:
    e.pop("reasonCode", None)
'
run_install --doctor
contains "older Node: an ACP engine the picker leaves out while its image fails is one with no image" "$(doctor_lines)" "$BUILD_GOOSE"
contains "and an untrusted one is read from the picker's reason" "$(doctor_lines)" "ACP engine profiles not signed for this install: acp-opencode, acp-gemini"
edit_readiness '
doc["engines"].append({"kind": "acp-goose", "available": False, "reason": {"code": "ENGINE_ISOLATION_UNAVAILABLE"}})
'
run_install --doctor
contains "older Node: an engine the picker gives another reason for keeps the images line, not a build it may not need" "$(doctor_lines)" \
" ✗ Engine images missing: acp-goose → ./install.sh --enable-engines"
lacks "and no build line" "$OUT" "not built by this installer"
readiness_acp 1 >"$STATE/doctor.json"
edit_readiness '
for c in ("isolation", "models"):
    check(c)["state"] = "action_needed"
    check(c)["fix"] = {"kind": "server_command", "value": "./install.sh --install-gvisor"} if c == "isolation" else {"kind": "app_link", "value": "/workspace/ai-models"}
    check(c)["engines"] = [{"kind": k, "state": "action_needed" if k == "acp-gemini" else "ok"} for k in ("opencode", "codex", "acp-gemini")]
'
run_install --doctor
contains "what else an ACP engine lacks still shows, not failing an install with an engine ready" "$(doctor_lines)" \
" – gVisor not installed for acp-gemini → ./install.sh --install-gvisor
 ✓ Engine images opencode 1.0.0, codex 2.0.0
 – Model access the configured models reach no engine for acp-gemini → open /workspace/ai-models in PipesHub"
readiness_acp 1 >"$STATE/doctor.json"
edit_readiness '
check("engine_sandbox")["state"] = "action_needed"
check("images")["reasonCode"] = "needs_engine_sandbox"
check("images").pop("fix")
for e in check("images")["engines"]:
    e.pop("reasonCode", None)
'
run_install --doctor
lacks "images waiting on the engine sandbox split off no ACP line" "$OUT" "ACP engine"
readiness_acp 1 >"$STATE/doctor.json"
pin_goose 1.0.0 2.0.0
run_install --doctor
contains "a checkout pinning another version than the app runs gets no build command" "$(doctor_lines)" \
" – ACP engine images not built by this installer: acp-goose → the checkout pins other images than the app runs for acp-goose: check out the release the app runs, then build them (see $GUIDE#acp-engines-on-a-source-build)"
lacks "and no command" "$OUT" "engine-build.sh acp-goose"
checkout_list="$ROOT/backend/python/harness_engines/allowlist.json"
cp "$checkout_list" "$STATE/checkout-allowlist.json"
printf '{"engines": null}' >"$checkout_list"
run_install --doctor
eq "a checkout allowlist of another shape: the doctor still exits 0" "$RC" "0"
contains "and still gives the readiness, with the guide line" "$(doctor_lines)" \
" – ACP engine images not built by this installer: acp-goose → the checkout pins other images than the app runs for acp-goose"
contains "and the verdict" "$OUT" "Coding engines are ready: opencode, codex"
mv "$STATE/checkout-allowlist.json" "$checkout_list"
pin_goose 1.0.0
# engine-build.sh reads every entry up to its own, so an entry it cannot read stops the build although the pins are the same.
cp "$checkout_list" "$STATE/checkout-allowlist.json"
for bad in 'false' '{"version": "1.0.0"}'; do
  python3 -c 'import json, sys
data = json.load(open(sys.argv[1])); data["engines"].insert(0, json.loads(sys.argv[2])); json.dump(data, open(sys.argv[3], "w"))' \
    "$STATE/checkout-allowlist.json" "$bad" "$checkout_list"
  run_install --doctor
  eq "a checkout allowlist with the entry $bad: the doctor exits 0" "$RC" "0"
  lacks "and gives no build command" "$OUT" "engine-build.sh acp-goose"
done
mv "$STATE/checkout-allowlist.json" "$checkout_list"
app_cenv="$STATE/cenv.$(awk '$1 == "pipeshub-ai" {print $2}' "$STATE/running" | tail -1)"
cp "$app_cenv" "$STATE/app-cenv.saved"
{ grep -v '^HARNESS_ENGINE_IMAGE_REGISTRY=' "$STATE/app-cenv.saved"; echo "HARNESS_ENGINE_IMAGE_REGISTRY=registry.example/pxh/"; } >"$app_cenv"
RUN_ENV=(HARNESS_ENGINE_IMAGE_REGISTRY="registry.example/pxh/")
run_install --doctor
contains "with a registry, the build is tagged with the name the worker runs" "$(doctor_lines)" \
"$BUILD_GOOSE --tag registry.example/pxh/pxh-goose-tools:1.0.0-ph1"
lacks "and no note while .env names the same one" "$OUT" ".env names another HARNESS_ENGINE_IMAGE_REGISTRY"
RUN_ENV=(HARNESS_ENGINE_IMAGE_REGISTRY="mirror.example/other")
run_install --doctor
contains ".env changed since the app started: the tag is the running worker's" "$(doctor_lines)" \
"$BUILD_GOOSE --tag registry.example/pxh/pxh-goose-tools:1.0.0-ph1 (the names the app runs now: .env names another HARNESS_ENGINE_IMAGE_REGISTRY, which ./install.sh applies)"
lacks "and not .env's" "$OUT" "mirror.example/other/pxh-goose-tools"
mv "$STATE/app-cenv.saved" "$app_cenv"
RUN_ENV=(HARNESS_ENGINE_IMAGE_REGISTRY="registry.example/pxh")
run_install --doctor
RUN_ENV=()
contains "a registry only in .env: the untagged build the app runs now, and the note" "$(doctor_lines)" \
"$BUILD_GOOSE (the names the app runs now: .env names another HARNESS_ENGINE_IMAGE_REGISTRY, which ./install.sh applies)"
new_install doctor-acp-curl curl
readiness_acp 1 >"$STATE/doctor.json"
run_install --doctor
contains "a curl install, which has no build files, gets the guide" "$(doctor_lines)" \
" – ACP engine images not built by this installer: acp-goose → see $GUIDE#acp-engines-on-a-source-build"

echo "== EN-41 --doctor without a running app, an install or Docker's answer =="
new_install doctor-down repo
awk '$1 != "pipeshub-ai"' "$STATE/running" >"$STATE/r" && mv "$STATE/r" "$STATE/running"
run_install --doctor
eq "app not running: exits 2" "$RC" "2"
contains "and says how to start it" "$OUT" "PipesHub is not running in $WORK (project eng): start it with ./install.sh, then run ./install.sh --doctor."
eq "the readiness CLI is not run" "$(doctor_execs)" "0"
new_install doctor-ps-fails repo
RUN_ENV=(FAIL_PS=pipeshub-ai)
run_install --doctor
RUN_ENV=()
eq "a failed docker compose ps: exits 2, not 1" "$RC" "2"
contains "and says so" "$OUT" "Docker did not say whether PipesHub is running"
new_install doctor-no-env repo
rm -f "$WORK/.env"
run_install --doctor
eq "no .env: exits 2" "$RC" "2"
contains "and says to install" "$OUT" "PipesHub is not installed in $WORK (no .env)"
new_install doctor-exec-fails repo
RUN_ENV=(DOCTOR_EXEC_FAILS=1)
run_install --doctor
RUN_ENV=()
eq "an exec that fails with 1 is not read as not ready: exits 2" "$RC" "2"
contains "and says the app did not run the check" "$OUT" "The app container did not run the readiness check"

echo "== EN-42 --doctor on an app image without the readiness CLI =="
new_install doctor-old-image repo
rm -f "$APP_IMAGE_FS/app/backend/dist/scripts/engine-readiness.js"
run_install --doctor
eq "exits 2" "$RC" "2"
contains "says to upgrade" "$OUT" "This PipesHub version has no readiness check; upgrade with ./install.sh --upgrade."
eq "and runs nothing in node" "$(doctor_execs)" "0"

echo "== EN-43 --doctor when the app could not be asked =="
new_install doctor-unreachable repo
: >"$STATE/doctor.json"
RUN_ENV=(DOCTOR_RC=3 "DOCTOR_ERR=The app's internal listener did not answer: is the app running in this container, with the agent harness on?
Bearer $CRED_SENTINEL")
run_install --doctor
RUN_ENV=()
eq "exits 2" "$RC" "2"
contains "with the CLI's reason" "$OUT" "could not be asked whether coding engines are ready: The app's internal listener did not answer"
lacks "and only its first line: no credential is printed" "$OUT" "$CRED_SENTINEL"
new_install doctor-garbled repo
echo "not json" >"$STATE/doctor.json"
run_install --doctor
eq "an answer that is not the CLI's JSON: exits 2" "$RC" "2"
contains "and says so" "$OUT" "The app's readiness answer could not be read"

echo "== EN-44 the doctor at the end of --enable-engines never fails it =="
new_install doctor-after-enable repo
readiness_not_ready "./install.sh --enable-engines" >"$STATE/doctor.json"
RUN_ENV=(DOCTOR_RC=1)
run_install --enable-engines
RUN_ENV=()
eq "not ready: --enable-engines still exits 0" "$RC" "0"
contains "the check runs after the summary" "$OUT" "Coding engines check"
contains "with its lines" "$OUT" "✗ gVisor"
contains "and the way to look again" "$OUT" "re-run ./install.sh --doctor"
for case in "DOCTOR_RC=3" "DOCTOR_EXEC_FAILS=1" "OLD"; do
  new_install "doctor-after-enable-$case" repo
  [[ "$case" != OLD ]] || rm -f "$APP_IMAGE_FS/app/backend/dist/scripts/engine-readiness.js"
  RUN_ENV=(); [[ "$case" == OLD ]] || RUN_ENV=("$case")
  run_install --enable-engines
  RUN_ENV=()
  eq "$case: --enable-engines still exits 0" "$RC" "0"
  contains "$case: and engines are on" "$(cat "$WORK/.env")" $'\nHARNESS_ENGINE_RUNS=true'
done
contains "an old image: says so, nothing fatal" "$OUT" "This PipesHub version has no readiness check"
new_install doctor-after-enable-wait repo
: >"$STATE/doctor.json"
RUN_ENV=(DOCTOR_RC=3 ENGINES_DOCTOR_WAIT_SECS=4)
run_install --enable-engines
RUN_ENV=()
eq "an app that does not answer yet is asked again within the wait" "$(doctor_execs)" "2"
eq "and the run still exits 0" "$RC" "0"
new_install doctor-not-after-disable repo
printf 'PIPESHUB_ENGINES=on\nHARNESS_ENGINE_RUNS=true\n' >>"$WORK/.env"
run_install --disable-engines
eq "--disable-engines runs no check" "$(doctor_execs)" "0"

echo "== EN-45 --doctor with the harness off, with another action, and --help =="
new_install doctor-harness-off repo
sed -i.bak 's/^AGENT_HARNESS_WORKER_ENABLED=true$/AGENT_HARNESS_WORKER_ENABLED=false/' "$WORK/.env" && rm -f "$WORK/.env.bak"
run_install --doctor
eq "harness off: exits 1" "$RC" "1"
eq "with the way to turn both on" "$(doctor_lines)" \
  " ✗ Agent harness off → PIPESHUB_AGENT_HARNESS=on ./install.sh --upgrade --enable-engines"
new_install doctor-combined repo
cp "$WORK/.env" "$TMP_ROOT/env.before"
run_install --doctor --upgrade
eq "--doctor --upgrade is refused as could not check: exit 2, not 1 (not ready)" "$RC" "2"
contains "with why" "$OUT" "--doctor only checks; run it on its own"
eq "nothing changed" "$(same_env)$(ups)" "same"
run_install --doctor --add-claude-code
eq "--doctor --add-claude-code is refused: exit 2" "$RC" "2"
contains "with why" "$OUT" "--doctor only checks; run it on its own"
run_install --doctor --no-such-option
eq "--doctor with an option the parser refuses exits 2" "$RC" "2"
RUN_ENV=(PIPESHUB_COMPOSE_OVERRIDES=missing-override.yml)
run_install --doctor
eq "--doctor with a missing override file exits 2" "$RC" "2"
contains "naming the file" "$OUT" "missing-override.yml not found"
run_install --upgrade
eq "without --doctor the same failure still exits 1" "$RC" "1"
RUN_ENV=()
run_install --help
contains "--help names --doctor" "$OUT" "--doctor         Check whether coding engines are ready"

echo "== EN-46 the doctor at the end of --upgrade while engines are on =="
new_install doctor-upgrade repo
upgrade_ready
printf 'PIPESHUB_ENGINES=on\nHARNESS_ENGINE_RUNS=true\n' >>"$WORK/.env"
readiness_not_ready "./install.sh --enable-engines" >"$STATE/doctor.json"
RUN_ENV=(DOCTOR_RC=1)
run_install --upgrade --no-pull
RUN_ENV=()
eq "not ready: --upgrade still exits 0" "$RC" "0"
contains "the check runs" "$OUT" "Coding engines check"
contains "with its lines" "$OUT" "✗ Engine runs"
contains "and the banner names the command" "$OUT" "# Check whether coding engines are ready"
new_install doctor-upgrade-off repo
upgrade_ready
run_install --upgrade --no-pull
eq "engines off: an upgrade runs no check" "$(doctor_execs)" "0"
lacks "and names no doctor" "$OUT" "Coding engines check"

echo "== EN-47 Docker on arm64: a release whose engine images are x86_64 only =="
new_install arm repo
cp "$WORK/.env" "$TMP_ROOT/env.before"
RUN_ENV=(DOCKER_ARCH=aarch64)
run_install --enable-engines
lacks "no engine images on arm64: refused" "$RC" "0"
contains "saying why" "$OUT" "this release builds the engine images for x86_64 only, and Docker here runs arm64"
eq "nothing is built" "$(cat "$BUILD_LOG")" ""
eq "no network is probed" "$(wc -l <"$CURL_LOG" | tr -d ' ')" "0"
eq ".env is unchanged" "$(same_env)" "same"
eq "nothing is started" "$(ups)" ""
RUN_ENV=(DOCKER_ARCH=aarch64 DOCKER_DEFAULT_PLATFORM=linux/amd64)
run_install --enable-engines
eq "an explicit amd64 platform (emulation): exits 0" "$RC" "0"
eq "and builds both engines" "$(sed -E 's/ from .*//' "$BUILD_LOG" | tr '\n' ' ')" "engine-build opencode engine-build codex "
new_install arm-platform repo
RUN_ENV=(DOCKER_DEFAULT_PLATFORM=linux/arm64/v8)
run_install --enable-engines
contains "an arm64 platform on an x86_64 daemon is refused too" "$OUT" "Docker here runs arm64;"
new_install arm-loaded repo
printf '%s\n' "$OPENCODE_IMAGE" "$CODEX_IMAGE" >"$STATE/images"
RUN_ENV=(DOCKER_ARCH=aarch64)
run_install --enable-engines
eq "images already loaded are used, whatever the architecture" "$RC" "0"
new_install arm-gvisor repo
RUN_ENV=(DOCKER_ARCH=aarch64 'RUNTIMES_JSON={"runc":{"path":"runc"}}')
run_install --enable-engines
contains "without gVisor: refused too" "$OUT" "Docker here runs arm64; upgrade PipesHub, or run coding engines on an x86_64 server. Nothing was changed."
lacks "before gVisor is installed for engines that cannot run" "$OUT" "Installing gVisor"
new_install arm-registry repo
echo HARNESS_ENGINE_IMAGE_REGISTRY=registry.example/eng >>"$WORK/.env"
RUN_ENV=(DOCKER_ARCH=aarch64)
run_install --enable-engines
contains "a registry without them names the architecture" "$OUT" "This release builds them for x86_64 only, and Docker here runs arm64"
new_install arm-launch repo
upgrade_ready
run_install --upgrade --enable-engines --no-pull
eq "an upgrade on arm64 goes on" "$RC" "0"
contains "with engines off" "$(app_env)" "HARNESS_ENGINE_RUNS=false"
contains "and says why" "$OUT" "this release builds the engine images for x86_64 only"
lacks "and does not send the user to a command that cannot work" "$OUT" "finish with ./install.sh --enable-engines"
contains "nor does the summary at the end" "$OUT" "off (their images need x86_64)"
new_install arm-unverified repo
upgrade_ready
printf 'PIPESHUB_ENGINES=off\nHARNESS_ENGINE_RUNS=false\n' >>"$WORK/.env"
run_install --upgrade --no-pull --print-env-only
eq "a summary before the signature check: exits 0" "$RC" "0"
contains "it says engines are off" "$OUT" "off (./install.sh --enable-engines turns them on)"
lacks "without running the app image" "$(cat "$DOCKER_LOG")" "--entrypoint python"
new_install arm-launch-gvisor repo
upgrade_ready
printf '#!/bin/sh\ncase "$1" in -m) echo aarch64 ;; *) echo Linux ;; esac\n' >"$BIN/uname"
# A sudo that grants the probe and nothing else: gVisor could be installed here, whoever runs the test.
printf '#!/bin/sh\necho "sudo $*" >>"$DOCKER_LOG"\n[ "$*" = "-n true" ]\n' >"$BIN/sudo"
# On a Mac the stat behind that Linux is BSD's, which has no -c: the group of Docker's socket is said here.
printf '#!/bin/sh\n[ "$1 $2" != "-c %%g" ] || { echo 0; exit 0; }\nfor s in /usr/bin/stat /bin/stat; do [ ! -x "$s" ] || exec "$s" "$@"; done\n' >"$BIN/stat"
chmod +x "$BIN/uname" "$BIN/sudo" "$BIN/stat"
RUN_ENV=(DOCKER_ARCH=aarch64 'RUNTIMES_JSON={"runc":{"path":"runc"}}')
run_install --upgrade --enable-engines --no-pull --yes
eq "an upgrade on arm64 without gVisor goes on" "$RC" "0"
contains "without installing it for engines that cannot run" "$OUT" "gVisor not installed (non-interactive)"
lacks "or its packages" "$OUT" "system package manager"
RUN_ENV=(DOCKER_ARCH=aarch64)
(
  eval "$(extract_fn engines_gvisor_request "$INSTALLER")"
  engines_arch_ready() { CHECKED="${1:-image}"; $ARCH_OK; }
  request() { # args: requested arch_ok for_engines [build] -> FLAG_INSTALL_GVISOR ENGINES_HOST_OK
    ENGINES_REQUESTED=$1; ARCH_OK=$2; GVISOR_FOR_ENGINES=$3; FLAG_INSTALL_GVISOR=true; ENGINES_HOST_OK=true
    engines_gvisor_request "${4:-}"
    echo "$FLAG_INSTALL_GVISOR $ENGINES_HOST_OK"
  }
  eq "engines that can run keep their gVisor install" "$(request true true true)" "true true"
  eq "engines that cannot lose it" "$(request true false true)" "false false"
  eq "but not one asked for by itself" "$(request true false false)" "true false"
  eq "a run without engines is left alone" "$(request false false false)" "true true"
  request true true true build >/dev/null; eq "a local build is checked against the checkout" "$CHECKED" "build"
)
new_install arm-claude repo
cc_versions "$CC_NEW"
run_install --add-claude-code
RUN_ENV=()
lacks "Claude Code's image on arm64: refused" "$RC" "0"
contains "saying why" "$OUT" "PipesHub has tested only the x86_64 Claude Code, and Docker here runs arm64"
eq "nothing is built" "$(cat "$BUILD_LOG")" ""
echo "-- and one with arm64 engine images"
arm_release() { # gives the app image and the checkout the allowlist of a release that lists arm64
  allowlist_json | sed -E 's/"kind": "(opencode|codex)"/&, "platforms": {"arm64": {}}/g' \
    | tee "$ROOT/backend/python/harness_engines/allowlist.json" >"$APP_IMAGE_FS/app/python/harness_engines/allowlist.json"
}
new_install arm-native repo
arm_release
RUN_ENV=(DOCKER_ARCH=aarch64)
run_install --enable-engines
eq "engines turn on" "$RC" "0"
eq "and both images are built" "$(sed -E 's/ from .*//' "$BUILD_LOG" | tr '\n' ' ')" "engine-build opencode engine-build codex "
new_install arm-other repo
arm_release
RUN_ENV=(DOCKER_ARCH=riscv64)
run_install --enable-engines
contains "another architecture is still refused" "$OUT" "and Docker here runs riscv64"
eq "with nothing built" "$(cat "$BUILD_LOG")" ""
new_install arm-native-claude repo
arm_release
cc_versions "$CC_NEW"
RUN_ENV=(DOCKER_ARCH=aarch64)
run_install --add-claude-code
RUN_ENV=()
lacks "Claude Code's image on arm64 is still refused" "$RC" "0"
contains "saying why" "$OUT" "PipesHub has tested only the x86_64 Claude Code, and Docker here runs arm64"
eq "with nothing built" "$(cat "$BUILD_LOG")" ""
new_install arm-half repo
arm_release
sed -i.bak 's/"kind": "codex", "platforms": {"arm64": {}}/"kind": "codex"/' "$APP_IMAGE_FS/app/python/harness_engines/allowlist.json"
RUN_ENV=(DOCKER_ARCH=aarch64)
run_install --enable-engines
RUN_ENV=()
contains "a release with one engine for arm64 only is refused" "$OUT" "for x86_64 only, and Docker here runs arm64"

echo "== EN-48 the wizard offers engines only where they can run =="
(
  for fn in engines_build_arch engines_host_reason; do eval "$(extract_fn "$fn" "$INSTALLER")"; done
  env_unquoted() { printf '%s' "${SAVED_WITHOUT_GVISOR:-}"; }
  docker() {
    case "$*" in *Architecture*) echo "$D_ARCH" ;; *OperatingSystem*) echo "$D_OS" ;; *Runtimes*) echo "$D_RUNTIMES" ;; *SecurityOptions*) echo "$D_SECURITY" ;; esac
  }
  unset DOCKER_DEFAULT_PLATFORM PIPESHUB_ENGINES_WITHOUT_GVISOR
  host() { IS_MACOS=false; IS_WINDOWS=false; IS_WSL=false; D_ARCH=x86_64; D_OS="Ubuntu 24.04"; D_RUNTIMES='{"runc":{}}'; D_SECURITY='["name=seccomp"]'; }
  gvisor="they run under gVisor, which needs a Linux server with Docker Engine, not rootless"
  host; eq "an x86_64 Docker Engine without gVisor (the installer offers it)" "$(engines_host_reason)" ""
  D_ARCH=aarch64; eq "an arm64 server" "$(engines_host_reason)" ""
  D_ARCH=riscv64; eq "another architecture" "$(engines_host_reason)" "their images are built for x86_64 and arm64 only, and Docker here runs riscv64"
  eq "unless it builds for amd64" "$(DOCKER_DEFAULT_PLATFORM=linux/amd64 engines_host_reason)" ""
  host; D_ARCH=""; eq "an architecture Docker does not say" "$(engines_host_reason)" ""
  host; D_OS="Docker Desktop"; eq "Docker Desktop" "$(engines_host_reason)" "$gvisor"
  eq "Docker Desktop with the dev setting" "$(PIPESHUB_ENGINES_WITHOUT_GVISOR=true engines_host_reason)" ""
  eq "or with it saved in .env" "$(SAVED_WITHOUT_GVISOR=true engines_host_reason)" ""
  host; D_SECURITY='["name=rootless"]'; eq "rootless Docker" "$(engines_host_reason)" "$gvisor"
  host; IS_WSL=true; eq "WSL" "$(engines_host_reason)" "$gvisor"
  host; IS_MACOS=true; eq "macOS" "$(engines_host_reason)" "$gvisor"
  D_RUNTIMES='{"runc":{},"runsc":{}}'; eq "macOS with a Docker that has gVisor" "$(engines_host_reason)" ""
)
OFFER="Enable coding engines (Codex, OpenCode)?"
RUN_STDIN="$TMP_ROOT/enter"
for _ in $(seq 1 80); do echo; done >"$RUN_STDIN"
NO_RUNSC='RUNTIMES_JSON={"runc":{"path":"runc"}}'
# A fresh interactive wizard on a Mac with memory and cores to spare, Enter at every prompt.
wizard() { # args: extra environment...
  rm -f "$WORK/.env"*
  RUN_ENV=("$NO_RUNSC" DOCKER_ROOT=/nonexistent/docker "$@")
  run_install --print-env-only
  RUN_ENV=()
}
new_install offer repo
printf '#!/bin/sh\ncase "$1" in -m) echo arm64 ;; *) echo Darwin ;; esac\n' >"$BIN/uname"
printf '#!/bin/sh\ncase "$*" in *memsize*) echo 34359738368 ;; *) echo 8 ;; esac\n' >"$BIN/sysctl"
chmod +x "$BIN/uname" "$BIN/sysctl"
wizard DOCKER_ARCH=aarch64
eq "an Apple silicon Mac: the wizard runs to the end" "$RC" "0"
lacks "engines are not offered" "$OUT" "$OFFER"
contains "and it says why" "$OUT" "are not offered on this machine: they run under gVisor"
eq "no engine key is written" "$(grep -cE '^(PIPESHUB_ENGINES|HARNESS_ENGINE_RUNS)=' "$WORK/.env")" "0"
lacks "nor is the command that turns them on" "$OUT" "--enable-engines"
lacks "Docker's folder, inside its VM, is not read as a full disk" "$OUT" "/nonexistent/docker"
wizard DOCKER_ARCH=aarch64 PIPESHUB_ENGINES_WITHOUT_GVISOR=true
contains "with the dev setting: offered, though the app image here is of a release without arm64 engines" "$OUT" "$OFFER"
wizard PIPESHUB_ENGINES_WITHOUT_GVISOR=true
contains "an Intel Mac with the dev setting: offered" "$OUT" "$OFFER"
wizard DOCKER_ARCH=aarch64 PIPESHUB_ENGINES=on
contains "engines asked for in the environment are still asked about" "$OUT" "$OFFER"
RUN_STDIN=""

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

#!/usr/bin/env bash
# ==============================================================================
# Tests for the standalone model server (deployment/model-server) — pure bash, no network; Docker only to render
# the Compose file when it is installed.
#   - install-model-server.sh: mode settings, the key written once at 0600 and never printed, the private-address
#     rule for --bind (public, wildcard, loopback and link-local refused), and the printed URL and next step.
#   - docker-compose.yml: every flag that keeps conversations' caches apart, none that would undo it, images pinned
#     by digest, the port published on the private address only.
#   - scripts/local-ai-model.sh: every model a mode uses has a pinned checksum; an unknown one is refused; runs for
#     one model take turns, and a lock left by a dead run is taken over.
#
# Run: bash deployment/docker-compose/tests/model_server_test.sh
# ==============================================================================
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
SERVER_DIR="$(cd "$COMPOSE_DIR/../model-server" && pwd)"

TMP_ROOT="$(mktemp -d)"
trap 'rm -rf "$TMP_ROOT"' EXIT
PASS_FILE="$TMP_ROOT/.pass"; FAIL_FILE="$TMP_ROOT/.fail"
: >"$PASS_FILE"; : >"$FAIL_FILE"
pass() { printf "  ok   - %s\n" "$1"; echo x >>"$PASS_FILE"; }
fail() { printf "  FAIL - %s\n" "$1"; echo "$1" >>"$FAIL_FILE"; }
check() { # check "desc" actual expected_substring
  if [[ "$2" == *"$3"* ]]; then pass "$1"; else
    fail "$1"; printf "         expected to contain: %s\n         got: %s\n" "$3" "$2"; fi
}
refute() { # refute "desc" actual unexpected_substring
  if [[ "$2" != *"$3"* ]]; then pass "$1"; else fail "$1"; printf "         did not expect: %s\n" "$3"; fi
}

bash -n "$SERVER_DIR/install-model-server.sh" && pass "install-model-server.sh parses" || fail "install-model-server.sh parses"

# A copy of the package beside a copy of the download script, as a checkout has them.
copy() {
  local work="$TMP_ROOT/$1"
  mkdir -p "$work/model-server" "$work/docker-compose/scripts"
  cp "$SERVER_DIR/install-model-server.sh" "$SERVER_DIR/docker-compose.yml" "$work/model-server/"
  cp "$COMPOSE_DIR/scripts/local-ai-model.sh" "$work/docker-compose/scripts/"
  echo "$work/model-server"
}

# A getent stand-in for the key-group check, in DIR: group GID is NAME with MEMBERS, and the accounts are this user
# (primary group: the installer's) plus OTHERS (a passwd line).
group_shim() { # dir name members [others]
  local real; real="$(command -v getent 2>/dev/null || echo /usr/bin/getent)"
  mkdir -p "$1"
  cat >"$1/getent" <<EOF
#!/bin/sh
case "\$1" in
  group) echo "$2:x:\$2:$3" ;;
  passwd) echo "$(id -un):x:$(id -u):$(id -g)::/home/me:/bin/sh"; [ -z "${4:-}" ] || echo "${4:-}" ;;
  *) exec "$real" "\$@" ;;
esac
EOF
  chmod +x "$1/getent"
}
# The installer's group is its own in the runs below (as on most Linux hosts), so the key may be group-readable.
group_shim "$TMP_ROOT/own-group" "$(id -un)" ""
PATH="$TMP_ROOT/own-group:$PATH"

# --mode cpu on a private address: settings, key, output.
(
  dir="$(copy cpu)"
  out="$(bash "$dir/install-model-server.sh" --mode cpu --bind 10.0.0.5 --print-env-only 2>&1)" \
    && pass "--mode cpu --bind 10.0.0.5 exits 0" || fail "--mode cpu --bind 10.0.0.5 exits 0"
  env_text="$(cat "$dir/.env")"
  check "cpu runs the cpu profile" "$env_text" "COMPOSE_PROFILES=cpu"
  check "cpu serves Gemma 4 E4B Q4_0" "$env_text" "MODEL_FILE=gemma-4-E4B_q4_0-it.gguf"
  check "cpu has two slots" "$env_text" "SLOTS=2"
  check "cpu has 8K per slot" "$env_text" "CTX=16384"
  refute "thinking is not a setting (the Compose file keeps it off)" "$env_text" "REASONING="
  check "the bind address is written" "$env_text" "BIND_ADDRESS=10.0.0.5"
  key="$(cat "$dir/secrets/api-key")"
  [[ ${#key} -ge 32 ]] && pass "a key is generated" || fail "a key is generated"
  mode="$(stat -c %a "$dir/secrets/api-key" 2>/dev/null || stat -f %Lp "$dir/secrets/api-key")"
  # Not as root only: as root the key goes to the server's user, 0600 (tested with a stand-in root identity below).
  if [[ "$(id -u)" == 0 ]]; then
    pass "the key file's mode and group when not installed as root (skipped: these tests run as root)"
  else
    check "the key file is the installer's, readable by its group (0640) when not installed as root" "$mode" "640"
    check "the server reads it with the installer's group" "$env_text" "MODEL_SERVER_GID=$(id -g)"
  fi
  refute "the server's user is not the installer's" "$env_text" "MODEL_SERVER_UID="
  env_mode="$(stat -c %a "$dir/.env" 2>/dev/null || stat -f %Lp "$dir/.env")"
  check ".env is 0600" "$env_mode" "600"
  check "the URL is printed" "$out" "http://10.0.0.5:8080/v1"
  check "where the key is is printed" "$out" "$dir/secrets/api-key"
  check "the PipesHub-host command is printed" "$out" "./install.sh --ai-mode cpu --model-url http://10.0.0.5:8080/v1"
  refute "the key itself is never printed" "$out" "$key"
  bash "$dir/install-model-server.sh" --mode cpu --bind 10.0.0.5 --print-env-only >/dev/null 2>&1
  [[ "$(cat "$dir/secrets/api-key")" == "$key" ]] && pass "a second run keeps the key" || fail "a second run keeps the key"
)

# model-server/ copied out of the checkout: the missing download script is named before anything is written.
(
  work="$TMP_ROOT/alone/model-server"; mkdir -p "$work"
  cp "$SERVER_DIR/install-model-server.sh" "$SERVER_DIR/docker-compose.yml" "$work/"
  out="$(bash "$work/install-model-server.sh" --mode cpu --bind 10.0.0.5 2>&1)" \
    && fail "a package without the download script stops" || pass "a package without the download script stops"
  check "naming the script it needs" "$out" "deployment/docker-compose/scripts/local-ai-model.sh"
  [[ ! -e "$work/.env" && ! -e "$work/secrets/api-key" ]] && pass "before it writes .env or a key" \
    || fail "before it writes .env or a key"
)

# As root: the key file goes to the server's own user (10001), 0600. Shims stand in for `id` and `chown`.
(
  dir="$(copy root)"
  mkdir -p "$TMP_ROOT/root-bin"
  printf '#!/bin/sh\ncase "$1" in -u|-g) echo 0 ;; *) exec /usr/bin/id "$@" ;; esac\n' >"$TMP_ROOT/root-bin/id"
  printf '#!/bin/sh\necho "chown $*" >> "%s/chown.log"\n' "$TMP_ROOT" >"$TMP_ROOT/root-bin/chown"
  chmod +x "$TMP_ROOT/root-bin/id" "$TMP_ROOT/root-bin/chown"
  PATH="$TMP_ROOT/root-bin:$PATH" bash "$dir/install-model-server.sh" --mode cpu --bind 10.0.0.5 --print-env-only >/dev/null 2>&1
  check "as root the key file goes to the server's own user" "$(cat "$TMP_ROOT/chown.log" 2>/dev/null)" "chown 10001:10001 "
  mode="$(stat -c %a "$dir/secrets/api-key" 2>/dev/null || stat -f %Lp "$dir/secrets/api-key")"
  check "as root the key file is 0600" "$mode" "600"
  check "as root the server runs with its own group" "$(cat "$dir/.env")" "MODEL_SERVER_GID=10001"
)

# GPU modes.
(
  dir="$(copy gpu)"
  bash "$dir/install-model-server.sh" --mode gpu_small --bind 192.168.1.20 --port 9090 --print-env-only >/dev/null 2>&1 \
    && pass "--mode gpu_small exits 0" || fail "--mode gpu_small exits 0"
  env_text="$(cat "$dir/.env")"
  check "gpu_small runs the gpu profile" "$env_text" "COMPOSE_PROFILES=gpu"
  check "gpu_small serves Gemma 4 26B-A4B Q4_0" "$env_text" "MODEL_FILE=gemma-4-26B_q4_0-it.gguf"
  check "gpu_small has 16K per slot" "$env_text" "$(printf 'SLOTS=4\nCTX=65536')"
  check "the port is written" "$env_text" "PORT=9090"
  bash "$dir/install-model-server.sh" --mode gpu_large --bind fd00::5 --print-env-only >/dev/null 2>&1 \
    && pass "--mode gpu_large on a unique-local IPv6 exits 0" || fail "--mode gpu_large on a unique-local IPv6 exits 0"
  check "gpu_large has 32K per slot" "$(cat "$dir/.env")" "$(printf 'SLOTS=8\nCTX=262144')"
)

# The bind address must be private.
(
  dir="$(copy bind)"
  for addr in 8.8.8.8 0.0.0.0 127.0.0.1 169.254.169.254 172.32.0.1 100.128.0.1 10.0.0.256 2001:db8::1 ::; do
    out="$(bash "$dir/install-model-server.sh" --mode cpu --bind "$addr" --print-env-only 2>&1)" \
      && fail "--bind $addr is refused" || check "--bind $addr is refused" "$out" "refusing to bind to ${addr}"
  done
  [[ ! -f "$dir/.env" ]] && pass "a refused bind writes nothing" || fail "a refused bind writes nothing"
  for addr in 172.16.0.1 172.31.255.254 100.64.0.1 192.168.0.1; do
    bash "$dir/install-model-server.sh" --mode cpu --bind "$addr" --print-env-only >/dev/null 2>&1 \
      && pass "--bind $addr is accepted" || fail "--bind $addr is accepted"
  done
  out="$(bash "$dir/install-model-server.sh" --mode turbo --bind 10.0.0.5 --print-env-only 2>&1)"
  check "an unknown mode is refused" "$out" "--mode must be cpu, gpu_small or gpu_large"
  out="$(bash "$dir/install-model-server.sh" --bind 10.0.0.5 --print-env-only 2>&1)"
  check "the mode is required" "$out" "--mode is required"
)

# Octal or leading-zero numbers, IPv6 that merely starts with fc or fd, mapped, compatible, link-local, zoned and
# metadata addresses are refused; any address in fc00::/7 is accepted.
(
  dir="$(copy bind-strict)"
  for addr in 010.0.0.1 0172.016.0.1 10.0.0.01 10.1.1 0x0a000001 fc::1 fd:: fc0::1 fe80::1 fe80::1%eth0 ::1 ::a00:1 \
              ::ffff:8.8.8.8 fd00:ec2::254 100.100.100.200 "10.0.0.1 " " 10.0.0.1"; do
    out="$(bash "$dir/install-model-server.sh" --mode cpu --bind "$addr" --print-env-only 2>&1)" \
      && fail "--bind '$addr' is refused" || check "--bind '$addr' is refused" "$out" "refusing to bind to"
  done
  for addr in fc00::1 fdff:ffff::1 fd12:3456::1; do
    bash "$dir/install-model-server.sh" --mode cpu --bind "$addr" --print-env-only >/dev/null 2>&1 \
      && pass "--bind $addr is accepted" || fail "--bind $addr is accepted"
  done
)

# Not as root, the key file is readable by the server's group. Only a group no one else is in may read it: a shared
# or common group, or one this user is not in, is refused before the key is written, with the two ways out. Root is
# never asked about a group: skipped as root.
(
  [[ "$(id -u)" != 0 ]] || { pass "the key group's checks when not installed as root (skipped: these tests run as root)"; exit 0; }
  for c in "a primary group with other members|devs|$(id -un),alice|" \
           "a primary group another account also has|devs||carol:x:4242:$(id -g)::/home/carol:/bin/sh" \
           "a common primary group (users)|users||" "a common primary group (staff)|staff||"; do
    IFS='|' read -r desc name members others <<<"$c"
    dir="$(copy "group-$RANDOM")"
    group_shim "$dir/bin" "$name" "$members" "$others"
    out="$(PATH="$dir/bin:$PATH" bash "$dir/install-model-server.sh" --mode cpu --bind 10.0.0.5 --print-env-only 2>&1)" \
      && fail "$desc is refused" || check "$desc is refused" "$out" "Re-run with sudo"
    check "$desc: the refusal names MODEL_SERVER_GID" "$out" "MODEL_SERVER_GID"
    [[ ! -e "$dir/secrets/api-key" && ! -e "$dir/.env" ]] && pass "$desc: nothing is written" || fail "$desc: nothing is written"
  done
  # The group is found and only this user is in it, but the accounts cannot be listed: refused, as unchecked.
  dir="$(copy group-no-passwd)"; mkdir -p "$dir/bin"
  printf '#!/bin/sh\ncase "$1" in group) echo "mine:x:$2:" ;; *) exit 2 ;; esac\n' >"$dir/bin/getent"; chmod +x "$dir/bin/getent"
  out="$(PATH="$dir/bin:$PATH" bash "$dir/install-model-server.sh" --mode cpu --bind 10.0.0.5 --print-env-only 2>&1)" \
    && fail "a group whose accounts cannot be listed is refused" \
    || check "a group whose accounts cannot be listed is refused" "$out" "Re-run with sudo"
  [[ ! -e "$dir/secrets/api-key" ]] && pass "and no key is written" || fail "and no key is written"
  dir="$(copy group-not-mine)"
  out="$(MODEL_SERVER_GID=4242 bash "$dir/install-model-server.sh" --mode cpu --bind 10.0.0.5 --print-env-only 2>&1)" \
    && fail "a MODEL_SERVER_GID this user is not in is refused" || check "a MODEL_SERVER_GID this user is not in is refused" "$out" "MODEL_SERVER_GID"
  dir="$(copy group-mine)"
  MODEL_SERVER_GID="$(id -g)" bash "$dir/install-model-server.sh" --mode cpu --bind 10.0.0.5 --print-env-only >/dev/null 2>&1 \
    && pass "a MODEL_SERVER_GID only this user is in is accepted" || fail "a MODEL_SERVER_GID only this user is in is accepted"
  check "the server runs with that group" "$(cat "$dir/.env" 2>/dev/null)" "MODEL_SERVER_GID=$(id -g)"
)

# A full run, with stand-ins for the download, Docker (it records each call) and the health check.
(
  dir="$(copy run)"; bin="$TMP_ROOT/run-bin"; mkdir -p "$bin"
  printf '#!/bin/sh\n[ -z "$FAIL_DOWNLOAD" ] || exit 1\nmkdir -p "$1" && echo weights >"$1/$2"\n' \
    >"$dir/../docker-compose/scripts/local-ai-model.sh"
  printf '#!/bin/sh\necho "$*" >>"%s/docker.log"\necho "$BIND_ADDRESS $PORT $COMPOSE_PROFILES $MODELS_DIR" >>"%s/docker.env"\ncase "$*" in *" up "*) [ -z "$FAIL_UP" ] || exit 1 ;; *" port "*) [ -z "$PORT_OUT" ] || echo "$PORT_OUT" ;; esac\n' "$dir" "$dir" >"$bin/docker"
  printf '#!/bin/sh\necho "$*" >>"%s/curl.log"\n' "$dir" >"$bin/curl"
  chmod +x "$dir/../docker-compose/scripts/local-ai-model.sh" "$bin/docker" "$bin/curl"
  # The caller's umask is the strictest: the server's own user (10001) must still read the model.
  umask 077
  run() { : >"$dir/docker.log"; PATH="$bin:$PATH" bash "$dir/install-model-server.sh" --mode "$1" --bind 10.0.0.5 >/dev/null 2>&1; }
  run cpu && pass "a full --mode cpu run exits 0" || fail "a full --mode cpu run exits 0"
  perms="$(stat -c %a "$dir/models" "$dir/models/gemma-4-E4B_q4_0-it.gguf" 2>/dev/null \
    || stat -f %Lp "$dir/models" "$dir/models/gemma-4-E4B_q4_0-it.gguf")"
  [[ "$perms" == $'755\n644' ]] && pass "the model and its directory are readable by the server's user" \
    || fail "the model and its directory are readable by the server's user (got ${perms//$'\n'/ })"
  check ".env stays 0600" "$(stat -c %a "$dir/.env" 2>/dev/null || stat -f %Lp "$dir/.env")" "600"
  want=640; [[ "$(id -u)" == 0 ]] && want=600
  check "the key stays private" "$(stat -c %a "$dir/secrets/api-key" 2>/dev/null || stat -f %Lp "$dir/secrets/api-key")" "$want"
  # Compose does not recreate a container for a changed secret file, and llama.cpp reads the key once: a new key
  # takes a new container. The other mode's server holds the same port: it is removed first.
  log="$(cat "$dir/docker.log")"
  check "a new key recreates the server" "$log" "compose up -d --force-recreate"
  check "the gpu server is removed before the cpu one starts" "$(head -1 <<<"$log")" "compose --profile gpu rm -f -s llama-gpu"
  run cpu; log="$(cat "$dir/docker.log")"
  check "a re-run starts the server" "$log" "compose up -d"
  refute "a re-run that keeps the key does not recreate the server" "$log" "--force-recreate"
  run gpu_small; log="$(cat "$dir/docker.log")"
  check "switching to gpu removes the cpu server first" "$(head -1 <<<"$log")" "compose --profile cpu rm -f -s llama-cpu"
  check "then starts the gpu one" "$(sed -n 2p <<<"$log")" "compose up -d"
  rm "$dir/secrets/api-key"; run gpu_small
  check "rotating the key (README) recreates the server" "$(cat "$dir/docker.log")" "compose up -d --force-recreate"
  # A rotation whose run stops before the server starts (download or Compose failed) still recreates it next time,
  # until a server has started with the new key.
  rm "$dir/secrets/api-key"
  FAIL_DOWNLOAD=1 run gpu_small && fail "a rotation whose download fails exits non-zero" || pass "a rotation whose download fails exits non-zero"
  FAIL_UP=1 run gpu_small && fail "a rotation whose docker compose up fails exits non-zero" || pass "a rotation whose docker compose up fails exits non-zero"
  run gpu_small
  check "the next run after a failed rotation recreates the server" "$(cat "$dir/docker.log")" "compose up -d --force-recreate"
  run gpu_small
  refute "once the new key is applied, a re-run does not recreate the server" "$(cat "$dir/docker.log")" "--force-recreate"
  # Compose takes a variable from the shell before .env: the checked settings are passed to every call, and up starts
  # the selected service only.
  : >"$dir/docker.env"
  BIND_ADDRESS=0.0.0.0 PORT=80 COMPOSE_PROFILES=gpu MODELS_DIR=/elsewhere run cpu
  [[ "$(sort -u "$dir/docker.env")" == "10.0.0.5 8080 cpu ./models" ]] \
    && pass "an exported BIND_ADDRESS, PORT, COMPOSE_PROFILES or MODELS_DIR does not reach Compose" \
    || fail "an exported BIND_ADDRESS, PORT, COMPOSE_PROFILES or MODELS_DIR does not reach Compose (got $(sort -u "$dir/docker.env" | tr '\n' '|'))"
  check "up starts the selected service" "$(grep ' up ' "$dir/docker.log")" "up -d llama-cpu"
  # The readiness probe goes where Compose published the server: 127.0.0.1 behind a TLS proxy (README), an IPv6
  # address in brackets, and the configured address when Compose names none.
  for c in "127.0.0.1:8080|http://127.0.0.1:8080/health" "[fd00::5]:9090|http://[fd00::5]:9090/health" \
           "fd00::5:9090|http://[fd00::5]:9090/health" "|http://10.0.0.5:8080/health"; do
    : >"$dir/curl.log"; PORT_OUT="${c%%|*}" run cpu
    check "the health check for a server published on '${c%%|*}' asks ${c#*|}" "$(cat "$dir/curl.log")" "${c#*|}"
  done
  check "the published address is asked of the selected service" "$(cat "$dir/docker.log")" "compose port llama-cpu 8080"
  # A relative --models-dir is a directory beside the package for both the download and the Compose mount.
  : >"$dir/docker.log"
  PATH="$bin:$PATH" bash "$dir/install-model-server.sh" --mode cpu --bind 10.0.0.5 --models-dir weights >/dev/null 2>&1
  check "a relative --models-dir is written as a path" "$(cat "$dir/.env")" "MODELS_DIR=./weights"
  [[ -f "$dir/weights/gemma-4-E4B_q4_0-it.gguf" ]] && pass "and the model is downloaded there" || fail "and the model is downloaded there"
  # Compose would expand $MODEL in .env and mount another directory: refused before anything is written.
  compose_log="$dir/docker.log"; : >"$compose_log"
  dir="$(copy literal-dir)"
  out="$(PATH="$bin:$PATH" bash "$dir/install-model-server.sh" --mode cpu --bind 10.0.0.5 --models-dir '/srv/$MODEL/weights' 2>&1)" \
    && fail "a --models-dir .env cannot hold is refused" || pass "a --models-dir .env cannot hold is refused"
  check "naming the value" "$out" 'refusing --models-dir /srv/$MODEL/weights'
  [[ ! -e "$dir/.env" && ! -e "$dir/secrets" ]] && pass "before .env or the key is written" \
    || fail "before .env or the key is written"
  [[ ! -s "$compose_log" ]] && pass "and Compose never runs" || fail "and Compose never runs"
)

# A re-run keeps the saved address, port, models directory and the settings the installer does not write; --mode
# writes its own again. Explicit arguments still win. Saved values are read as data, never run.
(
  dir="$(copy rerun)"
  bash "$dir/install-model-server.sh" --mode cpu --bind 10.0.0.6 --port 9090 --models-dir /srv/models --print-env-only >/dev/null 2>&1
  printf 'MEMORY_LIMIT=40G\nCOMPOSE_PROJECT_NAME=llm\nEXTRA=$(touch %s/ran)\n' "$dir" >>"$dir/.env"
  rm "$dir/secrets/api-key"
  bash "$dir/install-model-server.sh" --mode gpu_small --print-env-only >/dev/null 2>&1 \
    && pass "a rotation with only --mode exits 0" || fail "a rotation with only --mode exits 0"
  env_text="$(cat "$dir/.env")"
  for want in BIND_ADDRESS=10.0.0.6 PORT=9090 MODELS_DIR=/srv/models MEMORY_LIMIT=40G COMPOSE_PROJECT_NAME=llm \
              COMPOSE_PROFILES=gpu SLOTS=4; do
    check "a rotation keeps or sets $want" "$env_text" "$want"
  done
  [[ "$(grep -c '^PORT=' "$dir/.env")" == 1 ]] && pass "each setting is written once" || fail "each setting is written once"
  [[ ! -e "$dir/ran" ]] && pass "saved settings are not run" || fail "saved settings are not run"
  bash "$dir/install-model-server.sh" --mode cpu --port 7070 --print-env-only >/dev/null 2>&1
  check "an explicit --port replaces the saved one" "$(cat "$dir/.env")" "PORT=7070"
)

# A models directory .env cannot hold as written (Compose would expand $ or cut at a blank) is refused before anything
# is written; ordinary paths are kept.
(
  dir="$(copy models-dir)"
  for d in '/srv/$MODEL/weights' '/srv/my models' "/srv/it's" '/srv/a#b' '/srv/"q"'; do
    out="$(bash "$dir/install-model-server.sh" --mode cpu --bind 10.0.0.5 --models-dir "$d" --print-env-only 2>&1)" \
      && fail "--models-dir '$d' is refused" || check "--models-dir '$d' is refused" "$out" "cannot be saved in .env as written"
  done
  [[ ! -e "$dir/.env" && ! -e "$dir/secrets/api-key" ]] && pass "a refused models directory writes nothing" \
    || fail "a refused models directory writes nothing"
  for d in /srv/models-1/q4_0 ../shared/models weights; do
    bash "$dir/install-model-server.sh" --mode cpu --bind 10.0.0.5 --models-dir "$d" --print-env-only >/dev/null 2>&1 \
      && pass "--models-dir $d is accepted" || fail "--models-dir $d is accepted"
  done
)

# The two installers share the private-address rule, the key-group rule and the .env value rule word for word.
(
  for name in 'env_value_storable() ' 'ENV_STORABLE_HINT='; do
    a="$(grep -F "$name" "$SERVER_DIR/install-model-server.sh" | grep -v '^ ')"
    b="$(grep -F "$name" "$COMPOSE_DIR/install.sh" | grep -v '^ ')"
    [[ -n "$a" && "$a" == "$b" ]] && pass "${name%%[(=]*} is the same in both installers" || fail "${name%%[(=]*} is the same in both installers"
  done
  extract_fn() { awk -v fn="$1" '$0 ~ "^"fn"\\(\\) \\{"{g=1} g{print} g&&/^\}/{exit}' "$2"; }
  for fn in private_model_address group_is_only_mine; do
    a="$(extract_fn "$fn" "$SERVER_DIR/install-model-server.sh")"; b="$(extract_fn "$fn" "$COMPOSE_DIR/install.sh")"
    [[ -n "$a" && "$a" == "$b" ]] && pass "$fn is the same in both installers" || fail "$fn is the same in both installers"
  done
)

# The Compose file.
(
  file="$(cat "$SERVER_DIR/docker-compose.yml")"
  check "the cpu image is pinned by digest" "$file" "ghcr.io/ggml-org/llama.cpp@sha256:7749304db2a3d77d469eaebd7c7d094a54e132ad3e060955531bca4cdcba0373"
  check "the gpu image is pinned by digest" "$file" "ghcr.io/ggml-org/llama.cpp@sha256:748b8561f64c23e7314af553d51d072831822e4856c75abac3647e5988fdb366"
  check "the server runs as its own user" "$file" 'user: "10001:${MODEL_SERVER_GID:-10001}"'
  if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
    dir="$(copy compose)"
    bash "$dir/install-model-server.sh" --mode cpu --bind 10.0.0.5 --print-env-only >/dev/null 2>&1
    for profile in cpu gpu; do
      json="$(cd "$dir" && COMPOSE_PROFILES=$profile docker compose config --format json 2>/dev/null)"
      svc="llama-$profile"
      cmd="$(printf '%s' "$json" | python3 -c 'import json,sys; s=json.load(sys.stdin)["services"][sys.argv[1]]; print(" ".join(s.get("entrypoint") or []), " ".join(s["command"]))' "$svc")"
      for flag in "--no-kv-unified" "--cache-reuse 0" "--cache-ram 0" "--no-cache-idle-slots" "--no-slots" \
                  "--api-key-file /run/secrets/api_key" "-lm none" "-np 2" "-c 16384" "--reasoning off" \
                  "--reasoning-format deepseek"; do
        check "$svc runs with $flag" "$cmd" "$flag"
      done
      for flag in "--slot-save-path" "--props" " -lv" "--swa-full" "--cache-type-k" "-ctk" "--mlock"; do
        refute "$svc runs without $flag" "$cmd" "$flag"
      done
      ports="$(printf '%s' "$json" | python3 -c 'import json,sys; s=json.load(sys.stdin)["services"][sys.argv[1]]; print([(p.get("host_ip"), p.get("published")) for p in s["ports"]])' "$svc")"
      check "$svc publishes its port on the private address only" "$ports" "[('10.0.0.5', '8080')]"
      swap="$(printf '%s' "$json" | python3 -c 'import json,sys; s=json.load(sys.stdin)["services"][sys.argv[1]]; print(s.get("memswap_limit"), s["deploy"]["resources"]["limits"]["memory"])' "$svc")"
      read -r memswap memory <<<"$swap"
      [[ "$memswap" != None && "$memswap" == "$memory" ]] && pass "$svc gets no swap (memswap_limit equals its memory limit)" \
        || fail "$svc gets no swap (memswap_limit equals its memory limit; got $swap)"
      health="$(printf '%s' "$json" | python3 -c 'import json,sys; print(json.load(sys.stdin)["services"][sys.argv[1]]["healthcheck"]["test"])' "$svc")"
      check "$svc has a health check" "$health" "/health"
    done
    dir2="$(copy compose-weights)"
    bash "$dir2/install-model-server.sh" --mode cpu --bind 10.0.0.5 --models-dir weights --print-env-only >/dev/null 2>&1
    vol="$(cd "$dir2" && docker compose config --format json 2>&1 | python3 -c 'import json,sys; v=json.load(sys.stdin)["services"]["llama-cpu"]["volumes"][0]; print(v["type"], v["source"])' 2>&1)"
    check "a relative --models-dir is mounted as that directory" "$vol" "bind $dir2/weights"
    check "the gpu service puts every layer on the GPU" \
      "$(cd "$dir" && COMPOSE_PROFILES=gpu docker compose config 2>/dev/null)" "-ngl"
    out="$(cd "$TMP_ROOT" && mkdir -p bare && cp "$SERVER_DIR/docker-compose.yml" bare/ && cd bare && mkdir -p secrets && : > secrets/api-key \
      && COMPOSE_PROFILES=cpu MODEL_FILE=m docker compose config 2>&1)"
    check "without the installer's .env Compose refuses to run" "$out" "BIND_ADDRESS is not set"
  else
    pass "the rendered Compose file (skipped: no docker compose here)"
  fi
)

# Every model a mode serves has a pinned checksum.
(
  script="$(cat "$COMPOSE_DIR/scripts/local-ai-model.sh")"
  for model in $(sed -n 's/.*\(gemma-4-[A-Za-z0-9_-]*\.gguf\).*/\1/p' "$SERVER_DIR/install-model-server.sh" | sort -u); do
    block="$(printf '%s\n' "$script" | sed -n "/^  ${model})/,/;;/p")"
    [[ "$block" =~ MODEL_SHA256=\"[0-9a-f]{64}\" ]] && pass "$model has a pinned sha256" || fail "$model has a pinned sha256"
  done
  out="$(bash "$COMPOSE_DIR/scripts/local-ai-model.sh" "$TMP_ROOT/models" some-other.gguf 2>&1)"
  check "an unknown model is refused" "$out" "no pinned checksum"
)

# Weights copied in by hand (an air-gapped host) as 0600 in a 0700 directory: the server runs as its own user (10001)
# and could not read them. A verified file is made readable; one whose mode cannot be changed is refused, not served.
(
  script="$COMPOSE_DIR/scripts/local-ai-model.sh"
  pinned="$(sed -n 's/.*MODEL_SHA256="\([0-9a-f]\{64\}\)".*/\1/p' "$script" | sed -n 1p)"
  bin="$TMP_ROOT/staged-bin"; mkdir -p "$bin"
  printf '#!/bin/sh\necho "%s  $1"\n' "$pinned" >"$bin/sha256sum"; chmod +x "$bin/sha256sum"
  stage() { mkdir -p "$1"; : >"$1/gemma-4-E4B_q4_0-it.gguf"; chmod 600 "$1/gemma-4-E4B_q4_0-it.gguf"; chmod 700 "$1"; }
  models="$TMP_ROOT/staged"; stage "$models"
  out="$(PATH="$bin:$PATH" bash "$script" "$models" 2>&1)" && pass "staged weights are accepted" || fail "staged weights are accepted: $out"
  check "and verified" "$out" "is present and verified"
  [[ -n "$(find "$models/gemma-4-E4B_q4_0-it.gguf" -perm -004)" ]] && pass "the file is readable by the server's user" \
    || fail "the file is readable by the server's user"
  [[ -n "$(find "$models" -maxdepth 0 -perm -001)" ]] && pass "the directory is enterable by the server's user" \
    || fail "the directory is enterable by the server's user"
  # As a file another account owns: chmod fails, and nothing is reported ready.
  printf '#!/bin/sh\nexit 1\n' >"$bin/chmod"; chmod +x "$bin/chmod"
  models="$TMP_ROOT/staged-foreign"; stage "$models"
  out="$(PATH="$bin:$PATH" bash "$script" "$models" 2>&1)" && fail "weights the server cannot read are refused" \
    || pass "weights the server cannot read are refused"
  check "with the commands that fix it" "$out" "chmod a+r"
  refute "and never as verified" "$out" "present and verified"
  rm -f "$bin/chmod"; chmod 700 "$models"
)

# Two runs for one model at once: one downloads, the other waits and finds the verified file. A lock left by a run
# that died is taken over, and the interrupted download resumes.
(
  script="$COMPOSE_DIR/scripts/local-ai-model.sh"
  pinned="$(sed -n 's/.*MODEL_SHA256="\([0-9a-f]\{64\}\)".*/\1/p' "$script" | sed -n 1p)"
  bin="$TMP_ROOT/race-bin"; mkdir -p "$bin"
  printf '#!/bin/sh\nif [ "$(cat "$1")" = whole-weights ]; then echo "%s  $1"; else echo "0  $1"; fi\n' "$pinned" >"$bin/sha256sum"
  # Writes the weights in two parts with a pause between, as a long download does, and logs each call.
  cat >"$bin/curl" <<'CURL'
#!/bin/sh
out=""; prev=""
for a in "$@"; do [ "$prev" = "-o" ] && out="$a"; prev="$a"; done
echo "curl $out" >>"$CURL_LOG"
printf whole- >"$out"; sleep 2; printf weights >>"$out"
CURL
  chmod +x "$bin/sha256sum" "$bin/curl"
  models="$TMP_ROOT/race"; export CURL_LOG="$TMP_ROOT/race-curl.log"; : >"$CURL_LOG"
  PATH="$bin:$PATH" bash "$script" "$models" >"$TMP_ROOT/race-a.out" 2>&1 & a=$!
  sleep 0.5
  PATH="$bin:$PATH" bash "$script" "$models" >"$TMP_ROOT/race-b.out" 2>&1 & b=$!
  wait "$a" && pass "the first run succeeds" || fail "the first run succeeds: $(cat "$TMP_ROOT/race-a.out")"
  wait "$b" && pass "the second run succeeds" || fail "the second run succeeds: $(cat "$TMP_ROOT/race-b.out")"
  calls="$(wc -l <"$CURL_LOG" | tr -d ' ')"
  [[ "$calls" == 1 ]] && pass "the model is downloaded once" || fail "the model is downloaded once (got $calls)"
  check "the second run waits, then finds the verified file" "$(cat "$TMP_ROOT/race-b.out")" "is present and verified"
  [[ "$(cat "$models/gemma-4-E4B_q4_0-it.gguf" 2>/dev/null)" == whole-weights ]] && pass "the published weights are whole" \
    || fail "the published weights are whole"
  [[ ! -e "$models/gemma-4-E4B_q4_0-it.gguf.lock" ]] && pass "the lock is released" || fail "the lock is released"

  models="$TMP_ROOT/stale"; mkdir -p "$models/gemma-4-E4B_q4_0-it.gguf.lock"
  sh -c 'exit 0' & dead=$!; wait "$dead"
  echo "$dead" >"$models/gemma-4-E4B_q4_0-it.gguf.lock/pid"
  : >"$CURL_LOG"
  out="$(PATH="$bin:$PATH" bash "$script" "$models" 2>&1)" && pass "a lock left by a dead run is taken over" \
    || fail "a lock left by a dead run is taken over: $out"
  check "and the download runs" "$(cat "$CURL_LOG")" "gemma-4-E4B_q4_0-it.gguf.partial"
)

PASS="$(wc -l <"$PASS_FILE" | tr -d ' ')"
FAIL="$(wc -l <"$FAIL_FILE" | tr -d ' ')"
printf "Results: %s passed, %s failed\n" "$PASS" "$FAIL"
if [[ "$FAIL" -ne 0 ]]; then
  echo "Failed checks:"; sed 's/^/  - /' "$FAIL_FILE"
fi
[[ "$FAIL" -eq 0 ]]

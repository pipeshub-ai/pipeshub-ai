#!/usr/bin/env bash
# ==============================================================================
# D1: the installer's code-execution decisions -- pure bash, no Docker, no
# network, no root. The real functions are extracted from install.sh and run
# against stubbed commands on PATH.
#
#   IN-1  sandbox_plan: what a run does for each deploy type and SANDBOX_MODE
#   IN-2  derive_compose_profiles pairs the sandbox profile with the mode
#   IN-3  gvisor_plan: install only on a Linux Docker Engine it can administer
#   IN-4  install_gvisor: verified download, install, register with
#         --oci-seccomp, reload; a bad checksum installs nothing; ensure_gvisor is
#         a no-op once runsc is listed with its syscall filter
#   IN-4b runsc registered without --oci-seccomp: read as Go reads the flag, and
#         re-registered with it (its other arguments kept) only on an explicit yes
#   IN-4c a registered runsc older than GVISOR_MIN_RELEASE: the installer's own
#         is upgraded in place (registration unchanged); another is warned about
#   IN-4d the gVisor release floor (generated from policy/release.json): the
#         escape chain's releases, older ones and an unknown one refuse coding
#         engines (not a warning); the override and engines off go on; the
#         daemon's release is recorded in .env for the broker, whenever runsc
#         is registered (also under --skip-gvisor) and cleared once it is gone;
#         a refusal comes before the Qdrant walk stops anything
#   IN-5  migrate_sandbox_to_broker: switch once the broker is healthy, else
#         keep the socket through the legacy overlay; after the switch no
#         legacy proxy container keeps the socket (SOCKPROXY-1)
#   IN-6  the wizard writes SANDBOX_MODE (broker; blank for eval)
#   IN-7  static: syntax, shellcheck on the D1 functions when available
#
# Run: bash deployment/docker-compose/tests/sandbox_plane_test.sh
# ==============================================================================
# The extracted functions read globals this file sets inside ( ) groups and
# stubs they call indirectly; expected strings are literal installer text.
# shellcheck disable=SC2015,SC2016,SC2030,SC2031,SC2034,SC2317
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
    fail "$1"; printf "         expected to contain: %s\n" "$3"; fi
}

extract_fn() { awk -v fn="$1" '$0 ~ "^"fn"\\(\\) \\{"{g=1} g{print} g&&/^\}/{exit}' "$2"; }
D1_FUNCTIONS=(sandbox_plan sync_docker_proxy_app_token service_health wait_service_healthy
  remove_legacy_socket_proxies migrate_sandbox_to_broker gvisor_arch runsc_runtime_args runsc_runtime_path runsc_filters_syscalls
  gvisor_plan gvisor_sha512 runsc_release gvisor_release_normal gvisor_release_key gvisor_release_verdict
  gvisor_release_problem download_gvisor fetch_gvisor install_gvisor refresh_gvisor record_gvisor_release persist_gvisor_release gvisor_engines_gate
  refuse_gvisor_engines engines_env_get harden_gvisor
  gvisor_choice gvisor_privilege gvisor_upgrades_in_place preflight_gvisor_engines
  ensure_gvisor engines_wanted sandbox_isolation_label prepare_sandbox_plane)
for fn in "${D1_FUNCTIONS[@]}" opt_in_profiles derive_compose_profiles env_copy_left restrict_env_file write_env_file persist_env_var env_assignments get_existing_val _unquote env_unquoted gen_secret; do
  body="$(extract_fn "$fn" "$INSTALLER")"
  if [[ -z "$body" ]]; then fail "install.sh defines $fn"; continue; fi
  eval "$body"
done

# The runtime arguments the installer registers runsc with, as install.sh sets them.
eval "$(grep '^GVISOR_RUNTIME_ARGS=' "$INSTALLER")"
# The release floor: the block generate.sh writes from policy/release.json.
eval "$(sed -n '/^# >>> generated from contracts\/harness\/core\/policy\/release.json/,/^# [<][<][<] generated/p' "$INSTALLER")"
eval "$(grep '^GVISOR_BIN_DIR=' "$INSTALLER")"
eval "$(grep '^APP_IMAGE_CAPABILITIES_LABEL=' "$INSTALLER")"
GVISOR_SHA512=""
eq "install.sh registers runsc with its syscall filter" "${GVISOR_RUNTIME_ARGS[*]:-}" "--oci-seccomp"

# Output helpers the functions call; quiet unless a test captures them.
LOG="$TMP_ROOT/log"
info()    { echo "info: $*" >>"$LOG"; }
success() { echo "success: $*" >>"$LOG"; }
warn()    { echo "warn: $*" >>"$LOG"; }
BOLD="" RESET=""
# No sandbox broker runs unless a case starts one (BROKER_ENV: its environment).
engines_service_env() { ENGINES_ENV="${BROKER_ENV:-}"; ENGINES_CID=""; [[ -z "$ENGINES_ENV" ]] || ENGINES_CID=c-sandbox-broker; }

echo "== IN-1 sandbox_plan =="
while IFS='|' read -r deploy mode expected; do
  eq "plan(${deploy:-<none>}, ${mode:-<blank>})" "$(sandbox_plan "$deploy" "$mode")" "$expected"
done <<'TABLE'
eval|__unset__|disabled
eval||disabled
eval|broker|broker
slim|__unset__|migrate
full|__unset__|migrate
|__unset__|migrate
slim|docker|migrate
slim|broker|broker
full|broker|broker
slim||disabled
slim|e2b|keep
full|local|keep
slim|docekr|keep
TABLE

echo "== IN-2 derive_compose_profiles pairs sandbox with SANDBOX_MODE =="
dp() { DATA_STORE=neo4j KV_STORE_TYPE=redis MESSAGE_BROKER=redis SANDBOX_MODE="$1" derive_compose_profiles; }
eq "broker starts the sandbox profile and the broker's" "$(dp broker)" "graph-neo4j,sandbox,sandbox-broker"
eq "docker (compatibility) without the harness starts what a release without the broker did" \
  "$(AGENT_HARNESS_WORKER_ENABLED=false dp docker)" "graph-neo4j,sandbox"
eq "docker migrating to the broker starts the broker's profile too" \
  "$(SANDBOX_PLAN=migrate dp docker)" "graph-neo4j,sandbox,sandbox-broker"
eq "docker that stays docker starts no broker, whatever the harness switch says" \
  "$(AGENT_HARNESS_WORKER_ENABLED=true dp docker)" "graph-neo4j,sandbox"
eq "IN-1b compatibility keeps docker" "$(sandbox_plan slim __unset__ false false)" "docker"
eq "IN-1b the harness asked for migrates" "$(sandbox_plan slim docker false true)" "migrate"
eq "blank (eval) has none" "$(dp '')" "graph-neo4j"
eq "e2b needs no broker or socket" "$(dp e2b)" "graph-neo4j"
eq "local needs none either" "$(dp local)" "graph-neo4j"

echo "== IN-3 gvisor_plan =="
RT_RUNC='{"io.containerd.runc.v2":{},"runc":{}}'
RT_RUNSC='{"runc":{},"runsc":{"path":"/usr/local/bin/runsc","runtimeArgs":["--oci-seccomp"],"status":{"x":"{\"a\":1}"}}}'
RT_RUNSC_BARE='{"runc":{},"runsc":{"path":"/usr/bin/runsc","status":{"org.opencontainers.runtime-spec.features":"{\"seccomp\":{}}"}}}'
ENGINE="Ubuntu 24.04 LTS"
SEC='["name=apparmor","name=seccomp,profile=builtin","name=cgroupns"]'
DESKTOP="Docker Desktop"
SEC_ROOTLESS='["name=seccomp,profile=builtin","name=rootless","name=cgroupns"]'
gp() { # choice sandbox os wsl arch runtimes daemon_os security docker_host privilege
  gvisor_plan "$@"
}
while IFS='|' read -r desc expected choice sandbox os wsl arch runtimes daemon sec host priv; do
  eq "$desc" "$(gp "$choice" "$sandbox" "$os" "$wsl" "$arch" "${!runtimes}" "${!daemon}" "${!sec}" "$host" "$priv")" "$expected"
done <<'TABLE'
Linux Engine x86_64 as root|install|auto|true|linux|false|x86_64|RT_RUNC|ENGINE|SEC||root
Linux Engine aarch64 with sudo|install|auto|true|linux|false|aarch64|RT_RUNC|ENGINE|SEC|unix:///var/run/docker.sock|sudo
runsc already registered|present|auto|true|linux|false|x86_64|RT_RUNSC|ENGINE|SEC||root
runsc without its syscall filter|harden|auto|true|linux|false|x86_64|RT_RUNSC_BARE|ENGINE|SEC||sudo
runsc without the filter and no root|present|auto|true|linux|false|x86_64|RT_RUNSC_BARE|ENGINE|SEC||none
operator skipped it|skip:disabled|skip|true|linux|false|x86_64|RT_RUNC|ENGINE|SEC||root
code execution off|skip:sandbox_off|auto|false|linux|false|x86_64|RT_RUNC|ENGINE|SEC||root
macOS|skip:not_linux|auto|true|darwin|false|arm64|RT_RUNC|ENGINE|SEC||root
Windows Git Bash|skip:not_linux|auto|true|windows|false|x86_64|RT_RUNC|ENGINE|SEC||root
WSL|skip:wsl|auto|true|linux|true|x86_64|RT_RUNC|ENGINE|SEC||root
Docker Desktop on Linux|skip:docker_desktop|auto|true|linux|false|x86_64|RT_RUNC|DESKTOP|SEC||root
rootless Docker|skip:rootless|auto|true|linux|false|x86_64|RT_RUNC|ENGINE|SEC_ROOTLESS||root
remote daemon|skip:remote_daemon|auto|true|linux|false|x86_64|RT_RUNC|ENGINE|SEC|tcp://10.0.0.5:2376|root
unsupported arch|skip:arch|auto|true|linux|false|armv7l|RT_RUNC|ENGINE|SEC||root
no root and no sudo|skip:no_root|auto|true|linux|false|x86_64|RT_RUNC|ENGINE|SEC||none
TABLE

echo "== IN-4 install_gvisor with stubbed commands =="
STUB="$TMP_ROOT/bin"; mkdir -p "$STUB"
CALLS="$TMP_ROOT/calls"; : >"$CALLS"
BIN_DIR="$TMP_ROOT/usr-local-bin"; mkdir -p "$BIN_DIR"
# curl: serves a tarball stand-in (a tampered one when BAD_SUM=1); the checksum is the installer's pin.
cat >"$STUB/curl" <<'EOF'
#!/usr/bin/env bash
out=""; url=""
while [[ $# -gt 0 ]]; do
  case "$1" in -o) out="$2"; shift ;; -*) ;; *) url="$1" ;; esac
  shift
done
echo "curl $url" >>"$CALLS"
if [[ "${BAD_SUM:-0}" == 1 ]]; then printf 'tampered %s\n' "$url" >"$out"; else printf 'tarball for %s\n' "$url" >"$out"; fi
EOF
# tar: unpacks the two binaries the installer asks for; runsc logs its calls.
cat >"$STUB/tar" <<'EOF'
#!/usr/bin/env bash
dir=""; while [[ $# -gt 0 ]]; do [[ "$1" == "-C" ]] && dir="$2"; shift; done
printf '#!/usr/bin/env bash\necho "runsc $*" >>"%s"\n[[ "$1" == install ]] && touch "%s"\n' "$CALLS" "$TMP_ROOT/registered" >"$dir/runsc"
printf '#!/usr/bin/env bash\n' >"$dir/containerd-shim-runsc-v1"
echo "tar -C $dir" >>"$CALLS"
EOF
cat >"$STUB/systemctl" <<'EOF'
#!/usr/bin/env bash
echo "systemctl $*" >>"$CALLS"
EOF
# docker: lists runsc once `runsc install` has registered it.
cat >"$STUB/docker" <<'EOF'
#!/usr/bin/env bash
echo "docker $*" >>"$CALLS"
if [[ "$1" == info ]]; then
  case "$*" in
    *Runtimes*)
      if [[ -f "$TMP_ROOT/filtered" ]]; then echo '{"runc":{},"runsc":{"path":"/usr/bin/runsc","runtimeArgs":["--platform=systrap","--oci-seccomp"]}}'
      elif [[ -f "$TMP_ROOT/registered" ]]; then echo '{"runc":{},"runsc":{"path":"/usr/bin/runsc","runtimeArgs":["--platform=systrap"]}}'
      else echo '{"runc":{}}'; fi ;;
    *OperatingSystem*) echo "Ubuntu 24.04 LTS" ;;
    *SecurityOptions*) echo '["name=seccomp,profile=builtin"]' ;;
  esac
fi
EOF
chmod +x "$STUB"/*
export CALLS TMP_ROOT
(
  PATH="$STUB:$PATH"
  GVISOR_BASE_URL="https://gvisor.example/releases/release" GVISOR_RELEASE="20261130" GVISOR_BIN_DIR="$BIN_DIR"
  GVISOR_SHA512="$(printf 'tarball for %s\n' "https://gvisor.example/releases/release/20261130/x86_64/gvisor.tar.bz2" | sha512sum | cut -d' ' -f1)"
  if install_gvisor x86_64 ""; then pass "install_gvisor succeeds"; else fail "install_gvisor succeeds"; fi
  calls="$(cat "$CALLS")"
  contains "downloads the pinned x86_64 tarball" "$calls" "curl https://gvisor.example/releases/release/20261130/x86_64/gvisor.tar.bz2"
  [[ "$calls" != *".sha512"* ]] && pass "reads no checksum from the bucket (R41SUPPLY-FU-10)" || fail "reads no checksum from the bucket (R41SUPPLY-FU-10)"
  [[ -x "$BIN_DIR/runsc" && -x "$BIN_DIR/containerd-shim-runsc-v1" ]] && pass "runsc and the shim are installed executable" || fail "runsc and the shim are installed executable"
  contains "registers the runtime with its syscall filter" "$calls" "runsc install -- --oci-seccomp"
  contains "reloads, not restarts, the daemon" "$calls" "systemctl reload docker"
  [[ "$calls" != *"systemctl restart"* ]] && pass "never restarts Docker" || fail "never restarts Docker"
)
(
  # The preflight downloads before anything stops; the upgrade after the walk installs that download.
  PATH="$STUB:$PATH"; : >"$CALLS"
  BIN_PRE="$TMP_ROOT/bin-prefetch"; mkdir -p "$BIN_PRE"
  GVISOR_BASE_URL="https://gvisor.example/r" GVISOR_RELEASE="20261130" GVISOR_BIN_DIR="$BIN_PRE"
  GVISOR_SHA512="$(printf 'tarball for %s\n' "https://gvisor.example/r/20261130/x86_64/gvisor.tar.bz2" | sha512sum | cut -d' ' -f1)"
  download_gvisor x86_64 && pass "download_gvisor fetches and checks the release" || fail "download_gvisor fetches and checks the release"
  [[ -z "$(ls -A "$BIN_PRE")" ]] && pass "and installs nothing" || fail "and installs nothing"
  fetched="$GVISOR_FETCHED"
  fetch_gvisor x86_64 "" && pass "fetch_gvisor then installs it" || fail "fetch_gvisor then installs it"
  eq "with no second download" "$(grep -c '^curl ' "$CALLS")" "1"
  [[ -x "$BIN_PRE/runsc" && ! -e "$fetched" && -z "$GVISOR_FETCHED" ]] \
    && pass "the download is installed and its directory removed" || fail "the download is installed and its directory removed"
)
(
  PATH="$STUB:$PATH"; : >"$CALLS"; rm -f "$TMP_ROOT/registered"
  BIN_DIR2="$TMP_ROOT/bin-aarch64"; mkdir -p "$BIN_DIR2"
  GVISOR_BASE_URL="https://gvisor.example/r" GVISOR_RELEASE="20261130" GVISOR_BIN_DIR="$BIN_DIR2"
  GVISOR_SHA512="$(printf 'tarball for %s\n' "https://gvisor.example/r/20261130/aarch64/gvisor.tar.bz2" | sha512sum | cut -d' ' -f1)"
  install_gvisor arm64 "" >/dev/null
  contains "arm64 hosts fetch the aarch64 build" "$(cat "$CALLS")" "/20261130/aarch64/gvisor.tar.bz2"
)
(
  PATH="$STUB:$PATH"; : >"$CALLS"; rm -f "$TMP_ROOT/registered"
  BIN_DIR3="$TMP_ROOT/bin-bad"; mkdir -p "$BIN_DIR3"
  GVISOR_BASE_URL="https://gvisor.example/r" GVISOR_RELEASE="20261130" GVISOR_BIN_DIR="$BIN_DIR3" GVISOR_SHA512=""
  export BAD_SUM=1
  if install_gvisor x86_64 ""; then fail "a bad checksum fails"; else pass "a bad checksum fails"; fi
  [[ -z "$(ls -A "$BIN_DIR3")" ]] && pass "a bad checksum installs nothing" || fail "a bad checksum installs nothing"
  [[ "$(cat "$CALLS")" != *"runsc install"* ]] && pass "a bad checksum registers nothing" || fail "a bad checksum registers nothing"
  if install_gvisor sparc64 ""; then fail "an unknown arch is refused"; else pass "an unknown arch is refused"; fi
  unset BAD_SUM; : >"$CALLS"
  GVISOR_RELEASE="20990101"
  if install_gvisor x86_64 "" 2>/dev/null; then fail "a release with no pinned checksum is refused"; else pass "a release with no pinned checksum is refused"; fi
  [[ ! -s "$CALLS" ]] && pass "and nothing is downloaded for it" || fail "and nothing is downloaded for it"
  # runsc before the floor: older than the minimum, or one with a published escape (even with a checksum given).
  for old in 20260928 20261109; do
    : >"$CALLS"; : >"$LOG"; GVISOR_RELEASE="$old" GVISOR_SHA512="$(printf '%0128d' 0)"
    if install_gvisor x86_64 "" 2>/dev/null; then fail "release $old below the floor is refused"; else pass "release $old below the floor is refused"; fi
    [[ ! -s "$CALLS" ]] && pass "and nothing is downloaded for it" || fail "and nothing is downloaded for it"
  done
  contains "the escape chain's release is named as such" "$(cat "$LOG")" "gVisor 20261109 is in 20261019.0 to 20261123.2, releases with a published sandbox escape"
)
eq "the minimum gVisor release has the Dec 2026 systrap fixes" "$GVISOR_MIN_RELEASE" "20261130.0"
eq "the escape chain's releases are known bad" "${GVISOR_KNOWN_BAD[*]}" "20261019.0-20261123.2"
eq "the broker reads the release from SANDBOX_RUNSC_RELEASE" "$GVISOR_RELEASE_ENV" "SANDBOX_RUNSC_RELEASE"
default_release="$(sed -n 's/^GVISOR_RELEASE="${PIPESHUB_GVISOR_RELEASE:-\([0-9]*\)}"$/\1/p' "$INSTALLER")"
eq "the default release passes the floor" "$(gvisor_release_verdict "$default_release")" "ok"
eq "the pinned x86_64 checksum is gVisor's for 20261130" "$(gvisor_sha512 20261130 x86_64)" \
  "8f8f9763dc3dc7df0962ad1cd694d06542154f9b56bfc5d385d94efb698a55e5bef9835841840f173725c3a8f029c33d786f6902225dbd05edeb5984fa2c2a55"
eq "the pinned aarch64 checksum is gVisor's for 20261130" "$(gvisor_sha512 20261130 aarch64)" \
  "a4b84d18a5908a9aecf9fc4267d0832d8232a7cb199bd0b29a71c7f08aace9935a2fc98f543b29ac1479524a59a2837ba5e1716d2cf81cf1d0714cb83d07c617"
eq "no checksum is pinned for the old default" "$(gvisor_sha512 20261005 x86_64)" ""
eq "the default release has its checksums pinned" "$(grep -c "^GVISOR_RELEASE=\"\${PIPESHUB_GVISOR_RELEASE:-20261130}\"" "$INSTALLER")" "1"
(
  PATH="$STUB:$PATH"; : >"$CALLS"; touch "$TMP_ROOT/registered"
  IS_LINUX=true IS_MACOS=false IS_WINDOWS=false IS_WSL=false ARCH=x86_64 FLAG_YES=true FLAG_SKIP_GVISOR=false FLAG_INSTALL_GVISOR=false
  touch "$TMP_ROOT/filtered"
  ensure_gvisor true
  eq "ensure_gvisor sees runsc already registered" "$GVISOR_STATE" "present"
  [[ "$(cat "$CALLS")" != *curl* ]] && pass "and downloads nothing (idempotent)" || fail "and downloads nothing (idempotent)"
  rm -f "$TMP_ROOT/filtered"
  FLAG_SKIP_GVISOR=true; ensure_gvisor true
  eq "--skip-gvisor wins" "$GVISOR_STATE" "skip:disabled"
) || fail "the ensure_gvisor cases run to the end"
# A host-wide change (daemon.json, a Docker reload) needs an explicit yes: --yes
# accepts the installer's defaults, never this.
(
  printf '#!/usr/bin/env bash\necho "sudo $*" >>"$CALLS"\n[[ "$1" == -n ]] && exit 0\nexec "$@"\n' >"$STUB/sudo"
  chmod +x "$STUB/sudo"
  PATH="$STUB:$PATH"; : >"$CALLS"; rm -f "$TMP_ROOT/registered"
  IS_LINUX=true IS_MACOS=false IS_WINDOWS=false IS_WSL=false ARCH=x86_64 FLAG_YES=true FLAG_SKIP_GVISOR=false
  FLAG_INSTALL_GVISOR=false GVISOR_RELEASE="20261130"
  install_gvisor() { echo "install_gvisor $*" >>"$CALLS"; return 0; }
  unset PIPESHUB_GVISOR
  ensure_gvisor true
  eq "--yes alone leaves the Docker daemon alone" "$GVISOR_STATE" "skip:not_requested"
  [[ "$(cat "$CALLS")" != *install_gvisor* ]] && pass "and installs nothing" || fail "and installs nothing"
  PIPESHUB_GVISOR=install ensure_gvisor true
  eq "PIPESHUB_GVISOR=install opts in under --yes" "$GVISOR_STATE" "present"
  : >"$CALLS"; FLAG_INSTALL_GVISOR=true; ensure_gvisor true
  eq "--install-gvisor opts in under --yes" "$GVISOR_STATE" "present"
  contains "and installs it" "$(cat "$CALLS")" "install_gvisor x86_64 sudo"
  rm -f "$STUB/sudo"
) || fail "the gVisor opt-in cases run to the end"

echo "== IN-4b gVisor's syscall filter (--oci-seccomp) =="
filtered() { if runsc_filters_syscalls "$1"; then echo on; else echo off; fi; }
rt() { printf '{"runc":{},"runsc":{"path":"/usr/bin/runsc","runtimeArgs":[%s],"status":{"k":"{\\"runtimeArgs\\":[]}"}}}' "$1"; }
eq "a bare flag is on" "$(filtered "$(rt '"--oci-seccomp"')")" on
eq "a single dash, =true and =1 are on" "$(filtered "$(rt '"-oci-seccomp=true","--oci-seccomp=1"')")" on
eq "the last occurrence wins" "$(filtered "$(rt '"--oci-seccomp","--OCI-SECCOMP=false"')")" off
eq "other flags are not it" "$(filtered "$(rt '"--platform=systrap"')")" off
eq "no runtimeArgs is off" "$(filtered "$RT_RUNSC_BARE")" off
eq "no runsc is off" "$(filtered "$RT_RUNC")" off
eq "the daemon's runsc path is read" "$(runsc_runtime_path "$RT_RUNSC_BARE")" "/usr/bin/runsc"
eq "the summary says gVisor runs unfiltered" "$(sandbox_isolation_label broker present:unfiltered)" \
  'gVisor (runsc) via the sandbox broker, without its own syscall filter (see GVISOR.md, "Syscall filter")'
(
  printf '#!/usr/bin/env bash\necho "sudo $*" >>"$CALLS"\n[[ "$1" == -n ]] && exit 0\nexec "$@"\n' >"$STUB/sudo"
  printf '#!/usr/bin/env bash\necho "runsc $*" >>"$CALLS"\n[[ "$1" == install ]] && touch "%s"\n' "$TMP_ROOT/filtered" >"$STUB/runsc"
  chmod +x "$STUB/sudo" "$STUB/runsc"
  PATH="$STUB:$PATH"; : >"$CALLS"; touch "$TMP_ROOT/registered"; rm -f "$TMP_ROOT/filtered"
  IS_LINUX=true IS_MACOS=false IS_WINDOWS=false IS_WSL=false ARCH=x86_64 FLAG_YES=true FLAG_SKIP_GVISOR=false
  FLAG_INSTALL_GVISOR=false
  unset PIPESHUB_GVISOR
  ensure_gvisor true
  eq "--yes alone leaves an unfiltered runsc alone" "$GVISOR_STATE" "present:unfiltered"
  [[ "$(cat "$CALLS")" != *"runsc install"* ]] && pass "and registers nothing" || fail "and registers nothing"
  contains "and says how to turn the filter on" "$(cat "$LOG")" "pass --install-gvisor to register runsc with --oci-seccomp"
  : >"$CALLS"; FLAG_INSTALL_GVISOR=true
  # The daemon names its own runsc; the stub on PATH stands in for it.
  runsc_runtime_path() { echo "$STUB/runsc"; }
  ensure_gvisor true
  eq "--install-gvisor turns the filter on" "$GVISOR_STATE" "present"
  calls="$(cat "$CALLS")"
  contains "keeping the runtime's other arguments" "$calls" "runsc install --runtime=runsc -- --platform=systrap --oci-seccomp"
  contains "and reloads Docker" "$calls" "systemctl reload docker"
  [[ "$calls" != *"systemctl restart"* ]] && pass "never restarts Docker" || fail "never restarts Docker"
  [[ "$calls" != *curl* ]] && pass "and downloads nothing" || fail "and downloads nothing"
  rm -f "$STUB/sudo" "$STUB/runsc" "$TMP_ROOT/filtered"
) || fail "the syscall-filter cases run to the end"

echo "== IN-4c a runsc older than the minimum release =="
# A runsc that reports the given release.
old_runsc() { # args: path release
  mkdir -p "$(dirname "$1")"
  printf '#!/usr/bin/env bash\n[[ "$1" == --version ]] && printf "runsc version release-%s.0\\nspec: 1.1.0\\n"\n' "$2" >"$1"
  chmod +x "$1"
}
(
  printf '#!/usr/bin/env bash\necho "sudo $*" >>"$CALLS"\n[[ "$1" == -n ]] && exit 0\nexec "$@"\n' >"$STUB/sudo"
  chmod +x "$STUB/sudo"
  PATH="$STUB:$PATH"; touch "$TMP_ROOT/registered" "$TMP_ROOT/filtered"; : >"$LOG"
  IS_LINUX=true IS_MACOS=false IS_WINDOWS=false IS_WSL=false ARCH=x86_64 FLAG_YES=true FLAG_SKIP_GVISOR=false
  FLAG_INSTALL_GVISOR=false
  unset PIPESHUB_GVISOR
  OWN="$TMP_ROOT/own-bin" FOREIGN="$TMP_ROOT/opt-gvisor"
  GVISOR_BASE_URL="https://gvisor.example/r" GVISOR_RELEASE="20261130" GVISOR_BIN_DIR="$OWN"
  GVISOR_SHA512="$(printf 'tarball for %s\n' "https://gvisor.example/r/20261130/x86_64/gvisor.tar.bz2" | sha512sum | cut -d' ' -f1)"
  eq "runsc_release reads the release runsc reports" "$(old_runsc "$TMP_ROOT/probe/runsc" 20260928; runsc_release "$TMP_ROOT/probe/runsc")" "20260928.0"

  # The installer's own runsc, registered by an older install.
  old_runsc "$OWN/runsc" 20260928
  runsc_runtime_path() { echo "$OWN/runsc"; }
  : >"$CALLS"; ensure_gvisor true
  calls="$(cat "$CALLS")"
  eq "an old runsc in the installer's bin directory stays present" "$GVISOR_STATE" "present"
  contains "and is upgraded with the pinned, verified download" "$calls" "curl https://gvisor.example/r/20261130/x86_64/gvisor.tar.bz2"
  [[ "$(runsc_release "$OWN/runsc")" != 20260928.0 && -x "$OWN/containerd-shim-runsc-v1" ]] \
    && pass "runsc and its shim are replaced in place" || fail "runsc and its shim are replaced in place"
  [[ "$calls" != *"runsc install"* ]] && pass "its registration is left unchanged" || fail "its registration is left unchanged"
  [[ "$calls" != *systemctl* ]] && pass "and Docker is not reloaded" || fail "and Docker is not reloaded"
  contains "and the upgrade is reported" "$(cat "$LOG")" "Upgrading gVisor 20260928.0 in $OWN to 20261130"

  old_runsc "$OWN/runsc" 20261130
  : >"$CALLS"; ensure_gvisor true
  [[ "$(cat "$CALLS")" != *curl* ]] && pass "a runsc at the minimum release is not downloaded again" || fail "a runsc at the minimum release is not downloaded again"

  old_runsc "$OWN/runsc" 20260928; : >"$CALLS"; : >"$LOG"
  if refresh_gvisor "$(docker info --format '{{json .Runtimes}}')" "" none; then fail "without root an old runsc is not upgraded"; else pass "without root an old runsc is not upgraded"; fi
  [[ "$(cat "$CALLS")" != *curl* ]] && pass "and nothing is downloaded" || fail "and nothing is downloaded"
  contains "and the warning says how to upgrade it" "$(cat "$LOG")" "Re-run ./install.sh with sudo to upgrade it"

  # A runsc installed some other way.
  rm -rf "$OWN"; old_runsc "$FOREIGN/runsc" 20260928
  before="$(cat "$FOREIGN/runsc")"
  runsc_runtime_path() { echo "$FOREIGN/runsc"; }
  : >"$CALLS"; : >"$LOG"; ensure_gvisor true
  calls="$(cat "$CALLS")"
  eq "an old runsc installed elsewhere stays present" "$GVISOR_STATE" "present"
  [[ "$calls" != *curl* && "$calls" != *"runsc install"* ]] && pass "and is neither downloaded nor re-registered" || fail "and is neither downloaded nor re-registered"
  eq "and its binary is untouched" "$(cat "$FOREIGN/runsc")" "$before"
  [[ ! -e "$OWN/runsc" ]] && pass "and nothing is installed beside it" || fail "and nothing is installed beside it"
  log="$(cat "$LOG")"
  contains "the warning names the runsc Docker runs" "$log" "Docker's runsc ($FOREIGN/runsc): gVisor 20260928.0 is older than 20261130.0"
  contains "and says to upgrade it" "$log" "upgrade it (GVISOR.md), then re-run ./install.sh"
  rm -f "$STUB/sudo" "$TMP_ROOT/filtered" "$TMP_ROOT/registered"
) || fail "the old-runsc cases run to the end"

echo "== IN-4d the gVisor release floor for coding engines =="
while IFS='|' read -r release expected; do
  eq "verdict(${release:-<none>})" "$(gvisor_release_verdict "$release")" "$expected"
done <<'TABLE'
20261019.0|known_bad:20261019.0-20261123.2
20261109.0|known_bad:20261019.0-20261123.2
20261109|known_bad:20261019.0-20261123.2
20261123.2|known_bad:20261019.0-20261123.2
20261005.0|below_minimum
20260928|below_minimum
20261130.0|ok
20261130|ok
20261207.4|ok
|unknown
latest|unknown
20261130.0.1|unknown
TABLE
eq "a bare date is its .0" "$(gvisor_release_normal 20261130)" "20261130.0"
eq "a malformed release normalizes to nothing" "$(gvisor_release_normal 'release-x')" ""
(
  : >"$LOG"; unset PIPESHUB_ENGINES_WITHOUT_GVISOR
  GVISOR_RUNSC_REGISTERED=true GVISOR_RUNSC_RELEASE=20261109.0
  if gvisor_engines_gate true; then fail "engines on an affected runsc are refused"; else pass "engines on an affected runsc are refused"; fi
  contains "with the release and what is wrong with it" "$GVISOR_GATE_REASON" \
    "Docker's gVisor (runsc) 20261109.0 is in 20261019.0 to 20261123.2, releases with a published sandbox escape to the host"
  contains "and what to do" "$GVISOR_GATE_REASON" "Upgrade runsc to 20261130.0 or later (deployment/docker-compose/GVISOR.md)"
  contains "or how to go on without engines" "$GVISOR_GATE_REASON" "./install.sh --disable-engines"
  GVISOR_RUNSC_RELEASE=20261005.0
  if gvisor_engines_gate true; then fail "engines on a runsc below the minimum are refused"; else pass "engines on a runsc below the minimum are refused"; fi
  GVISOR_RUNSC_RELEASE=""
  if gvisor_engines_gate true; then fail "engines on a runsc of an unknown release are refused"; else pass "engines on a runsc of an unknown release are refused"; fi
  contains "naming it unknown" "$GVISOR_GATE_REASON" "of an unknown release reports no release this installer can read"
  GVISOR_RUNSC_RELEASE=20261130.0
  gvisor_engines_gate true && pass "the fixed release goes on" || fail "the fixed release goes on"
  GVISOR_RUNSC_RELEASE=20261109.0
  gvisor_engines_gate false && pass "an install without engines goes on" || fail "an install without engines goes on"
  GVISOR_RUNSC_REGISTERED=false
  gvisor_engines_gate true && pass "no runsc stays the existing warning, not this refusal" || fail "no runsc stays the existing warning, not this refusal"
  GVISOR_RUNSC_REGISTERED=true
  PIPESHUB_ENGINES_WITHOUT_GVISOR=true gvisor_engines_gate true && pass "the dev/test override goes on" || fail "the dev/test override goes on"
  contains "and says engines run on hardened runc" "$(cat "$LOG")" "PIPESHUB_ENGINES_WITHOUT_GVISOR=true (dev and test only): coding engines run on hardened runc instead"
) || fail "the release-gate cases run to the end"
(
  ENV_FILE="$TMP_ROOT/env-runsc-release"
  printf 'DEPLOY_TYPE=slim\nSANDBOX_RUNSC_RELEASE=20261109.0\n' >"$ENV_FILE"
  RUNSC_AT="$TMP_ROOT/rec-bin/runsc"; old_runsc "$RUNSC_AT" 20261130
  docker() { printf '{"runc":{},"runsc":{"path":"%s","runtimeArgs":["--oci-seccomp"]}}' "$RUNSC_AT"; }
  runsc_runtime_path() { sed -n 's/.*"runsc":{[^{}]*"path":"\([^"]*\)".*/\1/p' <<<"$1"; }
  GVISOR_STATE=present
  record_gvisor_release
  eq "the daemon's runsc release is read" "$GVISOR_RUNSC_RELEASE" "20261130.0"
  eq "and not written before the run goes on" "$(grep -c '^SANDBOX_RUNSC_RELEASE=20261109.0$' "$ENV_FILE")" "1"
  persist_gvisor_release
  eq "and recorded in .env for the broker, replacing the old one" "$(grep -c '^SANDBOX_RUNSC_RELEASE=20261130.0$' "$ENV_FILE")" "1"
  eq "and exported for this run's compose calls" "${SANDBOX_RUNSC_RELEASE:-}" "20261130.0"
  # --skip-gvisor skips the installer's own gVisor steps, not the broker's use of a registered runsc.
  old_runsc "$RUNSC_AT" 20261109
  GVISOR_STATE=skip:disabled; record_gvisor_release
  eq "under --skip-gvisor a registered runsc's release is still read" "$GVISOR_RUNSC_RELEASE" "20261109.0"
  if gvisor_engines_gate true; then fail "and engines on it are refused"; else pass "and engines on it are refused"; fi
  persist_gvisor_release
  eq "and the accepted release recorded earlier is replaced" "$(grep -c '^SANDBOX_RUNSC_RELEASE=20261109.0$' "$ENV_FILE")" "1"
  docker() { printf '{"runc":{}}'; }
  record_gvisor_release; persist_gvisor_release
  eq "once runsc is gone, the recorded release is cleared" "$(grep -c '^SANDBOX_RUNSC_RELEASE=$' "$ENV_FILE")" "1"
  ENV_FILE="$TMP_ROOT/env-no-runsc"; printf 'DEPLOY_TYPE=slim\n' >"$ENV_FILE"
  record_gvisor_release; persist_gvisor_release
  eq "an install that never had runsc gets no line" "$(grep -c '^SANDBOX_RUNSC_RELEASE=' "$ENV_FILE")" "0"
) || fail "the release-record cases run to the end"
(
  ENV_FILE="$TMP_ROOT/env-preflight"; printf 'HARNESS_ENGINE_RUNS=true\n' >"$ENV_FILE"
  env_unquoted() { sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1; }
  die() { echo "die: $*" >>"$LOG"; exit 3; }
  FOREIGN_AT="$TMP_ROOT/pre-foreign/runsc"; old_runsc "$FOREIGN_AT" 20261109
  RUNSC_AT="$FOREIGN_AT"
  docker() { printf '{"runc":{},"runsc":{"path":"%s","runtimeArgs":["--oci-seccomp"]}}' "$RUNSC_AT"; }
  runsc_runtime_path() { sed -n 's/.*"runsc":{[^{}]*"path":"\([^"]*\)".*/\1/p' <<<"$1"; }
  gvisor_privilege() { echo root; }
  unset PIPESHUB_ENGINES_WITHOUT_GVISOR PIPESHUB_GVISOR
  FLAG_SKIP_GVISOR=false FLAG_INSTALL_GVISOR=false ENGINES_REQUESTED=false SANDBOX_PLAN=broker
  : >"$LOG"; ( preflight_gvisor_engines ); rc=$?
  eq "a runsc the installer will not upgrade, at a refused release, stops the run before the walk" "$rc" "3"
  contains "saying nothing was stopped" "$(cat "$LOG")" "Nothing was stopped or changed."
  OWN_AT="${GVISOR_BIN_DIR%/}/runsc"; RUNSC_AT="$OWN_AT"
  download_gvisor() { echo "download $1" >>"$LOG"; }
  : >"$LOG"; ARCH=x86_64; ( preflight_gvisor_engines ); rc=$?
  eq "the installer's own runsc, which it upgrades in place, goes on to prepare_sandbox_plane" "$rc" "0"
  contains "with the upgrade's download fetched and checked first" "$(cat "$LOG")" "download x86_64"
  download_gvisor() { return 1; }
  : >"$LOG"; GVISOR_RELEASE=20261130; ( preflight_gvisor_engines ); rc=$?
  eq "a download that fails stops the run before the walk" "$rc" "3"
  contains "saying so" "$(cat "$LOG")" "its download failed (see above). Nothing was stopped or changed."
  : >"$LOG"; ( PIPESHUB_ENGINES_WITHOUT_GVISOR=true preflight_gvisor_engines ); rc=$?
  eq "the dev/test override goes on when the upgrade's download fails" "$rc" "0"
  contains "with its warning" "$(cat "$LOG")" "coding engines run on hardened runc instead"
  download_gvisor() { echo "download $1" >>"$LOG"; }
  RUNSC_AT="$FOREIGN_AT"; : >"$LOG"
  (
    BROKER_ENV="SANDBOX_RUNSC_RELEASE=20261130.0"
    docker() {
      case "$*" in
        info*) printf '{"runc":{},"runsc":{"path":"%s","runtimeArgs":["--oci-seccomp"]}}' "$RUNSC_AT" ;;
        inspect*capabilities*) echo "${BROKER_CAPS-sandbox-broker,gvisor-release-floor}" ;;
        inspect*) echo sha256:running ;;
      esac
    }
    engines_compose() { echo "compose $* image=${PIPESHUB_APP_PINNED:-} release=${SANDBOX_RUNSC_RELEASE:-}" >>"$LOG"; }
    preflight_gvisor_engines
  ); rc=$?
  eq "a broker started with another release: the run still stops" "$rc" "3"
  contains "after the broker is recreated on its own image with the refused release" "$(cat "$LOG")" \
    "compose up -d --no-deps sandbox-broker image=sha256:running release=20261109.0"
  contains "which .env keeps" "$(cat "$ENV_FILE")" "SANDBOX_RUNSC_RELEASE=20261109.0"
  contains "saying only the broker was restarted" "$(cat "$LOG")" "Only the sandbox broker was restarted"
  printf 'HARNESS_ENGINE_RUNS=true\n' >"$ENV_FILE"; : >"$LOG"
  (
    BROKER_ENV="HARNESS_ENGINE_IMAGE_REGISTRY="
    docker() {
      case "$*" in
        info*) printf '{"runc":{},"runsc":{"path":"%s","runtimeArgs":["--oci-seccomp"]}}' "$RUNSC_AT" ;;
        inspect*capabilities*) echo sandbox-broker ;;
      esac
    }
    engines_compose() { echo "compose $*" >>"$LOG"; }
    preflight_gvisor_engines
  ); rc=$?
  eq "a broker whose image predates the release floor: the run stops" "$rc" "3"
  contains "with the broker stopped, not restarted" "$(grep '^compose' "$LOG")" "compose stop sandbox-broker"
  eq "and nothing started" "$(grep -c '^compose up' "$LOG")" "0"
  : >"$LOG"
  (
    BROKER_ENV="SANDBOX_RUNSC_RELEASE=20261109.0"
    docker() {
      case "$*" in
        info*) printf '{"runc":{},"runsc":{"path":"%s","runtimeArgs":["--oci-seccomp"]}}' "$RUNSC_AT" ;;
        inspect*capabilities*) echo sandbox-broker,gvisor-release-floor ;;
      esac
    }
    engines_compose() { echo compose >>"$LOG"; }
    preflight_gvisor_engines
  ); rc=$?
  eq "a broker that already reports the refused release: the run stops" "$rc" "3"
  eq "and the broker is left alone" "$(grep -c "^compose" "$LOG")" "0"
  RUNSC_AT="$OWN_AT"
  FLAG_SKIP_GVISOR=true; ( preflight_gvisor_engines ); rc=$?
  eq "under --skip-gvisor it is not upgraded, so it stops here" "$rc" "3"
  FLAG_SKIP_GVISOR=false; gvisor_privilege() { echo none; }; ( preflight_gvisor_engines ); rc=$?
  eq "without root or sudo it is not upgraded, so it stops here" "$rc" "3"
  RUNSC_AT="$FOREIGN_AT"; printf 'HARNESS_ENGINE_RUNS=false\n' >"$ENV_FILE"
  ( preflight_gvisor_engines ); rc=$?
  eq "an install without engines is not stopped" "$rc" "0"
  printf 'HARNESS_ENGINE_RUNS=true\n' >"$ENV_FILE"; SANDBOX_PLAN=docker
  ( preflight_gvisor_engines ); rc=$?
  eq "nor one without the sandbox broker" "$rc" "0"
) || fail "the preflight cases run to the end"
for launch in 'export PIPESHUB_APP_PINNED="" PIPESHUB_SANDBOX_PINNED=""' 'pin_release_images "$_DO_PULL"'; do
  order="$(awk -v at="$launch" 'index($0, at) {go=1} go && /^  (preflight_gvisor_engines|upgrade_qdrant_storage)$/ {print $1}' "$INSTALLER" | sed -n 1,2p | tr '\n' ' ')"
  eq "the release preflight comes before the Qdrant walk ($launch path)" "$order" "preflight_gvisor_engines upgrade_qdrant_storage "
done
(
  ENV_FILE="$TMP_ROOT/env-plane-gate"; printf 'HARNESS_ENGINE_RUNS=true\n' >"$ENV_FILE"
  env_unquoted() { sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1; }
  die() { echo "die: $*" >>"$LOG"; exit 3; }
  ensure_gvisor() { GVISOR_STATE=present; }
  record_gvisor_release() { GVISOR_RUNSC_REGISTERED=true GVISOR_RUNSC_RELEASE=20261109.0; }
  : >"$LOG"; ENGINES_REQUESTED=false SANDBOX_PLAN=broker
  ( prepare_sandbox_plane ); rc=$?
  eq "an upgrade with engines on stops on an affected runsc" "$rc" "3"
  contains "naming the release" "$(cat "$LOG")" "die: Coding engines: Docker's gVisor (runsc) 20261109.0 is in 20261019.0 to 20261123.2"
  printf 'HARNESS_ENGINE_RUNS=false\n' >"$ENV_FILE"; : >"$LOG"
  ( prepare_sandbox_plane ); rc=$?
  eq "an install without engines is not stopped" "$rc" "0"
  ENGINES_REQUESTED=true; ( prepare_sandbox_plane ); rc=$?
  eq "--enable-engines on a launch is stopped" "$rc" "3"
) || fail "the prepare_sandbox_plane gate cases run to the end"

echo "== IN-5 migrate_sandbox_to_broker =="
(
  ENV_FILE="$TMP_ROOT/env-migrate-ok"
  printf 'DEPLOY_TYPE=slim\nCOMPOSE_PROFILES=graph-neo4j,sandbox\nDOCKER_PROXY_TOKEN=the-apps\n' >"$ENV_FILE"
  COMPOSE_FILE="/c/docker-compose.yml"
  COMPOSE_FILES=(-f "$COMPOSE_FILE") PROJECT_NAME=pxh SANDBOX_BROKER_WAIT_SECS=6
  started=""
  compose_up() { started="$*"; }
  # Called in a subshell: count polls in a file.
  : >"$TMP_ROOT/polls"
  service_health() { echo x >>"$TMP_ROOT/polls"; (( $(wc -l <"$TMP_ROOT/polls") >= 2 )) && echo healthy || echo starting; }
  sleep() { :; }
  : >"$TMP_ROOT/removed"
  remove_legacy_socket_proxies() { echo called >>"$TMP_ROOT/removed"; }
  migrate_sandbox_to_broker
  eq "starts the socket proxy, the broker and the egress proxy first" "$started" \
    "docker-socket-proxy sandbox-broker egress-proxy"
  eq "removes the legacy layout's proxy once the broker serves" "$(cat "$TMP_ROOT/removed")" "called"
  eq "switches once healthy" "$SANDBOX_MODE" "broker"
  contains "persists SANDBOX_MODE=broker" "$(cat "$ENV_FILE")" "SANDBOX_MODE=broker"
  eq "no legacy overlay" "${COMPOSE_FILES[*]}" "-f /c/docker-compose.yml"
  # R51-COMPAT: on the broker the app holds no credential the Docker API proxy accepts.
  grep -qx 'DOCKER_PROXY_TOKEN=' "$ENV_FILE" && pass "clears the app's proxy token" || fail "clears the app's proxy token"
)
(
  ENV_FILE="$TMP_ROOT/env-migrate-down"
  printf 'DEPLOY_TYPE=slim\n' >"$ENV_FILE"
  COMPOSE_FILE="/c/docker-compose.yml"
  COMPOSE_FILES=(-f "$COMPOSE_FILE") PROJECT_NAME=pxh SANDBOX_BROKER_WAIT_SECS=6
  compose_up() { :; }
  service_health() { echo unhealthy; }
  sleep() { :; }
  : >"$LOG"
  : >"$TMP_ROOT/removed-down"
  remove_legacy_socket_proxies() { echo called >>"$TMP_ROOT/removed-down"; }
  migrate_sandbox_to_broker
  eq "keeps docker while the broker is down" "$SANDBOX_MODE" "docker"
  eq "and keeps the legacy proxy the app still needs" "$(cat "$TMP_ROOT/removed-down")" ""
  contains "persists SANDBOX_MODE=docker so the next run retries" "$(cat "$ENV_FILE")" "SANDBOX_MODE=docker"
  # R51-COMPAT: the base file carries docker mode; the app reaches the proxy with its own token.
  eq "the app keeps Docker through the base file's proxy" "${COMPOSE_FILES[*]}" "-f /c/docker-compose.yml"
  grep -qE '^DOCKER_PROXY_TOKEN=[a-f0-9]{64}$' "$ENV_FILE" && pass "with its proxy token" || fail "with its proxy token"
  contains "and says so" "$(cat "$LOG")" "warn: The sandbox broker did not become healthy"
)
(
  ENV_FILE="$TMP_ROOT/env-migrate-fail"
  : >"$ENV_FILE"
  COMPOSE_FILE="/c/a.yml" COMPOSE_FILES=(-f "$COMPOSE_FILE") PROJECT_NAME=pxh
  SANDBOX_BROKER_WAIT_SECS=6
  compose_up() { return 1; }
  service_health() { echo healthy; }
  migrate_sandbox_to_broker
  eq "a broker that cannot even be created keeps docker" "$SANDBOX_MODE" "docker"
)
(
  PATH="$STUB:$PATH"; ENV_FILE=/dev/null PROJECT_NAME=pxh COMPOSE_FILES=(-f /c/a.yml)
  docker() {
    case "$1 $2" in
      "compose -f") echo "abc123" ;;
      "inspect --format") echo healthy ;;
    esac
  }
  eq "service_health reads the container's health" "$(service_health sandbox-broker)" "healthy"
  docker() { :; }
  eq "service_health without a container" "$(service_health sandbox-broker)" "missing"
)

echo "== IN-5b remove_legacy_socket_proxies (SOCKPROXY-1) =="
(
  PROJECT_NAME=pxh LOG="$TMP_ROOT/log-legacy"; : >"$LOG"
  : >"$TMP_ROOT/docker-calls"
  docker() {
    echo "$*" >>"$TMP_ROOT/docker-calls"
    case "$1" in
      ps) printf 'legacyproxy\nappcontainer\n' ;;
      inspect)
        case "${*: -1}" in
          legacyproxy) echo "/var/run/docker.sock " ;;
          appcontainer) echo "/data/pipeshub /root/.local " ;;
        esac ;;
    esac
  }
  remove_legacy_socket_proxies
  calls="$(cat "$TMP_ROOT/docker-calls")"
  contains "lists only this project's containers" "$calls" "--filter label=com.docker.compose.project=pxh"
  contains "on the legacy overlay's app network" "$calls" "--filter network=pxh_sandbox-control"
  contains "removes the one holding the socket" "$calls" "rm -f legacyproxy"
  [[ "$calls" != *"rm -f appcontainer"* ]] && pass "keeps a container without the socket (the app)" \
    || fail "keeps a container without the socket (the app)"
  contains "and says so" "$(cat "$LOG")" "Removed a legacy Docker API proxy container"
  docker() { :; }
  : >"$LOG"
  remove_legacy_socket_proxies
  eq "nothing to remove is quiet" "$(cat "$LOG")" ""
  # R51-COMPAT: this run's proxy is on sandbox-control too (docker mode lives in the base file); it is the one on
  # sandbox_docker, and stays.
  : >"$TMP_ROOT/docker-calls"
  docker() {
    echo "$*" >>"$TMP_ROOT/docker-calls"
    case "$1" in
      ps) echo currentproxy ;;
      inspect) case "$3" in *Mounts*) echo "/var/run/docker.sock " ;; *Networks*) echo "pxh_sandbox-control pxh_sandbox_docker " ;; esac ;;
    esac
  }
  remove_legacy_socket_proxies
  [[ "$(cat "$TMP_ROOT/docker-calls")" != *"rm -f currentproxy"* ]] && pass "keeps the broker's front" \
    || fail "keeps the broker's front"
)

echo "== IN-6 the wizard writes SANDBOX_MODE =="
inner="$(cat "$INSTALLER")"
contains ".env template carries SANDBOX_MODE" "$inner" 'SANDBOX_MODE=${SANDBOX_MODE}'
contains "eval writes it blank" "$inner" 'if [[ "$DEPLOY_TYPE" == "eval" ]]; then
    SANDBOX_MODE=""'
contains "slim/full default to the broker when hardened, asked for, or fresh with the harness" "$inner" 'if [[ "$PIPESHUB_HARDENED" == true || "$(agent_harness_requested)" == true ]] \
           || [[ "$AGENT_HARNESS_WORKER_ENABLED" == true && "$_env_existed" != true ]]; then SANDBOX_MODE=broker'
contains "and to docker under the compatibility profile" "$inner" '         else SANDBOX_MODE=docker; fi ;;'
contains "an absent key reads as __unset__" "$inner" 'sandbox_plan "${DEPLOY_TYPE:-}" "${SANDBOX_MODE-__unset__}" "${PIPESHUB_HARDENED:-false}"'
contains "--skip-gvisor is parsed" "$inner" "--skip-gvisor)       FLAG_SKIP_GVISOR=true ;;"
contains "the sandbox plane is prepared before the prebuilt start" "$inner" '  prepare_sandbox_plane
  if $ENGINES_REQUESTED; then engines_prepare_for_launch; fi
  prefetch_private_models
  info "Starting containers..."'
eq "isolation label on runc says reduced" "$(sandbox_isolation_label broker skip:docker_desktop)" "hardened Docker (runc) via the sandbox broker: reduced isolation, shared host kernel"
eq "isolation label with gVisor" "$(sandbox_isolation_label migrate present)" "gVisor (runsc) via the sandbox broker"
eq "isolation label without the broker" "$(SANDBOX_MODE=docker sandbox_isolation_label docker '')" \
  "hardened Docker (runc) through the Docker API proxy (SANDBOX_MODE=docker): reduced isolation, shared host kernel"
eq "isolation label for eval" "$(sandbox_isolation_label disabled '')" "off (run_code unavailable)"

echo "== IN-8 the real installer on an existing .env (--upgrade --print-env-only) =="
if docker info >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
  work="$TMP_ROOT/upgrade"; mkdir -p "$work"
  cp "$INSTALLER" "$COMPOSE_DIR/docker-compose.yml" "$work/"
  # The seeded IMAGE_TAG is an older published image; these cases are about this release's (installer_test.sh covers
  # an image without the broker).
  export PIPESHUB_IMAGE_CAPABILITIES="sandbox-broker,secret-key-file,agent-harness"
  seed() { # deploy_type, then extra .env lines
    printf 'DEPLOY_TYPE=%s\nIMAGE_TAG=0.9.0\nSECRET_KEY=keep\nAPP_PORT=3000\nDATA_STORE=neo4j\nKV_STORE_TYPE=redis\nMESSAGE_BROKER=redis\nCOMPOSE_PROFILES=graph-neo4j,sandbox\n' "$1" >"$work/.env"
    shift
    for line in "$@"; do printf '%s\n' "$line" >>"$work/.env"; done
  }
  upgrade() { (cd "$work" && PIPESHUB_PROJECT=pxh-d1-installer bash ./install.sh --upgrade --print-env-only 2>&1); }

  # R51-COMPAT: an .env from before the broker keeps running code as it did, unless the operator opts in.
  seed slim
  out="$(upgrade)"
  contains "an .env from before the broker keeps docker (compatibility)" "$out" "SANDBOX_MODE=docker (the app"
  contains "written down" "$(cat "$work/.env")" "SANDBOX_MODE=docker"
  grep -qx 'COMPOSE_PROFILES=graph-neo4j,sandbox' "$work/.env" && pass "and starts no broker" || fail "and starts no broker"
  contains "the harness switch is written on (its default)" "$(cat "$work/.env")" "AGENT_HARNESS_WORKER_ENABLED=true"
  contains "and says how to move to the broker" "$out" "PIPESHUB_AGENT_HARNESS=on ./install.sh --upgrade"
  # The switch the first upgrade wrote is its default, not a request: the next plain upgrade keeps docker too.
  out="$(upgrade)"
  contains "a second plain upgrade keeps docker" "$out" "SANDBOX_MODE=docker (the app"
  grep -qx 'COMPOSE_PROFILES=graph-neo4j,sandbox' "$work/.env" && pass "and still starts no broker" \
    || fail "and still starts no broker"

  # Asking for the harness on this run moves the install to the broker, which its coding engines need.
  out="$(cd "$work" && PIPESHUB_AGENT_HARNESS=on PIPESHUB_PROJECT=pxh-d1-installer bash ./install.sh --upgrade --print-env-only 2>&1)"
  contains "PIPESHUB_AGENT_HARNESS=on moves a compatibility install to the broker" "$out" "moving to the sandbox broker"
  contains "with the broker's profile" "$(cat "$work/.env")" "COMPOSE_PROFILES=graph-neo4j,sandbox,sandbox-broker"
  contains "the profile stays compatibility" "$(cat "$work/.env")" "PIPESHUB_HARDENED=false"

  seed slim
  out="$(cd "$work" && PIPESHUB_HARDENED=true PIPESHUB_PROJECT=pxh-d1-installer bash ./install.sh --upgrade --print-env-only 2>&1)"
  contains "opted in, an .env from before the broker is moved to it" "$out" "moving to the sandbox broker"
  contains "it gets the broker's profile" "$(cat "$work/.env")" "COMPOSE_PROFILES=graph-neo4j,sandbox,sandbox-broker"
  [[ "$(cat "$work/.env")" != *SANDBOX_MODE=* ]] && pass "SANDBOX_MODE is not written before the broker is healthy" \
    || fail "SANDBOX_MODE is not written before the broker is healthy"

  # A fresh install (no .env): the broker, with its profile.
  rm -f "$work/.env"
  out="$(cd "$work" && PIPESHUB_PROJECT=pxh-d1-installer bash ./install.sh --yes --print-env-only </dev/null 2>&1)"
  contains "a fresh install runs code on the broker" "$(cat "$work/.env" 2>/dev/null)" "SANDBOX_MODE=broker"
  contains "with the broker's profile" "$(cat "$work/.env" 2>/dev/null)" ",sandbox,sandbox-broker"

  seed eval
  out="$(upgrade)"
  contains "eval turns run_code off" "$out" "off (run_code unavailable)"
  grep -qx 'SANDBOX_MODE=' "$work/.env" && pass "eval persists SANDBOX_MODE= (blank)" || fail "eval persists SANDBOX_MODE= (blank)"
  contains "eval drops the sandbox profile" "$(cat "$work/.env")" $'COMPOSE_PROFILES=graph-neo4j\n'

  seed slim "SANDBOX_MODE=e2b"
  out="$(upgrade)"
  contains "an explicit e2b is left alone" "$(cat "$work/.env")" "SANDBOX_MODE=e2b"
  contains "and starts no broker" "$(cat "$work/.env")" $'COMPOSE_PROFILES=graph-neo4j\n'

  seed slim "SANDBOX_MODE=broker"
  out="$(upgrade)"
  contains "a broker install reports the broker" "$out" "sandbox broker"
  contains "and keeps its profile" "$(cat "$work/.env")" "COMPOSE_PROFILES=graph-neo4j,sandbox"
else
  printf "  skip - needs a reachable Docker daemon and Compose v2 (the installer's pre-flight)\n"
fi

echo "== IN-7 static =="
if bash -n "$INSTALLER"; then pass "install.sh parses"; else fail "install.sh parses"; fi
if command -v shellcheck >/dev/null 2>&1; then
  {
    echo '#!/usr/bin/env bash'
    # Installer globals (IS_WSL, ARCH, colours) are set outside these functions.
    echo '# shellcheck disable=SC2034,SC2153,SC2154'
    for fn in "${D1_FUNCTIONS[@]}"; do extract_fn "$fn" "$INSTALLER"; done
  } >"$TMP_ROOT/d1-functions.sh"
  if out="$(shellcheck -s bash "$TMP_ROOT/d1-functions.sh" 2>&1)"; then
    pass "shellcheck: the D1 functions are clean"
  else
    fail "shellcheck: the D1 functions are clean"; printf '%s\n' "$out" | sed -n 1,40p
  fi
else
  printf "  skip - shellcheck not installed\n"
fi

passed="$(wc -l <"$PASS_FILE" | tr -d ' ')"; failed="$(wc -l <"$FAIL_FILE" | tr -d ' ')"
printf "\nResults: %s passed, %s failed\n" "$passed" "$failed"
[[ "$failed" == "0" ]]

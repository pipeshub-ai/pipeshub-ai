#!/usr/bin/env bash
# ==============================================================================
# Tests for the PipesHub installers — pure bash, no Docker, no network.
# ==============================================================================
# Covers:
#   - Syntax validity of both installer scripts (bash -n).
#   - Syntax validity of bootstrap-first-run.sh (first-run; writes PAT to a file).
#   - Root wrapper repo mode: delegates to the in-tree installer with args.
#   - Root wrapper standalone mode: downloads files (via a stubbed curl) into
#     PIPESHUB_DIR and execs the downloaded installer with args.
#   - Standalone PIPESHUB_REF resolution: explicit ref, latest-release tag, and
#     the main fallback all hit the correct download URLs.
#   - Regression guards on the in-tree installer edits (16 GB-class RAM floor,
#     host-side reachability check, health-gated "ready" banner, clone vs
#     standalone command directory, TTY-aware compose progress, generous/overridable
#     health-wait timeout).
#   - Compose app healthcheck stays reconciled with the installer's readiness
#     check (core services only; embedding excluded).
#   - Compose runtime robustness: HuggingFace offline mode is documented and
#     overridable, but not defaulted on (slim images must download on first use).
#   - env.template documents the above knobs.
#   - Image refresh policy: prebuilt installs refresh the app image by default
#     (so a cached :latest is not run forever), with opt-outs for local builds,
#     --no-pull / PIPESHUB_NO_PULL (air-gapped or keep-current), and pinned tags
#     still refresh to the exact tag.
#
# Run: bash deployment/docker-compose/tests/installer_test.sh
# ==============================================================================
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
REPO_ROOT="$(cd "$COMPOSE_DIR/../.." && pwd)"
ROOT_INSTALLER="$REPO_ROOT/install.sh"
INNER_INSTALLER="$COMPOSE_DIR/install.sh"
BOOTSTRAP="$COMPOSE_DIR/bootstrap-first-run.sh"

TMP_ROOT="$(mktemp -d)"
trap 'rm -rf "$TMP_ROOT"' EXIT
. "$SCRIPT_DIR/roomy_mac.sh"

# No Docker daemon answers (a Mac with Docker Desktop closed, a macOS runner): the installer would ask for sudo and stop.
# A stand-in answers for the daemon, which has no image, volume or container, and leaves to the real command what needs
# none: its version and reading Compose files.
if _docker="$(command -v docker)" && ! docker info >/dev/null 2>&1; then
  mkdir -p "$TMP_ROOT/no-daemon"
  cat >"$TMP_ROOT/no-daemon/docker" <<EOF
#!/usr/bin/env bash
case "\$*" in
  "compose version"*|--version*|compose*" config"*) exec $(printf '%q' "$_docker") "\$@" ;;
  "volume inspect"*|"image inspect"*|"container inspect"*) exit 1 ;;
esac
exit 0
EOF
  chmod +x "$TMP_ROOT/no-daemon/docker"; PATH="$TMP_ROOT/no-daemon:$PATH"
fi

# Counters live in files so results recorded inside ( ) subshells still count
# toward the final tally and exit status.
PASS_FILE="$TMP_ROOT/.pass"; FAIL_FILE="$TMP_ROOT/.fail"
: >"$PASS_FILE"; : >"$FAIL_FILE"
pass() { printf "  ok   - %s\n" "$1"; echo x >>"$PASS_FILE"; }
fail() { printf "  FAIL - %s\n" "$1"; echo "$1" >>"$FAIL_FILE"; }
check() { # check "desc" actual expected_substring
  if [[ "$2" == *"$3"* ]]; then pass "$1"; else
    fail "$1"; printf "         expected to contain: %s\n         got: %s\n" "$3" "$2"; fi
}

# Exact comparison: `check` matches a substring, which cannot show that something was NOT added to a value.
check_exact() { # check_exact "desc" actual expected
  if [[ "$2" == "$3" ]]; then pass "$1"; else
    fail "$1"; printf "         expected exactly: %s\n         got: %s\n" "$3" "$2"; fi
}

# Extract a top-level function definition (closing brace in column 0) from a
# script so the real implementation can be exercised in isolation.
extract_fn() { awk -v fn="$1" '$0 ~ "^"fn"\\(\\) \\{"{g=1} g{print} g&&/^\}/{exit}' "$2"; }

# The permissions of a file: GNU and BSD stat differ.
file_mode() { stat -c %a "$1" 2>/dev/null || stat -f %Lp "$1"; }

# A fake "inner installer" that records the args it was called with so we can
# assert the wrapper handed them through unchanged.
make_fake_inner() {
  local path="$1"
  mkdir -p "$(dirname "$path")"
  cat >"$path" <<'EOF'
#!/usr/bin/env bash
echo "INNER_RAN args=[$*]"
echo "PIPESHUB_INSTALL_REF=${PIPESHUB_INSTALL_REF:-}"
EOF
  chmod +x "$path"
}

# A fake curl placed on PATH for standalone-mode tests. It logs each requested
# URL to $CURL_LOG. With -o it writes a file (the inner installer or a stub
# compose file); without -o (the releases/latest fetch) it prints $RELEASE_JSON.
make_fake_curl() {
  local bindir="$1"
  mkdir -p "$bindir"
  cat >"$bindir/curl" <<'EOF'
#!/usr/bin/env bash
out=""; url=""
args=("$@")
for ((i=0; i<${#args[@]}; i++)); do
  case "${args[$i]}" in
    -o) out="${args[$((i+1))]}" ;;
    http://*|https://*) url="${args[$i]}" ;;
  esac
done
[[ -n "${CURL_LOG:-}" ]] && echo "$url" >>"$CURL_LOG"
# FAIL_URL: a URL containing it is missing on the server (curl -f exits 22).
[[ -n "${FAIL_URL:-}" && "$url" == *"$FAIL_URL"* ]] && exit 22
if [[ -n "$out" ]]; then
  case "$url" in
    *install.sh)       cp "$FAKE_INNER" "$out" ;;
    *docker-compose.yml) if [[ -n "${FAKE_COMPOSE_FILE:-}" ]]; then cp "$FAKE_COMPOSE_FILE" "$out"; else echo fake-compose >"$out"; fi ;;
    *)                 echo "x" >"$out" ;;
  esac
  exit 0
fi
printf '%s' "${RELEASE_JSON:-}"
exit 0
EOF
  chmod +x "$bindir/curl"
}

echo "== Syntax checks =="
if bash -n "$ROOT_INSTALLER" 2>/dev/null; then pass "root install.sh parses"; else fail "root install.sh parses"; fi
if bash -n "$INNER_INSTALLER" 2>/dev/null; then pass "inner install.sh parses"; else fail "inner install.sh parses"; fi
if bash -n "$BOOTSTRAP" 2>/dev/null; then pass "bootstrap-first-run.sh parses"; else fail "bootstrap-first-run.sh parses"; fi

echo "== Root wrapper: repo mode delegates with args =="
(
  work="$TMP_ROOT/repo"; mkdir -p "$work/deployment/docker-compose"
  cp "$ROOT_INSTALLER" "$work/install.sh"
  make_fake_inner "$work/deployment/docker-compose/install.sh"
  out="$(bash "$work/install.sh" alpha --yes 2>&1)"
  check "repo mode execs inner installer" "$out" "INNER_RAN"
  check "repo mode forwards args" "$out" "args=[alpha --yes]"
)

echo "== Root wrapper: standalone mode downloads + execs =="
(
  work="$TMP_ROOT/standalone"; mkdir -p "$work"
  cp "$ROOT_INSTALLER" "$work/install.sh"   # no deployment/ dir beside it -> standalone
  bindir="$TMP_ROOT/bin-latest"; make_fake_curl "$bindir"
  export FAKE_INNER="$TMP_ROOT/fake_inner.sh"; make_fake_inner "$FAKE_INNER"
  export CURL_LOG="$TMP_ROOT/curl_latest.log"; : >"$CURL_LOG"
  export RELEASE_JSON='{"tag_name":"v9.9.9"}'
  export PIPESHUB_DIR="$work/pipeshub"
  out="$(PATH="$bindir:$PATH" bash "$work/install.sh" beta 2>&1)"
  check "standalone execs downloaded installer" "$out" "INNER_RAN"
  check "standalone forwards args" "$out" "args=[beta]"
  check "standalone exports resolved release as install ref" "$out" "PIPESHUB_INSTALL_REF=v9.9.9"
  [[ -f "$PIPESHUB_DIR/docker-compose.yml" ]] && pass "compose file downloaded" || fail "compose file downloaded"
  [[ -f "$PIPESHUB_DIR/install.sh" ]] && pass "installer downloaded" || fail "installer downloaded"
  check "uses latest release tag in URL" "$(cat "$CURL_LOG")" "/v9.9.9/"
  # A release from before Qdrant's seccomp profile: its compose file names none, so none is fetched.
  [[ ! -e "$PIPESHUB_DIR/seccomp" ]] && pass "a release whose compose file names no profile downloads none" \
    || fail "a release whose compose file names no profile downloads none"
  check_exact "and asks for none" "$(grep -c seccomp "$CURL_LOG" || true)" "0"
)

echo "== Root wrapper: standalone mode downloads the files the release's compose file names =="
(
  work="$TMP_ROOT/standalone-seccomp"; mkdir -p "$work"
  cp "$ROOT_INSTALLER" "$work/install.sh"
  bindir="$TMP_ROOT/bin-seccomp"; make_fake_curl "$bindir"
  export FAKE_INNER="$TMP_ROOT/fake_inner.sh"; make_fake_inner "$FAKE_INNER"
  export CURL_LOG="$TMP_ROOT/curl_seccomp.log"; : >"$CURL_LOG"
  export RELEASE_JSON='{"tag_name":"v9.9.9"}'
  # The compose file the wrapper downloads is this tree's, so what it names is what a release of it needs.
  # By path: one environment string is capped at 128 KiB (MAX_ARG_STRLEN), and the compose file is near that.
  export FAKE_COMPOSE_FILE="$REPO_ROOT/deployment/docker-compose/docker-compose.yml"
  export PIPESHUB_DIR="$work/pipeshub"
  out="$(PATH="$bindir:$PATH" bash "$work/install.sh" 2>&1)"
  check "a compose file that names Qdrant's seccomp profile still runs the installer" "$out" "INNER_RAN"
  [[ -f "$PIPESHUB_DIR/seccomp/qdrant-io-uring.json" ]] && pass "and the profile is downloaded beside it" \
    || fail "and the profile is downloaded beside it"
  check "from the same release" "$(cat "$CURL_LOG")" "/v9.9.9/deployment/docker-compose/seccomp/qdrant-io-uring.json"

  export PIPESHUB_DIR="$work/missing"; : >"$CURL_LOG"
  ec=0; out="$(FAIL_URL=qdrant-io-uring.json PATH="$bindir:$PATH" bash "$work/install.sh" 2>&1)" || ec=$?
  [[ "$ec" -ne 0 ]] && pass "a profile the compose file names but the release lacks stops the install" \
    || fail "a profile the compose file names but the release lacks stops the install"
  check "naming the file" "$out" "Failed to download seccomp/qdrant-io-uring.json, which docker-compose.yml needs"
  check_exact "before the installer runs" "$(grep -c INNER_RAN <<<"$out" || true)" "0"
)

echo "== Root wrapper: standalone mode downloads every file the compose file bind-mounts from its own directory =="
(
  work="$TMP_ROOT/standalone-mounts"; mkdir -p "$work"
  cp "$ROOT_INSTALLER" "$work/install.sh"
  bindir="$TMP_ROOT/bin-mounts"; make_fake_curl "$bindir"
  export FAKE_INNER="$TMP_ROOT/fake_inner.sh"; make_fake_inner "$FAKE_INNER"
  export CURL_LOG="$TMP_ROOT/curl_mounts.log"; : >"$CURL_LOG"
  export RELEASE_JSON='{"tag_name":"v9.9.9"}'
  export FAKE_COMPOSE_FILE="$REPO_ROOT/deployment/docker-compose/docker-compose.yml"
  export PIPESHUB_DIR="$work/pipeshub"
  ec=0; out="$(PATH="$bindir:$PATH" bash "$work/install.sh" 2>&1)" || ec=$?
  check_exact "the install reaches the inner installer (exit status)" "$ec" "0"
  check "and the inner installer ran" "$out" "INNER_RAN"
  # A missing bind-mount source is created by Compose as a root-owned directory, and Neo4j's entrypoint (the memory wrapper)
  # then fails with "is a directory" and restarts for ever.
  [[ -f "$PIPESHUB_DIR/neo4j/memory-entrypoint.sh" ]] && pass "Neo4j's memory wrapper is downloaded beside the compose file" \
    || fail "Neo4j's memory wrapper is downloaded beside the compose file"
  check "from the same release" "$(cat "$CURL_LOG")" "/v9.9.9/deployment/docker-compose/neo4j/memory-entrypoint.sh"
  [[ -x "$PIPESHUB_DIR/neo4j/memory-entrypoint.sh" ]] && pass "and it is executable (the container runs it as its entrypoint)" \
    || fail "and it is executable (the container runs it as its entrypoint)"
  # And the tree itself: the mount source is inside the compose directory and exists there, so a clone and a download agree.
  src="$(grep -oE '^[[:space:]]*-[[:space:]]+\./neo4j/[A-Za-z0-9_./-]+:' "$REPO_ROOT/deployment/docker-compose/docker-compose.yml" | sed -E 's|^[[:space:]]*-[[:space:]]+\./||; s|:$||')"
  [[ -n "$src" && -f "$REPO_ROOT/deployment/docker-compose/$src" ]] && pass "the mounted wrapper exists in the repository beside the compose file" \
    || fail "the mounted wrapper exists in the repository beside the compose file"
  bad="$(grep -nE '^[[:space:]]*-[[:space:]]+\.\./' "$REPO_ROOT/deployment/docker-compose/docker-compose.yml" || true)"
  check_exact "no bind-mount source leaves the compose directory" "$bad" ""

  export PIPESHUB_DIR="$work/missing"; : >"$CURL_LOG"
  ec=0; out="$(FAIL_URL=neo4j/memory-entrypoint.sh PATH="$bindir:$PATH" bash "$work/install.sh" 2>&1)" || ec=$?
  [[ "$ec" -ne 0 ]] && pass "a wrapper the compose file names but the release lacks stops the install" \
    || fail "a wrapper the compose file names but the release lacks stops the install"
  check "the refusal names the wrapper" "$out" "Failed to download neo4j/memory-entrypoint.sh, which docker-compose.yml needs"
  check "the wrapper was the file requested" "$(cat "$CURL_LOG")" "neo4j/memory-entrypoint.sh"
  check_exact "and the installer did not run" "$(grep -c INNER_RAN <<<"$out" || true)" "0"
)

echo "== Root wrapper: standalone mode downloads the store overrides the release's installer names =="
(
  work="$TMP_ROOT/standalone-stores"; mkdir -p "$work"
  cp "$ROOT_INSTALLER" "$work/install.sh"
  bindir="$TMP_ROOT/bin-stores"; make_fake_curl "$bindir"
  export FAKE_INNER="$TMP_ROOT/fake_inner_stores.sh"; make_fake_inner "$FAKE_INNER"
  # As this tree's installer names them.
  grep '^PG_STORES_OVERRIDES=' "$INNER_INSTALLER" >>"$FAKE_INNER"
  export CURL_LOG="$TMP_ROOT/curl_stores.log"; : >"$CURL_LOG"
  export RELEASE_JSON='{"tag_name":"v9.9.9"}'
  export PIPESHUB_DIR="$work/pipeshub"
  out="$(PATH="$bindir:$PATH" bash "$work/install.sh" 2>&1)"
  check "an installer that names store overrides still runs" "$out" "INNER_RAN"
  for f in docker-compose.postgres-docstore.yml docker-compose.postgres-graph.yml; do
    [[ -f "$PIPESHUB_DIR/$f" ]] && pass "and $f is downloaded beside it" || fail "and $f is downloaded beside it"
    check "from the same release" "$(cat "$CURL_LOG")" "/v9.9.9/deployment/docker-compose/$f"
    [[ -f "$COMPOSE_DIR/$f" ]] && pass "and the release has it" || fail "and the release has it"
  done
  export PIPESHUB_DIR="$work/missing"
  ec=0; out="$(FAIL_URL=postgres-graph.yml PATH="$bindir:$PATH" bash "$work/install.sh" 2>&1)" || ec=$?
  [[ "$ec" -ne 0 ]] && pass "one the release lacks stops the install" || fail "one the release lacks stops the install"
  check_exact "before the installer runs" "$(grep -c INNER_RAN <<<"$out" || true)" "0"
  # A release before PostgreSQL was the default names none.
  make_fake_inner "$FAKE_INNER"; : >"$CURL_LOG"; export PIPESHUB_DIR="$work/older"
  PATH="$bindir:$PATH" bash "$work/install.sh" >/dev/null 2>&1
  check_exact "a release whose installer names no store override downloads none" "$(grep -c postgres "$CURL_LOG" || true)" "0"
)

echo "== Root wrapper: PIPESHUB_REF override wins =="
(
  work="$TMP_ROOT/ref"; mkdir -p "$work"
  cp "$ROOT_INSTALLER" "$work/install.sh"
  bindir="$TMP_ROOT/bin-ref"; make_fake_curl "$bindir"
  export FAKE_INNER="$TMP_ROOT/fake_inner.sh"
  export CURL_LOG="$TMP_ROOT/curl_ref.log"; : >"$CURL_LOG"
  export RELEASE_JSON='{"tag_name":"v9.9.9"}'   # should be ignored
  export PIPESHUB_REF="my-branch"
  export PIPESHUB_DIR="$work/pipeshub"
  out="$(PATH="$bindir:$PATH" bash "$work/install.sh" 2>&1)"
  log="$(cat "$CURL_LOG")"
  check "explicit ref used in URL" "$log" "/my-branch/"
  check "standalone exports PIPESHUB_REF as install ref" "$out" "PIPESHUB_INSTALL_REF=my-branch"
  if [[ "$log" == *"/v9.9.9/"* ]]; then fail "explicit ref must not fall back to release"; else pass "explicit ref overrides release tag"; fi
)

echo "== Root wrapper: --version on a new install brings that release's files =="
for named in 1.2.3 1.2.3-slim 2.0.0-rc.4-slim v2.0.0-rc.4-slim; do
  (
    work="$TMP_ROOT/new-$named"; mkdir -p "$work"; cp "$ROOT_INSTALLER" "$work/install.sh"
    bindir="$TMP_ROOT/bin-new-$named"; make_fake_curl "$bindir"; unset PIPESHUB_REF PIPESHUB_DIR
    export FAKE_INNER="$TMP_ROOT/fake_inner.sh" CURL_LOG="$TMP_ROOT/curl_new-$named.log" RELEASE_JSON='{"tag_name":"v9.9.9"}'
    out="$(cd "$work" && PATH="$bindir:$PATH" bash ./install.sh --version "$named" 2>&1)"
    release="${named%-slim}"
    check "a new install of $named uses its own files" "$out" "PIPESHUB_INSTALL_REF=v${release#v}"
    check_exact "and none of the latest release's ($named)" "$(grep -c '/v9.9.9/' "$CURL_LOG" || true)" "0"
  )
done

echo "== Root wrapper: run inside the install folder =="
(
  bindir="$TMP_ROOT/bin-inside"; make_fake_curl "$bindir"; unset PIPESHUB_REF PIPESHUB_DIR
  export FAKE_INNER="$TMP_ROOT/fake_inner.sh" CURL_LOG="$TMP_ROOT/curl_inside.log" RELEASE_JSON='{"tag_name":"v9.9.9"}'
  # What the 1.x one-line installer leaves: these three files.
  work="$TMP_ROOT/inside/pipeshub"; mkdir -p "$work"; echo "IMAGE_TAG=1.3.0" >"$work/.env"; echo old >"$work/docker-compose.yml"
  make_fake_inner "$work/install.sh"
  # The release's own installer saves the version it started; without that the old files are put back.
  FAKE_INNER="$TMP_ROOT/fake_inner_saves.sh"; make_fake_inner "$FAKE_INNER"; echo 'echo "IMAGE_TAG=2.0.0" >"$(dirname "$0")/.env"' >>"$FAKE_INNER"
  out="$(cd "$work" && PATH="$bindir:$PATH" bash -s -- --upgrade --version 2.0.0 <"$ROOT_INSTALLER" 2>&1)"
  check "an upgrade run there takes the release it names" "$out" "PIPESHUB_INSTALL_REF=v2.0.0"
  check_exact "and replaces that install's files" "$(cat "$work/docker-compose.yml")" "fake-compose"
  [[ ! -e "$work/pipeshub" ]] && pass "and makes no second install below it" || fail "and makes no second install below it"
  # The same files in a copy of the repository are the operator's to update.
  work="$TMP_ROOT/inside-clone/deployment/docker-compose"; mkdir -p "$work"; echo "IMAGE_TAG=1.3.0" >"$work/.env"; echo old >"$work/docker-compose.yml"
  make_fake_inner "$work/install.sh"; cp "$ROOT_INSTALLER" "$TMP_ROOT/inside-clone/install.sh"
  ec=0; out="$(cd "$work" && PATH="$bindir:$PATH" bash -s -- --upgrade --version 2.0.0 <"$ROOT_INSTALLER" 2>&1)" || ec=$?
  check "a copy of the repository is refused" "$ec $out" "1 "
  check "saying what to run instead" "$out" "./install.sh --upgrade here"
  check_exact "with nothing changed" "$(cat "$work/docker-compose.yml") $(ls "$work" | wc -l | tr -d ' ')" "old 2"
)

check "an unreadable release names the rate limit" "$(cat "$ROOT_INSTALLER")" "limit of 60 requests"

echo "== Root wrapper: standalone mode rejects local builds =="
(
  work="$TMP_ROOT/standalone-build"; mkdir -p "$work"
  cp "$ROOT_INSTALLER" "$work/install.sh"
  set +e
  out="$(cd "$work" && bash ./install.sh --build 2>&1)"
  ec=$?
  check "standalone --build names the clone path" "$out" "Clone the repository"
  if [[ "$ec" -ne 0 ]]; then pass "standalone --build exits non-zero"; else fail "standalone --build exits non-zero"; fi
  out="$(cd "$work" && PIPESHUB_IMAGE_SOURCE=local bash ./install.sh 2>&1)"
  ec=$?
  check "standalone local image source is rejected" "$out" "PIPESHUB_IMAGE_SOURCE=local"
  if [[ "$ec" -ne 0 ]]; then pass "standalone local image source exits non-zero"; else fail "standalone local image source exits non-zero"; fi
)

echo "== Root wrapper: no release found stops, never main =="
(
  work="$TMP_ROOT/main"; mkdir -p "$work"
  cp "$ROOT_INSTALLER" "$work/install.sh"
  bindir="$TMP_ROOT/bin-main"; make_fake_curl "$bindir"
  export FAKE_INNER="$TMP_ROOT/fake_inner.sh"
  export CURL_LOG="$TMP_ROOT/curl_main.log"; : >"$CURL_LOG"
  export RELEASE_JSON=''   # no release found
  unset PIPESHUB_REF
  export PIPESHUB_DIR="$work/pipeshub"
  ec=0; out="$(PATH="$bindir:$PATH" bash "$work/install.sh" 2>&1)" || ec=$?
  [[ "$ec" -ne 0 ]] && pass "no release found: stops" || fail "no release found: stops"
  check "naming how to choose a version" "$out" "PIPESHUB_REF="
  [[ "$(cat "$CURL_LOG")" != */main/* ]] && pass "and never downloads main" || fail "and never downloads main"
)

echo "== Making a password ends =="
# A caller that ignores SIGPIPE (Python, some service managers) hands that down. A tr that reads /dev/urandom without end
# is then stopped by nothing on macOS, where it does not mind a closed pipe.
no_sigpipe() { # args: command -> runs it so, and ends it and all it started after 10 seconds
  perl -e '$SIG{PIPE} = "IGNORE"; my $pid = fork; if (!$pid) { setpgrp(0, 0); exec @ARGV }
    $SIG{ALRM} = sub { kill "KILL", -$pid }; alarm 10; waitpid $pid, 0' "$@" 2>/dev/null
}
for bytes in 32 7; do
  # Nothing may be printed for a run that was ended: what came by then can be long enough.
  out="$(no_sigpipe bash -c "$(extract_fn gen_secret "$INNER_INSTALLER")"$'\n'"gen_secret $bytes && echo ' ended'")"
  check_exact "$bytes bytes with SIGPIPE ignored: as many in hex" "$(grep -cE "^[0-9a-f]{$((bytes * 2))} ended\$" <<<"$out")" 1
done
for script in "$INNER_INSTALLER" "$COMPOSE_DIR"/scripts/*.sh "$REPO_ROOT/deployment/helm/local-setup-kind-cluster.sh"; do
  grep -nE "tr -dc .*< */dev/urandom" "$script" >/dev/null && fail "${script##*/} reads no endless input for a password" \
    || pass "${script##*/} reads no endless input for a password"
done

echo "== In-tree installer: regression guards =="
inner="$(cat "$INNER_INSTALLER")"
check "RAM floor is 16 GB-class (15000 MB)" "$inner" "_RAM_MIN_MB=15000"
check "host-side reachability check present" "$inner" "check_host_reachable"
check "host reachability gates readiness" "$inner" "CONTAINER_HEALTHY && \$HOST_REACHABLE"
check "ready banner is health-gated" "$inner" "PipesHub AI is ready!"
check "not-ready banner exists" "$inner" "not confirmed ready yet"
if grep -qE '^[[:space:]]*(clear\b|tput[[:space:]]+clear)' "$INNER_INSTALLER" "$ROOT_INSTALLER"; then
  fail "banner must not clear the screen"
else
  pass "banner must not clear the screen"
fi
check "banner prints wrapper git ref" "$inner" 'PIPESHUB_INSTALL_REF'
check "banner clone uses repo-root wrapper" "$inner" "From the repository root"
check "banner standalone warns curl does not cd" "$inner" "curl | bash does not cd your shell"
check "banner cds before ./install.sh" "$inner" 'cd %q'
check "banner cd is a preamble not bound to --stop" "$inner" 'cd %q\n\n'
check "banner collapses equal paths to Directory" "$inner" 'Directory:'
check "banner shows Files and Commands when they diverge" "$inner" 'Files:'
check "banner uses resolve_banner_dirs" "$inner" "resolve_banner_dirs"
check "profile repair on reuse present" "$inner" "Repairing to"
check "cross-directory guard present" "$inner" "Existing deployment detected"
check "separate-instance prompt present" "$inner" "Install a separate instance here"
check "--yes never auto-creates a second stack" "$inner" "never invents a second stack"
check "--yes without PIPESHUB_PROJECT manages existing" "$inner" "Non-interactive (--yes): managing the existing"
check "PIPESHUB_PROJECT is documented" "$inner" "PIPESHUB_PROJECT"
check "persists COMPOSE_PROJECT_NAME into .env" "$inner" 'COMPOSE_PROJECT_NAME=${PROJECT_NAME}'
check "validates resolved project name" "$inner" 'require_valid_project_name "$PROJECT_NAME"'
check "pinned-name migration heads-up present" "$inner" "warn_pinned_container_rename"
check "pinned-name heads-up mentions compose exec" "$inner" "Replace docker exec / docker logs of the old container name"
check "reuse-path port check present" "$inner" "is already in use by another process"
check "unset DATA_STORE defaults to neo4j" "$inner" "defaulting to Neo4j (no existing graph data found)"
check "unset DATA_STORE reuses arango volume" "$inner" "reusing the existing ArangoDB data volume"
check "unset DATA_STORE reuses neo4j volume" "$inner" "reusing the existing Neo4j data volume"
check "ambiguous both-volumes still errors" "$inner" "data volumes for BOTH graph"
check "lost graph password guidance" "$inner" "cannot be recovered"
check "summary graph DB fallback is honest" "$inner" '_graph_db="${DATA_STORE:-(unset)}"'
check ".env locked to owner-only" "$inner" 'chmod 600 "$ENV_FILE"'
check ".env chmod failure is fatal" "$inner" "Could not restrict permissions"
check ".env chmod is guarded" "$inner" '&& ! chmod 600 "$ENV_FILE"; then'
check ".env chmod failure calls die" "$inner" 'die "Could not restrict permissions on $ENV_FILE"'
check ".env backup locked to owner-only" "$inner" 'chmod 600 "$_backup"'
check "crash-loop wait has 90s startup grace" "$inner" "ELAPSED >= 90"
# Compose progress and the health spinner share one _is_tty. The mapping
# (true→tty, false→plain) is exercised via extract_fn below — grepping for
# both strings would stay green if the branches were swapped.
check "progress flag applied to compose up/pull" "$inner" 'docker compose "${_PROGRESS[@]}"'
check "progress decision uses the testable helper" "$inner" 'resolve_compose_progress "$_is_tty"'
check "one TTY flag for progress and health spinner" "$inner" '_is_tty=false; [[ -t 1 ]] && _is_tty=true'
# First start (embedding model download + cold stack) can edge past 5 min; the
# default must be generous and overridable so it does not falsely report failure.
check "health wait default is 420s and overridable" "$inner" 'HEALTH_WAIT_SECS="${HEALTH_WAIT_SECS:-420}"'
# Health wait: clean single-line spinner on TTY, sparse heartbeat when captured,
# and a final probe so a last-interval pass is not reported as a failure.
check "health wait has a TTY spinner (in-place)" "$inner" '\r  ${CYAN}%s${RESET} Starting services'
check "health wait has sparse heartbeat for captured output" "$inner" "still starting (%ds / %ds)"
if [[ "$inner" == *"Waiting... %ds elapsed"* ]]; then fail "old per-interval Waiting spam removed"; else pass "old per-interval Waiting spam removed"; fi
check "health wait runs a final probe after the loop" "$inner" 'if ! $CONTAINER_HEALTHY && app_is_healthy; then'
check "readiness probe factored into app_is_healthy" "$inner" "app_is_healthy() {"
# A restart-looping container must be detected and reported as the cause, with
# cause-neutral, actionable guidance — NOT a hard-coded "it's OOM" claim, since a
# repeatedly restarting container may be crashing (exit 139) rather than OOM-killed.
check "health wait detects crash loops" "$inner" "crash_looping_containers"
check "crash loop reported as the failure cause" "$inner" "keeps restarting"
check "crash loop guidance is cause-neutral (137 vs 139)" "$inner" "exit 137"
check "crash loop guidance covers segfault/corruption" "$inner" "exit 139"
check "eval is a deploy type" "$inner" 'prompt_choice DEPLOY_TYPE "Deployment type?" "$(saved_choice DEPLOY_TYPE slim)" "slim" "full" "eval"'
check "eval forces Neo4j even if an Arango volume exists" "$inner" 'Eval requires Neo4j'
# Must not revert to asserting OOM as the definitive cause.
if [[ "$inner" == *"almost always host memory pressure"* ]]; then
  fail "crash-loop message must not assert OOM as the certain cause"
else
  pass "crash-loop message does not over-assert OOM"
fi

echo "== Compose: app healthcheck reconciled with installer =="
compose="$(cat "$COMPOSE_DIR/docker-compose.yml")"
check "app healthcheck gates on core services" "$compose" "required=('query','connector','indexing','docling')"
check "sandbox image is profile-gated" "$compose" 'profiles: ["sandbox"]'
check "eval skip slackbot env is wired" "$compose" "PIPESHUB_SKIP_SLACKBOT"
echo "== Installer: standalone MongoDB converts before the stack starts =="
# The conversion itself runs against Docker in mongodb_replset_test.sh.
_migrate_line="$(grep -n '^ *migrate_mongo_to_replset$' "$INNER_INSTALLER" | sed -n 1p | cut -d: -f1)"
_start_line="$(grep -n 'compose_up_with_mongo_heal "up"' "$INNER_INSTALLER" | tail -1 | cut -d: -f1)"
if [[ -n "$_migrate_line" && -n "$_start_line" && "$_migrate_line" -lt "$_start_line" ]]; then
  pass "installer converts MongoDB before compose up"
else
  fail "installer converts MongoDB before compose up"
fi
check "base compose runs MongoDB as replica set rs0" "$compose" '- --replSet'
check "base compose app uses the replica-set URI" "$compose" 'replicaSet=rs0'
echo "== Compose: Hub slim empty ints are unset before start =="
# Compose ${KEY:-} injects "". Hub slim int(os.getenv(KEY, default)) crashes
# on that. The app entrypoint must unset blanks so the key is absent.
compose="$(cat "$COMPOSE_DIR/docker-compose.yml")"
check "app entrypoint unsets blank Hub-int env" "$compose" 'printenv "$$k"'
_hub_int_keys=(
  MAX_CONCURRENT_PARSING
  MAX_CONCURRENT_INDEXING
  MAX_PENDING_INDEXING_TASKS
  EMBEDDING_SERVER_MAX_CONCURRENCY
  EMBEDDING_BATCH_CONCURRENCY
)
for _k in "${_hub_int_keys[@]}"; do
  check "entrypoint lists ${_k}" "$compose" "$_k"
  if grep -E "^[[:space:]]+- ${_k}=\\\$\\{${_k}:-[0-9]+\\}[[:space:]]*$" <<<"$compose" >/dev/null; then
    fail "${_k} must not pin a numeric Compose default (caps new images)"
  else
    pass "${_k} is not numeric-defaulted"
  fi
done
if [[ "$inner" == *$'\nMAX_CONCURRENT_PARSING=5\n'* ]]; then
  fail "installer must not pin MAX_CONCURRENT_PARSING=5"
else
  pass "installer does not pin parse concurrency 5"
fi
if [[ "$inner" == *$'\nMAX_CONCURRENT_INDEXING=7\n'* ]]; then
  fail "installer must not pin MAX_CONCURRENT_INDEXING=7"
else
  pass "installer does not pin index concurrency 7"
fi
if [[ "$inner" == *$'\nMAX_PENDING_INDEXING_TASKS=28\n'* ]]; then
  fail "installer must not pin MAX_PENDING_INDEXING_TASKS=28"
else
  pass "installer does not pin pending indexing tasks 28"
fi
if [[ "$inner" == *$'\nEMBEDDING_SERVER_MAX_CONCURRENCY=2\n'* ]]; then
  fail "installer must not pin EMBEDDING_SERVER_MAX_CONCURRENCY=2"
else
  pass "installer does not pin embedding concurrency 2"
fi
if [[ "$inner" == *$'\nEMBEDDING_BATCH_CONCURRENCY=5\n'* ]]; then
  fail "installer must not pin EMBEDDING_BATCH_CONCURRENCY=5"
else
  pass "installer does not pin embedding batch concurrency 5"
fi
if [[ "$inner" == *$'\nMAX_CONCURRENT_PARSING=\n'* ]]; then
  fail "installer must not write empty MAX_CONCURRENT_PARSING="
else
  pass "installer does not write empty MAX_CONCURRENT_PARSING="
fi
check "wizard port scan skips this project's own port" "$inner" 'port_in_use "$APP_PORT" 2>/dev/null && ! port_owned_by_project "$APP_PORT"'
check "reconfigure seeds port from existing .env" "$inner" 'env_unquoted APP_PORT "$DEFAULT_APP_PORT"'
check "reconfigure keeps the private-address switch" "$inner" 'get_existing_val PIPESHUB_BLOCK_PRIVATE_ADDRESSES'
check "the private-address switch is written to .env" "$inner" 'optional_env_line PIPESHUB_BLOCK_PRIVATE_ADDRESSES'
check "reconfigure keeps the page-fetch proxy switch" "$inner" 'get_existing_val PIPESHUB_WEB_FETCH_VIA_PROXY'
check "the page-fetch proxy switch is written to .env" "$inner" 'optional_env_line PIPESHUB_WEB_FETCH_VIA_PROXY'
check "the page-render switch in .env reaches the app" "$(cat "$REPO_ROOT/deployment/docker-compose/docker-compose.yml")" 'WEB_FETCH_RENDER_JS=${WEB_FETCH_RENDER_JS:-}'
# The installer reads .env at load time (ARANGO_MEMORY_LIMIT_WAS), so every helper that read uses must be
# defined above that line: replay the file's function definitions in order up to it, then the line itself.
_load_env="$(mktemp)"
printf 'export ARANGO_MEMORY_LIMIT=6g\n' >"$_load_env"
_load_defs="$(awk '/^ARANGO_MEMORY_LIMIT_WAS=/{exit} f{print; if (/^\}/) f=0; next} /^[A-Za-z_][A-Za-z0-9_]*\(\) *\{/{print; if (!/\}[[:space:]]*$/) f=1}' "$INNER_INSTALLER")"
_load_line="$(grep -m1 '^ARANGO_MEMORY_LIMIT_WAS=' "$INNER_INSTALLER")"
_load_out="$(ENV_FILE="$_load_env" bash -c "$_load_defs"$'\n'"$_load_line"$'\n''printf %s "$ARANGO_MEMORY_LIMIT_WAS"' 2>&1)"
check "the load-time .env read works with the helpers defined above it" "[$_load_out]" "[6g]"
rm -f "$_load_env"
check "reconfigure keeps Qdrant's memory limit" "$inner" 'get_existing_val QDRANT_MEMORY_LIMIT'
# install.sh supports bash 3.2 (macOS); case-conversion expansions need bash 4.
if grep -vE '^[[:space:]]*#' "$INNER_INSTALLER" | grep -E '\$\{[A-Za-z_0-9]+(,,?|\^\^?)[^}]*\}' >/dev/null; then
  fail "installer uses no bash-4 case conversion (\${v,,} / \${v^^})"
else
  pass "installer uses no bash-4 case conversion"
fi
check "Qdrant's memory limit is written to .env" "$inner" 'optional_env_line QDRANT_MEMORY_LIMIT'
if [[ "$compose" == *"container_name:"* ]]; then
  fail "compose must not pin container_name (blocks a second project)"
else
  pass "compose does not pin container_name"
fi
if [[ "$compose" == *"pipeshub-ai_network"* ]]; then
  fail "compose must not pin the network name (blocks a second project)"
else
  pass "compose does not pin the network name"
fi
# embedding may be absent or 'unhealthy' for minutes on first run; gating the app
# container on it leaves docker ps perpetually 'unhealthy' while the app works.
if [[ "$compose" == *"s.get('embedding') in ('healthy','starting')"* ]]; then
  fail "embedding must not gate app container health"
else
  pass "embedding excluded from app container health gate"
fi
# HuggingFace offline mode is optional. Defaulting it on breaks slim images,
# which download the embedding model on first use. Sparse BM25 loads cache-first
# in Python so air-gapped hosts do not hang.
if [[ "$compose" == *'HF_HUB_OFFLINE=${HF_HUB_OFFLINE:-1}'* ]]; then
  fail "HF_HUB_OFFLINE must not default to 1 (breaks slim first-use download)"
else
  pass "HF_HUB_OFFLINE is not defaulted on"
fi
check "HF hub offline is overridable" "$compose" 'HF_HUB_OFFLINE=${HF_HUB_OFFLINE:-}'
check "transformers offline is overridable" "$compose" 'TRANSFORMERS_OFFLINE=${TRANSFORMERS_OFFLINE:-}'
# Guard against a non-overridable hard-coded offline flag.
if [[ "$compose" == *"HF_HUB_OFFLINE=1"$'\n'* || "$compose" == *"- HF_HUB_OFFLINE=1 "* ]]; then
  fail "HF_HUB_OFFLINE must be overridable, not hard-coded"
else
  pass "HF_HUB_OFFLINE is not hard-coded"
fi

echo "== env.template documents runtime robustness knobs =="
envtmpl="$(cat "$COMPOSE_DIR/env.template")"
check "env.template documents HF_HUB_OFFLINE" "$envtmpl" "HF_HUB_OFFLINE"
check "env.template documents TRANSFORMERS_OFFLINE" "$envtmpl" "TRANSFORMERS_OFFLINE"
check "env.template documents COMPOSE_PROJECT_NAME" "$envtmpl" "COMPOSE_PROJECT_NAME"
if [[ "$envtmpl" == *$'\nMAX_CONCURRENT_PARSING=5\n'* ]]; then
  fail "env.template must not pin MAX_CONCURRENT_PARSING=5"
else
  pass "env.template does not pin parse concurrency 5"
fi
if [[ "$envtmpl" == *$'\nMAX_CONCURRENT_INDEXING=7\n'* ]]; then
  fail "env.template must not pin MAX_CONCURRENT_INDEXING=7"
else
  pass "env.template does not pin index concurrency 7"
fi
if [[ "$envtmpl" == *$'\nMAX_PENDING_INDEXING_TASKS=28\n'* ]]; then
  fail "env.template must not pin MAX_PENDING_INDEXING_TASKS=28"
else
  pass "env.template does not pin pending indexing tasks 28"
fi

echo "== OAuth device / DCR launch defaults =="
envtmpl="$(cat "$COMPOSE_DIR/env.template")"
compose="$(cat "$COMPOSE_DIR/docker-compose.yml")"
check "env.template documents PIPESHUB_ENABLE_DCR" "$envtmpl" "PIPESHUB_ENABLE_DCR"
check "env.template documents PIPESHUB_ENABLE_DEVICE_GRANT" "$envtmpl" "PIPESHUB_ENABLE_DEVICE_GRANT"
check "env.template names pipeshub_device_client_id" "$envtmpl" "pipeshub_device_client_id"
if grep -qE '^PIPESHUB_ENABLE_DCR=false' "$COMPOSE_DIR/env.template"; then
  fail "env.template must not disable DCR by default"
else
  pass "env.template does not disable DCR by default"
fi
if grep -qE '^PIPESHUB_ENABLE_DEVICE_GRANT=false' "$COMPOSE_DIR/env.template"; then
  fail "env.template must not disable device grant by default"
else
  pass "env.template does not disable device grant by default"
fi
check "compose wires PIPESHUB_ENABLE_DCR" "$compose" 'PIPESHUB_ENABLE_DCR=${PIPESHUB_ENABLE_DCR:-}'
check "compose wires PIPESHUB_ENABLE_DEVICE_GRANT" "$compose" 'PIPESHUB_ENABLE_DEVICE_GRANT=${PIPESHUB_ENABLE_DEVICE_GRANT:-}'
check "compose passes the published port to the app" "$compose" 'APP_PORT=${APP_PORT:-3000}'
check "compose passes the OAuth issuer override to the app" "$compose" 'OAUTH_ISSUER=${OAUTH_ISSUER:-}'

echo "== In-tree installer: crash-loop detection (real function) =="
eval "$(extract_fn crash_looping_containers "$INNER_INSTALLER")"
eval "$(extract_fn restarts_this_run "$INNER_INSTALLER")"
(
  CRASH_LOOP_THRESHOLD=4
  PROJECT_NAME="pipeshub-ai"
  docker() {
    case "$1 $2" in
      "ps -aq") echo c1; echo c2; return 0 ;;
    esac
    case "$*" in
      *c1*RestartCount*Running*) echo 7 true T0 ;; *c1*RestartCount*StartedAt*) echo "7 ${C1_STARTED:-T1}" ;;
      *c1*RestartCount*) echo 7 ;; *c1*Name*) echo /mongodb ;; *c1*ExitCode*) echo 139 ;;
      *c2*RestartCount*Running*) echo 1 true T0 ;; *c2*RestartCount*StartedAt*) echo 1 T1 ;;
      *c2*RestartCount*) echo 1 ;; *c2*Name*) echo /redis ;; *c2*ExitCode*) echo 0 ;;
    esac
  }
  out="$(crash_looping_containers)"
  check "reports container above restart threshold" "$out" "mongodb (7 restarts"
  check "report includes last exit code" "$out" "last exit 139"
  if [[ "$out" == *redis* ]]; then fail "must ignore containers under threshold"; else pass "ignores containers under threshold"; fi
  # Restarts from before this run started anything are not a crash loop now.
  eval "$(extract_fn snapshot_restarts "$INNER_INSTALLER")"
  snapshot_restarts
  out="$(crash_looping_containers)"
  if [[ -z "$out" ]]; then pass "restarts from before this run are not a crash loop"; else fail "restarts from before this run are not a crash loop ($out)"; fi
  _RESTART_BASELINE="c1 3 true T0"
  out="$(crash_looping_containers)"
  check "restarts since the baseline still count" "$out" "mongodb (4 restarts"
  _RESTART_BASELINE="c9 50 true T0"
  out="$(crash_looping_containers)"
  check "a container the run created counts all its restarts" "$out" "mongodb (7 restarts"
  # Docker resets the count when it starts a stopped container: what it shows since is all this run's.
  _RESTART_BASELINE="c1 100 false T0"
  out="$(crash_looping_containers)"
  check "a stopped container the run started counts from zero" "$out" "mongodb (7 restarts"
  # Not started during the run (same start time): its count is history, even when it was stopped.
  _RESTART_BASELINE="c1 7 false T1"
  out="$(C1_STARTED=T1 crash_looping_containers)"
  if [[ -z "$out" ]]; then pass "a container the run did not start is not a crash loop"; else fail "a container the run did not start is not a crash loop ($out)"; fi
)
# The checks above eval the functions on their own; the script runs top to bottom, so the order matters too.
snap_def="$(grep -n '^snapshot_restarts()' "$INNER_INSTALLER" | cut -d: -f1)"
first_call="$(grep -n '^  prepare_mongo_for_launch$' "$INNER_INSTALLER" | sed -n 1p | cut -d: -f1)"
if [[ -n "$snap_def" && -n "$first_call" && "$snap_def" -lt "$first_call" ]]; then pass "snapshot_restarts is defined before the launch uses it"; else fail "snapshot_restarts is defined before the launch uses it ($snap_def vs $first_call)"; fi
resets="$(grep -c '^_RESTART_BASELINE=""' "$INNER_INSTALLER")"
check_exact "the baseline is reset once, before the snapshot, not after the stack starts" "$resets" "1"

echo "== In-tree installer: damaged Redis append-only log (real function) =="
eval "$(extract_fn repair_redis_aof "$INNER_INSTALLER")"
eval "$(extract_fn external_store_override "$INNER_INSTALLER")"
eval "$(extract_fn redis_volume_unused "$INNER_INSTALLER")"
redis_aof_case() { # args: logs flag_yes reply -> prints "rc=N" then the docker calls, one per line
  (
    PROJECT_NAME="pipeshub-ai" REDIS_AOF_HEAL_TRIED=false FLAG_YES="$2" BOLD="" RESET=""
    REDIS_AOF_MANIFEST=/data/appendonlydir/appendonly.aof.manifest MONGO_BACKUP_DIR="$TMP_ROOT/redis-backups"
    REDIS_LOGS="$1" CALLS="$TMP_ROOT/redis-calls"; : >"$CALLS"
    warn() { :; }; success() { :; }; info() { :; }
    docker() {
      echo "$*" >>"$CALLS"
      case "$1" in
        ps)
          if [[ "$2" == -aq ]]; then echo r1; return 0; fi
          # A container that starts on the volume while the operator answers shows up only after the copy.
          if [[ -n "${HOLDER_AFTER_COPY:-}" ]] && grep -q 'entrypoint tar' "$CALLS"; then echo r2; return 0; fi
          [[ -z "${PS_FAIL:-}" ]] ;;
        logs) printf '%s\n' "$REDIS_LOGS"; return 0 ;;
        inspect)
          case "$*" in
            *StartedAt*) echo 2026-12-02T12:00:00Z ;; *Mounts*) echo pipeshub-ai_redis_data ;; *) echo redis:7.4.12-bookworm ;;
          esac
          return 0 ;;
        stop) return 0 ;;
        run)
          if [[ "$*" == *--fix* ]]; then echo "fix-stdin=$(cat)" >>"$CALLS"; return 0; fi
          if [[ "$*" == *tar* ]]; then echo backup-bytes; return 0; fi
          echo "AOF analyzed: filename=appendonly.aof.100.incr.aof, size=40497152, ok_up_to=40495624, ok_up_to_line=3582685, diff=1528"
          return 1 ;;
      esac
    }
    # "<closed>" stands for no terminal: stdin at end of file, so read fails.
    rc=0
    if [[ "$3" == "<closed>" ]]; then repair_redis_aof </dev/null >/dev/null || rc=$?
    else repair_redis_aof <<<"$3" >/dev/null || rc=$?; fi
    echo "rc=$rc"; echo "cut=${_REDIS_AOF_CUT:-} backup=${_REDIS_AOF_BACKUP:-}"; cat "$CALLS"
  )
}
damaged="Bad file format reading the append only file appendonly.aof.100.incr.aof: make a backup of your AOF file"
out="$(redis_aof_case "Ready to accept connections tcp" false "")"
check "a healthy Redis log is left alone" "$out" "rc=1"
if [[ "$out" == *stop* || "$out" == *run* ]]; then fail "a healthy Redis is neither stopped nor checked"; else pass "a healthy Redis is neither stopped nor checked"; fi
out="$(redis_aof_case "$damaged" true "")"
check "only the log since Redis last started is read" "$out" "logs --since 2026-12-02T12:00:00Z r1"
check "--yes does not cut the log" "$out" "rc=1"
if [[ "$out" == *--fix* ]]; then fail "--yes never runs --fix"; else pass "--yes never runs --fix"; fi
out="$(redis_aof_case "$damaged" false "n")"
if [[ "$out" == rc=1* && "$out" != *--fix* ]]; then pass "declining leaves the log as it is"; else fail "declining leaves the log as it is"; fi
out="$(redis_aof_case "$damaged" false "<closed>")"
if [[ "$out" == rc=1* && "$out" != *--fix* ]]; then pass "no terminal to answer leaves the log as it is"; else fail "no terminal to answer leaves the log as it is"; fi
out="$(redis_aof_case "$damaged" false "maybe")"
if [[ "$out" == rc=1* && "$out" != *--fix* ]]; then pass "an answer that is not yes leaves the log as it is"; else fail "an answer that is not yes leaves the log as it is"; fi
out="$(PS_FAIL=1 redis_aof_case "$damaged" false "")"
if [[ "$out" == rc=1* && "$out" != *--fix* ]]; then pass "a failed check for other users of the volume leaves the log as it is"; else fail "a failed check for other users of the volume leaves the log as it is"; fi
out="$(HOLDER_AFTER_COPY=1 redis_aof_case "$damaged" false "")"
if [[ "$out" == rc=1* && "$out" != *--fix* ]]; then pass "a container that starts during the prompt stops the cut"; else fail "a container that starts during the prompt stops the cut"; fi
out="$(redis_aof_case "$damaged" false "yes")"
check "an explicit yes repairs the log" "$out" "rc=0"
out="$(redis_aof_case "$damaged" false "")"
check "accepting repairs the log" "$out" "rc=0"
check "the log is copied before it is cut" "$(grep -n 'entrypoint tar\|--fix' <<<"$out" | sed -n 1p)" "--entrypoint tar"
check "the copy mounts the volume read-only" "$out" "pipeshub-ai_redis_data:/data:ro"
check "the copy's container keeps no log of the stream" "$(grep 'entrypoint tar' <<<"$out")" "--log-driver none"
check "--fix is answered yes" "$out" "fix-stdin=y"
backups=("$TMP_ROOT"/redis-backups/redis-aof-pipeshub-ai-*.tar)
check "the copy is kept in the backups folder" "$(cat "${backups[0]}" 2>/dev/null)" "backup-bytes"
check "a repair records what it cut and where the copy is" "$(redis_aof_case "$damaged" false "")" "cut=1528 backup=$TMP_ROOT/redis-backups/redis-aof-pipeshub-ai-"
check "a declined one records nothing" "$(redis_aof_case "$damaged" false "n")" "cut= backup="

eval "$(extract_fn stop_if_interrupted "$INNER_INSTALLER")"
eval "$(extract_fn compose_up_with_mongo_heal "$INNER_INSTALLER")"
(
  # MongoDB's tunable is applied and the stack still fails: Redis's repair is offered before giving up.
  UPS=0
  compose_up() { UPS=$(( UPS + 1 )); echo "up#${UPS}:$*"; (( UPS >= 3 )); }
  apply_mongo_rseq_tunable() { return 0; }
  repair_redis_aof() { echo "redis-repair-offered"; return 0; }
  compose_logs_tail() { :; }; error() { :; }; warn() { :; }; success() { :; }
  rc=0; out="$(compose_up_with_mongo_heal "up --build" --build)" || rc=$?
  check "after MongoDB's tunable, a damaged Redis is still repaired" "$out" "redis-repair-offered"
  check_exact "and the stack starts on the retry" "$rc" "0"
  check "the retry after MongoDB's tunable still builds" "$out" "up#2:--build"
  check "the retry after Redis's repair still builds" "$out" "up#3:--build"
)

echo "== In-tree installer: a start from cached images builds nothing =="
# On an offline host `up` must not build: the builds fetch from the internet. Compose rebuilds a pull_policy: build image
# on every `up`, even when its tag is present (docs.docker.com/reference/compose-file/container-spec/#pull_policy).
_pg_policy="$(awk '/^  [A-Za-z0-9_.-]+:/ { cur = $1; sub(":", "", cur) } cur == "postgres" && /^    pull_policy:/ { print FILENAME ": " $0 }' \
  "$COMPOSE_DIR"/docker-compose*.yml)"
check_exact "the postgres image is built only when its revision's tag is missing (no pull_policy)" "$_pg_policy" ""
_migrate_policy="$(grep -n 'pull_policy: build' "$COMPOSE_DIR"/docker-compose*.yml)"
check_exact "no shipped file rebuilds an image on every start: the migration image is the release's" "$_migrate_policy" ""
for _fn in no_build_when_images_cached compose_images_and_platforms platforms_match image_on_host compose_up _compose_start stop_if_interrupted \
  migrate_image_is_this_checkouts resolved_path; do
  eval "$(extract_fn "$_fn" "$INNER_INSTALLER")"
done
with_store_watch() { "$@"; }   # the watch beside a start has its own tests (installer_day2_test.sh)
# The migration image's source digest: one script, run on the image's /app at build time and by the installer on the
# same files exported from the build context.
_digest_sh="$REPO_ROOT/backend/db/source-digest.sh"
_src="$TMP_ROOT/digest-src"; mkdir -p "$_src/db/versions" "$_src/python/app"
printf 'a\n' >"$_src/db/migrate.py"; printf 'b\n' >"$_src/db/versions/0001.py"; printf 'c\n' >"$_src/python/app/edition.py"
_d1="$(sh "$_digest_sh" "$_src" 2>/dev/null)"
check "the source digest is a SHA-256" "$(grep -cE '^[0-9a-f]{64}$' <<<"$_d1")" "1"
cp -R "$_src" "$TMP_ROOT/digest-copy"; touch -t 202001010000 "$TMP_ROOT/digest-copy/db/migrate.py"
check_exact "it reads names and contents, not times: a copy has the same digest" "$(sh "$_digest_sh" "$TMP_ROOT/digest-copy" 2>/dev/null)" "$_d1"
printf 'x\n' >"$TMP_ROOT/digest-copy/source-sha256"
check_exact "the image's own stamp is not part of it" "$(sh "$_digest_sh" "$TMP_ROOT/digest-copy" 2>/dev/null)" "$_d1"
printf 'd\n' >"$TMP_ROOT/digest-copy/db/versions/0002.py"
_d2="$(sh "$_digest_sh" "$TMP_ROOT/digest-copy" 2>/dev/null)"
[[ -n "$_d2" && "$_d2" != "$_d1" ]] && pass "a file added under backend/db changes it" || fail "a file added under backend/db changes it"
mv "$TMP_ROOT/digest-copy/db/versions/0002.py" "$TMP_ROOT/digest-copy/db/0002.py"
_d3="$(sh "$_digest_sh" "$TMP_ROOT/digest-copy" 2>/dev/null)"
[[ -n "$_d3" && "$_d3" != "$_d2" ]] && pass "so does a file moved" || fail "so does a file moved"
printf 'e\n' >"$TMP_ROOT/digest-copy/db/migrate.py"
_d4="$(sh "$_digest_sh" "$TMP_ROOT/digest-copy" 2>/dev/null)"
[[ -n "$_d4" && "$_d4" != "$_d3" ]] && pass "so do a file's contents alone (same name and size)" || fail "so do a file's contents alone (same name and size)"
# The recipe is part of the source: a checkout that only moves the base image's pin needs a new image. The root
# .dockerignore drops every Dockerfile, and its last matching line wins, so the migration one must be let back in after.
check_exact "the build context keeps the migration Dockerfile, which backend/db copies into the source" \
  "$(grep -E '^(!?backend/db/Dockerfile|\*\*/Dockerfile\*)$' "$REPO_ROOT/.dockerignore" | tail -1)" "!backend/db/Dockerfile"
# The image gets /app only from the stage the installer exports, then stamps it with the same script.
_mdf="$REPO_ROOT/backend/db/Dockerfile"
_final="$(awk '/^FROM /{n++} n==2' "$_mdf")"
check "the migration Dockerfile's first stage is the source the installer exports" "$(awk '/^FROM /{print; exit}' "$_mdf")" "FROM scratch AS source"
check_exact "the source stage copies backend/db, edition.py and the services' TLS note under /app" \
  "$(awk '/^FROM /{n++} n==1 && /^COPY /' "$_mdf")" "$(printf '%s\n' 'COPY backend/db /app/db' 'COPY backend/python/app/edition.py /app/python/app/edition.py' \
    'COPY backend/python/app/core/db/tls.py /app/python/app/core/db/tls.py')"
check_exact "the image takes /app from that stage, and nothing else from the context but the lock file it installs" \
  "$(grep '^COPY ' <<<"$_final")" "$(printf '%s\n' 'COPY backend/db/requirements.lock /tmp/requirements.lock' 'COPY --from=source /app /app')"
check "and stamps it with the installer's script before anything else writes to /app" \
  "$(grep -A1 '^COPY --from=source /app /app' <<<"$_final")" "RUN sh /app/db/source-digest.sh /app > /app/source-sha256"
(
  SCRIPT_DIR="$TMP_ROOT/nobuild"; COMPOSE_FILES=(-f docker-compose.yml); PROJECT_NAME=p; ENV_FILE=.env; _PROGRESS=(--progress plain)
  unset DOCKER_DEFAULT_PLATFORM
  # The migration service is built from a checkout: CTX holds the digest script and the files `--target source` exports.
  CTX="$TMP_ROOT/nobuild-repo"; mkdir -p "$CTX/backend/db"; cp "$_digest_sh" "$CTX/backend/db/"
  STAMP="$_d1"
  # PRESENT holds IMAGE@PLATFORM for each image on the host. OLD_CLI is a Docker CLI before 28.1, which has no
  # `image inspect --platform`; OLD_ENGINE is a newer CLI on an engine before API 1.49, which refuses it. Both fail with
  # the CLI's own words. The `config` output is Compose's canonical form; the image under networks is no service.
  # The stamp as `docker cp CONTAINER:FILE -` gives it: a tar stream holding the one file; none when STAMP is empty.
  tar_stamp() { [[ -n "$1" ]] || return 1; local d; d="$(mktemp -d)"; printf '%s\n' "$1" >"$d/source-sha256"; tar -cf - -C "$d" source-sha256; rm -rf "$d"; }
  CALLS="$TMP_ROOT/nobuild-calls"
  docker() {
    local entry arg ctx_lines=("      context: $CTX") extra=()
    # Compose folds a long value at a space onto a deeper-indented line, as YAML allows
    [[ -z "${FOLD_CTX:-}" ]] || ctx_lines=("      context: ${CTX% *}" "        ${CTX##* }")
    # WORKER_PLATFORM: a worker on the migration image, set to its own platform by an override. OTHER_REBUILT: a service
    # Compose rebuilds on every up (pull_policy: build) from a recipe that records no source digest.
    [[ -z "${WORKER_PLATFORM:-}" ]] || extra+=("  worker:" "    image: migrate:1" "    platform: $WORKER_PLATFORM" "    pull_policy: build" "    build:" \
      "${ctx_lines[@]}" "      dockerfile: backend/db/Dockerfile")
    [[ -z "${OTHER_REBUILT:-}" ]] || extra+=("  rebuilt:" "    image: rebuilt:1" "    pull_policy: build" "    build:" \
      "${ctx_lines[@]}" "      dockerfile: other/Dockerfile")
    case "$*" in
      "build --quiet --file "*" --target source --output type=local,dest="*)
        [[ -z "${EXPORT_FAILS:-}" ]] || return 1
        for arg in "$@"; do [[ "$arg" != type=local,dest=* ]] || cp -R "$_src" "${arg#type=local,dest=}/app"; done ;;
      "create --pull=never --network none --platform linux/arm64 migrate:1") echo "created migrate:1 arm64" >>"$CALLS"; echo c-arm64 ;;
      "create --pull=never --network none "*"migrate:1") echo "created migrate:1" >>"$CALLS"; echo c-amd64 ;;
      "cp c-arm64:/app/source-sha256 -") tar_stamp "${STAMP_ARM64-$STAMP}" ;;
      "cp c-amd64:/app/source-sha256 -") tar_stamp "${STAMP:-}" ;;
      "rm c-"*) echo "removed $2" >>"$CALLS" ;;
      "run "*"migrate:1"*) echo "ran migrate:1" >>"$CALLS" ;;
      *" config")
        [[ -z "${CONFIG_FAILS:-}" ]] || return 1
        printf '%s\n' "name: p" "services:" "  app:" "    image: app:1" "  builtonly:" "    build:" "      context: ." \
          "  migrate:" "    image: migrate:1" ${MIGRATE_PLATFORM:+"    platform: $MIGRATE_PLATFORM"} ${MIGRATE_POLICY-"    pull_policy: build"} \
          "    build:" "${ctx_lines[@]}" "      dockerfile: ${MIGRATE_DF:-backend/db/Dockerfile}" ${extra[@]+"${extra[@]}"} \
          "  postgres:" "    image: pipeshubai/postgres:18-6" "networks:" "  pipeshub:" "    image: not-a-service:1" ;;
      "image inspect --platform "*)
        [[ -z "${OLD_CLI:-}" ]] || { echo "unknown flag: --platform" >&2; return 125; }
        [[ -z "${OLD_ENGINE:-}" ]] || { echo '"--platform" requires API version 1.49, but the Docker daemon API version is 1.47' >&2; return 1; }
        [[ " $PRESENT " == *" $5@$4 "* ]] && return 0
        echo "Error response from daemon: image with reference $5 was found but does not provide the specified platform ($4)" >&2; return 1 ;;
      "image inspect --format "*)
        for entry in $PRESENT; do [[ "${entry%@*}" != "$5" ]] || { printf '%s/\n' "${entry#*@}"; return 0; }; done; return 1 ;;
      "image inspect "*) for entry in $PRESENT; do [[ "${entry%@*}" != "$3" ]] || return 0; done; return 1 ;;
      *) echo "docker $*" ;;
    esac
  }
  amd="@linux/amd64"
  all="app:1$amd p-builtonly$amd pipeshubai/postgres:18-6$amd migrate:1$amd"
  PRESENT="$all"; no_build_when_images_cached false
  check_exact "no pull, every image here: up builds nothing" "$(compose_up)" "docker compose --progress plain -f docker-compose.yml -p p --env-file .env up -d --no-build"
  PRESENT="$all"; no_build_when_images_cached true
  check_exact "a run that pulled starts as before (a pull_policy: build image is rebuilt)" "$(compose_up)" "docker compose --progress plain -f docker-compose.yml -p p --env-file .env up -d"
  warned="$TMP_ROOT/nobuild-warn"; warn() { printf '%s\n' "$*" >>"$warned"; }
  PRESENT="$all"; no_build_when_images_cached false
  PRESENT="app:1$amd p-builtonly$amd"; no_build_when_images_cached false
  check_exact "no pull, an image missing (a new revision): Compose may build it" "$(compose_up)" "docker compose --progress plain -f docker-compose.yml -p p --env-file .env up -d"
  check "and the warning names every image to docker load" "$(cat "$warned" 2>/dev/null)" "Not on this host: migrate:1 pipeshubai/postgres:18-6."
  PRESENT="app:1$amd pipeshubai/postgres:18-6$amd migrate:1$amd"; no_build_when_images_cached false
  check_exact "a service Compose builds, under the name it gives that image (PROJECT-SERVICE), counts" "${_UP_ARGS[*]-}" ""
  : >"$warned"
  PRESENT="$all"; MIGRATE_PLATFORM=linux/arm64 no_build_when_images_cached false
  check_exact "a service set to another platform than its tag's image: Compose may build it" "${_UP_ARGS[*]-}" ""
  check "and the warning names the platform" "$(cat "$warned" 2>/dev/null)" "Not on this host: migrate:1 (linux/arm64)."
  PRESENT="$all migrate:1@linux/arm64"; MIGRATE_PLATFORM=linux/arm64 no_build_when_images_cached false
  check_exact "its image here for that platform: up builds nothing" "${_UP_ARGS[*]-}" "--no-build"
  PRESENT="app:1$amd p-builtonly$amd pipeshubai/postgres:18-6$amd migrate:1@linux/arm64"
  OLD_CLI=1 MIGRATE_PLATFORM=linux/arm64/v8 no_build_when_images_cached false
  check_exact "a Docker without image inspect --platform compares the image's own platform (an unrecorded variant matches)" "${_UP_ARGS[*]-}" "--no-build"
  PRESENT="$all"; OLD_CLI=1 MIGRATE_PLATFORM=linux/arm64 no_build_when_images_cached false
  check_exact "and still finds another platform's image missing" "${_UP_ARGS[*]-}" ""
  PRESENT="app:1$amd p-builtonly$amd pipeshubai/postgres:18-6$amd migrate:1@linux/arm64"
  OLD_ENGINE=1 MIGRATE_PLATFORM=linux/arm64 no_build_when_images_cached false
  check_exact "an engine before API 1.49 also compares the image's own platform" "${_UP_ARGS[*]-}" "--no-build"
  PRESENT="$all"; OLD_CLI=1 MIGRATE_PLATFORM=linux/amd64/v3 no_build_when_images_cached false
  check_exact "an unrecorded variant is the default one only: an amd64 image is not amd64/v3" "${_UP_ARGS[*]-}" ""
  PRESENT="$all"; OLD_CLI=1 MIGRATE_PLATFORM=linux/amd64/v1 no_build_when_images_cached false
  check_exact "and is amd64/v1, the default" "${_UP_ARGS[*]-}" "--no-build"
  PRESENT="app:1$amd p-builtonly$amd pipeshubai/postgres:18-6$amd migrate:1@linux/arm64"
  MIGRATE_PLATFORM=linux/arm64/v8 no_build_when_images_cached false
  check_exact "an engine that answers for the platform is not second-guessed by the image's own platform" "${_UP_ARGS[*]-}" ""
  PRESENT="$all"; DOCKER_DEFAULT_PLATFORM=linux/arm64 no_build_when_images_cached false
  check_exact "DOCKER_DEFAULT_PLATFORM names the platform of a service that sets none" "${_UP_ARGS[*]-}" ""
  PRESENT="app:1@linux/arm64 p-builtonly@linux/arm64 pipeshubai/postgres:18-6@linux/arm64 migrate:1$amd"
  DOCKER_DEFAULT_PLATFORM=linux/arm64 MIGRATE_PLATFORM=linux/amd64 no_build_when_images_cached false
  check_exact "a service's own platform wins over DOCKER_DEFAULT_PLATFORM" "${_UP_ARGS[*]-}" "--no-build"
  : >"$warned"
  PRESENT="$all"; STAMP=0000 no_build_when_images_cached false
  check_exact "a migration image built from another checkout: Compose rebuilds it from this one" "${_UP_ARGS[*]-}" ""
  check "and the warning names it" "$(cat "$warned" 2>/dev/null)" "Built from another checkout: migrate:1."
  PRESENT="$all"; STAMP="" no_build_when_images_cached false
  check_exact "one with no stamp (built before it had one) is rebuilt too" "${_UP_ARGS[*]-}" ""
  : >"$CALLS"; PRESENT="$all"; no_build_when_images_cached false
  check_exact "the stamp is read from a created container: no process from the image runs, and the container is removed" \
    "$(cat "$CALLS")" $'created migrate:1\nremoved c-amd64'
  : >"$warned"
  PRESENT="$all"; EXPORT_FAILS=1 no_build_when_images_cached false
  check_exact "a checkout whose source cannot be read (no BuildKit) rebuilds it" "${_UP_ARGS[*]-}" ""
  check "and the warning names that cause and its fix" "$(cat "$warned" 2>/dev/null)" \
    "Could not check that migrate:1 was built from this checkout: exporting its source needs BuildKit"
  check_exact "not a checkout mismatch, which reloading the image would fix" "$(grep -c 'another checkout' "$warned")" "0"
  # The records keep a context path with a space whole: split at the space, the image went unchecked and was used.
  : >"$warned"
  _ctx="$CTX"; CTX="$TMP_ROOT/nobuild repo"; mkdir -p "$CTX/backend/db"; cp "$_digest_sh" "$CTX/backend/db/"
  PRESENT="$all"; STAMP=0000 no_build_when_images_cached false
  check_exact "a checkout path with a space: an image from another checkout is still rebuilt" "${_UP_ARGS[*]-}" ""
  check "and named" "$(cat "$warned" 2>/dev/null)" "Built from another checkout: migrate:1."
  PRESENT="$all"; no_build_when_images_cached false
  check_exact "and this checkout's image is used" "${_UP_ARGS[*]-}" "--no-build"
  PRESENT="$all"; FOLD_CTX=1 STAMP=0000 no_build_when_images_cached false
  check_exact "a long path Compose folds onto two lines is read whole: an image from another checkout is rebuilt" "${_UP_ARGS[*]-}" ""
  check "and named as one, not as a checkout that cannot be read" "$(tail -1 "$warned" 2>/dev/null)" "Built from another checkout: migrate:1."
  PRESENT="$all"; FOLD_CTX=1 no_build_when_images_cached false
  check_exact "and this checkout's image is used" "${_UP_ARGS[*]-}" "--no-build"
  CTX="$_ctx"
  PRESENT="$all"; no_build_when_images_cached false
  check_exact "the image of this checkout is used as it is" "${_UP_ARGS[*]-}" "--no-build"
  # An override may spell the migration Dockerfile another way: it is the same file, and still checked.
  for _df in ./backend/db/Dockerfile backend//db/./Dockerfile "$CTX/backend/db/Dockerfile"; do
    : >"$warned"
    PRESENT="$all"; MIGRATE_DF="$_df" STAMP=0000 no_build_when_images_cached false
    check_exact "the migration Dockerfile spelled $_df: an image from another checkout is rebuilt" "${_UP_ARGS[*]-}" ""
    check "and named" "$(cat "$warned" 2>/dev/null)" "Built from another checkout: migrate:1."
    PRESENT="$all"; MIGRATE_DF="$_df" no_build_when_images_cached false
    check_exact "and this checkout's image under $_df is used" "${_UP_ARGS[*]-}" "--no-build"
  done
  # Compose rebuilds a pull_policy: build image on every up, so --no-build may only skip one the installer has checked.
  : >"$warned"
  PRESENT="$all rebuilt:1$amd"; OTHER_REBUILT=1 no_build_when_images_cached false
  check_exact "an image Compose rebuilds on every up, from a recipe that records no source: Compose rebuilds it" "${_UP_ARGS[*]-}" ""
  check "and the warning names it" "$(cat "$warned" 2>/dev/null)" "Cannot check that rebuilt:1 was built from this checkout"
  # One tag can hold an image per platform, each built from its own checkout: each one the stack runs is checked.
  : >"$warned"
  PRESENT="$all migrate:1@linux/arm64"; WORKER_PLATFORM=linux/arm64 STAMP_ARM64=0000 no_build_when_images_cached false
  check_exact "a worker on another platform of the migration tag, that platform's image from another checkout: rebuilt" \
    "${_UP_ARGS[*]-}" ""
  check "and named with its platform" "$(cat "$warned" 2>/dev/null)" "Built from another checkout: migrate:1 (linux/arm64)."
  PRESENT="$all migrate:1@linux/arm64"; WORKER_PLATFORM=linux/arm64 no_build_when_images_cached false
  check_exact "both platforms' images from this checkout: up builds nothing" "${_UP_ARGS[*]-}" "--no-build"
  # As the shipped files have it: the migration image is the app release's, whatever checkout is here.
  : >"$warned"; : >"$CALLS"
  PRESENT="$all"; MIGRATE_POLICY="" STAMP=0000 no_build_when_images_cached false
  check_exact "a release's migration image is used beside a checkout of another commit" "${_UP_ARGS[*]-}" "--no-build"
  check_exact "with no warning and no look into it" "$(cat "$warned" "$CALLS")" ""
  PRESENT="$all"; CONFIG_FAILS=1 no_build_when_images_cached false
  check_exact "images that cannot be listed: start as before" "${_UP_ARGS[*]-}" ""
  _UP_ARGS=(); check_exact "a source install's flags still reach up" "$(compose_up --build)" "docker compose --progress plain -f docker-compose.yml -p p --env-file .env up -d --build"
)
# --build and --no-build together are refused, so the source install never makes the decision.
_build_branch="$(awk '/^if \$_USE_BUILD; then/{g=1} g&&/^else/{exit} g{print}' "$INNER_INSTALLER")"
check "the source install's start is found" "$_build_branch" 'compose_up_with_mongo_heal "up --build" --build'
check_exact "the source install's start never passes --no-build" "$(grep -c no_build_when_images_cached <<<"$_build_branch")" "0"
# At any indent: the pin runs inside the block that keeps an install's pins.
_pin_line="$(grep -nE '^ +pin_release_images "\$_DO_PULL"' "$INNER_INSTALLER" | tail -1 | cut -d: -f1)"
_nobuild_line="$(grep -n '^  no_build_when_images_cached "\$_DO_PULL"$' "$INNER_INSTALLER" | tail -1 | cut -d: -f1)"
[[ -n "$_pin_line" && -n "$_nobuild_line" && -n "$_start_line" && "$_pin_line" -lt "$_nobuild_line" && "$_nobuild_line" -lt "$_start_line" ]] \
  && pass "the prebuilt start decides after the images are settled and before up" \
  || fail "the prebuilt start decides after the images are settled and before up"

# --stop must tear down ALL profile-gated containers (not just the active
# profile) so leftover graph/broker containers do not block network removal.
stop_block="$(awk '/if \$FLAG_STOP; then/{g=1} g{print} g&&/^fi/{exit}' "$INNER_INSTALLER")"
check "stop enables all profiles" "$stop_block" 'COMPOSE_PROFILES="$ALL_COMPOSE_PROFILES"'
uninstall_profiles_block="$(awk '/if \$FLAG_UNINSTALL; then/{g=1} g{print} g&&/^fi/{exit}' "$INNER_INSTALLER")"
check "uninstall enables all profiles" "$uninstall_profiles_block" 'COMPOSE_PROFILES="$ALL_COMPOSE_PROFILES"'
# The list is every profile a Compose file the installer runs names (build files are for development only), and otel,
# the edge collector's profile, whose overlay Compose file is not in this repository.
_all_profiles="$(sed -n 's/^ALL_COMPOSE_PROFILES="\(.*\)"$/\1/p' "$INNER_INSTALLER" | tr ',' '\n' | sort -u)"
_compose_profiles="$({ for f in "$COMPOSE_DIR"/docker-compose*.yml; do
    [[ "$(basename "$f")" == docker-compose.build.* ]] && continue
    sed -En 's/^ *profiles: *(!override )?\[(.*)\].*/\2/p' "$f"
  done; echo otel; } | tr ',' '\n' | tr -d ' "' | sed '/^$/d' | sort -u)"
check_exact "stop and uninstall enable every profile of the Compose files" "$_all_profiles" "$_compose_profiles"
check "stop removes orphans" "$stop_block" "down --remove-orphans"
check "stop uses COMPOSE_PROJECT_NAME from .env" "$stop_block" 'PROJECT_NAME="$(resolve_project_name)"'
check "stop validates project name from .env" "$stop_block" 'require_valid_project_name "$PROJECT_NAME"'
uninstall_block="$(awk '/if \$FLAG_UNINSTALL; then/{g=1} g{print} g&&/^fi/{exit}' "$INNER_INSTALLER")"
check "uninstall removes orphans" "$uninstall_block" "down -v --remove-orphans"

echo "== In-tree installer: --rotate-signing-secrets =="
check "rotate flag is parsed" "$inner" "FLAG_ROTATE_SIGNING_SECRETS=true"
check "rotate flag is in usage" "$inner" "--rotate-signing-secrets"
check "rotate confirms with ROTATE" "$inner" "Type ROTATE to confirm"
check "rotate force-recreates app container" "$inner" "--force-recreate --no-deps pipeshub-ai"
check "rotate rejected with --stop" "$inner" "cannot be combined with --stop"
check "rotate rejected with --uninstall" "$inner" "cannot be combined with --uninstall"
check "rotate requires existing .env" "$inner" "Signing-secret rotation requires an existing install"
check "rotate writes one-shot id" "$inner" "persist_env_var ROTATE_SIGNING_SECRETS"
check "rotate without upgrade skips image pull" "$inner" "rotating signing secrets only"
compose_yml="$(cat "$COMPOSE_DIR/docker-compose.yml")"
check "compose passes ROTATE_SIGNING_SECRETS" "$compose_yml" "ROTATE_SIGNING_SECRETS=\${ROTATE_SIGNING_SECRETS:-}"

echo "== In-tree installer: cross-directory + port helpers (real functions) =="
eval "$(extract_fn compose_other_working_dirs "$INNER_INSTALLER")"
eval "$(extract_fn port_owned_by_project "$INNER_INSTALLER")"

(
  PROJECT_NAME="pipeshub-ai"; SCRIPT_DIR="/here"
  docker() { printf '%s\n' "/here" "/other/dir" "/here"; }
  out="$(compose_other_working_dirs)"
  check "reports the other working dir" "$out" "/other/dir"
  if [[ "$out" == *"/here"* ]]; then fail "must exclude current dir"; else pass "excludes current dir"; fi
)
(
  PROJECT_NAME="pipeshub-ai"; SCRIPT_DIR="/here"
  docker() { printf '%s\n' "/here"; }
  [[ -z "$(compose_other_working_dirs)" ]] && pass "silent when only current dir runs" || fail "silent when only current dir runs"
)
(
  PROJECT_NAME="pipeshub-ai"; SCRIPT_DIR="/here"
  docker() { :; }   # nothing running
  [[ -z "$(compose_other_working_dirs)" ]] && pass "silent when nothing running" || fail "silent when nothing running"
)
(
  PROJECT_NAME="pipeshub-ai"
  docker() { printf '%s\n' "0.0.0.0:3000->3000/tcp, :::3000->3000/tcp"; }
  if port_owned_by_project 3000; then pass "detects own published port"; else fail "detects own published port"; fi
  if port_owned_by_project 3001; then fail "must not match a different port"; else pass "ignores unrelated port"; fi
)

echo "== In-tree installer: default broker per deploy type (real code) =="
# Run the installer's own default-selection block (case + volume overrides).
_bsnip="$(awk '/^  case "\$DEPLOY_TYPE" in/{g=1} /if \$DETECTED_ETCD; then/{g=0} g' "$INNER_INSTALLER")"
default_broker_for() ( # <deploy type> <kafka volume detected: true|false>
  info() { :; }
  DEPLOY_TYPE="$1"; DETECTED_KAFKA="$2"; DETECTED_ARANGO=false; DETECTED_NEO4J=false
  eval "$_bsnip"; echo "$DEFAULT_BROKER"
)
check "full, no volumes -> redis" "$(default_broker_for full false)" "redis"
check "full, existing Kafka volume -> kafka" "$(default_broker_for full true)" "kafka"
check "slim, no volumes -> redis" "$(default_broker_for slim false)" "redis"
check "explicit PIPESHUB_BROKER still read" "$(grep -c 'BROKER="${PIPESHUB_BROKER:-}"' "$INNER_INSTALLER")" "1"
check "PIPESHUB_BROKER=kafka beats the default" "$(PIPESHUB_BROKER=kafka; BROKER="${PIPESHUB_BROKER:-}"; DEFAULT_BROKER=redis; echo "${BROKER:-$DEFAULT_BROKER}")" "kafka"

echo "== In-tree installer: volume_exists (real function) =="
eval "$(extract_fn volume_exists "$INNER_INSTALLER")"
(
  docker() { [ "$1 $2" = "volume inspect" ] && [ "$3" = "pipeshub-ai_kafka_data" ]; }   # only that volume exists
  if volume_exists pipeshub-ai_kafka_data; then pass "finds an existing volume by exact name"; else fail "finds an existing volume by exact name"; fi
  if volume_exists pipeshub-ai_kafka; then fail "a name prefix is not a match"; else pass "a name prefix is not a match"; fi
  if volume_exists pipeshub-ai_etcd_data; then fail "an absent volume reads as absent"; else pass "an absent volume reads as absent"; fi
)

echo "== In-tree installer: COMPOSE_PROFILES derivation (real functions) =="
# Pull the real function definitions out of the installer and exercise them in
# isolation. Both are defined at top level with the closing brace in column 0.
eval "$(extract_fn derive_compose_profiles "$INNER_INSTALLER")"
eval "$(extract_fn opt_in_profiles "$INNER_INSTALLER")"
_saved_env_val() { :; }
eval "$(extract_fn _unquote "$INNER_INSTALLER")"
eval "$(extract_fn env_assignments "$INNER_INSTALLER")"
eval "$(extract_fn get_existing_val "$INNER_INSTALLER")"
eval "$(extract_fn env_unquoted "$INNER_INSTALLER")"
eval "$(extract_fn env_copy_left "$INNER_INSTALLER")"
eval "$(extract_fn write_env_file "$INNER_INSTALLER")"
eval "$(extract_fn persist_env_var "$INNER_INSTALLER")"
eval "$(extract_fn env_file_set "$INNER_INSTALLER")"

# The sandbox profile pairs with SANDBOX_MODE (broker, or docker while it
# migrates); the plan step sets it before this runs (sandbox_plane_test.sh).
dp() { ENV_FILE="${ENV_FILE:-/nonexistent}" DATA_STORE="$1" KV_STORE_TYPE="$2" MESSAGE_BROKER="$3" SANDBOX_MODE="${4-broker}" derive_compose_profiles; }
check "arango + kafka + redis kv" "$(dp arangodb redis kafka)" "graph-arango,broker-kafka,sandbox"
check "neo4j + redis + redis (slim)" "$(dp neo4j redis redis)" "graph-neo4j,sandbox"
check "eval omits sandbox" "$(DEPLOY_TYPE=eval dp neo4j redis redis '')" "graph-neo4j"
check "the edge collector runs on OTEL_COLLECTOR_ENABLED=1 alone" "$(OTEL_CHOICE=1 dp neo4j redis redis)" "graph-neo4j,sandbox,sandbox-broker,otel"
check_exact "and not on 0" "$(OTEL_CHOICE=0 dp neo4j redis redis)" "graph-neo4j,sandbox,sandbox-broker"
check "neo4j + etcd + kafka (full custom)" "$(dp neo4j etcd kafka)" "graph-neo4j,kv-etcd,broker-kafka,sandbox"
[[ -z "$(DEPLOY_TYPE=eval dp '' '' '' '')" ]] && pass "eval all-unset derives empty" || fail "eval all-unset derives empty"
check "all-unset still includes sandbox" "$(dp '' '' '')" "sandbox"
# The exact stale value from the user's terminal must be corrected, not trusted.
check "repairs stale 'kafka' to real profiles" "$(dp arangodb redis kafka)" "graph-arango,broker-kafka,sandbox"
# Missing DATA_STORE drops the graph profile (only broker-kafka) — this is why
# the installer hard-validates DATA_STORE before launch.
check "missing DATA_STORE yields no graph profile" "$(dp '' redis kafka)" "broker-kafka,sandbox"
if [[ "$(dp '' redis kafka)" == *"graph-"* ]]; then fail "must not invent a graph profile"; else pass "no graph profile when DATA_STORE empty"; fi

echo "== In-tree installer: the setup token for the first account (real function) =="
eval "$(extract_fn gen_secret "$INNER_INSTALLER")"
eval "$(grep '^env_value_storable()' "$INNER_INSTALLER")"
eval "$(extract_fn setup_token "$INNER_INSTALLER")"
eval "$(extract_fn setup_token_strip "$INNER_INSTALLER")"
eval "$(extract_fn setup_token_fault "$INNER_INSTALLER")"
(
  unset PIPESHUB_SETUP_TOKEN
  ENV_FILE="$TMP_ROOT/env_setup_token"; BOLD=""; RESET=""; DIM=""; ENV_STORABLE_HINT="not storable"
  die() { echo "die: $*"; exit 1; }
  saved() { sed -n 's/^PIPESHUB_SETUP_TOKEN=//p' "$ENV_FILE"; }
  printf 'SECRET_KEY=abc\nPIPESHUB_SETUP_TOKEN=\n' >"$ENV_FILE"
  setup_token ensure
  first="$(saved)"
  [[ "$first" =~ ^[0-9a-f]{32}$ ]] && pass "a blank token is filled with 128 random bits" || fail "a blank token is filled with 128 random bits"
  setup_token ensure
  check_exact "a saved token is kept" "$(saved)" "$first"
  printf 'SECRET_KEY=abc\n' >"$ENV_FILE"
  PIPESHUB_SETUP_TOKEN=chosen-by-the-operator setup_token ensure
  check_exact "an exported token is the one saved" "$(saved)" "chosen-by-the-operator"
  : >"$TMP_ROOT/env_setup_bad"
  if ( PIPESHUB_SETUP_TOKEN='aaaaaaaa$bbbbbbbb' ENV_FILE="$TMP_ROOT/env_setup_bad" setup_token ensure ) >"$TMP_ROOT/bad.out" 2>&1; then
    fail "a token .env cannot hold stops the install"
  elif grep -q 'not storable' "$TMP_ROOT/bad.out" && [[ ! -s "$TMP_ROOT/env_setup_bad" ]]; then
    pass "a token .env cannot hold stops the install"
  else
    fail "a token .env cannot hold stops the install"
  fi
  printf 'PIPESHUB_SETUP_TOKEN=\n' >"$ENV_FILE"
  (
    export PIPESHUB_SETUP_TOKEN=exported-before-env-was-read
    eval "$(grep '^SETUP_TOKEN_EXPORTED=' "$INNER_INSTALLER")"
    set -a; . "$ENV_FILE"; set +a
    setup_token ensure
  )
  check_exact "an exported token survives a blank line in .env" "$(saved)" "exported-before-env-was-read"
  printf 'PIPESHUB_SETUP_TOKEN=\n' >"$ENV_FILE"
  PIPESHUB_SETUP_TOKEN='  padded-token-0123456789  ' setup_token ensure
  check_exact "an exported token is saved trimmed, as the app reads it" "$(saved)" "padded-token-0123456789"
  printf "PIPESHUB_SETUP_TOKEN='               a'\n" >"$ENV_FILE"
  if ( setup_token ensure ) >"$TMP_ROOT/pad.out" 2>&1; then
    fail "a saved token that is short once trimmed stops the install"
  else
    check "a saved token that is short once trimmed stops the install" "$(cat "$TMP_ROOT/pad.out")" "shorter than 16"
  fi
  printf "PIPESHUB_SETUP_TOKEN='                    '\n" >"$ENV_FILE"
  setup_token ensure
  [[ "$(saved)" =~ ^[0-9a-f]{32}$ ]] && pass "a blank saved token is replaced by a generated one" || fail "a blank saved token is replaced by a generated one"
  refused() { ( "$@" ) >"$TMP_ROOT/refused.out" 2>&1 && return 1; grep -q 'shorter than 16' "$TMP_ROOT/refused.out"; }
  printf 'SECRET_KEY=abc\n' >"$ENV_FILE"
  if PIPESHUB_SETUP_TOKEN=abc refused setup_token ensure && [[ -z "$(saved)" ]]; then
    pass "a short exported token stops the install and is not saved"
  else
    fail "a short exported token stops the install and is not saved"
  fi
  printf 'PIPESHUB_SETUP_TOKEN=abc\n' >"$ENV_FILE"
  if PIPESHUB_SETUP_TOKEN=a-good-token-0123456789 refused setup_token ensure; then
    pass "a short saved token stops the install"
  else
    fail "a short saved token stops the install"
  fi
  # The cases the app and the chart are tested with. A value the app takes may still be one .env cannot hold.
  while IFS= read -r -d '' name && IFS= read -r -d '' value && IFS= read -r -d '' fault; do
    printf 'SECRET_KEY=abc\n' >"$ENV_FILE"
    wanted="$fault"
    trim="${value#"${value%%[!$' \t\n\v\f\r']*}"}"; trim="${trim%"${trim##*[!$' \t\n\v\f\r']}"}"
    if [[ -z "$wanted" ]] && ! env_value_storable "$trim"; then wanted="not storable"; fi
    if ( PIPESHUB_SETUP_TOKEN="$value" setup_token ensure ) >"$TMP_ROOT/case.out" 2>&1; then
      [[ -z "$wanted" && "$(saved)" == "$trim" ]] && pass "installer, exported: $name" || fail "installer, exported: $name"
    elif [[ -n "$wanted" ]] && grep -q "$wanted" "$TMP_ROOT/case.out" && [[ -z "$(saved)" ]]; then
      pass "installer, exported: $name"
    else
      fail "installer, exported: $name"
    fi
    # One already in .env, on a line of its own.
    if [[ -n "$fault" && "$value" != *$'\n'* ]]; then
      printf "PIPESHUB_SETUP_TOKEN='%s'\n" "$value" >"$ENV_FILE"
      if ( setup_token ensure ) >"$TMP_ROOT/case.out" 2>&1; then
        fail "installer, saved: $name"
      else
        check "installer, saved: $name" "$(cat "$TMP_ROOT/case.out")" "$fault"
      fi
    fi
  done < <(python3 -I -c 'import json,sys
for c in json.load(open(sys.argv[1], encoding="utf-8")):
    sys.stdout.buffer.write("".join(c[k] + "\0" for k in ("name", "value", "fault")).encode())' "$(dirname "$INNER_INSTALLER")/../tests/setup-token-cases.json")
  printf 'PIPESHUB_SETUP_TOKEN=chosen-by-the-operator\n' >"$ENV_FILE"
  compose_app_exec() { printf '{"exists":false}'; }
  check "shown while there is no organisation" "$(setup_token show)" "chosen-by-the-operator"
  compose_app_exec() { return 1; }
  check "shown when the app cannot be asked" "$(setup_token show)" "chosen-by-the-operator"
  compose_app_exec() { printf '{"exists":true}'; }
  check_exact "not shown once the organisation exists" "$(setup_token show)" ""
)
grep -qx 'setup_token ensure' "$INNER_INSTALLER" && grep -qx 'setup_token show' "$INNER_INSTALLER" \
  && pass "the installer saves the token and shows it at the end" || fail "the installer saves the token and shows it at the end"

echo "== In-tree installer: persist_env_var replaces in place =="
(
  ENV_FILE="$TMP_ROOT/env_persist"
  printf 'SECRET_KEY=abc\nCOMPOSE_PROFILES=kafka\nAPP_PORT=3000\n' >"$ENV_FILE"
  persist_env_var COMPOSE_PROFILES "graph-arango,broker-kafka"
  got="$(cat "$ENV_FILE")"
  check "stale profile line replaced" "$got" "COMPOSE_PROFILES=graph-arango,broker-kafka"
  check "other keys preserved (SECRET_KEY)" "$got" "SECRET_KEY=abc"
  check "other keys preserved (APP_PORT)" "$got" "APP_PORT=3000"
  if [[ "$(grep -c '^COMPOSE_PROFILES=' "$ENV_FILE")" == "1" ]]; then pass "no duplicate profile line"; else fail "no duplicate profile line"; fi
  # Append path when the key is absent.
  printf 'SECRET_KEY=abc\n' >"$ENV_FILE"
  persist_env_var COMPOSE_PROFILES "graph-neo4j"
  check "missing key appended" "$(cat "$ENV_FILE")" "COMPOSE_PROFILES=graph-neo4j"
  # Lines inside a quoted value are its text: only the hint outside it is replaced, and the value still sources.
  printf '%s\n' 'NOTE="a' '# COMPOSE_PROFILES=x' 'COMPOSE_PROFILES=y' 'export COMPOSE_PROFILES=z"' '# COMPOSE_PROFILES=hint' >"$ENV_FILE"
  persist_env_var COMPOSE_PROFILES "graph-neo4j"
  check_exact "only the hint outside a quoted value is replaced" "$(cat "$ENV_FILE")" \
    "$(printf '%s\n' 'NOTE="a' '# COMPOSE_PROFILES=x' 'COMPOSE_PROFILES=y' 'export COMPOSE_PROFILES=z"' 'COMPOSE_PROFILES=graph-neo4j')"
  # A value over several lines is replaced whole: none of its later lines is left behind.
  printf '%s\n' 'A=1' 'export COMPOSE_PROFILES="x' 'y"' 'B=2' >"$ENV_FILE"
  persist_env_var COMPOSE_PROFILES "graph-neo4j"
  check_exact "a value over several lines is replaced whole" "$(cat "$ENV_FILE")" "$(printf '%s\n' 'A=1' 'COMPOSE_PROFILES=graph-neo4j' 'B=2')"
  # A quoted value that never closes: the run stops and nothing is written.
  printf '%s\n' 'A=1' 'COMPOSE_PROFILES="x' 'y' >"$ENV_FILE"; cp "$ENV_FILE" "$ENV_FILE.before"
  out="$(die() { echo "DIE $*"; exit 1; }; persist_env_var COMPOSE_PROFILES "graph-neo4j")"; rc=$?
  check_exact "a quoted value that never closes stops the save" "$rc" "1"
  check "and says why" "$out" "a quoted value that never closes"
  check_exact "and leaves the file as it was" "$(cmp -s "$ENV_FILE" "$ENV_FILE.before" && echo same)" "same"
  # A save that is cut short (a full disk, an interrupt) leaves .env whole, and the run stops without printing a value.
  printf '%s\n' 'SECRET_KEY=s3cr3t' 'COMPOSE_PROFILES=x' >"$ENV_FILE"; chmod 644 "$ENV_FILE"; cp "$ENV_FILE" "$TMP_ROOT/env_persist_before"
  out="$(die() { echo "DIE $*"; exit 1; }; cat() { printf 'PARTIAL'; return 1; }; persist_env_var COMPOSE_PROFILES z)"; rc=$?
  check_exact "a write cut short stops the save" "$rc" "1"
  check "and says .env was left unchanged" "$out" "${ENV_FILE} was left unchanged"
  check_exact "but no value" "$(grep -c 's3cr3t' <<<"$out")" "0"
  check_exact "and .env is as it was" "$(cmp -s "$ENV_FILE" "$TMP_ROOT/env_persist_before" && echo same)" "same"
  check_exact "and no partial file is left" "$(ls -A "$TMP_ROOT" | grep -c '^env_persist\.tmp\.')" "0"
)

echo "== In-tree installer: a failed save leaves the engines recovery working =="
(
  for fn in _unquote get_existing_val env_unquoted engines_set_env engines_recover_after_move; do eval "$(extract_fn "$fn" "$INNER_INSTALLER")"; done
  ENV_FILE="$TMP_ROOT/env_recover"; LOG="$TMP_ROOT/recover.log"; : >"$LOG"
  printf '%s\n' 'SANDBOX_MODE=broker' 'HARNESS_ENGINE_RUNS=true' 'PIPESHUB_ENGINES=on' >"$ENV_FILE"
  # The first write fails; the run dies and the EXIT trap restarts the app with engines off.
  (
    info() { :; }; warn() { :; }; error() { echo "x $*"; }; die() { error "$*"; exit 1; }
    engines_compose() { echo "compose $*" >>"$LOG"; }
    cat() { if [[ ! -e "$TMP_ROOT/recover.failed" ]]; then : >"$TMP_ROOT/recover.failed"; printf 'PARTIAL'; return 1; fi; command cat "$@"; }
    trap engines_recover_after_move EXIT
    persist_env_var SANDBOX_MODE broker
  ) >/dev/null 2>&1
  check "the app is restarted after the failed save" "$(cat "$LOG")" "compose up -d --no-deps pipeshub-ai"
  check_exact "with engines off in .env" "$(grep -E '^(HARNESS_ENGINE_RUNS|PIPESHUB_ENGINES)=' "$ENV_FILE" | tr '\n' ' ')" "HARNESS_ENGINE_RUNS=false PIPESHUB_ENGINES=off "
)

echo "== In-tree installer: a copy left by a save that could not be put back stops the run before .env is read =="
(
  work="$TMP_ROOT/leftover-copy"; mkdir -p "$work"
  cp "$INNER_INSTALLER" "$work/install.sh"
  printf '%s\n' 'COMPOSE_PROJECT_NAME=testproj' 'SECRET_KEY=s3cr3t' >"$work/.env"
  printf '%s\n' 'COMPOSE_PROJECT_NAME=testproj' 'SECRET_KEY=s3cr3t-whole' >"$work/.env.pipeshub-previous"
  cp -p "$work/.env" "$work/env.before"; cp -p "$work/.env.pipeshub-previous" "$work/copy.before"
  for args in "--reconfigure --yes --print-env-only" "--upgrade"; do
    # shellcheck disable=SC2086
    out="$(cd "$work" && bash ./install.sh $args </dev/null 2>&1)"; rc=$?
    check_exact "$args with a leftover copy stops" "$([[ "$rc" != 0 ]] && echo stopped)" "stopped"
    check "and says to compare the two files" "$out" "Compare the two files"
    check "naming the copy" "$out" "$work/.env.pipeshub-previous"
    check_exact "but no value" "$(grep -c 's3cr3t' <<<"$out")" "0"
    check_exact "and .env is not changed" "$(cmp -s "$work/.env" "$work/env.before" && echo same)" "same"
    check_exact "nor the copy" "$(cmp -s "$work/.env.pipeshub-previous" "$work/copy.before" && echo same)" "same"
  done
)

echo "== In-tree installer: env_file_set replaces only a real assignment =="
(
  ENV_FILE="$TMP_ROOT/env_pin"
  printf '%s\n' 'A=1' 'export PIPESHUB_APP_PINNED=old' 'B=2' >"$ENV_FILE"; chmod 644 "$ENV_FILE"
  env_file_set PIPESHUB_APP_PINNED new
  check_exact "an exported pin is replaced, one line left" "$(grep -cE '^(export[[:space:]]+)?PIPESHUB_APP_PINNED=' "$ENV_FILE")" "1"
  check_exact "with the new value" "$(env -i bash -c 'set -a; . "$1"; printf %s "$PIPESHUB_APP_PINNED"' _ "$ENV_FILE")" "new"
  check_exact "the file stays private" "$(file_mode "$ENV_FILE")" "600"
  check_exact "and the shell's copy follows" "$PIPESHUB_APP_PINNED" "new"
  # Lines inside a quoted value are its text: the value stays whole and the real pin is written once.
  printf '%s\n' 'NOTE="a' 'PIPESHUB_APP_PINNED=y' 'export PIPESHUB_APP_PINNED=x"' 'PIPESHUB_APP_PINNED=old' >"$ENV_FILE"
  env_file_set PIPESHUB_APP_PINNED new
  check_exact "a quoted value holding pin-like lines is left intact" \
    "$(env -i bash -c 'set -a; . "$1" || exit 1; printf "%s|%s" "$NOTE" "$PIPESHUB_APP_PINNED"' _ "$ENV_FILE" 2>/dev/null)" \
    "a"$'\nPIPESHUB_APP_PINNED=y\nexport PIPESHUB_APP_PINNED=x|new'
  check_exact "and the real pin is written once" "$(grep -cx 'PIPESHUB_APP_PINNED=new' "$ENV_FILE")" "1"
  # A pin whose quoted value runs over several lines is replaced whole.
  printf '%s\n' 'A=1' 'PIPESHUB_APP_PINNED="x' 'y"' 'B=2' >"$ENV_FILE"
  env_file_set PIPESHUB_APP_PINNED new
  check_exact "a pin over several lines is replaced whole, in place" "$(cat "$ENV_FILE")" "$(printf '%s\n' 'A=1' 'PIPESHUB_APP_PINNED=new' 'B=2')"
  # A longer key that starts with the pin's name is another key; each plain duplicate of the pin gets the new value.
  printf '%s\n' 'PIPESHUB_APP_PINNED_X=keep' 'PIPESHUB_APP_PINNED=old' 'PIPESHUB_APP_PINNED=older' >"$ENV_FILE"
  env_file_set PIPESHUB_APP_PINNED new
  check_exact "a longer key is untouched and every duplicate takes the new value" "$(cat "$ENV_FILE")" \
    "$(printf '%s\n' 'PIPESHUB_APP_PINNED_X=keep' 'PIPESHUB_APP_PINNED=new' 'PIPESHUB_APP_PINNED=new')"
  # A CRLF line is still the pin's assignment: replaced, and the other CRLF lines are kept as they were.
  printf 'A=1\r\nPIPESHUB_APP_PINNED=old\r\nB=2\r\n' >"$ENV_FILE"
  env_file_set PIPESHUB_APP_PINNED new
  check_exact "a CRLF pin line is replaced" "$(od -An -c "$ENV_FILE" | tr -s ' \n' ' ')" "$(printf 'A=1\r\nPIPESHUB_APP_PINNED=new\nB=2\r\n' | od -An -c | tr -s ' \n' ' ')"
  # An indented assignment is one to `. .env` and Compose too: every copy takes the new pin, and none wins stale.
  printf '%s\n' 'PIPESHUB_APP_PINNED=old' '  PIPESHUB_APP_PINNED=older' $'\texport PIPESHUB_APP_PINNED=oldest' >"$ENV_FILE"
  eval "$(extract_fn get_existing_val "$INNER_INSTALLER")"
  check_exact "an indented assignment is read as \`. .env\` reads it, the last one winning" "$(get_existing_val PIPESHUB_APP_PINNED x)" "oldest"
  env_file_set PIPESHUB_APP_PINNED new
  check_exact "an indented older pin does not win when .env is sourced" \
    "$(env -i bash -c 'set -a; . "$1"; printf %s "$PIPESHUB_APP_PINNED"' _ "$ENV_FILE")" "new"
  check_exact "and no copy keeps an old value" "$(grep -c 'old' "$ENV_FILE")" "0"
  # An indented line that opens a quoted value: the lines inside it are its text, never the pin.
  printf '%s\n' '  NOTE="a' 'PIPESHUB_APP_PINNED=inside"' 'PIPESHUB_APP_PINNED=old' >"$ENV_FILE"
  env_file_set PIPESHUB_APP_PINNED new
  check_exact "a value opened on an indented line keeps its lines" "$(cat "$ENV_FILE")" \
    "$(printf '%s\n' '  NOTE="a' 'PIPESHUB_APP_PINNED=inside"' 'PIPESHUB_APP_PINNED=new')"
  # Escaped quotes as `. .env` reads them: `\"` and `\\` inside double quotes do not end the value, a backslash in single
  # quotes is plain text.
  printf '%s\n' 'NOTE="a\"b' 'export PIPESHUB_APP_PINNED=inside' 'end"' 'PIPESHUB_APP_PINNED=old' >"$ENV_FILE"
  env_file_set PIPESHUB_APP_PINNED new
  check_exact "an escaped quote does not end the value, whose lines are kept" "$(cat "$ENV_FILE")" \
    "$(printf '%s\n' 'NOTE="a\"b' 'export PIPESHUB_APP_PINNED=inside' 'end"' 'PIPESHUB_APP_PINNED=new')"
  check_exact "and .env sources to the new pin" "$(env -i bash -c 'set -a; . "$1" || exit 1; printf %s "$PIPESHUB_APP_PINNED"' _ "$ENV_FILE" 2>/dev/null)" "new"
  printf '%s\n' 'NOTE="a\\' 'PIPESHUB_APP_PINNED=inside"' 'PIPESHUB_APP_PINNED=old' >"$ENV_FILE"
  env_file_set PIPESHUB_APP_PINNED new
  check_exact "an escaped backslash does not end the value" "$(sed -n 2p "$ENV_FILE")" 'PIPESHUB_APP_PINNED=inside"'
  printf '%s\n' "NOTE='a\\'" 'PIPESHUB_APP_PINNED=old' >"$ENV_FILE"
  env_file_set PIPESHUB_APP_PINNED new
  check_exact "a backslash in single quotes escapes nothing" "$(cat "$ENV_FILE")" "$(printf '%s\n' "NOTE='a\\'" 'PIPESHUB_APP_PINNED=new')"
  # A symlinked .env stays a symlink: the pin is written to its target, which is private.
  printf '%s\n' 'A=1' 'PIPESHUB_APP_PINNED=old' >"$TMP_ROOT/env_pin_target"; chmod 644 "$TMP_ROOT/env_pin_target"
  ln -sfn "$TMP_ROOT/env_pin_target" "$TMP_ROOT/env_pin_link"
  ENV_FILE="$TMP_ROOT/env_pin_link" env_file_set PIPESHUB_APP_PINNED new
  check_exact "a symlinked .env stays a symlink" "$([[ -L "$TMP_ROOT/env_pin_link" ]] && echo link)" "link"
  check_exact "and its target holds the new pin" "$(cat "$TMP_ROOT/env_pin_target")" "$(printf '%s\n' 'A=1' 'PIPESHUB_APP_PINNED=new')"
  check_exact "and the target is private" "$(file_mode "$TMP_ROOT/env_pin_target")" "600"
  # A quoted value that never closes: the run stops, names the file and key, and nothing is written.
  printf '%s\n' 'A=1' 'NOTE="s3cr3t-value' 'PIPESHUB_APP_PINNED=old' >"$ENV_FILE"; chmod 600 "$ENV_FILE"; cp -p "$ENV_FILE" "$TMP_ROOT/env_pin_before"
  out="$(die() { echo "DIE $*"; exit 1; }; env_file_set PIPESHUB_APP_PINNED new)"; rc=$?
  check_exact "a quoted value that never closes stops the pin" "$rc" "1"
  check "and names the file and key" "$out" "${ENV_FILE} has a quoted value that never closes, so PIPESHUB_APP_PINNED"
  check_exact "but not the value" "$(grep -c 's3cr3t-value' <<<"$out")" "0"
  check_exact "and leaves the file as it was" "$(cmp -s "$ENV_FILE" "$TMP_ROOT/env_pin_before" && echo same)" "same"
)

echo "== scripts/pipeshub-compose.sh reads the saved override list as install.sh does =="
(
  work="$TMP_ROOT/compose-wrapper"; mkdir -p "$work/bin" "$work/scripts"
  cp "$COMPOSE_DIR/scripts/pipeshub-compose.sh" "$work/scripts/"
  printf '#!/bin/sh\necho "$COMPOSE_FILE"\n' >"$work/bin/docker"; chmod +x "$work/bin/docker"
  for line in 'PIPESHUB_COMPOSE_OVERRIDES=a.yml:b.yml' 'PIPESHUB_COMPOSE_OVERRIDES="a.yml:b.yml"' \
    "PIPESHUB_COMPOSE_OVERRIDES='a.yml:b.yml'" 'export PIPESHUB_COMPOSE_OVERRIDES=a.yml:b.yml' \
    '  PIPESHUB_COMPOSE_OVERRIDES=a.yml:b.yml' 'PIPESHUB_COMPOSE_OVERRIDES=a.yml:b.yml # ours' 'PIPESHUB_COMPOSE_OVERRIDES="a.yml:b.yml" # ours'; do
    printf 'PIPESHUB_COMPOSE_OVERRIDES=old.yml\n%s\n' "$line" >"$work/.env"
    check_exact "reads $line" "$(env -u COMPOSE_FILE PATH="$work/bin:$PATH" bash "$work/scripts/pipeshub-compose.sh" ps)" "docker-compose.yml:a.yml:b.yml"
  done
  printf 'export COMPOSE_FILE=c.yml\nPIPESHUB_COMPOSE_OVERRIDES=a.yml\n' >"$work/.env"
  check_exact "an exported COMPOSE_FILE line comes first" "$(env -u COMPOSE_FILE PATH="$work/bin:$PATH" bash "$work/scripts/pipeshub-compose.sh" ps)" ""
  echo 'IMAGE_TAG=x' >"$work/.env"
  check_exact "no saved list keeps the default file" "$(env -u COMPOSE_FILE PATH="$work/bin:$PATH" bash "$work/scripts/pipeshub-compose.sh" ps)" ""
  touch "$work/docker-compose.ca.yml"
  check_exact "a custom CA's file is kept" "$(env -u COMPOSE_FILE PATH="$work/bin:$PATH" bash "$work/scripts/pipeshub-compose.sh" ps)" "docker-compose.yml:docker-compose.ca.yml"
  echo 'PIPESHUB_COMPOSE_OVERRIDES=a.yml' >"$work/.env"
  check_exact "after the saved files" "$(env -u COMPOSE_FILE PATH="$work/bin:$PATH" bash "$work/scripts/pipeshub-compose.sh" ps)" "docker-compose.yml:a.yml:docker-compose.ca.yml"
  printf '#!/bin/sh\necho "$COMPOSE_PATH_SEPARATOR $COMPOSE_FILE"\n' >"$work/bin/docker"
  echo 'COMPOSE_PATH_SEPARATOR=,' >"$work/.env"
  check_exact "with the separator the list is written with, whatever .env names" "$(env -u COMPOSE_FILE -u COMPOSE_PATH_SEPARATOR PATH="$work/bin:$PATH" bash "$work/scripts/pipeshub-compose.sh" ps)" ": docker-compose.yml:docker-compose.ca.yml"
)
echo "== The command that removes etcd keeps the profiles of .env =="
# --profile replaces COMPOSE_PROFILES, and the project of a PostgreSQL install is then incomplete.
(
  info() { echo "$*"; }
  eval "$(sed -n '/^say_etcd_can_go() {/,/^}/p' "$COMPOSE_DIR/install.sh")"
  out="$(PROJECT_NAME=proj COMPOSE_FILES_SHOWN='-f docker-compose.yml' say_etcd_can_go)"
  check_exact "it names the service and no profile" "$(grep 'docker compose' <<<"$out" | sed 's/^ *//')" "docker compose -f docker-compose.yml -p proj rm -sf etcd"
)
echo "== In-tree installer: the opt-in postgres profiles =="
# SANDBOX_MODE=docker without the harness (the compatibility default, R51-COMPAT): broker mode, or the harness on in
# docker mode, would add the sandbox-broker profile too.
check "keeps postgres in COMPOSE_PROFILES" "$(COMPOSE_PROFILES=graph-neo4j,postgres,postgres-migrate AGENT_HARNESS_WORKER_ENABLED=false dp neo4j redis redis docker)" "graph-neo4j,sandbox,postgres,postgres-migrate"
check_exact "does not invent postgres" "$(AGENT_HARNESS_WORKER_ENABLED=false dp neo4j redis redis docker)" "graph-neo4j,sandbox"
check_exact "does not match a longer profile name" "$(COMPOSE_PROFILES=postgres-extra AGENT_HARNESS_WORKER_ENABLED=false dp neo4j redis redis docker)" "graph-neo4j,sandbox"
check_exact "keeps exactly the two opt-in profiles, plus metrics" "$(COMPOSE_PROFILES=graph-neo4j,postgres,postgres-migrate AGENT_HARNESS_WORKER_ENABLED=false dp neo4j redis redis docker)" "graph-neo4j,sandbox,postgres,postgres-migrate,postgres-metrics"
# the exact check does fail on a wrongly appended profile (the substring check did not)
[[ "graph-neo4j,sandbox,postgres" != "graph-neo4j,sandbox" ]] && pass "an appended postgres is caught by the exact comparison" || fail "an appended postgres is caught by the exact comparison"
check "uninstall also covers the postgres profiles" "$(grep '^ALL_COMPOSE_PROFILES=' "$INNER_INSTALLER")" 'postgres,postgres-migrate,postgres-metrics,'
check_exact "keeps the metrics profile when it is set" "$(COMPOSE_PROFILES=graph-neo4j,postgres,postgres-metrics AGENT_HARNESS_WORKER_ENABLED=false dp neo4j redis redis docker)" "graph-neo4j,sandbox,postgres,postgres-metrics"
# Monitoring is on by default wherever PostgreSQL runs; PIPESHUB_PG_METRICS=off is the opt-out.
check_exact "the document-store override adds the metrics profile" "$(PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-docstore.yml AGENT_HARNESS_WORKER_ENABLED=false dp neo4j redis redis docker)" "graph-neo4j,sandbox,postgres,postgres-migrate,postgres-metrics"
check_exact "the PostgreSQL-only override adds the metrics profile" "$(PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-only.yml AGENT_HARNESS_WORKER_ENABLED=false dp neo4j redis redis docker)" "sandbox,postgres-metrics"
check_exact "and none of the stores it removes" "$(PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-only.yml AGENT_HARNESS_WORKER_ENABLED=false dp arangodb etcd kafka docker)" "sandbox,postgres-metrics"
check_exact "the backup override turns on the profile its backup service has" "$(PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-only.yml:docker-compose.postgres-backup.yml AGENT_HARNESS_WORKER_ENABLED=false dp neo4j redis redis docker)" "sandbox,postgres,postgres-metrics"
check_exact "the postgres profile adds the metrics profile" "$(COMPOSE_PROFILES=graph-neo4j,postgres AGENT_HARNESS_WORKER_ENABLED=false dp neo4j redis redis docker)" "graph-neo4j,sandbox,postgres,postgres-metrics"
check_exact "no PostgreSQL, no metrics profile" "$(PIPESHUB_COMPOSE_OVERRIDES=docker-compose.secret-key-file.yml AGENT_HARNESS_WORKER_ENABLED=false dp neo4j redis redis docker)" "graph-neo4j,sandbox"
check_exact "PIPESHUB_PG_METRICS=off drops a saved metrics profile" "$(PG_METRICS_CHOICE=off COMPOSE_PROFILES=graph-neo4j,postgres,postgres-metrics AGENT_HARNESS_WORKER_ENABLED=false dp neo4j redis redis docker)" "graph-neo4j,sandbox,postgres"
check_exact "PIPESHUB_PG_METRICS=off with an override" "$(PG_METRICS_CHOICE=off PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-only.yml AGENT_HARNESS_WORKER_ENABLED=false dp neo4j redis redis docker)" "sandbox"
check "the sudo re-exec keeps PIPESHUB_PG_METRICS" "$(awk '/for _v in PIPESHUB_DEPLOY_TYPE/{g=1} g{print} g&&/; do$/{exit}' "$INNER_INSTALLER")" "PIPESHUB_PG_METRICS"
check "uninstall asks before deleting the PostgreSQL volume" "$(awk '/if \$FLAG_UNINSTALL; then/{g=1} g{print} g&&/^fi/{exit}' "$INNER_INSTALLER")" "Also delete the PostgreSQL data volume?"
# The .env the wizard writes carries one random password per login; an existing value is kept across --reconfigure.
wizard="$(awk '/PostgreSQL profile \(opt-in\): kept across/{g=1} g{print} g&&/^  done/{exit}' "$INNER_INSTALLER")"
(
  get_existing_val() { case "$1" in PG_NODE_PASSWORD) echo kept;; *) echo "${2:-}";; esac; }
  gen_secret() { printf 'x%.0s' $(seq 1 "${1:-32}"); }
  eval "$wizard"
  check "wizard keeps an existing PG password" "$PG_NODE_PASSWORD" "kept"
  check "wizard generates the others" "$PG_BACKUP_PASSWORD:$PG_ADMIN_PASSWORD:$PG_MONITOR_PASSWORD" "xxxxxxxxxxxxxxxx:xxxxxxxxxxxxxxxx:xxxxxxxxxxxxxxxx"
  check "wizard pins the major" "$PG_MAJOR" "18"
)
# The metrics login was set by hand before the installer wrote it, so an exported value is the one its role may hold already.
(
  get_existing_val() { echo "${2:-}"; }
  gen_secret() { printf 'x%.0s' $(seq 1 "${1:-32}"); }
  PG_MONITOR_EXPORTED=exportedmonitor PG_NODE_PASSWORD=exportednode
  eval "$wizard"
  check_exact "wizard takes an exported monitoring password" "$PG_MONITOR_PASSWORD" "exportedmonitor"
  check_exact "wizard still generates the other PG passwords" "$PG_NODE_PASSWORD" "xxxxxxxxxxxxxxxx"
)
check ".env writer lists all ten PG passwords" "$(grep -cE "^PG_[A-Z]*_PASSWORD='?\\\$\{PG_" "$INNER_INSTALLER")" "10"

# --reconfigure rebuilds COMPOSE_PROFILES from the wizard's choices; the saved override needs the PostgreSQL profiles, so they must
# survive it, and the project must still render afterwards.
(
  work="$TMP_ROOT/reconfigure-pg"; mkdir -p "$work"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/docker-compose.postgres-docstore.yml" "$COMPOSE_DIR/env.template" "$work/"
  mkdir -p "$work/postgres"
  printf 'IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nMONGO_PASSWORD=m\nREDIS_PASSWORD=r\nNEO4J_PASSWORD=n\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j,sandbox,postgres,postgres-migrate\nPIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-docstore.yml\nPG_NODE_PASSWORD=keepnode\n' >"$work/.env"
  out="$(cd "$work" && bash ./install.sh --reconfigure --yes --print-env-only 2>&1)" && pass "--reconfigure with the override exits 0" || fail "--reconfigure with the override exits 0"
  profiles="$(grep '^COMPOSE_PROFILES=' "$work/.env" | cut -d= -f2-)"
  check "--reconfigure keeps both PostgreSQL profiles" ",$profiles," ",postgres,postgres-migrate,"
  check "--reconfigure keeps the override" "$(cat "$work/.env")" "PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-docstore.yml"
  check "--reconfigure keeps an existing PG password" "$(cat "$work/.env")" "PG_NODE_PASSWORD=keepnode"
  check "the printed command lists the override" "$out" "docker-compose.postgres-docstore.yml"
  if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
    (cd "$work" && docker compose --env-file .env -f docker-compose.yml -f docker-compose.postgres-docstore.yml config -q 2>&1) \
      && pass "the project renders after --reconfigure" || fail "the project renders after --reconfigure"
  else
    pass "the project renders after --reconfigure (skipped: no docker compose here)"
  fi
  # An override with no profiles saved at all still gets both (a hand-written .env).
  printf 'IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j\nPIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-docstore.yml\n' >"$work/.env"
  (cd "$work" && bash ./install.sh --reconfigure --yes --print-env-only >/dev/null 2>&1)
  check "the override alone brings both profiles" ",$(grep '^COMPOSE_PROFILES=' "$work/.env" | cut -d= -f2-)," ",postgres,postgres-migrate,"
)

# A Docker that passes the installer's prerequisite checks: the print-only runs below need no Docker on this machine.
PREREQ_BIN="$TMP_ROOT/prereq-docker"; mkdir -p "$PREREQ_BIN"
printf '#!/bin/sh\n[ "$1" = volume ] && exit 1\nexit 0\n' >"$PREREQ_BIN/docker"; chmod +x "$PREREQ_BIN/docker"

# With an external Redis the sandbox broker cannot run (docker-compose.external-redis.yml removes the service it starts
# after), so a hardened install must stay on SANDBOX_MODE=docker and the project must still render.
(
  work="$TMP_ROOT/external-redis"; mkdir -p "$work"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/docker-compose.external-redis.yml" "$COMPOSE_DIR/env.template" "$work/"
  base='IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nMONGO_PASSWORD=m\nREDIS_PASSWORD=r\nNEO4J_PASSWORD=n\nQDRANT_API_KEY=q\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nPIPESHUB_HARDENED=true\nREDIS_HOST=redis.example.com\nREDIS_TLS_ENABLED=true\nPIPESHUB_COMPOSE_OVERRIDES=docker-compose.external-redis.yml\n'
  for case in "on docker:SANDBOX_MODE=docker" "on the broker:SANDBOX_MODE=broker" "without SANDBOX_MODE:"; do
    for mode in "" --reconfigure; do
      printf "$base"'COMPOSE_PROFILES=graph-neo4j,sandbox\n%s\n' "${case#*:}" >"$work/.env"
      name="external Redis, ${case%%:*} ${mode:-reuse}"
      status=0
      (cd "$work" && PATH="$PREREQ_BIN:$PATH" PIPESHUB_IMAGE_CAPABILITIES=sandbox-broker,agent-harness bash ./install.sh $mode --yes --print-env-only >/dev/null 2>&1) || status=$?
      check_exact "$name exits 0" "$status" "0"
      check_exact "$name runs code on docker" "$(grep '^SANDBOX_MODE=' "$work/.env")" "SANDBOX_MODE=docker"
      check_exact "$name starts no broker" "$(grep '^COMPOSE_PROFILES=' "$work/.env" | grep -c sandbox-broker)" "0"
    done
  done
  if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
    (cd "$work" && docker compose --env-file .env -f docker-compose.yml -f docker-compose.external-redis.yml config -q 2>&1) \
      && pass "the external Redis project renders" || fail "the external Redis project renders"
    check_exact "nothing waits for a sandbox broker" "$(cd "$work" && docker compose --env-file .env -f docker-compose.yml -f docker-compose.external-redis.yml config --format json 2>/dev/null \
      | python3 -c 'import json, sys; print(repr(json.load(sys.stdin)["services"]["pipeshub-ai"]["environment"].get("SANDBOX_BROKER_BACKEND")))')" "''"
  else
    pass "the external Redis project renders (skipped: no docker compose here)"
  fi
  eval "$(extract_fn no_broker_override "$INNER_INSTALLER")"
  eval "$(extract_fn pg_only_override "$INNER_INSTALLER")"
  eval "$(extract_fn image_can "$INNER_INSTALLER")"
  eval "$(extract_fn engines_unsupported_reason "$INNER_INSTALLER")"
  check "external Redis refuses coding engines" \
    "$(PIPESHUB_COMPOSE_OVERRIDES=docker-compose.external-redis.yml engines_unsupported_reason sandbox-broker,agent-harness true slim docker)" "coding engines need the sandbox broker"
  check_exact "and the bundled Redis does not" "$(PIPESHUB_COMPOSE_OVERRIDES= engines_unsupported_reason sandbox-broker,agent-harness true slim docker)" ""
)

# A file named on a later run is added to the saved ones, not put in their place: adding HTTPS to an install with an
# external Redis must not bring the bundled stores back, and the next plain run must still have both.
(
  work="$TMP_ROOT/add-override"; mkdir -p "$work"
  PATH="$PREREQ_BIN:$PATH"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/docker-compose.external-redis.yml" \
    "$COMPOSE_DIR/docker-compose.https.yml" "$COMPOSE_DIR/env.template" "$work/"
  both="docker-compose.external-redis.yml:docker-compose.https.yml"
  for mode in "" --upgrade --reconfigure; do
    name="adding HTTPS ${mode:-on reuse}"
    printf 'IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nMONGO_PASSWORD=m\nREDIS_PASSWORD=r\nNEO4J_PASSWORD=n\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j,sandbox\nPIPESHUB_COMPOSE_OVERRIDES=docker-compose.external-redis.yml\n' >"$work/.env"
    out="$(cd "$work" && PIPESHUB_COMPOSE_OVERRIDES=docker-compose.https.yml bash ./install.sh $mode --yes --print-env-only 2>&1)"
    check "$name runs with both files" "$out" "-f docker-compose.external-redis.yml -f docker-compose.https.yml"
    check_exact "$name saves both" "$(grep '^PIPESHUB_COMPOSE_OVERRIDES=' "$work/.env")" "PIPESHUB_COMPOSE_OVERRIDES=$both"
    out="$(cd "$work" && env -u PIPESHUB_COMPOSE_OVERRIDES bash ./install.sh --yes --print-env-only 2>&1)"
    check "the plain run after $name keeps both" "$out" "-f docker-compose.external-redis.yml -f docker-compose.https.yml"
  done
  for fn in override_key override_keys saved_overrides_not_given merge_compose_overrides; do
    eval "$(extract_fn "$fn" "$INNER_INSTALLER")"
  done
  check_exact "a full list is taken in the order given" "$(merge_compose_overrides b.yml a.yml:b.yml)" "a.yml:b.yml"
  check_exact "a new file goes after the saved ones" "$(merge_compose_overrides a.yml:b.yml c.yml:a.yml)" "a.yml:b.yml:c.yml"
  check_exact "the base file is not listed" "$(merge_compose_overrides a.yml docker-compose.yml)" "a.yml"
  check_exact "nothing saved, nothing given" "$(merge_compose_overrides '' '')" ""
)

# Saved files a run did not name are said, can be replaced on purpose, are one file however their path is written, and a
# missing one neither hides where it is listed nor keeps the stack from stopping.
(
  work="$TMP_ROOT/replace-override"; mkdir -p "$work"
  PATH="$PREREQ_BIN:$PATH"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/docker-compose.external-redis.yml" \
    "$COMPOSE_DIR/docker-compose.https.yml" "$COMPOSE_DIR/docker-compose.parsing.yml" "$COMPOSE_DIR/env.template" "$work/"
  saved_env() { printf 'IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nMONGO_PASSWORD=m\nREDIS_PASSWORD=r\nNEO4J_PASSWORD=n\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j,sandbox\nPIPESHUB_COMPOSE_OVERRIDES=%s\n' "$1" >"$work/.env"; }
  saved_line() { grep '^PIPESHUB_COMPOSE_OVERRIDES=' "$work/.env"; }
  run() { (cd "$work" && PIPESHUB_COMPOSE_OVERRIDES="$1" bash ./install.sh "${@:2}" 2>&1); }

  saved_env docker-compose.external-redis.yml
  out="$(run docker-compose.https.yml --upgrade --yes --print-env-only)"
  check "a run says which saved files it added" "$out" "Added from .env: docker-compose.external-redis.yml"
  check "and how to leave them out" "$out" "--replace-overrides"
  out="$(run docker-compose.external-redis.yml:docker-compose.https.yml --yes --print-env-only)"
  check_exact "and nothing when the list names them all" "$(printf '%s' "$out" | grep -c 'Added from .env')" "0"

  for mode in "" --upgrade --reconfigure; do
    saved_env docker-compose.external-redis.yml
    out="$(run docker-compose.https.yml $mode --yes --print-env-only --replace-overrides)"
    check_exact "--replace-overrides ${mode:-on reuse} saves only the given file" "$(saved_line)" "PIPESHUB_COMPOSE_OVERRIDES=docker-compose.https.yml"
    check_exact "--replace-overrides ${mode:-on reuse} launches only the given file" "$(printf '%s' "$out" | grep -c -- '-f docker-compose.external-redis.yml')" "0"
    saved_env docker-compose.external-redis.yml
    run "" $mode --yes --print-env-only --replace-overrides >/dev/null
    check_exact "an empty list with --replace-overrides ${mode:-on reuse} leaves none" "$(saved_line | cut -d= -f2- | tr -d "'")" ""
  done
  saved_env docker-compose.external-redis.yml
  status=0; out="$(cd "$work" && env -u PIPESHUB_COMPOSE_OVERRIDES bash ./install.sh --yes --print-env-only --replace-overrides 2>&1)" || status=$?
  check "--replace-overrides without a list is refused" "$status:$out" "PIPESHUB_COMPOSE_OVERRIDES"
  check_exact "and keeps the saved one" "$(saved_line)" "PIPESHUB_COMPOSE_OVERRIDES=docker-compose.external-redis.yml"
  for flag in --stop --uninstall; do
    status=0; out="$(run docker-compose.https.yml $flag --yes --replace-overrides)" || status=$?
    check "--replace-overrides with $flag is refused" "$status:$out" "1:"
    check "and says why ($flag)" "$out" "--replace-overrides saves a new list"
  done

  # On a fresh install the engine flags start the stack too; the two together stop the run just after that check.
  rm -f "$work/.env"
  out="$(run '' --yes --replace-overrides --enable-engines --disable-engines)"
  check "--replace-overrides goes with a fresh install that asks for engines" "$out" "cannot be combined"
  check_exact "and is not refused" "$(printf '%s' "$out" | grep -c 'saves a new list')" "0"
  saved_env docker-compose.external-redis.yml
  out="$(run docker-compose.https.yml --yes --replace-overrides --enable-engines)" || true
  check "but not with the engine steps alone" "$out" "--replace-overrides saves a new list"

  saved_env docker-compose.https.yml
  out="$(run "$work/docker-compose.https.yml" --yes --print-env-only)"
  check_exact "an absolute path of a saved file is the same file" "$(printf '%s' "$out" | awk '/docker compose .*-f/ && !seen++' | grep -o 'docker-compose.https.yml' | wc -l | tr -d ' ')" "1"
  saved_env "$work/docker-compose.https.yml"
  out="$(run docker-compose.https.yml --yes --print-env-only)"
  check_exact "and a relative path of a saved absolute one" "$(printf '%s' "$out" | awk '/docker compose .*-f/ && !seen++' | grep -o 'docker-compose.https.yml' | wc -l | tr -d ' ')" "1"

  saved_env docker-compose.gone.yml
  status=0; out="$(cd "$work" && env -u PIPESHUB_COMPOSE_OVERRIDES bash ./install.sh --upgrade --yes --print-env-only 2>&1)" || status=$?
  check "a missing saved file stops the run" "$status:$out" "1:"
  check "and names the line of .env to edit" "$out" "PIPESHUB_COMPOSE_OVERRIDES line of ${work}/.env"
  out="$(cd "$work" && env -u PIPESHUB_COMPOSE_OVERRIDES PIPESHUB_UPDATE_HELPER=off bash -c 'docker() { echo "docker $*"; }; export -f docker; bash ./install.sh --stop' 2>&1)"
  check "--stop still stops without it" "$out" "down --remove-orphans"
  check_exact "and passes no missing file" "$(printf '%s' "$out" | grep '^docker compose' | grep -c gone)" "0"

  # A value the files require and .env does not have: Compose's own message, and nothing about pulling images.
  saved_env docker-compose.external-redis.yml
  printf 'REDIS_HOST=redis.example.com\n' >>"$work/.env"
  # A recording Docker: it passes the prerequisite checks and refuses the configuration as Compose does.
  mkdir -p "$work/bin"
  cat >"$work/bin/docker" <<'STUB'
#!/usr/bin/env bash
printf '%s\n' "$*" >>"$DOCKER_LOG"
case "$*" in
  "compose version --short") echo 2.34.0 ;;
  compose*"config -q"*) echo "required variable REDIS_TLS_ENABLED is missing a value: Set REDIS_TLS_ENABLED in .env to true, or to false for a Redis without TLS" >&2; exit 15 ;;
  "volume inspect"*|"image inspect"*) exit 1 ;;
esac
exit 0
STUB
  chmod +x "$work/bin/docker"; : >"$work/docker.log"
  status=0; out="$(cd "$work" && env -u PIPESHUB_COMPOSE_OVERRIDES PATH="$work/bin:$PATH" DOCKER_LOG="$work/docker.log" PIPESHUB_UPDATE_HELPER=off PIPESHUB_GVISOR=skip bash ./install.sh --upgrade --yes 2>&1)" || status=$?
  check "a missing required value stops the run" "$status:$out" "1:"
  check "with Compose's own message" "$out" "Set REDIS_TLS_ENABLED in .env"
  check_exact "and no word about pulling images" "$(printf '%s' "$out" | grep -c 'could not be pulled')" "0"
  check_exact "Compose was asked" "$(grep -c 'config -q' "$work/docker.log")" "1"
  check_exact "and nothing was pulled, built or started" "$(grep -cE '^compose .* (pull|build|up)( |$)' "$work/docker.log")" "0"
)

# A store on the operator's own server gets none of the bundled store's maintenance, even with its old volume still
# there: the conversion would start the bundled MongoDB, the Qdrant walk the bundled Qdrant.
(
  log="$TMP_ROOT/external-maintenance.log"
  PROJECT_NAME=testproj COMPOSE_FILES=(-f docker-compose.yml) ENV_FILE=/dev/null COMPOSE_FILE=docker-compose.yml
  info() { :; }; warn() { :; }; success() { :; }; die() { exit 1; }
  volume_exists() { return 0; }
  mongo_container_ids() { echo abc; }
  mongo_probe_name() { echo probe; }
  start_mongo_probe() { return 1; }
  stop_mongo_probe() { :; }
  mark_started() { :; }
  acquire_qdrant_lock() { echo lock >>"$log"; exit 1; }
  qdrant_volume_release() { return 1; }
  docker() {
    echo "$*" >>"$log"
    case "$*" in
      *"config --images mongodb"*) echo mongo:8 ;;
      *"config --images qdrant"*) echo qdrant/qdrant:v1.19.2 ;;
    esac
  }
  for fn in external_store_override project_has_mongodb migrate_mongo_to_replset upgrade_qdrant_storage_locked qdrant_image_version qdrant_minor; do
    eval "$(extract_fn "$fn" "$INNER_INSTALLER")"
  done
  PIPESHUB_COMPOSE_OVERRIDES=docker-compose.https.yml:docker-compose.external-mongodb.yml
  : >"$log"; (migrate_mongo_to_replset) >/dev/null 2>&1
  check_exact "an external MongoDB: the old bundled volume is left alone" "$(wc -l <"$log" | tr -d ' ')" "0"
  PIPESHUB_COMPOSE_OVERRIDES= MONGO_URI=mongodb://admin:x@mongodb:27017/
  : >"$log"; (migrate_mongo_to_replset) >/dev/null 2>&1
  check "the bundled MongoDB is still converted when .env only names an address" "$(cat "$log")" "stop pipeshub-ai mongodb"
  PIPESHUB_COMPOSE_OVERRIDES=docker-compose.external-qdrant.yml QDRANT_TARGET_VERSION=""
  : >"$log"; (upgrade_qdrant_storage_locked; printf 'target=[%s]\n' "$QDRANT_TARGET_VERSION" >>"$log") >/dev/null 2>&1
  check_exact "an external Qdrant: no walk and nothing to record afterwards" "$(cat "$log")" "target=[]"
  PIPESHUB_COMPOSE_OVERRIDES=
  : >"$log"; (upgrade_qdrant_storage_locked) >/dev/null 2>&1
  check "the bundled Qdrant is still walked" "$(cat "$log")" "lock"
)

# A service this run's files no longer run still has the container an earlier run started (the HTTPS proxy on 80 and
# 443, the sandbox broker after a move to an external Redis): `up` leaves it, so the installer removes it.
(
  log="$TMP_ROOT/withdrawn.log"
  PROJECT_NAME=testproj COMPOSE_FILES=(-f docker-compose.yml) ENV_FILE=/dev/null
  info() { echo "info $*" >>"$log"; }; warn() { echo "warn $*" >>"$log"; }
  docker() {
    case "$*" in
      *"config --services"*) [[ "$listed" == fail ]] && return 1; printf '%s\n' $listed ;;
      "ps -a "*) local svc="$*"; svc="${svc##*compose.service=}"; echo "id-${svc%% *} $made_by" ;;
      "rm -f"*) echo "$*" >>"$log" ;;
    esac
  }
  for fn in pg_only_override no_broker_override remove_withdrawn_containers; do
    eval "$(extract_fn "$fn" "$INNER_INSTALLER")"
  done
  removed() { PIPESHUB_COMPOSE_OVERRIDES="$1" listed="$2"; : >"$log"; remove_withdrawn_containers; grep '^rm' "$log" | tr '\n' ' '; }
  made_by=/srv/pipeshub/docker-compose.yml,/srv/pipeshub/docker-compose.https.yml
  check_exact "the proxy goes when its file does" "$(removed '' 'pipeshub-ai redis')" "rm -f id-caddy "
  check_exact "and stays with it" "$(removed docker-compose.https.yml 'pipeshub-ai caddy')" ""
  check_exact "an external Redis also retires the broker and egress proxy" \
    "$(removed docker-compose.external-redis.yml:docker-compose.https.yml 'pipeshub-ai caddy')" "rm -f id-sandbox-broker rm -f id-egress-proxy "
  check_exact "a caddy of the operator's own stays" "$(made_by=/srv/proxy/compose.yml; removed '' 'pipeshub-ai redis')" ""
  check_exact "nothing goes when Compose cannot list the services" "$(removed '' fail)" ""
  check_exact "the installer does it after the start" \
    "$(awk '/compose_up_with_mongo_heal "up/{up=NR} /^remove_withdrawn_containers$/{at=NR} END{print (up && at>up) ? "yes" : "no"}' "$INNER_INSTALLER")" "yes"
)

# A withdrawn HTTPS proxy still holds 80 and 443: when the new files publish one of them it has to go before the start,
# which would otherwise fail on it on every run. The whole installer, against a Docker that refuses the bind as the daemon does.
(
  for case in "prebuilt:80" "build:443" "elsewhere:3000"; do
    mode="${case%%:*}"; port="${case#*:}"
    work="$TMP_ROOT/withdrawn-port-$mode"; mkdir -p "$work/bin" "$work/deployment/docker-compose"; dir="$work/deployment/docker-compose"
    cp "$INNER_INSTALLER" "$dir/install.sh"; cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/env.template" "$dir/"
    cat >"$work/bin/docker" <<'STUB'
#!/usr/bin/env bash
printf '%s\n' "$*" >>"$STATE/log"
case "$*" in
  "compose version --short") echo 2.34.0 ;;
  compose*"config --services"*) echo pipeshub-ai ;;
  compose*" config") printf '    ports:\n      - mode: ingress\n        published: "%s"\n' "$PUBLISHED" ;;
  ps*"service=caddy"*) [[ ! -e "$STATE/caddy" ]] || echo "c4ddy /x/docker-compose.yml,/x/docker-compose.https.yml" ;;
  "port c4ddy") printf '80/tcp -> 0.0.0.0:80\n443/tcp -> [::]:443\n' ;;
  "rm -f c4ddy") rm -f "$STATE/caddy" ;;
  compose*" up -d"*)
    if [[ -e "$STATE/caddy" && ( "$PUBLISHED" == 80 || "$PUBLISHED" == 443 ) ]]; then echo "port is already allocated" >&2; exit 1; fi
    [[ -z "${UP_FAILS:-}" ]] || exit 1 ;;
  "volume inspect"*) exit 1 ;;
esac
exit 0
STUB
    printf '#!/bin/sh\n' >"$work/bin/ss"  # no port of this host is taken: a CI runner may hold 443 itself
    chmod +x "$work/bin/docker" "$work/bin/ss"; : >"$work/Dockerfile"  # what --build looks for
    printf 'IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nMONGO_PASSWORD=m\nREDIS_PASSWORD=r\nNEO4J_PASSWORD=n\nAPP_PORT=%s\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j\n' "$port" >"$dir/.env"
    flags=(--upgrade --yes); [[ "$mode" != build ]] || flags+=(--build)
    launch() { (cd "$dir" && env -u PIPESHUB_COMPOSE_OVERRIDES PATH="$work/bin:$PATH" STATE="$work" PUBLISHED="$port" PIPESHUB_UPDATE_HELPER=off PIPESHUB_GVISOR=skip PIPESHUB_IMAGE_VERIFY=off HEALTH_WAIT_SECS=1 "$@" bash ./install.sh "${flags[@]}" 2>&1 </dev/null); }
    : >"$work/caddy"; : >"$work/log"
    out="$(launch UP_FAILS=1)"
    if [[ "$mode" == elsewhere ]]; then
      check_exact "a proxy holding no needed port survives a failed start" "$([[ -e "$work/caddy" ]] && echo kept || echo gone)" "kept"
    else
      check "a failed start after freeing port $port says HTTPS is off ($mode)" "$out" "HTTPS is off"
      out="$(launch)"
      check_exact "and no second run trips over the proxy ($mode)" "$(printf '%s' "$out" | grep -c 'already allocated')" "0"
    fi
    : >"$work/caddy"; : >"$work/log"
    out="$(launch)"
    check_exact "moving from HTTPS to port $port starts ($mode)" "$(printf '%s' "$out" | grep -cE 'already allocated|docker compose up.*failed')" "0"
    check_exact "and the proxy is gone ($mode)" "$([[ -e "$work/caddy" ]] && echo kept || echo gone)" "gone"
    [[ "$mode" != build ]] || check_exact "the images are built before the proxy goes" \
      "$(awk '/^compose .* build/ && !b {b=NR} /^rm -f c4ddy/ {r=NR} END {print (b && r>b) ? "yes" : "no"}' "$work/log")" "yes"
  done
)

# A store on the operator's server is said on every launch while the bundled volume is still here: whether an earlier launch
# already used the server cannot be told after --stop or --print-env-only. The whole installer against a stub.
(
  work="$TMP_ROOT/moved-stores"; mkdir -p "$work/bin"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/docker-compose.https.yml" "$COMPOSE_DIR/docker-compose.external-mongodb.yml" \
    "$COMPOSE_DIR/docker-compose.external-redis.yml" "$COMPOSE_DIR/env.template" "$work/"
  cat >"$work/bin/docker" <<'STUB'
#!/usr/bin/env bash
case "$*" in
  "compose version --short") echo 2.34.0 ;;
  "volume inspect"*) [[ " ${VOLUMES:-} " == *" ${*: -1} "* ]] || exit 1 ;;
esac
exit 0
STUB
  chmod +x "$work/bin/docker"
  launch() { # args: saved overrides, then NAME=value for the run
    printf 'IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nMONGO_PASSWORD=m\nREDIS_PASSWORD=r\nNEO4J_PASSWORD=n\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j\nPUBLIC_HOST=a.example.com\nMONGO_URI=mongodb://db.example.com\nREDIS_HOST=r.example.com\nREDIS_TLS_ENABLED=true\nPIPESHUB_COMPOSE_OVERRIDES=%s\n' "$1" >"$work/.env"
    (cd "$work" && env -u PIPESHUB_COMPOSE_OVERRIDES PATH="$work/bin:$PATH" PIPESHUB_UPDATE_HELPER=off PIPESHUB_GVISOR=skip PIPESHUB_IMAGE_VERIFY=off HEALTH_WAIT_SECS=1 "${@:2}" bash ./install.sh --upgrade --yes 2>&1 </dev/null); }

  both=docker-compose.external-mongodb.yml:docker-compose.external-redis.yml
  said() { printf '%s' "$out" | grep -c 'none of it was copied'; }
  out="$(launch $both VOLUMES="testproj_mongodb_data testproj_redis_data")"
  check "moving MongoDB says which volume keeps the data" "$out" "testproj_mongodb_data"
  check "and that an empty server has no accounts" "$out" "the first account created on it is its administrator"
  check "and what protects that sign-up" "$out" "asks for PIPESHUB_SETUP_TOKEN, except on releases 1.3.0 and earlier"
  check "and how to end the note" "$out" "docker compose -p testproj rm -sf mongodb && docker volume rm testproj_mongodb_data"
  check_exact "Redis is said too" "$(said)" "2"
  again() { (cd "$work" && env -u PIPESHUB_COMPOSE_OVERRIDES PATH="$work/bin:$PATH" PIPESHUB_UPDATE_HELPER=off PIPESHUB_GVISOR=skip PIPESHUB_IMAGE_VERIFY=off HEALTH_WAIT_SECS=1 VOLUMES=testproj_mongodb_data "$@" 2>&1 </dev/null); }
  out="$(again bash ./install.sh --upgrade --yes)"
  check_exact "a second launch says it again" "$(said)" "1"
  again bash ./install.sh --stop >/dev/null
  out="$(again bash ./install.sh --upgrade --yes)"
  check_exact "so does the launch after --stop" "$(said)" "1"
  launch '' >/dev/null
  out="$(again env PIPESHUB_COMPOSE_OVERRIDES=docker-compose.external-mongodb.yml bash ./install.sh --upgrade --yes --print-env-only)"
  check_exact "--print-env-only launches nothing and says nothing" "$(said)" "0"
  out="$(again bash ./install.sh --upgrade --yes)"
  check_exact "the launch after it does" "$(said)" "1"
  out="$(again env VOLUMES= bash ./install.sh --upgrade --yes)"
  check_exact "with the volume removed, or a new install, nothing is said" "$(said)" "0"
  out="$(launch '' VOLUMES="testproj_mongodb_data")"
  check_exact "nor about a bundled store in use" "$(said)" "0"
)

# Only the HTTPS proxy's removal takes HTTPS away, and a Redis repair is for the bundled one.
(
  log="$TMP_ROOT/neutral.log"; : >"$log"
  PROJECT_NAME=testproj COMPOSE_FILES=(-f docker-compose.yml) ENV_FILE=/dev/null _USE_BUILD=false RELEASED_NOTE=""
  info() { :; }; warn() { echo "$*" >>"$log"; }
  docker() {
    case "$*" in
      *"config --services"*) echo pipeshub-ai ;;
      *" config") echo '        published: "8095"' ;;
      ps*"service=sandbox-broker"*) echo "br0ker /x/docker-compose.yml" ;;
      "port br0ker") echo '8095/tcp -> 0.0.0.0:8095' ;;
      ps*"service=redis"*) echo redis-asked >>"$log" ;;
    esac
  }
  for fn in external_store_override pg_only_override no_broker_override remove_withdrawn_containers repair_redis_aof; do
    eval "$(extract_fn "$fn" "$INNER_INSTALLER")"
  done
  PIPESHUB_COMPOSE_OVERRIDES=docker-compose.external-redis.yml
  remove_withdrawn_containers before-start
  check "another service's early removal is said" "$(cat "$log")" "The sandbox-broker container was removed"
  check_exact "without a word about HTTPS" "$(grep -c HTTPS "$log")" "0"
  : >"$log"; REDIS_AOF_HEAL_TRIED=false; repair_redis_aof || true
  check_exact "an external Redis: the old bundled container is not inspected" "$(cat "$log")" ""
  PIPESHUB_COMPOSE_OVERRIDES=; repair_redis_aof || true
  check_exact "the bundled one is" "$(cat "$log")" "redis-asked"
)

# Coding engines run only in the broker's sandboxes: an install moved to files without it stops saying they are on.
(
  work="$TMP_ROOT/engines-external-redis"; mkdir -p "$work"
  PATH="$PREREQ_BIN:$PATH"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/docker-compose.external-redis.yml" "$COMPOSE_DIR/env.template" "$work/"
  for mode in "" --upgrade; do
    printf 'IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nMONGO_PASSWORD=m\nREDIS_PASSWORD=r\nNEO4J_PASSWORD=n\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j,sandbox\nSANDBOX_MODE=broker\nHARNESS_ENGINE_RUNS=true\nPIPESHUB_ENGINES=on\nPIPESHUB_COMPOSE_OVERRIDES=docker-compose.external-redis.yml\n' >"$work/.env"
    out="$(cd "$work" && env -u PIPESHUB_COMPOSE_OVERRIDES PIPESHUB_IMAGE_CAPABILITIES=sandbox-broker,agent-harness bash ./install.sh $mode --yes --print-env-only 2>&1)"
    check "external Redis ${mode:-on reuse} says engines are off" "$out" "Coding engines are off: they need the sandbox broker"
    check_exact "and ${mode:-reuse} saves it" "$(grep -E '^(HARNESS_ENGINE_RUNS|PIPESHUB_ENGINES)=' "$work/.env" | sort | tr '\n' ' ')" "HARNESS_ENGINE_RUNS=false PIPESHUB_ENGINES=off "
  done
  sed -e '/^HARNESS_ENGINE_RUNS=/d' -e '/^PIPESHUB_ENGINES=/d' "$work/.env" >"$work/.env.new" && mv "$work/.env.new" "$work/.env"
  out="$(cd "$work" && env -u PIPESHUB_COMPOSE_OVERRIDES HARNESS_ENGINE_RUNS=true PIPESHUB_IMAGE_CAPABILITIES=sandbox-broker,agent-harness bash ./install.sh --upgrade --yes --print-env-only 2>&1)"
  check "external Redis turns off a switch that is only exported" "$out" "Coding engines are off: they need the sandbox broker"
  check_exact "and .env says so, which Compose reads once the export is gone" "$(grep '^HARNESS_ENGINE_RUNS=' "$work/.env")" "HARNESS_ENGINE_RUNS=false"
)

# --reconfigure rewrites .env in full; keys the operator added by hand (SEARXNG_SECRET, CRAWL4AI_API_TOKEN, ...) must
# come back, written so that the installer can source them, and keys the installer leaves out on purpose must not.
(
  work="$TMP_ROOT/reconfigure-carry"; mkdir -p "$work"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/env.template" "$work/"
  printf 'IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j,sandbox\n' >"$work/.env"
  printf '%s\n' 'SEARXNG_SECRET=old' 'CRAWL4AI_API_TOKEN=tok' 'SEARXNG_SECRET=s3cret' "HAND_SPACED='two words'" \
    "HAND_APOS=\"se'cret\"" "HAND_APOS2=\"cr'et\"" "HAND_LITERAL='pa\$word'" 'HAND_EMPTY=' '# HAND_COMMENTED=1' '' \
    'HAND_EQ=c2VjcmV0==' 'HAND_HASH=pa#ss' 'HAND_DQ="dq words"' 'HAND_TRAILING=val # note' \
    'PIPESHUB_APP_PINNED=pipeshubai/pipeshub-ai@sha256:abc' 'ARANGO_MEMORY_LIMIT=4G' \
    'HAND_BS2='\''C:\cache\\'\''' "HAND_PATH='C:\cache'" 'EXTRA_KEY=fromold' \
    'UID=1000' "HAND_ML='first" 'HAND_INSIDE=inside-text' "last'" 'EXPORTED_KEY=fromold' \
    'PATH=/nonexistent' 'FLAG_PRINT_ENV_ONLY=false' 'export HAND_EXPORTED=kept' 'HAND_TOKEN=tok' >>"$work/.env"
  printf "EXTRA_KEY=fromextra\nexport EXPORTED_KEY=fromextra\nEXTRA_ML='first\nHAND_TOKEN=inside-text\nlast'\n" >"$work/extra.env"
  status=0
  out="$(cd "$work" && PIPESHUB_ENV_EXTRA="$work/extra.env" bash ./install.sh --reconfigure --yes --print-env-only 2>&1)" || status=$?
  check_exact "--reconfigure with hand-added keys exits 0" "$status" "0"
  env_now="$(cat "$work/.env")"
  check "a hand-added key survives --reconfigure" "$env_now" $'\nCRAWL4AI_API_TOKEN=tok\n'
  check_exact "the last value of a repeated key wins, once" "$(grep '^SEARXNG_SECRET=' "$work/.env")" "SEARXNG_SECRET=s3cret"
  check "a value with a space comes back quoted" "$env_now" $'\nHAND_SPACED=\'two words\'\n'
  check_exact "the quoted value sources back as typed" "$(set -e; set -a; . "$work/.env"; printf '%s' "$HAND_SPACED")" "two words"
  check_exact "a base64 secret, a # inside and a double-quoted value source back as typed" \
    "$(set -e; set -a; . "$work/.env"; printf '%s|%s|%s' "$HAND_EQ" "$HAND_HASH" "$HAND_DQ")" "c2VjcmV0==|pa#ss|dq words"
  check_exact "a value with a trailing comment is left out" "$(grep -c '^HAND_TRAILING=' "$work/.env")" "0"
  check_exact "a \$ in single quotes is carried as written" "$(grep '^HAND_LITERAL=' "$work/.env")" "HAND_LITERAL='pa\$word'"
  check_exact "a value that cannot be written back is left out" "$(grep -cE '^HAND_APOS2?=' "$work/.env")" "0"
  check "the warning names the key and the backup" "$out" "HAND_APOS was not carried over"
  check "the warning names the backup file" "$(grep 'HAND_APOS2 was not carried over' <<<"$out")" ".env.bak."
  [[ "$out" != *"se'"* ]] && pass "the refused values are not printed" || fail "the refused values are not printed"
  check_exact "empty values and comments are not carried" "$(grep -cE '^(# )?HAND_(EMPTY|COMMENTED)=' "$work/.env")" "0"
  check_exact "installer-owned keys left out are not resurrected" "$(grep -cE '^(PIPESHUB_APP_PINNED|ARANGO_MEMORY_LIMIT)=' "$work/.env")" "0"
  check_exact "a key from PIPESHUB_ENV_EXTRA wins, once" "$(grep '^EXTRA_KEY=' "$work/.env")" "EXTRA_KEY=fromextra"
  check_exact "a path with backslashes, or an even run at the end, sources back as typed" \
    "$(set -e; set -a; . "$work/.env"; printf '%s|%s' "$HAND_PATH" "$HAND_BS2")" 'C:\cache|C:\cache\\'
  check_exact "and comes back quoted" "$(grep '^HAND_PATH=' "$work/.env")" "HAND_PATH='C:\\cache'"
  check_exact "a variable bash will not let a file set is left out" "$(grep -c '^UID=' "$work/.env")" "0"
  check "and named in the warning" "$out" "UID was not carried over"
  check_exact "a line inside a value that spans lines is not read as a key" "$(grep -cE '^HAND_(INSIDE|ML)=' "$work/.env")" "0"
  check_exact "an export line from PIPESHUB_ENV_EXTRA wins over the old value" "$(grep -E '^(export )?EXPORTED_KEY=' "$work/.env")" "export EXPORTED_KEY=fromextra"
  check_exact "a name the installer uses itself is not carried" "$(grep -cE '^(PATH|FLAG_PRINT_ENV_ONLY)=' "$work/.env")" "0"
  check "and named in the warning" "$out" "PATH was not carried over"
  check_exact "a KEY= line inside a multi-line value of PIPESHUB_ENV_EXTRA does not hide the old key" "$(grep '^HAND_TOKEN=' "$work/.env" | tail -1)" "HAND_TOKEN=tok"
  check_exact "an old export line is carried as a plain assignment" "$(grep -E '^(export )?HAND_EXPORTED=' "$work/.env")" "HAND_EXPORTED=kept"
  # The project is the installer's: a PROJECT_NAME line in the old .env neither comes back nor changes -p.
  check_exact "PROJECT_NAME is not carried over" "$(grep -c '^PROJECT_NAME=' "$work/.env")" "0"
  _proj="$(grep '^COMPOSE_PROJECT_NAME=' "$work/.env" | cut -d= -f2-)"
  check "the printed command uses the project .env records" "$out" "-p ${_proj} up -d"
  [[ -n "$_proj" && "$out" != *"-p testproj"* ]] && pass "the stale PROJECT_NAME is not used for -p" || fail "the stale PROJECT_NAME is not used for -p"
  (cd "$work" && bash ./install.sh --reconfigure --yes --print-env-only >/dev/null 2>&1)
  check_exact "a second --reconfigure keeps one line per carried key" "$(grep -c '^SEARXNG_SECRET=' "$work/.env"):$(grep -c '^HAND_SPACED=' "$work/.env")" "1:1"
  check_exact "a second --reconfigure keeps the EXTRA_KEY from the first" "$(grep '^EXTRA_KEY=' "$work/.env")" "EXTRA_KEY=fromextra"
  check_exact "and the key the first got from an export line" "$(grep -E '^(export )?EXPORTED_KEY=' "$work/.env")" "EXPORTED_KEY=fromextra"
)

# The largest repository an agent may clone: the option or the variable, saved once, kept, and refused when unusable.
(
  work="$TMP_ROOT/repo-max"; mkdir -p "$work"
  cp "$INNER_INSTALLER" "$work/install.sh"; cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/env.template" "$work/"
  printf 'IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nAPP_PORT=3000\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j,sandbox\n' >"$work/.env"
  run() { (cd "$work" && bash ./install.sh "$@" --yes --print-env-only 2>&1); }
  saved() { grep '^HARNESS_REPO_MAX_MB=' "$work/.env" | tr '\n' ' '; }
  run >/dev/null; check_exact "no repository limit is written unasked" "$(saved)" ""
  run --repo-max-mb 2048 >/dev/null; check_exact "--repo-max-mb is saved" "$(saved)" "HARNESS_REPO_MAX_MB=2048 "
  run --reconfigure >/dev/null; check_exact "--reconfigure keeps it" "$(saved)" "HARNESS_REPO_MAX_MB=2048 "
  HARNESS_REPO_MAX_MB=3000 run >/dev/null; check_exact "an exported value replaces the saved one" "$(saved)" "HARNESS_REPO_MAX_MB=3000 "
  for bad in 0 5000 2G 1.5 -1; do
    status=0; out="$(run --repo-max-mb "$bad")" || status=$?
    check_exact "--repo-max-mb ${bad} is refused" "$((status != 0))" "1"
    check "and says what is accepted (${bad})" "$out" "from 1 to 4096"
  done
  status=0; out="$(cd "$work" && bash ./install.sh --repo-max-mb 100 --enable-engines --yes 2>&1)" || status=$?
  check_exact "it is refused beside an engine-only run, which would not apply it" "$((status != 0))" "1"
  for flag in --enable-engines --disable-engines; do
    status=0; out="$(cd "$work" && HARNESS_REPO_MAX_MB=100 bash ./install.sh "$flag" --yes 2>&1)" || status=$?
    check_exact "an exported value is refused there too (${flag})" "$((status != 0))" "1"
    check "and says which runs take it (${flag})" "$out" "exported HARNESS_REPO_MAX_MB"
  done
  out="$(cd "$work" && HARNESS_REPO_MAX_MB=100 bash ./install.sh --status 2>&1)" || true
  [[ "$out" != *"goes with a run that starts the stack"* ]] && pass "an exported value does not stop --status" || fail "an exported value does not stop --status"
  check_exact "a refused value changes nothing" "$(saved)" "HARNESS_REPO_MAX_MB=3000 "
  check "the sudo re-exec keeps HARNESS_REPO_MAX_MB" "$(awk '/for _v in PIPESHUB_DEPLOY_TYPE/{g=1} g{print} g&&/; do$/{exit}' "$INNER_INSTALLER")" "HARNESS_REPO_MAX_MB"
)

# A PostgreSQL install gets the metrics exporters with no setting; off is refused unless on/off, saved, and survives --reconfigure.
(
  work="$TMP_ROOT/pg-metrics-default"; mkdir -p "$work/postgres"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/docker-compose.postgres-only.yml" "$COMPOSE_DIR/env.template" "$work/"
  base='IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j,sandbox\nPIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-only.yml\n'
  profiles() { printf ',%s,' "$(grep '^COMPOSE_PROFILES=' "$work/.env" | cut -d= -f2-)"; }
  for mode in "" --reconfigure; do
    printf "$base" >"$work/.env"
    (cd "$work" && bash ./install.sh $mode --yes --print-env-only >/dev/null 2>&1) && pass "a PostgreSQL install exits 0 ${mode:-on reuse}" || fail "a PostgreSQL install exits 0 ${mode:-on reuse}"
    check "a PostgreSQL install turns the exporters on ${mode:-on reuse}" "$(profiles)" ",postgres-metrics,"
    check_exact "a monitoring password goes with them ${mode:-on reuse}" "$(grep -cE '^PG_MONITOR_PASSWORD=.+' "$work/.env")" "1"
    (cd "$work" && PIPESHUB_PG_METRICS=off bash ./install.sh $mode --yes --print-env-only >/dev/null 2>&1)
    [[ "$(profiles)" != *",postgres-metrics,"* ]] && pass "PIPESHUB_PG_METRICS=off turns them off ${mode:-on reuse}" || fail "PIPESHUB_PG_METRICS=off turns them off ${mode:-on reuse}"
    check_exact "off is saved once ${mode:-on reuse}" "$(grep -c '^PIPESHUB_PG_METRICS=off$' "$work/.env")" "1"
    (cd "$work" && bash ./install.sh $mode --yes --print-env-only >/dev/null 2>&1)
    [[ "$(profiles)" != *",postgres-metrics,"* ]] && pass "the next run keeps them off ${mode:-on reuse}" || fail "the next run keeps them off ${mode:-on reuse}"
    (cd "$work" && PIPESHUB_PG_METRICS=on bash ./install.sh $mode --yes --print-env-only >/dev/null 2>&1)
    check "PIPESHUB_PG_METRICS=on turns them back on ${mode:-on reuse}" "$(profiles)" ",postgres-metrics,"
  done
  # What Compose starts from that .env: both exporters, published on this machine only.
  if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
    rendered="$(cd "$work" && docker compose --env-file .env -f docker-compose.yml -f docker-compose.postgres-only.yml config --format json 2>&1)"
    check_exact "the pooler restarts with the server, so it reads a new metrics login" "$(printf '%s' "$rendered" | python3 -c 'import json,sys; print(json.load(sys.stdin)["services"]["pgbouncer"]["depends_on"]["postgres"].get("restart"))' 2>&1)" "True"
    check_exact "Compose starts both exporters, bound to 127.0.0.1" "$(printf '%s' "$rendered" | python3 -c 'import json,sys; s=json.load(sys.stdin)["services"]; print(" ".join(n+"="+p["host_ip"] for n in ("postgres-exporter","pgbouncer-exporter") for p in s[n]["ports"]))' 2>&1)" "postgres-exporter=127.0.0.1 pgbouncer-exporter=127.0.0.1"
  else
    pass "Compose starts both exporters, bound to 127.0.0.1 (skipped: no docker compose here)"
  fi
  # Compose reads a quoted value without its quotes; so does the installer.
  for q in '"' "'"; do
    printf "${base}PIPESHUB_PG_METRICS=${q}off${q}\n" >"$work/.env"
    status=0; (cd "$work" && env -u PIPESHUB_PG_METRICS bash ./install.sh --yes --print-env-only >/dev/null 2>&1) || status=$?
    check_exact "a saved PIPESHUB_PG_METRICS=${q}off${q} is off (exit 0)" "$status" "0"
    [[ "$(profiles)" != *",postgres-metrics,"* ]] && pass "and keeps the exporters off (${q})" || fail "and keeps the exporters off (${q})"
    printf 'IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nAPP_PORT=3000\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=%spostgres,graph-neo4j%s\n' "$q" "$q" >"$work/.env"
    (cd "$work" && bash ./install.sh --reconfigure --yes --print-env-only >/dev/null 2>&1)
    check "a ${q}-quoted COMPOSE_PROFILES keeps postgres across --reconfigure" "$(profiles)" ",postgres,"
    check "and postgres-metrics (${q})" "$(profiles)" ",postgres-metrics,"
  done
  status=0; out="$(cd "$work" && PIPESHUB_PG_METRICS=maybe bash ./install.sh --yes --print-env-only 2>&1)" || status=$?
  [[ $status -ne 0 ]] && pass "a value other than on or off is refused" || fail "a value other than on or off is refused"
  check "the refusal names the variable" "$out" "PIPESHUB_PG_METRICS must be on or off"
)

# The edge collector's switch: the caller's value wins over the saved one, either way, and is saved, so a later run (or the
# --upgrade a --print-env-only run hands over to) without it in the shell keeps the same profile.
(
  # Without --upgrade the installer checks the host first and stops below 4 CPU cores, before .env is written.
  cores="$(grep -c '^processor' /proc/cpuinfo 2>/dev/null || sysctl -n hw.logicalcpu 2>/dev/null || echo 0)"
  if (( cores > 0 && cores < 4 )); then pass "the otel switch cases (skipped: ${cores} CPU cores, the installer needs 4)"; exit 0; fi
  work="$TMP_ROOT/otel-switch"; mkdir -p "$work"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/env.template" "$work/"
  # A stub docker, as in the upgrade cases below: the host's real one (or none) must not decide what the installer does.
  nodocker="$work/nodocker"; mkdir -p "$nodocker"
  printf '#!/bin/sh\n[ "$1" = volume ] && exit 1\nexit 0\n' >"$nodocker/docker"; chmod +x "$nodocker/docker"
  export PIPESHUB_IMAGE_CAPABILITIES="sandbox-broker,secret-key-file,agent-harness"
  base='IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j,sandbox\n'
  profiles() { printf ',%s,' "$(grep '^COMPOSE_PROFILES=' "$work/.env" | cut -d= -f2-)"; }
  run() { (cd "$work" && env -u OTEL_COLLECTOR_ENABLED PATH="$nodocker:$PATH" "$@" bash ./install.sh $mode --yes --print-env-only >/dev/null 2>&1 </dev/null) \
    || fail "the installer exits 0 (${*:-unset} ${mode:-on reuse})"; }
  for mode in "" --reconfigure; do
    printf "${base}OTEL_COLLECTOR_ENABLED=0\n" >"$work/.env"
    run OTEL_COLLECTOR_ENABLED=1
    check "a shell 1 over a saved 0 adds otel ${mode:-on reuse}" "$(profiles)" ",otel,"
    check_exact "and saves 1, once ${mode:-on reuse}" "$(grep -c '^OTEL_COLLECTOR_ENABLED=1$' "$work/.env"):$(grep -c '^OTEL_COLLECTOR_ENABLED=' "$work/.env")" "1:1"
    run
    check "the next run without it keeps otel ${mode:-on reuse}" "$(profiles)" ",otel,"
    run OTEL_COLLECTOR_ENABLED=0
    [[ "$(profiles)" != *",otel,"* ]] && pass "a shell 0 over a saved 1 drops otel ${mode:-on reuse}" || fail "a shell 0 over a saved 1 drops otel ${mode:-on reuse}"
    check_exact "and saves 0 ${mode:-on reuse}" "$(grep '^OTEL_COLLECTOR_ENABLED=' "$work/.env")" "OTEL_COLLECTOR_ENABLED=0"
    run
    [[ "$(profiles)" != *",otel,"* ]] && pass "the next run without it keeps otel off ${mode:-on reuse}" || fail "the next run without it keeps otel off ${mode:-on reuse}"
  done
  printf "$base" >"$work/.env"; mode=""
  run
  [[ "$(profiles)" != *",otel,"* && "$(grep -c '^OTEL_COLLECTOR_ENABLED=' "$work/.env")" == 0 ]] \
    && pass "unset in the shell and .env: no otel, nothing saved" || fail "unset in the shell and .env: no otel, nothing saved"
  # A fresh install whose PIPESHUB_ENV_EXTRA sets the switch: the profile follows it on that same run.
  rm -f "$work/.env"; printf 'OTEL_COLLECTOR_ENABLED=1\n' >"$work/extra.env"
  run PIPESHUB_ENV_EXTRA="$work/extra.env"
  check "OTEL_COLLECTOR_ENABLED=1 from PIPESHUB_ENV_EXTRA adds otel on the first run" "$(profiles)" ",otel,"
  # Exported empty is no choice: a saved 1 survives a --reconfigure.
  printf "${base}OTEL_COLLECTOR_ENABLED=1\n" >"$work/.env"; mode=--reconfigure
  run OTEL_COLLECTOR_ENABLED=
  check "an empty OTEL_COLLECTOR_ENABLED keeps a saved 1 across --reconfigure" "$(profiles)" ",otel,"
  check_exact "and in .env" "$(grep '^OTEL_COLLECTOR_ENABLED=' "$work/.env")" "OTEL_COLLECTOR_ENABLED=1"
  mode=""
  # A saved switch is read as the rest of the installer reads .env: an `export` line, indented, quoted.
  for line in 'export OTEL_COLLECTOR_ENABLED=1' '  OTEL_COLLECTOR_ENABLED="1"' "OTEL_COLLECTOR_ENABLED='1'"; do
    printf "${base}%s\n" "$line" >"$work/.env"
    run
    check "a saved [${line}] adds otel" "$(profiles)" ",otel,"
  done
)

# The exporters' host ports: a port another program holds moves to the next free one (saved); a saved or own port is kept.
port_block="$(awk '/^if \[\[ ",\$\{COMPOSE_PROFILES:-\}," == \*",postgres-metrics,"\* \]\]/{g=1} g{print} g&&/^fi$/{exit}' "$INNER_INSTALLER")"
check "the exporter port check exists" "$port_block" "PG_EXPORTER_PORT:9187 PGBOUNCER_EXPORTER_PORT:9127"
# Every port in the window held by another program: stop, and save none (a saved busy port would fail every later run).
(
  ENV_FILE="$TMP_ROOT/env_ports_full"; printf 'COMPOSE_PROFILES=postgres,postgres-metrics\n' >"$ENV_FILE"
  eval "$(extract_fn env_assignments "$INNER_INSTALLER")"; eval "$(extract_fn get_existing_val "$INNER_INSTALLER")"
  warn() { :; }; FLAG_PRINT_ENV_ONLY=false; COMPOSE_PROFILES=postgres,postgres-metrics; unset PG_EXPORTER_PORT PGBOUNCER_EXPORTER_PORT
  persist_env_var() { printf '%s=%s\n' "$1" "$2" >>"$ENV_FILE"; }
  port_in_use() { true; }; port_owned_by_project() { false; }
  out="$( (die() { printf 'DIE %s' "$*"; exit 3; }; eval "$port_block") 2>&1)"; status=$?
  check_exact "a full exporter port window stops the install" "$status" "3"
  check "the stop names the range and the opt-out" "$out" "9187–9207"
  check_exact "a full exporter port window saves no port" "$(grep -c '^PG_EXPORTER_PORT=' "$ENV_FILE")" "0"
)
(
  ENV_FILE="$TMP_ROOT/env_ports"; printf 'COMPOSE_PROFILES=postgres,postgres-metrics\n' >"$ENV_FILE"
  eval "$(extract_fn env_assignments "$INNER_INSTALLER")"; eval "$(extract_fn get_existing_val "$INNER_INSTALLER")"; eval "$(extract_fn _unquote "$INNER_INSTALLER")"; eval "$(extract_fn env_unquoted "$INNER_INSTALLER")"
  warn() { :; }; FLAG_PRINT_ENV_ONLY=false; COMPOSE_PROFILES=postgres,postgres-metrics; unset PG_EXPORTER_PORT PGBOUNCER_EXPORTER_PORT PG_BACKUP_EXPORTER_PORT
  port_in_use() { [[ "$1" == 9187 || "$1" == 9189 ]]; }; port_owned_by_project() { [[ "$1" == 9189 ]]; }
  eval "$port_block"
  check_exact "a taken exporter port moves to the next one free or ours, past pg-backup's 9188" "$(grep '^PG_EXPORTER_PORT=' "$ENV_FILE")" "PG_EXPORTER_PORT=9189"
  check_exact "a free exporter port writes nothing" "$(grep -c '^PGBOUNCER_EXPORTER_PORT=' "$ENV_FILE")" "0"
  port_in_use() { [[ "$1" == 9187 || "$1" == 9188 ]]; }; port_owned_by_project() { false; }
  # The block runs once per install; it exports the port it saves, so each run here starts without one.
  unset PG_EXPORTER_PORT; printf 'PG_BACKUP_EXPORTER_PORT="9189"\n' >"$ENV_FILE"; eval "$port_block"
  check_exact "the search skips the pg-backup port saved in .env" "$(grep '^PG_EXPORTER_PORT=' "$ENV_FILE")" "PG_EXPORTER_PORT=9190"
  port_in_use() { [[ "$1" == 9187 ]]; }
  unset PG_EXPORTER_PORT; printf 'PG_BACKUP_EXPORTER_PORT=9189\n' >"$ENV_FILE"; PG_BACKUP_EXPORTER_PORT=9188; eval "$port_block"; unset PG_BACKUP_EXPORTER_PORT
  check_exact "the pg-backup port set in the environment wins over .env" "$(grep '^PG_EXPORTER_PORT=' "$ENV_FILE")" "PG_EXPORTER_PORT=9189"
  port_in_use() { true; }; port_owned_by_project() { false; }
  unset PG_EXPORTER_PORT; printf 'PG_EXPORTER_PORT=9300\n' >"$ENV_FILE"; eval "$port_block"
  check_exact "a saved exporter port is kept" "$(grep '^PG_EXPORTER_PORT=' "$ENV_FILE")" "PG_EXPORTER_PORT=9300"
  # A saved "" is no port. The sourced .env exported it empty, so the port chosen must reach this run's Compose too.
  port_in_use() { [[ "$1" == 9187 ]]; }; port_owned_by_project() { false; }
  printf 'PG_EXPORTER_PORT=""\n' >"$ENV_FILE"; export PG_EXPORTER_PORT=""; eval "$port_block"
  check_exact "a saved \"\" exporter port gets a free one" "$(grep '^PG_EXPORTER_PORT=' "$ENV_FILE")" "PG_EXPORTER_PORT=9189"
  check_exact "and Compose, started by this run, reads it" "$(bash -c 'printf %s "$PG_EXPORTER_PORT"')" "9189"
  unset PG_EXPORTER_PORT
  : >"$ENV_FILE"; COMPOSE_PROFILES=postgres; eval "$port_block"
  check_exact "no exporter ports without the metrics profile" "$(cat "$ENV_FILE")" ""
)
# The rseq repair reaches the retry in this run, not only .env: a sourced MONGO_GLIBC_TUNABLES="" was exported empty.
(
  for fn in env_assignments get_existing_val _unquote env_unquoted apply_mongo_rseq_tunable; do eval "$(extract_fn "$fn" "$INNER_INSTALLER")"; done
  ENV_FILE="$TMP_ROOT/env_rseq"; printf 'MONGO_GLIBC_TUNABLES=""\n' >"$ENV_FILE"; export MONGO_GLIBC_TUNABLES=""
  MONGO_RSEQ_HEAL_TRIED=false; mongo_rseq_crashed() { true; }; warn() { :; }; info() { :; }
  apply_mongo_rseq_tunable && pass "a crash loop with MONGO_GLIBC_TUNABLES=\"\" applies the rseq tunable" \
    || fail "a crash loop with MONGO_GLIBC_TUNABLES=\"\" applies the rseq tunable"
  check_exact "it is written to .env" "$(grep '^MONGO_GLIBC_TUNABLES=' "$ENV_FILE")" "MONGO_GLIBC_TUNABLES=glibc.pthread.rseq=1"
  check_exact "and the retry's Compose reads it" "$(bash -c 'printf %s "$MONGO_GLIBC_TUNABLES"')" "glibc.pthread.rseq=1"
)

# docker-compose.postgres-only.yml as the override: the installer writes every PostgreSQL password, the project renders with no other
# store, and the summary names PostgreSQL rather than the graph, KV and broker selections the override replaces.
(
  work="$TMP_ROOT/pg-only"; mkdir -p "$work"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/docker-compose.postgres-only.yml" "$COMPOSE_DIR/env.template" "$work/"
  mkdir -p "$work/postgres"
  printf 'IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j,sandbox\nPIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-only.yml\n' >"$work/.env"
  out="$(cd "$work" && bash ./install.sh --reconfigure --yes --print-env-only 2>&1)" && pass "--reconfigure with the PostgreSQL-only override exits 0" || fail "--reconfigure with the PostgreSQL-only override exits 0"
  summary="$(printf '%s\n' "$out" | grep -E '^  (Graph DB|KV store|Broker):' | tr -s ' ')"
  check_exact "the summary names PostgreSQL for every store" "$summary" "$(printf ' Graph DB: postgres (docker-compose.postgres-only.yml)\n KV store: postgres (docker-compose.postgres-only.yml)\n Broker: postgres (docker-compose.postgres-only.yml)')"
  check "the printed command lists the PostgreSQL-only override" "$out" "docker-compose.postgres-only.yml"
  check_exact "code runs use the Docker API proxy: the override removes the sandbox broker" "$(grep '^SANDBOX_MODE=' "$work/.env")" "SANDBOX_MODE=docker"
  sed -i.bak 's/^SANDBOX_MODE=.*/SANDBOX_MODE=broker/' "$work/.env"
  (cd "$work" && PIPESHUB_HARDENED=true bash ./install.sh --reconfigure --yes --print-env-only >/dev/null 2>&1) || true
  check_exact "a hardened reconfigure of one that named the broker too" "$(grep '^SANDBOX_MODE=' "$work/.env")" "SANDBOX_MODE=docker"
  check_exact "and no broker profile" "$(grep '^COMPOSE_PROFILES=' "$work/.env" | grep -c sandbox-broker)" "0"
  check ".env has all ten PG passwords" "$(grep -cE '^PG_(ADMIN|NODE|CONNECTORS|INDEXING|QUERY|JOBS|MIGRATE|BACKUP|KV|MONITOR)_PASSWORD=.+' "$work/.env")" "10"
  if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
    services="$(cd "$work" && docker compose --env-file .env -f docker-compose.yml -f docker-compose.postgres-only.yml config --services 2>&1)" || fail "the project does not render: ${services:0:200}"
    check_exact "the project renders with no other store" "$(printf '%s\n' "$services" | grep -cE '^(mongodb|qdrant|redis|neo4j|arango|etcd|zookeeper|kafka-1)$')" "0"
    check "the project renders the PostgreSQL stack" "$services" "pipeshub-placement"
    # An override after it that puts two of them back on Redis is what the app gets, so it is what the summary says.
    printf 'services:\n  pipeshub-ai:\n    environment:\n      - KV_STORE_TYPE=redis\n      - MESSAGE_BROKER=redis\n' >"$work/redis.yml"
    sed -i.bak 's/^PIPESHUB_COMPOSE_OVERRIDES=.*/&:redis.yml/' "$work/.env"
    out="$(cd "$work" && bash ./install.sh --yes --print-env-only 2>&1)"
    check_exact "a later override's KV store and broker are named" "$(printf '%s\n' "$out" | grep -E '^  (Graph DB|KV store|Broker):' | tr -s ' ')" \
      "$(printf ' Graph DB: postgres (docker-compose.postgres-only.yml)\n KV store: redis\n Broker: redis')"
  else
    pass "the project renders with no other store (skipped: no docker compose here)"
    pass "a later override's KV store and broker are named (skipped: no docker compose here)"
  fi
  # The variable given to a run that reuses a .env without it is saved: the next run without it plans the same stores.
  for mode in "" --upgrade; do
    printf 'IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j,sandbox\n' >"$work/.env"
    (cd "$work" && PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-only.yml bash ./install.sh $mode --yes --print-env-only >/dev/null 2>&1)
    check_exact "an override given to a reused .env is saved ${mode:-on reuse}" "$(grep '^PIPESHUB_COMPOSE_OVERRIDES=' "$work/.env")" "PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-only.yml"
    out="$(cd "$work" && env -u PIPESHUB_COMPOSE_OVERRIDES bash ./install.sh --yes --print-env-only 2>&1)"
    check "the next run without the variable keeps the stores ${mode:-on reuse}" "$(printf '%s\n' "$out" | tr -s ' ')" " Graph DB: postgres (docker-compose.postgres-only.yml)"
    (cd "$work" && PIPESHUB_COMPOSE_OVERRIDES=docker-compose.yml bash ./install.sh $mode --yes --print-env-only >/dev/null 2>&1)
    check_exact "one already saved is left as it is ${mode:-on reuse}" "$(grep '^PIPESHUB_COMPOSE_OVERRIDES=' "$work/.env")" "PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-only.yml"
  done
)

# A new install puts documents and graph on PostgreSQL (the docstore and graph overrides), with Qdrant and Redis kept, built from a
# checkout or from a release's images; a release with no migration image, eval, PIPESHUB_STORES=classic and an existing .env keep
# MongoDB and Neo4j.
(
  cores="$(grep -c '^processor' /proc/cpuinfo 2>/dev/null || sysctl -n hw.logicalcpu 2>/dev/null || echo 0)"
  if (( cores > 0 && cores < 4 )); then pass "the store default cases (skipped: ${cores} CPU cores, the installer needs 4)"; exit 0; fi
  root="$TMP_ROOT/pg-default"; work="$root/deployment/docker-compose"; mkdir -p "$work" "$root/backend/db"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR"/docker-compose.yml "$COMPOSE_DIR"/docker-compose.postgres-*.yml "$COMPOSE_DIR/docker-compose.https.yml" "$COMPOSE_DIR/env.template" "$work/"
  # A checkout as a local build reads it: the app's and the migration job's Dockerfiles.
  mkdir -p "$work/postgres"; : >"$root/Dockerfile"; : >"$root/backend/db/Dockerfile"
  pg_files="docker-compose.postgres-docstore.yml:docker-compose.postgres-graph.yml"
  # This host's daemon and volumes play no part: VOLUMES names the volumes there are. Only what Compose makes of the files is
  # asked of the real one, where there is one.
  mkdir -p "$root/bin"
  cat >"$root/bin/docker" <<STUB
#!/usr/bin/env bash
case "\$1 \$2" in
  "--version "*) echo "Docker version 27.0.0" ;;
  "volume inspect") [[ " \${VOLUMES:-} " == *" \$3 "* ]]; exit ;;
  "image inspect") exit 1 ;;
  "compose version") echo "2.29.1" ;;
  "compose "*)
    [[ " \$* " == *" config "* ]] || exit 0
    printf '%s\n' "\$*" >>"$root/config.log"
    $(docker compose version >/dev/null 2>&1 && printf 'exec %q "$@"' "$(command -v docker)" || echo 'exit 1') ;;
esac
exit 0
STUB
  chmod +x "$root/bin/docker"
  bare_path="$PATH"
  fresh() { rm -f "$work/.env"; (cd "$work" && env -u PIPESHUB_COMPOSE_OVERRIDES -u PIPESHUB_STORES -u PIPESHUB_DEPLOY_TYPE PATH="$root/bin:$bare_path" \
    PIPESHUB_IMAGE_SOURCE=local "$@" bash ./install.sh --yes --print-env-only 2>&1); }
  saved() { grep "^$1=" "$work/.env" 2>/dev/null || true; }

  out="$(fresh)"
  check_exact "a checkout's new install saves the PostgreSQL store overrides" "$(saved PIPESHUB_COMPOSE_OVERRIDES)" "PIPESHUB_COMPOSE_OVERRIDES=${pg_files}"
  check "and starts PostgreSQL and its migration job" "$(saved COMPOSE_PROFILES)" "postgres,postgres-migrate"
  check_exact "and no graph server profile" "$(saved COMPOSE_PROFILES | grep -cE 'graph-(neo4j|arango)')" "0"
  check "the summary names PostgreSQL for documents" "$(printf '%s\n' "$out" | tr -s ' ')" " Documents: postgres (docker-compose.postgres-docstore.yml)"
  check "and for the graph" "$(printf '%s\n' "$out" | tr -s ' ')" " Graph DB: postgres (docker-compose.postgres-graph.yml)"
  check "the deployment menu names the PostgreSQL graph" "$out" "Graph: PostgreSQL"
  check_exact "Redis stays the KV store" "$(saved KV_STORE_TYPE)" "KV_STORE_TYPE=redis"
  check_exact "and the broker" "$(saved MESSAGE_BROKER)" "MESSAGE_BROKER=redis"

  out="$(fresh PIPESHUB_COMPOSE_OVERRIDES=docker-compose.https.yml)"
  check_exact "a given override is layered after the store overrides" "$(saved PIPESHUB_COMPOSE_OVERRIDES)" "PIPESHUB_COMPOSE_OVERRIDES=${pg_files}:docker-compose.https.yml"

  # A file of the operator's with a name like the shipped ones' is still the operator's.
  printf 'services:\n  pipeshub-ai:\n    environment:\n      - DATA_STORE=neo4j\n' >"$work/docker-compose.postgres-mine.yml"
  fresh PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-mine.yml >/dev/null
  check_exact "docker-compose.postgres-mine.yml that sets DATA_STORE gets no store override under it" "$(saved PIPESHUB_COMPOSE_OVERRIDES)" "PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-mine.yml"
  check "and its graph server runs (postgres-mine)" "$(saved COMPOSE_PROFILES)" "graph-neo4j"
  rm "$work/docker-compose.postgres-mine.yml"

  # A file of the operator's that sets the graph itself keeps that layout: no store override of the installer's goes under it.
  printf 'services:\n  pipeshub-ai:\n    environment:\n      - DATA_STORE=neo4j\n' >"$work/custom-stores.yml"
  out="$(fresh PIPESHUB_COMPOSE_OVERRIDES=custom-stores.yml)"
  check_exact "an override that sets DATA_STORE gets no store override under it" "$(saved PIPESHUB_COMPOSE_OVERRIDES)" "PIPESHUB_COMPOSE_OVERRIDES=custom-stores.yml"
  check "and its graph server runs" "$(saved COMPOSE_PROFILES)" "graph-neo4j"
  printf 'services:\n  pipeshub-ai:\n    environment:\n      DOC_STORE: "mongo"\n' >"$work/custom-docs.yml"
  fresh PIPESHUB_COMPOSE_OVERRIDES=custom-docs.yml >/dev/null
  check_exact "one that sets DOC_STORE as a map entry too" "$(saved PIPESHUB_COMPOSE_OVERRIDES)" "PIPESHUB_COMPOSE_OVERRIDES=custom-docs.yml"
  fresh PIPESHUB_COMPOSE_OVERRIDES=custom-docs.yml PIPESHUB_GRAPH_DB=arango >/dev/null
  check "and leaves the graph to PIPESHUB_GRAPH_DB" "$(saved COMPOSE_PROFILES)" "graph-arango"
  if docker compose version >/dev/null 2>&1; then
    printf 'services:\n  pipeshub-ai:\n    environment:\n      DOC_STORE: mongo\n      DATA_STORE: ${GRAPH_CHOICE:?choose graph}\n' >"$work/custom-choice.yml"
    fresh PIPESHUB_COMPOSE_OVERRIDES=custom-choice.yml GRAPH_CHOICE=arangodb PIPESHUB_STORES=classic >/dev/null \
      && pass "a required variable the caller set is read with its value" || fail "a required variable the caller set is read with its value"
    rm "$work/custom-choice.yml"
  else
    pass "a required variable the caller set is read with its value (skipped: no docker compose here)"
  fi
  out="$(fresh PIPESHUB_COMPOSE_OVERRIDES=custom-stores.yml PIPESHUB_STORES=postgres)" \
    && fail "PIPESHUB_STORES=postgres with an override that sets the stores stops the run" \
    || check "PIPESHUB_STORES=postgres with an override that sets the stores stops the run" "$out" "PIPESHUB_STORES=postgres cannot be applied: PIPESHUB_COMPOSE_OVERRIDES already says where the stores are"
  check_exact "and writes no .env" "$(ls "$work/.env" 2>/dev/null)" ""
  out="$(fresh PIPESHUB_COMPOSE_OVERRIDES="$pg_files" PIPESHUB_STORES=classic)" \
    && fail "PIPESHUB_STORES=classic with the PostgreSQL store overrides stops the run" \
    || check "PIPESHUB_STORES=classic with the PostgreSQL store overrides stops the run" "$out" "and they are postgres"
  fresh PIPESHUB_COMPOSE_OVERRIDES="$pg_files" PIPESHUB_STORES=postgres >/dev/null \
    && pass "PIPESHUB_STORES=postgres with the PostgreSQL store overrides goes on" \
    || fail "PIPESHUB_STORES=postgres with the PostgreSQL store overrides goes on"

  # An existing install asked for other stores stops whether or not the run reuses .env, and leaves .env as it was.
  reuse() { (cd "$work" && env -u PIPESHUB_COMPOSE_OVERRIDES -u PIPESHUB_STORES PATH="$root/bin:$bare_path" PIPESHUB_IMAGE_SOURCE=local "$@" --yes --print-env-only 2>&1); }
  fresh PIPESHUB_STORES=classic >/dev/null
  before="$(cat "$work/.env")"
  for mode in "" --reconfigure --upgrade; do
    out="$(reuse PIPESHUB_STORES=postgres bash ./install.sh $mode)" \
      && fail "PIPESHUB_STORES=postgres on an install with MongoDB and Neo4j stops the run ${mode:-on reuse}" \
      || check "PIPESHUB_STORES=postgres on an install with MongoDB and Neo4j stops the run ${mode:-on reuse}" "$out" "this install keeps the stores its data is in"
    check_exact "and leaves .env as it was ${mode:-on reuse}" "$(cat "$work/.env")" "$before"
  done
  reuse PIPESHUB_STORES=classic bash ./install.sh >/dev/null && pass "PIPESHUB_STORES=classic on that install goes on" \
    || fail "PIPESHUB_STORES=classic on that install goes on"
  fresh >/dev/null
  reuse PIPESHUB_STORES=postgres bash ./install.sh >/dev/null && pass "PIPESHUB_STORES=postgres on an install on PostgreSQL goes on" \
    || fail "PIPESHUB_STORES=postgres on an install on PostgreSQL goes on"
  out="$(reuse PIPESHUB_STORES=classic bash ./install.sh)" && fail "PIPESHUB_STORES=classic on it stops the run" \
    || check "PIPESHUB_STORES=classic on it stops the run" "$out" "and they are postgres"

  # The summary names the stores the app gets: a later override that puts documents back on MongoDB wins.
  if docker compose version >/dev/null 2>&1; then
    fresh >/dev/null
    printf 'services:\n  pipeshub-ai:\n    environment:\n      - DOC_STORE=mongo\n' >"$work/mongo.yml"
    out="$(reuse PIPESHUB_COMPOSE_OVERRIDES=mongo.yml bash ./install.sh)"
    check "a later override's document store is named" "$(printf '%s\n' "$out" | tr -s ' ')" " Documents: mongodb"
    check "with the graph still on PostgreSQL" "$(printf '%s\n' "$out" | tr -s ' ')" " Graph DB: postgres (docker-compose.postgres-graph.yml)"
    rm "$work/.env"
    out="$(cd "$work" && yes '' 2>/dev/null | env -u PIPESHUB_STORES PATH="$root/bin:$bare_path" PIPESHUB_IMAGE_SOURCE=local \
      PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-docstore.yml:mongo.yml bash ./install.sh --print-env-only 2>&1)" || true
    check_exact "the component menu names it too" "$(printf '%s\n' "$out" | tr -s ' ' | grep '^ Documents' | tr -d ' ' | tr '\n' ' ')" "Documents:mongodb Documents:mongodb "
    # The same for the graph: a later file's DATA_STORE wins over the PostgreSQL graph file's name.
    printf 'services:\n  pipeshub-ai:\n    environment:\n      - DATA_STORE=neo4j\n' >"$work/neo4j.yml"
    out="$(cd "$work" && rm -f .env && yes '' 2>/dev/null | env -u PIPESHUB_STORES PATH="$root/bin:$bare_path" PIPESHUB_IMAGE_SOURCE=local \
      PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-graph.yml:neo4j.yml bash ./install.sh --print-env-only 2>&1)" || true
    check "the component menu names a later file's graph" "$(printf '%s\n' "$out" | tr -s ' ')" " Graph DB : neo4j (PIPESHUB_COMPOSE_OVERRIDES)"
    rm -f "$work/neo4j.yml"
  else
    pass "the component menu names it too (skipped: no docker compose here)"
    pass "the component menu names a later file's graph (skipped: no docker compose here)"
    pass "a later override's document store is named (skipped: no docker compose here)"
    pass "with the graph still on PostgreSQL (skipped: no docker compose here)"
  fi

  # Another run that saved its list after this one read .env, and before this one took the lock: this one stops rather than
  # save its own list over it. The stub lock helper stands in for the other run, which finished while this one waited.
  fresh PIPESHUB_STORES=classic >/dev/null
  mkdir -p "$work/scripts"
  printf '#!/usr/bin/env bash\n[[ "$1" != --hold ]] || printf "PIPESHUB_COMPOSE_OVERRIDES=docker-compose.https.yml\\n" >>"%s"\nexit 0\n' "$work/.env" >"$work/scripts/pipeshub-updater.sh"
  out="$(reuse bash ./install.sh)" && fail "a list saved by another run before the lock stops this one" \
    || check "a list saved by another run before the lock stops this one" "$out" "Another run of the installer changed PIPESHUB_COMPOSE_OVERRIDES"
  check_exact "and its list is kept" "$(saved PIPESHUB_COMPOSE_OVERRIDES)" "PIPESHUB_COMPOSE_OVERRIDES=docker-compose.https.yml"

  rm -rf "$work/scripts" "$work/custom-stores.yml" "$work/custom-docs.yml" "$work/mongo.yml"

  # A flow-style map sets the stores as much as a block entry does.
  printf 'services:\n  pipeshub-ai:\n    environment: {DATA_STORE: neo4j}\n' >"$work/custom-flow.yml"
  fresh PIPESHUB_COMPOSE_OVERRIDES=custom-flow.yml >/dev/null
  check_exact "an override that sets DATA_STORE in a flow map gets no store override under it" "$(saved PIPESHUB_COMPOSE_OVERRIDES)" "PIPESHUB_COMPOSE_OVERRIDES=custom-flow.yml"
  check "and its graph server runs (flow map)" "$(saved COMPOSE_PROFILES)" "graph-neo4j"

  # An override that sets the stores is judged by what the app gets: the stores asked for go on, others stop the run.
  if docker compose version >/dev/null 2>&1; then
    printf 'services:\n  pipeshub-ai:\n    environment:\n      - DOC_STORE=mongo\n      - DATA_STORE=neo4j\n' >"$work/custom-classic.yml"
    fresh PIPESHUB_COMPOSE_OVERRIDES=custom-classic.yml PIPESHUB_STORES=classic >/dev/null \
      && pass "PIPESHUB_STORES=classic with an override that sets MongoDB and Neo4j goes on" \
      || fail "PIPESHUB_STORES=classic with an override that sets MongoDB and Neo4j goes on"
    out="$(fresh PIPESHUB_COMPOSE_OVERRIDES=custom-classic.yml PIPESHUB_STORES=postgres)" \
      && fail "PIPESHUB_STORES=postgres with it stops the run" \
      || check "PIPESHUB_STORES=postgres with it stops the run" "$out" "and they are classic"
  else
    pass "PIPESHUB_STORES=classic with an override that sets MongoDB and Neo4j goes on (skipped: no docker compose here)"
    pass "PIPESHUB_STORES=postgres with it stops the run (skipped: no docker compose here)"
  fi

  # The caller's request counts, not a PIPESHUB_STORES line in .env, which sourcing it would put over the request.
  fresh PIPESHUB_STORES=classic >/dev/null
  printf 'PIPESHUB_STORES=classic\nSTORES_ASKED=classic\n_STORES_ASKED=classic\n' >>"$work/.env"
  before="$(cat "$work/.env")"
  for mode in "" --upgrade; do
    out="$(reuse PIPESHUB_STORES=postgres bash ./install.sh $mode)" \
      && fail "a PIPESHUB_STORES line in .env does not hide the request ${mode:-on reuse}" \
      || check "a PIPESHUB_STORES line in .env does not hide the request ${mode:-on reuse}" "$out" "PIPESHUB_STORES=postgres cannot be applied"
  done
  check_exact "and .env is left as it was" "$(cat "$work/.env")" "$before"
  fresh PIPESHUB_STORES=classic >/dev/null
  printf 'STORES_ASKED=postgres\n_STORES_ASKED=postgres\n' >>"$work/.env"
  reuse bash ./install.sh >/dev/null && pass "and none is read from .env when nothing was asked" || fail "and none is read from .env when nothing was asked"

  # A refused run leaves the CA settings as they were: --ca-cert writes nothing, --remove-ca-certs removes nothing.
  printf 'services: {}\n' >"$work/docker-compose.ca.yml"
  out="$(reuse PIPESHUB_STORES=postgres bash ./install.sh --ca-cert "$work/no-such-ca.pem")" \
    && fail "a refused run with --ca-cert stops" || check "a refused run with --ca-cert stops" "$out" "cannot be applied"
  check_exact "and leaves docker-compose.ca.yml as it was" "$(cat "$work/docker-compose.ca.yml")" "services: {}"
  check_exact "and writes no custom-ca.pem" "$(find "$work" -name custom-ca.pem | wc -l | tr -d ' ')" "0"
  reuse PIPESHUB_STORES=postgres bash ./install.sh --remove-ca-certs >/dev/null || true
  check_exact "a refused run with --remove-ca-certs keeps docker-compose.ca.yml" "$(cat "$work/docker-compose.ca.yml" 2>/dev/null)" "services: {}"
  # A refused run rewrites no CA override either, even one this run would rewrite.
  out="$(reuse PIPESHUB_STORES=postgres bash ./install.sh)" || true
  check_exact "a refused run without CA flags leaves docker-compose.ca.yml as it was" "$(cat "$work/docker-compose.ca.yml")" "services: {}"
  # So does a new install refused because PostgreSQL cannot start here.
  rm "$work/.env"
  out="$(reuse PIPESHUB_STORES=postgres VOLUMES=pipeshub-ai_mongodb_data bash ./install.sh --remove-ca-certs)" \
    && fail "PIPESHUB_STORES=postgres beside a MongoDB volume stops the run" \
    || check "PIPESHUB_STORES=postgres beside a MongoDB volume stops the run" "$out" "would start on an empty PostgreSQL"
  check_exact "and removes no CA override" "$(cat "$work/docker-compose.ca.yml" 2>/dev/null)" "services: {}"
  mv "$work/docker-compose.postgres-graph.yml" "$root/graph.away"
  out="$(reuse PIPESHUB_STORES=postgres bash ./install.sh --remove-ca-certs)" \
    && fail "nor without the store overrides" || check "nor without the store overrides" "$out" "beside install.sh"
  check_exact "and removes no CA override then either" "$(cat "$work/docker-compose.ca.yml" 2>/dev/null)" "services: {}"
  mv "$root/graph.away" "$work/docker-compose.postgres-graph.yml"
  fresh VOLUMES=pipeshub-ai_mongodb_data >/dev/null && pass "with nothing asked, a MongoDB volume keeps the classic stores" \
    || check "with nothing asked, a MongoDB volume keeps the classic stores" "$(fresh VOLUMES=pipeshub-ai_mongodb_data)" "password"
  check_exact "and saves no store override" "$(saved PIPESHUB_COMPOSE_OVERRIDES)" ""
  fresh PIPESHUB_STORES=classic >/dev/null
  rm -f "$work/docker-compose.ca.yml"

  # The CA override covers the services of the files the run uses, read without the override itself: dropping the parsing
  # file and asking for the CAs again leaves no parsing entry behind, which Compose could not start.
  if command -v openssl >/dev/null 2>&1 && openssl req -x509 -newkey rsa:2048 -nodes -subj /CN=test-ca -days 1 \
      -keyout "$work/ca.key" -out "$work/ca.pem" >/dev/null 2>&1; then
    printf 'services:\n  parsing:\n    image: example/parsing:1\n' >"$work/parsing.yml"
    reuse PIPESHUB_COMPOSE_OVERRIDES=parsing.yml bash ./install.sh --ca-cert "$work/ca.pem" >/dev/null
    check "the CA override covers the parsing service while its file is used" "$(cat "$work/docker-compose.ca.yml")" $'\n  parsing:'
    reuse PIPESHUB_STORES=postgres PIPESHUB_COMPOSE_OVERRIDES= bash ./install.sh --replace-overrides >/dev/null || true
    check "a refused run keeps it as it was" "$(cat "$work/docker-compose.ca.yml")" $'\n  parsing:'
    reuse PIPESHUB_COMPOSE_OVERRIDES= bash ./install.sh --replace-overrides --ca-cert "$work/ca.pem" >/dev/null
    check_exact "without the parsing file, --ca-cert leaves no parsing entry" "$(grep -c '^  parsing:' "$work/docker-compose.ca.yml")" "0"
    printf 'services:\n  parsing:\n    image: x\n' >"$work/docker-compose.ca.yml"
    reuse bash ./install.sh >/dev/null
    check_exact "nor does the next run's rewrite" "$(grep -c '^  parsing:' "$work/docker-compose.ca.yml")" "0"
    rm -rf "$work/docker-compose.ca.yml" "$work/certs" "$work/ca.pem" "$work/ca.key" "$work/parsing.yml"
  else
    for name in "the CA override covers the parsing service while its file is used" "a refused run keeps it as it was" \
        "without the parsing file, --ca-cert leaves no parsing entry" "nor does the next run's rewrite"; do
      pass "$name (skipped: no openssl here)"
    done
  fi

  # A file of the operator's that puts the graph on ArangoDB: the menu says so, and ArangoDB is the graph server that starts.
  if docker compose version >/dev/null 2>&1; then
    printf 'services:\n  pipeshub-ai:\n    environment:\n      - DATA_STORE=arangodb\n' >"$work/custom-arango.yml"
    out="$(fresh PIPESHUB_COMPOSE_OVERRIDES=custom-arango.yml)"
    check "an override's ArangoDB graph is named in the menu" "$out" "Graph: ArangoDB"
    check "and its graph server starts" "$(saved COMPOSE_PROFILES)" "graph-arango"
    check_exact "and no Neo4j" "$(saved COMPOSE_PROFILES | grep -c graph-neo4j)" "0"
    check_exact "and .env names it" "$(saved DATA_STORE)" "DATA_STORE=arangodb"
    rm -f "$work/custom-arango.yml"
  else
    for name in "an override's ArangoDB graph is named in the menu" "and its graph server starts" "and no Neo4j" "and .env names it"; do
      pass "$name (skipped: no docker compose here)"
    done
  fi
  rm -f "$work/docker-compose.ca.yml" "$work/custom-flow.yml" "$work/custom-classic.yml"

  fresh PIPESHUB_STORES=classic >/dev/null
  check_exact "PIPESHUB_STORES=classic saves no store override" "$(saved PIPESHUB_COMPOSE_OVERRIDES)" ""
  check "and keeps Neo4j" "$(saved COMPOSE_PROFILES)" "graph-neo4j"

  # A release's images: PostgreSQL when the release has a migration image. The registry and the images on this host are stood in
  # for (REGISTRY: what it says of the migration image; LOCAL_MIGRATE: it is here); everything else reaches the real docker.
  mkdir -p "$work/bin"; real_docker="$(command -v docker || true)"
  cat >"$work/bin/docker" <<STUB
#!/usr/bin/env bash
case "\$*" in
  *"image inspect "*pipeshub-migrate*) [[ -n "\${LOCAL_MIGRATE:-}" ]]; exit ;;
  "manifest inspect "*) echo "\$*" >>"$work/registry.log"
    case "\${REGISTRY:-has}" in
      has) echo '{}'; exit 0 ;;
      no-tag) echo "no such manifest: docker.io/pipeshubai/pipeshub-migrate:1.3.0" >&2; exit 1 ;;
      no-repo) printf 'errors:\ndenied: requested access to the resource is denied\nunauthorized: authentication required\n' >&2; exit 1 ;;
      silent) echo 'failed to configure transport: error pinging v2 registry: dial tcp: i/o timeout' >&2; exit 1 ;;
    esac ;;
esac
exec "$root/bin/docker" "\$@"
STUB
  chmod +x "$work/bin/docker"
  release() { : >"$work/registry.log"; fresh PATH="$work/bin:$PATH" PIPESHUB_IMAGE_SOURCE=prebuilt "$@"; }
  out="$(release PIPESHUB_VERSION=2.0.0-slim)"
  check_exact "a release's images: PostgreSQL too" "$(saved PIPESHUB_COMPOSE_OVERRIDES)" "PIPESHUB_COMPOSE_OVERRIDES=${pg_files}"
  check_exact "after a look for the migration image of the same tag" "$(cat "$work/registry.log")" "manifest inspect pipeshubai/pipeshub-migrate:2.0.0-slim"
  check "and starts PostgreSQL and its migration job" "$(saved COMPOSE_PROFILES)" "postgres,postgres-migrate"
  for answer in no-tag no-repo; do
    out="$(release REGISTRY=$answer PIPESHUB_VERSION=1.3.0)"
    check_exact "a release with no migration image ($answer) keeps MongoDB and Neo4j" \
      "$(saved PIPESHUB_COMPOSE_OVERRIDES)$(saved COMPOSE_PROFILES | grep -o graph-neo4j)" "graph-neo4j"
    check "and the run says why" "$out" "No PostgreSQL migration image goes with pipeshubai/pipeshub-ai:1.3.0"
    out="$(release REGISTRY=$answer PIPESHUB_VERSION=1.3.0 PIPESHUB_STORES=postgres)" && fail "PIPESHUB_STORES=postgres on it stops the run ($answer)" \
      || check "PIPESHUB_STORES=postgres on it stops the run ($answer)" "$out" "none was found"
    [[ ! -f "$work/.env" ]] && pass "with nothing written" || fail "with nothing written"
  done
  # Which stores the data goes to is settled for good here, so a registry that does not answer does not settle it: the pull will say.
  release REGISTRY=silent >/dev/null
  check_exact "a registry that does not answer is no answer: still PostgreSQL" "$(saved PIPESHUB_COMPOSE_OVERRIDES)" "PIPESHUB_COMPOSE_OVERRIDES=${pg_files}"
  release PIPESHUB_NO_PULL=1 >/dev/null
  check_exact "a run that pulls nothing, with no migration image here, keeps MongoDB and Neo4j" "$(saved PIPESHUB_COMPOSE_OVERRIDES)" ""
  check_exact "and asks no registry" "$(cat "$work/registry.log")" ""
  release PIPESHUB_NO_PULL=1 LOCAL_MIGRATE=1 >/dev/null
  check_exact "with the image here it takes PostgreSQL" "$(saved PIPESHUB_COMPOSE_OVERRIDES)" "PIPESHUB_COMPOSE_OVERRIDES=${pg_files}"
  release PIPESHUB_IMAGE=registry.internal/app >/dev/null
  check_exact "another repository's app does not get PipesHub's migration image" "$(saved PIPESHUB_COMPOSE_OVERRIDES)$(cat "$work/registry.log")" ""
  release PIPESHUB_IMAGE=registry.internal/app PIPESHUB_MIGRATE_IMAGE=registry.internal/migrate >/dev/null
  check_exact "one named with PIPESHUB_MIGRATE_IMAGE is taken" "$(saved PIPESHUB_COMPOSE_OVERRIDES)" "PIPESHUB_COMPOSE_OVERRIDES=${pg_files}"
  check_exact "and saved" "$(saved PIPESHUB_MIGRATE_IMAGE)" "PIPESHUB_MIGRATE_IMAGE=registry.internal/migrate"
  release PIPESHUB_STORES=classic >/dev/null
  check_exact "PIPESHUB_STORES=classic keeps MongoDB and Neo4j on a release's images, and asks no registry" \
    "$(saved PIPESHUB_COMPOSE_OVERRIDES)$(cat "$work/registry.log")" ""

  out="$(fresh PIPESHUB_GRAPH_DB=arango)"
  check_exact "PIPESHUB_GRAPH_DB picks the classic stores" "$(saved PIPESHUB_COMPOSE_OVERRIDES)" ""
  check "with the graph server it names" "$(saved COMPOSE_PROFILES)" "graph-arango"

  # ArangoDB is planned to be removed in 3.0: an install on it is told so, and only that install is asked about it.
  retiring="keeps its graph in ArangoDB, which PipesHub plans to remove in 3.0"
  check "an install on ArangoDB is told that it is being retired" "$out" "$retiring"
  # An upgrade does not look at the memory: this machine's answer is in the new install's output.
  low_ram=""; ! grep -q "Low RAM" <<<"$out" || low_ram='y\n'
  rc=0; out="$(reuse bash ./install.sh --upgrade)" || rc=$?
  check_exact "an upgrade of it finishes, says so once and keeps ArangoDB" "$rc $(grep -c "$retiring" <<<"$out") $(saved DATA_STORE)" "0 1 DATA_STORE=arangodb"
  # The answers: go on below the recommended memory where the machine asks, the deployment type's default, "2" to choose each
  # component, then every default.
  asked() { (cd "$work" && env -u PIPESHUB_COMPOSE_OVERRIDES -u PIPESHUB_STORES -u PIPESHUB_DEPLOY_TYPE PATH="$root/bin:$bare_path" PIPESHUB_IMAGE_SOURCE=local \
    PIPESHUB_STORES=classic bash ./install.sh --print-env-only "$@" 2>&1 < <(printf "$low_ram"'\n2\n'; seq 20 | tr -d '0-9')); }
  rc=0; out="$(asked --reconfigure)" || rc=$?
  check "an install on ArangoDB is still offered it" "$out" "arango (default)"
  check_exact "and keeps it" "$rc $(saved DATA_STORE)" "0 DATA_STORE=arangodb"
  rm -f "$work/.env"
  rc=0; out="$(asked)" || rc=$?
  check "a new install that chooses each component is asked for the broker" "$out" "Message broker?"
  check_exact "but is not offered ArangoDB" "$rc $(grep -ci arango <<<"$out")" "0 0"
  check_exact "and gets Neo4j" "$(saved DATA_STORE)" "DATA_STORE=neo4j"
  # An .env that names no graph store beside the data of both: the installer sends its owner to --reconfigure to choose.
  sed -i.bak '/^DATA_STORE=/d' "$work/.env" && rm -f "$work/.env.bak"
  project="$(saved PROJECT_NAME)"; project="${project#*=}"
  export VOLUMES="${project:-pipeshub-ai}_arango_data ${project:-pipeshub-ai}_neo4j_data"
  rc=0; out="$(asked --reconfigure)" || rc=$?
  unset VOLUMES
  check "an install with the data of both graph stores is asked which one it runs" "$out" "Graph DB?"
  check_exact "and gets the default when it names none" "$rc $(saved DATA_STORE)" "0 DATA_STORE=neo4j"
  out="$(fresh)"
  sed -i.bak 's/^DATA_STORE=.*/DATA_STORE=arangodb/' "$work/.env" && rm -f "$work/.env.bak"
  rc=0; out="$(reuse bash ./install.sh)" || rc=$?
  check "an install whose graph moved to PostgreSQL has a summary that says so" "$rc $(grep 'Graph DB:' <<<"$out")" "postgres"
  check_exact "still names ArangoDB in .env, and is not told" "$rc $(saved DATA_STORE) $(grep -c "$retiring" <<<"$out")" "0 DATA_STORE=arangodb 0"
  if docker compose version >/dev/null 2>&1; then
    fresh PIPESHUB_GRAPH_DB=arango >/dev/null
    printf 'services:\n  pipeshub-ai:\n    environment:\n      - DATA_STORE=postgres\n' >"$work/custom-pg-graph.yml"
    rc=0; out="$(reuse PIPESHUB_COMPOSE_OVERRIDES=custom-pg-graph.yml bash ./install.sh)" || rc=$?
    check_exact "an install whose own Compose file moved the graph finishes" "$rc" "0"
    check "and its summary says PostgreSQL" "$(grep 'Graph DB:' <<<"$out")" "postgres"
    check_exact "and it is not told either" "$(saved DATA_STORE) $(grep -c "$retiring" <<<"$out")" "DATA_STORE=arangodb 0"
    rm -f "$work/custom-pg-graph.yml"
  fi

  out="$(fresh PIPESHUB_DEPLOY_TYPE=eval)"
  check_exact "eval keeps MongoDB and Neo4j" "$(saved PIPESHUB_COMPOSE_OVERRIDES)" ""
  check "and says how to ask for PostgreSQL" "$out" "PIPESHUB_STORES=postgres"
  fresh PIPESHUB_DEPLOY_TYPE=eval PIPESHUB_STORES=postgres >/dev/null
  check_exact "eval with PIPESHUB_STORES=postgres saves the store overrides" "$(saved PIPESHUB_COMPOSE_OVERRIDES)" "PIPESHUB_COMPOSE_OVERRIDES=${pg_files}"

  # --reconfigure of an install on MongoDB and Neo4j keeps them.
  fresh PIPESHUB_STORES=classic >/dev/null
  reuse bash ./install.sh --reconfigure >/dev/null && pass "--reconfigure of an install on MongoDB and Neo4j goes on" \
    || fail "--reconfigure of an install on MongoDB and Neo4j goes on"
  check_exact "--reconfigure keeps an install's MongoDB and Neo4j" "$(saved PIPESHUB_COMPOSE_OVERRIDES)" ""

  out="$(fresh PIPESHUB_STORES=mongo)" && fail "an unknown PIPESHUB_STORES stops the run" || pass "an unknown PIPESHUB_STORES stops the run"

  # No checkout: what the one-line installer leaves here is enough.
  rm -rf "$root/backend" "$root/Dockerfile" "$work/postgres"
  release >/dev/null
  check_exact "an install with no checkout takes PostgreSQL from the release's images" "$(saved PIPESHUB_COMPOSE_OVERRIDES)" "PIPESHUB_COMPOSE_OVERRIDES=${pg_files}"
  # A folder filled before the store overrides were downloaded with a release.
  rm "$work/docker-compose.postgres-graph.yml"
  release >/dev/null
  check_exact "a folder without the store overrides keeps MongoDB and Neo4j" "$(saved PIPESHUB_COMPOSE_OVERRIDES)" ""
  out="$(release PIPESHUB_STORES=postgres)" && fail "PIPESHUB_STORES=postgres there stops the run" \
    || check "PIPESHUB_STORES=postgres there stops the run" "$out" "docker-compose.postgres-docstore.yml and docker-compose.postgres-graph.yml beside install.sh"
)

echo "== In-tree installer: the PostgreSQL images of a prebuilt start =="
(
  for _fn in ensure_pg_images ensure_sandbox_image runs_migration_job pg_docstore_override pg_only_override app_service_config; do eval "$(extract_fn "$_fn" "$INNER_INSTALLER")"; done
  # one-line functions, which extract_fn does not end at
  eval "$(grep -E '^(runs_migration_job|pg_docstore_override|pg_only_override)\(\) \{.*\}$' "$INNER_INSTALLER")"
  SCRIPT_DIR="$TMP_ROOT/pg-images"; mkdir -p "$SCRIPT_DIR/postgres"; ENV_FILE="$SCRIPT_DIR/.env"; PROJECT_NAME=p; COMPOSE_FILES=(-f c.yml); _PROGRESS=(--progress plain)
  info() { :; }; refuse_missing_app_image() { echo "refused $2 $1"; exit 1; }
  env() { "$@"; } # app_service_config runs docker through env, which would pass the function below by
  docker() {
    case "$*" in
      *" config") printf '%s\n' "services:" "  pipeshub-ai:" "    image: app:2" "  pipeshub-migrate:" "    image: migrate:2" "  postgres:" "    image: pg:18-9" "  sandbox-image:" "    image: sandbox:2" ;;
      "image inspect "*) [[ " ${PRESENT:-} " == *" $3 "* ]] ;;
      *" pull "*) echo "pull ${!#}"; [[ -z "${PULL_FAILS:-}" ]] ;;
      *" build "*) echo "build ${!#}" ;;
    esac
  }
  COMPOSE_PROFILES=graph-neo4j,sandbox PIPESHUB_COMPOSE_OVERRIDES="" _KEEP_VERSION=false
  check_exact "an install on MongoDB needs none of them" "$(ensure_pg_images)" ""
  PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-docstore.yml
  check_exact "both here: nothing is pulled" "$(PRESENT="migrate:2 pg:18-9" ensure_pg_images)" ""
  check_exact "one that is absent is pulled before the start" "$(PRESENT="pg:18-9" ensure_pg_images)" "pull pipeshub-migrate"
  : >"$SCRIPT_DIR/postgres/Dockerfile"
  check_exact "a migration image that cannot be pulled stops the run, checkout or not: its schema would be the checkout's" \
    "$(PULL_FAILS=1 PRESENT="pg:18-9" ensure_pg_images)" $'pull pipeshub-migrate\nrefused pipeshub-migrate migrate:2'
  check_exact "a checkout builds a PostgreSQL revision that is not published" "$(PULL_FAILS=1 PRESENT="migrate:2" ensure_pg_images)" ""
  rm "$SCRIPT_DIR/postgres/Dockerfile"
  # A plain restart keeps the installed version, which a rolling tag may have moved past.
  _KEEP_VERSION=true; die() { echo "died: $1"; exit 1; }; migrate_image() { echo migrate:2; }
  check "a restart does not fetch a rolling tag's migration image" "$(IMAGE_TAG=slim PRESENT="pg:18-9" ensure_pg_images)" "may give a newer release. Nothing was started."
  check_exact "it fetches a named release's" "$(IMAGE_TAG=2.0.0 PRESENT="pg:18-9" ensure_pg_images)" "pull pipeshub-migrate"
  check_exact "and says so, for its signature to be checked" "$(IMAGE_TAG=2.0.0 PRESENT="pg:18-9"; ensure_pg_images >/dev/null; echo "$_PG_PULLED")" "true"
  check_exact "which nothing else needs" "$(IMAGE_TAG=slim PRESENT="migrate:2 pg:18-9"; ensure_pg_images; echo "$_PG_PULLED")" "false"
  _KEEP_VERSION=false
  check_exact "with no checkout to build it from, that stops the run too" "$(PULL_FAILS=1 PRESENT="migrate:2" ensure_pg_images)" $'pull postgres\nrefused postgres pg:18-9'
  _SANDBOX_IMAGE=sandbox:2
  check_exact "a cached sandbox image is not pulled" "$(PRESENT="sandbox:2"; ensure_sandbox_image false; echo "$_SANDBOX_PULLED")" "false"
  check_exact "an absent one is pulled before the start, for its signature to be checked" "$(ensure_sandbox_image false; echo "$_SANDBOX_PULLED")" $'pull sandbox-image\ntrue'
  check_exact "not without the sandbox profile" "$(COMPOSE_PROFILES=graph-neo4j; ensure_sandbox_image false; echo "$_SANDBOX_PULLED")" "false"
  check_exact "one that can be neither pulled nor built stops the run" "$(PULL_FAILS=1 ensure_sandbox_image false)" $'pull sandbox-image\nrefused sandbox sandbox:2'
  mkdir -p "$SCRIPT_DIR/../sandbox"; : >"$SCRIPT_DIR/../sandbox/Dockerfile"
  check_exact "a checkout builds it, and it is no fetched image" "$(PULL_FAILS=1; ensure_sandbox_image false; echo "$_SANDBOX_PULLED")" $'pull sandbox-image\nbuild sandbox-image\nfalse'
  rm -r "$SCRIPT_DIR/../sandbox"
  # Compose starts an override's own image, not the one the installer pins.
  _SANDBOX_IMAGE=default:2; image_ref_verify_mode() { echo warn; }
  pin_release_image() { echo "checked $2 $4" >&2; }; check_kept_image() { echo "kept $2 $3"; }
  check_exact "an override's own image that was fetched is the one checked, not the installer's" \
    "$(ensure_sandbox_image false; echo "$_SANDBOX_PULLED")" $'pull sandbox-image\nkept sandbox:2 true\nfalse'
  check_exact "after a normal pull too" "$(PRESENT="sandbox:2" ensure_sandbox_image true 2>&1)" "checked sandbox:2 true"
  check_exact "a cached one is looked up among the refused" "$(PRESENT="sandbox:2" ensure_sandbox_image false)" "kept sandbox:2 false"
)

# A data volume whose password .env does not have (a second directory, a lost .env): a new password would not open it and
# would take down the install that uses it, so the run stops before anything is written.
(
  work="$TMP_ROOT/volume-no-password"; mkdir -p "$work/bin"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/docker-compose.postgres-only.yml" "$COMPOSE_DIR/env.template" "$work/"
  cat >"$work/bin/docker" <<'STUB'
#!/usr/bin/env bash
case "$1 $2" in
  "--version "*) echo "Docker version 27.0.0" ;;
  "compose version") echo "2.29.1" ;;
  "volume inspect") [[ "$3" == *"_${VOLUME}" ]]; exit ;;
  "image inspect") exit 1 ;;
esac
exit 0
STUB
  chmod +x "$work/bin/docker"
  run() { (cd "$work" && env -u PIPESHUB_COMPOSE_OVERRIDES PATH="$work/bin:$PATH" "$@" bash ./install.sh --yes --print-env-only </dev/null 2>&1); }
  for v in postgres_data neo4j_data; do
    rm -f "$work/.env"
    out="$(run VOLUME="$v")" && fail "$v without its password stops the run" || pass "$v without its password stops the run"
    check "and says why" "$out" "_$v exists, but its password is not in"
    [[ ! -e "$work/.env" ]] && pass "and writes no .env" || fail "and writes no .env"
  done
  run VOLUME=none PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-only.yml >/dev/null
  [[ -s "$work/.env" ]] && pass "without the volume the install goes on" || fail "without the volume the install goes on"
  (cd "$work" && VOLUME=postgres_data PATH="$work/bin:$PATH" bash ./install.sh --reconfigure --yes --print-env-only </dev/null >/dev/null 2>&1) \
    && pass "--reconfigure with the saved password goes on" || fail "--reconfigure with the saved password goes on"
)

# A Compose older than MIN_COMPOSE cannot read docker-compose.yml, so the run stops before anything is written, with the version to
# upgrade to, instead of failing later on a schema error. compose_floor_test.sh checks MIN_COMPOSE itself reads every file.
(
  work="$TMP_ROOT/compose-floor"; mkdir -p "$work/bin"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/env.template" "$work/"
  cat >"$work/bin/docker" <<'STUB'
#!/usr/bin/env bash
case "$1 $2" in
  "--version "*) echo "Docker version 27.0.0" ;;
  "compose version") echo "$COMPOSE_V" ;;
  "volume inspect"|"image inspect") exit 1 ;;
esac
exit 0
STUB
  chmod +x "$work/bin/docker"
  min="$(sed -n 's/^MIN_COMPOSE="\(.*\)"$/\1/p' "$INNER_INSTALLER")"
  run() { (cd "$work" && env -u PIPESHUB_COMPOSE_OVERRIDES PATH="$work/bin:$PATH" COMPOSE_V="$1" bash ./install.sh --yes --print-env-only </dev/null 2>&1); }
  for v in 2.28.1 v2.20.0; do
    rm -f "$work/.env"
    out="$(run "$v")" && fail "Compose $v stops the run" || pass "Compose $v stops the run"
    check "and names the oldest release that works" "$out" "${v#v} cannot read docker-compose.yml: ${min} or later is required"
    [[ ! -e "$work/.env" ]] && pass "and writes no .env" || fail "and writes no .env"
  done
  rm -f "$work/.env"
  run "$min" >/dev/null && [[ -s "$work/.env" ]] && pass "Compose $min goes on" || fail "Compose $min goes on"
  # Docker Desktop's suffix and a leading v are not part of the number; each part compares as a number, not as text.
  for v in 2.29.1-desktop.1 v2.29.1 2.100.0 5.6.0; do
    rm -f "$work/.env"
    run "$v" >/dev/null && [[ -s "$work/.env" ]] && pass "Compose $v goes on" || fail "Compose $v goes on"
  done
  for v in 2.29.0-desktop.1 2.28.9; do
    rm -f "$work/.env"
    out="$(run "$v")" && fail "Compose $v stops the run" || pass "Compose $v stops the run"
    check "and names the oldest release that works" "$out" "${v} cannot read docker-compose.yml: ${min} or later is required"
  done
  # A version with no number in front is not read as too old: the run goes on, with a warning.
  rm -f "$work/.env"
  out="$(run garbage)" && [[ -s "$work/.env" ]] && pass "an unreadable Compose version goes on" || fail "an unreadable Compose version goes on"
  check "with a warning that names the oldest release that works" "$out" "Could not read the Docker Compose version (garbage). ${min} or later"
  # The comparison is pure bash: BusyBox and macOS sort lack -V or -C. A sort that refuses both changes nothing.
  mkdir -p "$work/nosort"
  printf '#!/bin/sh
for a in "$@"; do case "$a" in -*V*|-*C*) echo "sort: invalid option" >&2; exit 2 ;; esac; done
exec %s "$@"
' \
    "$(command -v sort)" >"$work/nosort/sort"
  chmod +x "$work/nosort/sort"
  for v in 2.29.1-desktop.1 2.28.9; do
    rm -f "$work/.env"
    ec=0; (cd "$work" && env -u PIPESHUB_COMPOSE_OVERRIDES PATH="$work/nosort:$work/bin:$PATH" COMPOSE_V="$v" \
      bash ./install.sh --yes --print-env-only </dev/null >/dev/null 2>&1) || ec=$?
    check_exact "with a sort that has no -V or -C, Compose $v exits as before" "$ec" "$([[ $v == 2.28.9 ]] && echo 1 || echo 0)"
  done
  # The standalone wrapper checks with its own copy of the comparison, before it replaces any file: both answer alike.
  table=""
  for f in "$INNER_INSTALLER" "$ROOT_INSTALLER"; do
    got="$(bash -c 'eval "$1"; shift; for v in "$@"; do rc=0; semver_gte "$v" 2.29.1 || rc=$?; printf "%s=%s " "$v" "$rc"; done' _ \
      "$(extract_fn semver_gte "$f")" 2.29.1 2.29.1-desktop.1 2.29.0-desktop.1 v2.29.1 2.100.0 5.6.0 2.28.9 2.29 3 garbage "")"
    if [[ -z "$table" ]]; then table="$got"; else check_exact "the wrapper's semver_gte answers as the installer's" "$got" "$table"; fi
  done
  check_exact "semver_gte: 0 at or past the minimum, 1 older, 2 unreadable" "$table" \
    "2.29.1=0 2.29.1-desktop.1=0 2.29.0-desktop.1=1 v2.29.1=0 2.100.0=0 5.6.0=0 2.28.9=1 2.29=1 3=0 garbage=2 =2 "
  # --stop and --uninstall start nothing: an old Compose only warns, so --uninstall still takes away the one-click
  # upgrade helper before its own Compose teardown.
  mkdir -p "$work/scripts"
  printf '#!/bin/sh
echo "updater $*" >>"%s/updater.log"
' "$work" >"$work/scripts/pipeshub-updater.sh"
  for mode in --stop --uninstall; do
    : >"$work/updater.log"
    out="$(cd "$work" && env -u PIPESHUB_COMPOSE_OVERRIDES PATH="$work/bin:$PATH" COMPOSE_V=2.28.9 bash ./install.sh "$mode" --yes </dev/null 2>&1)" \
      && pass "$mode with Compose 2.28.9 goes on" || fail "$mode with Compose 2.28.9 goes on: $(tail -3 <<<"$out")"
    check "and warns that ${min} or later is required" "$out" "2.28.9 cannot read docker-compose.yml: ${min} or later is required"
  done
  check "--uninstall with Compose 2.28.9 removes the one-click upgrade helper" "$(cat "$work/updater.log")" "updater --remove"
)

# A reused .env from before the metrics login gets PG_MONITOR_PASSWORD once (the exporters cannot log in without it); later runs and
# a value set by hand keep theirs.
(
  work="$TMP_ROOT/monitor-backfill"; mkdir -p "$work"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/env.template" "$work/"
  base='IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nMONGO_PASSWORD=m\nREDIS_PASSWORD=r\nNEO4J_PASSWORD=n\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j,sandbox\n'
  # The value as the installer reads it back (it sources .env with bash) and as Compose reads it; both must be the password.
  bash_reads() { (unset PG_MONITOR_PASSWORD; set -a; . "$work/.env"; printf '%s' "${PG_MONITOR_PASSWORD-}"); }
  printf 'services:\n  x:\n    image: busybox\n    environment:\n      - P=${PG_MONITOR_PASSWORD}\n' >"$work/reads.yml"
  compose_reads() {
    (cd "$work" && env -u PG_MONITOR_PASSWORD docker compose -f reads.yml --env-file .env config 2>/dev/null) \
      | sed -n 's/^ *P: //p' | sed -E 's/^"(.*)"$/\1/'
  }
  have_compose=false; command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1 && have_compose=true
  printf "$base" >"$work/.env"
  (cd "$work" && bash ./install.sh --yes --print-env-only >/dev/null 2>&1) && pass "reusing an old .env exits 0" || fail "reusing an old .env exits 0"
  first="$(grep '^PG_MONITOR_PASSWORD=' "$work/.env")"
  check_exact "a reused .env gets one monitoring password line" "$(grep -c '^PG_MONITOR_PASSWORD=' "$work/.env")" "1"
  [[ "$(bash_reads)" =~ ^[0-9a-f]{32}$ ]] && pass "a reused .env gets a 32-character monitoring password" || fail "a reused .env gets a 32-character monitoring password"
  (cd "$work" && bash ./install.sh --yes --print-env-only >/dev/null 2>&1)
  check_exact "the next run keeps it" "$(grep '^PG_MONITOR_PASSWORD=' "$work/.env")" "$first"
  printf "${base}PG_MONITOR_PASSWORD=mine\n" >"$work/.env"
  (cd "$work" && bash ./install.sh --yes --print-env-only >/dev/null 2>&1)
  check_exact "a value set by hand is kept" "$(bash_reads)" "mine"
  (cd "$work" && PG_MONITOR_PASSWORD=exportedmonitor bash ./install.sh --yes --print-env-only >/dev/null 2>&1)
  check_exact "a value in .env wins over an exported one" "$(bash_reads)" "mine"
  printf "$base" >"$work/.env"
  (cd "$work" && PG_MONITOR_PASSWORD=exportedmonitor bash ./install.sh --yes --print-env-only >/dev/null 2>&1)
  check_exact "a reused .env takes the exported monitoring password" "$(bash_reads)" "exportedmonitor"
  printf "$base" >"$work/.env"
  (cd "$work" && PG_MONITOR_PASSWORD=exportedmonitor bash ./install.sh --reconfigure --yes --print-env-only >/dev/null 2>&1)
  check_exact "--reconfigure takes the exported monitoring password" "$(bash_reads)" "exportedmonitor"
  # The saved setup token wins over an exported one, also when the wizard rewrites .env; one line says so.
  kept() { sed -n 's/^PIPESHUB_SETUP_TOKEN=//p' "$work/.env"; }
  for mode in "" --upgrade --reconfigure; do
    printf "${base}PIPESHUB_SETUP_TOKEN=saved-token-0123456789\n" >"$work/.env"
    out="$(cd "$work" && PIPESHUB_SETUP_TOKEN=exported-token-0123456789 bash ./install.sh $mode --yes --print-env-only 2>&1)"
    check_exact "the saved setup token wins over an exported one ${mode:-on reuse}" "$(kept)" "saved-token-0123456789"
    check_exact "the ignored export is said once ${mode:-on reuse}" "$(grep -c 'exported PIPESHUB_SETUP_TOKEN is ignored' <<<"$out")" "1"
    check_exact "neither token is printed for that ${mode:-on reuse}" "$(grep 'is ignored' <<<"$out" | grep -c -- '-token-0123456789')" "0"
    out="$(cd "$work" && env -u PIPESHUB_SETUP_TOKEN bash ./install.sh $mode --yes --print-env-only 2>&1)"
    check_exact "without an export the saved setup token is kept ${mode:-on reuse}" "$(kept)" "saved-token-0123456789"
    check_exact "and nothing is said about one ${mode:-on reuse}" "$(grep -c 'is ignored' <<<"$out")" "0"
    printf "${base}PIPESHUB_SETUP_TOKEN=\n" >"$work/.env"
    (cd "$work" && PIPESHUB_SETUP_TOKEN=exported-token-0123456789 bash ./install.sh $mode --yes --print-env-only >/dev/null 2>&1)
    check_exact "an empty saved setup token takes the exported one ${mode:-on reuse}" "$(kept)" "exported-token-0123456789"
  done
  # An empty PG_MONITOR_PASSWORD= line is no saved value: sourcing .env must not drop the exported one.
  for mode in "" --upgrade; do
    printf "${base}PG_MONITOR_PASSWORD=\n" >"$work/.env"
    (cd "$work" && PG_MONITOR_PASSWORD=exportedmonitor bash ./install.sh $mode --yes --print-env-only >/dev/null 2>&1)
    check_exact "an empty saved line takes the exported password ${mode:-on reuse}" "$(bash_reads)" "exportedmonitor"
    check_exact "an empty saved line leaves one password line ${mode:-on reuse}" "$(grep -c '^PG_MONITOR_PASSWORD=' "$work/.env")" "1"
  done
  # A saved '' or "" is no password either: the quotes must not make it count as set.
  for q in "''" '""'; do
    for mode in "" --upgrade --reconfigure; do
      printf '%bPG_MONITOR_PASSWORD=%s\n' "$base" "$q" >"$work/.env"
      (cd "$work" && PG_MONITOR_PASSWORD=exportedmonitor bash ./install.sh $mode --yes --print-env-only >/dev/null 2>&1)
      check_exact "a saved $q takes the exported password ${mode:-on reuse}" "$(bash_reads)" "exportedmonitor"
      printf '%bPG_MONITOR_PASSWORD=%s\n' "$base" "$q" >"$work/.env"
      (cd "$work" && env -u PG_MONITOR_PASSWORD bash ./install.sh $mode --yes --print-env-only >/dev/null 2>&1)
      [[ "$(bash_reads)" =~ ^[0-9a-f]{32}$ ]] && pass "a saved $q gets a new password ${mode:-on reuse}" || fail "a saved $q gets a new password ${mode:-on reuse}"
      check_exact "a saved $q leaves one password line ${mode:-on reuse}" "$(grep -c '^PG_MONITOR_PASSWORD=' "$work/.env")" "1"
    done
  done
  # A leading ~ is allowed by the server rule; an unquoted ~ in .env would be read by bash as the home directory.
  for mode in "" --upgrade --reconfigure; do
    printf "$base" >"$work/.env"
    (cd "$work" && PG_MONITOR_PASSWORD='~' bash ./install.sh $mode --yes --print-env-only >/dev/null 2>&1)
    check_exact "an exported ~ password is read back as ~ ${mode:-on reuse}" "$(bash_reads)" "~"
    if $have_compose; then
      check_exact "Compose reads the same ~ password ${mode:-on reuse}" "$(compose_reads)" "~"
    else
      pass "Compose reads the same ~ password ${mode:-on reuse} (skipped: no docker compose here)"
    fi
  done
  (cd "$work" && bash ./install.sh --reconfigure --yes --print-env-only >/dev/null 2>&1)
  check_exact "a saved quoted password survives --reconfigure" "$(bash_reads)" "~"
  check_exact "a saved quoted password is not quoted twice" "$(grep -c "^PG_MONITOR_PASSWORD='~'$" "$work/.env")" "1"
  # A value the server would refuse at start is refused here first, before .env changes, and never echoed.
  for mode in "" --reconfigure; do
    printf "$base" >"$work/.env"; cp "$work/.env" "$work/env.before"
    status=0
    out="$(cd "$work" && PG_MONITOR_PASSWORD='bad@pw:/x' bash ./install.sh $mode --yes --print-env-only 2>&1)" || status=$?
    [[ $status -ne 0 ]] && pass "a bad exported monitoring password is refused ${mode:-on reuse}" || fail "a bad exported monitoring password is refused ${mode:-on reuse}"
    check "the refusal names the variable and the rule ${mode:-on reuse}" "$out" "PG_MONITOR_PASSWORD may contain only letters, digits and . _ ~ -"
    [[ "$out" != *'bad@pw'* ]] && pass "the refusal does not print the value ${mode:-on reuse}" || fail "the refusal does not print the value ${mode:-on reuse}"
    cmp -s "$work/.env" "$work/env.before" && pass ".env is unchanged after the refusal ${mode:-on reuse}" || fail ".env is unchanged after the refusal ${mode:-on reuse}"
  done
  printf "$base" >"$work/.env"
  (cd "$work" && PG_MONITOR_PASSWORD='a.b_c~d-E9' bash ./install.sh --yes --print-env-only >/dev/null 2>&1)
  check_exact "an exported password using every allowed character is kept" "$(bash_reads)" "a.b_c~d-E9"
)
# The installer checks exported PostgreSQL passwords with the server's own rule: both files must hold the same character class.
_rule_installer="$(extract_fn pg_password_ok "$INNER_INSTALLER" | grep -oE '\*\[![^]]*\]\*')"
_rule_server="$(extract_fn check_password <(sed 's/^  //' "$COMPOSE_DIR/postgres/pg-entrypoint.sh") | grep -oE '\*\[![^]]*\]\*')"
check_exact "the installer and the PostgreSQL entrypoint use one password rule" "$_rule_installer|$_rule_server" '*[!A-Za-z0-9._~-]*|*[!A-Za-z0-9._~-]*'

# When docker needs root the installer runs itself again through sudo, which resets the environment: every setting the installer
# reads must be named in --preserve-env, or a fresh install falls back to the default stores. The recording sudo acts like one with
# env_reset: it sees only the variables --preserve-env names, and logs those and its other arguments.
(
  work="$TMP_ROOT/sudo-reexec"; mkdir -p "$work/bin"
  cp "$INNER_INSTALLER" "$work/install.sh"
  printf '#!/usr/bin/env bash\n[ "$1" = info ] && exit 1\nexit 0\n' >"$work/bin/docker"
  cat >"$work/bin/sudo" <<'STUB'
#!/usr/bin/env bash
: >"$SUDO_LOG"
if [[ "$1" == --preserve-env=* ]]; then
  IFS=, read -r -a names <<<"${1#--preserve-env=}"; shift
  for n in "${names[@]}"; do printf 'kept %s=%s\n' "$n" "${!n-}" >>"$SUDO_LOG"; done
fi
printf 'arg %s\n' "$@" >>"$SUDO_LOG"
STUB
  chmod +x "$work/bin/docker" "$work/bin/sudo"
  if [[ $EUID -eq 0 || ! -S /var/run/docker.sock ]]; then
    pass "sudo re-exec keeps the installer's settings (skipped: running as root or no docker socket)"
  else
    (cd "$work" && env -i PATH="$work/bin:$PATH" HOME="$HOME" SUDO_LOG="$work/sudo.log" \
      PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-only.yml PIPESHUB_PROJECT='my proj' HEALTH_WAIT_SECS=900 \
      PIPESHUB_UNRELATED_TOKEN=secret bash ./install.sh --yes >/dev/null 2>&1)
    log="$(cat "$work/sudo.log" 2>/dev/null)"
    check "sudo re-exec keeps PIPESHUB_COMPOSE_OVERRIDES" "$log" "kept PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-only.yml"
    check "sudo re-exec keeps a value with a space" "$log" "kept PIPESHUB_PROJECT=my proj"
    check "sudo re-exec keeps a setting without the PIPESHUB_ prefix" "$log" "kept HEALTH_WAIT_SECS=900"
    check "sudo re-exec keeps the installer's own arguments" "$log" $'/install.sh\narg --yes'
    check_exact "sudo re-exec puts no value on sudo's command line" "$(printf '%s\n' "$log" | grep '^arg ' | grep -c '=')" "0"
    check_exact "sudo re-exec keeps no variable the installer does not read" "$(printf '%s\n' "$log" | grep -c UNRELATED)" "0"
    # With none of them set the call stays plain sudo, which needs no permission to keep variables.
    (cd "$work" && env -i PATH="$work/bin:$PATH" HOME="$HOME" SUDO_LOG="$work/sudo.log" bash ./install.sh --yes >/dev/null 2>&1)
    check_exact "sudo re-exec with no setting is plain sudo" "$(grep -c '^kept ' "$work/sudo.log" 2>/dev/null)" "0"
    check "sudo re-exec with no setting still runs the installer" "$(cat "$work/sudo.log" 2>/dev/null)" "/install.sh"
  fi
)
# Every variable the installer reads before it first sets it (so a value from the caller's environment counts) is in the list it keeps
# across sudo. Not inputs: bash's own variables, internal flags read inside functions defined before they are set (the platform
# probes, IMAGE_SOURCE, SANDBOX_PLAN), and the secrets the installer reads from .env or generates (SECRET_KEY, SECRET_KEY_PREVIOUS,
# the PostgreSQL passwords set with printf -v), never from the environment, and MONGO_DB_NAME, only printed for the container's shell. PG_MONITOR_PASSWORD is the one exception (kept: checked below).
# The local model's download script runs as the installer's child, so what it reads from the environment counts too.
_read="$(awk '
  FNR == 1 { delete set }
  { a=""; rest=$0
    if (match($0, /^[[:space:]]*(export |local |readonly )?[A-Z][A-Z0-9_]*=/)) { a=substr($0, RSTART, RLENGTH); sub(/^[[:space:]]*(export |local |readonly )?/, "", a); sub(/=$/, "", a); rest=substr($0, RSTART+RLENGTH) }
    s=rest; while (match(s, /\$\{?[A-Z][A-Z0-9_]*/)) { n=substr(s, RSTART, RLENGTH); gsub(/[${]/, "", n); if (!(n in set)) print n; s=substr(s, RSTART+RLENGTH) }
    if (a != "") set[a]=1 }' "$INNER_INSTALLER" "$COMPOSE_DIR/scripts/local-ai-model.sh" | grep -vE '^(BASH_[A-Z_]+|EUID|SECONDS|USER|SUDO_UID|SUDO_GID|IS_MACOS|IS_WINDOWS|IS_LINUX|IS_WSL|ARCH|IMAGE_SOURCE|SANDBOX_PLAN|SECRET_KEY|SECRET_KEY_PREVIOUS|MONGO_DB_NAME|TOTAL_RAM_MB|PG_[A-Z]+_PASSWORD)$' | sort -u)"
_kept="$(awk '/^    _keep=""/{g=1} g&&/; do$/{print; exit} g{print}' "$INNER_INSTALLER" | grep -oE '\b[A-Z][A-Z0-9_]*\b' | sort -u)"
check_exact "the sudo re-exec list covers every setting the installer reads" "$(comm -23 <(printf '%s\n' "$_read") <(printf '%s\n' "$_kept"))" ""
check "the guard finds settings without the PIPESHUB_ prefix" "$_read" "HEALTH_WAIT_SECS"
check "the sudo re-exec keeps an exported monitoring password" "$_kept" "PG_MONITOR_PASSWORD"

# A saved PIPESHUB_COMPOSE_OVERRIDES or PIPESHUB_IMAGE in quotes reaches Compose and Docker without them (recording docker).
(
  work="$TMP_ROOT/quoted-overrides"; mkdir -p "$work/bin"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/docker-compose.postgres-docstore.yml" "$COMPOSE_DIR/env.template" "$work/"
  printf '#!/usr/bin/env bash\necho "docker $*" >>"$DOCKER_LOG"\nexit 0\n' >"$work/bin/docker"; chmod +x "$work/bin/docker"
  run_logged() { : >"$work/docker.log"; (cd "$work" && env -u PIPESHUB_IMAGE -u PIPESHUB_COMPOSE_OVERRIDES -u PIPESHUB_IMAGE_CAPABILITIES \
    PATH="$work/bin:$PATH" DOCKER_LOG="$work/docker.log" bash ./install.sh "$@" </dev/null >"$work/out.txt" 2>&1); }
  for q in '"' "'"; do
    printf 'COMPOSE_PROJECT_NAME=testproj\nPIPESHUB_COMPOSE_OVERRIDES=%sdocker-compose.postgres-docstore.yml%s\nCOMPOSE_PROFILES=graph-neo4j\n' "$q" "$q" >"$work/.env"
    run_logged --stop; rc=$?
    check_exact "--stop with a ${q}-quoted PIPESHUB_COMPOSE_OVERRIDES exits 0" "$rc" "0"
    log="$(grep ' compose ' "$work/docker.log")"
    check "the override reaches Compose as -f <file> (${q})" "$log" " -f docker-compose.postgres-docstore.yml -p testproj down"
    [[ -n "$log" && "$log" != *"$q"* ]] && pass "with no quote characters (${q})" || fail "with no quote characters (${q})"
    printf '%s\n' "IMAGE_TAG=0.6.0-slim" "SECRET_KEY=abcdefghijklmnopqrstuvwxyz0123456789" "DATA_STORE=neo4j" "NEO4J_PASSWORD=n" \
      "MONGO_PASSWORD=m" "COMPOSE_PROFILES=graph-neo4j" "COMPOSE_PROJECT_NAME=testproj" \
      "PIPESHUB_IMAGE=${q}registry.internal:5000/pipeshubai/pipeshub-ai${q}" >"$work/.env"
    run_logged --upgrade --print-env-only; rc=$?
    check_exact "--upgrade with a ${q}-quoted PIPESHUB_IMAGE exits 0" "$rc" "0"
    check "the app image is read without quotes (${q})" "$(cat "$work/docker.log")" " registry.internal:5000/pipeshubai/pipeshub-ai:0.6.0-slim "
  done
  # A repository given to a run that reuses .env is the one checked and saved; re-reading .env does not swap the saved one back.
  printf '%s\n' "IMAGE_TAG=0.6.0-slim" "SECRET_KEY=abcdefghijklmnopqrstuvwxyz0123456789" "DATA_STORE=neo4j" "NEO4J_PASSWORD=n" \
    "MONGO_PASSWORD=m" "COMPOSE_PROFILES=graph-neo4j" "COMPOSE_PROJECT_NAME=testproj" \
    "PIPESHUB_IMAGE=registry.internal:5000/old/app" >"$work/.env"
  : >"$work/docker.log"
  (cd "$work" && env -u PIPESHUB_IMAGE_CAPABILITIES PIPESHUB_IMAGE=registry.internal:5000/new/app PATH="$work/bin:$PATH" \
    DOCKER_LOG="$work/docker.log" bash ./install.sh --upgrade --print-env-only </dev/null >"$work/out.txt" 2>&1); rc=$?
  check_exact "--upgrade with a newly given PIPESHUB_IMAGE exits 0" "$rc" "0"
  check "the new repository is the image checked" "$(cat "$work/docker.log")" " registry.internal:5000/new/app:0.6.0-slim "
  check_exact "the old repository is not used" "$(grep -c 'old/app' "$work/docker.log")" "0"
  check_exact "the new repository is saved in .env" "$(grep '^PIPESHUB_IMAGE=' "$work/.env")" "PIPESHUB_IMAGE=registry.internal:5000/new/app"
  # A digest pinned in the old repository would still be the image Compose starts, so it goes with the repository.
  printf '%s\n' "IMAGE_TAG=0.6.0-slim" "SECRET_KEY=abcdefghijklmnopqrstuvwxyz0123456789" "DATA_STORE=neo4j" "NEO4J_PASSWORD=n" \
    "MONGO_PASSWORD=m" "COMPOSE_PROFILES=graph-neo4j" "COMPOSE_PROJECT_NAME=testproj" \
    "PIPESHUB_IMAGE=registry.internal:5000/old/app" "PIPESHUB_APP_PINNED=registry.internal:5000/old/app@sha256:$(printf 'a%.0s' {1..64})" >"$work/.env"
  (cd "$work" && env -u PIPESHUB_IMAGE_CAPABILITIES PIPESHUB_IMAGE=registry.internal:5000/new/app PATH="$work/bin:$PATH" \
    DOCKER_LOG="$work/docker.log" bash ./install.sh --upgrade --print-env-only </dev/null >"$work/out.txt" 2>&1); rc=$?
  check_exact "--upgrade with a new repository over a pinned old one exits 0" "$rc" "0"
  check_exact "the old repository's pin is cleared" "$(grep '^PIPESHUB_APP_PINNED=' "$work/.env")" "PIPESHUB_APP_PINNED="
  (cd "$work" && env -u PIPESHUB_IMAGE_CAPABILITIES PIPESHUB_IMAGE=registry.internal:5000/new/app PATH="$work/bin:$PATH" \
    DOCKER_LOG="$work/docker.log" bash ./install.sh --upgrade --print-env-only </dev/null >"$work/out.txt" 2>&1)
  check_exact "the same repository given again changes nothing more" "$(grep -c 'Image repository:' "$work/out.txt")" "0"
  # The migration image's repository is taken the same way, over none saved, over a pinned old one, and on a plain run.
  migrate_env=("IMAGE_TAG=0.6.0-slim" "SECRET_KEY=abcdefghijklmnopqrstuvwxyz0123456789" "DATA_STORE=neo4j" "NEO4J_PASSWORD=n" \
    "MONGO_PASSWORD=m" "COMPOSE_PROFILES=graph-neo4j" "COMPOSE_PROJECT_NAME=testproj")
  ask_migrate() { (cd "$work" && env -u PIPESHUB_IMAGE_CAPABILITIES PIPESHUB_MIGRATE_IMAGE="$1" PATH="$work/bin:$PATH" \
    DOCKER_LOG="$work/docker.log" bash ./install.sh --print-env-only "${@:2}" </dev/null >"$work/out.txt" 2>&1); }
  for how in --upgrade --yes; do
    printf '%s\n' "${migrate_env[@]}" >"$work/.env"
    ask_migrate registry.internal:5000/new/migrate "$how"; rc=$?
    check_exact "$how with a newly given PIPESHUB_MIGRATE_IMAGE exits 0" "$rc" "0"
    check_exact "it is saved ($how)" "$(grep '^PIPESHUB_MIGRATE_IMAGE=' "$work/.env")" "PIPESHUB_MIGRATE_IMAGE=registry.internal:5000/new/migrate"
    printf '%s\n' "${migrate_env[@]}" "PIPESHUB_MIGRATE_IMAGE=registry.internal:5000/old/migrate" \
      "PIPESHUB_MIGRATE_PINNED=registry.internal:5000/old/migrate@sha256:$(printf 'a%.0s' {1..64})" >"$work/.env"
    ask_migrate registry.internal:5000/new/migrate "$how"
    check_exact "it replaces the saved one and its pin ($how)" "$(grep '^PIPESHUB_MIGRATE_' "$work/.env" | sort)" \
      $'PIPESHUB_MIGRATE_IMAGE=registry.internal:5000/new/migrate\nPIPESHUB_MIGRATE_PINNED='
    ask_migrate registry.internal:5000/new/migrate "$how"
    check_exact "given again it changes nothing more ($how)" "$(grep -c 'Migration image repository:' "$work/out.txt")" "0"
    ask_migrate "" "$how"
    check_exact "and a run that names none keeps it ($how)" "$(grep '^PIPESHUB_MIGRATE_IMAGE=' "$work/.env")" "PIPESHUB_MIGRATE_IMAGE=registry.internal:5000/new/migrate"
  done
  # An engine-only command restarts the app and exits before the save: a new repository there is refused, not run unsaved.
  printf '%s\n' "IMAGE_TAG=0.6.0-slim" "SECRET_KEY=abcdefghijklmnopqrstuvwxyz0123456789" "DATA_STORE=neo4j" "NEO4J_PASSWORD=n" \
    "MONGO_PASSWORD=m" "COMPOSE_PROFILES=graph-neo4j" "COMPOSE_PROJECT_NAME=testproj" \
    "PIPESHUB_IMAGE=registry.internal:5000/old/app" >"$work/.env"
  for flag in --disable-engines --enable-engines; do
    (cd "$work" && env -u PIPESHUB_IMAGE_CAPABILITIES PIPESHUB_IMAGE=registry.internal:5000/new/app PATH="$work/bin:$PATH" \
      DOCKER_LOG="$work/docker.log" bash ./install.sh "$flag" </dev/null >"$work/out.txt" 2>&1); rc=$?
    check_exact "$flag with a new repository is refused" "$rc" "1"
    check "$flag names the way to change both" "$(cat "$work/out.txt")" "Changing the app image (PIPESHUB_IMAGE) needs a run that starts the app"
    check_exact "$flag leaves the saved repository" "$(grep '^PIPESHUB_IMAGE=' "$work/.env")" "PIPESHUB_IMAGE=registry.internal:5000/old/app"
  done
  # A .env with no PIPESHUB_IMAGE line runs the default repository: naming that one is no change, so nothing is refused or cleared.
  default_repo="$(sed -n 's/^DEFAULT_APP_IMAGE_REPO="\(.*\)"$/\1/p' "$work/install.sh")"
  default_pin="${default_repo}@sha256:$(printf 'c%.0s' {1..64})"
  printf '%s\n' "IMAGE_TAG=0.6.0-slim" "SECRET_KEY=abcdefghijklmnopqrstuvwxyz0123456789" "DATA_STORE=neo4j" "NEO4J_PASSWORD=n" \
    "MONGO_PASSWORD=m" "COMPOSE_PROFILES=graph-neo4j" "COMPOSE_PROJECT_NAME=testproj" "PIPESHUB_APP_PINNED=$default_pin" >"$work/.env"
  (cd "$work" && env -u PIPESHUB_IMAGE_CAPABILITIES PIPESHUB_IMAGE="$default_repo" PATH="$work/bin:$PATH" \
    DOCKER_LOG="$work/docker.log" bash ./install.sh --upgrade --print-env-only </dev/null >"$work/out.txt" 2>&1); rc=$?
  check_exact "--upgrade naming the default repository over no saved line exits 0" "$rc" "0"
  check_exact "the default repository named is not a change" "$(grep -c 'Image repository:' "$work/out.txt")" "0"
  check_exact "and its pin is kept" "$(grep '^PIPESHUB_APP_PINNED=' "$work/.env")" "PIPESHUB_APP_PINNED=$default_pin"
  for flag in --disable-engines --enable-engines; do
    (cd "$work" && env -u PIPESHUB_IMAGE_CAPABILITIES PIPESHUB_IMAGE="$default_repo" PATH="$work/bin:$PATH" \
      DOCKER_LOG="$work/docker.log" bash ./install.sh "$flag" </dev/null >"$work/out.txt" 2>&1)
    check_exact "$flag naming the default repository is not refused as a change" "$(grep -c 'Changing the app image' "$work/out.txt")" "0"
  done
  # An `export` line is the saved repository too (`. .env` and Compose read it): naming it again is no change.
  old_pin="registry.internal:5000/old/app@sha256:$(printf 'a%.0s' {1..64})"
  for saved in 'export PIPESHUB_IMAGE=registry.internal:5000/old/app' 'export PIPESHUB_IMAGE="registry.internal:5000/old/app"'; do
    printf '%s\n' "IMAGE_TAG=0.6.0-slim" "SECRET_KEY=abcdefghijklmnopqrstuvwxyz0123456789" "DATA_STORE=neo4j" "NEO4J_PASSWORD=n" \
      "MONGO_PASSWORD=m" "COMPOSE_PROFILES=graph-neo4j" "COMPOSE_PROJECT_NAME=testproj" "$saved" "PIPESHUB_APP_PINNED=$old_pin" >"$work/.env"
    (cd "$work" && env -u PIPESHUB_IMAGE_CAPABILITIES PIPESHUB_IMAGE=registry.internal:5000/old/app PATH="$work/bin:$PATH" \
      DOCKER_LOG="$work/docker.log" bash ./install.sh --upgrade --print-env-only </dev/null >"$work/out.txt" 2>&1); rc=$?
    check_exact "--upgrade naming the exported repository again exits 0 (${saved})" "$rc" "0"
    check_exact "the exported repository named again is not a change (${saved})" "$(grep -c 'Image repository:' "$work/out.txt")" "0"
    check_exact "and its pin is kept (${saved})" "$(grep '^PIPESHUB_APP_PINNED=' "$work/.env")" "PIPESHUB_APP_PINNED=$old_pin"
    for flag in --disable-engines --enable-engines; do
      # A fresh .env each run, so an earlier run's save cannot have rewritten the `export` line as a plain one.
      printf '%s\n' "IMAGE_TAG=0.6.0-slim" "SECRET_KEY=abcdefghijklmnopqrstuvwxyz0123456789" "DATA_STORE=neo4j" "NEO4J_PASSWORD=n" \
        "MONGO_PASSWORD=m" "COMPOSE_PROFILES=graph-neo4j" "COMPOSE_PROJECT_NAME=testproj" "$saved" >"$work/.env"
      (cd "$work" && env -u PIPESHUB_IMAGE_CAPABILITIES PIPESHUB_IMAGE=registry.internal:5000/old/app PATH="$work/bin:$PATH" \
        DOCKER_LOG="$work/docker.log" bash ./install.sh "$flag" </dev/null >"$work/out.txt" 2>&1)
      check_exact "$flag naming the exported repository is not refused (${saved})" "$(grep -c 'Changing the app image' "$work/out.txt")" "0"
    done
  done
  # The default repository named over an exported mirror is a change: refused where it cannot be saved, and the pin goes.
  exported=("IMAGE_TAG=0.6.0-slim" "SECRET_KEY=abcdefghijklmnopqrstuvwxyz0123456789" "DATA_STORE=neo4j" "NEO4J_PASSWORD=n" \
    "MONGO_PASSWORD=m" "COMPOSE_PROFILES=graph-neo4j" "COMPOSE_PROJECT_NAME=testproj" "export PIPESHUB_IMAGE=registry.internal:5000/old/app")
  for flag in --disable-engines --enable-engines; do
    printf '%s\n' "${exported[@]}" >"$work/.env"
    (cd "$work" && env -u PIPESHUB_IMAGE_CAPABILITIES PIPESHUB_IMAGE="$default_repo" PATH="$work/bin:$PATH" \
      DOCKER_LOG="$work/docker.log" bash ./install.sh "$flag" </dev/null >"$work/out.txt" 2>&1); rc=$?
    check_exact "$flag naming the default over an exported mirror is refused" "$rc" "1"
    check "$flag over an exported mirror names the way to change both" "$(cat "$work/out.txt")" "Changing the app image (PIPESHUB_IMAGE) needs a run that starts the app"
  done
  printf '%s\n' "${exported[@]}" "PIPESHUB_APP_PINNED=$old_pin" >"$work/.env"
  (cd "$work" && env -u PIPESHUB_IMAGE_CAPABILITIES PIPESHUB_IMAGE="$default_repo" PATH="$work/bin:$PATH" \
    DOCKER_LOG="$work/docker.log" bash ./install.sh --upgrade --print-env-only </dev/null >"$work/out.txt" 2>&1); rc=$?
  check_exact "--upgrade naming the default over an exported mirror exits 0" "$rc" "0"
  check "the default over an exported mirror is a change" "$(cat "$work/out.txt")" "Image repository: registry.internal:5000/old/app -> ${default_repo}"
  check_exact "and the mirror's pin is cleared" "$(grep '^PIPESHUB_APP_PINNED=' "$work/.env")" "PIPESHUB_APP_PINNED="
  # A run given no repository checks the one an `export` line saved, the one `. .env` and Compose use.
  for saved in 'export PIPESHUB_IMAGE=registry.internal:5000/old/app' 'export PIPESHUB_IMAGE="registry.internal:5000/old/app"'; do
    printf '%s\n' "${exported[@]:0:7}" "$saved" >"$work/.env"
    : >"$work/docker.log"
    (cd "$work" && env -u PIPESHUB_IMAGE -u PIPESHUB_IMAGE_CAPABILITIES PATH="$work/bin:$PATH" \
      DOCKER_LOG="$work/docker.log" bash ./install.sh --upgrade --print-env-only </dev/null >"$work/out.txt" 2>&1); rc=$?
    check_exact "--upgrade over an exported repository exits 0 (${saved})" "$rc" "0"
    check "the exported repository is the image checked (${saved})" "$(cat "$work/docker.log")" " registry.internal:5000/old/app:0.6.0-slim "
    check_exact "the default repository is not checked (${saved})" "$(grep -c "${default_repo}:" "$work/docker.log")" "0"
    # --reconfigure rewrites .env from the start-up value, so that read must see the `export` line too, or the mirror is lost.
    printf '%s\n' "${exported[@]:0:7}" "$saved" >"$work/.env"
    : >"$work/docker.log"
    (cd "$work" && env -u PIPESHUB_IMAGE -u PIPESHUB_IMAGE_CAPABILITIES PATH="$work/bin:$PATH" \
      DOCKER_LOG="$work/docker.log" bash ./install.sh --reconfigure --yes --print-env-only </dev/null >"$work/out.txt" 2>&1); rc=$?
    check_exact "--reconfigure over an exported repository exits 0 (${saved})" "$rc" "0"
    check "--reconfigure checks the exported repository (${saved})" "$(cat "$work/docker.log")" " registry.internal:5000/old/app:"
    check_exact "--reconfigure does not check the default repository (${saved})" "$(grep -c "${default_repo}:" "$work/docker.log")" "0"
    check_exact "the rewritten .env sources to the exported repository (${saved})" \
      "$(env -i bash -c 'set -a; . "$1"; printf %s "${PIPESHUB_IMAGE:-}"' _ "$work/.env" 2>/dev/null)" "registry.internal:5000/old/app"
  done
  # A line inside a quoted value is no assignment to `. .env`, Compose or env_assignments: never the repository.
  for mode in --reconfigure --upgrade; do
    printf '%s\n' "${exported[@]}" 'HAND_NOTE="first line' 'PIPESHUB_IMAGE=decoy.example/app' 'last line"' >"$work/.env"
    : >"$work/docker.log"
    args=(--upgrade --print-env-only); [[ "$mode" == --reconfigure ]] && args=(--reconfigure --yes --print-env-only)
    (cd "$work" && env -u PIPESHUB_IMAGE -u PIPESHUB_IMAGE_CAPABILITIES PATH="$work/bin:$PATH" \
      DOCKER_LOG="$work/docker.log" bash ./install.sh "${args[@]}" </dev/null >"$work/out.txt" 2>&1); rc=$?
    check_exact "$mode over a decoy line in a quoted value exits 0" "$rc" "0"
    check "$mode checks the saved repository, not the decoy" "$(cat "$work/docker.log")" " registry.internal:5000/old/app:"
    check_exact "$mode never checks the decoy" "$(grep -c 'decoy.example' "$work/docker.log")" "0"
    check_exact "after $mode .env sources to the saved repository" \
      "$(env -i bash -c 'set -a; . "$1"; printf %s "${PIPESHUB_IMAGE:-}"' _ "$work/.env" 2>/dev/null)" "registry.internal:5000/old/app"
  done
  # A repository built from another .env value is checked as `. .env` and Compose expand it.
  printf '%s\n' "${exported[@]:0:7}" "REGISTRY=registry.internal:5000" 'export PIPESHUB_IMAGE=${REGISTRY}/old/app' >"$work/.env"
  : >"$work/docker.log"
  (cd "$work" && env -u PIPESHUB_IMAGE -u PIPESHUB_IMAGE_CAPABILITIES PATH="$work/bin:$PATH" \
    DOCKER_LOG="$work/docker.log" bash ./install.sh --upgrade --print-env-only </dev/null >"$work/out.txt" 2>&1); rc=$?
  check_exact "--upgrade over a repository built from \${REGISTRY} exits 0" "$rc" "0"
  check "--upgrade checks the expanded repository" "$(cat "$work/docker.log")" " registry.internal:5000/old/app:0.6.0-slim "
  check_exact "--upgrade never checks the unexpanded name" "$(grep -cF '${REGISTRY}' "$work/docker.log")" "0"
  # --reconfigure cannot write that line back so that it means the same: it stops, pulling nothing, with .env as it was.
  cp "$work/.env" "$work/env.before"
  : >"$work/docker.log"
  (cd "$work" && env -u PIPESHUB_IMAGE -u PIPESHUB_IMAGE_CAPABILITIES PATH="$work/bin:$PATH" \
    DOCKER_LOG="$work/docker.log" bash ./install.sh --reconfigure --yes --print-env-only </dev/null >"$work/out.txt" 2>&1); rc=$?
  check_exact "--reconfigure over a repository built from \${REGISTRY} is refused" "$rc" "1"
  check "and names the key" "$(cat "$work/out.txt")" "PIPESHUB_IMAGE cannot be written to"
  check_exact "and pulls or starts nothing" "$(grep -cE ' (pull|up) ' "$work/docker.log")" "0"
  check_exact "and leaves .env as it was" "$(cmp -s "$work/.env" "$work/env.before" && echo same)" "same"
  # The saved repository is compared as `. .env` expands it, which is what Compose runs: that one given again, in its
  # expanded form, is no change; another one still is, and its save replaces the `export` line.
  image_lines() { grep -cE '^(export[[:space:]]+)?PIPESHUB_IMAGE=' "$work/.env"; }
  for saved in 'export PIPESHUB_IMAGE=${REGISTRY}/old/app' 'export PIPESHUB_IMAGE="${REGISTRY}/old/app"'; do
    reg_env=("${exported[@]:0:7}" "REGISTRY=registry.internal:5000" "$saved" "PIPESHUB_APP_PINNED=$old_pin")
    for args in "--upgrade --print-env-only" "--yes --print-env-only"; do
      printf '%s\n' "${reg_env[@]}" >"$work/.env"
      (cd "$work" && env -u PIPESHUB_IMAGE_CAPABILITIES PIPESHUB_IMAGE=registry.internal:5000/old/app PATH="$work/bin:$PATH" \
        DOCKER_LOG="$work/docker.log" bash ./install.sh $args </dev/null >"$work/out.txt" 2>&1); rc=$?
      check_exact "$args naming the expanded saved repository exits 0 (${saved})" "$rc" "0"
      check_exact "$args naming the expanded saved repository is no change (${saved})" "$(grep -c 'Image repository:' "$work/out.txt")" "0"
      check_exact "$args keeps the pin (${saved})" "$(grep '^PIPESHUB_APP_PINNED=' "$work/.env")" "PIPESHUB_APP_PINNED=$old_pin"
      check_exact "$args writes no second repository line (${saved})" "$(image_lines)" "1"
    done
    for flag in --disable-engines --enable-engines; do
      printf '%s\n' "${reg_env[@]}" >"$work/.env"
      (cd "$work" && env -u PIPESHUB_IMAGE_CAPABILITIES PIPESHUB_IMAGE=registry.internal:5000/old/app PATH="$work/bin:$PATH" \
        DOCKER_LOG="$work/docker.log" bash ./install.sh "$flag" </dev/null >"$work/out.txt" 2>&1)
      check_exact "$flag naming the expanded saved repository is not refused (${saved})" "$(grep -c 'Changing the app image' "$work/out.txt")" "0"
      printf '%s\n' "${reg_env[@]}" >"$work/.env"
      (cd "$work" && env -u PIPESHUB_IMAGE_CAPABILITIES PIPESHUB_IMAGE=registry.internal:5000/new/app PATH="$work/bin:$PATH" \
        DOCKER_LOG="$work/docker.log" bash ./install.sh "$flag" </dev/null >"$work/out.txt" 2>&1); rc=$?
      check_exact "$flag naming another repository over \${REGISTRY} is refused (${saved})" "$rc" "1"
      check "$flag over \${REGISTRY} names the way to change both (${saved})" "$(cat "$work/out.txt")" "Changing the app image (PIPESHUB_IMAGE) needs a run that starts the app"
    done
    printf '%s\n' "${reg_env[@]}" >"$work/.env"
    (cd "$work" && env -u PIPESHUB_IMAGE_CAPABILITIES PIPESHUB_IMAGE=registry.internal:5000/new/app PATH="$work/bin:$PATH" \
      DOCKER_LOG="$work/docker.log" bash ./install.sh --upgrade --print-env-only </dev/null >"$work/out.txt" 2>&1); rc=$?
    check_exact "--upgrade naming another repository over \${REGISTRY} exits 0 (${saved})" "$rc" "0"
    check "the change names the expanded repositories (${saved})" "$(cat "$work/out.txt")" "Image repository: registry.internal:5000/old/app -> registry.internal:5000/new/app"
    check_exact "and the pin is cleared (${saved})" "$(grep '^PIPESHUB_APP_PINNED=' "$work/.env")" "PIPESHUB_APP_PINNED="
    check_exact "and the export line is replaced, not joined by a second (${saved})" "$(image_lines):$(grep -E '^(export[[:space:]]+)?PIPESHUB_IMAGE=' "$work/.env")" \
      "1:PIPESHUB_IMAGE=registry.internal:5000/new/app"
  done
  # A line inside a quoted value is that value's text, whatever it looks like: a save leaves it, or .env no longer sources.
  sourced() { env -i bash -c 'set -a; . "$1" || exit 1; printf "%s|%s|%s" "${COMPOSE_PROJECT_NAME:-}" "${PIPESHUB_IMAGE:-}" "$HAND_NOTE"' _ "$work/.env" 2>/dev/null; }
  for closing in 'export COMPOSE_PROJECT_NAME=inside"' 'COMPOSE_PROJECT_NAME=inside"'; do
    printf '%s\n' "${exported[@]:0:7}" 'HAND_NOTE="first line' "$closing" >"$work/.env"
    (cd "$work" && env -u PIPESHUB_IMAGE -u PIPESHUB_IMAGE_CAPABILITIES PATH="$work/bin:$PATH" \
      DOCKER_LOG="$work/docker.log" bash ./install.sh --yes --print-env-only </dev/null >"$work/out.txt" 2>&1); rc=$?
    check_exact "a reuse over a quoted value ending in '${closing}' exits 0" "$rc" "0"
    check_exact "and .env still sources, the value intact (${closing})" "$(sourced)" "testproj||first line"$'\n'"${closing%\"}"
    check_exact "and the project name is written once (${closing})" "$(grep -c '^COMPOSE_PROJECT_NAME=testproj$' "$work/.env")" "1"
  done
  printf '%s\n' "${exported[@]:0:7}" "PIPESHUB_IMAGE=registry.internal:5000/old/app" 'HAND_NOTE="first line' 'export PIPESHUB_IMAGE=evil"' >"$work/.env"
  (cd "$work" && env -u PIPESHUB_IMAGE_CAPABILITIES PIPESHUB_IMAGE=registry.internal:5000/new/app PATH="$work/bin:$PATH" \
    DOCKER_LOG="$work/docker.log" bash ./install.sh --upgrade --print-env-only </dev/null >"$work/out.txt" 2>&1); rc=$?
  check_exact "--upgrade changing the repository beside a quoted value ending in 'export PIPESHUB_IMAGE=evil\"' exits 0" "$rc" "0"
  check_exact "and .env still sources, with the new repository and the value intact" "$(sourced)" "testproj|registry.internal:5000/new/app|first line"$'\nexport PIPESHUB_IMAGE=evil'
  check_exact "and the real repository line is the one replaced" "$(grep -c '^PIPESHUB_IMAGE=registry.internal:5000/new/app$' "$work/.env"):$(grep -c 'old/app' "$work/.env")" "1:0"
  check_exact "and the closing line is untouched" "$(grep -cx 'export PIPESHUB_IMAGE=evil"' "$work/.env")" "1"
  # A saved line whose quoted value runs over several lines is replaced whole, its later lines with it.
  printf '%s\n' "${exported[@]:0:7}" 'export PIPESHUB_IMAGE="registry.internal:5000/old/app' 'note"' "PIPESHUB_APP_PINNED=$old_pin" >"$work/.env"
  (cd "$work" && env -u PIPESHUB_IMAGE_CAPABILITIES PIPESHUB_IMAGE=registry.internal:5000/new/app PATH="$work/bin:$PATH" \
    DOCKER_LOG="$work/docker.log" bash ./install.sh --upgrade --print-env-only </dev/null >"$work/out.txt" 2>&1); rc=$?
  check_exact "--upgrade over a repository line quoted over two lines exits 0" "$rc" "0"
  check_exact "and .env still sources to the new repository" "$(sourced)" "testproj|registry.internal:5000/new/app|"
  check_exact "and holds one repository line, none of the old value left" \
    "$(grep -cE '^(export[[:space:]]+)?PIPESHUB_IMAGE=' "$work/.env"):$(grep -cx 'note"' "$work/.env")" "1:0"
  printf '%s\n' "${exported[@]:0:5}" "${exported[6]}" 'export COMPOSE_PROFILES="graph-neo4j' 'sandbox"' >"$work/.env"
  (cd "$work" && env -u PIPESHUB_IMAGE -u PIPESHUB_IMAGE_CAPABILITIES PATH="$work/bin:$PATH" \
    DOCKER_LOG="$work/docker.log" bash ./install.sh --yes --print-env-only </dev/null >"$work/out.txt" 2>&1); rc=$?
  check_exact "a reuse over profiles quoted over two lines exits 0" "$rc" "0"
  check_exact "and .env still sources" "$(env -i bash -c 'set -a; . "$1" && echo ok' _ "$work/.env" 2>/dev/null)" "ok"
  check_exact "and the profiles are written once, none of the old value left" \
    "$(grep -cE '^(export[[:space:]]+)?COMPOSE_PROFILES=' "$work/.env"):$(grep -cx 'sandbox"' "$work/.env")" "1:0"
  # A launch pins the new repository's digest after the old pin was queued to be cleared: the save must keep the new digest.
  (
    for fn in env_file_set env_assignments env_line_value persist_env_var image_ref_verify_mode pin_release_images persist_requested_image_source; do extract_fn "$fn" "$work/install.sh"; done >"$work/pin-fns.sh"
    . "$work/pin-fns.sh"
    image_verify_mode() { echo off; }; warn() { :; }
    pin_release_image() { printf '%s@sha256:%s' "$2" "$(printf 'd%.0s' {1..64})"; }
    ENV_FILE="$work/.env"; _APP_IMAGE="registry.internal:5000/new/app:0.6.0-slim"; _SANDBOX_IMAGE=""
    printf '%s\n' "PIPESHUB_IMAGE=registry.internal:5000/old/app" "PIPESHUB_APP_PINNED=registry.internal:5000/old/app@sha256:$(printf 'a%.0s' {1..64})" >"$ENV_FILE"
    _REQUESTED_SOURCE_VARS=("PIPESHUB_IMAGE=registry.internal:5000/new/app" PIPESHUB_APP_PINNED=)
    pin_release_images true false >/dev/null 2>&1
    persist_requested_image_source
  )
  check_exact "a launch that changes the repository saves the new digest" "$(grep '^PIPESHUB_APP_PINNED=' "$work/.env")" \
    "PIPESHUB_APP_PINNED=registry.internal:5000/new/app:0.6.0-slim@sha256:$(printf 'd%.0s' {1..64})"
  check_exact "and the new repository with it" "$(grep '^PIPESHUB_IMAGE=' "$work/.env")" "PIPESHUB_IMAGE=registry.internal:5000/new/app"
  # The command printed to start PipesHub, pasted into a shell, hands Compose an overrides path with a space as one file.
  printf 'services: {}\n' >"$work/my extra.yml"
  printf '%s\n' "IMAGE_TAG=0.6.0-slim" "SECRET_KEY=abcdefghijklmnopqrstuvwxyz0123456789" "DATA_STORE=neo4j" "NEO4J_PASSWORD=n" \
    "MONGO_PASSWORD=m" "COMPOSE_PROFILES=graph-neo4j" "COMPOSE_PROJECT_NAME=testproj" "PIPESHUB_COMPOSE_OVERRIDES='my extra.yml'" >"$work/.env"
  run_logged --upgrade --print-env-only; rc=$?
  check_exact "--upgrade with an overrides path holding a space exits 0" "$rc" "0"
  printed="$(grep -E '^ +docker compose .* up -d' "$work/out.txt" | sed -n 1p)"
  printf '#!/usr/bin/env bash\nprintf "%%s\\n" "$@" >"$DOCKER_LOG"\n' >"$work/bin/docker"
  (cd "$TMP_ROOT" && PATH="$work/bin:$PATH" DOCKER_LOG="$work/args.log" bash -c "$printed") \
    && pass "the printed start command runs" || fail "the printed start command runs: $printed"
  check_exact "it passes the overrides path as one argument" "$(grep -cFx 'my extra.yml' "$work/args.log" 2>/dev/null)" "1"
)

# --uninstall keeps the PostgreSQL volume unless --delete-postgres is given, also with --yes (checked with a recording docker).
(
  work="$TMP_ROOT/uninstall-pg"; mkdir -p "$work/bin"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/docker-compose.postgres-docstore.yml" "$work/"
  printf 'COMPOSE_PROJECT_NAME=testproj\nPIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-docstore.yml\nCOMPOSE_PROFILES=graph-neo4j,postgres,postgres-migrate\n' >"$work/.env"
  cat >"$work/bin/docker" <<'STUB'
#!/usr/bin/env bash
echo "docker $*" >>"$DOCKER_LOG"
case "$1 $2" in
  "volume ls") case "$*" in
      *name=*) echo testproj_postgres_data ;;
      *) for v in postgres_data pg_backup_repo pipeshub_data pipeshub_root_local redis_data qdrant_storage neo4j_data mongodb_data pipeshub_hf_cache; do echo "testproj_$v"; done ;;
    esac ;;
esac
exit 0
STUB
  chmod +x "$work/bin/docker"
  # run_uninstall <stdin text> <args...>: the text answers the prompts in order (printf %b, so \n separates answers)
  run_uninstall() { local input="$1"; shift; : >"$work/docker.log"; (cd "$work" && printf '%b' "$input" | PATH="$work/bin:$PATH" DOCKER_LOG="$work/docker.log" bash ./install.sh --uninstall "$@" >"$work/out.txt" 2>&1); }
  run_uninstall "" --yes
  log="$(cat "$work/docker.log")"
  check "--uninstall --yes does not run down -v" "$([[ "$log" != *"down -v"* ]] && echo no-down-v)" "no-down-v"
  removed() { sed -n 's/^docker volume rm testproj_//p' "$work/docker.log" | sort | tr '\n' ' '; }
  check_exact "--uninstall --yes removes only the volumes the database does not need" "$(removed)" "mongodb_data pipeshub_hf_cache "
  check "and names the ones it keeps" "$(cat "$work/out.txt")" "testproj_pipeshub_root_local, testproj_redis_data, testproj_qdrant_storage"
  check "--uninstall --yes keeps the PostgreSQL volume" "$([[ "$log" != *"volume rm testproj_postgres_data"* ]] && echo kept)" "kept"
  check "--uninstall --yes says how to delete it" "$(cat "$work/out.txt")" "--delete-postgres"
  cp "$COMPOSE_DIR/docker-compose.postgres-only.yml" "$work/"
  cp "$work/.env" "$work/.env.docstore"; sed -i.bak 's/postgres-docstore/postgres-only/' "$work/.env"
  run_uninstall "" --yes
  check_exact "with every store on PostgreSQL, the files and settings stay" "$(removed)" "mongodb_data neo4j_data pipeshub_hf_cache qdrant_storage "
  cp "$work/.env.docstore" "$work/.env"
  run_uninstall "" --yes --delete-postgres
  check "--uninstall --yes --delete-postgres removes everything with down -v" "$(cat "$work/docker.log")" "down -v --remove-orphans"
  # interactive: the first answer confirms the uninstall, the second answers the PostgreSQL question (asked unless --delete-postgres)
  run_uninstall "y\nn\n"
  check "an interactive uninstall asks about the PostgreSQL volume" "$(cat "$work/out.txt")" "Also delete the PostgreSQL data volume?"
  check "and keeps it when the answer is no" "$([[ "$(cat "$work/docker.log")" != *"down -v"* && "$(cat "$work/docker.log")" != *"volume rm testproj_postgres_data"* ]] && echo kept)" "kept"
  run_uninstall "y\ny\n"
  check "and deletes it with down -v when the answer is yes" "$(cat "$work/docker.log")" "down -v --remove-orphans"
  run_uninstall "y\n" --delete-postgres
  check "--delete-postgres skips the PostgreSQL question" "$([[ "$(cat "$work/out.txt")" != *"Also delete the PostgreSQL"* ]] && echo no-prompt)" "no-prompt"
  check "--delete-postgres deletes it without being asked" "$(cat "$work/docker.log")" "down -v --remove-orphans"
  # a failed volume lookup is not "no PostgreSQL volume": the uninstall stops with nothing changed, it never runs down -v
  sed -i.bak 's|^  "volume ls") |  "volume ls") [ -n "${LS_FAIL:-}" ] \&\& { echo "Cannot connect to the Docker daemon" >\&2; exit 1; }; |' "$work/bin/docker"
  : >"$work/docker.log"
  (cd "$work" && PATH="$work/bin:$PATH" DOCKER_LOG="$work/docker.log" LS_FAIL=1 bash ./install.sh --uninstall --yes >"$work/out.txt" 2>&1); code=$?
  log="$(cat "$work/docker.log")"
  check "a failed volume lookup aborts the uninstall" "$([[ $code -ne 0 ]] && echo aborted)" "aborted"
  check "and says nothing was changed" "$(cat "$work/out.txt")" "Nothing was changed"
  check "and never runs down or removes a volume" "$([[ "$log" != *" down "* && "$log" != *"volume rm"* ]] && echo untouched)" "untouched"
)

echo "== In-tree installer: image refresh policy (real function + guards) =="
# `docker compose up -d` reuses a cached :latest without re-checking the registry,
# so a host can run a weeks-old build forever. The installer refreshes the app
# image by default, with deliberate opt-outs. Exercise the real decision fn.
eval "$(extract_fn should_pull_image "$INNER_INSTALLER")"
check "prebuilt default refreshes the image" "$(should_pull_image false false '')" "true"
check "local build never pulls" "$(should_pull_image true false '')" "false"
check "--no-pull skips the refresh" "$(should_pull_image false true '')" "false"
check "PIPESHUB_NO_PULL=1 skips the refresh" "$(should_pull_image false false 1)" "false"
check "PIPESHUB_NO_PULL=true skips the refresh" "$(should_pull_image false false true)" "false"
check "PIPESHUB_NO_PULL=yes skips the refresh" "$(should_pull_image false false yes)" "false"
# Pinning a tag still refreshes (fetch that exact tag). should_pull_image has no
# tag argument, so assert the launch path builds _APP_IMAGE from IMAGE_TAG.
check "refresh target honours the pinned tag" "$inner" '_APP_IMAGE="${APP_IMAGE_REPO}:${IMAGE_TAG:-latest}"'

# Downstream builds: image repository and extra compose files.
check "app image repository defaults to pipeshubai/pipeshub-ai" "$inner" 'DEFAULT_APP_IMAGE_REPO="pipeshubai/pipeshub-ai"'
check "and PIPESHUB_IMAGE replaces the default" "$inner" 'APP_IMAGE_REPO="${PIPESHUB_IMAGE:-$DEFAULT_APP_IMAGE_REPO}"'
check "compose app image follows PIPESHUB_IMAGE" "$(cat "$REPO_ROOT/deployment/docker-compose/docker-compose.yml")" 'image: ${PIPESHUB_APP_PINNED:-${PIPESHUB_IMAGE:-pipeshubai/pipeshub-ai}:${IMAGE_TAG:-latest}}'
check "extra compose files are read from PIPESHUB_COMPOSE_OVERRIDES" "$inner" 'read -r -a overrides <<< "$PIPESHUB_COMPOSE_OVERRIDES"'
check "image and overrides are saved in .env" "$inner" 'printf '"'"'PIPESHUB_COMPOSE_OVERRIDES=%s\n'"'"' "$PIPESHUB_COMPOSE_OVERRIDES" >> "$_ENV_STAGE"'
check "later runs read the saved image" "$inner" 'PIPESHUB_IMAGE="${PIPESHUB_IMAGE:-$(_unquote "$(_saved_env_val PIPESHUB_IMAGE)")}"'
check "an extra env file may not repeat an installer key" "$inner" 'which the installer already writes'
if grep -Eq -- 'docker compose .*-f "\$COMPOSE_FILE"|^ *-f "\$COMPOSE_FILE" \\$' "$INNER_INSTALLER"; then
  fail "every compose call passes the override files too"
else
  pass "every compose call passes the override files too"
fi
# R25-OPS: the sandbox-mode choice once rebuilt the file list from docker-compose.yml alone, so every compose call
# after it dropped PIPESHUB_COMPOSE_OVERRIDES without a word.
if grep -Eq '(^|[^_A-Z])COMPOSE_FILES=\(-f "\$COMPOSE_FILE"' "$INNER_INSTALLER"; then
  fail "no later choice of compose files drops the overrides"
else
  pass "no later choice of compose files drops the overrides"
fi
(
  work="$TMP_ROOT/overrides-kept"; mkdir -p "$work"
  cp "$INNER_INSTALLER" "$COMPOSE_DIR/docker-compose.yml" "$work/"
  printf 'services: {}\n' >"$work/extra.yml"
  out="$(cd "$work" && PIPESHUB_DEPLOY_TYPE=slim PIPESHUB_IMAGE_SOURCE=prebuilt PIPESHUB_VERSION=0.7.0-slim \
    PIPESHUB_PROJECT=installer-test-overrides PIPESHUB_GVISOR=skip PIPESHUB_COMPOSE_OVERRIDES=extra.yml \
    bash ./install.sh --yes --print-env-only </dev/null 2>&1)"
  check "the printed compose command carries the override file" "$out" "-f extra.yml -p installer-test-overrides up -d"
)
# Launch-path guards.
check "refreshes app image via compose pull" "$inner" 'pull "${_PULL_SERVICES[@]}"'
check "sandbox image pulled only with the sandbox profile" "$inner" '[[ ",${COMPOSE_PROFILES:-}," == *",sandbox,"* ]] && _PULL_SERVICES+=(sandbox-image)'
check "--no-pull flag is parsed" "$inner" "FLAG_NO_PULL=true"
check "refresh decision uses the testable helper" "$inner" 'should_pull_image "$_USE_BUILD" "$FLAG_NO_PULL" "${PIPESHUB_NO_PULL:-}"'
# A pull failure must NOT abort when an image is already cached (flaky network).
check "pull failure tolerated when image cached" "$inner" "continuing with cached"
check "pull fallback inspects sandbox image" "$inner" 'docker image inspect "$_SANDBOX_IMAGE"'
check "air-gapped guidance present" "$inner" "air-gapped host, preload the image"
# Must not have reverted to a blanket pull of every service image on the hot path.
if [[ "$inner" == *"up -d --pull always"* ]]; then fail "must refresh only the app image, not force-pull all services"; else pass "does not force-pull all service images"; fi

echo "== In-tree installer: build info for a local build (real function) =="
# A built image has no git history, so --build reads the tag and the commit on
# the host and hands them to the Dockerfile as build args.
eval "$(extract_fn export_build_info "$INNER_INSTALLER")"
BI_REPO="$TMP_ROOT/build-info-repo"
mkdir -p "$BI_REPO"
(
  cd "$BI_REPO" && git init -q . \
    && git -c user.name=t -c user.email=t@t commit -q --allow-empty -m one \
    && git tag v1.2.3 \
    && git -c user.name=t -c user.email=t@t commit -q --allow-empty -m two
)
BI_HEAD="$(git -C "$BI_REPO" rev-parse HEAD)"
check "a commit after the release tag has no version" \
  "$(unset APP_VERSION GIT_COMMIT; export_build_info "$BI_REPO"; echo "[$APP_VERSION]")" "[]"
git -C "$BI_REPO" tag v1.2.4
check "version is the release tag on HEAD, without the v" \
  "$(unset APP_VERSION GIT_COMMIT; export_build_info "$BI_REPO"; echo "[$APP_VERSION]")" "[1.2.4]"
check "commit is the full HEAD SHA" \
  "$(unset APP_VERSION GIT_COMMIT; export_build_info "$BI_REPO"; echo "[$GIT_COMMIT]")" "[$BI_HEAD]"
check "values already in the environment win" \
  "$(APP_VERSION=9.9.9 GIT_COMMIT=abc; export_build_info "$BI_REPO"; echo "[$APP_VERSION $GIT_COMMIT]")" "[9.9.9 abc]"
check "a directory without git leaves version and commit empty" \
  "$(unset APP_VERSION GIT_COMMIT; export_build_info "$TMP_ROOT"; echo "[$APP_VERSION|$GIT_COMMIT]")" "[|]"
check "local build exports the build info before compose up" "$inner" 'export_build_info "$(cd "${SCRIPT_DIR}/../../" && pwd)"'
for f in docker-compose.yml docker-compose.build.neo4j.yml \
  integration/docker-compose.integration.arango.yml integration/docker-compose.integration.neo4j.yml \
  beta/docker-compose.build.neo4j.slim.yml beta/docker-compose.build.opensearch.neo4j.yml; do
  check "$f passes the build info as build args" "$(cat "$COMPOSE_DIR/$f")" 'GIT_COMMIT: ${GIT_COMMIT:-}'
done

echo "== In-tree installer: custom CA certificates (real functions + guards) =="
eval "$(extract_fn collect_ca_certs "$INNER_INSTALLER")"
eval "$(extract_fn parsing_in_file "$INNER_INSTALLER")"
eval "$(extract_fn stack_has_parsing "$INNER_INSTALLER")"
eval "$(extract_fn write_ca_compose_file "$INNER_INSTALLER")"
eval "$(extract_fn build_ca_bundle "$INNER_INSTALLER")"
eval "$(extract_fn ca_bundle_is_current "$INNER_INSTALLER")"
eval "$(extract_fn ensure_ca_bundle "$INNER_INSTALLER")"
eval "$(grep -E '^CA_BUNDLE_PY=' "$INNER_INSTALLER")"
(
  error() { :; }
  # The structural checks below use placeholder certificates; parsing is tested apart.
  pem_certs_parse() { return 0; }
  d="$TMP_ROOT/ca"; mkdir -p "$d"
  printf -- '-----BEGIN PRIVATE KEY-----\nsecret\n-----END PRIVATE KEY-----\r\n-----BEGIN CERTIFICATE-----\r\nROOT\r\n-----END CERTIFICATE-----\r\n' >"$d/root.pem"
  printf -- '-----BEGIN CERTIFICATE-----\nINTER\n-----END CERTIFICATE-----\n' >"$d/inter.pem"
  printf 'not a certificate' >"$d/junk.txt"

  if collect_ca_certs "$d/out.pem" "$d/root.pem" "$d/inter.pem"; then pass "collects PEM certificates"; else fail "collects PEM certificates"; fi
  out="$(cat "$d/out.pem")"
  check "keeps every certificate" "$out" $'-----BEGIN CERTIFICATE-----\nROOT\n-----END CERTIFICATE-----\n-----BEGIN CERTIFICATE-----\nINTER'
  if [[ "$out" == *PRIVATE* || "$out" == *secret* ]]; then fail "drops a private key sharing the file"; else pass "drops a private key sharing the file"; fi
  if [[ "$out" == *$'\r'* ]]; then fail "strips Windows line endings"; else pass "strips Windows line endings"; fi
  if collect_ca_certs "$d/out2.pem" "$d/root.pem" "$d/missing.pem"; then fail "rejects a missing file"; else pass "rejects a missing file"; fi
  if collect_ca_certs "$d/out3.pem" "$d/junk.txt"; then fail "rejects a file that is not a certificate"; else pass "rejects a file that is not a certificate"; fi

  if command -v openssl >/dev/null 2>&1 && openssl req -x509 -newkey rsa:2048 -nodes -subj /CN=test-ca -days 1 \
      -keyout "$d/k.pem" -outform der -out "$d/ca.der" >/dev/null 2>&1; then
    if collect_ca_certs "$d/out4.pem" "$d/ca.der"; then pass "converts a DER certificate"; else fail "converts a DER certificate"; fi
    check "DER certificate is written as PEM" "$(cat "$d/out4.pem")" "-----BEGIN CERTIFICATE-----"
  fi

  CA_DIR="$d"
  printf 'first CA\n' >"$d/custom-ca.pem"
  write_ca_compose_file "$d/compose.ca.yml"
  first="$(grep -F 'com.pipeshub.ca-checksum=' "$d/compose.ca.yml")"
  printf 'second CA\n' >"$d/custom-ca.pem"
  write_ca_compose_file "$d/compose.ca.yml"
  second="$(grep -F 'com.pipeshub.ca-checksum=' "$d/compose.ca.yml")"
  [[ -n "$first" && "$first" != "$second" ]] && pass "a changed CA changes the container config" \
    || fail "a changed CA changes the container config"
  compose="$(cat "$d/compose.ca.yml")"
  check "compose sets SSL_CERT_FILE to the bundle" "$compose" "SSL_CERT_FILE=/etc/pipeshub/certs/ca-bundle.pem"
  check "compose sets REQUESTS_CA_BUNDLE to the bundle" "$compose" "REQUESTS_CA_BUNDLE=/etc/pipeshub/certs/ca-bundle.pem"
  check "compose names the CA file for the application" "$compose" "PIPESHUB_CA_CERT_FILE=/etc/pipeshub/certs/custom-ca.pem"
  check "compose gives Node only the extra CAs" "$compose" "NODE_EXTRA_CA_CERTS=/etc/pipeshub/certs/custom-ca.pem"
  check "compose mounts the certs read-only" "$compose" "./certs:/etc/pipeshub/certs:ro"
  [[ "$compose" == *$'\n  parsing:'* ]] && fail "compose names no parsing service without one" \
    || pass "compose names no parsing service without one"

  printf 'services:\n    pipeshub-ai:\n        image: x\n    parsing:\n        image: x\n' >"$d/wide.yml"
  BASE_COMPOSE_FILES=(-f "$d/wide.yml")
  stack_has_parsing && pass "a parsing service is found at any indentation" \
    || fail "a parsing service is found at any indentation"
  printf 'services:\n  pipeshub-ai:\n    networks:\n      parsing:\nnetworks:\n  parsing:\n' >"$d/net.yml"
  BASE_COMPOSE_FILES=(-f "$d/net.yml")
  stack_has_parsing && fail "a network named parsing is not the parsing service" \
    || pass "a network named parsing is not the parsing service"
  for yaml in 'services: &all\n  parsing:\n    image: x\n' '"services":\n  parsing :\n    image: x\n' \
    'services :\n  parsing:\n    image: x\n' '\357\273\277services:\n  parsing:\n    image: x\n'; do
    printf "$yaml" >"$d/spelling.yml"
    BASE_COMPOSE_FILES=(-f "$d/spelling.yml")
    stack_has_parsing && pass "a parsing service is found in: ${yaml%%\\n*}" || fail "a parsing service is found in: ${yaml%%\\n*}"
  done
  # The files this run hands Compose decide, a saved COMPOSE_FILE list included.
  # shellcheck disable=SC2034  # read by stack_has_parsing
  COMPOSE_FILES=(-f "$d/wide.yml")
  stack_has_parsing && pass "a parsing service from the files of this run is found" \
    || fail "a parsing service from the files of this run is found"
  unset COMPOSE_FILES
  eval "$(extract_fn warn_if_parsing_only_in_compose_file "$INNER_INSTALLER")"
  warn() { echo "WARN: $*"; }
  # shellcheck disable=SC2034  # read by warn_if_parsing_only_in_compose_file
  BASE_COMPOSE_FILES=(-f "$d/net.yml") SAVED_COMPOSE_FILE="$d/net.yml:$d/wide.yml"
  check "parsing named only in COMPOSE_FILE is pointed out" "$(warn_if_parsing_only_in_compose_file)" "PIPESHUB_COMPOSE_OVERRIDES"
  BASE_COMPOSE_FILES=(-f "$d/wide.yml")
  check_exact "parsing the installer runs needs no warning" "$(warn_if_parsing_only_in_compose_file)" ""
  printf 'services: {parsing: {image: x}}\n' >"$d/flow.yml"
  BASE_COMPOSE_FILES=(-f "$d/flow.yml") SAVED_COMPOSE_FILE=""
  check "a file that cannot be judged is pointed out" "$(warn_if_parsing_only_in_compose_file)" "Cannot tell whether ${d}/flow.yml"
  for yaml in 'include:\n  - other.yml\nservices:\n  app:\n    image: x\n' \
    'services:\n  ? parsing\n  : {image: x}\n' \
    'x-a: &a\n  parsing:\n    image: x\nservices:\n  <<: *a\n' \
    'x-a: &a\n  services:\n    parsing:\n      image: x\n<<: *a\n'; do
    # shellcheck disable=SC2059  # the YAML carries its own line breaks
    printf "$yaml" >"$d/indirect.yml"
    status=0; parsing_in_file "$d/indirect.yml" || status=$?
    check_exact "parsing cannot be ruled out in: ${yaml//\\n/ }" "$status" "2"
  done
  printf 'services:\n  app:\n    <<: *hardened\n    image: x\n' >"$d/merge.yml"
  status=0; parsing_in_file "$d/merge.yml" || status=$?
  check_exact "a merge key inside a service is no reason to warn" "$status" "1"
  unset BASE_COMPOSE_FILES COMPOSE_FILES SAVED_COMPOSE_FILE
  BASE_COMPOSE_FILES=(-f "$COMPOSE_DIR/docker-compose.yml" -f "$COMPOSE_DIR/docker-compose.parsing.yml")
  write_ca_compose_file "$d/compose.ca.yml"
  parsing="$(sed -n '/^  parsing:$/,$p' "$d/compose.ca.yml")"
  check "the parsing service gets the bundle too" "$parsing" "SSL_CERT_FILE=/etc/pipeshub/certs/ca-bundle.pem"
  check "the parsing service gets the certs mounted" "$parsing" "./certs:/etc/pipeshub/certs:ro"
  unset BASE_COMPOSE_FILES

  cp "$d/out.pem" "$d/custom-ca.pem"
  # The image prints its public CAs, then the custom ones it was handed on stdin.
  docker() { printf -- '-----BEGIN CERTIFICATE-----\nPUBLIC\n-----END CERTIFICATE-----\n\n'; cat; }
  if build_ca_bundle img "$d"; then pass "builds the bundle from the image"; else fail "builds the bundle from the image"; fi
  bundle="$(cat "$d/ca-bundle.pem")"
  check "bundle keeps the public CAs" "$bundle" "PUBLIC"
  check "bundle adds the custom CAs" "$bundle" "INTER"
  docker() { return 1; }
  if build_ca_bundle img "$d"; then fail "reports an image it cannot read"; else pass "reports an image it cannot read"; fi
  check "a failed rebuild keeps the previous bundle" "$(cat "$d/ca-bundle.pem")" "PUBLIC"
  [[ -e "$d/ca-bundle.pem.tmp" ]] && fail "a failed rebuild leaves no temp file" || pass "a failed rebuild leaves no temp file"

  info() { :; }; success() { :; }; warn() { :; }
  die() { echo "DIE: $*"; exit 1; }
  # shellcheck disable=SC2034  # read by the ensure_ca_bundle extracted above
  CA_COMPOSE_FILE="$d/compose.ca.yml" CA_DIR="$d"
  if ca_bundle_is_current "$d"; then pass "a bundle built from the custom CAs is current"; else fail "a bundle built from the custom CAs is current"; fi
  if (ensure_ca_bundle img >/dev/null); then pass "an unreadable image keeps a current bundle"; else fail "an unreadable image keeps a current bundle"; fi
  printf -- '-----BEGIN CERTIFICATE-----\nNEWCA\n-----END CERTIFICATE-----\n' >"$d/custom-ca.pem"
  if ca_bundle_is_current "$d"; then fail "changed custom CAs make the bundle stale"; else pass "changed custom CAs make the bundle stale"; fi
  stale="$(ensure_ca_bundle img)" && fail "a stale bundle is not used for changed CAs" || pass "a stale bundle is not used for changed CAs"
  check "a stale bundle says why it stopped" "$stale" "previous ones"
  # Dropping the first of two CAs leaves a file the old bundle still ends with.
  printf -- '-----BEGIN CERTIFICATE-----\nCA1\n-----END CERTIFICATE-----\n-----BEGIN CERTIFICATE-----\nCA2\n-----END CERTIFICATE-----\n' >"$d/custom-ca.pem"
  docker() { printf 'PUBLIC\n\n'; cat; }
  build_ca_bundle img "$d" || fail "builds the bundle from two CAs"
  printf -- '-----BEGIN CERTIFICATE-----\nCA2\n-----END CERTIFICATE-----\n' >"$d/custom-ca.pem"
  if ca_bundle_is_current "$d"; then fail "dropping a CA makes the bundle stale"; else pass "dropping a CA makes the bundle stale"; fi
  docker() { return 1; }
  stale="$(ensure_ca_bundle img)" && fail "a bundle that still trusts a dropped CA is not kept" || pass "a bundle that still trusts a dropped CA is not kept"
  # The run above failed, but the override already names the new CAs: a manual `up` since then would have the
  # label of the new CAs on a container that loaded the old bundle, so the label must follow the bundle too.
  docker() { printf 'PUBLIC\n\n'; cat; }
  label() { grep -F 'com.pipeshub.ca-checksum=' "$CA_COMPOSE_FILE"; }
  write_ca_compose_file "$CA_COMPOSE_FILE"; before="$(label)"
  ensure_ca_bundle img >/dev/null; after="$(label)"
  [[ -n "$after" && "$before" != "$after" ]] && pass "a rebuilt bundle changes the container config, also on a retry" \
    || fail "a rebuilt bundle changes the container config, also on a retry"
  ensure_ca_bundle img >/dev/null; write_ca_compose_file "$CA_COMPOSE_FILE"
  [[ "$(label)" == "$after" ]] && pass "the same CAs and bundle leave the container config alone" \
    || fail "the same CAs and bundle leave the container config alone"

  eval "$(extract_fn engines_compose_files "$INNER_INSTALLER")"
  e="$d/engines"; mkdir -p "$e"; cd "$e" || exit 1
  : >docker-compose.yml; : >docker-compose.ca.yml
  # shellcheck disable=SC2034  # read by engines_compose_files
  BASE_COMPOSE_FILES=(-f docker-compose.yml) CA_COMPOSE_FILE="$e/docker-compose.ca.yml" SAVED_COMPOSE_FILE=docker-compose.yml
  engines_compose_files
  check "an engine restart keeps the CA override with COMPOSE_FILE set" "${COMPOSE_FILES[*]}" "-f $e/docker-compose.ca.yml"
  printf 'services:\n  parsing:\n    image: x\n' >parsing.yml
  # shellcheck disable=SC2034  # read by engines_compose_files
  SAVED_COMPOSE_FILE=docker-compose.yml:parsing.yml
  engines_compose_files
  check "an engine step with parsing in COMPOSE_FILE gives it the CAs" "$(cat "$CA_COMPOSE_FILE")" $'\n  parsing:'
  # shellcheck disable=SC2034  # read by engines_compose_files
  SAVED_COMPOSE_FILE=docker-compose.yml:docker-compose.ca.yml
  engines_compose_files
  [[ "${COMPOSE_FILES[*]}" == "-f docker-compose.yml -f docker-compose.ca.yml" ]] \
    && pass "a CA override already in COMPOSE_FILE is not added twice" || fail "a CA override already in COMPOSE_FILE is not added twice (${COMPOSE_FILES[*]})"
)

if command -v openssl >/dev/null 2>&1; then
  echo "== In-tree installer: --ca-cert is refused with the engine steps on an existing install =="
  (
    work="$TMP_ROOT/ca-engines"; mkdir -p "$work/bin"
    cp "$INNER_INSTALLER" "$work/install.sh"
    [[ -f "$COMPOSE_DIR/docker-compose.yml" ]] && cp "$COMPOSE_DIR/docker-compose.yml" "$work/"
    printf 'IMAGE_TAG=0.6.0-slim\nSECRET_KEY=x\nMONGO_PASSWORD=y\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\n' >"$work/.env"
    openssl req -x509 -newkey rsa:2048 -nodes -subj /CN=engines-ca -days 1 -keyout "$work/k.pem" -out "$work/ca.pem" >/dev/null 2>&1
    printf '%s\n' '#!/bin/sh' 'exit 0' >"$work/bin/docker"; chmod +x "$work/bin/docker"
    # Perl for the time limit: macOS has no timeout(1).
    for flag in --enable-engines --disable-engines; do
      out="$(cd "$work" && PATH="$work/bin:$PATH" perl -e 'alarm shift; exec @ARGV' 120 bash ./install.sh "$flag" --ca-cert ./ca.pem </dev/null 2>&1 | sed $'s/\x1b\\[[0-9;]*m//g')" || true
      check "$flag with --ca-cert says to run them separately" "$out" "run --enable-engines / --disable-engines separately"
      [[ -e "$work/docker-compose.ca.yml" || -e "$work/certs" ]] && fail "$flag with --ca-cert writes no CA settings" \
        || pass "$flag with --ca-cert writes no CA settings"
      rm -rf "$work/docker-compose.ca.yml" "$work/certs"
    done
  )
fi

if command -v openssl >/dev/null 2>&1; then
  eval "$(extract_fn pem_certs_parse "$INNER_INSTALLER")"
  (
    d="$TMP_ROOT/ca-parse"; mkdir -p "$d"
    openssl req -x509 -newkey rsa:2048 -nodes -subj /CN=parse-ca -days 1 -keyout "$d/k.pem" -out "$d/real.pem" >/dev/null 2>&1
    printf -- '-----BEGIN CERTIFICATE-----\nROOT\n-----END CERTIFICATE-----\n' >"$d/fake.pem"
    cat "$d/real.pem" "$d/fake.pem" >"$d/mixed.pem"
    if pem_certs_parse "$d/real.pem"; then pass "a real PEM certificate parses"; else fail "a real PEM certificate parses"; fi
    if pem_certs_parse "$d/fake.pem"; then fail "a CERTIFICATE block with junk inside is refused"; else pass "a CERTIFICATE block with junk inside is refused"; fi
    if pem_certs_parse "$d/mixed.pem"; then fail "one bad block among good ones is refused"; else pass "one bad block among good ones is refused"; fi
  )
fi
check "--ca-cert flag is parsed" "$inner" 'CLI_CA_CERTS+=("$2")'
check "--remove-ca-certs flag is parsed" "$inner" "FLAG_REMOVE_CA_CERTS=true"
check "CA compose file is included while it exists" "$inner" 'COMPOSE_FILES+=(-f "$CA_COMPOSE_FILE")'
# Compose recreates a service once, for its changed label; a forced recreate after `up` would stop it while it starts.
forced="$(grep -c -- 'up -d --force-recreate --no-deps pipeshub-ai; then' <<<"$inner")"
[[ "$forced" == 1 && "$inner" != *_CA_CHANGED* ]] && pass "only rotated signing secrets force a recreate" \
  || fail "only rotated signing secrets force a recreate (${forced})"
# What the check does under each mode: image_signature_test.sh.
check "a start that keeps its images checks the app's signature" "$inner" $'    _verify_mode="$(image_verify_mode "${PIPESHUB_IMAGE_VERIFY:-}")"\n    check_kept_image app "$_app_pin_before" "${_APP_PULLED:-false}"\n'
check "bundle is built after the signature check, before the prebuilt start" "$inner" $'"$_SANDBOX_PULLED"\n    if runs_migration_job && { $_PG_PULLED || [[ "$_verify_mode" == require ]] || pg_image_was_refused; }; then\n      _migrate_pin="$(check_pg_images "$_verify_mode" true)" || exit 1\n      _REQUESTED_SOURCE_VARS+=("PIPESHUB_MIGRATE_PINNED=$_migrate_pin")\n      export_requested_image_source\n    fi\n  fi\n  # After the signature check, so the bundle is never cut from an image that failed it.\n  ensure_ca_bundle "${PIPESHUB_APP_PINNED:-$_APP_IMAGE}"\n  # After the images are verified'
(
  # The installer's own call, run with and without a pin.
  call="$TMP_ROOT/ca-bundle-call.sh"
  sed -n '/^  # After the signature check, so the bundle is never cut/{n;p;}' "$INNER_INSTALLER" >"$call"
  ensure_ca_bundle() { printf '%s' "$1"; }
  # shellcheck disable=SC2034  # read by the call
  _APP_IMAGE=registry.example/app:slim
  # shellcheck disable=SC1090
  check_exact "the bundle is cut from the digest the installer pinned" \
    "$(PIPESHUB_APP_PINNED=registry.example/app:slim@sha256:0a0a; . "$call")" "registry.example/app:slim@sha256:0a0a"
  # shellcheck disable=SC1090
  check_exact "and from the tag when the image has no digest" "$(PIPESHUB_APP_PINNED=""; . "$call")" "registry.example/app:slim"
)
check "a local build builds the image and the bundle before anything starts" "$inner" $'if [[ "$SANDBOX_PLAN" == "migrate" || -f "$CA_COMPOSE_FILE" ]]; then\n    docker compose "${_PROGRESS[@]}" "${COMPOSE_FILES[@]}" -p "$PROJECT_NAME" --env-file "$ENV_FILE" build pipeshub-ai \\\n      || die "Fix the build error above and re-run install.sh."\n    ensure_ca_bundle "$_APP_IMAGE"\n  fi'
check "--remove-ca-certs drops only the override before the restart" "$inner" $'elif $FLAG_REMOVE_CA_CERTS; then\n    # The running app still has the certificates mounted; they are deleted once\n    # it has been recreated without the override (remove_ca_files).\n    rm -f "$CA_COMPOSE_FILE"\n    success'
check "the mounted certificates go once the app is back without them" "$inner" $'fi\nif $FLAG_REMOVE_CA_CERTS; then\n  remove_ca_files\nfi\nrecord_qdrant_storage_version\n\n# ==============================================================================\n# 16. HEALTH WAIT'
check "--print-env-only says the bundle command comes before up" "$inner" 'Run the CA bundle command before'
check "--print-env-only builds the bundle only from an image on this host" "$inner" $'if docker image inspect "$_ca_image" >/dev/null 2>&1; then\n      ensure_ca_bundle "$_ca_image"'
check "--print-env-only prints the bundle step when the image is absent" "$inner" 'printf "\n  ${BOLD}%s${RESET}\n\n" "$_ca_bundle_step"'
# Every compose call must carry the CA override, or the app starts without the CA.
if grep -nE 'docker compose .*-f "\$COMPOSE_FILE"|^\s+-f "\$COMPOSE_FILE" \\' "$INNER_INSTALLER" >/dev/null; then
  fail "every compose call uses COMPOSE_FILES"
else
  pass "every compose call uses COMPOSE_FILES"
fi

echo "== In-tree installer: compose progress mode (real function) =="
# Mapping must be tied to the TTY flag. Grepping for both "tty" and "plain"
# in the script stays green if the branches are swapped.
eval "$(extract_fn resolve_compose_progress "$INNER_INSTALLER")"
check "tty terminal gets in-place progress" "$(resolve_compose_progress true)" "tty"
check "captured stdout gets append-only progress" "$(resolve_compose_progress false)" "plain"
check "unknown TTY flag defaults to plain" "$(resolve_compose_progress '')" "plain"
if [[ "$(grep -Fc '_is_tty=false; [[ -t 1 ]] && _is_tty=true' "$INNER_INSTALLER")" -eq 1 ]]; then
  pass "TTY flag assigned once"
else
  fail "TTY flag assigned once"
fi

echo "== In-tree installer: container outbound connectivity (warn-only) =="
check "defines outbound probe helper" "$inner" "container_has_outbound_internet()"
check "defines docker iptables hint" "$inner" "docker_iptables_disabled()"
check "warn helper present" "$inner" "warn_container_outbound_connectivity"
check "warn mentions air-gapped/local models" "$inner" "air-gapped installs are supported"
check "warn mentions iptables false" "$inner" 'iptables\": false'
check "warn links outbound docs" "$inner" "container-outbound-connectivity"
if [[ "$inner" == *"warn_container_outbound_connectivity"* ]] && ! [[ "$inner" == *"warn_container_outbound_connectivity || die"* ]]; then
  pass "outbound check does not hard-fail install"
else
  fail "outbound check does not hard-fail install"
fi
if [[ "$inner" == *"docker exec pipeshub-ai"* ]]; then
  fail "must not docker exec a pinned container name"
else
  pass "does not docker exec a pinned container name"
fi

echo "== In-tree installer: Compose project name helpers (real functions) =="
eval "$(extract_fn env_assignments "$INNER_INSTALLER")"; eval "$(extract_fn get_existing_val "$INNER_INSTALLER")"
eval "$(extract_fn _unquote "$INNER_INSTALLER")"; eval "$(extract_fn env_unquoted "$INNER_INSTALLER")"
eval "$(extract_fn resolve_project_name "$INNER_INSTALLER")"
eval "$(extract_fn valid_compose_project_name "$INNER_INSTALLER")"
eval "$(extract_fn sanitize_compose_project_name "$INNER_INSTALLER")"
eval "$(extract_fn suggest_separate_project_name "$INNER_INSTALLER")"

valid_compose_project_name "pipeshub-2" && pass "accepts pipeshub-2" || fail "accepts pipeshub-2"
valid_compose_project_name "ab_c" && pass "accepts underscore" || fail "accepts underscore"
if valid_compose_project_name "-bad"; then fail "rejects leading hyphen"; else pass "rejects leading hyphen"; fi
if valid_compose_project_name "BadName"; then fail "rejects uppercase"; else pass "rejects uppercase"; fi
check "sanitizes mixed case directory" "$(sanitize_compose_project_name "My Repo!")" "my-repo"
check "sanitizes leading underscore" "$(sanitize_compose_project_name "_work")" "work"
check "sanitizes leading hyphen" "$(sanitize_compose_project_name "-lead")" "lead"
if valid_compose_project_name "_work"; then fail "raw _work is invalid"; else pass "raw _work is invalid"; fi

(
  unset PIPESHUB_PROJECT
  ENV_FILE="/no/such/.env"
  DEFAULT_PROJECT="pipeshub-ai"
  check "resolve defaults to pipeshub-ai" "$(resolve_project_name)" "pipeshub-ai"
)
(
  PIPESHUB_PROJECT="my-copy"
  ENV_FILE="$TMP_ROOT/env_proj"
  printf 'COMPOSE_PROJECT_NAME=from-env\n' >"$ENV_FILE"
  DEFAULT_PROJECT="pipeshub-ai"
  check "PIPESHUB_PROJECT wins over .env" "$(resolve_project_name)" "my-copy"
)
(
  unset PIPESHUB_PROJECT
  ENV_FILE="$TMP_ROOT/env_proj2"
  printf 'COMPOSE_PROJECT_NAME=from-env\n' >"$ENV_FILE"
  DEFAULT_PROJECT="pipeshub-ai"
  check "COMPOSE_PROJECT_NAME from .env" "$(resolve_project_name)" "from-env"
)
(
  DEFAULT_PROJECT="pipeshub-ai"
  SCRIPT_DIR="/tmp/pipeshub-pr2634"
  check "suggests directory basename" "$(suggest_separate_project_name)" "pipeshub-pr2634"
)
(
  DEFAULT_PROJECT="pipeshub-ai"
  SCRIPT_DIR="/tmp/docker-compose"
  check "docker-compose dir falls back to pipeshub-2" "$(suggest_separate_project_name)" "pipeshub-2"
)
(
  repo="$TMP_ROOT/my-repo"
  mkdir -p "$repo/deployment/docker-compose"
  touch "$repo/Dockerfile"
  DEFAULT_PROJECT="pipeshub-ai"
  SCRIPT_DIR="$repo/deployment/docker-compose"
  check "suggests repo root when run from compose dir" "$(suggest_separate_project_name)" "my-repo"
)

echo "== In-tree installer: success-banner directories (real function) =="
eval "$(extract_fn resolve_banner_dirs "$INNER_INSTALLER")"
(
  set -euo pipefail
  repo="$TMP_ROOT/banner-clone"
  mkdir -p "$repo/deployment/docker-compose"
  touch "$repo/Dockerfile"
  cp "$ROOT_INSTALLER" "$repo/install.sh"
  SCRIPT_DIR="$(cd "$repo/deployment/docker-compose" && pwd)"
  resolve_banner_dirs
  check "clone commands use repo root" "$BANNER_CLI_DIR" "$(cd "$repo" && pwd)"
  if $BANNER_IN_CLONE; then pass "clone is detected"; else fail "clone is detected"; fi
)
(
  set -euo pipefail
  stand="$TMP_ROOT/banner-stand/pipeshub"
  mkdir -p "$stand"
  SCRIPT_DIR="$(cd "$stand" && pwd)"
  resolve_banner_dirs
  check "plain standalone stays in SCRIPT_DIR" "$BANNER_CLI_DIR" "$SCRIPT_DIR"
  if $BANNER_IN_CLONE; then fail "plain standalone is not a clone"; else pass "plain standalone is not a clone"; fi
)
(
  set -euo pipefail
  repo="$TMP_ROOT/banner-nested"
  mkdir -p "$repo/deployment/docker-compose" "$repo/deployment/pipeshub"
  touch "$repo/Dockerfile"
  cp "$ROOT_INSTALLER" "$repo/install.sh"
  SCRIPT_DIR="$(cd "$repo/deployment/pipeshub" && pwd)"
  resolve_banner_dirs
  check "standalone nested in a clone stays SCRIPT_DIR" "$BANNER_CLI_DIR" "$SCRIPT_DIR"
  if $BANNER_IN_CLONE; then fail "nested standalone is not a clone"; else pass "nested standalone is not a clone"; fi
)
(
  set -euo pipefail
  svc="$TMP_ROOT/myservice"
  mkdir -p "$svc/deploy/pipeshub"
  touch "$svc/Dockerfile" "$svc/install.sh"
  SCRIPT_DIR="$(cd "$svc/deploy/pipeshub" && pwd)"
  resolve_banner_dirs
  printf 'survived\n' >"$TMP_ROOT/banner-landmine"
  check "false clone guess stays SCRIPT_DIR" "$BANNER_CLI_DIR" "$SCRIPT_DIR"
  if $BANNER_IN_CLONE; then fail "user Dockerfile is not a pipeshub clone"; else pass "user Dockerfile is not a pipeshub clone"; fi
)
if [[ -f "$TMP_ROOT/banner-landmine" ]]; then
  pass "missing compose dir does not abort under set -e"
else
  fail "missing compose dir does not abort under set -e"
fi
(
  set -euo pipefail
  other="$TMP_ROOT/other-app"
  mkdir -p "$other/deployment/docker-compose"
  touch "$other/Dockerfile"
  printf '%s\n' '#!/bin/sh' 'echo my-app' >"$other/install.sh"
  SCRIPT_DIR="$(cd "$other/deployment/docker-compose" && pwd)"
  resolve_banner_dirs
  check "unrelated compose-layout app stays SCRIPT_DIR" "$BANNER_CLI_DIR" "$SCRIPT_DIR"
  if $BANNER_IN_CLONE; then fail "unrelated root install.sh is not a pipeshub clone"; else pass "unrelated root install.sh is not a pipeshub clone"; fi
)

eval "$(extract_fn project_has_pinned_container_names "$INNER_INSTALLER")"
(
  PROJECT_NAME="pipeshub-ai"
  docker() { printf '%s\n' "pipeshub-ai" "mongodb"; }
  if project_has_pinned_container_names; then pass "detects pinned container names"; else fail "detects pinned container names"; fi
)
(
  PROJECT_NAME="pipeshub-ai"
  docker() { printf '%s\n' "pipeshub-ai-pipeshub-ai-1" "pipeshub-ai-mongodb-1"; }
  if project_has_pinned_container_names; then fail "ignores Compose default names"; else pass "ignores Compose default names"; fi
)
(
  PROJECT_NAME="pipeshub-ai"
  docker() { :; }
  if project_has_pinned_container_names; then fail "silent when no containers"; else pass "silent when no containers"; fi
)

echo
echo "== In-tree installer: --upgrade honours --version / PIPESHUB_VERSION =="
(
  # --version is parsed at the top of install.sh but is only consumed inside the
  # configuration wizard, which --upgrade skips. Without apply_requested_tag,
  # `--upgrade --version X` re-reads the old IMAGE_TAG from .env and restarts the
  # version the user was trying to leave, exiting 0 with no warning.
  work="$TMP_ROOT/upgrade-version"; mkdir -p "$work"
  cp "$INNER_INSTALLER" "$work/install.sh"
  [[ -f "$COMPOSE_DIR/docker-compose.yml" ]] && cp "$COMPOSE_DIR/docker-compose.yml" "$work/"
  # A stub docker: the host's real one may run a PipesHub stack, which stops the installer at its "existing deployment"
  # prompt (and hangs it when stdin is open). The stub has no image labels, so this release's capabilities are given.
  nodocker="$work/nodocker"; mkdir -p "$nodocker"
  printf '#!/bin/sh\n[ "$1" = volume ] && exit 1\nexit 0\n' >"$nodocker/docker"; chmod +x "$nodocker/docker"
  export PIPESHUB_IMAGE_CAPABILITIES="sandbox-broker,secret-key-file,agent-harness"

  seed_env() {
    printf 'IMAGE_TAG=%s\nSECRET_KEY=do-not-touch\nMONGO_PASSWORD=keep-me\nAPP_PORT=3000\nPROJECT_NAME=testproj\n' \
      "$1" >"$work/.env"
  }

  # Seed a .env whose SANDBOX_DOCKER_IMAGE is set; $2 is the value to write.
  seed_env_with_sandbox() {
    seed_env "$1"
    printf 'SANDBOX_DOCKER_IMAGE=%s\n' "$2" >>"$work/.env"
  }

  # --print-env-only must exit 0. Without this an installer that prints the
  # right summary and then dies would still satisfy the output assertions.
  run_installer() { # run_installer <desc> [VAR=val ...] -- <installer args...>
    local desc="$1"; shift
    local -a envs=() args=()
    while [[ $# -gt 0 ]]; do
      [[ "$1" == "--" ]] && { shift; args=("$@"); break; }
      envs+=("$1"); shift
    done
    local status=0
    out="$(cd "$work" && env ${envs[@]+"${envs[@]}"} PATH="$nodocker:$PATH" bash ./install.sh "${args[@]}" --print-env-only </dev/null 2>&1)" || status=$?
    if [[ $status -eq 0 ]]; then pass "$desc exits 0"; else fail "$desc exits 0 (got $status)"; fi
  }

  seed_env "0.6.0-slim"
  run_installer "--upgrade --version" -- --upgrade --version 0.7.0-slim
  check "--upgrade --version reports the tag change" "$out" "0.6.0-slim -> 0.7.0-slim"
  check "--upgrade --version resolves the new tag"   "$out" "Image tag:             0.7.0-slim"
  check "--upgrade --version persists the new tag"   "$(cat "$work/.env")" "IMAGE_TAG=0.7.0-slim"
  check "--upgrade leaves SECRET_KEY alone"          "$(cat "$work/.env")" "SECRET_KEY=do-not-touch"
  check "--upgrade leaves other secrets alone"       "$(cat "$work/.env")" "MONGO_PASSWORD=keep-me"

  seed_env "0.6.0-slim"
  run_installer "--upgrade with PIPESHUB_VERSION" PIPESHUB_VERSION=0.7.0-slim -- --upgrade
  check "--upgrade honours PIPESHUB_VERSION" "$out" "Image tag:             0.7.0-slim"

  # The default sandbox image tracks IMAGE_TAG: re-tag it on upgrade.
  seed_env_with_sandbox "0.6.0-slim" "pipeshubai/pipeshub-sandbox:0.6.0-slim"
  run_installer "--upgrade re-tags the default sandbox image" -- --upgrade --version 0.7.0-slim
  check "default sandbox image moves to the new tag" "$(cat "$work/.env")" \
    "SANDBOX_DOCKER_IMAGE=pipeshubai/pipeshub-sandbox:0.7.0-slim"

  # A custom sandbox image — an air-gapped mirror or private registry — was set
  # deliberately, so an upgrade must leave it exactly as it is.
  seed_env_with_sandbox "0.6.0-slim" "myregistry.example/pipeshub-sandbox:pinned"
  run_installer "--upgrade preserves a custom sandbox image" -- --upgrade --version 0.7.0-slim
  check "custom sandbox image is left untouched" "$(cat "$work/.env")" \
    "SANDBOX_DOCKER_IMAGE=myregistry.example/pipeshub-sandbox:pinned"

  # C15.04: a fresh install from a mirror names the mirror's sandbox image; without it the stack asks for
  # pipeshubai/pipeshub-sandbox:<tag>, which an air-gapped host does not have.
  rm -f "$work/.env"
  run_installer "a fresh install from a mirror" PIPESHUB_DEPLOY_TYPE=slim PIPESHUB_IMAGE_SOURCE=prebuilt \
    PIPESHUB_VERSION=0.7.0-slim PIPESHUB_PROJECT=installer-test-mirror PIPESHUB_GVISOR=skip \
    PIPESHUB_IMAGE=registry.internal:5000/pipeshubai/pipeshub-ai \
    PIPESHUB_SANDBOX_IMAGE=registry.internal:5000/pipeshubai/pipeshub-sandbox:0.7.0-slim -- --yes
  check "the mirror's sandbox image is written to .env" "$(cat "$work/.env")" \
    $'\nSANDBOX_DOCKER_IMAGE=registry.internal:5000/pipeshubai/pipeshub-sandbox:0.7.0-slim\n'
  check "the mirror's app image is written to .env" "$(cat "$work/.env")" \
    $'\nPIPESHUB_IMAGE=registry.internal:5000/pipeshubai/pipeshub-ai'
  rm -f "$work/.env"
  run_installer "a fresh install with no mirror" PIPESHUB_DEPLOY_TYPE=slim PIPESHUB_IMAGE_SOURCE=prebuilt \
    PIPESHUB_VERSION=0.7.0-slim PIPESHUB_PROJECT=installer-test-mirror PIPESHUB_GVISOR=skip -- --yes
  check "with no mirror the sandbox image follows the tag" "$(cat "$work/.env")" $'\nSANDBOX_DOCKER_IMAGE=\n'
  # unset, the postgres entrypoint derives effective_cache_size from the memory limit, so the installer writes only the hint
  check "a fresh install leaves PG_EFFECTIVE_CACHE_SIZE to the server" "$(cat "$work/.env")" $'\n# PG_EFFECTIVE_CACHE_SIZE=3GB\n'

  seed_env "0.6.0-slim"
  run_installer "plain --upgrade" -- --upgrade
  check "plain --upgrade keeps the recorded tag" "$out" "Image tag:             0.6.0-slim"
  check "plain --upgrade does not rewrite .env"  "$(cat "$work/.env")" "IMAGE_TAG=0.6.0-slim"

  seed_env "0.7.0-slim"
  run_installer "--upgrade to the tag already in use" -- --upgrade --version 0.7.0-slim
  check "asking for the current tag is a no-op with a clear message" "$out" "Already on image tag 0.7.0-slim"

  # --reconfigure rewrites the settings; it does not move the install to another release, image or store.
  val() { grep -E "^$1=" "$work/.env" | tail -1 | cut -d= -f2-; }
  seed_env_with_sandbox "0.7.0" "myregistry.example/pipeshub-sandbox:pinned"
  printf '%s\n' DEPLOY_TYPE=full DATA_STORE=arangodb ARANGO_PASSWORD=a MESSAGE_BROKER=kafka KV_STORE_TYPE=etcd \
    FRONTEND_PUBLIC_URL=https://pipeshub.example.com >>"$work/.env"
  run_installer "--reconfigure --yes on a pinned full install" -- --reconfigure --yes
  check_exact "it keeps the version and the deployment type" "$(val IMAGE_TAG) $(val DEPLOY_TYPE)" "0.7.0 full"
  check_exact "and the stores" "$(val DATA_STORE) $(val MESSAGE_BROKER) $(val KV_STORE_TYPE)" "arangodb kafka etcd"
  check_exact "and the public URL and a mirror's sandbox image" "$(val FRONTEND_PUBLIC_URL) $(val SANDBOX_DOCKER_IMAGE)" \
    "https://pipeshub.example.com myregistry.example/pipeshub-sandbox:pinned"
  run_installer "--reconfigure --version" -- --reconfigure --yes --version 0.8.0
  check_exact "a version it is given still wins" "$(val IMAGE_TAG)" "0.8.0"
  run_installer "--reconfigure to the slim image" PIPESHUB_DEPLOY_TYPE=slim -- --reconfigure --yes
  check_exact "a full install made slim keeps its release" "$(val IMAGE_TAG) $(val DEPLOY_TYPE)" "0.8.0-slim slim"
  run_installer "--reconfigure to the full image" PIPESHUB_DEPLOY_TYPE=full -- --reconfigure --yes
  check_exact "and back" "$(val IMAGE_TAG) $(val DEPLOY_TYPE)" "0.8.0 full"
  sed -i.bak 's/^IMAGE_TAG=.*/IMAGE_TAG=latest/' "$work/.env"
  run_installer "--reconfigure from latest to the slim image" PIPESHUB_DEPLOY_TYPE=slim -- --reconfigure --yes
  check_exact "a rolling tag becomes the slim one" "$(val IMAGE_TAG)" "slim"

  # Ports Compose would refuse are refused before .env is written; a leading zero is not octal.
  for port in 99999 65536 0 000 100000 abc -1; do
    rm -f "$work/.env"; status=0
    out="$(cd "$work" && PIPESHUB_PORT="$port" PIPESHUB_PROJECT=installer-test-port PATH="$nodocker:$PATH" bash ./install.sh --yes --print-env-only </dev/null 2>&1)" || status=$?
    check "port $port is refused" "$status $out" "Invalid port: $port. Use a number from 1 to 65535."
    [[ "$status" -ne 0 && ! -f "$work/.env" ]] && pass "and nothing is written ($port)" || fail "and nothing is written ($port)"
  done
  run_installer "a port with a leading zero" PIPESHUB_PORT=08981 PIPESHUB_PROJECT=installer-test-port -- --yes
  [[ "$(val APP_PORT)" =~ ^(89[89][0-9]|900[01])$ ]] && pass "it is read as decimal" || fail "it is read as decimal (got $(val APP_PORT))"

  # --reconfigure rewrites .env in full; datastore sizing an operator set by hand
  # must survive it, or a small machine silently goes back to the defaults.
  sizing=(NEO4J_HEAP_INITIAL=256M NEO4J_HEAP_MAX=1536M NEO4J_PAGECACHE=256M
          NEO4J_MEMORY_LIMIT=2688M NEO4J_MEMORY_RESERVATION=1G
          MONGO_MEMORY_RESERVATION=256M QDRANT_MEMORY_RESERVATION=512M
          PG_MEMORY_LIMIT=16G PG_SHARED_BUFFERS=4GB PG_EFFECTIVE_CACHE_SIZE=12GB PG_SHM=2g)
  seed_env "0.6.0-slim"
  printf '%s\n' "${sizing[@]}" >>"$work/.env"
  run_installer "--reconfigure with datastore sizing" -- --reconfigure --yes
  for kv in "${sizing[@]}"; do
    check "--reconfigure keeps ${kv%%=*}" "$(cat "$work/.env")" $'\n'"$kv"$'\n'
  done

  # Datastore tuning exported for a scripted fresh install is written to .env;
  # a value already saved in .env still wins over the environment.
  tuning=("${sizing[@]}" MONGO_MEMORY_LIMIT=3G MONGO_CACHE_GB=2 MONGO_IMAGE_TAG=8.0.99
             MONGO_GLIBC_TUNABLES=glibc.pthread.rseq=0)
  env_tuning=(NEO4J_HEAP_INITIAL=128M NEO4J_HEAP_MAX=512M NEO4J_PAGECACHE=128M
              NEO4J_MEMORY_LIMIT=1G NEO4J_MEMORY_RESERVATION=512M
              MONGO_MEMORY_RESERVATION=128M QDRANT_MEMORY_RESERVATION=256M
              PG_MEMORY_LIMIT=2G PG_SHARED_BUFFERS=512MB PG_EFFECTIVE_CACHE_SIZE=1536MB PG_SHM=256m
              MONGO_MEMORY_LIMIT=1G MONGO_CACHE_GB=1 MONGO_IMAGE_TAG=8.0.1
              MONGO_GLIBC_TUNABLES=glibc.pthread.rseq=1)
  rm -f "$work/.env"
  run_installer "a fresh install with datastore tuning exported" PIPESHUB_DEPLOY_TYPE=slim \
    PIPESHUB_IMAGE_SOURCE=prebuilt PIPESHUB_VERSION=0.7.0-slim PIPESHUB_PROJECT=installer-test-tuning \
    PIPESHUB_GVISOR=skip "${tuning[@]}" -- --yes
  for kv in "${tuning[@]}"; do
    check "a fresh install writes the exported ${kv%%=*}" "$(cat "$work/.env")" $'\n'"$kv"$'\n'
  done
  seed_env "0.6.0-slim"
  printf '%s\n' "${tuning[@]}" >>"$work/.env"
  run_installer "--reconfigure with datastore tuning in .env and the environment" \
    "${env_tuning[@]}" -- --reconfigure --yes
  for kv in "${tuning[@]}"; do
    check "the saved ${kv%%=*} wins over the environment" "$(cat "$work/.env")" $'\n'"$kv"$'\n'
  done

  seed_env "0.6.0-slim"
  printf 'DATA_STORE=neo4j\nNEO4J_HEAP_INITIAL=2G\nNEO4J_HEAP_MAX=1G\n' >>"$work/.env"
  status=0
  out="$(cd "$work" && PATH="$nodocker:$PATH" bash ./install.sh --reconfigure --yes --print-env-only </dev/null 2>&1)" || status=$?
  if [[ $status -ne 0 ]]; then pass "initial heap above the maximum is refused"; else fail "initial heap above the maximum is refused"; fi
  check "the refusal names both heap settings" "$out" "NEO4J_HEAP_INITIAL (2G) must be <= NEO4J_HEAP_MAX (1G)"

  # Neo4j accepts GiB/MiB and plain bytes too; the check must read them.
  for pair in "2GiB 1G" "1536MiB 1g" "2147483648 1024m" "010G 9G" "09G 8G"; do
    seed_env "0.6.0-slim"
    printf 'DATA_STORE=neo4j\nNEO4J_HEAP_INITIAL=%s\nNEO4J_HEAP_MAX=%s\n' ${pair} >>"$work/.env"
    status=0
    out="$(cd "$work" && PATH="$nodocker:$PATH" bash ./install.sh --reconfigure --yes --print-env-only </dev/null 2>&1)" || status=$?
    if [[ $status -ne 0 ]]; then pass "initial heap above the maximum is refused (${pair})"; else fail "initial heap above the maximum is refused (${pair})"; fi
  done
  seed_env "0.6.0-slim"
  printf 'DATA_STORE=neo4j\nNEO4J_HEAP_INITIAL=1GiB\nNEO4J_HEAP_MAX=1024m\n' >>"$work/.env"
  run_installer "an initial heap equal to the maximum in other units" -- --reconfigure --yes

  # An initial heap alone (or a maximum alone) is valid: the wrapper derives the other from the container's limit, so there is nothing to
  # compare it with and the installer must not substitute a default.
  for only in "NEO4J_HEAP_INITIAL=3G" "NEO4J_HEAP_MAX=1G"; do
    seed_env "0.6.0-slim"
    printf 'DATA_STORE=neo4j\n%s\nNEO4J_MEMORY_LIMIT=16G\n' "$only" >>"$work/.env"
    run_installer "a lone ${only%%=*} is not compared with a default" -- --reconfigure --yes
  done

  # ARANGO_MEMORY_LIMIT is no longer read: an .env that sets it hears so, and does not fail.
  seed_env "0.6.0-slim"
  printf 'DATA_STORE=neo4j\nARANGO_MEMORY_LIMIT=6G\n' >>"$work/.env"
  out="$(cd "$work" && PATH="$nodocker:$PATH" bash ./install.sh --reconfigure --yes --print-env-only </dev/null 2>&1)" || true
  check "an .env with ARANGO_MEMORY_LIMIT is told it is no longer read" "$out" "ARANGO_MEMORY_LIMIT in .env is no longer read"
  seed_env "0.6.0-slim"
  out="$(cd "$work" && PATH="$nodocker:$PATH" bash ./install.sh --reconfigure --yes --print-env-only </dev/null 2>&1)" || true
  check_exact "and one without it is not" "$(grep -c 'ARANGO_MEMORY_LIMIT' <<<"$out" || true)" "0"

  # ArangoDB does not read the Neo4j heap settings, so they must not block it.
  # A docker stub with no volumes keeps the host's own stacks from steering the
  # graph DB choice. Its own directory: the cases above may run the installer
  # through sudo, and a root-owned .env backup from the same second would block
  # this unprivileged run from writing its backup.
  work="$TMP_ROOT/arango-ignores-neo4j-heap"; mkdir -p "$work"
  cp "$INNER_INSTALLER" "$work/install.sh"
  [[ -f "$COMPOSE_DIR/docker-compose.yml" ]] && cp "$COMPOSE_DIR/docker-compose.yml" "$work/"
  seed_env "0.6.0-slim"
  nodocker="$work/nodocker"; mkdir -p "$nodocker"
  printf '#!/bin/sh\n[ "$1" = volume ] && exit 1\nexit 0\n' >"$nodocker/docker"; chmod +x "$nodocker/docker"
  printf 'NEO4J_HEAP_INITIAL=2G\nNEO4J_HEAP_MAX=1G\n' >>"$work/.env"
  run_installer "an ArangoDB install ignores the Neo4j heap settings" \
    PIPESHUB_GRAPH_DB=arango PATH="$nodocker:$PATH" -- --reconfigure --yes
  check "the ArangoDB install was chosen" "$(cat "$work/.env")" $'\nDATA_STORE=arangodb\n'
)

echo
echo "== In-tree installer: --print-env-only bundle command keeps the existing bundle =="
(
  # The printed command used to redirect straight into ca-bundle.pem, so a
  # failed `docker run` (image not pulled yet) truncated the bundle the running
  # app has mounted.
  work="$TMP_ROOT/print-bundle"; mkdir -p "$work/certs" "$work/bin"
  cp "$INNER_INSTALLER" "$work/install.sh"
  [[ -f "$COMPOSE_DIR/docker-compose.yml" ]] && cp "$COMPOSE_DIR/docker-compose.yml" "$work/"
  printf 'IMAGE_TAG=0.6.0-slim\nSECRET_KEY=x\nMONGO_PASSWORD=y\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\n' >"$work/.env"
  printf 'services: {}\n' >"$work/docker-compose.ca.yml"
  printf 'NEW-CA\n' >"$work/certs/custom-ca.pem"
  printf 'PUBLIC\nOLD-CA\n' >"$work/certs/ca-bundle.pem"
  # Fake docker: the image is absent and `run` fails; everything else succeeds.
  printf '%s\n' '#!/bin/sh' \
    'case "$1 $2" in "image inspect") exit 1 ;; "run --rm") cat >/dev/null; exit 1 ;; esac' \
    'exit 0' >"$work/bin/docker"
  chmod +x "$work/bin/docker"
  out="$(cd "$work" && PATH="$work/bin:$PATH" bash ./install.sh --upgrade --print-env-only 2>&1 | sed $'s/\x1b\\[[0-9;]*m//g')" || true
  step="$(printf '%s\n' "$out" | sed -n 's/^ *\(docker run .*\)/\1/p' | sed -n 1p)"
  check "--print-env-only prints the bundle build command" "$step" "docker run --rm -i --network none"
  cp "$work/certs/ca-bundle.pem" "$work/ca-bundle.before"
  if (cd "$work" && PATH="$work/bin:$PATH" bash -c "$step"); then
    fail "a failed printed bundle command exits with a failure"
  else
    pass "a failed printed bundle command exits with a failure"
  fi
  if cmp -s "$work/ca-bundle.before" "$work/certs/ca-bundle.pem"; then
    pass "a failed printed bundle command keeps the existing bundle byte for byte"
  else
    fail "a failed printed bundle command keeps the existing bundle byte for byte"
  fi
  [[ -e "$work/certs/ca-bundle.pem.tmp" ]] && fail "a failed printed bundle command leaves no temp file" || pass "a failed printed bundle command leaves no temp file"
  cp "$work/.env" "$work/.env.unpinned"
  for pin in 'registry.example/app:0.6.0-slim@sha256:0a0a' '${PIN_REF}'; do
    cp "$work/.env.unpinned" "$work/.env"
    printf 'PIN_REF=registry.example/app:0.6.0-slim@sha256:0a0a\nPIPESHUB_APP_PINNED=%s\n' "$pin" >>"$work/.env"
    out="$(cd "$work" && PATH="$work/bin:$PATH" bash ./install.sh --upgrade --print-env-only 2>&1 | sed $'s/\x1b\\[[0-9;]*m//g')" || true
    step="$(printf '%s\n' "$out" | sed -n 's/^ *\(docker run .*\)/\1/p' | sed -n 1p)"
    check "the printed bundle command runs the digest .env pins ($pin)" "$step" "--entrypoint python3 registry.example/app:0.6.0-slim@sha256:0a0a -c"
  done
  cp "$work/.env.unpinned" "$work/.env"
  printf "PIPESHUB_APP_PINNED='registry.example/app;x'\n" >>"$work/.env"
  out="$(cd "$work" && PATH="$work/bin:$PATH" bash ./install.sh --upgrade --print-env-only 2>&1 | sed $'s/\x1b\\[[0-9;]*m//g')" || true
  step="$(printf '%s\n' "$out" | sed -n 's/^ *\(docker run .*\)/\1/p' | sed -n 1p)"
  check "the image of the printed bundle command stays one argument" "$step" '--entrypoint python3 registry.example/app\;x -c'
)

echo "== SEC-D-08: the app port's bind address (real functions) =="
(
  eval "$(extract_fn app_bind_address "$INNER_INSTALLER")"
  eval "$(extract_fn explain_bind_address "$INNER_INSTALLER")"
  info() { printf '%s\n' "$*"; }; warn() { printf '%s\n' "$*"; }
  check "no public URL: this machine only" "$(app_bind_address "" "")" "127.0.0.1"
  check "a public HTTPS URL opens every interface" "$(app_bind_address "" "https://pipeshub.example.com")" "0.0.0.0"
  check "a localhost URL stays local" "$(app_bind_address "" "http://LOCALHOST:3000")" "127.0.0.1"
  check "an explicit address wins over the URL" "$(app_bind_address "127.0.0.1" "https://pipeshub.example.com")" "127.0.0.1"
  check "local: says how to open it" "$(explain_bind_address 127.0.0.1 3000 "")" "APP_BIND_ADDRESS"
  check "open: says ufw does not close it" "$(explain_bind_address 0.0.0.0 3000 https://p.example.com)" "bypass ufw and firewalld"
  check "open over http: warns of plaintext" "$(explain_bind_address 0.0.0.0 3000 http://p.example.com)" "unencrypted"
)

echo "== SEC-D-08 / SEC-D-06: an .env from an older installer, reused (--print-env-only) =="
(
  work="$TMP_ROOT/bind-upgrade"; mkdir -p "$work"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$work/"
  nodocker="$work/nodocker"; mkdir -p "$nodocker"
  printf '#!/bin/sh\n[ "$1" = volume ] && exit 1\nexit 0\n' >"$nodocker/docker"; chmod +x "$nodocker/docker"
  for case in local public; do
    printf 'DEPLOY_TYPE=slim\nIMAGE_TAG=0.9.0\nSECRET_KEY=%s\nAPP_PORT=3000\nDATA_STORE=neo4j\nNEO4J_PASSWORD=n\nKV_STORE_TYPE=redis\nMESSAGE_BROKER=redis\nREDIS_PASSWORD=keep\nCOMPOSE_PROFILES=graph-neo4j\nSANDBOX_MODE=\n' \
      "$(head -c 48 /dev/urandom | od -An -tx1 | tr -d ' \n')" >"$work/.env"
    [[ "$case" == public ]] && echo "FRONTEND_PUBLIC_URL=https://pipeshub.example.com" >>"$work/.env"
    # The hardened profile (opted in): an .env from before SEC-D-08 published on every interface and keeps doing so (a
    # public URL may live in the admin settings, not .env); only a fresh install binds 127.0.0.1.
    out="$(cd "$work" && PIPESHUB_HARDENED=true PATH="$nodocker:$PATH" bash ./install.sh --print-env-only </dev/null 2>&1)"
    env_now="$(cat "$work/.env")"
    if [[ "$case" == local ]]; then
      check "an old .env with no public URL keeps every interface, written down" "$env_now" "APP_BIND_ADDRESS=0.0.0.0"
      check "and the summary says it was kept and how to close it" "$out" "127.0.0.1 keeps it on this machine"
    else
      check "an old .env with a public URL keeps every interface" "$env_now" "APP_BIND_ADDRESS=0.0.0.0"
    fi
    check "an existing Redis password is kept" "$env_now" $'\nREDIS_PASSWORD=keep\n'
    # The compatibility profile (no opt-in): the port stays on every interface and nothing is written for it.
    sed -i.bak -E '/^(APP_BIND_ADDRESS|PIPESHUB_HARDENED|SANDBOX_BROKER_COMPONENT_KEY|EGRESS_PROXY_COMPONENT_KEY|DOCKER_PROXY_BROKER_TOKEN)=/d' \
      "$work/.env" && rm -f "$work/.env.bak"
    out_compat="$(cd "$work" && PATH="$nodocker:$PATH" bash ./install.sh --print-env-only </dev/null 2>&1)"
    if [[ "$case" == local ]] && ! grep -q '^APP_BIND_ADDRESS=' "$work/.env"; then
      pass "compatibility: an old .env keeps every interface ($case)"
    elif [[ "$case" == public ]] && ! grep -q '^APP_BIND_ADDRESS=' "$work/.env"; then
      pass "compatibility: an old .env keeps every interface ($case)"
    else
      fail "compatibility: an old .env keeps every interface ($case)"
    fi
    check "compatibility: the summary says so ($case)" "$out_compat" "(every interface"
    check "a missing Kafka password is generated" "$(grep -E '^KAFKA_PASSWORD=[a-f0-9]{48}$' "$work/.env")" "KAFKA_PASSWORD="
    [[ "$out" != *"$(grep ^KAFKA_PASSWORD= "$work/.env" | cut -d= -f2)"* ]] && pass "the generated value is not printed ($case)" \
      || fail "the generated value is not printed ($case)"
  done
)

echo "== Image signatures: a distribution names its own signer, never a wider one (SIGNER-FU-1) =="
(
  eval "$(grep -E '^(PIPESHUB_SIGNER_IDENTITY|PIPESHUB_SIGNER_ISSUER)=' "$INNER_INSTALLER")"
  for fn in signer_identity verify_image_signature cosign_run; do eval "$(extract_fn "$fn" "$INNER_INSTALLER")"; done
  error() { printf 'x %s\n' "$*" >&2; }
  matches() { [[ "$2" =~ $1 ]] && echo yes || echo no; }
  release='https://github.com/pipeshub-ai/pipeshub-ai/.github/workflows/release-publish.yml@refs/tags/v1.2.3'
  dist='https://github.com/acme-dist/pipeshub-dist/.github/workflows/release-publish.yml@refs/tags/v1.2.3'

  unset PIPESHUB_SIGNER_REPOSITORY PIPESHUB_SIGNER_WORKFLOW
  check "unset: upstream's release identity" "$(signer_identity)" "$PIPESHUB_SIGNER_IDENTITY"

  id="$(PIPESHUB_SIGNER_REPOSITORY=acme-dist/pipeshub-dist signer_identity)"
  check "a distribution's identity is its release workflow at a tag" "$(matches "$id" "$dist")" yes
  check "and no longer upstream's" "$(matches "$id" "$release")" no
  check "a branch of the distribution is not a release" "$(matches "$id" "${dist/refs\/tags\/v1.2.3/refs/heads/main}")" no
  check "another workflow of the distribution is not the release" "$(matches "$id" "${dist/release-publish/e2e}")" no
  check "a look-alike owner is not the distribution" "$(matches "$id" "${dist/acme-dist/acme-dist-x}")" no
  check "a look-alike repository is not the distribution" "$(matches "$id" "${dist/pipeshub-dist\//pipeshub-distx/}")" no
  check "the dots of a name are literal" "$(matches "$(PIPESHUB_SIGNER_REPOSITORY=acme/pipeshub.ee signer_identity)" "${dist/acme-dist\/pipeshub-dist/acme/pipeshubXee}")" no
  check "the issuer stays GitHub Actions OIDC" "$PIPESHUB_SIGNER_ISSUER" "https://token.actions.githubusercontent.com"
  id="$(PIPESHUB_SIGNER_REPOSITORY=acme-dist/pipeshub-dist PIPESHUB_SIGNER_WORKFLOW=sign-images.yaml signer_identity)"
  check "a distribution may name its workflow file" "$(matches "$id" "${dist/release-publish.yml/sign-images.yaml}")" yes

  for bad in '.*' 'acme/.*' 'acme/x|evil/y' 'acme' 'acme/x/y' '-acme/x' 'acme/..' 'acme/x$(id)' 'acme/x y'; do
    out="$(PIPESHUB_SIGNER_REPOSITORY="$bad" signer_identity 2>&1)"; rc=$?
    check "repository '$bad' is refused" "$rc:$out" "1:x PIPESHUB_SIGNER_REPOSITORY must be owner/repo"
  done
  for bad in '.*' 'x.yml|y' '../a.yml' 'a.yml.evil' 'a'; do
    rc=0; PIPESHUB_SIGNER_REPOSITORY=acme/x PIPESHUB_SIGNER_WORKFLOW="$bad" signer_identity >/dev/null 2>&1 || rc=$?
    check "workflow '$bad' is refused" "$rc" "1"
  done

  log="$TMP_ROOT/cosign.log"; mkdir -p "$TMP_ROOT/sigbin"
  printf '#!/usr/bin/env bash\necho "cosign $*" >>"%s"\nexit 0\n' "$log" >"$TMP_ROOT/sigbin/cosign"; chmod +x "$TMP_ROOT/sigbin/cosign"
  ref="acme/pipeshub-dist:1.2.3@sha256:$(printf 'c%.0s' {1..64})"
  : >"$log"; PATH="$TMP_ROOT/sigbin:$PATH" PIPESHUB_SIGNER_REPOSITORY=acme-dist/pipeshub-dist verify_image_signature "$ref"
  check "cosign is asked for the distribution's identity" "$(cat "$log")" '--certificate-identity-regexp ^https://github\.com/acme-dist/pipeshub-dist/\.github/workflows/release-publish\.yml@refs/tags/v[0-9] --certificate-oidc-issuer https://token.actions.githubusercontent.com'
  : >"$log"; rc=0; PATH="$TMP_ROOT/sigbin:$PATH" PIPESHUB_SIGNER_REPOSITORY='.*' verify_image_signature "$ref" 2>/dev/null || rc=$?
  check "a malformed signer fails the check" "$rc" "1"
  [[ ! -s "$log" ]] && pass "nothing was verified against a malformed signer" || fail "nothing was verified against a malformed signer"
)

echo "== Agent harness switch: on by default, an upgrade keeps a named choice (ADR-OPS-06 as amended 2026-11-20) =="
(
  eval "$(extract_fn env_assignments "$INNER_INSTALLER")"; eval "$(extract_fn get_existing_val "$INNER_INSTALLER")"
  eval "$(extract_fn _unquote "$INNER_INSTALLER")"; eval "$(extract_fn env_unquoted "$INNER_INSTALLER")"
  eval "$(extract_fn agent_harness_switch "$INNER_INSTALLER")"
  die() { printf 'x %s\n' "$*" >&2; exit 1; }
  unset PIPESHUB_AGENT_HARNESS
  ENV_FILE="$TMP_ROOT/harness.env"
  rm -f "$ENV_FILE"
  check "a fresh install turns the harness on" "$(agent_harness_switch)" "true"
  printf 'DATA_STORE=neo4j\nREDIS_PASSWORD=x\n' >"$ENV_FILE"
  check "an upgrade whose .env does not name it turns it on" "$(agent_harness_switch)" "true"
  printf 'SANDBOX_BROKER_COMPONENT_KEY=k\nAGENT_HARNESS_WORKER_ENABLED=false\n' >"$ENV_FILE"
  check "an .env that turned it off keeps it off" "$(agent_harness_switch)" "false"
  printf 'AGENT_HARNESS_WORKER_ENABLED=true\n' >"$ENV_FILE"
  check "an .env that turned it on keeps it on" "$(agent_harness_switch)" "true"
  for q in '"' "'"; do
    printf 'AGENT_HARNESS_WORKER_ENABLED=%sfalse%s\n' "$q" "$q" >"$ENV_FILE"
    check_exact "an .env that turned it off as ${q}false${q} keeps it off" "$(agent_harness_switch)" "false"
  done
  check "PIPESHUB_AGENT_HARNESS=off decides" "$(PIPESHUB_AGENT_HARNESS=off agent_harness_switch)" "false"
  rm -f "$ENV_FILE"
  check "PIPESHUB_AGENT_HARNESS=OFF decides on a fresh install, any case" "$(PIPESHUB_AGENT_HARNESS=OFF agent_harness_switch)" "false"
  check "PIPESHUB_AGENT_HARNESS=ON decides, any case" "$(PIPESHUB_AGENT_HARNESS=ON agent_harness_switch)" "true"
  out="$(PIPESHUB_AGENT_HARNESS=maybe agent_harness_switch 2>&1)"; rc=$?
  check "a value that is not on or off is refused" "$rc:$out" "1:x PIPESHUB_AGENT_HARNESS must be on or off"
  check "the wizard writes the switch into .env" "$(grep -c '^AGENT_HARNESS_WORKER_ENABLED=\${AGENT_HARNESS_WORKER_ENABLED}$' "$INNER_INSTALLER")" "1"
  check "Compose's default is on" "$(grep -c 'AGENT_HARNESS_WORKER_ENABLED=${AGENT_HARNESS_WORKER_ENABLED:-true}' "$COMPOSE_DIR/docker-compose.yml")" "1"
  # Only this run's PIPESHUB_AGENT_HARNESS=on asks for the harness; the switch an .env names is not a request.
  eval "$(extract_fn agent_harness_requested "$INNER_INSTALLER")"
  printf 'AGENT_HARNESS_WORKER_ENABLED=true\n' >"$ENV_FILE"
  check "a switch the .env names is not a request" "$(agent_harness_requested)" "false"
  check "PIPESHUB_AGENT_HARNESS=On is one, any case" "$(PIPESHUB_AGENT_HARNESS=On agent_harness_requested)" "true"
  check "PIPESHUB_AGENT_HARNESS=off is not" "$(PIPESHUB_AGENT_HARNESS=off agent_harness_requested)" "false"
)

echo "== Security profile: unit (ADR-OPS-07, R51-COMPAT) =="
(
  for fn in _unquote env_unquoted get_existing_val persist_env_var gen_secret weak_secret_reason security_profile_choice \
            sandbox_plan sync_docker_proxy_app_token secure_secret_key; do
    eval "$(extract_fn "$fn" "$INNER_INSTALLER")"
  done
  die() { printf 'x %s\n' "$*" >&2; exit 1; }
  info() { printf 'i %s\n' "$*"; }; warn() { printf 'w %s\n' "$*"; }
  ENV_FILE="$TMP_ROOT/profile.env"
  PIPESHUB_HARDENED_REQUESTED=""
  rm -f "$ENV_FILE"
  check "a fresh install is hardened" "$(security_profile_choice false)" "true"
  printf 'DATA_STORE=neo4j\nREDIS_PASSWORD=x\nCOMPOSE_PROFILES=graph-neo4j,sandbox\n' >"$ENV_FILE"
  check "an .env from a release without the switch keeps its behaviour" "$(security_profile_choice true)" "false"
  for mark in SANDBOX_BROKER_COMPONENT_KEY EGRESS_PROXY_COMPONENT_KEY DOCKER_PROXY_BROKER_TOKEN APP_BIND_ADDRESS; do
    printf 'DATA_STORE=neo4j\n%s=v\n' "$mark" >"$ENV_FILE"
    check "an .env this installer wrote before the switch ($mark) stays hardened" "$(security_profile_choice true)" "true"
  done
  printf 'SANDBOX_BROKER_COMPONENT_KEY=k\nPIPESHUB_HARDENED=false\n' >"$ENV_FILE"
  check "an .env that names false keeps it" "$(security_profile_choice true)" "false"
  printf 'PIPESHUB_HARDENED=true\n' >"$ENV_FILE"
  check "an .env that names true keeps it" "$(security_profile_choice true)" "true"
  printf 'DATA_STORE=neo4j\n' >"$ENV_FILE"
  check "PIPESHUB_HARDENED=true given to the installer opts in" "$(PIPESHUB_HARDENED_REQUESTED=TRUE security_profile_choice true)" "true"
  printf 'PIPESHUB_HARDENED=true\n' >"$ENV_FILE"
  check "PIPESHUB_HARDENED=false given to the installer decides" "$(PIPESHUB_HARDENED_REQUESTED=false security_profile_choice true)" "false"
  out="$(PIPESHUB_HARDENED_REQUESTED=maybe security_profile_choice true 2>&1)"; rc=$?
  check "a value that is not a boolean is refused" "$rc:$out" "1:x PIPESHUB_HARDENED must be true or false"

  check "compatibility keeps docker" "$(sandbox_plan slim __unset__ false false)" "docker"
  check "compatibility keeps a named docker" "$(sandbox_plan slim docker false false)" "docker"
  check "hardened migrates docker to the broker" "$(sandbox_plan slim docker true false)" "migrate"
  check "the harness migrates docker to the broker" "$(sandbox_plan slim __unset__ false true)" "migrate"
  check "the broker stays the broker under compatibility" "$(sandbox_plan slim broker false false)" "broker"
  check "eval stays off" "$(sandbox_plan eval __unset__ false false)" "disabled"

  printf 'DOCKER_PROXY_TOKEN=\n' >"$ENV_FILE"
  sync_docker_proxy_app_token docker >/dev/null
  check "docker mode gives the app its proxy token" "$(grep -E '^DOCKER_PROXY_TOKEN=[a-f0-9]{64}$' "$ENV_FILE")" "DOCKER_PROXY_TOKEN="
  sync_docker_proxy_app_token broker >/dev/null
  [[ "$(cat "$ENV_FILE")" == "DOCKER_PROXY_TOKEN=" ]] && pass "on the broker the app holds no proxy token" \
    || fail "on the broker the app holds no proxy token"
  [[ "$(grep -c '^DOCKER_PROXY_TOKEN=' "$ENV_FILE")" == 1 ]] && pass "one token line" || fail "one token line"

  SECRET_KEY="your_random_encryption_secret_key"; SECRET_KEY_PREVIOUS=""
  out="$(secure_secret_key false; echo "rc=$?"; echo "key=$SECRET_KEY")"
  check "compatibility keeps a weak SECRET_KEY" "$out" "key=your_random_encryption_secret_key"
  check "and says how to replace it" "$out" "PIPESHUB_HARDENED=true ./install.sh --upgrade"
  check "and reports nothing to persist" "$out" "rc=1"
  (cd "$TMP_ROOT" && secure_secret_key true) >"$TMP_ROOT/weak-key.out" 2>&1
  check "an install without the scripts gets the docker compose command" "$(cat "$TMP_ROOT/weak-key.out")" "  docker compose exec -w /app/backend pipeshub-ai sh -c"
  cd "$COMPOSE_DIR"
  secure_secret_key true >"$TMP_ROOT/weak-key.out" 2>&1
  for step in rotate retire; do
    check "and prints the $step command as it runs" "$(cat "$TMP_ROOT/weak-key.out")" \
      "scripts/pipeshub-compose.sh exec -w /app/backend pipeshub-ai sh -c 'node dist/modules/agent-harness/ops/rotate-secret-key-cli.js $step --mongo-uri \"\$MONGO_URI\" --db \"\$MONGO_DB_NAME\"'"
  done
  check "hardened moves the weak key to SECRET_KEY_PREVIOUS" "$SECRET_KEY_PREVIOUS" "your_random_encryption_secret_key"
  [[ "$SECRET_KEY" =~ ^[a-f0-9]{64}$ ]] && pass "and generates a random key" || fail "and generates a random key"

  # An upgrade on the compatibility profile offers the hardened one; only a person at a terminal is asked.
  eval "$(extract_fn offer_hardened_profile "$INNER_INSTALLER")"
  BOLD="" RESET=""
  FLAG_YES=false PIPESHUB_HARDENED_REQUESTED=""
  offer_hardened_profile </dev/null >/dev/null && r=switch || r=keep
  check_exact "a run nobody can answer keeps the profile" "$r" "keep"
  FLAG_YES=true
  offer_hardened_profile </dev/null >/dev/null && r=switch || r=keep
  check_exact "--yes keeps the profile" "$r" "keep"
  check "the upgrade asks only on the compatibility profile" "$(grep -c '\$FLAG_UPGRADE && \[\[ "\$_profile" == false \]\] && offer_hardened_profile; then _profile=true; fi' "$INNER_INSTALLER")" "1"
  if command -v python3 >/dev/null 2>&1; then
    offer="$TMP_ROOT/offer.sh"
    {
      extract_fn offer_hardened_profile "$INNER_INSTALLER"
      printf 'info() { :; }\nBOLD="" RESET="" FLAG_YES=false PIPESHUB_HARDENED_REQUESTED="${REQ:-}"\n'
      printf 'if offer_hardened_profile; then echo SWITCH; else echo KEEP; fi\n'
    } >"$offer"
    check "Enter at the prompt switches (default yes)" "$(printf '\n' | python3 "$SCRIPT_DIR/in_terminal.py" bash "$offer" 2>&1)" "SWITCH"
    check "y switches" "$(printf 'y\n' | python3 "$SCRIPT_DIR/in_terminal.py" bash "$offer" 2>&1)" "SWITCH"
    check "n keeps the profile" "$(printf 'n\n' | python3 "$SCRIPT_DIR/in_terminal.py" bash "$offer" 2>&1)" "KEEP"
    check "PIPESHUB_HARDENED=false given to the installer is not asked again" \
      "$(printf '\n' | REQ=false python3 "$SCRIPT_DIR/in_terminal.py" bash "$offer" 2>&1)" "KEEP"
  fi
  check "a hardened upgrade refuses a MongoDB user without its password before starting it" \
    "$(grep -c '! mongo_auth_enforced "${PIPESHUB_HARDENED:-false}" || die "MongoDB already has a user' "$INNER_INSTALLER")" "1"
  check "and an unreadable count is never read as a user" "$(grep -c 'if \[\[ ! "\$count" =~ \^\[0-9\]+\$ \]\]; then' "$INNER_INSTALLER")" "2"
)

# Compose and a sourced .env read X="" and X='' as empty and X="v" as v; the installer's decisions must read them alike.
echo "== .env values with quotes are read as Compose reads them (unit) =="
(
  for fn in _unquote env_unquoted get_existing_val persist_env_var gen_secret security_profile_choice \
            sync_docker_proxy_app_token heal_regenerable_credentials; do
    eval "$(extract_fn "$fn" "$INNER_INSTALLER")"
  done
  eval "$(sed -n '/^REGENERABLE_CREDENTIALS=(/,/^)/p' "$INNER_INSTALLER")"
  die() { printf 'x %s\n' "$*" >&2; exit 1; }
  info() { :; }; warn() { :; }
  ENV_FILE="$TMP_ROOT/quotes.env"; PIPESHUB_HARDENED_REQUESTED=""
  for q in '"' "'"; do
    printf 'PIPESHUB_HARDENED=%strue%s\n' "$q" "$q" >"$ENV_FILE"
    check_exact "PIPESHUB_HARDENED=${q}true${q} is hardened" "$(security_profile_choice true)" "true"
    printf 'PIPESHUB_HARDENED=%sfalse%s\nAPP_BIND_ADDRESS=127.0.0.1\n' "$q" "$q" >"$ENV_FILE"
    check_exact "PIPESHUB_HARDENED=${q}false${q} keeps compatibility" "$(security_profile_choice true)" "false"
    printf 'DATA_STORE=neo4j\nAPP_BIND_ADDRESS=%s%s\nSANDBOX_BROKER_COMPONENT_KEY=%s%s\n' "$q" "$q" "$q" "$q" >"$ENV_FILE"
    check_exact "an empty ${q}${q} bind address or key is no hardened mark" "$(security_profile_choice true)" "false"
    printf 'DOCKER_PROXY_TOKEN=%s%s\n' "$q" "$q" >"$ENV_FILE"
    sync_docker_proxy_app_token docker >/dev/null
    [[ "$(get_existing_val DOCKER_PROXY_TOKEN "")" =~ ^[a-f0-9]{64}$ ]] && pass "DOCKER_PROXY_TOKEN=${q}${q} is missing: docker mode generates it" \
      || fail "DOCKER_PROXY_TOKEN=${q}${q} is missing: docker mode generates it"
    printf 'DOCKER_PROXY_TOKEN=%stok%s\n' "$q" "$q" >"$ENV_FILE"
    sync_docker_proxy_app_token docker >/dev/null
    check_exact "a quoted DOCKER_PROXY_TOKEN is kept" "$(cat "$ENV_FILE")" "DOCKER_PROXY_TOKEN=${q}tok${q}"
    printf 'REDIS_PASSWORD=%s%s\nQDRANT_API_KEY=%skeep q%s\n' "$q" "$q" "$q" "$q" >"$ENV_FILE"
    ( heal_regenerable_credentials >/dev/null )
    [[ "$(get_existing_val REDIS_PASSWORD "")" =~ ^[a-f0-9]{32}$ ]] && pass "REDIS_PASSWORD=${q}${q} is healed" \
      || fail "REDIS_PASSWORD=${q}${q} is healed"
    check_exact "a quoted QDRANT_API_KEY is kept as written" "$(get_existing_val QDRANT_API_KEY "")" "${q}keep q${q}"
  done
)

echo "== --reconfigure reads .env values with quotes as Compose reads them (--print-env-only) =="
(
  export PIPESHUB_IMAGE_CAPABILITIES="sandbox-broker,secret-key-file,agent-harness"
  work="$TMP_ROOT/reconfigure-quotes"; mkdir -p "$work"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/env.template" "$work/"
  # No Docker: every volume is absent unless SHIM_VOLUMES=1.
  nodocker="$work/nodocker"; mkdir -p "$nodocker"
  printf '#!/bin/sh\n[ "$1" = volume ] && [ "${SHIM_VOLUMES:-0}" != 1 ] && exit 1\nexit 0\n' >"$nodocker/docker"
  chmod +x "$nodocker/docker"
  reconfigure() { (cd "$work" && env "$@" PATH="$nodocker:$PATH" bash ./install.sh --reconfigure --yes --print-env-only </dev/null 2>&1); }
  # The value as Compose and the installer's own `. .env` read it.
  reads() { (set -a; . "$work/.env" >/dev/null 2>&1; printf '%s' "${!1-}"); }
  for q in '"' "'"; do
    printf '%s\n' "IMAGE_TAG=0.6.0-slim" "SECRET_KEY=abcdefghijklmnopqrstuvwxyz0123456789" "DATA_STORE=neo4j" \
      "NEO4J_PASSWORD=n" "COMPOSE_PROFILES=graph-neo4j" "PIPESHUB_HARDENED=${q}true${q}" "MONGO_PASSWORD=${q}${q}" \
      "APP_BIND_ADDRESS=${q}${q}" "REDIS_PASSWORD=${q}keep r${q}" "QDRANT_API_KEY=${q}${q}" \
      "SANDBOX_MODE=${q}docker${q}" "DOCKER_PROXY_TOKEN=${q}${q}" >"$work/.env"
    out="$(reconfigure)"; rc=$?
    check_exact "--reconfigure with ${q}-quoted values exits 0" "$rc" "0"
    check_exact "PIPESHUB_HARDENED=${q}true${q} stays hardened" "$(reads PIPESHUB_HARDENED)" "true"
    [[ "$(reads MONGO_PASSWORD)" =~ ^[0-9a-f]{32}$ ]] && pass "MONGO_PASSWORD=${q}${q} gets a fresh 32-hex secret" \
      || fail "MONGO_PASSWORD=${q}${q} gets a fresh 32-hex secret"
    [[ "$(reads QDRANT_API_KEY)" =~ ^[0-9a-f]{40}$ ]] && pass "QDRANT_API_KEY=${q}${q} gets a fresh secret" \
      || fail "QDRANT_API_KEY=${q}${q} gets a fresh secret"
    check_exact "APP_BIND_ADDRESS=${q}${q} falls back as absent (hardened, no public URL)" "$(reads APP_BIND_ADDRESS)" "127.0.0.1"
    check_exact "a quoted REDIS_PASSWORD keeps its value" "$(reads REDIS_PASSWORD)" "keep r"
    check_exact "SANDBOX_MODE=${q}docker${q} is docker" "$(reads SANDBOX_MODE)" "docker"
    [[ "$(reads DOCKER_PROXY_TOKEN)" =~ ^[0-9a-f]{64}$ ]] && pass "DOCKER_PROXY_TOKEN=${q}${q} gets a fresh token in docker mode" \
      || fail "DOCKER_PROXY_TOKEN=${q}${q} gets a fresh token in docker mode"
    # On an existing MongoDB volume an empty password is left to ensure_mongo_root_user, which adds the root user.
    printf '%s\n' "IMAGE_TAG=0.6.0-slim" "SECRET_KEY=abcdefghijklmnopqrstuvwxyz0123456789" "DATA_STORE=neo4j" \
      "NEO4J_PASSWORD=n" "COMPOSE_PROFILES=graph-neo4j" "MONGO_PASSWORD=${q}${q}" "PIPESHUB_HARDENED=false" >"$work/.env"
    reconfigure SHIM_VOLUMES=1 >/dev/null
    check_exact "MONGO_PASSWORD=${q}${q} on an existing volume stays empty for its root user" "$(grep '^MONGO_PASSWORD=' "$work/.env")" "MONGO_PASSWORD="
    printf '%s\n' "IMAGE_TAG=0.6.0-slim" "SECRET_KEY=abcdefghijklmnopqrstuvwxyz0123456789" "DATA_STORE=neo4j" \
      "NEO4J_PASSWORD=n" "COMPOSE_PROFILES=graph-neo4j" "APP_PORT=${q}3210${q}" "COMPOSE_PROJECT_NAME=${q}pxh-quoted${q}" >"$work/.env"
    out="$(reconfigure)"; rc=$?
    check_exact "a quoted APP_PORT and project name are accepted (exit 0)" "$rc" "0"
    check_exact "the quoted project name is the project" "$(reads COMPOSE_PROJECT_NAME)" "pxh-quoted"
    # A value read without its quotes goes back in a form `. .env` and Compose read the same: here a space in it.
    printf 'services: {}\n' >"$work/my extra.yml"
    printf '%s\n' "IMAGE_TAG=0.6.0-slim" "SECRET_KEY=abcdefghijklmnopqrstuvwxyz0123456789" "DATA_STORE=neo4j" \
      "NEO4J_PASSWORD=n" "MONGO_PASSWORD=m" "COMPOSE_PROFILES=graph-neo4j" "APP_MEMORY_LIMIT=${q}12 G${q}" \
      "PIPESHUB_COMPOSE_OVERRIDES=${q}my extra.yml${q}" >"$work/.env"
    out="$(reconfigure)"; rc=$?
    check_exact "--reconfigure with ${q}-quoted values that hold a space exits 0" "$rc" "0"
    (set -e; . "$work/.env") >/dev/null 2>&1 && pass "the rewritten .env sources cleanly (${q})" || fail "the rewritten .env sources cleanly (${q})"
    check_exact "APP_MEMORY_LIMIT reads back the same (${q})" "$(reads APP_MEMORY_LIMIT)" "12 G"
    check_exact "PIPESHUB_COMPOSE_OVERRIDES reads back the same (${q})" "$(reads PIPESHUB_COMPOSE_OVERRIDES)" "my extra.yml"
    # A leading space is part of the value (the file is found with it), so it is written back, not trimmed.
    printf 'services: {}\n' >"$work/ extra.yml"
    printf '%s\n' "IMAGE_TAG=0.6.0-slim" "SECRET_KEY=abcdefghijklmnopqrstuvwxyz0123456789" "DATA_STORE=neo4j" \
      "NEO4J_PASSWORD=n" "MONGO_PASSWORD=m" "COMPOSE_PROFILES=graph-neo4j" "PIPESHUB_COMPOSE_OVERRIDES=${q} extra.yml${q}" >"$work/.env"
    out="$(reconfigure)"; rc=$?
    check_exact "--reconfigure with a ${q}-quoted leading space exits 0" "$rc" "0"
    check_exact "the leading space reads back exactly (${q})" "$(reads PIPESHUB_COMPOSE_OVERRIDES)" " extra.yml"
    # SECRET_KEY_PREVIOUS=${q}${q} is no rotation under way: a hardened install moves the weak key there and makes a new one.
    for mode in --reconfigure --upgrade; do
      printf '%s\n' "IMAGE_TAG=0.6.0-slim" "SECRET_KEY=your_random_encryption_secret_key" "SECRET_KEY_PREVIOUS=${q}${q}" \
        "DATA_STORE=neo4j" "NEO4J_PASSWORD=n" "MONGO_PASSWORD=m" "COMPOSE_PROFILES=graph-neo4j" "PIPESHUB_HARDENED=true" >"$work/.env"
      out="$(cd "$work" && PATH="$nodocker:$PATH" bash ./install.sh $mode --yes --print-env-only </dev/null 2>&1)"; rc=$?
      check_exact "SECRET_KEY_PREVIOUS=${q}${q} with a weak key rotates on $mode (exit 0)" "$rc" "0"
      check_exact "the weak key becomes SECRET_KEY_PREVIOUS ($mode, ${q})" "$(reads SECRET_KEY_PREVIOUS)" "your_random_encryption_secret_key"
      [[ "$(reads SECRET_KEY)" =~ ^[0-9a-f]{64}$ ]] && pass "and SECRET_KEY is new ($mode, ${q})" || fail "and SECRET_KEY is new ($mode, ${q})"
    done
  done
)

echo "== Security profile: an upstream .env upgraded, opted in, a fresh install (--print-env-only, R51-COMPAT) =="
(
  # This release's image (the stub docker below has no labels to read); the older image has its own block below.
  export PIPESHUB_IMAGE_CAPABILITIES="sandbox-broker,secret-key-file,agent-harness"
  work="$TMP_ROOT/profile-upgrade"; mkdir -p "$work"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$work/"
  nodocker="$work/nodocker"; mkdir -p "$nodocker"
  printf '#!/bin/sh\n[ "$1" = volume ] && exit 1\nexit 0\n' >"$nodocker/docker"; chmod +x "$nodocker/docker"
  rnd() { head -c "$1" /dev/urandom | od -An -tx1 | tr -d ' \n'; }
  # The keys upstream main's install.sh --yes writes (no KAFKA_PASSWORD, SANDBOX_MODE, APP_BIND_ADDRESS, sandbox keys);
  # SECRET_KEY is the template's placeholder, as a hand-made upstream .env has it.
  upstream_env() {
    printf '%s\n' "DEPLOY_TYPE=slim" "IMAGE_TAG=0.9.0" "IMAGE_SOURCE=prebuilt" "SANDBOX_DOCKER_IMAGE=" \
      "PIPESHUB_SKIP_SLACKBOT=false" "COMPOSE_PROJECT_NAME=pxh-r51-upstream" "COMPOSE_PROFILES=graph-neo4j,sandbox" \
      "NODE_ENV=production" "LOG_LEVEL=info" "SECRET_KEY=your_random_encryption_secret_key" "ROTATE_SIGNING_SECRETS=" \
      "FRONTEND_PUBLIC_URL=" "APP_PORT=3000" "DATA_STORE=neo4j" "NEO4J_USERNAME=neo4j" "NEO4J_PASSWORD=$(rnd 8)" \
      "NEO4J_DATABASE=neo4j" "KV_STORE_TYPE=redis" "MESSAGE_BROKER=redis" "REDIS_PASSWORD=$(rnd 8)" \
      "MONGO_USERNAME=admin" "MONGO_PASSWORD=$(rnd 8)" "QDRANT_API_KEY=$(rnd 10)"
  }
  upgrade() { (cd "$work" && PATH="$nodocker:$PATH" bash ./install.sh --upgrade --print-env-only </dev/null 2>&1); }
  keys() { grep -E '^[A-Z_]+=' "$1" | cut -d= -f1 | sort -u; }
  val() { grep -E "^$1=" "$work/.env" | tail -1 | cut -d= -f2-; }

  upstream_env >"$work/.env"; cp "$work/.env" "$work/env.before"
  out="$(upgrade)"; rc=$?
  check "the upstream .env upgrades (exit 0)" "$rc" "0"
  check "the compatibility profile is written down" "$(cat "$work/.env")" $'\nPIPESHUB_HARDENED=false'
  check "and said" "$out" "Security profile: compatibility"
  check "and how to opt in" "$out" "PIPESHUB_HARDENED=true ./install.sh --upgrade"
  check "the weak SECRET_KEY is kept (rollback reads it)" "$(val SECRET_KEY)" "your_random_encryption_secret_key"
  [[ -z "$(val SECRET_KEY_PREVIOUS)" ]] && pass "no SECRET_KEY_PREVIOUS" || fail "no SECRET_KEY_PREVIOUS"
  [[ -z "$(val APP_BIND_ADDRESS)" ]] && pass "no bind address: every interface, as before" || fail "no bind address: every interface, as before"
  check "summary says every interface" "$out" "0.0.0.0:3000 (every interface"
  # The harness switch is on by default (ADR-OPS-06 as amended 2026-11-20), but its default is not a request: code
  # execution stays on docker and no broker starts until the operator opts in (ADR-OPS-07).
  check "code execution stays on docker" "$out" "SANDBOX_MODE=docker (the app"
  check "written down" "$(val SANDBOX_MODE)" "docker"
  check "and no broker starts" "$(val COMPOSE_PROFILES)" "graph-neo4j,sandbox"
  check "and how to move to the broker is said" "$out" "PIPESHUB_AGENT_HARNESS=on ./install.sh --upgrade"
  [[ "$(val KAFKA_PASSWORD)" =~ ^[a-f0-9]{48}$ ]] && pass "credentials healed (invisible)" || fail "credentials healed (invisible)"
  [[ "$(val DOCKER_PROXY_TOKEN)" =~ ^[a-f0-9]{64}$ ]] && pass "docker mode: the app gets its proxy token" || fail "docker mode: the app gets its proxy token"
  check "the harness is written on (the default; Labs keeps it off for every org)" "$(val AGENT_HARNESS_WORKER_ENABLED)" "true"
  cp "$work/.env" "$work/env.compat"
  upgrade >/dev/null
  diff -q "$work/env.compat" "$work/.env" >/dev/null && pass "a second upgrade changes nothing" || fail "a second upgrade changes nothing"

  if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
    for envf in env.before env.compat; do
      # Before and after the upgrade alike: docker code execution through the proxy, no broker.
      expected="0.0.0.0 false docker docker-socket-proxy"
      rendered="$(env -i PATH="$PATH" HOME="${HOME:-/tmp}" docker compose -f "$work/docker-compose.yml" -p pxh-r51-render \
        --env-file "$work/$envf" config --format json 2>&1)"; rc=$?
      check "plain compose renders the $envf .env (exit 0)" "$rc" "0"
      summary="$(printf '%s' "$rendered" | python3 -c 'import json,sys
d=json.load(sys.stdin)["services"]; a=d["pipeshub-ai"]
print(a["ports"][0]["host_ip"], a["environment"]["PIPESHUB_HARDENED"], a["environment"]["SANDBOX_MODE"],
      ",".join(sorted(set(d) & {"sandbox-broker","egress-proxy","docker-socket-proxy"})))' 2>&1)"
      check "it publishes every interface, compatibility, docker code execution ($envf)" "$summary" "$expected"
    done
  else
    pass "docker compose is not installed: render skipped"
  fi

  # The operator opts in: exactly the documented set changes.
  cp "$work/env.compat" "$work/.env"
  out="$(cd "$work" && PIPESHUB_HARDENED=true PATH="$nodocker:$PATH" bash ./install.sh --upgrade --print-env-only </dev/null 2>&1)"
  changed="$(diff <(grep -E '^[A-Z_]+=' "$work/env.compat" | sort) <(grep -E '^[A-Z_]+=' "$work/.env" | sort) \
    | grep -E '^[<>]' | sed -E 's/^[<>] ([A-Z_]+)=.*/\1/' | sort -u | tr '\n' ' ')"
  # SANDBOX_MODE=docker stays written until the broker is healthy (migrate_sandbox_to_broker).
  check "the opt-in changes exactly the profiles, the security profile, the key and the bind address" "$changed" \
    "APP_BIND_ADDRESS COMPOSE_PROFILES PIPESHUB_HARDENED SECRET_KEY SECRET_KEY_PREVIOUS "
  [[ "$changed" == "APP_BIND_ADDRESS COMPOSE_PROFILES PIPESHUB_HARDENED SECRET_KEY SECRET_KEY_PREVIOUS " ]] \
    && pass "and nothing else" || fail "and nothing else ($changed)"
  check "hardened" "$(val PIPESHUB_HARDENED)" "true"
  check "the weak key is retired to SECRET_KEY_PREVIOUS" "$(val SECRET_KEY_PREVIOUS)" "your_random_encryption_secret_key"
  check "the app port stays on every interface, as it was, now written down" "$(val APP_BIND_ADDRESS)" "0.0.0.0"
  check "and the summary says it was kept" "$out" "kept as before the hardened profile (APP_BIND_ADDRESS=0.0.0.0"
  check "the broker's profile starts for the move" "$(val COMPOSE_PROFILES)" "graph-neo4j,sandbox,sandbox-broker"
  check "code execution moves to the broker once it is healthy" "$out" "moving to the sandbox broker"
  cp "$work/env.compat" "$work/.env"
  out="$(cd "$work" && PIPESHUB_HARDENED=true PIPESHUB_BIND_ADDRESS=127.0.0.1 PATH="$nodocker:$PATH" bash ./install.sh --upgrade --print-env-only </dev/null 2>&1)"
  check "PIPESHUB_BIND_ADDRESS still decides the bind when switching" "$(val APP_BIND_ADDRESS)" "127.0.0.1"
  if [[ "$out" == *"kept as before the hardened profile"* ]]; then fail "and nothing is said to be kept"; else pass "and nothing is said to be kept"; fi

  # MongoDB's volume holds the root user but .env has no MONGO_PASSWORD: the hardened MongoDB could not start. The switch
  # stops before it writes .env or stops anything. The stub logs every docker call. RUNNING is what `docker ps -q` lists
  # (running containers), ALL what `docker ps -aq` lists; COUNT is what mongosh answers (unset: mongosh fails).
  mongobin="$work/mongobin"; mkdir -p "$mongobin"
  cat >"$mongobin/docker" <<'STUB'
#!/usr/bin/env bash
printf '%s\n' "$*" >>"$DOCKER_LOG"
case "$1 $2" in
  "volume inspect") [[ "$3" == *_mongodb_data && -z "${NOVOL:-}" ]] && exit 0; exit 1 ;;
  "ps -q") [[ "$*" == *service=mongodb* ]] && printf '%s' "${RUNNING:-}"; exit 0 ;;
  "ps -aq") [[ "$*" == *service=mongodb* ]] && printf '%s' "${ALL:-}"; exit 0 ;;
  "inspect --format") printf 'PATH=/usr/bin\nMONGO_INITDB_ROOT_PASSWORD=%s\n' "${ROOTPW:-}"; exit 0 ;;
esac
[[ "$1" == compose && "$*" == *"--images mongodb"* ]] && { echo mongo:8; exit 0; }
if [[ "$1" == exec && "$*" == *mongosh* ]]; then
  [[ "$*" == *ping* ]] && exit 0
  [[ -n "${COUNT+set}" ]] || exit 1
  # Compose strips .env's quotes, so a quoted name (MONGO_USERNAME="admin") is a user no volume holds.
  [[ "$*" == *'PXH_MONGO_USER="'* ]] && { echo 0; exit 0; }
  echo "$COUNT"; exit 0
fi
exit 0
STUB
  chmod +x "$mongobin/docker"
  cp "$work/env.compat" "$work/.env"; sed -i.bak 's/^MONGO_PASSWORD=.*/MONGO_PASSWORD=/' "$work/.env"; cp "$work/.env" "$work/env.nomongo"
  export DOCKER_LOG="$work/docker.log"
  switch() { : >"$DOCKER_LOG"; rc=0; out="$(cd "$work" && PIPESHUB_HARDENED=true PATH="$mongobin:$PATH" bash ./install.sh --upgrade "$@" --print-env-only </dev/null 2>&1)" || rc=$?; }
  launched() { grep -E '(^| )(stop|down|rm|run|up|start)( |$)' "$DOCKER_LOG" | tr '\n' ';'; }

  export RUNNING=$'mongo-1\n' ALL=$'mongo-1\n' COUNT=1; switch
  check "a MongoDB user without MONGO_PASSWORD stops the switch" "$rc:$out" "MongoDB already has a user 'admin' but MONGO_PASSWORD"
  check "and says nothing was changed" "$out" "Nothing was changed"
  diff -q "$work/env.nomongo" "$work/.env" >/dev/null && pass "and .env is as it was" || fail "and .env is as it was ($(diff "$work/env.nomongo" "$work/.env" | tr '\n' ' '))"
  check_exact "and no container was stopped or started" "$(launched)" ""
  [[ "$rc" -ne 0 ]] && pass "and it exits non-zero" || fail "and it exits non-zero"

  # A new --version is saved only once the switch goes ahead: refused here, a later plain --upgrade must not pull it.
  switch --version 9.9.9
  check "--upgrade --version: a MongoDB user without MONGO_PASSWORD stops the switch" "$rc:$out" "MongoDB already has a user 'admin'"
  cmp -s "$work/env.nomongo" "$work/.env" && pass "and .env is byte-identical, the new tag unsaved" \
    || fail "and .env is byte-identical, the new tag unsaved ($(diff "$work/env.nomongo" "$work/.env" | tr '\n' ' '))"
  check_exact "and no container was stopped or started" "$(launched)" ""

  # A quoted MONGO_USERNAME is the user Compose starts MongoDB with, unquoted: the preflight asks for that user.
  sed -i.bak 's/^MONGO_USERNAME=.*/MONGO_USERNAME="admin"/' "$work/.env"; cp "$work/.env" "$work/env.quoted"; switch
  check "a quoted MONGO_USERNAME whose user exists stops the switch" "$rc:$out" "MongoDB already has a user 'admin' but"
  cmp -s "$work/env.quoted" "$work/.env" && pass "and .env is as it was" || fail "and .env is as it was"
  check_exact "and no container was stopped or started" "$(launched)" ""
  cp "$work/env.nomongo" "$work/.env"

  # A read that fails is not "a user exists": no password advice (it would keep the root user from ever being added).
  unset COUNT; switch
  check "an unreadable MongoDB volume stops the switch" "$rc:$out" "Could not read the MongoDB volume"
  [[ "$out" != *"Set that user's password"* && "$out" != *"as MONGO_PASSWORD"* ]] && pass "and gives no password advice" \
    || fail "and gives no password advice"
  diff -q "$work/env.nomongo" "$work/.env" >/dev/null && pass "and .env is as it was" || fail "and .env is as it was"
  check_exact "and no container was stopped or started" "$(launched)" ""
  [[ "$rc" -ne 0 ]] && pass "and it exits non-zero" || fail "and it exits non-zero"

  # The newest container is stopped while an older one runs: the running one answers, and no probe opens the volume it holds.
  export RUNNING=$'mongo-old\n' ALL=$'mongo-new\nmongo-old\n' COUNT=1; switch
  check "the running MongoDB is the one asked" "$(grep mongosh "$DOCKER_LOG")" "exec -e PXH_MONGO_USER=admin mongo-old mongosh"
  [[ "$(grep -c 'mongo-new' "$DOCKER_LOG")" == 0 ]] && pass "not the stopped newer one" || fail "not the stopped newer one"
  check_exact "and no probe was started" "$(launched)" ""

  # A MongoDB still running from a start that had MONGO_PASSWORD refuses the anonymous count, and has its root user: the
  # operator is told to set the password, not to retry. The password is tested, never printed.
  export RUNNING=$'mongo-1\n' ALL=$'mongo-1\n' ROOTPW=s3cret-root-pw; unset COUNT; switch
  check "a running MongoDB with a root password is a user, not unreadable" "$rc:$out" "MongoDB already has a user 'admin'"
  [[ "$out" != *"s3cret-root-pw"* ]] && pass "and its password is not printed" || fail "and its password is not printed"
  diff -q "$work/env.nomongo" "$work/.env" >/dev/null && pass "and .env is as it was" || fail "and .env is as it was"
  export ROOTPW=""

  # --print-env-only starts no container: with none running, the check waits for the launch and says so.
  export RUNNING="" ALL=$'mongo-1\n' COUNT=2; switch
  check "print-only, nothing running: it switches (exit 0)" "$rc" "0"
  check_exact "and starts no container" "$(launched)" ""
  check "and says the check runs at launch" "$out" "checked when PipesHub is launched"
  # A plain `docker compose up` would skip that check, and the hardened MongoDB would refuse to start.
  check "and starts it with install.sh, which runs the check" "$out" "&& ./install.sh --upgrade"
  check "saying why" "$out" "which docker compose up does not"
  [[ "$out" != *" up -d"* ]] && pass "not with a plain docker compose up" || fail "not with a plain docker compose up"
  check "hardened then" "$(val PIPESHUB_HARDENED)" "true"
  cp "$work/env.nomongo" "$work/.env"

  # A running MongoDB without a user answers none, and the switch goes ahead: its root user is still to be added, which
  # only install.sh does, so that is what print-only tells the operator to run.
  export RUNNING=$'mongo-1\n' ALL=$'mongo-1\n' COUNT=0; switch
  check "print-only, a running MongoDB with no user: it switches (exit 0)" "$rc" "0"
  check_exact "and starts no container" "$(launched)" ""
  check "and starts it with install.sh, which adds the root user" "$out" "&& ./install.sh --upgrade"
  [[ "$out" != *" up -d"* ]] && pass "not with a plain docker compose up" || fail "not with a plain docker compose up"
  # The printed directory is quoted for the shell, so a path with a space can be pasted as it is.
  cp "$work/env.nomongo" "$work/.env"; spaced="$TMP_ROOT/pipeshub dir"; ln -s "$work" "$spaced"
  export RUNNING=""; : >"$DOCKER_LOG"; rc=0
  out="$(cd "$spaced" && PIPESHUB_HARDENED=true PATH="$mongobin:$PATH" bash ./install.sh --upgrade --print-env-only </dev/null 2>&1)" || rc=$?
  check "a directory with a space is printed quoted for the shell" "$rc:$out" "0:"
  check "as cd $(printf '%q' "$spaced")" "$out" "cd $(printf '%q' "$spaced") && ./install.sh --upgrade"
  rm -f "$spaced"
  cp "$work/env.nomongo" "$work/.env"

  # No MongoDB volume yet: a fresh data directory creates its root user from MONGO_PASSWORD, so print-only writes one
  # into .env (32 hex characters, as the wizard does, never shown) and prints the usual compose command.
  export NOVOL=1 RUNNING=""; switch
  check "print-only, no MongoDB volume: it switches (exit 0)" "$rc" "0"
  [[ "$(val MONGO_PASSWORD)" =~ ^[a-f0-9]{32}$ ]] && pass "and writes a MONGO_PASSWORD for the new volume" \
    || fail "and writes a MONGO_PASSWORD for the new volume"
  [[ "$out" != *"$(val MONGO_PASSWORD)"* ]] && pass "without printing it" || fail "without printing it"
  check "and prints the compose command" "$out" " up -d"
  [[ "$out" != *"&& ./install.sh --upgrade"* ]] && pass "not install.sh" || fail "not install.sh"
  check_exact "and starts no container" "$(launched)" ""
  unset NOVOL; cp "$work/env.nomongo" "$work/.env"

  # STORE_AUTH_CHECK=warn starts MongoDB without a password: nothing is pending, so the compose command stays.
  printf 'STORE_AUTH_CHECK="warn"\n' >>"$work/.env"
  export RUNNING=$'mongo-1\n' COUNT=0; switch
  check "print-only with STORE_AUTH_CHECK=warn prints the compose command" "$rc:$out" "0:"
  check "as docker compose up" "$out" " up -d"
  [[ "$out" != *"&& ./install.sh --upgrade"* ]] && pass "not install.sh" || fail "not install.sh"
  check_exact "and writes no MONGO_PASSWORD" "$(val MONGO_PASSWORD)" ""
  cp "$work/env.nomongo" "$work/.env"

  # STORE_AUTH_CHECK=warn starts the hardened MongoDB without authentication (the compose entrypoint), so the switch warns
  # and goes on, as the app and the container do.
  printf 'STORE_AUTH_CHECK=warn\n' >>"$work/.env"; cp "$work/.env" "$work/env.warn"
  export RUNNING=$'mongo-1\n' COUNT=1; switch
  check "STORE_AUTH_CHECK=warn: a user without MONGO_PASSWORD does not stop the switch (exit 0)" "$rc" "0"
  check "and says it starts without authentication" "$out" "STORE_AUTH_CHECK=warn starts it without"
  check "hardened then" "$(val PIPESHUB_HARDENED)" "true"
  cp "$work/env.warn" "$work/.env"; unset COUNT; switch
  check "STORE_AUTH_CHECK=warn: an unreadable volume does not stop it either (exit 0)" "$rc" "0"
  cp "$work/env.nomongo" "$work/.env"
  export RUNNING=$'mongo-1\n' COUNT=1
  rc=0; out="$(cd "$work" && PATH="$mongobin:$PATH" bash ./install.sh --upgrade --print-env-only </dev/null 2>&1)" || rc=$?
  check "the compatibility profile is not stopped by it (exit 0)" "$rc" "0"
  unset DOCKER_LOG RUNNING ALL COUNT

  # An .env this branch's installer wrote before the switch: it ran hardened, and keeps doing so.
  { upstream_env | grep -v '^SECRET_KEY='; echo "SECRET_KEY=$(rnd 32)"; echo "SANDBOX_MODE=broker"
    echo "SANDBOX_BROKER_COMPONENT_KEY=$(rnd 32)"; echo "APP_BIND_ADDRESS=127.0.0.1"; echo "DOCKER_PROXY_TOKEN=$(rnd 32)"
    echo "COMPOSE_PROFILES=graph-neo4j,sandbox"; } >"$work/.env"
  upgrade >/dev/null
  check "an earlier hardened .env stays hardened" "$(val PIPESHUB_HARDENED)" "true"
  check "and on the broker" "$(val SANDBOX_MODE)" "broker"
  check "with the broker's profile" "$(val COMPOSE_PROFILES)" "graph-neo4j,sandbox,sandbox-broker"
  [[ -z "$(val DOCKER_PROXY_TOKEN)" ]] && pass "and no app token the proxy would accept" || fail "and no app token the proxy would accept"

  # A fresh install.
  rm -f "$work/.env"
  out="$(cd "$work" && PATH="$nodocker:$PATH" bash ./install.sh --yes --print-env-only </dev/null 2>&1)"; rc=$?
  check "a fresh install writes its .env (exit 0)" "$rc" "0"
  check "a fresh install is hardened" "$(val PIPESHUB_HARDENED)" "true"
  check "on the broker" "$(val SANDBOX_MODE)" "broker"
  check "with the broker's profile" "$(val COMPOSE_PROFILES)" ",sandbox,sandbox-broker"
  check "bound to this machine" "$(val APP_BIND_ADDRESS)" "127.0.0.1"
  [[ -z "$(val DOCKER_PROXY_TOKEN)" ]] && pass "no app proxy token on the broker" || fail "no app proxy token on the broker"
  sk="$(val SECRET_KEY)"; [[ ${#sk} -ge 32 ]] && pass "a random SECRET_KEY" || fail "a random SECRET_KEY"
)

echo "== A reused .env honours --build and PIPESHUB_IMAGE_SOURCE (--print-env-only) =="
(
  export PIPESHUB_IMAGE_CAPABILITIES="sandbox-broker,secret-key-file,agent-harness"
  repo="$TMP_ROOT/image-source"; work="$repo/deployment/docker-compose"; mkdir -p "$work"
  cp "$INNER_INSTALLER" "$work/install.sh"; cp "$COMPOSE_DIR/docker-compose.yml" "$work/"; : >"$repo/Dockerfile"
  nodocker="$work/nodocker"; mkdir -p "$nodocker"
  printf '#!/bin/sh\n[ "$1" = volume ] && exit 1\nexit 0\n' >"$nodocker/docker"; chmod +x "$nodocker/docker"
  val() { grep -E "^$1=" "$work/.env" | tail -1 | cut -d= -f2-; }
  printf '%s\n' "DEPLOY_TYPE=slim" "IMAGE_TAG=0.9.0" "IMAGE_SOURCE=prebuilt" "COMPOSE_PROJECT_NAME=pxh-image-source" \
    "COMPOSE_PROFILES=graph-neo4j,sandbox" "SECRET_KEY=$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')" \
    "APP_PORT=3000" "DATA_STORE=neo4j" "KV_STORE_TYPE=redis" "MESSAGE_BROKER=redis" \
    "PIPESHUB_APP_PINNED=pipeshubai/pipeshub-ai@sha256:0a0a" "PIPESHUB_SANDBOX_PINNED=pipeshubai/pipeshub-sandbox@sha256:0b0b" >"$work/.env"

  rc=0; out="$(cd "$work" && PATH="$nodocker:$PATH" bash ./install.sh --build --enable-engines --yes </dev/null 2>&1)" || rc=$?
  check "--build with only an engine change is refused" "$out" "Add --upgrade to this command"
  if [[ "$rc" -ne 0 ]]; then pass "and exits non-zero"; else fail "and exits non-zero"; fi
  check "and leaves the source and pins as they were" "$(val IMAGE_SOURCE) $(val PIPESHUB_APP_PINNED)" "prebuilt pipeshubai/pipeshub-ai@sha256:0a0a"

  out="$(cd "$work" && PATH="$nodocker:$PATH" bash ./install.sh --upgrade --build --print-env-only </dev/null 2>&1)"
  check "--upgrade --build builds" "$out" "up -d --build"
  check "and says the source changed" "$out" "Image source: prebuilt -> local"
  check "and saves it" "$(val IMAGE_SOURCE)" "local"
  check "and drops the release's pins, which the printed build would read" "[$(val PIPESHUB_APP_PINNED)][$(val PIPESHUB_SANDBOX_PINNED)]" "[][]"
  check "and tags the build local, not over the pulled release" "$(val IMAGE_TAG)" "local"
  out="$(cd "$work" && PATH="$nodocker:$PATH" bash ./install.sh --upgrade --print-env-only </dev/null 2>&1)"
  check "a later plain --upgrade keeps building" "$out" "up -d --build"
  out="$(cd "$work" && PIPESHUB_IMAGE_SOURCE=prebuilt PATH="$nodocker:$PATH" bash ./install.sh --upgrade --version 0.9.0 --print-env-only </dev/null 2>&1)"
  if [[ "$out" == *"up -d --build"* ]]; then fail "PIPESHUB_IMAGE_SOURCE=prebuilt goes back to pulling"; else pass "PIPESHUB_IMAGE_SOURCE=prebuilt goes back to pulling"; fi
  check "and saves that" "$(val IMAGE_SOURCE)" "prebuilt"
  out="$(cd "$work" && PATH="$nodocker:$PATH" bash ./install.sh --build --print-env-only </dev/null 2>&1)"
  check "a plain reuse with --build builds too" "$out" "up -d --build"
  (cd "$work" && PATH="$nodocker:$PATH" bash ./install.sh --reconfigure --yes --print-env-only </dev/null >/dev/null 2>&1)
  check_exact "--reconfigure --yes keeps building this checkout" "$(val IMAGE_SOURCE) $(val IMAGE_TAG)" "local local"
  (cd "$work" && PIPESHUB_IMAGE_SOURCE=prebuilt PATH="$nodocker:$PATH" bash ./install.sh --reconfigure --yes --print-env-only </dev/null >/dev/null 2>&1)
  check_exact "and going back to pulling does not pull the build's tag" "$(val IMAGE_SOURCE) $(val IMAGE_TAG)" "prebuilt slim"
  # A launch run checks the host port, which a real stack on this machine may hold.
  sed -i.bak -e 's/^IMAGE_SOURCE=.*/IMAGE_SOURCE=prebuilt/' -e 's/^APP_PORT=.*/APP_PORT=47391/' "$work/.env"; before="$(cat "$work/.env")"
  out="$(cd "$work" && printf 'n\n' | PATH="$nodocker:$PATH" bash ./install.sh --build 2>&1)" || true
  check "a declined launch says so" "$out" "Aborted"
  if [[ "$(cat "$work/.env")" == "$before" ]]; then pass "and saves nothing of the switch"; else fail "and saves nothing of the switch"; fi
  sed -i.bak 's/^IMAGE_SOURCE=.*/IMAGE_SOURCE=prebuilt/' "$work/.env"; rm -f "$repo/Dockerfile"
  rc=0; out="$(cd "$work" && PATH="$nodocker:$PATH" bash ./install.sh --upgrade --build --print-env-only </dev/null 2>&1)" || rc=$?
  check "--build outside the repository is refused" "$out" "Dockerfile not found"
  if [[ "$rc" -ne 0 ]]; then pass "and exits non-zero"; else fail "and exits non-zero"; fi
  check "and leaves the source as it was" "$(val IMAGE_SOURCE)" "prebuilt"

  # Back from a local build, whose tag no registry has.
  : >"$repo/Dockerfile"
  sed -i.bak -e 's/^IMAGE_SOURCE=.*/IMAGE_SOURCE=local/' -e 's/^IMAGE_TAG=.*/IMAGE_TAG=local/' "$work/.env"
  rc=0; out="$(cd "$work" && PIPESHUB_IMAGE_SOURCE=prebuilt PATH="$nodocker:$PATH" bash ./install.sh --upgrade --print-env-only </dev/null 2>&1)" || rc=$?
  check "pulling a local build's tag is refused" "$out" "Pass --upgrade --version with the release to pull"
  if [[ "$rc" -ne 0 ]]; then pass "and exits non-zero"; else fail "and exits non-zero"; fi
  check "and leaves the source as it was" "$(val IMAGE_SOURCE)" "local"
  # Without --upgrade, --version is not applied to a reused .env, so it cannot stand in for the saved tag.
  rc=0; out="$(cd "$work" && PIPESHUB_IMAGE_SOURCE=prebuilt PATH="$nodocker:$PATH" bash ./install.sh --version latest --print-env-only </dev/null 2>&1)" || rc=$?
  check "--version without --upgrade is refused too" "$out" "Pass --upgrade --version"
  if [[ "$rc" -ne 0 ]]; then pass "and exits non-zero"; else fail "and exits non-zero"; fi
  check "and leaves the source and tag as they were" "$(val IMAGE_SOURCE) $(val IMAGE_TAG)" "local local"
  out="$(cd "$work" && PIPESHUB_IMAGE_SOURCE=prebuilt PATH="$nodocker:$PATH" bash ./install.sh --upgrade --version 0.9.0 --print-env-only </dev/null 2>&1)"
  check "with --version it pulls that release" "$(val IMAGE_SOURCE) $(val IMAGE_TAG)" "prebuilt 0.9.0"
)

# Order, which the --print-env-only runs above cannot reach.
upgrade_block="$(awk '/^if \$FLAG_UPGRADE; then$/{p=1} p{print} p&&/^elif /{exit}' "$INNER_INSTALLER")"
src_at="$(grep -n 'apply_requested_image_source' <<<"$upgrade_block" | sed -n 1p | cut -d: -f1)"
eng_at="$(grep -n 'engines_check_upgrade' <<<"$upgrade_block" | sed -n 1p | cut -d: -f1)"
if [[ -n "$src_at" && -n "$eng_at" && "$src_at" -lt "$eng_at" ]]; then pass "--upgrade --build --enable-engines checks the build it asked for"
else fail "--upgrade --build --enable-engines checks the build it asked for ($src_at $eng_at)"; fi
# Each launch branch saves the switch only after Qdrant's backup prompt and MongoDB's checks, which can still stop the run.
saves="$(awk '/^  upgrade_qdrant_storage$/{q=NR} /^  prepare_mongo_for_launch$/{m=NR} /^  persist_requested_image_source$/ && q {print ((q<m && m<NR) ? "after" : "before"); q=m=0}' "$INNER_INSTALLER" | sort | uniq -c | tr -s ' ')"
check_exact "both launch branches save the source after the refusals" "$saves" " 2 after"
calls="$(grep -c '^ *persist_requested_image_source$' "$INNER_INSTALLER")"
check_exact "and only there, in --print-env-only and as something of the new version starts" "$calls" "4"
check "the switch survives the summary's re-read of .env" \
  "$(grep -A2 '^# Source .env so all variables are available for display' "$INNER_INSTALLER" | tail -1)" "export_requested_image_source"
pin_at="$(grep -n 'export PIPESHUB_APP_PINNED="" PIPESHUB_SANDBOX_PINNED=""' "$INNER_INSTALLER" | sed -n 1p | cut -d: -f1)"
build_at="$(grep -n 'build pipeshub-ai' "$INNER_INSTALLER" | sed -n 1p | cut -d: -f1)"
if [[ -n "$pin_at" && -n "$build_at" && "$pin_at" -lt "$build_at" ]]; then pass "the app pin is cleared before any build"; else fail "the app pin is cleared before any build ($pin_at vs $build_at)"; fi

echo "== App image capabilities: an image without the label is set up as upstream did (published before the broker) =="
(
  for fn in app_image_capabilities image_can sandbox_plan; do eval "$(extract_fn "$fn" "$INNER_INSTALLER")"; done
  eval "$(grep -E '^APP_IMAGE_CAPABILITIES_(LABEL|ALL)=' "$INNER_INSTALLER")"
  APP_IMAGE_REPO=pipeshubai/pipeshub-ai IMAGE_TAG=slim IMAGE_SOURCE=prebuilt
  unset PIPESHUB_IMAGE_CAPABILITIES
  capbin="$TMP_ROOT/capbin"; mkdir -p "$capbin"
  # docker: LOCAL is the local label (unset: no local copy), REGISTRY the registry's config JSON (unset: unreadable).
  cat >"$capbin/docker" <<'STUB'
#!/usr/bin/env bash
if [[ "$1 $2" == "image inspect" ]]; then [[ -n "${LOCAL+set}" ]] || exit 1; printf '%s\n' "$LOCAL"; exit 0; fi
if [[ "$1 $2 $3" == "buildx imagetools inspect" ]]; then [[ -n "${REGISTRY+set}" ]] || exit 1; printf '%s\n' "$REGISTRY"; exit 0; fi
exit 1
STUB
  chmod +x "$capbin/docker"
  caps() { PATH="$capbin:$PATH" app_image_capabilities; }
  check "the local image's label is read" "$(LOCAL='sandbox-broker,agent-harness' caps)" "sandbox-broker,agent-harness"
  check "a local image without the label is older" "$(LOCAL='<no value>' caps)" "none"
  check "the registry's label is read without pulling" \
    "$(REGISTRY='{"config":{"Labels":{"ai.pipeshub.capabilities": "sandbox-broker,secret-key-file"}}}' caps)" "sandbox-broker,secret-key-file"
  check "a registry image without the label is older" "$(REGISTRY='{"config":{"Labels":{"x":"y"}}}' caps)" "none"
  check "unreadable is unknown" "$(caps)" "unknown"
  check "a local build is this release's image" "$(IMAGE_SOURCE=local caps)" "$APP_IMAGE_CAPABILITIES_ALL"
  check "PIPESHUB_IMAGE_CAPABILITIES decides" "$(PIPESHUB_IMAGE_CAPABILITIES=none caps)" "none"
  image_can sandbox-broker unknown && pass "unknown assumes this release's image" || fail "unknown assumes this release's image"
  image_can sandbox-broker none && fail "an older image cannot run the broker" || pass "an older image cannot run the broker"
  check "hardened, but an image without the broker keeps docker" "$(sandbox_plan slim __unset__ true true false)" "docker"
  check "and an image with it migrates" "$(sandbox_plan slim __unset__ true true true)" "migrate"

  work="$TMP_ROOT/old-image"; mkdir -p "$work"
  cp "$INNER_INSTALLER" "$work/install.sh"; cp "$COMPOSE_DIR/docker-compose.yml" "$work/"
  nodocker="$work/nodocker"; mkdir -p "$nodocker"
  printf '#!/bin/sh\n[ "$1" = volume ] && exit 1\nexit 0\n' >"$nodocker/docker"; chmod +x "$nodocker/docker"
  val() { grep -E "^$1=" "$work/.env" | tail -1 | cut -d= -f2-; }
  out="$(cd "$work" && PIPESHUB_IMAGE_CAPABILITIES=none PATH="$nodocker:$PATH" bash ./install.sh --yes --print-env-only </dev/null 2>&1)"; rc=$?
  check "a fresh install on an older image writes its .env (exit 0)" "$rc" "0"
  check "it runs code on docker, as upstream did" "$(val SANDBOX_MODE)" "docker"
  check "with no broker" "$(val COMPOSE_PROFILES)" ",sandbox"
  [[ "$(val COMPOSE_PROFILES)" != *sandbox-broker* ]] && pass "no broker profile" || fail "no broker profile"
  check "and says why" "$out" "predates the sandbox broker"
  out="$(cd "$work" && PIPESHUB_IMAGE_CAPABILITIES=none PIPESHUB_HARDENED=true PATH="$nodocker:$PATH" bash ./install.sh --upgrade --print-env-only </dev/null 2>&1)"
  check "an opt-in on an older image does not move to the broker" "$(val SANDBOX_MODE)" "docker"
  [[ "$out" != *"moving to the sandbox broker"* ]] && pass "and says no move" || fail "and says no move"
  out="$(cd "$work" && PIPESHUB_IMAGE_CAPABILITIES=sandbox-broker,secret-key-file,agent-harness PIPESHUB_AGENT_HARNESS=on PATH="$nodocker:$PATH" bash ./install.sh --upgrade --print-env-only </dev/null 2>&1)"
  check "once the image has the broker, asking for the harness moves it" "$out" "moving to the sandbox broker"
)

echo "== A project without a mongodb service leaves an old MongoDB volume alone; a Compose error is named =="
(
  for fn in _unquote env_assignments get_existing_val env_unquoted external_store_override project_has_mongodb mongo_auth_enforced mongo_root_user_state \
            ensure_mongo_root_user migrate_mongo_to_replset; do
    extract_fn "$fn" "$INNER_INSTALLER"
  done >"$TMP_ROOT/mongo-less.sh"
  printf 'MONGO_PASSWORD=\n' >"$TMP_ROOT/mongo-less.env"
  # Runs one function as install.sh does (set -e, pipefail) with the MongoDB volume of an earlier install present.
  # SERVICES is what Compose lists; BROKEN makes every Compose command fail.
  run() {
    bash -c 'set -euo pipefail; source "$1"
      die() { echo "x $*"; exit 1; }; info() { :; }; warn() { :; }; error() { :; }; success() { :; }
      volume_exists() { return 0; }; mongo_container_ids() { :; }; mongo_probe_name() { echo probe; }; stop_mongo_probe() { :; }
      start_mongo_probe() { echo "probe $2"; exit 0; }
      docker() {
        [[ -z "${BROKEN:-}" ]] || return 1
        case "$*" in
          *"config --services") printf "%s\n" $SERVICES ;;
          *"config --images mongodb") [[ " $SERVICES " == *" mongodb "* ]] || return 1; echo mongo:test ;;
        esac
      }
      PROJECT_NAME=p; ENV_FILE="$2"; COMPOSE_FILE=c.yml; COMPOSE_FILES=(-f c.yml); FLAG_YES=true
      "$3"; echo returned' _ "$TMP_ROOT/mongo-less.sh" "$TMP_ROOT/mongo-less.env" "$1" 2>&1
  }
  for fn in migrate_mongo_to_replset ensure_mongo_root_user; do
    check_exact "$fn: no mongodb service, nothing to do" "$(SERVICES="postgres pipeshub-ai" run "$fn")" "returned"
    check_exact "$fn: with one, the volume is opened" "$(SERVICES="mongodb pipeshub-ai" run "$fn")" "probe mongo:test"
    check_exact "$fn: a Compose error is not silent" "$(BROKEN=1 run "$fn")" "x Could not resolve the MongoDB image from c.yml."
  done
  with_store_watch() { "$@"; }   # the watch beside a start has its own tests (installer_day2_test.sh)
  check_exact "the hardened check of a reused .env passes too" "$(SERVICES="postgres pipeshub-ai" run mongo_root_user_state)" "$(printf 'none\nreturned')"
)

echo "== The installer says that backups are off, and where to turn them on =="
(
  eval "$(extract_fn backup_notice "$INNER_INSTALLER")"
  BOLD=""; YELLOW=""; RESET=""; COMPOSE_PROFILES=graph-neo4j,sandbox; PIPESHUB_COMPOSE_OVERRIDES=""
  out="$(backup_notice)"
  check "a default install is told" "$out" "Backups are off:"
  check "and where to read on" "$out" "/BACKUP.md"
  check_exact "the guide and the script are there" "$(ls "$COMPOSE_DIR/BACKUP.md" "$COMPOSE_DIR/scripts/pipeshub-backup.sh" 2>/dev/null | wc -l | tr -d ' ')" "2"
  check "PostgreSQL only is sent to its backups" "$(PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-only.yml backup_notice)" "postgres/README.md"
  check "so is the postgres profile" "$(COMPOSE_PROFILES=graph-neo4j,postgres backup_notice)" "postgres/README.md"
  check_exact "nothing is said once the backup file is in use" \
    "$(PIPESHUB_COMPOSE_OVERRIDES=docker-compose.postgres-only.yml:docker-compose.postgres-backup.yml backup_notice)" ""
  check_exact "the end of the install prints it" "$(grep -c '^backup_notice$' "$INNER_INSTALLER")" "1"
)

echo "== PostgreSQL and its helpers have the app's log driver and limit =="
if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
  : >"$TMP_ROOT/pgbackrest.env"
  for v in ADMIN NODE CONNECTORS INDEXING QUERY JOBS MIGRATE BACKUP KV; do echo "PG_${v}_PASSWORD=x"; done >"$TMP_ROOT/log-limit.env"
  printf 'LOG_DRIVER=json-file\nLOG_MAX_SIZE=7m\nLOG_MAX_FILE=3\nPGBACKREST_ENV_FILE=%s\n' "$TMP_ROOT/pgbackrest.env" >>"$TMP_ROOT/log-limit.env"
  limits="$(cd "$COMPOSE_DIR" && env -i PATH="$PATH" HOME="${HOME:-/tmp}" COMPOSE_PROFILES='*' docker compose --env-file "$TMP_ROOT/log-limit.env" -p logs \
    -f docker-compose.yml -f docker-compose.postgres-only.yml -f docker-compose.postgres-backup.yml config --format json | python3 -c '
import json, sys
for name, s in json.load(sys.stdin)["services"].items():
    log = s.get("logging") or {}; opt = log.get("options") or {}
    print(name, log.get("driver"), opt.get("max-size"), opt.get("max-file"))')"
  for svc in pipeshub-ai postgres pgbouncer pipeshub-migrate pipeshub-placement pipeshub-fold pipeshub-upkeep postgres-exporter \
             pgbouncer-exporter pg-backup; do
    check_exact "$svc" "$(grep "^$svc " <<<"$limits")" "$svc json-file 7m 3"
  done
else
  pass "log limits (skipped: no docker compose here)"
fi

echo "== R50OFF-FU-2: an empty MONGO_PASSWORD on an existing volume gets a root user (mocked docker) =="
(
  for fn in get_existing_val _unquote env_unquoted persist_env_var gen_secret generate_mongo_password volume_exists mongo_container_ids \
            mongo_probe_name stop_mongo_probe start_mongo_probe mongo_user_count mongo_auth_enforced \
             project_has_mongodb mongo_root_user_state give_mongo_app_login ensure_mongo_root_user; do
    eval "$(extract_fn "$fn" "$INNER_INSTALLER")"
  done
  die() { printf 'x %s\n' "$*" >&2; exit 1; }
  info() { printf 'i %s\n' "$*"; }; warn() { printf 'w %s\n' "$*"; }; success() { printf 's %s\n' "$*"; }
  PROJECT_NAME=pxh-r51; COMPOSE_FILES=(-f /c/docker-compose.yml); ENV_FILE="$TMP_ROOT/mongo.env"; MONGO_PROBE_WAIT_SECS=2
  calls="$TMP_ROOT/mongo.calls"
  # users: what countDocuments answers. The password reaches mongosh only through the environment (-e).
  docker() {
    printf '%s\n' "$*" >>"$calls"
    case "$*" in
      "volume inspect pxh-r51_mongodb_data") [[ -z "${NOVOL:-}" ]]; return ;;
      ps*) return 0 ;;
      *"config --images mongodb") echo mongo:8.0.17 ;;
      *countDocuments*) echo "$MOCK_USERS" ;;
      *createUser*) [[ "$*" == *"PXH_MONGO_PASSWORD="* ]] || return 1 ;;
    esac
    return 0
  }
  unset MONGO_URI MONGO_USERNAME
  : >"$calls"; printf 'MONGO_PASSWORD=\nOTHER=1\n' >"$ENV_FILE"; MOCK_USERS=0
  out="$(ensure_mongo_root_user 2>&1; echo "PW=$MONGO_PASSWORD")"
  written="$(grep '^MONGO_PASSWORD=' "$ENV_FILE" | cut -d= -f2)"
  [[ "$written" =~ ^[a-f0-9]{48}$ ]] && pass "a password is generated and written" || fail "a password is generated and written"
  check "the root user is created on the volume" "$(cat "$calls")" "createUser"
  check "as root of admin" "$(cat "$calls")" 'roles: [{role: "root", db: "admin"}]'
  [[ "$(sed "s/PW=$written//" <<<"$out")" != *"$written"* ]] && pass "the password is never printed" || fail "the password is never printed"
  check "the shell carries it for Compose" "$out" "PW=$written"
  check "the app was stopped before the probe opened the volume" "$(cat "$calls")" "run -d --name pxh-r51-mongodb-rs-migrate"

  : >"$calls"; printf 'MONGO_PASSWORD=\n' >"$ENV_FILE"; MOCK_USERS=1
  out="$(ensure_mongo_root_user 2>&1)"
  check "a volume that already has the user is left without authentication" "$(cat "$ENV_FILE")" "MONGO_PASSWORD="
  [[ "$(grep -c createUser "$calls")" == 0 ]] && pass "and no user is created" || fail "and no user is created"
  check "and the operator is told" "$out" "keeps running without"

  : >"$calls"; printf 'MONGO_PASSWORD=\nSTORE_AUTH_CHECK=warn\n' >"$ENV_FILE"; MOCK_USERS=1
  out="$(PIPESHUB_HARDENED=true ensure_mongo_root_user 2>&1)"; rc=$?
  check "hardened with STORE_AUTH_CHECK=warn: an existing user is warned about, not refused (rc 0)" "$rc:$out" "0:"
  check "and the operator is told" "$out" "keeps running without"
  printf 'MONGO_PASSWORD=\n' >"$ENV_FILE"
  out="$(PIPESHUB_HARDENED=true ensure_mongo_root_user 2>&1)"; rc=$?
  check "hardened without it: refused" "$rc:$out" "1:"; check "with the password advice" "$out" "x MongoDB already has a user"
  MOCK_USERS=""; out="$(PIPESHUB_HARDENED=true ensure_mongo_root_user 2>&1)"; rc=$?
  check "an unreadable count stops a hardened launch" "$rc:$out" "1:"; check "as unreadable, with no password advice" "$out" "x Could not read the users"

  # Nothing running and a launch (not --print-env-only): a throwaway mongod reads the volume.
  : >"$calls"; printf 'MONGO_PASSWORD=\n' >"$ENV_FILE"; MOCK_USERS=0; FLAG_PRINT_ENV_ONLY=false
  check_exact "a launch reads the volume through a probe: no user" "$(mongo_root_user_state)" "none"
  check "with a throwaway mongod" "$(cat "$calls")" "run -d --name pxh-r51-mongodb-rs-migrate"
  MOCK_USERS=3; check_exact "a user" "$(mongo_root_user_state)" "user"
  : >"$calls"; FLAG_PRINT_ENV_ONLY=true
  check_exact "--print-env-only does not start one" "$(mongo_root_user_state)" "unchecked"
  [[ "$(grep -c '^run ' "$calls")" == 0 ]] && pass "no container started" || fail "no container started"

  # Compose reads .env's quotes away, so a quoted empty password (or STORE_AUTH_CHECK) is read as Compose reads it.
  for empty in '""' "''"; do
    FLAG_PRINT_ENV_ONLY=false; MOCK_USERS=0
    : >"$calls"; printf 'MONGO_PASSWORD=%s\n' "$empty" >"$ENV_FILE"
    check_exact "MONGO_PASSWORD=${empty} is no password to the preflight" "$(mongo_root_user_state)" "none"
    check "and it reads the volume" "$(cat "$calls")" "countDocuments"
    : >"$calls"; out="$(ensure_mongo_root_user 2>&1)"
    [[ "$(grep '^MONGO_PASSWORD=' "$ENV_FILE" | cut -d= -f2)" =~ ^[a-f0-9]{48}$ ]] \
      && pass "MONGO_PASSWORD=${empty}: the launch generates one, as for an absent password" \
      || fail "MONGO_PASSWORD=${empty}: the launch generates one, as for an absent password"
    check "and creates the root user" "$(cat "$calls")" "createUser"
    printf 'MONGO_PASSWORD=%s\n' "$empty" >"$ENV_FILE"; MOCK_USERS=1
    check_exact "MONGO_PASSWORD=${empty} with a user: the preflight sees the user" "$(mongo_root_user_state)" "user"
    out="$(PIPESHUB_HARDENED=true ensure_mongo_root_user 2>&1)"; rc=$?
    check "and a hardened launch refuses it, as for an absent password" "$rc:$out" "1:"
    for q in '"warn"' "'warn'"; do
      printf 'MONGO_PASSWORD=%s\nSTORE_AUTH_CHECK=%s\n' "$empty" "$q" >"$ENV_FILE"
      if mongo_auth_enforced true; then fail "STORE_AUTH_CHECK=${q} is warn"; else pass "STORE_AUTH_CHECK=${q} is warn"; fi
      out="$(PIPESHUB_HARDENED=true ensure_mongo_root_user 2>&1)"; rc=$?
      check "and with it a hardened launch warns instead (rc 0)" "$rc:$out" "0:"
    done
  done
  printf 'STORE_AUTH_CHECK="enforce"\n' >"$ENV_FILE"
  mongo_auth_enforced true && pass "a quoted enforce still enforces" || fail "a quoted enforce still enforces"

  # No volume yet, on the hardened profile: MongoDB's first start creates its root user from MONGO_PASSWORD, so the
  # launch writes one (32 hex characters, never printed) before it starts MongoDB; with warn, or on the compatibility
  # profile, MongoDB starts without one, as before.
  export NOVOL=1
  : >"$calls"; printf 'MONGO_PASSWORD=\nOTHER=1\n' >"$ENV_FILE"; MONGO_PASSWORD=""
  out="$(PIPESHUB_HARDENED=true ensure_mongo_root_user 2>&1; echo "PW=$MONGO_PASSWORD")"; rc=$?
  written="$(grep '^MONGO_PASSWORD=' "$ENV_FILE" | cut -d= -f2)"
  [[ "$written" =~ ^[a-f0-9]{32}$ ]] && pass "no volume, hardened: the launch writes a MONGO_PASSWORD" \
    || fail "no volume, hardened: the launch writes a MONGO_PASSWORD"
  check "and Compose gets it from the shell" "$out" "PW=$written"
  [[ "$(sed "s/PW=$written//" <<<"$out")" != *"$written"* ]] && pass "without printing it" || fail "without printing it"
  [[ "$(grep -c '^run ' "$calls")" == 0 ]] && pass "and opens no volume" || fail "and opens no volume"
  for setting in 'STORE_AUTH_CHECK=warn' "STORE_AUTH_CHECK='warn'"; do
    printf 'MONGO_PASSWORD=\n%s\n' "$setting" >"$ENV_FILE"; MONGO_PASSWORD=""
    PIPESHUB_HARDENED=true ensure_mongo_root_user >/dev/null 2>&1
    check_exact "no volume, ${setting}: no password is written" "$(grep '^MONGO_PASSWORD=' "$ENV_FILE")" "MONGO_PASSWORD="
  done
  printf 'MONGO_PASSWORD=\n' >"$ENV_FILE"; MONGO_PASSWORD=""
  PIPESHUB_HARDENED=false ensure_mongo_root_user >/dev/null 2>&1
  check_exact "no volume, compatibility profile: no password is written" "$(grep '^MONGO_PASSWORD=' "$ENV_FILE")" "MONGO_PASSWORD="
  unset NOVOL

  # --upgrade --store-users on a volume that needed its root user: the opt-in found no MongoDB password to give the app a
  # login under (store_user_credentials), so the repair that adds the root user gives the app its own login as well.
  : >"$calls"; printf 'MONGO_PASSWORD=\n' >"$ENV_FILE"; MONGO_PASSWORD=""; MOCK_USERS=0; MONGO_APP_PASSWORD=""; MONGO_APP_USERNAME=""
  out="$(FLAG_STORE_USERS=true ensure_mongo_root_user 2>&1; echo "APP=$MONGO_APP_USERNAME:$MONGO_APP_PASSWORD")"
  app_pw="$(grep '^MONGO_APP_PASSWORD=' "$ENV_FILE" | cut -d= -f2)"
  [[ "$app_pw" =~ ^[a-f0-9]{32}$ ]] && pass "--store-users with the root user repair: the app gets a MongoDB password" \
    || fail "--store-users with the root user repair: the app gets a MongoDB password"
  check_exact "and the login's name" "$(grep '^MONGO_APP_USERNAME=' "$ENV_FILE" | cut -d= -f2)" "pipeshub_app"
  check "and Compose gets both from the shell" "$out" "APP=pipeshub_app:$app_pw"
  [[ -n "$app_pw" && "$(sed "s/APP=pipeshub_app:$app_pw//" <<<"$out")" != *"$app_pw"* ]] && pass "without printing it" \
    || fail "without printing it"
  : >"$calls"; printf 'MONGO_PASSWORD=\n' >"$ENV_FILE"; MONGO_PASSWORD=""; MONGO_APP_PASSWORD=""; MONGO_APP_USERNAME=""
  FLAG_STORE_USERS=false ensure_mongo_root_user >/dev/null 2>&1
  check_exact "without --store-users the repair gives the app no login" "$(grep -c '^MONGO_APP_' "$ENV_FILE")" "0"

  : >"$calls"; printf 'MONGO_PASSWORD=set\n' >"$ENV_FILE"
  ensure_mongo_root_user >/dev/null 2>&1
  [[ ! -s "$calls" ]] && pass "a set MONGO_PASSWORD touches nothing" || fail "a set MONGO_PASSWORD touches nothing"
  grep -n '^ *ensure_mongo_root_user$' "$INNER_INSTALLER" >/dev/null && pass "the launch runs it" || fail "the launch runs it"
  heal="$(grep -n '^ *ensure_mongo_root_user$' "$INNER_INSTALLER" | cut -d: -f1)"
  conv="$(grep -n '^ *migrate_mongo_to_replset$' "$INNER_INSTALLER" | cut -d: -f1)"
  [[ -n "$heal" && -n "$conv" && "$heal" -lt "$conv" ]] && pass "before MongoDB restarts with a key" || fail "before MongoDB restarts with a key"
)

echo "== In-tree installer: record_qdrant_storage_version (real function, stubbed Docker) =="
(
  eval "$(extract_fn env_assignments "$INNER_INSTALLER")"; eval "$(extract_fn get_existing_val "$INNER_INSTALLER")"
  eval "$(extract_fn persist_env_var "$INNER_INSTALLER")"
  eval "$(extract_fn record_qdrant_storage_version "$INNER_INSTALLER")"
  info() { :; }; success() { :; }; warn() { echo "WARN $*"; }; sleep() { :; }
  ENV_FILE="$TMP_ROOT/rec.env"; PROJECT_NAME=rec; COMPOSE_FILES=(-f x.yml)
  QDRANT_MARKER=/qdrant/storage/.v; QDRANT_OPENED=/qdrant/storage/.o
  # MARKER_HOLDS / OPENED_HOLDS: what each record of the running Qdrant's volume holds.
  docker() { case "${*: -1}" in "$QDRANT_MARKER") echo "${MARKER_HOLDS:-}" ;; "$QDRANT_OPENED") echo "${OPENED_HOLDS:-}" ;; esac; }
  rec() { echo "QDRANT_STORAGE_VERSION=1.19.2" >"$ENV_FILE"; record_qdrant_storage_version; }
  out="$(QDRANT_TARGET_VERSION=1.20.2; MARKER_HOLDS=1.20.2; OPENED_HOLDS=1.19.2; rec)"
  check_exact "a start that wrote the marker but never finished opening leaves .env as it was" "$(cat "$ENV_FILE")" "QDRANT_STORAGE_VERSION=1.19.2"
  check "and says so" "$out" "WARN Qdrant 1.20.2 has not recorded a finished open"
  out="$(QDRANT_TARGET_VERSION=1.20.2; MARKER_HOLDS=1.20.2; OPENED_HOLDS=1.20.2; rec)"
  check_exact "a finished open is recorded in .env" "$(grep -c '^QDRANT_STORAGE_VERSION=1.20.2$' "$ENV_FILE") $(grep -c . <<<"$out" || true)" "1 0"
)

echo "== In-tree installer: upgrade_qdrant_storage (real function, stubbed Docker) =="
(
  eval "$(extract_fn env_assignments "$INNER_INSTALLER")"; eval "$(extract_fn get_existing_val "$INNER_INSTALLER")"
  eval "$(extract_fn persist_env_var "$INNER_INSTALLER")"
  eval "$(extract_fn _unquote "$INNER_INSTALLER")"
  eval "$(extract_fn env_unquoted "$INNER_INSTALLER")"
  eval "$(awk '/^# Qdrant converts its storage one minor/{g=1} g&&/^record_qdrant_storage_version\(\) \{/{exit} g{print}' "$INNER_INSTALLER")"
  eval "$(extract_fn external_store_override "$INNER_INSTALLER")"
  info() { :; }; success() { echo "OK $*"; }; warn() { echo "WARN $*"; }; error() { echo "ERR $*"; }
  die() { echo "DIE $*"; exit 1; }
  volume_exists() { true; }
  eval "$(extract_fn should_pull_image "$INNER_INSTALLER")"; FLAG_NO_PULL=false
  # Never empty in the installer; bash 3.2 under set -u calls an empty array unbound.
  PROJECT_NAME=qa; COMPOSE_FILES=(-f docker-compose.yml); FLAG_YES=true; BOLD=""; RESET=""
  ENV_FILE="$TMP_ROOT/qdrant.env"; MONGO_BACKUP_DIR="$TMP_ROOT/qdrant-backups"
  # The volume is a directory; the real read/write helpers' containers are stubbed to act on it.
  QVOL="$TMP_ROOT/qdrant-volume"; mkdir -p "$QVOL"
  RECORD="$QVOL/.pipeshub-qdrant-version"; FINISHED="$QVOL/.pipeshub-qdrant-opened"
  BASELINE="$QVOL/.pipeshub-qdrant-upgrade-baseline"
  OPENED="$TMP_ROOT/qdrant.opened"  # the releases run_qdrant_step opened, in order
  ORDER="$TMP_ROOT/qdrant.order"  # stops of the upgrade probe and steps, in order
  # The project's qdrant container, when CONTAINER_IMAGE is set: its image, status and command (CONTAINER_CMD, the
  # guarded Compose command by default). PROBE_RUNNING: an earlier run's probe that will not stop.
  GUARDED='["bash","-c","set -eu\n...","qdrant-storage-guard","./qdrant"]'
  LOCKLOG="$TMP_ROOT/qdrant.lock.log"; LOCKTOKEN="$TMP_ROOT/qdrant.lock.token"; LOCKFILE="$TMP_ROOT/qdrant.lock.held"
  READS="$TMP_ROOT/qdrant.reads"  # volume reads of the run tagged RUN_TAG (default A)
  docker() {
    case "$*" in
      # The images on this host: every one, but those NO_IMAGE matches (a regex); PULL_FAILS, those no pull can get either.
      "image inspect "*) [[ -z "${NO_IMAGE:-}" || ! "$3" =~ $NO_IMAGE ]]; return ;;
      "pull "*) echo "${*: -1}" >>"$TMP_ROOT/qdrant.pulls"; [[ -z "${PULL_FAILS:-}" || ! "${*: -1}" =~ $PULL_FAILS ]]; return ;;
      # The upgrade lock: LOCK_HELD, another run holds it; LOCK_OTHER, the lock found at release is not this run's.
      "create --name qa-qdrant-upgrade-lock "*)
        [[ -z "${LOCK_HELD:-}" && ! -e "$LOCKFILE" ]] || return 1
        : >"$LOCKFILE"; echo create >>"$LOCKLOG"; sed -E 's/.*com\.pipeshub\.qdrant-upgrade-lock=([^ ]+).*/\1/' <<<"$*" >"$LOCKTOKEN" ;;
      *"{{.Created}}"*) [[ -z "${LOCK_HELD:-}" && ! -e "$LOCKFILE" ]] || echo "2026-11-29T18:00:00Z" ;;
      *"com.pipeshub.qdrant-upgrade-lock\"}}"*) if [[ -n "${LOCK_OTHER:-}" ]]; then echo other; else cat "$LOCKTOKEN"; fi ;;
      "rm -f qa-qdrant-upgrade-lock") rm -f "$LOCKFILE"; echo rm >>"$LOCKLOG" ;;
      # CONTAINER_READY: the project's container answers /readyz with 200 from inside.
      "exec c0ffee "*) [[ -z "${CONTAINER_READY:-}" ]] || echo "HTTP/1.0 200 OK" ;;
      *" config --images qdrant"*) [[ -z "${NO_QDRANT:-}" ]] || { echo "no such service: qdrant" >&2; return 1; }; echo "${PINNED:-qdrant/qdrant:v1.20.2}" ;;
      "ps -aq "*) [[ -z "${CONTAINER_IMAGE:-}" ]] || echo c0ffee ;;
      "ps -q --filter volume="*) [[ -z "${PROBE_RUNNING:-}" ]] || echo deadbeef ;;
      *"service=qdrant"*) [[ -z "${QDRANT_RUNNING:-}" ]] || echo feedface ;;
      *"service=pipeshub-ai"*) [[ -z "${PS_FAILS:-}" ]] || return 1; [[ -z "${APP_RUNNING:-}" ]] || echo cafe ;;
      *" stop pipeshub-ai qdrant"*)
        echo stop >>"$TMP_ROOT/qdrant.stopped"
        # CHANGE_ON_STOP: another install.sh run walks the volume while this one stops its stack and waits.
        [[ -z "${CHANGE_ON_STOP:-}" ]] || echo "$CHANGE_ON_STOP" >"$RECORD"
        # OPENED_ON_STOP: the Qdrant still running while this run waited finishes opening the volume (its watcher's write).
        [[ -z "${OPENED_ON_STOP:-}" ]] || echo "$OPENED_ON_STOP" >"$FINISHED"
        [[ -z "${STOP_FAILS:-}" ]]; return ;;
      *"{{.State.Status}}"*) echo "${CONTAINER_STATE:-exited} ${CONTAINER_EXIT:-0} ${CONTAINER_RESTARTS:-0} ${CONTAINER_RESTARTING:-false}" ;;
      *"{{json .Config.Entrypoint}} {{json .Config.Cmd}}"*) echo "null ${CONTAINER_CMD:-$GUARDED}" ;;
      *"{{.Config.Image}}"*) echo "$CONTAINER_IMAGE" ;;
      *"{{range .Config.Env}}"*) [[ -z "${CONTAINER_ENV_FAILS:-}" ]] || return 1; printf '%s\n' PATH=/usr/bin ${CONTAINER_ENV:-} ;;
      # VOLUME_KB: the volume's size, so the run copies it first; the copy is recorded in COPIES.
      *" --entrypoint du "*) [[ -z "${VOLUME_KB:-}" ]] || printf '%s\t/qdrant/storage\n' "$VOLUME_KB" ;;
      *" --entrypoint tar "*) echo "$*" >>"$COPIES"; echo qdrant-bytes ;;
    esac
    return 0
  }
  COPIES="$TMP_ROOT/qdrant.copies"
  qdrant_volume_read() { echo "$(basename "$3")" >>"$READS.${RUN_TAG:-A}"; cat "$QVOL/$(basename "$3")" 2>/dev/null || true; }
  qdrant_volume_write() { [[ "$2" == x ]] || echo "write $(basename "$3") $4" >>"$ORDER"; printf '%s\n' "$4" >"$QVOL/$(basename "$3")"; }
  qdrant_volume_remove() { [[ -z "${FAIL_REMOVE:-}" ]] && rm -f "$QVOL/$(basename "$3")"; }
  # A step records its release before it opens the volume, and that it finished once it has (FAIL_STEP never does).
  run_qdrant_step() {
    echo "open $2" >>"$ORDER"
    qdrant_volume_write "$1" x "$QDRANT_MARKER" "$2"
    [[ "$2" != "${FAIL_STEP:-}" ]] || return 1
    echo "$2" >>"$OPENED"; qdrant_volume_write "$1" x "$QDRANT_OPENED" "$2"
  }
  stop_qdrant_probe() { echo stop >>"$ORDER"; }
  mark_started() { :; }
  release_upgrade_lock() { :; }
  # Counts per opened release: COUNTS_<minor> overrides the default.
  # COUNT_FAILS_<minor>=1: that release's count request fails.
  qdrant_probe_counts() {
    local v f; v="$(tail -1 "$OPENED")"; f="COUNT_FAILS_$(qdrant_minor "$v")"; [[ -z "${!f:-}" ]] || return 1
    v="COUNTS_$(qdrant_minor "$v")"; echo "${!v:-docs 3200}"
  }
  # run RECORD ENV_VERSION [FINISHED]: the volume's record (empty: none), .env's QDRANT_STORAGE_VERSION, and the
  # release that finished opening it (the record by default; "none": no such record). KEEP_BASELINE keeps the last
  # run's count record, as a rerun finds it.
  # As the installer's own EXIT trap does: what the walk asks for runs when the shell it ran in ends.
  walk() { trap 'eval "${_AT_EXIT:-}"' EXIT; upgrade_qdrant_storage; }
  run() { : >"$OPENED"; : >"$ORDER"; : >"$LOCKLOG"; rm -f "$LOCKFILE"; ${KEEP_ENV:-false} || : >"$ENV_FILE"; [[ -n "${2:-}" ]] && echo "QDRANT_STORAGE_VERSION=$2" >"$ENV_FILE"
          [[ -z "${OVERRIDE:-}" ]] || echo "PIPESHUB_QDRANT_STORAGE_VERSION=$OVERRIDE" >>"$ENV_FILE"
          if [[ -n "$1" ]]; then echo "$1" >"$RECORD"; else rm -f "$RECORD"; fi
          local finished="${3-$1}"
          if [[ -n "$finished" && "$finished" != none ]]; then echo "$finished" >"$FINISHED"; else rm -f "$FINISHED"; fi
          ${KEEP_BASELINE:-false} || rm -f "$BASELINE"
          (walk) 2>&1; }

  # mark_started is where .env gets PIPESHUB_DATA_2X, which rollback.sh reads.
  MARKED="$TMP_ROOT/qdrant.marked"; mark_started() { : >"$MARKED"; }
  out="$(FAIL_STEP=1.16.3; run "" "")"
  check_exact "a walk that fails at its first step has marked the data" "$([[ -e "$MARKED" ]] && echo marked)" marked
  rm -f "$MARKED"; out="$(NO_QDRANT=1; run "" "")" || true
  check_exact "one that ends before it converts anything has not" "$([[ -e "$MARKED" ]] && echo marked)" ""

  out="$(run "" "")"
  check "a volume from 1.x: says first that there is no way back without a backup" "$out" "cannot go back to 1.x without a backup"
  check_exact "an unrecorded volume walks from 1.15.5 through every minor" "$(tr '\n' ' ' <"$OPENED")" "1.15.5 1.16.3 1.17.1 1.18.3 1.19.2 1.20.2 "
  check_exact "and records the pinned release" "$(cat "$RECORD") $(cat "$ENV_FILE")" "1.20.2 QDRANT_STORAGE_VERSION=1.20.2"

  out="$(NO_QDRANT=1; set -eo pipefail; run "" "" && echo went-on)"
  check_exact "a project without a Qdrant service (docker-compose.postgres-only.yml) goes on, and opens nothing" "$out$(cat "$OPENED")" "went-on"

  # Every image of the walk is had before anything stops.
  : >"$TMP_ROOT/qdrant.stopped"; : >"$TMP_ROOT/qdrant.pulls"
  out="$(FLAG_NO_PULL=true; NO_IMAGE='v1\.(16|18)'; run 1.15.5 "")"
  check "--no-pull with images missing names them all" "$out" "(--no-pull): qdrant/qdrant:v1.16.3 qdrant/qdrant:v1.18.3. docker pull them"
  check "and says that nothing was changed" "$out" "Nothing was stopped or changed."
  check_exact "nothing was pulled, stopped or opened" "$(cat "$TMP_ROOT/qdrant.pulls" "$TMP_ROOT/qdrant.stopped" "$OPENED")" ""
  out="$(NO_IMAGE='v1\.(15|17|19)'; PULL_FAILS='v1\.(17|19)'; run 1.15.5 "")"
  check "images that cannot be pulled are all named" "$out" "could not pull: qdrant/qdrant:v1.17.1 qdrant/qdrant:v1.19.2. docker pull them"
  check_exact "after a try at each missing one" "$(tr '\n' ' ' <"$TMP_ROOT/qdrant.pulls")" "qdrant/qdrant:v1.15.5 qdrant/qdrant:v1.17.1 qdrant/qdrant:v1.19.2 "
  check_exact "and nothing was stopped or opened" "$(cat "$TMP_ROOT/qdrant.stopped" "$OPENED")" ""
  out="$(NO_IMAGE='v1\.1'; run 1.17.1 "")"
  check_exact "missing images that can be pulled do not stop the walk" "$(tr '\n' ' ' <"$OPENED")" "1.17.1 1.18.3 1.19.2 1.20.2 "

  out="$(run 1.17.1 1.15.5)"
  check_exact "one that 2.0 or later wrote: says nothing of it" "$(grep -c 'cannot go back to 1.x' <<<"$out")" 0
  check_exact "a rerun resumes from the volume's record, not .env" "$(tr '\n' ' ' <"$OPENED")" "1.17.1 1.18.3 1.19.2 1.20.2 "

  out="$(run "" 1.20.2)"
  check_exact "an unrecorded volume .env puts at 1.20.2 is not opened by an older release" "$(cat "$OPENED")" ""
  check_exact "and gets the record the guard needs" "$(cat "$RECORD")" "1.20.2"

  out="$(run 1.20.2 "")"
  check_exact "a volume recorded at the pinned release is left alone" "$(cat "$OPENED")" ""

  out="$(run 1.21.0 "")"
  check "a volume a newer release opened stops the install" "$out" "DIE Qdrant 1.21.0 last opened"

  out="$(COUNTS_18="docs 1968"; run "" "")"
  check "a count that differs only on an intermediate release is reported" "$out" "WARN Qdrant 1.18.3 counts different points"
  check "and the walk finishes" "$out" "differed only on the way"
  check_exact "under the pinned release" "$(cat "$RECORD")" "1.20.2"

  out="$(PINNED=qdrant/qdrant:v1.18.3; run 1.16.3 "")"
  check_exact "a pinned release that is also a step is opened once" "$(tr '\n' ' ' <"$OPENED")" "1.16.3 1.17.1 1.18.3 "

  out="$(run 1.18.3 "")"
  check_exact "a rerun from 1.18.3 opens only what is above it" "$(tr '\n' ' ' <"$OPENED")" "1.18.3 1.19.2 1.20.2 "

  out="$(COUNTS_20="docs 1968"; run "" "")"
  check "a count that still differs under the pinned release stops the install" "$out" "DIE Stopped before starting PipesHub"
  check_exact "and keeps the original counts on the volume" "$(cat "$BASELINE" 2>/dev/null | tr '\n' ' ')" "1.15.5 docs 3200 "

  out="$(COUNTS_20="docs 1968"; KEEP_BASELINE=true; run 1.20.2 "")"
  check "a rerun with the pinned release recorded still compares against the original counts" "$out" "DIE Stopped before starting PipesHub"
  check_exact "opening it again rather than starting it" "$(tr '\n' ' ' <"$OPENED")" "1.20.2 1.20.2 "

  out="$(KEEP_BASELINE=true; run 1.20.2 "")"
  check "once the counts match the original ones the upgrade completes" "$out" "OK Qdrant storage opened by 1.20.2"
  check_exact "and the count record is cleared" "$([[ -e "$BASELINE" ]] && echo kept || echo cleared)" "cleared"

  # Docker keeps what a container writes to stdout in its log as well, unless the log is off: a tar streamed out of
  # one is stored twice, once JSON-encoded. Qdrant's files are sparse, so a tar without -S writes their holes out too.
  : >"$COPIES"; out="$(VOLUME_KB=3200; run 1.17.1 "")"
  check "a volume with room for its copy is copied before the walk" "$out" "OK Qdrant volume copied to"
  check "the copy's container keeps no log of the stream" "$(cat "$COPIES")" "--log-driver none"
  check "and its tar keeps sparse files sparse" "$(cat "$COPIES")" " -C /qdrant/storage -S -cf - ."
  copies=("$TMP_ROOT"/qdrant-backups/qdrant-qa-1.17.1-*.tar)
  check_exact "the copy holds the stream" "$(cat "${copies[0]}" 2>/dev/null)" "qdrant-bytes"

  out="$(run "" "")"
  check_exact "a finished walk leaves no count record behind" "$([[ -e "$BASELINE" ]] && echo kept || echo cleared)" "cleared"

  out="$(run 1.19.2 "" 1.18.3)"
  check_exact "a release that started and never finished is opened again before the pinned one" "$(tr '\n' ' ' <"$OPENED")" "1.19.2 1.20.2 "
  check "and says why" "$out" "WARN Qdrant 1.19.2 started on"

  out="$(run 1.19.2 "" none)"
  check_exact "a record without a finished open is not taken for one" "$(tr '\n' ' ' <"$OPENED")" "1.19.2 1.20.2 "

  out="$(FAIL_STEP=1.18.3; run 1.17.1 "")"
  check "a step that does not finish stops the walk" "$out" "DIE Qdrant 1.18.3 did not open"
  out="$(run 1.18.3 "" 1.17.1)"
  check_exact "and the rerun opens that release again first" "$(tr '\n' ' ' <"$OPENED")" "1.18.3 1.19.2 1.20.2 "

  out="$(run "" 1.19.2 none)"
  check_exact "a release .env names is recorded as finished for the guard" "$(cat "$RECORD") $(cat "$FINISHED")" "1.19.2 1.19.2"

  # A guarded container on a volume with no record never opened it, whatever Docker says of it: a restart policy
  # starting the refused guard again shows it as running, exit code 0.
  for _state in running exited restarting; do
    out="$(CONTAINER_IMAGE=qdrant/qdrant:v1.20.2; CONTAINER_STATE="$_state"; run "" "")"
    check_exact "a guarded container ($_state) does not name the volume's release" "$(tr '\n' ' ' <"$OPENED")" "1.15.5 1.16.3 1.17.1 1.18.3 1.19.2 1.20.2 "
  done
  out="$(CONTAINER_IMAGE=qdrant/qdrant:v1.20.2; CONTAINER_STATE=created; CONTAINER_CMD='["./qdrant"]'; run "" "")"
  check "nor does one never started" "$out" "OK Qdrant storage opened by 1.16.3"
  for _cmd in '["./qdrant"]' '["./entrypoint.sh"]'; do
    out="$(CONTAINER_IMAGE=qdrant/qdrant:v1.19.2; CONTAINER_STATE=running; CONTAINER_READY=1; CONTAINER_CMD="$_cmd"; run "" "")"
    check_exact "a running Qdrant ($_cmd) whose /readyz answers 200 names it" "$(cat "$OPENED") $(cat "$RECORD") $(cat "$FINISHED")" " 1.19.2 1.19.2"
  done
  # Running, or stopped, is no proof the storage finished opening: a container still starting is running too, and one
  # stopped by SIGTERM (143) or cleanly (0) may have been stopped before it got that far.
  for _case in "running 0" "exited 0" "exited 143"; do
    out="$(CONTAINER_IMAGE=qdrant/qdrant:v1.19.2; CONTAINER_STATE="${_case% *}"; CONTAINER_EXIT="${_case#* }"; CONTAINER_CMD='["./qdrant"]'; run "" "")"
    check "a Qdrant not answering /readyz ($_case) does not name it: the install asks" "$out" "DIE No record of the Qdrant release that last opened qa_qdrant_storage"
    check_exact "and writes or opens nothing ($_case)" "$([[ -e "$RECORD" ]] && echo written || echo none) $(grep -c '^open' "$ORDER" || true)" "none 0"
  done
  out="$(CONTAINER_IMAGE=qdrant/qdrant:v1.20.2; CONTAINER_STATE=running; CONTAINER_CMD='["infinity"]'; run "" "")"
  check_exact "a container running something else does not name it" "$(head -1 "$OPENED")" "1.15.5"
  out="$(CONTAINER_IMAGE=qdrant/qdrant:v1.20.2; CONTAINER_STATE=exited; CONTAINER_CMD='["./qdrant","--stacktrace"]'; run "" "")"
  check_exact "nor one whose flag returns before storage opens (--stacktrace)" "$(head -1 "$OPENED")" "1.15.5"
  # Started Qdrant without showing it served: a newer image that crashed on older storage looks like this.
  out="$(CONTAINER_IMAGE=qdrant/qdrant:v1.20.2; CONTAINER_STATE=exited; CONTAINER_EXIT=1; CONTAINER_CMD='["./qdrant"]'; run "" "")"
  check "a crashed newer Qdrant on an unmarked volume stops the install" "$out" "DIE No record of the Qdrant release that last opened qa_qdrant_storage, and this project's Qdrant container (1.20.2, exited 1) shows no run"
  check_exact "before anything is written or opened" "$([[ -e "$RECORD" ]] && echo written || echo none) $(grep -c '^open' "$ORDER" || true)" "none 0"
  # Recovery mode answers /readyz on dummy shards: set, or allowed (the entrypoint enters it after a kill at start-up).
  for _env in QDRANT__STORAGE__RECOVERY_MODE=/qdrant/storage/recovery QDRANT_ALLOW_RECOVERY_MODE=true; do
    out="$(CONTAINER_IMAGE=qdrant/qdrant:v1.20.2; CONTAINER_STATE=running; CONTAINER_READY=1; CONTAINER_ENV="$_env"; CONTAINER_CMD='["./entrypoint.sh"]'; run "" "")"
    check "a ready Qdrant in recovery mode (${_env%%=*}) does not name the release" "$out" "DIE No record of the Qdrant release"
  done
  out="$(CONTAINER_IMAGE=qdrant/qdrant:v1.19.2; CONTAINER_STATE=running; CONTAINER_READY=1; CONTAINER_ENV_FAILS=1; CONTAINER_CMD='["./qdrant"]'; run "" "")"
  check "a ready Qdrant whose environment cannot be read does not name the release" "$out" "DIE No record of the Qdrant release"
  out="$(CONTAINER_IMAGE=qdrant/qdrant:v1.19.2; CONTAINER_STATE=running; CONTAINER_READY=1; CONTAINER_ENV=QDRANT_ALLOW_RECOVERY_MODE=false; CONTAINER_CMD='["./entrypoint.sh"]'; run "" "")"
  check_exact "recovery explicitly off leaves a ready Qdrant as evidence" "$(cat "$RECORD")" "1.19.2"
  # Cursor's case: a newer image that crash-looped on older storage, then docker compose stop (exit 0 or 143, restarts).
  for _code in 0 143; do
    out="$(CONTAINER_IMAGE=qdrant/qdrant:v1.20.2; CONTAINER_STATE=exited; CONTAINER_EXIT=$_code; CONTAINER_RESTARTS=4; CONTAINER_CMD='["./qdrant"]'; run "" "")"
    check "a crash-looped newer Qdrant, then stopped (exit $_code), does not name the release" "$out" "DIE No record of the Qdrant release"
    check_exact "and the volume gets no record (exit $_code)" "$([[ -e "$RECORD" || -e "$FINISHED" ]] && echo written || echo none)" "none"
  done
  out="$(CONTAINER_IMAGE=qdrant/qdrant:v1.20.2; CONTAINER_STATE=restarting; CONTAINER_RESTARTING=true; CONTAINER_READY=1; CONTAINER_CMD='["./qdrant"]'; run "" "")"
  check "and so does one in a restart loop" "$out" "DIE No record of the Qdrant release"
  out="$(CONTAINER_IMAGE=qdrant/qdrant:v1.20.2; CONTAINER_STATE=exited; CONTAINER_EXIT=1; CONTAINER_CMD='["./qdrant"]'; OVERRIDE=1.17.1; run "" "")"
  check_exact "unless PIPESHUB_QDRANT_STORAGE_VERSION names the release" "$(head -1 "$OPENED")" "1.17.1"
  out="$(CONTAINER_IMAGE=qdrant/qdrant:v1.15.5; CONTAINER_STATE=exited; CONTAINER_EXIT=137; CONTAINER_CMD='["./qdrant"]'; run "" "")"
  check_exact "a crashed container of the shipped release is the shipped release" "$(head -1 "$OPENED")" "1.15.5"

  out="$(CHANGE_ON_STOP=1.20.2; run "" "")"
  check "a record another run wrote while this one waited stops it" "$out" "DIE qa_qdrant_storage's Qdrant record changed while this run waited (it now says 1.20.2"
  check_exact "without writing its older release over it or opening the volume" "$(cat "$RECORD") $(grep -c '^open' "$ORDER" || true)" "1.20.2 0"
  out="$(CHANGE_ON_STOP=1.17.1; run 1.17.1 "")"
  check "an unchanged record lets the walk go on" "$out" "OK Qdrant storage opened by"
  # Started 1.16.3, last finished 1.15.5: the running 1.16.3 finishes during the prompts and records itself as opened.
  out="$(OPENED_ON_STOP=1.16.3; run 1.16.3 "" 1.15.5)"
  check "the running Qdrant finishing its own open during the wait does not stop the walk" "$out" "OK Qdrant storage opened by"
  out="$(OPENED_ON_STOP=1.17.1; run 1.16.3 "" 1.15.5)"
  check "an opened record naming another release still stops it" "$out" "DIE qa_qdrant_storage's Qdrant record changed while this run waited"
  out="$(OPENED_ON_STOP=1.16.3; CHANGE_ON_STOP=1.17.1; run 1.16.3 "" 1.15.5)"
  check "and so does a started release that changed" "$out" "DIE qa_qdrant_storage's Qdrant record changed while this run waited"

  # The upgrade lock: one walk of a project's volume at a time, released however the walk ends.
  out="$(run 1.17.1 "")"
  check_exact "a walk takes the project's upgrade lock and releases it" "$(tr '\n' ' ' <"$LOCKLOG")" "create rm "
  : >"$LOCKLOG"; rm -f "$RECORD" "$FINISHED"; echo 1.17.1 >"$RECORD"; echo 1.17.1 >"$FINISHED"; : >"$ENV_FILE"
  held="$( (walk >/dev/null 2>&1; tr '\n' ' ' <"$LOCKLOG") )"
  check_exact "and holds it until the installer exits, after Compose has started Qdrant" "$held" "create "

  # Two installers: run A finishes its walk and has not yet started Qdrant (it still holds the lock) when run B starts.
  # B is its own process, as a second install.sh is: it shares the Docker lock, not A's variables.
  : >"$LOCKLOG"; : >"$ORDER"; rm -f "$LOCKFILE" "$READS.B" "$FINISHED"; echo 1.15.5 >"$RECORD"; : >"$ENV_FILE"
  interleaved="$( (
    walk >/dev/null 2>&1
    before="$(wc -l <"$ORDER" | tr -d ' ')"
    b_out="$( (QDRANT_LOCK_TOKEN=""; RUN_TAG=B; walk) 2>&1)"
    printf '%s|%s|%s|%s|%s\n' "$b_out" "$( [[ -e "$READS.B" ]] && wc -l <"$READS.B" | tr -d ' ' || echo 0)" \
      "$(( $(wc -l <"$ORDER" | tr -d ' ') - before ))" "$( [[ -e "$LOCKFILE" ]] && echo held || echo free)" "$(cat "$RECORD")"
  ) )"
  check "run B, started while run A holds the lock, stops" "${interleaved%%|*}" "DIE Another install.sh run is upgrading this project's Qdrant volume"
  check_exact "without reading the volume, writing or opening it, and A keeps its lock" "${interleaved#*|}" "0|0|held|1.20.2"
  check_exact "A's lock is released when A exits" "$([[ -e "$LOCKFILE" ]] && echo held || echo free)" "free"
  out="$(LOCK_HELD=1; run "" "")"
  check "a lock another run holds stops the install" "$out" "DIE Another install.sh run is upgrading this project's Qdrant volume (lock qa-qdrant-upgrade-lock, created 2026-11-29T18:00:00Z)"
  check_exact "before it reads, writes or opens the volume" "$([[ -e "$RECORD" ]] && echo written || echo none) $(grep -c '^open' "$ORDER" || true) $(tr '\n' ' ' <"$LOCKLOG")" "none 0 "
  out="$(FAIL_STEP=1.18.3; run 1.17.1 "")"
  check_exact "a walk that dies still releases its lock" "$(tr '\n' ' ' <"$LOCKLOG")" "create rm "
  out="$(LOCK_OTHER=1; run 1.17.1 "")"
  check_exact "and never removes a lock that is not its own" "$(tr '\n' ' ' <"$LOCKLOG")" "create "

  out="$(PINNED=qdrant/qdrant:v1.17.1; run 1.16.3 "")"
  check_exact "a volume on 1.16 is walked to 1.17, so its move off RocksDB is waited for" "$(tr '\n' ' ' <"$OPENED")" "1.16.3 1.17.1 "

  out="$(STOP_FAILS=1; run 1.17.1 "")"
  check "a failed compose stop stops the install" "$out" "DIE Could not stop PipesHub and Qdrant"
  out="$(QDRANT_RUNNING=1; run 1.17.1 "")"
  check "and so does a Qdrant still running after it" "$out" "DIE Containers still running on qa_qdrant_storage"
  check_exact "before the volume is copied or opened" "$(grep -c '^open' "$ORDER" || true)" "0"
  out="$(APP_RUNNING=1; run 1.17.1 "")"
  check "and so does the app" "$out" "DIE Containers still running on qa_qdrant_storage"
  out="$(PS_FAILS=1; run 1.17.1 "")"
  check "a container lookup that fails stops the install, not read as nothing running" "$out" "DIE Could not list the containers running on qa_qdrant_storage"
  check_exact "before the volume is copied or opened (lookup failed)" "$(grep -c '^open' "$ORDER" || true)" "0"

  out="$(run "" "")"
  check_exact "an unmarked volume is given the release it starts from before it is copied or opened" "$(sed -n 2,3p "$ORDER" | tr '\n' '|')" "write .pipeshub-qdrant-version 1.15.5|open 1.15.5|"

  rm -f "$TMP_ROOT/qdrant.stopped"
  out="$(FLAG_YES=false; run "" "" <<<"n")"
  check "declining the upgrade without a backup stops it" "$out" "DIE Stopped; nothing was changed"
  check_exact "before PipesHub and Qdrant are stopped, so they keep running" "$([[ -e "$TMP_ROOT/qdrant.stopped" ]] && echo stopped || echo running)" "running"
  check_exact "and writes neither record" "$([[ -e "$RECORD" || -e "$FINISHED" ]] && echo written || echo none)" "none"

  # A walk that stops on its counts, its pre-walk copy restored (the copy holds what the volume held before the first
  # step: the record written above and nothing else), and install.sh run again.
  out="$(COUNTS_20="docs 1968"; run "" "")"
  check "a walk that stops on its counts" "$out" "DIE Stopped before starting PipesHub"
  check_exact "has not moved .env ahead of the volume" "$(grep -c '^QDRANT_STORAGE_VERSION=' "$ENV_FILE" || true)" "0"
  out="$(KEEP_ENV=true; run 1.15.5 "" none)"
  check_exact "the restored copy is walked again from its own record" "$(tr '\n' ' ' <"$OPENED")" "1.15.5 1.16.3 1.17.1 1.18.3 1.19.2 1.20.2 "
  echo "QDRANT_STORAGE_VERSION=1.20.2" >"$ENV_FILE"
  out="$(KEEP_ENV=true; run 1.15.5 "" none)"
  check_exact "even when .env names the pinned release" "$(tr '\n' ' ' <"$OPENED")" "1.15.5 1.16.3 1.17.1 1.18.3 1.19.2 1.20.2 "

  # A count that fails, before or after a step, stops the probe and says so, under set -e as install.sh runs.
  out="$(COUNT_FAILS_15=1; set -e; run 1.15.5 "")"
  check "a failed count before the walk is reported" "$out" "DIE Qdrant 1.15.5 opened"
  check_exact "and stops the probe first" "$(tail -1 "$ORDER")" "stop"
  out="$(COUNT_FAILS_17=1; set -e; run 1.15.5 "")"
  check "a failed count after a step is reported, naming the step to resume from" "$out" "The volume records 1.17"
  check_exact "and stops that probe too" "$(tail -1 "$ORDER")" "stop"

  # A guessed source (the shipped 1.15.5, nothing else to tell) is opened before the next minor is let in.
  out="$(PINNED=qdrant/qdrant:v1.16.3; run "" "")"
  check_exact "a guessed 1.15.5 is opened by the walk, not just written down, before 1.16" "$(tr '\n' ' ' <"$OPENED")" "1.15.5 1.16.3 "
  out="$(PINNED=qdrant/qdrant:v1.16.3; OVERRIDE=1.15.5; run "" "")"
  check_exact "while a release the operator states keeps the one-minor shortcut" "$(cat "$OPENED") $(cat "$RECORD")" " 1.15.5"

  # The release settings as Compose reads them: quoted values name the release inside the quotes.
  printf 'QDRANT_STORAGE_VERSION="1.19.2"\n' >"$ENV_FILE"
  out="$(KEEP_ENV=true; run "" "" none)"
  check_exact "a quoted QDRANT_STORAGE_VERSION names the release inside the quotes" "$(cat "$RECORD")" "1.19.2"
  check_exact "and is taken, not refused as no release" "$(grep -c '^DIE' <<<"$out" || true)" "0"
  printf "PIPESHUB_QDRANT_STORAGE_VERSION='1.18.3'\n" >"$ENV_FILE"
  out="$(KEEP_ENV=true; run "" "" none)"
  check_exact "and so does a quoted PIPESHUB_QDRANT_STORAGE_VERSION" "$(head -1 "$OPENED")" "1.18.3"
  # Under set -e, as install.sh runs: an invalid release reaches its own message instead of ending the run silently.
  printf 'QDRANT_STORAGE_VERSION=bogus\n' >"$ENV_FILE"
  out="$(KEEP_ENV=true; set -e; run "" "" none)"
  check "an invalid saved release is reported, under set -e" "$out" "DIE QDRANT_STORAGE_VERSION in ${ENV_FILE} names bogus, which is not a Qdrant release"

  out="$(OVERRIDE=1.18.3; run "" "")"
  check_exact "an unmarked volume walks from the release PIPESHUB_QDRANT_STORAGE_VERSION names" "$(tr '\n' ' ' <"$OPENED")" "1.18.3 1.19.2 1.20.2 "
  out="$(OVERRIDE=1.18.3; run "" 1.16.3)"
  check_exact "ahead of QDRANT_STORAGE_VERSION" "$(head -1 "$OPENED")" "1.18.3"
  out="$(OVERRIDE=1.16.3; run 1.19.2 "")"
  check_exact "but never ahead of the volume's own record" "$(tr '\n' ' ' <"$OPENED")" ""

  out="$(PINNED=qdrant/qdrant:v1.19.1; run 1.19.2 "" 1.18.3)"
  check "an older patch than the recorded release stops the install" "$out" "DIE Qdrant 1.19.2 last opened"
  check_exact "before any step writes a record" "$(cat "$RECORD") $(cat "$FINISHED") $(cat "$ORDER")" "1.19.2 1.18.3 "

  out="$(run 1.17.1 "")"
  check_exact "a leftover probe is stopped before the volume is copied or opened" "$(head -1 "$ORDER")" "stop"
  out="$(PROBE_RUNNING=1; run 1.17.1 "")"
  check "and a container still on the volume after it stops the install" "$out" "DIE Containers still running on qa_qdrant_storage"
  check_exact "before any step" "$(grep -c '^open' "$ORDER" || true)" "0"

  out="$(FAIL_REMOVE=1; run "" "")"
  check "a count record that cannot be cleared stops the install before PipesHub writes again" "$out" "DIE Could not clear the upgrade's count record"
)

echo "== In-tree installer: run_qdrant_step finishes 1.16 only after RocksDB is checked empty (stubbed Docker) =="
(
  eval "$(grep -E '^(qdrant_minor|qdrant_probe_name)\(\) \{.*\}$' "$INNER_INSTALLER")"
  eval "$(awk '/^QDRANT_ROCKSDB_STATE="\$\(cat <</{g=1} g{print} g&&/^\)"$/{exit}' "$INNER_INSTALLER")"
  eval "$(extract_fn qdrant_probe_rocksdb_state "$INNER_INSTALLER")"
  eval "$(extract_fn qdrant_probe_request_secs "$INNER_INSTALLER")"
  eval "$(extract_fn qdrant_step_secs_left "$INNER_INSTALLER")"
  eval "$(extract_fn run_qdrant_step "$INNER_INSTALLER")"
  QDRANT_STEP_DEADLINE=""; QDRANT_PROBE_REQUEST_SECS=30
  info() { :; }; die() { echo "DIE $*"; exit 1; }; sleep() { :; }
  # A wall-clock deadline: short, since sleep is a no-op here and a step that never finishes spins until it.
  PROJECT_NAME=qr; QDRANT_STEP_READY_SECS=2; QDRANT_MARKER=/qdrant/storage/.v; QDRANT_OPENED=/qdrant/storage/.o; QDRANT_DRAINED=/qdrant/storage/.d
  WROTE="$TMP_ROOT/rocks.wrote"; TREE="$TMP_ROOT/rocks tree"  # a space: the fixture must quote it as the probe would
  qdrant_volume_write() { echo "$(basename "$3") $4" >>"$WROTE"; }
  stop_qdrant_probe() { :; }
  qdrant_probe_get() { echo "HTTP/1.0 200 OK"; }
  qdrant_probe_counts() { echo "docs 1"; }
  # EXEC: fail (the exec itself fails, printing nothing), fail-once (then the real check), or real: the probe's
  # script run with sh on $TREE in place of /qdrant/storage, passed as an argument so a space in it stays one word, and
  # its own status returned, as docker exec returns it.
  docker() {
    case "$1" in
      inspect) echo true ;;
      exec)
        if [[ "${EXEC:-real}" == fail ]] || { [[ "${EXEC:-real}" == fail-once ]] && [[ ! -e "$TMP_ROOT/rocks.failed" ]] && : >"$TMP_ROOT/rocks.failed"; }; then
          return 1
        fi
        # docker exec <probe> timeout <secs> sh -c <script>: the time the scan was given, then the script itself.
        [[ "$3" == timeout ]] && echo "$4" >>"$TMP_ROOT/rocks.timeouts"
        local script="${*: -1}"
        sh -c "${script//\/qdrant\/storage/\"\$1\"}" sh "$TREE"
        return ;;
    esac
    return 0
  }
  # Under set -e, as install.sh runs: a status the step mishandles ends it early instead of passing unnoticed.
  step() { : >"$WROTE"; rm -f "$TMP_ROOT/rocks.failed"; (set -e; run_qdrant_step vol "$1" img) >/dev/null 2>&1; echo "rc=$? $(tr '\n' ' ' <"$WROTE")"; }
  segment() { mkdir -p "$TREE/collections/$1/0/segments/s1"; printf '%s' "${3-}" >"$TREE/collections/$1/0/segments/s1/$2"; }

  rm -rf "$TREE"; mkdir -p "$TREE"
  check_exact "a 1.16 step on storage with no collections finishes, recording the drain the guard's probe reads" "$(step 1.16.3)" "rc=0 .v 1.16.3 .d 1.16.3 .o 1.16.3 "
  check_exact "an inspection that fails is not taken as drained" "$(EXEC=fail step 1.16.3)" "rc=1 .v 1.16.3 "
  check_exact "one that fails once is tried again" "$(EXEC=fail-once step 1.16.3)" "rc=0 .v 1.16.3 .d 1.16.3 .o 1.16.3 "
  check_exact "a step past 1.16 does not inspect at all" "$(EXEC=fail step 1.17.1)" "rc=0 .v 1.17.1 .o 1.17.1 "
  segment "docs one" 000001.sst data
  check_exact "an .sst file (in a collection whose name has a space) keeps 1.16 waiting" "$(step 1.16.3)" "rc=1 .v 1.16.3 "
  rm -rf "$TREE"; segment docs MANIFEST-000001 x; segment docs 000003.log entry
  check_exact "so does a non-empty RocksDB log" "$(step 1.16.3)" "rc=1 .v 1.16.3 "
  rm -rf "$TREE"; segment docs MANIFEST-000001 x; segment docs 000003.log ""
  check_exact "an empty RocksDB directory is drained" "$(step 1.16.3)" "rc=0 .v 1.16.3 .d 1.16.3 .o 1.16.3 "
  # A scan of one segment's logs that fails prints nothing: that is not "no data" (find -exec would have hidden it).
  failbin="$TMP_ROOT/rocks-failbin"; mkdir -p "$failbin"
  printf '#!/bin/sh\ncase "$*" in *-maxdepth*) exit 2 ;; esac\nexec %s "$@"\n' "$(command -v find)" >"$failbin/find"; chmod +x "$failbin/find"
  check_exact "a RocksDB log scan that fails is not taken as drained" "$(PATH="$failbin:$PATH" step 1.16.3)" "rc=1 .v 1.16.3 "
  # The scan is bounded by what is left of the step, as the HTTP probes are, and does not run once none is left.
  rm -rf "$TREE"; mkdir -p "$TREE"; : >"$TMP_ROOT/rocks.timeouts"
  step 1.16.3 >/dev/null
  given="$(head -1 "$TMP_ROOT/rocks.timeouts")"
  [[ "$given" =~ ^[0-9]+$ ]] && (( given >= 1 && given <= QDRANT_STEP_READY_SECS )) \
    && pass "the RocksDB scan runs under timeout, within the step's time left" \
    || fail "the RocksDB scan runs under timeout, within the step's time left (got '${given}')"
  : >"$TMP_ROOT/rocks.timeouts"
  spent="$(QDRANT_STEP_DEADLINE=$(( SECONDS - 1 )); qdrant_probe_rocksdb_state; echo "rc=$?")"
  check_exact "with no time left it reports not inspected, without scanning" "$spent $(wc -l <"$TMP_ROOT/rocks.timeouts" | tr -d ' ')" "rc=2 0"
  # A whole-volume scan is not held to the HTTP probes' per-request cap: with 1000 s left it gets them, not 30.
  : >"$TMP_ROOT/rocks.timeouts"
  (QDRANT_STEP_DEADLINE=$(( SECONDS + 1000 )); QDRANT_PROBE_REQUEST_SECS=30; qdrant_probe_rocksdb_state) >/dev/null 2>&1 || true
  given="$(head -1 "$TMP_ROOT/rocks.timeouts")"
  [[ "$given" =~ ^[0-9]+$ ]] && (( given > 30 && given <= 1000 )) \
    && pass "a whole-volume scan gets the step's time left, not the per-request cap" \
    || fail "a whole-volume scan gets the step's time left, not the per-request cap (got '${given}')"
)

echo "== The installer and the storage guard finish 1.16 by the same rule (one rocksdb_state) =="
(
  GUARD_FILE="$SCRIPT_DIR/../../helm/pipeshub-ai/files/qdrant-storage-guard.sh"
  guard_fn="$(awk '/^rocksdb_state\(\) \{/{g=1} g{print} g&&/^\}/{exit}' "$GUARD_FILE")"
  inst_fn="$(awk '/^QDRANT_ROCKSDB_STATE="\$\(cat <</{g=1; next} g&&/^ROCKSDB$/{exit} g{print}' "$INNER_INSTALLER")"
  [[ -n "$guard_fn" && "$guard_fn" == "$inst_fn" ]] && pass "install.sh carries the guard's rocksdb_state word for word" \
    || fail "install.sh carries the guard's rocksdb_state word for word"
)

echo "== In-tree installer: probe requests are bounded by the step's deadline (stubbed Docker) =="
(
  eval "$(grep -E '^(qdrant_minor|qdrant_probe_name)\(\) \{.*\}$' "$INNER_INSTALLER")"
  eval "$(awk '/^# When run_qdrant_step must give up/{g=1} g&&/^qdrant_probe_get\(\)/{print; exit} g{print}' "$INNER_INSTALLER")"
  eval "$(extract_fn qdrant_json_names "$INNER_INSTALLER")"
  eval "$(extract_fn qdrant_utf8_percent "$INNER_INSTALLER")"
  eval "$(extract_fn qdrant_url_segment "$INNER_INSTALLER")"
  eval "$(extract_fn qdrant_probe_counts "$INNER_INSTALLER")"
  eval "$(extract_fn run_qdrant_step "$INNER_INSTALLER")"
  # The waits between tries, recorded: a step must never wait past its deadline.
  SLEEPS="$TMP_ROOT/probe.sleeps"
  info() { :; }; die() { echo "DIE $*"; exit 1; }; sleep() { echo "$1 $(( QDRANT_STEP_DEADLINE - SECONDS ))" >>"$SLEEPS"; }
  PROJECT_NAME=qp; QDRANT_MARKER=/qdrant/storage/.v; QDRANT_OPENED=/qdrant/storage/.o; QDRANT_DRAINED=/qdrant/storage/.d
  ARGS="$TMP_ROOT/probe.args"
  qdrant_volume_write() { :; }; stop_qdrant_probe() { :; }; qdrant_probe_rocksdb_state() { return 1; }
  # HANG: a Qdrant that accepts the connection and never answers (each request only ends at its timeout, here a
  # second); otherwise /collections answers with a name holding a space, and each collection by its encoded name.
  docker() {
    case "$1" in
      inspect) echo true ;;
      exec)
        # One line per request (its bash script spans several), with the time left when it was made.
        printf '%s left=%s\n' "$(tr '\n' ' ' <<<"$*")" "$(( ${QDRANT_STEP_DEADLINE:-0} - SECONDS ))" >>"$ARGS"
        [[ -z "${HANG:-}" ]] || { command sleep 1; return 124; }
        # PARTIAL_COUNT: a count reply that is cut off by the request's timeout after its number.
        if [[ -n "${PARTIAL_COUNT:-}" && "$*" == *"/points/count "* ]]; then printf '%s' '{"result":{"count":7'; return 124; fi
        if [[ -n "${PARTIAL_STATUS:-}" && "$*" == *"GET /collections/"*" "* ]]; then printf '%s' '{"result":{"status":"green"'; return 124; fi
        case "$*" in
          *"GET /collections "*)
            if [[ -n "${ODD_NAMES:-}" ]]; then
              printf '%s' '{"result":{"collections":[{"name":"tab\tname"},{"name":"say \"hi\""},{"name":"back\\slash"},{"name":"caf\u00e9"},{"name":"smile\ud83d\ude00"}]},"status":"ok","time":1}'
            else
              printf '%s' '{"result":{"collections":[{"name":"docs one"},{"name":"plain"}]},"status":"ok"}'
            fi ;;
          *"GET /collections/"*" "*) [[ -z "${ODD_NAMES:-}" ]] || { printf '%s' '{"result":{"status":"green"}}'; return 0; }
            case "$*" in *"GET /collections/docs%20one "*|*"GET /collections/plain "*) printf '%s' '{"result":{"status":"green"}}' ;; esac ;;
          *"/points/count "*) [[ -z "${ODD_NAMES:-}" ]] || { printf '%s' '{"result":{"count":1}}'; return 0; }
            case "$*" in *"POST /collections/docs%20one/points/count "*) printf '%s' '{"result":{"count":7}}' ;;
                         *"POST /collections/plain/points/count "*) printf '%s' '{"result":{"count":3}}' ;; esac ;;
          *"GET /readyz "*) echo "HTTP/1.0 200 OK" ;;
        esac ;;
    esac
    return 0
  }
  : >"$ARGS"
  check_exact "a collection whose name has a space is counted under its whole name" "$(qdrant_probe_counts | tr '\n' '|')" "docs one 7|plain 3|"
  # A reply cut off by its request's timeout is no count, even when the number came before the cut.
  counted="$(PARTIAL_COUNT=1 qdrant_probe_counts; echo "rc=$?")"
  check_exact "a count request that timed out after its number fails the probe" "${counted##*$'\n'}" "rc=1"
  counted="$(PARTIAL_STATUS=1 qdrant_probe_counts; echo "rc=$?")"
  check_exact "so does a status request that timed out" "${counted##*$'\n'}" "rc=1"
  check "and asked for as one path segment" "$(cat "$ARGS")" "GET /collections/docs%20one"
  check_exact "a name that needs no encoding is sent as it is" "$(qdrant_url_segment docs_one-2.x~)" "docs_one-2.x~"
  # Names JSON escapes: a tab, quotes, a backslash, a \u escape and a surrogate pair, each read whole and sent decoded.
  : >"$ARGS"
  counted="$(ODD_NAMES=1 qdrant_probe_counts | tr '\n' '|')"
  check_exact "names with JSON escapes are counted under their JSON spelling" "$counted" \
    'back\\slash 1|caf\u00e9 1|say \"hi\" 1|smile\ud83d\ude00 1|tab\tname 1|'
  for _seg in tab%09name say%20%22hi%22 back%5Cslash caf%C3%A9 smile%F0%9F%98%80; do
    check "and asked for decoded, as one path segment ($_seg)" "$(cat "$ARGS")" "GET /collections/${_seg} "
  done
  qdrant_url_segment 'bad\xescape' >/dev/null && fail "an escape JSON has not is refused" || pass "an escape JSON has not is refused"
  qdrant_url_segment 'lone\ud83d' >/dev/null && fail "and so is a lone surrogate" || pass "and so is a lone surrogate"
  qdrant_url_segment 'lone\udc00' >/dev/null && fail "and a lone low surrogate" || pass "and a lone low surrogate"
  qdrant_url_segment 'swapped\ude00\ud83d' >/dev/null && fail "and a pair in the wrong order" || pass "and a pair in the wrong order"
  : >"$ARGS"
  QDRANT_STEP_READY_SECS=3; QDRANT_PROBE_REQUEST_SECS=30
  start=$SECONDS; : >"$SLEEPS"
  out="$( (set -e; HANG=1; run_qdrant_step vol 1.17.1 img) >/dev/null 2>&1; echo "rc=$?")"
  check_exact "a Qdrant that never answers still ends the step at its deadline" "$out" "rc=1"
  (( SECONDS - start <= 4 )) && pass "within the deadline, not the requests' own time" || fail "within the deadline, not the requests' own time"
  past="$(awk '$1 > $2 || $1 <= 0' "$SLEEPS" | sed -n 1p)"
  [[ -z "$past" ]] && pass "no wait between tries runs past the deadline" || fail "no wait between tries runs past the deadline ($past)"
  # Every request, checked against the time left when it was made: each must carry a timeout, of at most that (one
  # second of slack: the two readings of SECONDS can fall either side of a second boundary).
  requests="$(grep -c . "$ARGS")"
  bad="$(awk '{ t = ""; for (i = 1; i < NF; i++) if ($i == "timeout") t = $(i + 1); left = $NF; sub(/^left=/, "", left)
                if (t == "" || t + 0 <= 0 || t + 0 > left + 1) print }' "$ARGS" | sed -n 1p)"
  (( requests > 1 )) && [[ -z "$bad" ]] && pass "each request is cut off at what is left of the step" \
    || fail "each request is cut off at what is left of the step (${requests} requests; ${bad:-none bad})"
  QDRANT_STEP_DEADLINE=""
  : >"$ARGS"; qdrant_probe_get /readyz >/dev/null
  check "outside a step a request still has a timeout" "$(cat "$ARGS")" "timeout 30 bash"
)

echo "== The Qdrant walk runs after image verification and before anything starts =="
(
  pull_pin="$(grep -n 'pin_release_images "\$_DO_PULL"' "$INNER_INSTALLER" | cut -d: -f1)"
  pull_up="$(grep -n 'compose_up_with_mongo_heal "up"' "$INNER_INSTALLER" | sed -n 1p | cut -d: -f1)"
  build_up="$(grep -n 'compose_up_with_mongo_heal "up --build"' "$INNER_INSTALLER" | cut -d: -f1)"
  walks="$(grep -n '^ *upgrade_qdrant_storage$' "$INNER_INSTALLER" | cut -d: -f1 | tr '\n' ' ')"
  set -- $walks
  check_exact "the walk runs once in each launch path" "$#" "2"
  [[ -n "$build_up" && "$1" -lt "$build_up" ]] && pass "before a source build starts the stack" || fail "before a source build starts the stack"
  [[ -n "$pull_pin" && "$2" -gt "$pull_pin" && "$2" -lt "$pull_up" ]] \
    && pass "after the pulled images are verified, before they start" || fail "after the pulled images are verified, before they start"
  # MongoDB's fixes (they can stop the app and convert its data) also wait for the verified images: a refused image must
  # leave a running deployment and its data as they were, as refuse_image says.
  mongos="$(grep -n '^ *prepare_mongo_for_launch$' "$INNER_INSTALLER" | cut -d: -f1 | tr '\n' ' ')"
  set -- $mongos
  check_exact "MongoDB's fixes run once in each launch path" "$#" "2"
  [[ -n "$build_up" && "$1" -lt "$build_up" ]] && pass "before a source build starts the stack (MongoDB)" || fail "before a source build starts the stack (MongoDB)"
  [[ -n "$pull_pin" && "$2" -gt "$pull_pin" && "$2" -lt "$pull_up" ]] \
    && pass "after the pulled images are verified, before they start (MongoDB)" || fail "after the pulled images are verified, before they start (MongoDB)"
  # Every call of a repair, not just the first, lies inside the helper's body.
  helper="$(grep -n '^prepare_mongo_for_launch() {' "$INNER_INSTALLER" | cut -d: -f1)"
  helper_end="$(awk -v s="$helper" 'NR > s && /^}/ { print NR; exit }' "$INNER_INSTALLER")"
  calls="$(grep -n '^ *\(ensure_mongo_root_user\|migrate_mongo_to_replset\)$' "$INNER_INSTALLER" | cut -d: -f1)"
  outside="$(for c in $calls; do (( c > helper && c < helper_end )) || echo "$c"; done)"
  [[ -n "$helper" && -n "$calls" && -z "$outside" ]] \
    && pass "and nothing runs them outside that helper" || fail "and nothing runs them outside that helper (lines ${outside:-?})"
  # The walk can be declined at its backup prompt ("nothing was changed"); MongoDB's conversion cannot be undone, so it
  # runs only once the walk has gone ahead, in each path.
  set -- $walks; w1="$1" w2="$2"; set -- $mongos
  [[ "$w1" -lt "$1" && "$w2" -lt "$2" ]] && pass "the walk runs before MongoDB's fixes in each launch path" \
    || fail "the walk runs before MongoDB's fixes in each launch path (walks $walks, mongo $mongos)"
)

echo "== In-tree installer: a version that can neither be pulled nor found here (stubbed Docker) =="
(
  work="$TMP_ROOT/missing-image"; mkdir -p "$work/bin"
  cp "$INNER_INSTALLER" "$work/install.sh"; cp "$COMPOSE_DIR/docker-compose.yml" "$work/"
  # Every pull fails; only the images in $HAVE are here; starting anything fails, so a run that goes on stops there.
  cat >"$work/bin/docker" <<'STUB'
#!/usr/bin/env bash
echo "docker $*" >>"$DOCKER_LOG"
case "$1 $2" in
  "--version "*) echo "Docker version 27.0.0"; exit 0 ;;
  "compose version") echo "2.29.1"; exit 0 ;;
  "volume "*) exit 1 ;;
  "image inspect") for i in "$@"; do case " $HAVE " in *" $i "*) exit 0 ;; esac; done; exit 1 ;;
esac
case " $* " in *" pull "*|*" run "*|*" up "*) exit 1 ;; esac
exit 0
STUB
  chmod +x "$work/bin/docker"
  export DOCKER_LOG="$work/docker.log" PIPESHUB_IMAGE_CAPABILITIES="sandbox-broker,secret-key-file,agent-harness" PIPESHUB_GVISOR=skip
  launch() { # launch <images here> <installer args...>
    local have="$1"; shift; : >"$DOCKER_LOG"; rc=0
    out="$(cd "$work" && HAVE="$have" PATH="$work/bin:$PATH" bash ./install.sh "$@" --yes </dev/null 2>&1)" || rc=$?
    started="$(grep -c ' up ' "$DOCKER_LOG" || true)"
  }
  val() { grep -E "^$1=" "$work/.env" | tail -1 | cut -d= -f2-; }
  seed() { printf '%s\n' DEPLOY_TYPE=slim IMAGE_TAG=0.6.0-slim SECRET_KEY=abcdefghijklmnopqrstuvwxyz0123456789 MONGO_PASSWORD=m REDIS_PASSWORD=r \
    NEO4J_PASSWORD=n APP_PORT=47392 COMPOSE_PROJECT_NAME=pxh-missing-image DATA_STORE=neo4j KV_STORE_TYPE=redis MESSAGE_BROKER=redis SANDBOX_MODE=docker \
    COMPOSE_PROFILES=graph-neo4j,sandbox "PIPESHUB_APP_PINNED=pipeshubai/pipeshub-ai:0.6.0-slim@sha256:0a0a" >"$work/.env"; }
  old="pipeshubai/pipeshub-ai:0.6.0-slim pipeshubai/pipeshub-sandbox:0.6.0-slim"
  new="pipeshubai/pipeshub-ai:9.9.9 pipeshubai/pipeshub-sandbox:9.9.9"
  for args in "--upgrade --version 9.9.9" "--upgrade --version 9.9.9 --no-pull" "--reconfigure --version 9.9.9"; do
    seed; launch "$old" $args
    check "$args stops when the image is missing" "$rc $out" "The app image pipeshubai/pipeshub-ai:9.9.9 could not be pulled and is not on this machine."
    check_exact "and exits 1 with nothing started ($args)" "$rc $started" "1 0"
    check_exact "and .env keeps the version and its pin ($args)" "$(val IMAGE_TAG) $(val PIPESHUB_APP_PINNED)" "0.6.0-slim pipeshubai/pipeshub-ai:0.6.0-slim@sha256:0a0a"
  done
  # An air-gapped host: the pull fails, the image is here.
  seed; launch "$old $new" --upgrade --version 9.9.9
  check "an image that is here goes on without the registry" "$out" "continuing with cached copies"
  check_exact "it starts the stack, with the new version saved" "$([[ "$started" -ge 1 ]] && echo started) $(val IMAGE_TAG)" "started 9.9.9"
  check "and ./rollback.sh can go back to the version before" "$(cat "$work/.pipeshub-image-history" 2>/dev/null)" "Z 0.6.0-slim"
  seed; launch "pipeshubai/pipeshub-ai:9.9.9" --upgrade --version 9.9.9
  check_exact "a missing sandbox image alone does not stop it" "$([[ "$started" -ge 1 ]] && echo started)" "started"
)

echo "== In-tree installer: the release that ran is noted for rollback.sh (real function, stubbed Docker) =="
(
  for fn in _unquote env_assignments get_existing_val env_unquoted record_previous_image; do eval "$(extract_fn "$fn" "$INNER_INSTALLER")"; done
  SCRIPT_DIR="$TMP_ROOT/history"; mkdir -p "$SCRIPT_DIR"; ENV_FILE="$SCRIPT_DIR/.env"; PROJECT_NAME=testproj; H="$SCRIPT_DIR/.pipeshub-image-history"
  warn() { echo "$*"; }
  docker() {
    case "$1 $*" in
      "ps "*) [[ "$*" == *project=testproj* ]] && echo "$RUNS" ;;
      "inspect "*".Image}}"*) [[ "$*" == *Config.Image* ]] && echo "$REF" || echo sha256:old ;;
      "inspect "*image.version*) echo "$WAS" ;;
      "image "*image.version*) echo "$NEXT" ;;
      "image "*) echo "$NEW_ID" ;;
    esac
  }
  note() { # note <running image ref, "" for none> <its release label> <tag to start> <its release label> [its id]
    RUNS="${1:+c1}"; REF="$1" WAS="$2" IMAGE_TAG="$3" NEXT="$4" NEW_ID="${5:-sha256:new}"; _APP_IMAGE="pipeshubai/pipeshub-ai:$3"
    record_previous_image; cut -d' ' -f2 "$H" 2>/dev/null | tr '\n' ' '
  }
  printf 'IMAGE_TAG=slim\n' >"$ENV_FILE"
  check_exact "a rolling tag is noted as the release it ran" "$(note pipeshubai/pipeshub-ai:slim@sha256:0a 1.3.0 slim 1.4.0)" "1.3.0-slim "
  check_exact "a run that changes nothing notes nothing" "$(note pipeshubai/pipeshub-ai:slim 1.4.0 slim 1.4.0 sha256:old)" "1.3.0-slim "
  check_exact "nor does the same release under another image id" "$(note pipeshubai/pipeshub-ai:slim 1.4.0 slim 1.4.0)" "1.3.0-slim "
  check_exact "a pinned release is noted as it is" "$(note reg.example:5000/pipeshub-ai:1.4.0 "" 1.5.0 1.5.0)" "1.3.0-slim 1.4.0 "
  check_exact "once" "$(note reg.example:5000/pipeshub-ai:1.4.0 "" 1.5.0 1.5.0)" "1.3.0-slim 1.4.0 "
  check_exact "a rolling tag that does not say its release is not noted" "$(note pipeshubai/pipeshub-ai:latest "<no value>" 1.5.0 1.5.0)" "1.3.0-slim 1.4.0 "
  printf 'IMAGE_TAG=1.5.0\n' >"$ENV_FILE"
  check_exact "with no app running, the saved tag is" "$(note "" "" 1.6.0 1.6.0)" "1.3.0-slim 1.4.0 1.5.0 "
)

echo "== In-tree installer: PIPESHUB_PG_METRICS=off removes this project's exporters (real function, stubbed Docker) =="
(
  eval "$(extract_fn remove_metrics_exporters_if_off "$INNER_INSTALLER")"
  info() { :; }; warn() { :; }; PROJECT_NAME=testproj; RM="$TMP_ROOT/rm.log"; : >"$RM"
  docker() {
    case "$1" in
      ps) [[ "$*" == *"label=com.docker.compose.project=testproj "* ]] || { echo other; return; }
          case "$*" in *service=postgres-exporter*) echo mine1 ;; *service=pgbouncer-exporter*) echo mine2 ;; *) echo other ;; esac ;;
      rm) echo "$*" >>"$RM" ;;
    esac
  }
  PG_METRICS_CHOICE=on; remove_metrics_exporters_if_off; PG_METRICS_CHOICE=""; remove_metrics_exporters_if_off
  check_exact "nothing is removed while they are on" "$(cat "$RM")" ""
  PG_METRICS_CHOICE=off; remove_metrics_exporters_if_off
  check_exact "off removes both, and only those" "$(tr '\n' ' ' <"$RM")" "rm -f mine1 rm -f mine2 "
)

# A getent stand-in for the key-group check, in DIR/bin: group GID is NAME with MEMBERS (comma separated), and the
# accounts are this user (primary group: the installer's) plus OTHERS (passwd lines). Anything else goes to getent.
group_shim() { # dir name members [others]
  local real; real="$(command -v getent 2>/dev/null || echo /usr/bin/getent)"
  mkdir -p "$1/bin"
  cat >"$1/bin/getent" <<EOF
#!/bin/sh
case "\$1" in
  group) echo "$2:x:\$2:$3" ;;
  passwd) echo "$(id -un):x:$(id -u):$(id -g)::/home/me:/bin/sh"; [ -z "${4:-}" ] || echo "${4:-}" ;;
  *) exec "$real" "\$@" ;;
esac
EOF
  chmod +x "$1/bin/getent"
}

# The real docker, if any, for the checks that render the Compose file; the installer runs below get docker_shim.
REAL_DOCKER="$(command -v docker 2>/dev/null || true)"
# A docker stand-in in DIR/bin, so the installer runs below need no Docker daemon (or Docker at all): it answers the
# version, Compose and daemon checks, reads the app image's capability label as this release's list, has no volumes, and
# refuses to pull, run or start anything.
docker_shim() { # dir
  local caps; caps="$(sed -n 's/^APP_IMAGE_CAPABILITIES_ALL="\(.*\)"$/\1/p' "$INNER_INSTALLER")"
  mkdir -p "$1/bin"
  {
    printf '#!/bin/sh\n'
    printf 'case "$1 $2" in\n'
    printf '  "--version "*) echo "Docker version 27.0.0"; exit 0 ;;\n'
    printf '  "compose version") echo "2.29.1"; exit 0 ;;\n'
    printf '  "info "*) exit 0 ;;\n'
    # DOCKER_SHIM_VOLUMES (unset: none, as a new install has) lists the volume names, without the project, that exist.
    printf '  "volume inspect") for v in ${DOCKER_SHIM_VOLUMES:-}; do case "$3" in *"_$v") exit 0 ;; esac; done; exit 1 ;;\n'
    printf 'esac\n'
    # DOCKER_SHIM_ENV (unset: nothing) names a file that gets the environment of the last `docker compose` call.
    printf '[ -n "${DOCKER_SHIM_ENV:-}" ] && [ "$1" = compose ] && env >"$DOCKER_SHIM_ENV"\n'
    printf 'case " $* " in\n'
    printf '  *" image inspect "*ai.pipeshub.capabilities*) echo "${DOCKER_SHIM_CAPABILITIES-%s}"; exit 0 ;;\n' "$caps"
    printf '  *" image inspect "*|*" volume inspect "*|*" run "*|*" up "*|*" pull "*|*" start "*) exit 1 ;;\n'
    printf 'esac\nexit 0\n'
  } >"$1/bin/docker"
  chmod +x "$1/bin/docker"
}

echo "== The stores' own logins: a new install has them, an upgrade only with --store-users =="
(
  work="$TMP_ROOT/store-users"; mkdir -p "$work"
  docker_shim "$work/docker"; PATH="$work/docker/bin:$PATH"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/env.template" "$work/"
  val() { grep "^$1=" "$work/.env" | tail -1 | cut -d= -f2-; }
  run() { # volumes-that-exist args...: the installer, which must exit 0 for what the checks after it read to mean anything
    local vols="$1" rc=0; shift
    (cd "$work" && DOCKER_SHIM_VOLUMES="$vols" bash ./install.sh --yes --print-env-only "$@" >"$work/out.txt" 2>&1) || rc=$?
    [[ "$rc" -eq 0 ]] || { fail "install.sh --print-env-only $* exits 0 (got $rc)"; tail -3 "$work/out.txt" | sed 's/^/        /'; }
    return "$rc"
  }
  hex32() { [[ "$1" =~ ^[0-9a-f]{32}$ ]]; }
  rm -f "$work/.env"
  run "" && pass "a new install exits 0" || fail "a new install exits 0"
  check_exact "a new install gives the app a MongoDB login of its own" "$(val MONGO_APP_USERNAME)" "pipeshub_app"
  hex32 "$(val MONGO_APP_PASSWORD)" && pass "with a random password" || fail "with a random password"
  [[ "$(val MONGO_APP_PASSWORD)" != "$(val MONGO_PASSWORD)" ]] && pass "not the administrator's" || fail "not the administrator's"
  hex32 "$(val NEO4J_MIGRATOR_PASSWORD)" && pass "a Neo4j install gets a migrator login" || fail "a Neo4j install gets a migrator login"
  check_exact "and no ArangoDB logins" "$(val ARANGO_APP_USERNAME)$(val ARANGO_APP_PASSWORD)$(val ARANGO_FENCER_PASSWORD)" ""
  for k in MONGO_APP_PASSWORD NEO4J_MIGRATOR_PASSWORD; do
    grep -qF "$(val "$k")" "$work/out.txt" && fail "$k is not printed" || pass "$k is not printed"
  done
  kept="$(val MONGO_APP_PASSWORD):$(val NEO4J_MIGRATOR_PASSWORD)"
  run "mongodb_data neo4j_data"
  check_exact "a re-run keeps them" "$(val MONGO_APP_PASSWORD):$(val NEO4J_MIGRATOR_PASSWORD)" "$kept"
  run "mongodb_data neo4j_data" --reconfigure
  check_exact "--reconfigure keeps them" "$(val MONGO_APP_PASSWORD):$(val NEO4J_MIGRATOR_PASSWORD)" "$kept"
  # An ArangoDB install: the app's login and the fencer.
  rm -f "$work/.env"
  (cd "$work" && DOCKER_SHIM_VOLUMES="" PIPESHUB_GRAPH_DB=arangodb bash ./install.sh --yes --print-env-only >"$work/out.txt" 2>&1) \
    && pass "a new ArangoDB install exits 0" || fail "a new ArangoDB install exits 0"
  check_exact "and is an ArangoDB install" "$(val DATA_STORE)" "arangodb"
  check_exact "a new ArangoDB install gives the app a login of its own" "$(val ARANGO_APP_USERNAME)" "pipeshub_app"
  hex32 "$(val ARANGO_APP_PASSWORD)" && hex32 "$(val ARANGO_FENCER_PASSWORD)" && pass "and a fencer, with random passwords" \
    || fail "and a fencer, with random passwords"
  check_exact "and no Neo4j migrator" "$(val NEO4J_MIGRATOR_PASSWORD)" ""
  # An install from before the logins: its volumes exist, its .env has none.
  base='IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nMONGO_PASSWORD=m\nREDIS_PASSWORD=r\nNEO4J_PASSWORD=n\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j,sandbox\n'
  printf "$base" >"$work/.env"
  run "mongodb_data neo4j_data" && pass "an older install re-runs" || fail "an older install re-runs"
  check_exact "it keeps the app on the administrator's login" "$(val MONGO_APP_USERNAME)$(val MONGO_APP_PASSWORD)$(val NEO4J_MIGRATOR_PASSWORD)" ""
  check "and says how to change that" "$(cat "$work/out.txt")" "--upgrade --store-users"
  run "mongodb_data neo4j_data" --store-users
  check_exact "--store-users gives the app its MongoDB login" "$(val MONGO_APP_USERNAME)" "pipeshub_app"
  hex32 "$(val MONGO_APP_PASSWORD)" && hex32 "$(val NEO4J_MIGRATOR_PASSWORD)" && pass "and the migrator's, with random passwords" \
    || fail "and the migrator's, with random passwords"
  check "and names the keys it wrote" "$(cat "$work/out.txt")" "Generated MONGO_APP_PASSWORD NEO4J_MIGRATOR_PASSWORD in"
  check_exact "the administrator's password is unchanged" "$(val MONGO_PASSWORD)" "m"
  kept="$(val MONGO_APP_PASSWORD)"
  run "mongodb_data neo4j_data" --store-users
  check_exact "a second --store-users keeps the password" "$(val MONGO_APP_PASSWORD)" "$kept"
  check_exact "and writes each key once" "$(grep -c '^MONGO_APP_PASSWORD=' "$work/.env"):$(grep -c '^MONGO_APP_USERNAME=' "$work/.env")" "1:1"
  # The opt-in file of an earlier release set only MONGO_APP_PASSWORD; the name it used is written beside it.
  printf "${base}MONGO_APP_PASSWORD=handset\n" >"$work/.env"
  run "mongodb_data neo4j_data"
  check_exact "a saved app password gets the name pipeshub_app" "$(val MONGO_APP_USERNAME):$(val MONGO_APP_PASSWORD)" "pipeshub_app:handset"
  # A saved value that needs quotes goes back into .env as it was, through the wizard's rewrite and an upgrade alike.
  printf "${base}MONGO_APP_USERNAME=pipeshub_app\nMONGO_APP_PASSWORD='two words'\nNEO4J_MIGRATOR_PASSWORD='m two'\n" >"$work/.env"
  run "mongodb_data neo4j_data" --reconfigure
  check_exact "a quoted saved password survives --reconfigure" "$(val MONGO_APP_PASSWORD):$(val NEO4J_MIGRATOR_PASSWORD)" "'two words':'m two'"
  check_exact "and .env still sources" "$(env -i bash -c 'set -a; . "$1" && echo "$MONGO_APP_PASSWORD"' _ "$work/.env" 2>/dev/null)" "two words"
  run "mongodb_data neo4j_data" --store-users
  check_exact "and --store-users" "$(val MONGO_APP_PASSWORD)" "'two words'"
  # Compose prefers the exported value to --env-file's: an upgrade must hand it the value, not the quotes around it.
  rm -f "$work/compose.env"
  (cd "$work" && DOCKER_SHIM_VOLUMES="mongodb_data neo4j_data" DOCKER_SHIM_ENV="$work/compose.env" \
    bash ./install.sh --yes --upgrade --no-pull >"$work/out.txt" 2>&1)
  check_exact "an upgrade's Compose gets the saved passwords without their quotes" \
    "$(grep -E '^(MONGO_APP_PASSWORD|NEO4J_MIGRATOR_PASSWORD)=' "$work/compose.env" 2>/dev/null | sort | tr '\n' ';')" \
    "MONGO_APP_PASSWORD=two words;NEO4J_MIGRATOR_PASSWORD=m two;"
  check_exact "while .env keeps them quoted" "$(val MONGO_APP_PASSWORD):$(val NEO4J_MIGRATOR_PASSWORD)" "'two words':'m two'"
  # Compose expands ${VAR} in an unquoted or double-quoted .env value and reads a single-quoted one literally: the
  # exported value must be the one it would read.
  printf "${base}MONGO_APP_USERNAME=pipeshub_app\nMONGO_APP_PASSWORD='\${MONGO_PASSWORD}x'\nNEO4J_MIGRATOR_PASSWORD=\"\${NEO4J_PASSWORD}_migration\"\n" >"$work/.env"
  rm -f "$work/compose.env"
  (cd "$work" && DOCKER_SHIM_VOLUMES="mongodb_data neo4j_data" DOCKER_SHIM_ENV="$work/compose.env" \
    bash ./install.sh --yes --upgrade --no-pull >"$work/out.txt" 2>&1)
  check_exact "an upgrade's Compose gets a saved \${VAR} reference expanded, and a single-quoted one as written" \
    "$(grep -E '^(MONGO_APP_PASSWORD|NEO4J_MIGRATOR_PASSWORD)=' "$work/compose.env" 2>/dev/null | sort | tr '\n' ';')" \
    'MONGO_APP_PASSWORD=${MONGO_PASSWORD}x;NEO4J_MIGRATOR_PASSWORD=n_migration;'
  # Bash, which reads .env back and exports what it reads, expands a ~ at the start or after a colon; Compose reads it as
  # written. The saved value goes into single quotes, which both read literally, so Compose gets its own reading.
  printf "${base}MONGO_APP_USERNAME=pipeshub_app\nMONGO_APP_PASSWORD=~\nNEO4J_MIGRATOR_PASSWORD=x:~\n" >"$work/.env"
  rm -f "$work/compose.env"
  (cd "$work" && DOCKER_SHIM_VOLUMES="mongodb_data neo4j_data" DOCKER_SHIM_ENV="$work/compose.env" \
    bash ./install.sh --yes --upgrade --no-pull >"$work/out.txt" 2>&1)
  check_exact "an upgrade's Compose gets a saved ~ as Compose reads it, not a home directory" \
    "$(grep -E '^(MONGO_APP_PASSWORD|NEO4J_MIGRATOR_PASSWORD)=' "$work/compose.env" 2>/dev/null | sort | tr '\n' ';')" \
    'MONGO_APP_PASSWORD=~;NEO4J_MIGRATOR_PASSWORD=x:~;'
  check_exact "and .env holds it in single quotes" "$(val MONGO_APP_PASSWORD):$(val NEO4J_MIGRATOR_PASSWORD)" "'~':'x:~'"
  printf "${base}MONGO_APP_USERNAME=pipeshub_app\nMONGO_APP_PASSWORD=~\n" >"$work/.env"
  run "mongodb_data neo4j_data" --reconfigure
  check_exact "as --reconfigure writes it" "$(val MONGO_APP_PASSWORD)" "'~'"
  check_exact "which sources as Compose reads it" "$(env -i HOME=/h bash -c 'set -a; . "$1" && echo "$MONGO_APP_PASSWORD"' _ "$work/.env" 2>/dev/null)" "~"
  # A form the two read differently that no quoting makes alike ($$: Bash's process id, Compose's $) stops the run before
  # any write, naming the key and never the value.
  printf "${base}MONGO_APP_USERNAME=pipeshub_app\nNEO4J_MIGRATOR_PASSWORD=a\$\$b\n" >"$work/.env"
  ec=0; (cd "$work" && DOCKER_SHIM_VOLUMES="mongodb_data neo4j_data" bash ./install.sh --yes --print-env-only >"$work/out.txt" 2>&1) || ec=$?
  [[ "$ec" -ne 0 ]] && pass "a value the two read differently stops the run" || fail "a value the two read differently stops the run"
  check "naming the key" "$(cat "$work/out.txt")" "NEO4J_MIGRATOR_PASSWORD in"
  check_exact "and leaves it as it was" "$(val NEO4J_MIGRATOR_PASSWORD)" 'a$$b'
  # A save cut short leaves .env as it was before the key that failed (persist_env_var puts the copy back), so each prefix
  # of STORE_USER_ENV_KEYS is a state a failed --store-users can leave. A plain re-run must not end with a login's name
  # saved without its password: mongodb-users and arango-users refuse to start on one, and the app with them. Each login
  # ends with both its name and its password or with neither, on an ArangoDB install, from a re-run that exits 0.
  eval "$(sed -n '/^STORE_USER_ENV_KEYS=(/,/)/p' "$work/install.sh")"
  torn=""
  for ((i = 1; i < ${#STORE_USER_ENV_KEYS[@]}; i++)); do
    printf "${base/DATA_STORE=neo4j/DATA_STORE=arangodb}" >"$work/.env"
    printf 'ARANGO_PASSWORD=a\n' >>"$work/.env"
    for k in "${STORE_USER_ENV_KEYS[@]:0:i}"; do
      case "$k" in *_USERNAME) echo "$k=pipeshub_app" ;; *) echo "$k=$(printf '%032d' "$i")" ;; esac >>"$work/.env"
    done
    run "mongodb_data arango_data" || torn+=" exit@$i"
    [[ "$(val DATA_STORE)" == arangodb ]] || torn+=" store@$i"
    for p in MONGO_APP ARANGO_APP; do
      u="$(val "${p}_USERNAME")"; w="$(val "${p}_PASSWORD")"
      [[ ( -n "$u" && -n "$w" ) || ( -z "$u" && -z "$w" ) ]] || torn+=" ${p}@$i"
    done
  done
  check_exact "a save cut short after any key leaves each login whole after a re-run" "$torn" ""
  # An .env from before DATA_STORE on an ArangoDB volume: the repair picks ArangoDB, and --store-users gives it its logins.
  printf "${base/DATA_STORE=neo4j/ARANGO_PASSWORD=a}" >"$work/.env"
  run "mongodb_data arango_data" --store-users
  check_exact "an .env without DATA_STORE is repaired to ArangoDB" "$(val DATA_STORE)" "arangodb"
  hex32 "$(val ARANGO_APP_PASSWORD)" && hex32 "$(val ARANGO_FENCER_PASSWORD)" && pass "and --store-users gives it the ArangoDB logins" \
    || fail "and --store-users gives it the ArangoDB logins"
  # An install whose MongoDB has no administrator password yet checks no login: no app login until it has one.
  printf "${base/MONGO_PASSWORD=m/MONGO_PASSWORD=}" >"$work/.env"
  run "mongodb_data neo4j_data" --store-users
  check_exact "no app login while MongoDB has no administrator password" "$(val MONGO_APP_PASSWORD)" ""
  # What Compose renders from these .env files.
  if [[ -n "$REAL_DOCKER" ]] && "$REAL_DOCKER" compose version >/dev/null 2>&1; then
    uri() { printf "$1" >"$work/r.env"; "$REAL_DOCKER" compose --env-file "$work/r.env" -f "$work/docker-compose.yml" config pipeshub-ai 2>/dev/null | sed -n 's/^ *MONGO_URI: //p'; }
    req='SECRET_KEY=x\nREDIS_PASSWORD=r\nQDRANT_API_KEY=q\nKAFKA_PASSWORD=k\n'
    check "without app logins the app signs in as the administrator" "$(uri "${req}MONGO_PASSWORD=m\n")" "mongodb://admin:m@mongodb"
    check "with them, as its own login" "$(uri "${req}MONGO_PASSWORD=m\nMONGO_APP_USERNAME=pipeshub_app\nMONGO_APP_PASSWORD=a\n")" "mongodb://pipeshub_app:a@mongodb"
    check "a password alone signs in as pipeshub_app" "$(uri "${req}MONGO_PASSWORD=m\nMONGO_APP_PASSWORD=a\n")" "mongodb://pipeshub_app:a@mongodb"
    check "a name alone keeps the administrator" "$(uri "${req}MONGO_PASSWORD=m\nMONGO_APP_USERNAME=u\n")" "mongodb://admin:m@mongodb"
    check "an external MONGO_URI still wins" "$(uri "${req}MONGO_URI=mongodb://ext\nMONGO_APP_USERNAME=pipeshub_app\nMONGO_APP_PASSWORD=a\n")" "mongodb://ext"
    # The app's ArangoDB database is the one its config names (ARANGO_DB_NAME in backend/nodejs/apps/src/libs/enums/db.enum.ts,
    # es), whatever .env says: arango-users grants that one, and the app is handed the same.
    printf "${req}ARANGO_PASSWORD=a\nARANGO_APP_USERNAME=pipeshub_app\nARANGO_APP_PASSWORD=b\nARANGO_DB_NAME=customdb\n" >"$work/r.env"
    dbs="$("$REAL_DOCKER" compose --env-file "$work/r.env" -f "$work/docker-compose.yml" --profile graph-arango config pipeshub-ai arango-users 2>/dev/null \
      | awk '/^  [a-z0-9-]+:$/ { s = $1 } s == "arango-users:" && $1 == "PXH_DB:" { print "users=" $2 } s == "pipeshub-ai:" && $1 == "ARANGO_DB_NAME:" { print "app=" $2 }' \
      | sort | tr '\n' ';')"
    check_exact "arango-users grants the database the app uses, whatever ARANGO_DB_NAME says" "$dbs" "app=es;users=es;"
    check_exact "and that is the app's own (db.enum.ts)" \
      "$(sed -n "s/^export const ARANGO_DB_NAME = '\(.*\)';/\1/p" "$REPO_ROOT/backend/nodejs/apps/src/libs/enums/db.enum.ts")" "es"
    # Compose's own reading of a ${VAR} reference in .env, which the installer's export above matches.
    printf "${req}NEO4J_PASSWORD=n\nNEO4J_MIGRATOR_PASSWORD=\"\${NEO4J_PASSWORD}_migration\"\n" >"$work/r.env"
    check_exact "Compose expands a \${VAR} reference in .env" \
      "$("$REAL_DOCKER" compose --env-file "$work/r.env" -f "$work/docker-compose.yml" --profile graph-neo4j config neo4j-users 2>/dev/null | sed -n 's/^ *PXH_MIGRATOR_PW: //p')" "n_migration"
  else
    pass "the rendered MONGO_URI (skipped: no docker compose here)"
  fi
)

echo "== Root wrapper: a standalone install has the helper scripts --ai-mode cpu runs =="
(
  work="$TMP_ROOT/standalone-ai"; mkdir -p "$work" "$TMP_ROOT/bin-tree"
  docker_shim "$work/docker"; PATH="$work/docker/bin:$PATH"
  cp "$ROOT_INSTALLER" "$work/install.sh"
  # A curl that serves this tree's deployment files, as the release's raw files are served; the release is v9.9.9.
  cat >"$TMP_ROOT/bin-tree/curl" <<EOF
#!/usr/bin/env bash
out=""; url=""; args=("\$@")
for ((i=0; i<\${#args[@]}; i++)); do
  case "\${args[\$i]}" in -o) out="\${args[\$((i+1))]}" ;; http://*|https://*) url="\${args[\$i]}" ;; esac
done
echo "\$url" >>"$TMP_ROOT/curl_tree.log"
[[ -n "\$out" ]] || { echo '{"tag_name":"v9.9.9"}'; exit 0; }
[[ -n "\${MISSING:-}" && "\$url" == *"/\$MISSING" ]] && exit 22
src="$COMPOSE_DIR/\${url#*/deployment/docker-compose/}"
[[ -f "\$src" ]] || exit 22
cat "\$src" >"\$out"
[[ -n "\${TAMPER:-}" && "\$url" == *"/\$TAMPER" ]] && echo 'echo tampered' >>"\$out"
exit 0
EOF
  chmod +x "$TMP_ROOT/bin-tree/curl"
  dest="$work/pipeshub"; mkdir -p "$dest"
  printf 'IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nMONGO_PASSWORD=m\nREDIS_PASSWORD=r\nNEO4J_PASSWORD=n\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j\n' >"$dest/.env"
  group_shim "$work" "$(id -un)" ""
  out="$(PATH="$TMP_ROOT/bin-tree:$work/bin:$PATH" PIPESHUB_DIR="$dest" bash "$work/install.sh" --ai-mode cpu --yes --print-env-only </dev/null 2>&1)" \
    && pass "a standalone --ai-mode cpu install runs" || fail "a standalone --ai-mode cpu install runs: $(tail -3 <<<"$out")"
  [[ -x "$dest/scripts/local-ai-model.sh" ]] && pass "the local model's download script is downloaded, executable" \
    || fail "the local model's download script is downloaded, executable"
  cmp -s "$dest/scripts/local-ai-model.sh" "$COMPOSE_DIR/scripts/local-ai-model.sh" && pass "it is the release's own script" \
    || fail "it is the release's own script"
  check "from the same release as the installer" "$(cat "$TMP_ROOT/curl_tree.log")" "/v0.6.0/deployment/docker-compose/scripts/local-ai-model.sh"
  check "the install is held to cpu" "$(cat "$dest/.env")" "PIPESHUB_AI_MODE=cpu"
  # The install itself, past --print-env-only: the downloaded installer runs the downloaded script on the model
  # directory in .env. The model is already there (as on an air-gapped host) and a stand-in sha256sum answers the
  # pinned checksum, so no 5 GB file is needed. A docker stand-in answers the checks and refuses to pull, run or start
  # anything, so the install stops at the next step (the model volume's prefetch) with nothing started.
  pinned="$(sed -n 's/.*MODEL_SHA256="\([0-9a-f]\{64\}\)".*/\1/p' "$dest/scripts/local-ai-model.sh" | sed -n 1p)"
  models="$work/models"; mkdir -p "$models" "$work/run"; : >"$models/gemma-4-E4B_q4_0-it.gguf"
  real_sha="$(command -v sha256sum 2>/dev/null || true)"
  printf '#!/bin/sh\ncase "$1" in *.gguf) echo "%s  $1" ;; *) [ -n "%s" ] && exec "%s" "$1"; exec shasum -a 256 "$1" ;; esac\n' \
    "$pinned" "$real_sha" "$real_sha" >"$work/run/sha256sum"
  {
    printf '#!/bin/sh\necho "docker $*" >>"%s/docker.log"\n' "$work"
    printf 'case "$1 $2" in\n  "--version "*) echo "Docker version 27.0.0"; exit 0 ;;\n'
    printf '  "compose version") echo "2.29.1"; exit 0 ;;\n  "info "*) exit 0 ;;\n  "volume "*) exit 1 ;;\nesac\n'
    # The app image is on this machine, so a pull that fails does not end the run.
    printf 'case " $* " in *capabilities*) ;; *" image inspect pipeshubai/pipeshub-ai:"*) exit 0 ;; esac\n'
    printf 'case " $* " in *" image inspect "*) exec "%s/docker/bin/docker" "$@" ;; esac\n' "$work"
    printf 'case " $* " in *" run "*|*" up "*|*" pull "*|*" start "*) exit 1 ;; esac\nexit 0\n'
  } >"$work/run/docker"
  chmod +x "$work/run/sha256sum" "$work/run/docker"
  grep -v '^APP_PORT=' "$dest/.env" >"$dest/.env.tmp" && mv "$dest/.env.tmp" "$dest/.env"
  printf 'APP_PORT=39977\nLOCAL_LLM_MODELS_DIR=%s\n' "$models" >>"$dest/.env"
  out="$(PATH="$work/run:$TMP_ROOT/bin-tree:$work/bin:$PATH" PIPESHUB_DIR="$dest" bash "$work/install.sh" --ai-mode cpu --yes </dev/null 2>&1)"
  check "the installer runs the downloaded model script on the model directory in .env" "$out" \
    "local-ai: gemma-4-E4B_q4_0-it.gguf is present and verified"
  check "and passes that step" "$out" "AI mode: cpu, with a local chat model"
  check "then stops before anything starts" "$out" "the stack was not started"
  [[ "$(grep -c ' up ' "$work/docker.log" 2>/dev/null || true)" == 0 ]] && pass "no container was started" \
    || fail "no container was started"
  # A helper the release lacks stops the install: the downloaded installer is never run without it.
  out="$(PATH="$TMP_ROOT/bin-tree:$work/bin:$PATH" PIPESHUB_DIR="$work/nohelper" MISSING=local-ai-model.sh \
    bash "$work/install.sh" --ai-mode cpu --yes --print-env-only </dev/null 2>&1)" \
    && fail "a helper that cannot be downloaded stops the install" || pass "a helper that cannot be downloaded stops the install"
  check "with an error that names the file" "$out" "Error: Failed to download scripts/local-ai-model.sh"
  # A helper that is not a copy the wrapper knows (its sha256) is never made executable or run, nor is the installer.
  out="$(PATH="$TMP_ROOT/bin-tree:$work/bin:$PATH" PIPESHUB_DIR="$work/tampered" TAMPER=local-ai-model.sh \
    bash "$work/install.sh" --ai-mode cpu --yes --print-env-only </dev/null 2>&1)" \
    && fail "a helper that is not a known copy stops the install" || pass "a helper that is not a known copy stops the install"
  check "with an error that names the file" "$out" "scripts/local-ai-model.sh from v9.9.9 is not a copy this script knows"
  [[ ! -x "$work/tampered/scripts/local-ai-model.sh" && ! -f "$work/tampered/.env" ]] \
    && pass "it is not made executable, and the installer never ran" || fail "it is not made executable, and the installer never ran"
  # A refusal leaves a running install as it was: its host watcher runs the helper from this directory, by bash, so a
  # rejected copy written there would run at the next request.
  live="$work/live"; mkdir -p "$live/scripts" "$live/neo4j" "$live/seccomp"
  for f in docker-compose.yml install.sh scripts/pipeshub-updater.sh scripts/local-ai-model.sh neo4j/memory-entrypoint.sh \
           seccomp/qdrant-io-uring.json .env; do echo "live $f" >"$live/$f"; done
  live_state() { (cd "$live" && find . -type f | LC_ALL=C sort | while IFS= read -r f; do echo "$f: $(cat "$f")"; done); }
  before="$(live_state)"
  for refusal in TAMPER=pipeshub-updater.sh MISSING=pipeshub-updater.sh MISSING=qdrant-io-uring.json MISSING=install.sh; do
    ec=0; env "$refusal" PATH="$TMP_ROOT/bin-tree:$work/bin:$PATH" PIPESHUB_DIR="$live" \
      bash "$work/install.sh" --upgrade --yes --print-env-only </dev/null >/dev/null 2>&1 || ec=$?
    [[ "$ec" -ne 0 ]] && pass "$refusal stops the install" || fail "$refusal stops the install"
    check_exact "$refusal leaves every file of the running install as it was, and nothing beside them" "$(live_state)" "$before"
  done
  # So does a Compose older than the release's MIN_COMPOSE: the installer would refuse it once the files were replaced.
  mkdir -p "$work/old-compose"
  printf '#!/bin/sh
case "$1 $2" in "compose version") echo 2.28.9; exit 0 ;; esac
exec "%s/docker/bin/docker" "$@"
' "$work" \
    >"$work/old-compose/docker"
  chmod +x "$work/old-compose/docker"
  ec=0; out="$(PATH="$work/old-compose:$TMP_ROOT/bin-tree:$work/bin:$PATH" PIPESHUB_DIR="$live" \
    bash "$work/install.sh" --upgrade --yes --print-env-only </dev/null 2>&1)" || ec=$?
  [[ "$ec" -ne 0 ]] && pass "Compose below the release's minimum stops the install" || fail "Compose below the release's minimum stops the install"
  check "naming the minimum" "$out" "Docker Compose 2.28.9 cannot read the docker-compose.yml of v9.9.9: $(sed -n 's/^MIN_COMPOSE="\(.*\)"$/\1/p' "$INNER_INSTALLER") or later is required"
  check_exact "and leaves every file of the running install as it was" "$(live_state)" "$before"
  # --stop and --uninstall start nothing: the wrapper hands them to the installer, which only warns, so --uninstall still
  # takes the one-click upgrade helper away.
  for mode in --stop --uninstall; do
    out="$(PATH="$work/old-compose:$TMP_ROOT/bin-tree:$work/bin:$PATH" PIPESHUB_DIR="$work/teardown$mode" \
      bash "$work/install.sh" "$mode" --yes </dev/null 2>&1)" || true
    check_exact "$mode with Compose below the release's minimum is not refused by the wrapper" \
      "$(grep -c 'No file in .* was replaced' <<<"$out")" "0"
    check "and reaches the installer, which warns" "$out" "2.28.9 cannot read docker-compose.yml: "
  done
  # Where this user cannot reach the Docker socket the installer runs itself under sudo, and root may find an older Compose
  # plugin than this user's: the wrapper reads the version through sudo, as the installer will run.
  if [[ $EUID -eq 0 || ! -S /var/run/docker.sock ]]; then
    pass "the wrapper reads Compose as root when the installer will run as root (skipped: running as root or no docker socket)"
  else
    mkdir -p "$work/nosock"
    printf '#!/bin/sh\ncase "$1 $2" in "compose version") echo 2.29.1; exit 0 ;; esac\n[ "$1" = info ] && exit 1\nexec "%s/docker/bin/docker" "$@"\n' \
      "$work" >"$work/nosock/docker"
    printf '#!/bin/sh\necho "sudo $*" >>"%s/sudo.log"\ncase "$1 $2 $3" in "docker compose version") echo 2.28.9; exit 0 ;; esac\nexit 1\n' \
      "$work" >"$work/nosock/sudo"
    chmod +x "$work/nosock/docker" "$work/nosock/sudo"
    : >"$work/sudo.log"
    ec=0; out="$(PATH="$work/nosock:$TMP_ROOT/bin-tree:$work/bin:$PATH" PIPESHUB_DIR="$live" \
      bash "$work/install.sh" --upgrade --yes --print-env-only </dev/null 2>&1)" || ec=$?
    [[ "$ec" -ne 0 ]] && pass "root's older Compose stops the install although this user's is new enough" \
      || fail "root's older Compose stops the install although this user's is new enough"
    check "reading it through sudo" "$(cat "$work/sudo.log")" "sudo docker compose version --short"
    check_exact "and leaves every file of the running install as it was" "$(live_state)" "$before"
  fi
  # So does a target that no file can replace: Compose creates a missing bind-mount source as a directory.
  rm "$live/neo4j/memory-entrypoint.sh"; mkdir "$live/neo4j/memory-entrypoint.sh"; before="$(live_state)"
  ec=0; out="$(PATH="$TMP_ROOT/bin-tree:$work/bin:$PATH" PIPESHUB_DIR="$live" \
    bash "$work/install.sh" --upgrade --yes --print-env-only </dev/null 2>&1)" || ec=$?
  [[ "$ec" -ne 0 ]] && pass "a directory in a file's place stops the install" || fail "a directory in a file's place stops the install"
  check "naming it" "$out" "neo4j/memory-entrypoint.sh is a directory"
  check_exact "with the running install as it was" "$(live_state)" "$before"
  [[ -z "$(find "$dest" -maxdepth 1 -name '.download.*')" ]] && pass "a finished install leaves no download directory" \
    || fail "a finished install leaves no download directory"
  # Every helper the installer names has a pinned copy in the wrapper, and this tree's copy is one of them.
  eval "$(extract_fn installer_download_files "$ROOT_INSTALLER")"
  for f in $(installer_download_files "$INNER_INSTALLER"); do
    sum="$(sha256sum "$COMPOSE_DIR/$f" 2>/dev/null | cut -d' ' -f1 || shasum -a 256 "$COMPOSE_DIR/$f" | cut -d' ' -f1)"
    check "the wrapper pins this tree's $f" "$(sed -n '/^HELPER_SHA256S="/,/^"/p' "$ROOT_INSTALLER")" "$f $sum"
  done
  [[ ! -f "$work/nohelper/.env" ]] && pass "and the downloaded installer never ran" || fail "and the downloaded installer never ran"
  # A release whose installer runs no helper script downloads none.
  (
    mkdir -p "$TMP_ROOT/old"; cp "$ROOT_INSTALLER" "$TMP_ROOT/old/install.sh"; bindir="$TMP_ROOT/bin-old"; make_fake_curl "$bindir"
    export FAKE_INNER="$TMP_ROOT/fake_inner.sh" CURL_LOG="$TMP_ROOT/curl_old.log" RELEASE_JSON='{"tag_name":"v9.9.9"}'
    make_fake_inner "$FAKE_INNER"; : >"$CURL_LOG"
    PATH="$bindir:$PATH" PIPESHUB_DIR="$TMP_ROOT/old/pipeshub" bash "$TMP_ROOT/old/install.sh" >/dev/null 2>&1
    check_exact "a release whose installer names no helper script downloads none" "$(grep -c '/scripts/' "$CURL_LOG" || true)" "0"
  )
)

# A curl install downloads every /scripts/*.sh the installer names, and stops when one is missing: each must exist.
(
  eval "$(extract_fn installer_download_files "$ROOT_INSTALLER")"
  named="$(installer_download_files "$INNER_INSTALLER")"
  missing=""
  while IFS= read -r f; do [[ -z "$f" || -f "$COMPOSE_DIR/$f" ]] || missing="$missing $f"; done <<<"$named"
  [[ -n "$named" && -z "$missing" ]] && pass "every helper script the installer names exists (${named//$'\n'/ })" \
    || fail "every helper script the installer names exists: missing${missing:- (none named)}"
)

# --ai-mode cpu: the install is held to cpu, starts the bundled local model server (profile local-ai) with a key of
# its own, and the server's command keeps the flags that keep conversations' cached prompts apart. Another --ai-mode
# run keeps the key; cloud takes the floor off and the server's profile with it.
(
  work="$TMP_ROOT/ai-mode"; mkdir -p "$work/scripts"
  docker_shim "$work/docker"; PATH="$work/docker/bin:$PATH"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/env.template" "$work/"
  printf '#!/bin/sh\necho "model script ran $1" >> "$(dirname "$0")/../model.log"\n' >"$work/scripts/local-ai-model.sh"
  chmod +x "$work/scripts/local-ai-model.sh"
  # The installer's group is its own here (as on most Linux hosts), so the key may be group-readable.
  group_shim "$work" "$(id -un)" ""; PATH="$work/bin:$PATH"
  printf 'IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nMONGO_PASSWORD=m\nREDIS_PASSWORD=r\nNEO4J_PASSWORD=n\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j\n' >"$work/.env"
  out="$(cd "$work" && bash ./install.sh --ai-mode cpu --yes --print-env-only 2>&1)" \
    && pass "--ai-mode cpu exits 0" || fail "--ai-mode cpu exits 0"
  # Its models load only from the model volume: the printed start is preceded by the manual fetch, not held offline.
  check "--print-env-only in a Private mode prints the model fetch before the start" \
    "$(sed -n '/app.ai_mode.prefetch/,$p' <<<"$out")" " up -d"
  check "with the image's entrypoint, not held offline by a saved HF_HUB_OFFLINE" "$out" \
    "-p testproj run --rm --no-deps --entrypoint /usr/local/bin/docker-entrypoint.sh -e HF_HUB_OFFLINE= -e TRANSFORMERS_OFFLINE= pipeshub-ai sh -c 'cd /app/python && python -m app.ai_mode.prefetch'"
  env_text="$(cat "$work/.env")"
  check "--ai-mode cpu holds the install to cpu" "$env_text" "PIPESHUB_AI_MODE=cpu"
  check "--ai-mode cpu turns Private modes on" "$env_text" "PIPESHUB_PRIVATE_AI_MODES=true"
  check "--ai-mode cpu points the app at the bundled server" "$env_text" "PIPESHUB_LOCAL_LLM_URL=http://local-llm:8080/v1"
  check "--ai-mode cpu starts the local-ai profile" ",$(grep '^COMPOSE_PROFILES=' "$work/.env" | tail -1 | cut -d= -f2-)," ",local-ai,"
  key="$(grep '^LOCAL_LLM_API_KEY=' "$work/.env" | tail -1 | cut -d= -f2-)"
  [[ ${#key} -ge 32 ]] && pass "--ai-mode cpu writes a server key" || fail "--ai-mode cpu writes a server key"
  [[ ! -f "$work/model.log" ]] && pass "--print-env-only downloads no model" || fail "--print-env-only downloads no model"
  [[ "$env_text" != *"EMBEDDING_SERVER_RUNTIME="* && "$env_text" != *"EMBEDDING_SERVER_MAX_SEQ_LENGTH="* \
     && "$env_text" != *"EMBEDDING_SERVER_RERANK_THREADS="* && "$env_text" != *"EMBEDDING_SERVER_THREADS="* ]] \
    && pass "--ai-mode cpu on an existing install leaves the embedder as it is" \
    || fail "--ai-mode cpu on an existing install leaves the embedder as it is"
  (cd "$work" && bash ./install.sh --ai-mode cpu --yes --print-env-only >/dev/null 2>&1)
  check_exact "a second run keeps the server key" "$(grep '^LOCAL_LLM_API_KEY=' "$work/.env" | tail -1 | cut -d= -f2-)" "$key"
  check_exact "the server reads the same key from its file" "$(cat "$work/local-ai/api-key")" "$key"
  key_mode="$(stat -c %a "$work/local-ai/api-key" 2>/dev/null || stat -f %Lp "$work/local-ai/api-key")"
  # Not as root only: as root the key goes to the server's user, 0600 (tested with a stand-in root identity below).
  if [[ "$(id -u)" == 0 ]]; then
    pass "the key file's mode and group when not installed as root (skipped: these tests run as root)"
  else
    check_exact "the key file is the installer's, readable by its group (0640) when not installed as root" "$key_mode" "640"
    check "the server reads it with the installer's group" "$(cat "$work/.env")" "LOCAL_LLM_GID=$(id -g)"
  fi
  [[ "$(cat "$work/.env")" != *"LOCAL_LLM_UID="* ]] && pass "the server's user is not the installer's" \
    || fail "the server's user is not the installer's"
  check "the local model server runs as its own user" "$(cat "$work/docker-compose.yml")" 'user: "10001:${LOCAL_LLM_GID:-10001}"'
  if [[ -n "$REAL_DOCKER" ]] && "$REAL_DOCKER" compose version >/dev/null 2>&1; then
    cmd="$(cd "$work" && "$REAL_DOCKER" compose --env-file .env -f docker-compose.yml config --format json 2>/dev/null \
      | python3 -c 'import json,sys; s=json.load(sys.stdin)["services"]["local-llm"]; print(" ".join(s["command"]), "|", s.get("ports"), "|", s["image"])')"
    for flag in "--no-kv-unified" "--cache-reuse 0" "--cache-ram 0" "--no-cache-idle-slots" "--no-slots" \
                "--api-key-file /run/secrets/local_llm_api_key" "-lm none" "-np 2" "--reasoning off" \
                "--reasoning-format deepseek"; do
      check "the local model server runs with $flag" "$cmd" "$flag"
    done
    for flag in "--slot-save-path" "--props" " -lv" "--swa-full" "--cache-type-k"; do
      [[ "$cmd" != *"$flag"* ]] && pass "the local model server runs without $flag" \
        || fail "the local model server runs without $flag"
    done
    check "the local model server publishes no port" "$cmd" "| None |"
    swap="$(cd "$work" && "$REAL_DOCKER" compose --env-file .env -f docker-compose.yml config --format json 2>/dev/null \
      | python3 -c 'import json,sys; s=json.load(sys.stdin)["services"]["local-llm"]; print(s.get("memswap_limit"), s["deploy"]["resources"]["limits"]["memory"])')"
    read -r memswap memory <<<"$swap"
    [[ "$memswap" != None && "$memswap" == "$memory" ]] && pass "the local model server gets no swap (memswap_limit equals its memory limit)" \
      || fail "the local model server gets no swap (memswap_limit equals its memory limit; got $swap)"
    secret="$(cd "$work" && "$REAL_DOCKER" compose --env-file .env -f docker-compose.yml config --format json 2>/dev/null \
      | python3 -c 'import json,sys; print(json.load(sys.stdin)["secrets"]["local_llm_api_key"])')"
    check "the server's key is a file secret (a read-only service takes no other kind)" "$secret" "'file':"
    check "the file secret is the key install.sh wrote" "$secret" "local-ai/api-key"
    check "the local model server's image is pinned by digest" "$cmd" "llama.cpp@sha256:"
  else
    pass "the local model server's flags (skipped: no docker compose here)"
  fi
  out="$(cd "$work" && bash ./install.sh --ai-mode cloud --yes --print-env-only 2>&1)"
  [[ "$out" != *"app.ai_mode.prefetch"* ]] && pass "--print-env-only in cloud mode prints no model fetch" \
    || fail "--print-env-only in cloud mode prints no model fetch"
  check "--ai-mode cloud takes the floor off" "$(cat "$work/.env")" "PIPESHUB_AI_MODE="
  [[ "$(grep '^PIPESHUB_AI_MODE=' "$work/.env" | tail -1)" == "PIPESHUB_AI_MODE=" ]] \
    && pass "--ai-mode cloud leaves no floor" || fail "--ai-mode cloud leaves no floor"
  [[ ",$(grep '^COMPOSE_PROFILES=' "$work/.env" | tail -1 | cut -d= -f2-)," != *",local-ai,"* ]] \
    && pass "--ai-mode cloud stops the local-ai profile" || fail "--ai-mode cloud stops the local-ai profile"
  out="$(cd "$work" && bash ./install.sh --ai-mode turbo --yes --print-env-only 2>&1)"
  check "an unknown --ai-mode is refused" "$out" "--ai-mode must be cpu, gpu_small, gpu_large or cloud"
  # A variable that expanded to nothing (--ai-mode "$MODE") is refused, not taken as no --ai-mode.
  out="$(cd "$work" && bash ./install.sh --ai-mode "" --yes --print-env-only 2>&1)" \
    && fail "an empty --ai-mode is refused" || check "an empty --ai-mode is refused" "$out" "--ai-mode requires a mode"
  # An app image without the ai-mode capability (from before the Private AI modes, such as a cached one under
  # --no-pull) would not hold model calls to local models: a Private mode is refused on it before it is written.
  # Cloud needs nothing of the image.
  out="$(cd "$work" && DOCKER_SHIM_CAPABILITIES=sandbox-broker,secret-key-file bash ./install.sh --ai-mode cpu --yes \
    --print-env-only 2>&1)" && fail "a Private mode on an image without the ai-mode capability is refused" \
    || check "a Private mode on an image without the ai-mode capability is refused" "$out" "predates the Private AI modes"
  [[ "$(grep '^PIPESHUB_AI_MODE=' "$work/.env" | tail -1)" == "PIPESHUB_AI_MODE=" ]] \
    && pass "and is not applied" || fail "and is not applied"
  (cd "$work" && DOCKER_SHIM_CAPABILITIES=sandbox-broker,secret-key-file bash ./install.sh --ai-mode cloud --yes \
    --print-env-only >/dev/null 2>&1) && pass "cloud on such an image still installs" || fail "cloud on such an image still installs"
)

# The bundled model server gets no swap, so --ai-mode cpu refuses a memory limit below what the model holds, or one
# the machine does not have, before it writes the mode.
(
  work="$TMP_ROOT/ai-mode-memory"; mkdir -p "$work/scripts"
  docker_shim "$work/docker"; PATH="$work/docker/bin:$PATH"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/env.template" "$work/"
  printf '#!/bin/sh\nexit 0\n' >"$work/scripts/local-ai-model.sh"; chmod +x "$work/scripts/local-ai-model.sh"
  group_shim "$work" "$(id -un)" ""; PATH="$work/bin:$PATH"
  # Each run starts from an install with no limit saved: an accepted limit is saved, and the saved .env is read over
  # the shell's variables.
  fresh() { printf 'IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nMONGO_PASSWORD=m\nREDIS_PASSWORD=r\nNEO4J_PASSWORD=n\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j\n' >"$work/.env"; }
  fresh; out="$(cd "$work" && LOCAL_LLM_MEMORY_LIMIT=4G bash ./install.sh --ai-mode cpu --yes --print-env-only 2>&1)" \
    && fail "a model memory limit below what the model holds is refused" || pass "a model memory limit below what the model holds is refused"
  check "the refusal names the setting and the need" "$out" "LOCAL_LLM_MEMORY_LIMIT (4G) is below the"
  [[ "$(cat "$work/.env")" != *"PIPESHUB_AI_MODE=cpu"* ]] && pass "a refused limit writes no AI mode" \
    || fail "a refused limit writes no AI mode"
  fresh; out="$(cd "$work" && LOCAL_LLM_MEMORY_LIMIT=100000G bash ./install.sh --ai-mode cpu --yes --print-env-only 2>&1)" \
    && fail "a model memory limit larger than the machine is refused" || pass "a model memory limit larger than the machine is refused"
  check "the refusal says the machine is too small" "$out" "less than the local model's LOCAL_LLM_MEMORY_LIMIT (100000G)"
  fresh; (cd "$work" && LOCAL_LLM_MEMORY_LIMIT=9G bash ./install.sh --ai-mode cpu --yes --print-env-only >/dev/null 2>&1) \
    && pass "a model memory limit that holds the model is accepted" || fail "a model memory limit that holds the model is accepted"
  check "the accepted limit is saved" "$(cat "$work/.env")" "LOCAL_LLM_MEMORY_LIMIT=9G"
  (cd "$work" && bash ./install.sh --yes --print-env-only >/dev/null 2>&1) \
    && pass "a re-run without the limit in the shell exits 0" || fail "a re-run without the limit in the shell exits 0"
  check_exact "and keeps the saved limit" "$(grep '^LOCAL_LLM_MEMORY_LIMIT=' "$work/.env" | tail -1)" "LOCAL_LLM_MEMORY_LIMIT=9G"
  # Every unit Compose reads gets the floor: a size written another way must not slip under it.
  for v in 4gb 4096mb 4000000000 5.5g 4194304k 5.9GB; do
    fresh; out="$(cd "$work" && LOCAL_LLM_MEMORY_LIMIT="$v" bash ./install.sh --ai-mode cpu --yes --print-env-only 2>&1)" \
      && fail "LOCAL_LLM_MEMORY_LIMIT=$v is below the floor" \
      || check "LOCAL_LLM_MEMORY_LIMIT=$v is below the floor" "$out" "LOCAL_LLM_MEMORY_LIMIT ($v) is below the"
  done
  for v in 6g 6.5G 8192m 12G 12gb 8589934592 12GiB "12 G" 1e10 6.g 0.006t; do
    fresh; (cd "$work" && LOCAL_LLM_MEMORY_LIMIT="$v" bash ./install.sh --ai-mode cpu --yes --print-env-only >/dev/null 2>&1) \
      && pass "LOCAL_LLM_MEMORY_LIMIT=$v is accepted" || fail "LOCAL_LLM_MEMORY_LIMIT=$v is accepted"
  done
  # Saved without the space Compose allows before the unit: the installer sources .env, where "12 G" would run "G".
  fresh; (cd "$work" && LOCAL_LLM_MEMORY_LIMIT="12 G" bash ./install.sh --ai-mode cpu --yes --print-env-only >/dev/null 2>&1)
  check_exact "a limit written \"12 G\" is saved as 12G" "$(grep '^LOCAL_LLM_MEMORY_LIMIT=' "$work/.env" | tail -1)" "LOCAL_LLM_MEMORY_LIMIT=12G"
  out="$(cd "$work" && bash ./install.sh --yes --print-env-only 2>&1)" && pass "and the next run reads it" \
    || fail "and the next run reads it: $(tail -3 <<<"$out")"
  # Only what Compose refuses too: no number, a negative one, another unit, a stray space, past 64 bits (no crash).
  for v in lots -1 "12G " 12gibb 0x10g 99999999999999999999g; do
    fresh; out="$(cd "$work" && LOCAL_LLM_MEMORY_LIMIT="$v" bash ./install.sh --ai-mode cpu --yes --print-env-only 2>&1)" \
      && fail "LOCAL_LLM_MEMORY_LIMIT=$v is refused as not a size" \
      || check "LOCAL_LLM_MEMORY_LIMIT=$v is refused as not a size" "$out" "LOCAL_LLM_MEMORY_LIMIT ($v) is not a size Compose reads"
    [[ "$out" != *"syntax error"* ]] && pass "LOCAL_LLM_MEMORY_LIMIT=$v is refused without a shell error" \
      || fail "LOCAL_LLM_MEMORY_LIMIT=$v is refused without a shell error"
  done
  # The floor is the selected model's: the 26B weights alone (14,439,363,584 bytes) are more than the 12G default.
  fresh; printf 'LOCAL_LLM_MODEL_FILE=gemma-4-26B_q4_0-it.gguf\n' >>"$work/.env"
  out="$(cd "$work" && bash ./install.sh --ai-mode cpu --yes --print-env-only 2>&1)" \
    && fail "the 26B model under the default limit is refused" \
    || check "the 26B model under the default limit is refused" "$out" "below the 16384 MB gemma-4-26B_q4_0-it.gguf holds"
  fresh; printf 'LOCAL_LLM_MODEL_FILE=gemma-4-26B_q4_0-it.gguf\n' >>"$work/.env"
  out="$(cd "$work" && LOCAL_LLM_MEMORY_LIMIT=16G bash ./install.sh --ai-mode cpu --yes --print-env-only 2>&1)"
  [[ "$out" != *"is below the"* ]] && pass "the 26B model with a 16G limit passes the floor" \
    || fail "the 26B model with a 16G limit passes the floor"
  # A new install sizes the app for the model's limit before it writes anything: a limit the model cannot run under
  # is refused there, and no app limit sized for it is saved.
  rm -f "$work/.env"
  out="$(cd "$work" && LOCAL_LLM_MODEL_FILE=gemma-4-26B_q4_0-it.gguf bash ./install.sh --ai-mode cpu --yes --print-env-only 2>&1)" \
    && fail "a new install with the 26B model under the default limit is refused" \
    || check "a new install with the 26B model under the default limit is refused" "$out" "below the 16384 MB gemma-4-26B_q4_0-it.gguf holds"
  [[ ! -f "$work/.env" ]] || ! grep -q '^APP_MEMORY_LIMIT=' "$work/.env" && pass "and saves no app memory limit" \
    || fail "and saves no app memory limit: $(grep '^APP_MEMORY_LIMIT=' "$work/.env")"
  # The accepted run reads this machine's memory (a CI runner may have 16 GB): a limit any test host has.
  rm -f "$work/.env"
  out="$(cd "$work" && LOCAL_LLM_MEMORY_LIMIT=8G bash ./install.sh --ai-mode cpu --yes --print-env-only 2>&1)" \
    && pass "a new install with a limit that holds the model installs" \
    || fail "a new install with a limit that holds the model installs: $(tail -3 <<<"$out")"
  check "and sizes the app around the model's 8G limit" "$out" "and 8192M for the local model"
  # 0 is no limit to Compose: accepted, with a warning that the model may then be swapped out.
  fresh; out="$(cd "$work" && LOCAL_LLM_MEMORY_LIMIT=0 bash ./install.sh --ai-mode cpu --yes --print-env-only 2>&1)" \
    && pass "LOCAL_LLM_MEMORY_LIMIT=0 (no limit) is accepted" || fail "LOCAL_LLM_MEMORY_LIMIT=0 (no limit) is accepted"
  check "with a warning that the model may be swapped out" "$out" "sets no memory limit on the local model"
)

# APP_MEMSWAP_LIMIT=0 is Docker's "not set": it stays valid whatever APP_MEMORY_LIMIT is. A positive swap limit below
# the memory limit is still refused, before launch.
(
  work="$TMP_ROOT/app-memswap"; mkdir -p "$work"
  docker_shim "$work/docker"; PATH="$work/docker/bin:$PATH"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/env.template" "$work/"
  base='IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nMONGO_PASSWORD=m\nREDIS_PASSWORD=r\nNEO4J_PASSWORD=n\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j\nAPP_MEMORY_LIMIT=10G\n'
  printf "${base}APP_MEMSWAP_LIMIT=0\n" >"$work/.env"
  out="$(cd "$work" && bash ./install.sh --yes --print-env-only </dev/null 2>&1)" \
    && pass "APP_MEMSWAP_LIMIT=0 with APP_MEMORY_LIMIT=10G is accepted" \
    || fail "APP_MEMSWAP_LIMIT=0 with APP_MEMORY_LIMIT=10G is accepted: $(tail -2 <<<"$out")"
  printf "${base}APP_MEMSWAP_LIMIT=4G\n" >"$work/.env"
  out="$(cd "$work" && bash ./install.sh --yes --print-env-only </dev/null 2>&1)" \
    && fail "APP_MEMSWAP_LIMIT below APP_MEMORY_LIMIT is refused" \
    || check "APP_MEMSWAP_LIMIT below APP_MEMORY_LIMIT is refused" "$out" "APP_MEMSWAP_LIMIT (4G) must be >= APP_MEMORY_LIMIT (10G)"
)

# _parse_mem_mb reads a size as Compose does (go-units RAMInBytes): whole MiB, 0 for no limit, at least 1 for any
# other size, and status 1 exactly where `docker compose config` refuses the value.
(
  eval "$(extract_fn _parse_mem_mb "$INNER_INSTALLER")"
  bad=""
  while IFS='|' read -r v want; do
    if got="$(_parse_mem_mb "$v")"; then :; else got=refused; fi
    [[ "$got" == "$want" ]] || bad="${bad} [${v}: ${got}, expected ${want}]"
  done <<'ROWS'
12G|12288
12gb|12288
12GiB|12288
12gib|12288
12 G|12288
12288MB|12288
12582912K|12288
12582912KiB|12288
12582912kib|12288
12288MiB|12288
6GiB|6144
1TiB|1048576
12884901888|12288
12884901888b|12288
1t|1048576
1p|1073741824
.5g|512
6.g|6144
+6g|6144
1e10|9536
6144.9999m|6144
12.|1
0|0
0g|0
12G |refused
-1|refused
-12G|refused
abc|refused
|refused
12.5.5g|refused
0x10g|refused
12kibb|refused
12ki|refused
99999999999999999999g|refused
18446744073709551616|refused
9223372036854775807|8796093022208
ROWS
  [[ -z "$bad" ]] && pass "_parse_mem_mb reads every size as Compose does" || fail "_parse_mem_mb reads every size as Compose does:$bad"
)

# --ai-mode cpu as root: the key file goes to the model server's own user (10001), 0600, and the server runs with
# that user's group. Shims stand in for `id` (root) and `chown` (recorded, not run).
(
  work="$TMP_ROOT/ai-mode-root"; mkdir -p "$work/scripts" "$work/bin"
  docker_shim "$work/docker"; PATH="$work/docker/bin:$PATH"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/env.template" "$work/"
  printf '#!/bin/sh\nexit 0\n' >"$work/scripts/local-ai-model.sh"
  printf '#!/bin/sh\ncase "$1" in -u|-g) echo 0 ;; *) exec /usr/bin/id "$@" ;; esac\n' >"$work/bin/id"
  printf '#!/bin/sh\necho "chown $*" >> "%s/chown.log"\n' "$work" >"$work/bin/chown"
  chmod +x "$work/scripts/local-ai-model.sh" "$work/bin/id" "$work/bin/chown"
  printf 'IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nMONGO_PASSWORD=m\nREDIS_PASSWORD=r\nNEO4J_PASSWORD=n\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j\n' >"$work/.env"
  (cd "$work" && PATH="$work/bin:$PATH" bash ./install.sh --ai-mode cpu --yes --print-env-only >/dev/null 2>&1)
  check "as root the key file goes to the server's own user" "$(cat "$work/chown.log" 2>/dev/null)" "chown 10001:10001 "
  key_mode="$(stat -c %a "$work/local-ai/api-key" 2>/dev/null || stat -f %Lp "$work/local-ai/api-key")"
  check_exact "as root the key file is 0600" "$key_mode" "600"
  check "as root the server runs with its own group" "$(cat "$work/.env")" "LOCAL_LLM_GID=10001"
)

# --ai-mode cpu on a new install (no .env yet) also picks the CPU embedder: OpenVINO int8 weights, a 384-token window,
# four rerank threads. Compose passes them to the app, where the embedding server reads them.
(
  work="$TMP_ROOT/ai-mode-new"; mkdir -p "$work/scripts"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/env.template" "$work/"
  printf '#!/bin/sh\nexit 0\n' >"$work/scripts/local-ai-model.sh"
  chmod +x "$work/scripts/local-ai-model.sh"
  group_shim "$work" "$(id -un)" ""; PATH="$work/bin:$PATH"
  # A Private mode is applied only on an image that has it: the stand-in reports this release's capabilities.
  docker_shim "$work/docker"; PATH="$work/docker/bin:$PATH"
  (cd "$work" && bash ./install.sh --ai-mode cpu --yes --print-env-only >/dev/null 2>&1) \
    && pass "--ai-mode cpu on a new install exits 0" || fail "--ai-mode cpu on a new install exits 0"
  env_text="$(cat "$work/.env" 2>/dev/null)"
  check "--ai-mode cpu on a new install runs the embedder on OpenVINO" "$env_text" "EMBEDDING_SERVER_RUNTIME=openvino"
  check "--ai-mode cpu on a new install caps the embedder window at 384" "$env_text" "EMBEDDING_SERVER_MAX_SEQ_LENGTH=384"
  check "--ai-mode cpu on a new install gives the reranker 4 threads" "$env_text" "EMBEDDING_SERVER_RERANK_THREADS=4"
  cores="$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 8)"
  llm="$(grep '^LOCAL_LLM_THREADS=' "$work/.env" | tail -1 | cut -d= -f2-)"
  left=$(( cores - llm - 4 ))
  check_exact "--ai-mode cpu on a new install gives the embedder the cores the model server and reranker leave" \
    "$(grep '^EMBEDDING_SERVER_THREADS=' "$work/.env" | tail -1 | cut -d= -f2-)" "$(( left > 2 ? left : 2 ))"
  compose="$(cat "$work/docker-compose.yml")"
  for var in EMBEDDING_SERVER_RUNTIME EMBEDDING_SERVER_MAX_SEQ_LENGTH EMBEDDING_SERVER_RERANK_THREADS EMBEDDING_SERVER_THREADS; do
    check "Compose passes $var to the app, empty by default" "$compose" "- ${var}=\${${var}:-}"
  done
  (cd "$work" && bash ./install.sh --ai-mode cpu --yes --print-env-only >/dev/null 2>&1)
  check_exact "a later run keeps the new install's embedder runtime" \
    "$(grep -c '^EMBEDDING_SERVER_RUNTIME=openvino$' "$work/.env")" "1"
)
# The same on a new install whose model server is on another machine (--model-url): the embedder still runs here, and
# every core but the reranker's is its own.
(
  work="$TMP_ROOT/ai-mode-new-remote"; mkdir -p "$work/bin"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/env.template" "$work/"
  printf '#!/bin/sh\nexit 7\n' >"$work/bin/curl"; chmod +x "$work/bin/curl"  # no request leaves the test
  docker_shim "$work/docker"; PATH="$work/docker/bin:$work/bin:$PATH"
  printf 'remote-key\n' >"$work/model.key"
  (cd "$work" && bash ./install.sh --ai-mode cpu --model-url http://10.1.2.3:18080/v1 --model-key-file model.key --yes \
    --print-env-only >/dev/null 2>&1) && pass "--ai-mode cpu --model-url on a new install exits 0" || fail "--ai-mode cpu --model-url on a new install exits 0"
  env_text="$(cat "$work/.env" 2>/dev/null)"
  check "--ai-mode cpu --model-url on a new install runs the embedder on OpenVINO" "$env_text" "EMBEDDING_SERVER_RUNTIME=openvino"
  check "--ai-mode cpu --model-url on a new install caps the embedder window at 384" "$env_text" "EMBEDDING_SERVER_MAX_SEQ_LENGTH=384"
  cores="$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 8)"
  check_exact "--ai-mode cpu --model-url on a new install reserves no core for the remote model server" \
    "$(grep '^EMBEDDING_SERVER_THREADS=' "$work/.env" | tail -1 | cut -d= -f2-)" "$(( cores - 4 > 2 ? cores - 4 : 2 ))"
)
# The embedder's threads leave the same-host model server's threads and the reranker's free, so a chat turn is not
# slowed by indexing; never under 2 (the torch default); an explicit value is kept.
(
  fn="$(extract_fn cpu_embedder_for_new_install "$INNER_INSTALLER"; extract_fn ai_mode_set_env "$INNER_INSTALLER")"
  embedder_threads() { # host_cores model_server_threads [rerank_threads] [explicit]
    (
      info() { :; }; persist_env_var() { [[ "$1" == EMBEDDING_SERVER_THREADS ]] && echo "$2"; return 0; }
      eval "$fn"
      unset EMBEDDING_SERVER_THREADS EMBEDDING_SERVER_RERANK_THREADS
      [[ -n "${3:-}" ]] && EMBEDDING_SERVER_RERANK_THREADS="$3"
      [[ -n "${4:-}" ]] && EMBEDDING_SERVER_THREADS="$4"
      cpu_embedder_for_new_install false "$1" "$2"
    )
  }
  check_exact "64 cores, model server on 16, reranker on its default 4: the embedder gets 44" "$(embedder_threads 64 16)" "44"
  check_exact "32 cores, model server on 16: the embedder gets 12" "$(embedder_threads 32 16)" "12"
  check_exact "16 cores, model server on all 16: the embedder keeps 2" "$(embedder_threads 16 16)" "2"
  check_exact "16 cores, model server elsewhere (0 here): every core but the reranker's" "$(embedder_threads 16 0)" "12"
  check_exact "64 cores, model server on 16, reranker on 2: the embedder gets 46" "$(embedder_threads 64 16 2)" "46"
  check_exact "an unreadable rerank setting counts as the default 4" "$(embedder_threads 64 16 many)" "44"
  check_exact "an explicit EMBEDDING_SERVER_THREADS is kept" "$(embedder_threads 64 16 2 8)" "8"
  check_exact "an unreadable model server thread count reserves every core (the embedder keeps 2)" "$(embedder_threads 64 lots)" "2"
  check_exact "a model server thread count with a leading zero is read as decimal" "$(embedder_threads 64 08 2>&1)" "52"
  # .env was sourced with `set -a`, so its empty settings are exported, and Compose prefers them to --env-file's: the
  # resolved values must reach this launch's environment, not only .env.
  launched="$(
    info() { :; }; persist_env_var() { :; }
    eval "$fn"
    export EMBEDDING_SERVER_RUNTIME= EMBEDDING_SERVER_MAX_SEQ_LENGTH= EMBEDDING_SERVER_RERANK_THREADS= EMBEDDING_SERVER_THREADS=
    cpu_embedder_for_new_install false 16 0
    env | grep '^EMBEDDING_SERVER_' | sort | tr '\n' ' '
  )"
  check_exact "a new install's embedder defaults are exported to this launch, over empty exported values" "$launched" \
    "EMBEDDING_SERVER_MAX_SEQ_LENGTH=384 EMBEDDING_SERVER_RERANK_THREADS=4 EMBEDDING_SERVER_RUNTIME=openvino EMBEDDING_SERVER_THREADS=12 "
)

# The model server on another machine (--model-url): only a private address is accepted, before anything is
# written; the key comes from its file and is never printed; this host then starts no model server of its own.
(
  fns="$(extract_fn private_model_address "$INNER_INSTALLER"; extract_fn model_url_refusal "$INNER_INSTALLER")"
  eval "$fns"
  resolve_model_host() { case "$1" in model.internal) echo 10.2.3.4 ;; mixed.example) printf '10.2.3.4\n34.1.2.3\n' ;; public.example) echo 34.1.2.3 ;; esac; }
  for url in http://10.1.2.3:8080/v1 http://172.20.0.9:8080/v1 http://192.168.7.7/v1 https://100.70.0.1:8443/v1 \
             "http://[fd12::9]:8080/v1" "http://[fc00::1]/v1" "http://[fdff:ffff::1]/v1" "http://[::ffff:10.0.0.1]/v1" \
             http://model.internal:8080/v1 HTTP://10.0.0.1/v1 http://10.0.0.1./v1; do
    model_url_refusal "$url" >/dev/null && pass "--model-url $url is accepted" || fail "--model-url $url is accepted"
  done
  # The text a URL parser reads differently (user info, fragment, backslash), octal or leading-zero numbers, and
  # IPv6 outside fc00::/7 that merely starts with fc or fd.
  for url in http://8.8.8.8:8080/v1 https://public.example/v1 http://mixed.example:8080/v1 http://unresolved.example/v1 \
             http://127.0.0.1:8080/v1 http://localhost:8080/v1 http://169.254.169.254/v1 "http://[2001:db8::1]/v1" \
             ftp://10.1.2.3/v1 http://user@8.8.8.8/v1 "http://8.8.8.8#@10.0.0.1/v1" "http://8.8.8.8?@10.0.0.1/v1" \
             'http://8.8.8.8\@10.0.0.1/v1' http://10.0.0.1@8.8.8.8/v1 http://10.0.0.1:80@evil.example/v1 \
             http://10.0.0.1%2f@8.8.8.8/ http://010.0.0.1:8080/v1 http://0172.016.0.1/v1 http://10.0.0.01/v1 \
             "http://[fc::1]:8080/v1" "http://[fd::]:8080/v1" "http://[fc0::1]/v1" "http://[fe80::1]/v1" \
             "http://[::1]/v1" "http://[::a00:1]/v1" "http://[::ffff:8.8.8.8]/v1" "http://[fd00:ec2::254]/v1" \
             http://100.100.100.200/v1 "http://[fd12::1%25eth0]/v1" http://10.0.0.1:99999/v1 "http://10.0.0.1 /v1"; do
    model_url_refusal "$url" >/dev/null && fail "--model-url $url is refused" || pass "--model-url $url is refused"
  done
)
# Against every row of the app's locality cases: the installer never accepts a URL the app would not call local.
# It accepts every one the app does, except those it is stricter on by design: loopback (the app container itself,
# not another machine), numbers not written as four plain decimals, user info, and a URL without its scheme.
# Names are resolved here (the app reads the text only): the stand-in resolves them as the real world would.
(
  eval "$(extract_fn private_model_address "$INNER_INSTALLER"; extract_fn model_url_refusal "$INNER_INSTALLER")"
  resolve_model_host() {
    case "$1" in
      localhost|*.localhost) echo 127.0.0.1 ;;
      *metadata*|*instance-data*) echo 169.254.169.254 ;;
      *.com) echo 8.8.8.8 ;;
      *) echo 10.0.0.5 ;;
    esac
  }
  stricter=$'localhost:11434\nhttp://localhost:11434\nhttp://LOCALHOST.\nhttp://127.0.0.1:8080/v1\nhttp://127.0.0.1.\nhttp://127.1\nhttp://2130706433\nhttp://0x7f000001\nhttp://0x7f.1\nhttp://0177.0.0.1\nhttp://012.01.02.03/v1\nhttp://0144.0100.00.01/v1\nhttp://0300.0250.01.01\nhttp://0254.037.0377.0377\nHTTP://0177.0.0.1:65535\nhttp://user@0177.00.00.01:8080/\nhttp://[::1]:8000\nhttp://[::ffff:127.0.0.1]\nhttp://10.1.1\nhttp://app.localhost\nhttp://user@10.0.0.1'
  rows="$(python3 -I -c 'import json,sys
for r in json.load(open(sys.argv[1], encoding="utf-8"))["cases"]: print(("1" if r["local"] else "0") + "\t" + r["input"])' \
    "$REPO_ROOT/contracts/ai-mode/locality-cases.json")"
  n=0 bad=""
  while IFS=$'\t' read -r local input; do
    n=$((n + 1))
    if model_url_refusal "$input" >/dev/null 2>&1; then got=1; else got=0; fi
    want="$local"
    if grep -qxF -- "$input" <<<"$stricter"; then
      [[ "$local" == 1 ]] || bad="${bad} [listed as stricter but the app refuses it too: ${input}]"
      want=0
    fi
    [[ "$got" == "$want" ]] || bad="${bad} [${input}: installer $got, expected $want]"
  done <<<"$rows"
  (( n > 100 )) && pass "the locality cases are read ($n rows)" || fail "the locality cases are read ($n rows)"
  [[ -z "$bad" ]] && pass "--model-url agrees with the app's locality cases" || fail "--model-url agrees with the app's locality cases:$bad"
)
(
  work="$TMP_ROOT/model-url"; mkdir -p "$work/scripts"
  docker_shim "$work/docker"; PATH="$work/docker/bin:$PATH"
  # A recording curl that answers nothing, on PATH before the first remote setup: the installer probes the model
  # server's /health even with --print-env-only, and no request may leave the test.
  mkdir -p "$work/bin"; printf '#!/bin/sh\necho "curl $*" >>"%s/curl.log"\nexit 7\n' "$work" >"$work/bin/curl"; chmod +x "$work/bin/curl"
  PATH="$work/bin:$PATH"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/env.template" "$work/"
  printf '#!/bin/sh\necho ran >> "$(dirname "$0")/../model.log"\n' >"$work/scripts/local-ai-model.sh"
  chmod +x "$work/scripts/local-ai-model.sh"
  base_env='IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nMONGO_PASSWORD=m\nREDIS_PASSWORD=r\nNEO4J_PASSWORD=n\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j\n'
  printf "$base_env" >"$work/.env"
  secret="remote-key-$(printf '%s' "$RANDOM$RANDOM")"
  printf '%s\n' "$secret" >"$work/model.key"
  out="$(cd "$work" && bash ./install.sh --ai-mode cpu --model-url http://10.1.2.3:18080/v1 --model-key-file model.key \
    --yes --print-env-only 2>&1)" && pass "--ai-mode cpu --model-url exits 0" || fail "--ai-mode cpu --model-url exits 0"
  check "its health probe goes to the curl stand-in, not the network" "$(cat "$work/curl.log" 2>/dev/null)" "http://10.1.2.3:18080/health"
  env_text="$(cat "$work/.env")"
  check "--model-url points the app at the remote server" "$env_text" "PIPESHUB_LOCAL_LLM_URL=http://10.1.2.3:18080/v1"
  check "--model-key-file's key is what the app sends" "$env_text" "LOCAL_LLM_API_KEY=${secret}"
  check_exact "an existing install's embedder runtime is left as it is with --model-url" \
    "$(grep -c '^EMBEDDING_SERVER_RUNTIME=' "$work/.env")" "0"
  # The key validated is the key saved: the file is read once. A head that fails any second read of it stands in for a
  # file moved while the installer waits.
  real_head="$(command -v head)"; mkdir -p "$work/once"
  printf '#!/bin/sh
for a; do case "$a" in */model.key) [ -e "%s/once/read" ] && exit 1; : >"%s/once/read" ;; esac; done
exec "%s" "$@"
' \
    "$work" "$work" "$real_head" >"$work/once/head"; chmod +x "$work/once/head"
  printf "$base_env" >"$work/.env"
  (cd "$work" && PATH="$work/once:$PATH" bash ./install.sh --ai-mode cpu --model-url http://10.1.2.3:18080/v1 \
    --model-key-file model.key --yes --print-env-only </dev/null >/dev/null 2>&1)
  check_exact "the validated key is saved without reading the file again" \
    "$(grep '^LOCAL_LLM_API_KEY=' "$work/.env" | tail -1)" "LOCAL_LLM_API_KEY=${secret}"
  check "the floor is still cpu" "$env_text" "PIPESHUB_AI_MODE=cpu"
  [[ ",$(grep '^COMPOSE_PROFILES=' "$work/.env" | tail -1 | cut -d= -f2-)," != *",local-ai,"* ]] \
    && pass "a remote model server starts no local one" || fail "a remote model server starts no local one"
  [[ ! -f "$work/model.log" ]] && pass "a remote model server downloads no model here" || fail "a remote model server downloads no model here"
  [[ "$out" != *"$secret"* ]] && pass "the key is never printed" || fail "the key is never printed"
  printf "$base_env" >"$work/.env"
  out="$(cd "$work" && bash ./install.sh --ai-mode cpu --model-url http://8.8.8.8:8080/v1 --model-key-file model.key --yes --print-env-only 2>&1)" \
    && fail "a public --model-url is refused" || check "a public --model-url is refused" "$out" "refusing --model-url http://8.8.8.8:8080/v1"
  [[ "$(cat "$work/.env")" != *"8.8.8.8"* ]] && pass "a refused --model-url writes nothing" || fail "a refused --model-url writes nothing"
  # A re-run without --ai-mode applies the saved URL again: a hand edit to a public address is refused before any
  # request goes to it.
  printf "${base_env}PIPESHUB_AI_MODE=cpu\nPIPESHUB_PRIVATE_AI_MODES=true\nPIPESHUB_LOCAL_LLM_URL=http://8.8.8.8:8080/v1\nLOCAL_LLM_API_KEY=k\n" >"$work/.env"
  out="$(cd "$work" && PATH="$work/bin:$PATH" bash ./install.sh --yes --print-env-only 2>&1)" \
    && fail "a saved public model URL is refused on a re-run" \
    || check "a saved public model URL is refused on a re-run" "$out" "refusing the saved PIPESHUB_LOCAL_LLM_URL http://8.8.8.8:8080/v1"
  [[ "$(cat "$work/curl.log" 2>/dev/null)" != *"8.8.8.8"* ]] && pass "a refused saved URL is never requested" \
    || fail "a refused saved URL is never requested"
  printf "${base_env}PIPESHUB_AI_MODE=cpu\nPIPESHUB_PRIVATE_AI_MODES=true\nPIPESHUB_LOCAL_LLM_URL=http://10.1.2.3:18080/v1\nLOCAL_LLM_API_KEY=k\n" >"$work/.env"
  (cd "$work" && PATH="$work/bin:$PATH" bash ./install.sh --yes --print-env-only >/dev/null 2>&1) \
    && pass "a saved private model URL is kept on a re-run" || fail "a saved private model URL is kept on a re-run"
  check "the kept URL is still the one saved" "$(cat "$work/.env")" "PIPESHUB_LOCAL_LLM_URL=http://10.1.2.3:18080/v1"
  # Cloud uses no model server: a stale saved URL is blanked, as before, and never checked or requested.
  printf "${base_env}PIPESHUB_AI_MODE=cloud\nPIPESHUB_LOCAL_LLM_URL=http://8.8.8.8:8080/v1\n" >"$work/.env"; : >"$work/curl.log"
  (cd "$work" && PATH="$work/bin:$PATH" bash ./install.sh --yes --print-env-only >/dev/null 2>&1) \
    && pass "cloud mode with a stale saved model URL still installs" || fail "cloud mode with a stale saved model URL still installs"
  [[ "$(grep '^PIPESHUB_LOCAL_LLM_URL=' "$work/.env" | tail -1)" == "PIPESHUB_LOCAL_LLM_URL=" ]] \
    && pass "and blanks the stale URL" || fail "and blanks the stale URL"
  [[ ! -s "$work/curl.log" ]] && pass "and never requests it" || fail "and never requests it"
  # The bundled server's URL with a trailing slash is still the bundled server, not a remote one to check.
  group_shim "$work" "$(id -un)" ""
  printf "${base_env}PIPESHUB_AI_MODE=cpu\nPIPESHUB_PRIVATE_AI_MODES=true\nPIPESHUB_LOCAL_LLM_URL=http://local-llm:8080/v1/\nLOCAL_LLM_API_KEY=k\n" >"$work/.env"
  (cd "$work" && PATH="$work/bin:$PATH" bash ./install.sh --yes --print-env-only >/dev/null 2>&1) \
    && pass "a saved bundled URL with a trailing slash is the bundled server" \
    || fail "a saved bundled URL with a trailing slash is the bundled server"
  printf "$base_env" >"$work/.env"
  out="$(cd "$work" && bash ./install.sh --ai-mode cpu --model-url http://10.1.2.3:8080/v1 --yes --print-env-only 2>&1)"
  check "--model-url needs a key file" "$out" "--model-url needs --model-key-file"
  out="$(cd "$work" && bash ./install.sh --model-url http://10.1.2.3:8080/v1 --model-key-file model.key --yes --print-env-only 2>&1)"
  check "--model-url needs a Private --ai-mode" "$out" "--model-url needs --ai-mode cpu, gpu_small or gpu_large"
  # .env is sourced by the installer and read by Compose: a value either reads differently (& $ ' and the like) is
  # refused before anything is written, never saved for the next run to misread.
  printf "$base_env" >"$work/.env"
  out="$(cd "$work" && bash ./install.sh --ai-mode cpu --model-url 'http://10.1.2.3:18080/v1?a=1&b=2' --model-key-file model.key \
    --yes --print-env-only 2>&1)" && fail "a --model-url with & is refused" \
    || check "a --model-url with & is refused" "$out" "cannot be saved in .env as written"
  printf 'k$HOME;x\n' >"$work/odd.key"
  out="$(cd "$work" && bash ./install.sh --ai-mode cpu --model-url http://10.1.2.3:18080/v1 --model-key-file odd.key \
    --yes --print-env-only 2>&1)" && fail "a key with shell characters is refused" \
    || check "a key with shell characters is refused" "$out" "cannot be saved in .env as written"
  [[ "$out" != *'k$HOME'* ]] && pass "and the refusal does not print the key" || fail "and the refusal does not print the key"
  # The app sends the key file's first line: a blank one would save an empty key, which the server refuses.
  printf '\nremote-key\n' >"$work/blank.key"
  out="$(cd "$work" && bash ./install.sh --ai-mode cpu --model-url http://10.1.2.3:18080/v1 --model-key-file blank.key \
    --yes --print-env-only 2>&1)" && fail "a key file whose first line is blank is refused" \
    || check "a key file whose first line is blank is refused" "$out" "holds no key on its first line"
  check_exact "a refused value writes nothing" "$(cat "$work/.env")" "$(printf "$base_env")"
  printf "${base_env}PIPESHUB_AI_MODE=cpu\nPIPESHUB_PRIVATE_AI_MODES=true\nPIPESHUB_LOCAL_LLM_URL=http://10.1.2.3:18080/v1?a=1&b=2\nLOCAL_LLM_API_KEY=k\n" >"$work/.env"
  out="$(cd "$work" && PATH="$work/bin:$PATH" bash ./install.sh --yes --print-env-only 2>&1)" \
    && fail "a saved model URL with & is refused on a re-run" \
    || check "a saved model URL with & is refused on a re-run" "$out" "cannot be saved in .env as written"
)

# A re-run without --ai-mode keeps every Private AI mode setting, --reconfigure included (it rewrites .env): the mode,
# the switch, the server's URL, key, key file and group, its tuned size, the embedder that indexed the stored vectors
# (changing it means re-indexing), and the local-ai profile. The saved mode is applied again: a lost key file is
# written again with the same key.
ai_keys='^(PIPESHUB_AI_MODE|PIPESHUB_PRIVATE_AI_MODES|PIPESHUB_LOCAL_LLM_URL|LOCAL_LLM_[A-Z_]+|EMBEDDING_SERVER_[A-Z_]+)='
(
  work="$TMP_ROOT/ai-mode-keep"; mkdir -p "$work/scripts"
  docker_shim "$work/docker"; PATH="$work/docker/bin:$PATH"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/env.template" "$work/"
  printf '#!/bin/sh\nexit 0\n' >"$work/scripts/local-ai-model.sh"
  chmod +x "$work/scripts/local-ai-model.sh"
  group_shim "$work" "$(id -un)" ""; PATH="$work/bin:$PATH"
  (cd "$work" && bash ./install.sh --ai-mode cpu --yes --print-env-only </dev/null >/dev/null 2>&1) \
    && pass "a new --ai-mode cpu install exits 0" || fail "a new --ai-mode cpu install exits 0"
  # The admin's own edits: a bigger server and the key file's place.
  sed -i.orig 's/^LOCAL_LLM_SLOTS=.*/LOCAL_LLM_SLOTS=3/' "$work/.env" && rm -f "$work/.env.orig"
  printf 'LOCAL_LLM_API_KEY_FILE=./local-ai/api-key\n' >>"$work/.env"
  before="$(grep -E "$ai_keys" "$work/.env" | sort)"
  key="$(grep '^LOCAL_LLM_API_KEY=' "$work/.env" | cut -d= -f2-)"
  for run in --reconfigure "" --reconfigure; do
    label="a re-run${run:+ with $run}"
    rm -f "$work/local-ai/api-key"
    out="$(cd "$work" && bash ./install.sh $run --yes --print-env-only </dev/null 2>&1)" \
      && pass "$label exits 0" || fail "$label exits 0"
    check_exact "$label keeps every Private AI mode setting" "$(grep -E "$ai_keys" "$work/.env" | sort)" "$before"
    check "$label keeps the local-ai profile" ",$(grep '^COMPOSE_PROFILES=' "$work/.env" | tail -1 | cut -d= -f2-)," ",local-ai,"
    [[ "$out" != *"$key"* ]] && pass "$label never prints the key" || fail "$label never prints the key"
  done
  check_exact "a re-run writes a lost key file again, with the same key" "$(cat "$work/local-ai/api-key" 2>/dev/null)" "$key"
  # A setting the admin saved as an export line is kept too, even when the shell holds the same name.
  printf 'export LOCAL_LLM_THREADS=6\n' >>"$work/.env"
  (cd "$work" && LOCAL_LLM_THREADS=2 bash ./install.sh --reconfigure --yes --print-env-only </dev/null >/dev/null 2>&1)
  check_exact "--reconfigure keeps a Private AI mode setting saved as an export line" \
    "$(grep -E '^(export )?LOCAL_LLM_THREADS=' "$work/.env" | tail -1)" "LOCAL_LLM_THREADS=6"
)
(
  work="$TMP_ROOT/model-url-keep"; mkdir -p "$work/scripts"
  docker_shim "$work/docker"; PATH="$work/docker/bin:$PATH"
  # A recording curl that answers nothing, on PATH before the first remote setup: the installer probes the model
  # server's /health even with --print-env-only, and no request may leave the test.
  mkdir -p "$work/bin"; printf '#!/bin/sh\necho "curl $*" >>"%s/curl.log"\nexit 7\n' "$work" >"$work/bin/curl"; chmod +x "$work/bin/curl"
  PATH="$work/bin:$PATH"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/env.template" "$work/"
  printf '#!/bin/sh\necho ran >> "$(dirname "$0")/../model.log"\n' >"$work/scripts/local-ai-model.sh"
  chmod +x "$work/scripts/local-ai-model.sh"
  secret="remote-key-$(printf '%s' "$RANDOM$RANDOM")"
  printf '%s\n' "$secret" >"$work/model.key"
  (cd "$work" && bash ./install.sh --ai-mode cpu --model-url http://10.1.2.3:18080/v1 --model-key-file model.key \
    --yes --print-env-only </dev/null >/dev/null 2>&1) && pass "a new remote-server install exits 0" || fail "a new remote-server install exits 0"
  check "its health probe goes to the curl stand-in, not the network" "$(cat "$work/curl.log" 2>/dev/null)" "http://10.1.2.3:18080/health"
  before="$(grep -E "$ai_keys" "$work/.env" | sort)"
  check "the remote-server install has its URL" "$before" "PIPESHUB_LOCAL_LLM_URL=http://10.1.2.3:18080/v1"
  out="$(cd "$work" && bash ./install.sh --reconfigure --yes --print-env-only </dev/null 2>&1)" \
    && pass "--reconfigure of a remote-server install exits 0" || fail "--reconfigure of a remote-server install exits 0"
  check_exact "--reconfigure keeps the remote server's URL, key and mode" "$(grep -E "$ai_keys" "$work/.env" | sort)" "$before"
  [[ ",$(grep '^COMPOSE_PROFILES=' "$work/.env" | tail -1 | cut -d= -f2-)," != *",local-ai,"* ]] \
    && pass "--reconfigure of a remote-server install starts no local one" || fail "--reconfigure of a remote-server install starts no local one"
  [[ ! -e "$work/local-ai/api-key" && ! -f "$work/model.log" ]] \
    && pass "--reconfigure of a remote-server install writes no local key and downloads no model" \
    || fail "--reconfigure of a remote-server install writes no local key and downloads no model"
  [[ "$out" != *"$secret"* ]] && pass "--reconfigure never prints the remote key" || fail "--reconfigure never prints the remote key"
)

# LOCAL_LLM_API_KEY_FILE names the file Compose mounts as the server's key: that file is the one written, kept and
# written again, not the default one.
(
  work="$TMP_ROOT/ai-mode-key-file"; mkdir -p "$work/scripts"
  docker_shim "$work/docker"; PATH="$work/docker/bin:$PATH"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/env.template" "$work/"
  printf '#!/bin/sh\nexit 0\n' >"$work/scripts/local-ai-model.sh"; chmod +x "$work/scripts/local-ai-model.sh"
  group_shim "$work" "$(id -un)" ""; PATH="$work/bin:$PATH"
  printf 'IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nMONGO_PASSWORD=m\nREDIS_PASSWORD=r\nNEO4J_PASSWORD=n\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j\nLOCAL_LLM_API_KEY_FILE=./keys/llm-key\n' >"$work/.env"
  (cd "$work" && bash ./install.sh --ai-mode cpu --yes --print-env-only </dev/null >/dev/null 2>&1) \
    && pass "--ai-mode cpu with LOCAL_LLM_API_KEY_FILE exits 0" || fail "--ai-mode cpu with LOCAL_LLM_API_KEY_FILE exits 0"
  key="$(grep '^LOCAL_LLM_API_KEY=' "$work/.env" | tail -1 | cut -d= -f2-)"
  check_exact "the key goes to the file LOCAL_LLM_API_KEY_FILE names" "$(cat "$work/keys/llm-key" 2>/dev/null)" "$key"
  [[ ! -e "$work/local-ai/api-key" ]] && pass "and to no other file" || fail "and to no other file"
  want=640; [[ "$(id -u)" == 0 ]] && want=600
  check_exact "that file gets the key file's mode" "$(stat -c %a "$work/keys/llm-key" 2>/dev/null || stat -f %Lp "$work/keys/llm-key")" "$want"
  rm -f "$work/keys/llm-key"
  (cd "$work" && bash ./install.sh --yes --print-env-only </dev/null >/dev/null 2>&1)
  check_exact "a re-run writes that file again, with the same key" "$(cat "$work/keys/llm-key" 2>/dev/null)" "$key"
  printf 'LOCAL_LLM_API_KEY_FILE=%s/abs-key\n' "$work" >>"$work/.env"
  (cd "$work" && bash ./install.sh --yes --print-env-only </dev/null >/dev/null 2>&1)
  check_exact "an absolute LOCAL_LLM_API_KEY_FILE is used as it is" "$(cat "$work/abs-key" 2>/dev/null)" "$key"
  # A key file written by hand with a character .env cannot hold as written is refused before anything changes.
  printf 'k$y\n' >"$work/abs-key"; before="$(cat "$work/.env")"
  out="$(cd "$work" && bash ./install.sh --yes --print-env-only </dev/null 2>&1)" && fail "a key file with shell characters is refused" \
    || check "a key file with shell characters is refused" "$out" "cannot be saved in .env as written"
  check_exact "and .env is left as it was" "$(cat "$work/.env")" "$before"
)

# A re-run keeps the model file .env names (a pinned one other than the default), and names it to the download. No
# memory limit (0) here: the 26B model's floor is more than the default limit, and this is not what is tested.
(
  work="$TMP_ROOT/ai-mode-model-file"; mkdir -p "$work/scripts"
  docker_shim "$work/docker"; PATH="$work/docker/bin:$PATH"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/env.template" "$work/"
  printf '#!/bin/sh\nexit 0\n' >"$work/scripts/local-ai-model.sh"; chmod +x "$work/scripts/local-ai-model.sh"
  group_shim "$work" "$(id -un)" ""; PATH="$work/bin:$PATH"
  printf 'IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nMONGO_PASSWORD=m\nREDIS_PASSWORD=r\nNEO4J_PASSWORD=n\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j\nPIPESHUB_AI_MODE=cpu\nPIPESHUB_PRIVATE_AI_MODES=true\nPIPESHUB_LOCAL_LLM_URL=http://local-llm:8080/v1\nLOCAL_LLM_API_KEY=k\nLOCAL_LLM_MODEL_FILE=gemma-4-26B_q4_0-it.gguf\nLOCAL_LLM_MEMORY_LIMIT=0\n' >"$work/.env"
  out="$(cd "$work" && bash ./install.sh --yes --print-env-only </dev/null 2>&1)" \
    && pass "a re-run with a saved model file exits 0" || fail "a re-run with a saved model file exits 0"
  check_exact "a re-run keeps the saved model file" "$(grep '^LOCAL_LLM_MODEL_FILE=' "$work/.env" | tail -1)" \
    "LOCAL_LLM_MODEL_FILE=gemma-4-26B_q4_0-it.gguf"
  check "the download it names is that file's" "$out" "local-ai-model.sh ./local-ai/models gemma-4-26B_q4_0-it.gguf"
  # and the model directory .env names, which the helper does not read itself
  printf 'LOCAL_LLM_MODELS_DIR=/srv/weights\n' >>"$work/.env"
  out="$(cd "$work" && bash ./install.sh --yes --print-env-only </dev/null 2>&1)"
  check "the printed download uses the model directory .env names" "$out" "local-ai-model.sh /srv/weights gemma-4-26B_q4_0-it.gguf"
)

# Past --print-env-only, with stand-ins for Docker (it records what `up` is started with, then refuses to start),
# the model download and the health check. .env was sourced with `set -a` before the AI mode is applied, and Compose
# prefers the exported values to --env-file's: what the mode changes must reach `up`, not only .env.
(
  work="$TMP_ROOT/ai-mode-launch"; mkdir -p "$work/scripts" "$work/run" "$work/models"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/env.template" "$work/"
  printf '#!/bin/sh\necho "model $2 umask $(umask)" >>"%s/model.log"\n' "$work" >"$work/scripts/local-ai-model.sh"
  {
    printf '#!/bin/sh\n'
    printf 'case "$1 $2" in\n  "--version "*) echo "Docker version 27.0.0"; exit 0 ;;\n'
    printf '  "compose version") echo "2.29.1"; exit 0 ;;\n  "info "*) exit 0 ;;\n  "volume "*) exit 1 ;;\nesac\n'
    # Docker's record of this project's local-llm: llm.up while one exists; rm.fail makes its removal fail.
    printf 'case " $* " in *" ps "*" local-llm "*) [ ! -f "%s/llm.up" ] || echo c0ffee; exit 0 ;;\nesac\n' "$work"
    printf 'case " $* " in *" rm "*) echo "$*" >>"%s/rm.log"; [ ! -f "%s/rm.fail" ] || exit 1; rm -f "%s/llm.up" ;;\nesac\n' "$work" "$work" "$work"
    # The Private mode's models are already in the model volume: the prefetch check finds them and fetches nothing.
    printf 'case " $* " in *"app.ai_mode.prefetch --check"*) exit 0 ;;\nesac\n'
    printf 'case " $* " in *" up "*) echo "up url=$PIPESHUB_LOCAL_LLM_URL key=$LOCAL_LLM_API_KEY private=$PIPESHUB_PRIVATE_AI_MODES model=$LOCAL_LLM_MODEL_FILE" >>"%s/up.log"; exit 1 ;;\n' "$work"
    # The app image is on this machine, so a pull that fails does not end the run.
    printf '  *capabilities*) exec "%s/docker/bin/docker" "$@" ;;\n  *" image inspect pipeshubai/pipeshub-ai:"*) exit 0 ;;\n' "$work"
    printf '  *" image inspect "*) exec "%s/docker/bin/docker" "$@" ;;\n' "$work"
    printf '  *" run "*|*" pull "*|*" start "*) exit 1 ;;\nesac\nexit 0\n'
  } >"$work/run/docker"
  docker_shim "$work/docker"
  printf '#!/bin/sh\nexit 7\n' >"$work/run/curl"
  chmod +x "$work/scripts/local-ai-model.sh" "$work/run/docker" "$work/run/curl"
  group_shim "$work" "$(id -un)" ""
  base_env="IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nMONGO_PASSWORD=m\nREDIS_PASSWORD=r\nNEO4J_PASSWORD=n\nAPP_PORT=39978\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j,local-ai\nLOCAL_LLM_MODELS_DIR=$work/models\n"
  # A bundled install, its Private modes since switched off by the admin, moved to a model server on another machine.
  printf "${base_env}PIPESHUB_AI_MODE=cpu\nPIPESHUB_PRIVATE_AI_MODES=false\nPIPESHUB_LOCAL_LLM_URL=http://local-llm:8080/v1\nLOCAL_LLM_API_KEY=old-key\n" >"$work/.env"
  printf 'remote-key\n' >"$work/model.key"; : >"$work/llm.up"
  out="$(cd "$work" && PATH="$work/run:$work/bin:$PATH" bash ./install.sh --ai-mode cpu --model-url http://10.1.2.3:18080/v1 \
    --model-key-file model.key --yes </dev/null 2>&1)"
  up="$(cat "$work/up.log" 2>/dev/null)"
  check "the installer goes on to start the stack" "$up" "up url="
  check "Compose is started with the new model server's URL" "$up" "url=http://10.1.2.3:18080/v1 "
  check "and its key" "$up" "key=remote-key "
  check "and Private modes on again" "$up" "private=true "
  # Compose leaves a running service of a profile that is no longer selected: the bundled server is removed, not left
  # holding its model in memory.
  check "moving off the bundled server removes it before the start" "$(cat "$work/rm.log" 2>/dev/null)" \
    "--profile local-ai rm -f -s local-llm"
  # --profile replaces COMPOSE_PROFILES: without the saved ones the app's stores are missing and Compose refuses the file.
  check "with the saved profiles, which Compose needs to read the project" "$(cat "$work/rm.log" 2>/dev/null)" \
    "--profile graph-neo4j "
  # A re-run of a bundled install whose .env names the other pinned model (no memory limit: its floor is more than the
  # default): that file reaches the download and Compose.
  : >"$work/up.log"; : >"$work/rm.log"
  printf "${base_env}PIPESHUB_AI_MODE=cpu\nPIPESHUB_PRIVATE_AI_MODES=true\nPIPESHUB_LOCAL_LLM_URL=http://local-llm:8080/v1\nLOCAL_LLM_API_KEY=k\nLOCAL_LLM_MODEL_FILE=gemma-4-26B_q4_0-it.gguf\nLOCAL_LLM_MEMORY_LIMIT=0\n" >"$work/.env"
  out="$(cd "$work" && umask 077 && PATH="$work/run:$work/bin:$PATH" bash ./install.sh --yes </dev/null 2>&1)"
  check "the download is given the saved model file" "$(cat "$work/model.log" 2>/dev/null)" "model gemma-4-26B_q4_0-it.gguf "
  check "and downloads it readable by the server's own user, whatever the caller's umask" "$(cat "$work/model.log" 2>/dev/null)" "umask 0022"
  check "Compose is started with that model file" "$(cat "$work/up.log" 2>/dev/null)" "model=gemma-4-26B_q4_0-it.gguf"
  # llama.cpp reads its key once, at start, and Compose does not recreate a container for a changed secret file: a
  # server never started with this key is replaced; one that was is left alone.
  check "a server not started with this key is replaced" "$(cat "$work/rm.log" 2>/dev/null)" "rm -f -s local-llm"
  : >"$work/rm.log"
  (cd "$work" && PATH="$work/run:$work/bin:$PATH" bash ./install.sh --yes </dev/null >/dev/null 2>&1)
  [[ ! -s "$work/rm.log" ]] && pass "a bundled re-run with the same key leaves its server alone" \
    || fail "a bundled re-run with the same key leaves its server alone"
  printf 'k2\n' >"$work/local-ai/api-key"; : >"$work/up.log"
  (cd "$work" && PATH="$work/run:$work/bin:$PATH" bash ./install.sh --yes </dev/null >/dev/null 2>&1)
  check "a changed key file replaces the server" "$(cat "$work/rm.log" 2>/dev/null)" "rm -f -s local-llm"
  check "and the app gets the same key" "$(cat "$work/up.log" 2>/dev/null)" "key=k2 "
  : >"$work/rm.log"
  # --print-env-only starts nothing, so it removes nothing either.
  printf "${base_env}PIPESHUB_AI_MODE=cpu\nPIPESHUB_PRIVATE_AI_MODES=true\nPIPESHUB_LOCAL_LLM_URL=http://local-llm:8080/v1\nLOCAL_LLM_API_KEY=k\n" >"$work/.env"
  (cd "$work" && PATH="$work/run:$work/bin:$PATH" bash ./install.sh --ai-mode cloud --yes --print-env-only </dev/null >/dev/null 2>&1)
  [[ ! -s "$work/rm.log" ]] && pass "--print-env-only removes no server" || fail "--print-env-only removes no server"
  # The bundled server still runs after that --print-env-only run dropped local-ai from .env: the next launch asks
  # Docker, not .env, and removes it.
  : >"$work/llm.up"
  (cd "$work" && PATH="$work/run:$work/bin:$PATH" bash ./install.sh --yes </dev/null >/dev/null 2>&1)
  check "a launch after a --print-env-only switch removes the server still running" "$(cat "$work/rm.log" 2>/dev/null)" \
    "--profile local-ai rm -f -s local-llm"
  # A removal that failed is tried again on the next launch, though .env no longer names the bundled server.
  : >"$work/llm.up"; : >"$work/rm.fail"; : >"$work/rm.log"
  out="$(cd "$work" && PATH="$work/run:$work/bin:$PATH" bash ./install.sh --yes </dev/null 2>&1)"
  check "a failed removal says so" "$out" "Could not remove the bundled model server"
  rm -f "$work/rm.fail"; : >"$work/rm.log"
  (cd "$work" && PATH="$work/run:$work/bin:$PATH" bash ./install.sh --yes </dev/null >/dev/null 2>&1)
  check "and the next launch removes it" "$(cat "$work/rm.log" 2>/dev/null)" "--profile local-ai rm -f -s local-llm"
  [[ ! -e "$work/llm.up" ]] && pass "leaving no local-llm container" || fail "leaving no local-llm container"
  # --reconfigure rewrites .env, local-ai dropped, before the server is removed: the removal still finds it.
  : >"$work/rm.log"; : >"$work/llm.up"
  printf "${base_env}PIPESHUB_AI_MODE=cpu\nPIPESHUB_PRIVATE_AI_MODES=true\nPIPESHUB_LOCAL_LLM_URL=http://local-llm:8080/v1\nLOCAL_LLM_API_KEY=k\n" >"$work/.env"
  (cd "$work" && PATH="$work/run:$work/bin:$PATH" bash ./install.sh --reconfigure --ai-mode cloud --yes </dev/null >/dev/null 2>&1)
  check "--reconfigure --ai-mode cloud on a bundled install removes its server" "$(cat "$work/rm.log" 2>/dev/null)" \
    "--profile local-ai rm -f -s local-llm"
  # A launch that never ran the bundled server (here a cloud install) has none to remove.
  : >"$work/rm.log"
  printf "${base_env}PIPESHUB_AI_MODE=\nPIPESHUB_LOCAL_LLM_URL=\n" | sed 's/,local-ai//' >"$work/.env"
  (cd "$work" && PATH="$work/run:$work/bin:$PATH" bash ./install.sh --yes </dev/null >/dev/null 2>&1)
  [[ ! -s "$work/rm.log" ]] && pass "a cloud install that never ran the bundled server removes nothing" \
    || fail "a cloud install that never ran the bundled server removes nothing"
)

# Free disk: a path this machine cannot see is unknown, never 0 GB.
(
  for fn in free_disk_kb docker_is_local; do eval "$(extract_fn "$fn" "$INNER_INSTALLER")"; done
  docker() { echo "$D_ENDPOINT"; }
  for D_ENDPOINT in unix:///var/run/docker.sock ""; do
    docker_is_local && pass "Docker at '$D_ENDPOINT' is here" || fail "Docker at '$D_ENDPOINT' is here"
  done
  for D_ENDPOINT in ssh://server tcp://10.0.0.5:2376; do
    docker_is_local && fail "Docker at $D_ENDPOINT is elsewhere" || pass "Docker at $D_ENDPOINT is elsewhere"
  done
  check_exact "a path df cannot read has no figure" "$(free_disk_kb /nonexistent/docker)" ""
  kb="$(free_disk_kb "$TMP_ROOT")"
  [[ "$kb" =~ ^[0-9]+$ ]] && pass "a path on this machine has one" || fail "a path on this machine has one (got: $kb)"
  df() { printf 'Filesystem 1024-blocks Used Available Capacity Mounted\n/dev/x 100 100 0 100%% /\n'; }
  check_exact "a full disk is 0, not unknown" "$(free_disk_kb /)" "0"
)

# The model directory and key file a launch used are saved, so a later run without them in the shell uses the same
# ones (an air-gapped host must not look for its weights elsewhere). A bare directory name is saved ./NAME, the
# directory Compose mounts (it reads a bare name as a named volume); a path .env cannot hold as written is refused.
(
  work="$TMP_ROOT/ai-mode-paths"; mkdir -p "$work/scripts"
  docker_shim "$work/docker"; PATH="$work/docker/bin:$PATH"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/env.template" "$work/"
  printf '#!/bin/sh\nexit 0\n' >"$work/scripts/local-ai-model.sh"; chmod +x "$work/scripts/local-ai-model.sh"
  group_shim "$work" "$(id -un)" ""; PATH="$work/bin:$PATH"
  base='IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nMONGO_PASSWORD=m\nREDIS_PASSWORD=r\nNEO4J_PASSWORD=n\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j\n'
  printf "$base" >"$work/.env"
  (cd "$work" && LOCAL_LLM_MODELS_DIR="$work/staged" LOCAL_LLM_API_KEY_FILE=./keys/k bash ./install.sh --ai-mode cpu --yes \
    --print-env-only </dev/null >/dev/null 2>&1) && pass "--ai-mode cpu with exported paths exits 0" || fail "--ai-mode cpu with exported paths exits 0"
  check "the exported model directory is saved" "$(cat "$work/.env")" "LOCAL_LLM_MODELS_DIR=$work/staged"
  check "the exported key file is saved" "$(cat "$work/.env")" "LOCAL_LLM_API_KEY_FILE=./keys/k"
  rm -f "$work/keys/k"
  (cd "$work" && bash ./install.sh --yes --print-env-only </dev/null >/dev/null 2>&1)
  [[ -s "$work/keys/k" ]] && pass "a re-run without them uses the saved key file" || fail "a re-run without them uses the saved key file"
  check "and keeps the saved model directory" "$(cat "$work/.env")" "LOCAL_LLM_MODELS_DIR=$work/staged"
  printf "$base" >"$work/.env"
  (cd "$work" && LOCAL_LLM_MODELS_DIR=weights bash ./install.sh --ai-mode cpu --yes --print-env-only </dev/null >/dev/null 2>&1)
  check "a bare model directory is saved as ./NAME" "$(cat "$work/.env")" "LOCAL_LLM_MODELS_DIR=./weights"
  printf "$base" >"$work/.env"
  out="$(cd "$work" && LOCAL_LLM_MODELS_DIR="$work/my models" bash ./install.sh --ai-mode cpu --yes --print-env-only </dev/null 2>&1)" \
    && fail "a model directory .env cannot hold is refused" \
    || check "a model directory .env cannot hold is refused" "$out" "LOCAL_LLM_MODELS_DIR ($work/my models): it holds a character"
  [[ "$(grep -E "$ai_keys" "$work/.env")" == "" ]] && pass "and writes no AI mode setting" || fail "and writes no AI mode setting"
)

# scripts/local-ai-model.sh, with stand-ins for curl (it records the file it writes to) and sha256sum (it answers the
# pinned checksum for weights it is shown, so no 5 GB file is needed).
(
  work="$TMP_ROOT/model-helper"; mkdir -p "$work/bin" "$work/scripts"
  cp "$COMPOSE_DIR/scripts/local-ai-model.sh" "$work/scripts/"
  helper="$work/scripts/local-ai-model.sh"
  pinned="$(sed -n 's/.*MODEL_SHA256="\([0-9a-f]\{64\}\)".*/\1/p' "$helper" | sed -n 1p)"
  printf '#!/bin/sh\ncase "$1" in *partial*|*.gguf) [ "$(head -c 7 "$1")" = weights ] && echo "%s  $1" || echo "0  $1" ;; esac\n' \
    "$pinned" >"$work/bin/sha256sum"
  cat >"$work/bin/curl" <<'STUB'
#!/bin/sh
out=""; while [ $# -gt 0 ]; do [ "$1" = -o ] && out="$2"; shift; done
echo "$out" >>"$(dirname "$0")/curl.log"
[ -n "${CURL_FAIL:-}" ] && { echo partial >"$out"; exit 22; }
echo weights >"$out"
STUB
  chmod +x "$work/bin/sha256sum" "$work/bin/curl"
  export PATH="$work/bin:$PATH"
  # The server runs as its own user (10001) on a read-only mount: verified weights the caller owns are made readable and
  # the directory enterable (the weights are public); refusal when that cannot be done is model_server_test's.
  models="$work/staged"; mkdir -p "$models"; echo weights >"$models/gemma-4-E4B_q4_0-it.gguf"
  chmod 600 "$models/gemma-4-E4B_q4_0-it.gguf"; chmod 700 "$models"
  out="$(bash "$helper" "$models" 2>&1)" || fail "staged weights the server could not read are made servable: $out"
  [[ -n "$(find "$models/gemma-4-E4B_q4_0-it.gguf" -perm -004)" && -n "$(find "$models" -maxdepth 0 -perm -001)" ]] \
    && pass "staged weights the server could not read are made servable" \
    || fail "staged weights the server could not read are made servable"
  out="$(bash "$helper" "$models" 2>&1)" && pass "readable verified weights are used as they are" \
    || fail "readable verified weights are used as they are: $out"
  [[ ! -s "$work/bin/curl.log" ]] && pass "and nothing is downloaded" || fail "and nothing is downloaded"
  # A download goes to <model>.partial and is renamed into place once verified, so nothing half-written has the
  # model's name; two runs on one model take turns (model_server_test covers that lock).
  (umask 022 && bash "$helper" "$work/dl1" >/dev/null 2>&1) || fail "the download exits 0"
  check_exact "the download goes to the model's .partial" "$(sed -n 1p "$work/bin/curl.log")" \
    "$work/dl1/gemma-4-E4B_q4_0-it.gguf.partial"
  check_exact "the verified download is in place, readable by the server" \
    "$(stat -c %a "$work/dl1/gemma-4-E4B_q4_0-it.gguf" 2>/dev/null || stat -f %Lp "$work/dl1/gemma-4-E4B_q4_0-it.gguf")" "644"
  check_exact "and nothing is left beside it" "$(ls "$work/dl1")" "gemma-4-E4B_q4_0-it.gguf"
  # A failed download keeps its .partial for the next run to resume, never at the model's name, and frees the lock.
  out="$(CURL_FAIL=1 bash "$helper" "$work/dl3" 2>&1)" && fail "a failed download fails" || pass "a failed download fails"
  check_exact "and leaves only the .partial to resume" "$(ls -A "$work/dl3" 2>/dev/null)" "gemma-4-E4B_q4_0-it.gguf.partial"
  # An unpinned model cannot be staged by hand either: the message names the files it can use.
  out="$(bash "$helper" "$work/x" some-other.gguf 2>&1)"
  check "an unpinned model is refused, naming the pinned ones" "$out" \
    "use one of the pinned model files: gemma-4-E4B_q4_0-it.gguf, gemma-4-26B_q4_0-it.gguf"
)

# --reconfigure's backups of .env hold the same secrets: git ignores them as it does .env.
if git -C "$REPO_ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  git -C "$REPO_ROOT" check-ignore -q deployment/docker-compose/.env.bak.20260101000000 \
    && pass "git ignores .env backups" || fail "git ignores .env backups"
else
  pass "git ignores .env backups (skipped: not a git checkout)"
fi

# The bundled server's entrypoint starts it only with a key file that loads a key. The pinned llama.cpp reads every
# line that is not empty and does not start with # as a key, and with no key it checks none: a file of blank or
# comment lines would serve anyone on the network. The script is read from the Compose file and run with sh here.
(
  work="$TMP_ROOT/entrypoint"; mkdir -p "$work"
  script="$(python3 -I - "$COMPOSE_DIR/docker-compose.yml" <<'PY'
import re, sys
text = open(sys.argv[1], encoding="utf-8").read()
m = re.search(r"""entrypoint: \["/bin/sh", "-c", '((?:[^']|'')*)', "llama-server"\]""", text)
print(m.group(1).replace("''", "'").replace("$$", "$") if m else "")
PY
)"
  [[ "$script" == *"/run/secrets/local_llm_api_key"* ]] && pass "the local model server's entrypoint is read" \
    || fail "the local model server's entrypoint is read"
  starts() { # args: file content -> "started" or the refusal
    printf '%b' "$1" >"$work/key"
    sh -c "${script//\/run\/secrets\/local_llm_api_key/$work/key}" llama-server 2>&1 | sed -n 1p
  }
  script="${script//exec \/app\/llama-server/echo started}"
  # The swap watch runs in the background for the server's lifetime and holds the output pipe open, so the pipe
  # below would never end: run its loop zero times here. Checked first, so a changed watch fails rather than hangs.
  [[ "$script" == *"while sleep 300; do"* ]] && pass "the entrypoint's swap watch is found" \
    || fail "the entrypoint's swap watch is found"
  script="${script//while sleep 300; do/while false; do}"
  check_exact "a generated key starts the server" "$(starts '0123456789abcdef0123456789abcdef\n')" "started"
  check_exact "a key without a newline starts it" "$(starts 'k3y')" "started"
  check_exact "a key after a comment and a blank line starts it" "$(starts '# rotated\n\nk3y\n')" "started"
  for c in 'an empty file|' 'blank lines|\n\n' 'comment lines|# one\n#two\n'; do
    IFS='|' read -r desc content <<<"$c"
    check "$desc start no server" "$(starts "$content")" "Run install.sh --ai-mode cpu"
  done
  rm -f "$work/key"
  check "a missing key file starts no server" "$(sh -c "${script//\/run\/secrets\/local_llm_api_key/$work/key}" llama-server 2>&1)" "Run install.sh --ai-mode cpu"
)

# Not as root, the key file is readable by the server's group (the installer's). Only a group no one else is in may
# read it: a shared or common group, one this user is not in, or one that cannot be checked is refused, before the
# key is written, with the two ways out (sudo, or LOCAL_LLM_GID). Root is never asked about a group: skipped as root.
(
  [[ "$(id -u)" != 0 ]] || { pass "the key group's checks when not installed as root (skipped: these tests run as root)"; exit 0; }
  work="$TMP_ROOT/ai-mode-group"; mkdir -p "$work/scripts"
  docker_shim "$work/docker"; PATH="$work/docker/bin:$PATH"
  cp "$INNER_INSTALLER" "$work/install.sh"
  cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/env.template" "$work/"
  printf '#!/bin/sh\nexit 0\n' >"$work/scripts/local-ai-model.sh"
  chmod +x "$work/scripts/local-ai-model.sh"
  base_env='IMAGE_TAG=0.6.0-slim\nSECRET_KEY=abc\nMONGO_PASSWORD=m\nREDIS_PASSWORD=r\nNEO4J_PASSWORD=n\nAPP_PORT=3000\nPROJECT_NAME=testproj\nDATA_STORE=neo4j\nCOMPOSE_PROFILES=graph-neo4j\n'
  refused() { # desc name members others [env]
    rm -rf "$work/local-ai" "$work/bin"; printf "$base_env" >"$work/.env"
    group_shim "$work" "$2" "$3" "${4:-}"
    out="$(cd "$work" && env PATH="$work/bin:$PATH" ${5:-} bash ./install.sh --ai-mode cpu --yes --print-env-only </dev/null 2>&1)" \
      && fail "$1 is refused" || check "$1 is refused" "$out" "Re-run with sudo"
    check "$1: the refusal names LOCAL_LLM_GID" "$out" "LOCAL_LLM_GID"
    [[ ! -e "$work/local-ai/api-key" && "$(cat "$work/.env")" != *"LOCAL_LLM_API_KEY="* ]] \
      && pass "$1: no key is written" || fail "$1: no key is written"
  }
  refused "a primary group with other members" devs "$(id -un),alice"
  refused "a primary group another account also has" devs "" "carol:x:4242:$(id -g)::/home/carol:/bin/sh"
  refused "a common primary group (users)" users ""
  refused "a common primary group (staff)" staff ""
  refused "a LOCAL_LLM_GID this user is not in" "$(id -un)" "" "" "LOCAL_LLM_GID=4242"
  rm -rf "$work/local-ai" "$work/bin"; printf "$base_env" >"$work/.env"
  mkdir -p "$work/bin"; printf '#!/bin/sh\nexit 2\n' >"$work/bin/getent"; chmod +x "$work/bin/getent"
  out="$(cd "$work" && PATH="$work/bin:$PATH" bash ./install.sh --ai-mode cpu --yes --print-env-only </dev/null 2>&1)" \
    && fail "a group that cannot be checked is refused" || check "a group that cannot be checked is refused" "$out" "Re-run with sudo"
  # The group is found and only this user is in it, but the accounts cannot be listed: whose primary group it is
  # cannot be checked, so it is refused too.
  mkdir -p "$work/no-passwd"; printf '#!/bin/sh\ncase "$1" in group) echo "mine:x:$2:" ;; *) exit 2 ;; esac\n' >"$work/no-passwd/getent"
  chmod +x "$work/no-passwd/getent"
  out="$(cd "$work" && PATH="$work/no-passwd:$PATH" bash ./install.sh --ai-mode cpu --yes --print-env-only </dev/null 2>&1)" \
    && fail "a group whose accounts cannot be listed is refused" \
    || check "a group whose accounts cannot be listed is refused" "$out" "Re-run with sudo"
  [[ ! -e "$work/local-ai/api-key" ]] && pass "and no key is written" || fail "and no key is written"
  rm -rf "$work/local-ai" "$work/bin"; printf "$base_env" >"$work/.env"
  group_shim "$work" "$(id -un)" "$(id -un)"
  (cd "$work" && PATH="$work/bin:$PATH" LOCAL_LLM_GID="$(id -g)" bash ./install.sh --ai-mode cpu --yes --print-env-only </dev/null >/dev/null 2>&1) \
    && pass "a group only this user is in is accepted" || fail "a group only this user is in is accepted"
  key_mode="$(stat -c %a "$work/local-ai/api-key" 2>/dev/null || stat -f %Lp "$work/local-ai/api-key")"
  check_exact "a group only this user is in may read the key (0640)" "$key_mode" "640"
  check "the server runs with that group" "$(cat "$work/.env")" "LOCAL_LLM_GID=$(id -g)"
)

echo "== In-tree installer: prefetch_private_models (real function, stubbed Docker) =="
(
  eval "$(extract_fn prefetch_private_models "$INNER_INSTALLER"; extract_fn manual_prefetch_command "$INNER_INSTALLER")"
  info() { echo "INFO $*"; }; success() { echo "OK $*"; }; warn() { echo "WARN $*"; }; die() { echo "DIE $*"; exit 1; }
  ENV_FILE="$TMP_ROOT/prefetch.env"; PROJECT_NAME=pf; COMPOSE_FILES=(-f x.yml)
  CALLS="$TMP_ROOT/prefetch.calls"
  ai_mode_floor() { printf '%s' "${FLOOR:-}"; }
  # CHECK_RC: the model volume already holds every model (0) or not (1); FETCH_RC: the download worked (0) or not.
  docker() { echo "$*" >>"$CALLS"; case "$*" in *--check*) [[ -z "${CHECK_SAYS:-}" ]] || echo "$CHECK_SAYS" >&2; return "${CHECK_RC:-1}" ;; *app.ai_mode.prefetch*) return "${FETCH_RC:-0}" ;; esac; }
  run() { : >"$CALLS"; ( prefetch_private_models ) 2>&1; }
  for floor in "" cloud; do
    out="$(FLOOR="$floor"; run)"
    check_exact "no Private mode ('$floor'): nothing is run" "$(cat "$CALLS")$out" ""
  done
  for floor in cpu gpu_small gpu_large; do
    out="$(FLOOR=$floor; CHECK_RC=1; FETCH_RC=0; run)"
    check_exact "$floor, empty volume: check, then one fetch" "$(grep -c -- '--check' "$CALLS") $(grep -vc -- '--check' "$CALLS")" "1 1"
  done
  fetch_line="$(grep -v -- '--check' "$CALLS")"
  check_line="$(grep -- '--check' "$CALLS")"
  # The service's entrypoint ignores the command and starts the app's process monitor; the image's runs the command,
  # as the app user, once it has handed the model volume to that user.
  for line in "$fetch_line" "$check_line"; do
    check "the prefetch runs through the image's entrypoint, not the service's" "$line" \
      "run --rm --no-deps --entrypoint /usr/local/bin/docker-entrypoint.sh -e HF_HUB_OFFLINE="
  done
  check "the service's own entrypoint starts the app, whatever the command" \
    "$(cat "$COMPOSE_DIR/docker-compose.yml")" "then exec /usr/local/bin/docker-entrypoint.sh /app/process_monitor.sh;"
  check "that is the image's entrypoint" "$(cat "$REPO_ROOT/Dockerfile")" 'ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]'
  check "which runs the command it is given" "$(cat "$REPO_ROOT/deployment/docker-entrypoint.sh")" '--no-new-privs -- "$@"'
  check "the fetch runs the app image with the project's files, without dependencies" "$fetch_line" "compose -f x.yml -p pf --env-file $ENV_FILE run --rm --no-deps"
  check "the fetch runs the prefetch module" "$fetch_line" "cd /app/python && python -m app.ai_mode.prefetch"
  check "the fetch is not held offline by a saved HF_HUB_OFFLINE" "$fetch_line" "-e HF_HUB_OFFLINE= -e TRANSFORMERS_OFFLINE= -e PIPESHUB_PREFETCH_NEW_INSTALL="
  out="$(FLOOR=cpu; CHECK_RC=0; run)"
  check_exact "a re-run with the models in the volume downloads nothing" "$(grep -vc -- '--check' "$CALLS")" "0"
  check "and says they are there" "$out" "OK "
  out="$(FLOOR=cpu; CHECK_RC=1; FETCH_RC=1; run)"
  check "a failed fetch stops the install" "$out" "DIE "
  check "the stop names the command" "$out" "python -m app.ai_mode.prefetch"
  check "with the image's entrypoint, not held offline by a saved HF_HUB_OFFLINE" "$out" \
    "--entrypoint /usr/local/bin/docker-entrypoint.sh -e HF_HUB_OFFLINE= -e TRANSFORMERS_OFFLINE= pipeshub-ai sh -c"
  check "the documented manual fetch is not held offline either" "$(cat "$COMPOSE_DIR/ADVANCED_DEPLOYMENT.md")" \
    "-e HF_HUB_OFFLINE= -e TRANSFORMERS_OFFLINE= pipeshub-ai sh -c 'cd /app/python && python -m app.ai_mode.prefetch'"
  check "the stop names the air-gapped route (HF_HOME copied into the volume)" "$out" "pf_pipeshub_hf_cache"
  # The check loads Docling's models from the image; a damaged directory there is named when the install stops.
  out="$(FLOOR=cpu; CHECK_RC=1; FETCH_RC=1; CHECK_SAYS="Docling's PDF models in the image's directory /opt/x did not load"; run)"
  check "a failed fetch shows what the check found" "$out" "Docling's PDF models in the image's directory /opt/x did not load"
  # Exit 3: Docling's models do not load and a fetch cannot fix it (the operator's directory, memory, a hung load).
  out="$(FLOOR=cpu; CHECK_RC=3; FETCH_RC=0; CHECK_SAYS="Docling's PDF models in /mnt/d (DOCLING_ARTIFACTS_PATH) did not load within 600 seconds"; run)"
  check_exact "a check that a fetch cannot fix fetches nothing" "$(grep -vc -- '--check' "$CALLS")" "0"
  check "and stops the install" "$out" "DIE "
  check "showing what the check found first" "$out" "Docling's PDF models in /mnt/d (DOCLING_ARTIFACTS_PATH) did not load within 600 seconds"
  out="$(FLOOR=cpu; CHECK_RC=0; CHECK_SAYS="NOTE quiet"; run)"
  check_exact "a passing check's output stays quiet" "$(grep -c 'NOTE quiet' <<<"$out")" "0"
  # Exit 2: the rest is in the volume but the saved embedding model could not be looked up (its store is down).
  out="$(FLOOR=cpu; CHECK_RC=2; run)"
  check_exact "unread settings: nothing is fetched (a fetch could not read them either)" "$(grep -vc -- '--check' "$CALLS")" "0"
  check "and the embedding model is reported unchecked, not certified" "$out" "WARN AI mode cpu: the pinned models are in the model volume, but the saved embedding model was not checked"
  check_exact "and the install goes on" "$(grep -c -E '^(OK|DIE) ' <<<"$out")" "0"
  out="$(FLOOR=cpu; CHECK_RC=1; FETCH_RC=2; run)"
  check "a fetch that could not read them says so too" "$out" "WARN AI mode cpu: the pinned models are in the model volume"
  check_exact "and does not stop the install" "$(grep -c '^DIE ' <<<"$out")" "0"
  # Settings that cannot be read count as none saved only where none can be: a new install.
  out="$(FLOOR=cpu; CHECK_RC=0; _ai_mode_env_existed=false; run)"
  check "a new install says so to the prefetch" "$(cat "$CALLS")" "-e PIPESHUB_PREFETCH_NEW_INSTALL=true pipeshub-ai"
  for existed in true ""; do
    out="$(FLOOR=cpu; CHECK_RC=0; _ai_mode_env_existed=$existed; run)"
    check "an existing install ('$existed') says it is one" "$(cat "$CALLS")" "-e PIPESHUB_PREFETCH_NEW_INSTALL=false pipeshub-ai"
  done
  # Order: after the images are pulled or built, before every start of the stack; never in --print-env-only.
  n=0
  for up in $(grep -n 'compose_up_with_mongo_heal "up' "$INNER_INSTALLER" | grep -v '^[0-9]*: *compose_up_with_mongo_heal()' | cut -d: -f1); do
    pre="$(awk -v u="$up" 'NR<u && /^  prefetch_private_models( --build)?$/ {l=NR} END{print l+0}' "$INNER_INSTALLER")"
    pull="$(awk -v u="$up" 'NR<u && /pin_release_images|export_build_info/ {l=NR} END{print l+0}' "$INNER_INSTALLER")"
    [[ "$pre" -gt 0 && "$pre" -gt "$pull" && "$((up - pre))" -lt 12 ]] && n=$((n + 1))
  done
  check_exact "both starts (pulled image, local build) fetch first" "$n" "2"
  check "a source install fetches with its own build" "$(grep -n -E '^  prefetch_private_models --build$' "$INNER_INSTALLER" | wc -l | tr -d ' ')" "1"
  out="$(FLOOR=cpu; CHECK_RC=1; : >"$CALLS"; ( prefetch_private_models --build ) 2>&1)"
  check "--build reaches compose run" "$(cat "$CALLS")" "docker-entrypoint.sh --build -e HF_HUB_OFFLINE="
  env_only="$(grep -n '^if \$FLAG_PRINT_ENV_ONLY; then' "$INNER_INSTALLER" | tail -1 | cut -d: -f1)"
  first="$(grep -n -E '^  prefetch_private_models( --build)?$' "$INNER_INSTALLER" | sed -n 1p | cut -d: -f1)"
  [[ -n "$env_only" && -n "$first" && "$env_only" -lt "$first" ]] && pass "--print-env-only stops before any fetch" \
    || fail "--print-env-only stops before any fetch"
)

# The app's memory recommendation leaves out the bundled local model server's limit when that server runs on this
# host: it keeps its weights in memory with no swap. Without it the recommendation is what it always was.
(
  for f in _parse_mem_mb local_llm_resident_mb local_llm_memory_mb recommended_app_memory_mb ai_mode_uses_bundled_server \
           launch_env_val env_assignments; do
    eval "$(extract_fn "$f" "$INNER_INSTALLER")"
  done
  eval "$(grep -E '^(_SIBLING_MEMORY_RESERVE|_APP_MEMORY_FLOOR|_APP_MEMORY_CAP|LOCAL_LLM_RESIDENT)_MB=' "$INNER_INSTALLER")"
  warn() { printf 'WARN %s\n' "$*"; }
  _saved_env_val() { :; }
  _unquote() { printf '%s' "$1"; }
  ai_mode_floor() { printf '%s' "${FLOOR:-}"; }
  IS_MACOS=false; IS_WINDOWS=false; CLI_AI_MODE=""; CLI_MODEL_URL=""; unset LOCAL_LLM_MEMORY_LIMIT LOCAL_LLM_MODEL_FILE ENV_FILE PIPESHUB_ENV_EXTRA
  rec() { recommended_app_memory_mb 2>/dev/null; }
  for pair in 8192:6144 16384:12288 32768:28672 65536:32768; do
    out="$(FLOOR=""; TOTAL_RAM_MB="${pair%%:*}"; rec)"
    check_exact "no local model: ${pair%%:*} MB of RAM still gives the app ${pair#*:} MB" "$out" "${pair#*:}"
  done
  out="$(FLOOR=cpu; TOTAL_RAM_MB=16384; CLI_MODEL_URL=http://10.0.0.5:8080/v1; rec)"
  check_exact "cpu mode with the model on another machine reserves nothing for it" "$out" "12288"
  out="$(FLOOR=cpu; TOTAL_RAM_MB=32768; rec)"
  check_exact "cpu mode on 32 GB: the local model's default 12G limit is left out" "$out" "16384"
  out="$(FLOOR=cpu; TOTAL_RAM_MB=24576; LOCAL_LLM_MEMORY_LIMIT=8G; rec)"
  check_exact "cpu mode: the local model's own LOCAL_LLM_MEMORY_LIMIT is left out" "$out" "12288"
  out="$(FLOOR=cpu; TOTAL_RAM_MB=32768; LOCAL_LLM_MEMORY_LIMIT=0; rec)"
  check_exact "cpu mode with no model limit still leaves out what the model holds" "$out" "22528"
  # A saved .env is sourced over the shell's variables before launch: its model, limit and URL are the ones that run.
  # The saved .env as a file, read by the installer's own _saved_env_val: a key given as empty is written as KEY=.
  saved() {
    ENV_FILE="$(mktemp "$TMP_ROOT/saved.XXXXXX")"
    [[ -n "${S_LIMIT+x}" ]] && echo "LOCAL_LLM_MEMORY_LIMIT=$S_LIMIT" >> "$ENV_FILE"
    [[ -n "${S_MODEL+x}" ]] && echo "LOCAL_LLM_MODEL_FILE=$S_MODEL" >> "$ENV_FILE"
    [[ -n "${S_URL+x}" ]] && echo "PIPESHUB_LOCAL_LLM_URL=$S_URL" >> "$ENV_FILE"
    [[ -n "${S_RAW+x}" ]] && printf '%s\n' "$S_RAW" >> "$ENV_FILE"
    eval "$(grep -E '^_saved_env_(val|has)\(\) \{' "$INNER_INSTALLER")"
  }
  out="$(FLOOR=cpu; TOTAL_RAM_MB=32768; LOCAL_LLM_MEMORY_LIMIT=8G; S_LIMIT=20G; saved; rec)"
  check_exact "a saved LOCAL_LLM_MEMORY_LIMIT wins over an exported one" "$out" "8192"
  out="$(FLOOR=cpu; TOTAL_RAM_MB=32768; S_LIMIT=0; S_MODEL=gemma-4-26B_q4_0-it.gguf; saved; rec)"
  check_exact "no model limit: the saved model's resident size is left out" "$out" "12288"
  printf 'LOCAL_LLM_MEMORY_LIMIT=20G\n' > "$TMP_ROOT/env-extra"
  out="$(FLOOR=cpu; TOTAL_RAM_MB=32768; PIPESHUB_ENV_EXTRA="$TMP_ROOT/env-extra"; rec)"
  check_exact "a LOCAL_LLM_MEMORY_LIMIT from PIPESHUB_ENV_EXTRA is the one sized for" "$out" "8192"
  printf "NOTE='first\nLOCAL_LLM_MEMORY_LIMIT=8G\nlast'\n" > "$TMP_ROOT/env-extra-multiline"
  out="$(FLOOR=cpu; TOTAL_RAM_MB=32768; LOCAL_LLM_MEMORY_LIMIT=20G; PIPESHUB_ENV_EXTRA="$TMP_ROOT/env-extra-multiline"; rec)"
  check_exact "a line inside a multi-line PIPESHUB_ENV_EXTRA value is not a setting" "$out" "8192"
  # An escaped quote does not end a double-quoted value; a single-quoted one has no escapes.
  printf '%s\n' 'NOTE="first' '\"' "FAKE='payload" 'last"' 'LOCAL_LLM_MEMORY_LIMIT=20G' 'A="x \\"' "C='a\\'" 'D=2' \
    > "$TMP_ROOT/env-extra-escaped"
  check_exact "env_assignments reads past an escaped quote, not into the payload" \
    "$(env_assignments "$TMP_ROOT/env-extra-escaped" | cut -d= -f1 | tr '\n' ' ')" "NOTE LOCAL_LLM_MEMORY_LIMIT A C D "
  out="$(FLOOR=cpu; TOTAL_RAM_MB=32768; LOCAL_LLM_MEMORY_LIMIT=8G; PIPESHUB_ENV_EXTRA="$TMP_ROOT/env-extra-escaped"; rec)"
  check_exact "a limit after a value with an escaped quote in PIPESHUB_ENV_EXTRA is the one sized for" "$out" "8192"
  out="$(FLOOR=cpu; TOTAL_RAM_MB=32768; PIPESHUB_ENV_EXTRA="$TMP_ROOT/env-extra"; S_LIMIT=8G; saved; rec)"
  check_exact "a saved LOCAL_LLM_MEMORY_LIMIT wins over PIPESHUB_ENV_EXTRA" "$out" "20480"
  out="$(FLOOR=cpu; TOTAL_RAM_MB=32768; S_RAW='export LOCAL_LLM_MEMORY_LIMIT=20G'; saved; rec)"
  check_exact "a saved export LOCAL_LLM_MEMORY_LIMIT line is the one sized for" "$out" "8192"
  # Past the pipe buffer: the key comes first and 48 KB of other assignments follow it.
  _filler="$(for i in $(seq 1 1600); do printf 'FILLER_%04d=0123456789abcdef0123\n' "$i"; done)"
  out="$(set -o pipefail; FLOOR=cpu; TOTAL_RAM_MB=32768; LOCAL_LLM_MEMORY_LIMIT=8G
    S_RAW="export LOCAL_LLM_MEMORY_LIMIT=20G"$'\n'"$_filler"; saved; rec)"
  check_exact "a saved limit before 48 KB of other settings is still the one sized for" "$out" "8192"
  out="$(FLOOR=cpu; TOTAL_RAM_MB=32768; S_RAW="NOTE='first"$'\n'"LOCAL_LLM_MEMORY_LIMIT=20G"$'\n'"last'"; saved; rec)"
  check_exact "a LOCAL_LLM_MEMORY_LIMIT line inside a saved multi-line value is not a setting" "$out" "16384"
  out="$(FLOOR=cpu; TOTAL_RAM_MB=32768; LOCAL_LLM_MEMORY_LIMIT=8G; S_LIMIT=; saved; rec)"
  check_exact "a LOCAL_LLM_MEMORY_LIMIT saved as empty is the default 12G, not an exported one" "$out" "16384"
  out="$(FLOOR=cpu; TOTAL_RAM_MB=32768; S_URL=http://local-llm:8080/v1/; saved; rec)"
  check_exact "a saved bundled URL with a trailing slash is the local model" "$out" "16384"
  out="$(FLOOR=cpu; TOTAL_RAM_MB=32768; CLI_MODEL_URL=http://local-llm:8080/v1/; rec)"
  check_exact "an explicit --model-url is taken as given" "$out" "28672"
  out="$(FLOOR=cpu; TOTAL_RAM_MB=16384; recommended_app_memory_mb 2>&1 >/dev/null)"
  check "cpu mode on a small host says the limits add up to more than the machine has" "$out" \
    "This machine has 16384 MB of memory, less than the 22528 MB the app (at least 6144 MB), the local model (12288 MB, LOCAL_LLM_MEMORY_LIMIT)"
  out="$(FLOOR=cpu; TOTAL_RAM_MB=16384; rec)"
  check_exact "cpu mode on a small host keeps the app's floor" "$out" "6144"
  out="$(FLOOR=""; TOTAL_RAM_MB=8192; recommended_app_memory_mb 2>&1 >/dev/null)"
  check_exact "no local model: a small host gets the floor without a new warning" "$out" ""
  # Called while the wizard runs, before the rest of the script is read: every function it needs is defined above it.
  call="$(grep -n '_derived_app_mem_mb="$(recommended_app_memory_mb)"' "$INNER_INSTALLER" | cut -d: -f1)"
  for f in _parse_mem_mb local_llm_memory_mb local_llm_resident_mb ai_mode_floor ai_mode_uses_bundled_server launch_env_val \
           env_assignments; do
    def="$(grep -n "^${f}() {" "$INNER_INSTALLER" | cut -d: -f1)"
    [[ -n "$def" && -n "$call" && "$def" -lt "$call" ]] && pass "$f is defined before the app's memory is sized" \
      || fail "$f is defined before the app's memory is sized"
  done
)

PASS="$(wc -l <"$PASS_FILE" | tr -d ' ')"
FAIL="$(wc -l <"$FAIL_FILE" | tr -d ' ')"
printf "Results: %s passed, %s failed\n" "$PASS" "$FAIL"
if [[ "$FAIL" -ne 0 ]]; then
  echo "Failed checks:"; sed 's/^/  - /' "$FAIL_FILE"
fi
[[ "$FAIL" -eq 0 ]]

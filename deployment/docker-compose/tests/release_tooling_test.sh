#!/usr/bin/env bash
# ==============================================================================
# Tests for the release tooling — pure bash and python, no Docker, no network.
# ==============================================================================
# The upgrade smoke and the rollback script both take destructive actions
# against a real deployment, so the parts that decide *whether* to act are worth
# testing on their own. Everything here runs in a temporary directory against
# stub installers; nothing pulls an image or starts a container.
#
# Covers:
#   - Syntax of upgrade_smoke.sh and rollback.sh, and that upgrade_seed.py
#     imports cleanly.
#   - upgrade_smoke refusals: unknown deploy type, base == target, and the
#     installer-capability guards that stop it uninstalling someone else's stack.
#   - upgrade_smoke health parsing against the real /health/services shape
#     (services is a map of strings, not objects) — including the inverted case,
#     so the check cannot silently pass an unhealthy stack.
#   - rollback target resolution: explicit tag, previous-from-history, refusal
#     when there is no history, and refusal when target == current.
#   - rollback --dry-run leaves .env untouched.
#   - rollback warns, and at a terminal asks, before a target older than this
#     sandbox plane (R43SOCK-FU-5), and says how to keep code execution.
#   - upgrade_seed response parsing across the shapes the KB list API may return.
#   - published_hub_smoke and upgrade_smoke input checks for the deploy type and
#     graph database a run asks for.
#   - footprint.py (S1): the eval budget check fails over budget, and worker
#     children are charged to their service.
#
# Run: bash deployment/docker-compose/tests/release_tooling_test.sh
# ==============================================================================
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
UPGRADE="$SCRIPT_DIR/upgrade_smoke.sh"
SEED="$SCRIPT_DIR/upgrade_seed.py"
ROLLBACK="$COMPOSE_DIR/rollback.sh"
ROOT="$(cd "$COMPOSE_DIR/../.." && pwd)"
SCRIPTS="$ROOT/scripts"

TMP_ROOT="$(mktemp -d)"
trap 'rm -rf "$TMP_ROOT"' EXIT

PASS_FILE="$TMP_ROOT/.pass"; FAIL_FILE="$TMP_ROOT/.fail"
: >"$PASS_FILE"; : >"$FAIL_FILE"
pass() { printf "  ok   - %s\n" "$1"; echo x >>"$PASS_FILE"; }
fail() { printf "  FAIL - %s\n" "$1"; echo "$1" >>"$FAIL_FILE"; }

check() { # check "desc" actual expected_substring
  if [[ "$2" == *"$3"* ]]; then pass "$1"; else
    fail "$1"; printf "         expected to contain: %s\n         got: %s\n" "$3" "$2"
  fi
}
check_not() { # check_not "desc" actual unexpected_substring
  if [[ "$2" != *"$3"* ]]; then pass "$1"; else
    fail "$1"; printf "         should not contain: %s\n         got: %s\n" "$3" "$2"
  fi
}

# A stub installer that satisfies the capability guards without doing anything.
make_stub_installer() { # make_stub_installer <path>
  cat >"$1" <<'STUB'
#!/usr/bin/env bash
# PIPESHUB_PROJECT
# HEALTH_WAIT_SECS="${HEALTH_WAIT_SECS:-300}"
case " $* " in *" --upgrade "*) echo "stub: upgraded" ;; esac
exit 0
STUB
  chmod +x "$1"
}

echo "== Syntax =="
for f in "$UPGRADE" "$ROLLBACK"; do
  if bash -n "$f" 2>/dev/null; then pass "$(basename "$f") parses"; else fail "$(basename "$f") parses"; fi
done
if python3 -m py_compile "$SEED" 2>/dev/null; then pass "upgrade_seed.py compiles"; else fail "upgrade_seed.py compiles"; fi

echo
echo "== upgrade_smoke: refusals before anything is touched =="
out="$(PIPESHUB_DEPLOY_TYPE=medium bash "$UPGRADE" 2>&1)"
check "rejects an unknown deploy type" "$out" "must be slim or full"

out="$(PIPESHUB_BASE_VERSION=1.2.3 PIPESHUB_TARGET_VERSION=1.2.3 bash "$UPGRADE" 2>&1)"
check "refuses when base and target match" "$out" "nothing would be upgraded"

# Guard: an installer without PIPESHUB_PROJECT would uninstall the default stack.
GUARD_DIR="$TMP_ROOT/guard/tests"; mkdir -p "$GUARD_DIR"
cp "$UPGRADE" "$GUARD_DIR/"; cp "$SEED" "$GUARD_DIR/" 2>/dev/null || true
printf '#!/usr/bin/env bash\nexit 0\n' >"$TMP_ROOT/guard/install.sh"
: >"$TMP_ROOT/guard/docker-compose.yml"
out="$(PIPESHUB_BASE_VERSION=1 PIPESHUB_TARGET_VERSION=2 bash "$GUARD_DIR/upgrade_smoke.sh" 2>&1)"
check "refuses an installer without PIPESHUB_PROJECT" "$out" "does not honour PIPESHUB_PROJECT"

printf '#!/usr/bin/env bash\n# PIPESHUB_PROJECT\nexit 0\n' >"$TMP_ROOT/guard/install.sh"
out="$(PIPESHUB_BASE_VERSION=1 PIPESHUB_TARGET_VERSION=2 bash "$GUARD_DIR/upgrade_smoke.sh" 2>&1)"
check "refuses an installer with a fixed health timeout" "$out" "HEALTH_WAIT_SECS is not overridable"

make_stub_installer "$TMP_ROOT/guard/install.sh"
# Strip --upgrade so the last guard is the one that fires.
sed -i.bak 's/ --upgrade / --nope /' "$TMP_ROOT/guard/install.sh"
out="$(PIPESHUB_BASE_VERSION=1 PIPESHUB_TARGET_VERSION=2 bash "$GUARD_DIR/upgrade_smoke.sh" 2>&1)"
check "refuses an installer with no --upgrade flag" "$out" "no --upgrade flag"

# The previous release brings an installer of its own. Those before 0.7.0 always act on the project "pipeshub-ai", so one must
# never run, not even in the cleanup. Stub git hands one over that says when it runs.
OLD_BIN="$TMP_ROOT/old-bin"; mkdir -p "$OLD_BIN"
printf '#!/usr/bin/env bash\nexit 0\n' >"$OLD_BIN/docker"
cat >"$OLD_BIN/git" <<'STUB'
#!/usr/bin/env bash
dest="${!#}/deployment/docker-compose"; mkdir -p "$dest"
printf '#!/usr/bin/env bash\nPROJECT_NAME="pipeshub-ai"\necho "$*" >>"%s"\n' "$OLD_RAN" >"$dest/install.sh"
STUB
chmod +x "$OLD_BIN/docker" "$OLD_BIN/git"
out="$(PATH="$OLD_BIN:$PATH" OLD_RAN="$TMP_ROOT/old-ran" HEALTH_WAIT_SECS=1 PIPESHUB_BASE_VERSION=0.6.0 \
  PIPESHUB_TARGET_VERSION=2.0.0 bash "$UPGRADE" 2>&1)"
check "refuses a previous release whose installer ignores PIPESHUB_PROJECT" "$out" "the installer of v0.6.0 does not honour PIPESHUB_PROJECT"
if [[ -e "$TMP_ROOT/old-ran" ]]; then fail "never runs that installer"; else pass "never runs that installer"; fi

echo
echo "== upgrade_smoke: health parsing matches the real payload =="
# The API returns services as a map of strings. A parser written for nested
# objects passes nothing; one written too loosely passes everything.
# Extract the parser out of upgrade_smoke.sh and run that, rather than a copy of
# it. A copy only ever proves the copy is right: the real parser could change and
# every case here would still pass.
HEALTH_PARSER="$TMP_ROOT/health_parser.py"
python3 - "$UPGRADE" "$HEALTH_PARSER" <<'PY'
import re, sys
src = open(sys.argv[1], encoding="utf-8").read()
m = re.search(r'python3 - "\$WORK/health\.json" <<\'PY\'\n(.*?)\nPY\n', src, re.S)
if not m:
    sys.exit("could not find the health parser in upgrade_smoke.sh — update this test")
open(sys.argv[2], "w", encoding="utf-8").write(m.group(1))
PY
[[ -s "$HEALTH_PARSER" ]] && pass "extracted the health parser from upgrade_smoke.sh" \
                          || fail "extracted the health parser from upgrade_smoke.sh"

health_check() { # health_check <json> -> exit status
  printf '%s' "$1" >"$TMP_ROOT/h.json"
  python3 "$HEALTH_PARSER" "$TMP_ROOT/h.json" 2>/dev/null
}
ALL_OK='{"status":"healthy","services":{"query":"healthy","connector":"healthy","indexing":"healthy","docling":"healthy","embedding":"unhealthy"}}'
ONE_BAD='{"status":"unhealthy","services":{"query":"healthy","connector":"unhealthy","indexing":"healthy","docling":"healthy"}}'
MISSING='{"status":"healthy","services":{"query":"healthy"}}'

if health_check "$ALL_OK"; then pass "accepts all four core services healthy"; else fail "accepts all four core services healthy"; fi
if health_check "$ONE_BAD"; then fail "rejects an unhealthy core service"; else pass "rejects an unhealthy core service"; fi
if health_check "$MISSING"; then fail "rejects a truncated services map"; else pass "rejects a truncated services map"; fi
# embedding is intentionally not required: slim downloads its model on first use.
if health_check "$ALL_OK"; then pass "does not require embedding (slim downloads on first use)"; else fail "does not require embedding"; fi

echo
echo "== upgrade_smoke: the image that runs after the upgrade =="
# The script's own case statement, for a target of 2.0.0.
image_check() { # image_check <container image> -> 0 when it is the target
  # shellcheck disable=SC2034  # read by the eval'd case
  (TARGET_VERSION=2.0.0 got="$1"; log() { :; }; die() { exit 1; }
   eval "$(sed -n '/^case "\$got" in$/,/^esac$/p' "$UPGRADE")")
}
digest="@sha256:$(printf '%064d' 0)"
for image in r/app:2.0.0 "r/app:2.0.0$digest"; do
  if image_check "$image"; then pass "accepts $image"; else fail "accepts $image"; fi
done
for image in r/app:1.3.0 "r/app:1.3.0$digest" r/app:12.0.0 "r/app:2.0.0-slim$digest" ""; do
  if image_check "$image"; then fail "refuses '$image'"; else pass "refuses '$image'"; fi
done

echo
echo "== rollback: target resolution =="
RB="$TMP_ROOT/deploy"; mkdir -p "$RB"
cp "$ROLLBACK" "$RB/rollback.sh"
make_stub_installer "$RB/install.sh"
printf 'IMAGE_TAG=0.7.0\nAPP_PORT=3000\nDATA_STORE=neo4j\n' >"$RB/.env"

# rollback.sh asks the registry whether the target tag exists. Stub docker so
# this suite stays hermetic — a real `docker manifest inspect` makes the result
# depend on network reachability, Docker Hub rate limits, and which tags happen
# to be published today. MANIFEST_OK flips the answer.
STUB_BIN="$TMP_ROOT/stub-bin"; mkdir -p "$STUB_BIN"
cat >"$STUB_BIN/docker" <<'STUB'
#!/usr/bin/env bash
if [[ "${1:-}" == "manifest" && "${2:-}" == "inspect" ]]; then
  echo "${3:-}" >>"${MANIFEST_LOG:-/dev/null}"
  [[ "${MANIFEST_OK:-1}" == "1" ]] && exit 0
  exit 1
fi
# The target image's labels (R43SOCK-FU-5): LOCAL_PLANE is a local copy's sandbox-plane label ("" for none, unset
# for no local copy), REGISTRY_CONFIG the registry's config JSON (unset when it cannot be read).
if [[ "${1:-}" == "image" && "${2:-}" == "inspect" ]]; then
  [[ -n "${LOCAL_PLANE+x}" ]] || exit 1
  echo "${LOCAL_PLANE:-<no value>}"; exit 0
fi
if [[ "${1:-}" == "buildx" && "${2:-}" == "imagetools" ]]; then
  [[ -n "${REGISTRY_CONFIG+x}" ]] || exit 1
  echo "$REGISTRY_CONFIG"; exit 0
fi
exit 0
STUB
chmod +x "$STUB_BIN/docker"
export PATH="$STUB_BIN:$PATH"
export MANIFEST_LOG="$TMP_ROOT/manifest.log"; : >"$MANIFEST_LOG"

out="$(bash "$RB/rollback.sh" --list 2>&1)"
check "--list reports the running tag" "$out" "currently running: 0.7.0"

# No history beyond the current tag: refuse rather than guess.
out="$(bash "$RB/rollback.sh" 2>&1)"; rc=$?
check "refuses with no previous tag recorded" "$out" "no previous tag recorded"
if [[ $rc -ne 0 ]]; then pass "exits non-zero when it cannot resolve a target"; else fail "exits non-zero when it cannot resolve a target"; fi

# With history, the default target is the entry before the current one.
printf '2026-01-01T00:00:00Z 0.6.0\n2026-02-01T00:00:00Z 0.7.0\n' >"$RB/.pipeshub-image-history"
out="$(bash "$RB/rollback.sh" --dry-run 2>&1)"
check "defaults to the previously recorded tag" "$out" "target  : 0.6.0"

out="$(bash "$RB/rollback.sh" --dry-run 0.5.0 2>&1)"
check "an explicit tag overrides history" "$out" "target  : 0.5.0"

out="$(bash "$RB/rollback.sh" 0.7.0 2>&1)"
check "refuses to roll back to the running tag" "$out" "nothing to roll back to"

out="$(bash "$RB/rollback.sh" --dry-run 0.6.0 2>&1)"
check "warns that data is not rolled back" "$out" "Rolling back changes the code, not the data"
check "verifies the target image before acting" "$(cat "$MANIFEST_LOG")" "pipeshubai/pipeshub-ai:0.6.0"

# A .env pinning SANDBOX_DOCKER_IMAGE (local builds do) must be honoured and
# retagged to the target — validating the default image while the deployment
# starts a pinned one checks something nobody will run.
: >"$MANIFEST_LOG"
printf 'IMAGE_TAG=0.7.0\nAPP_PORT=3000\nDATA_STORE=neo4j\nSANDBOX_DOCKER_IMAGE=myreg.example/custom-sandbox:0.7.0\n' >"$RB/.env"
out="$(bash "$RB/rollback.sh" --dry-run 0.6.0 2>&1)"
check "honours a pinned SANDBOX_DOCKER_IMAGE" "$(cat "$MANIFEST_LOG")" "myreg.example/custom-sandbox:0.6.0"
check_not "does not check the default sandbox image when one is pinned" "$(cat "$MANIFEST_LOG")" "pipeshubai/pipeshub-sandbox:0.6.0"
printf 'IMAGE_TAG=0.7.0\nAPP_PORT=3000\nDATA_STORE=neo4j\n' >"$RB/.env"

# A tag that is not published must be refused before .env is touched.
env_before_missing="$(cat "$RB/.env")"
out="$(MANIFEST_OK=0 bash "$RB/rollback.sh" 0.6.0 2>&1)"; rc=$?
check "refuses a tag that is not in the registry" "$out" "not available in the registry"
if [[ $rc -ne 0 ]]; then pass "exits non-zero on a missing target image"; else fail "exits non-zero on a missing target image"; fi
if [[ "$(cat "$RB/.env")" == "$env_before_missing" ]]; then
  pass "leaves .env untouched when the target image is missing"
else
  fail "leaves .env untouched when the target image is missing"
fi

before="$(cat "$RB/.env")"
bash "$RB/rollback.sh" --dry-run 0.6.0 >/dev/null 2>&1
if [[ "$before" == "$(cat "$RB/.env")" ]]; then pass "--dry-run leaves .env untouched"; else fail "--dry-run leaves .env untouched"; fi

out="$(bash "$RB/rollback.sh" --bogus 2>&1)"
check "rejects an unknown option" "$out" "unknown option"

echo
echo "== rollback: code execution across the R43-SOCK sandbox plane (R43SOCK-FU-5) =="
plane_label="ai.pipeshub.sandbox-plane.version"
caps_dockerfile="$(grep -oE '^LABEL ai\.pipeshub\.capabilities="[^"]*"' "$ROOT/Dockerfile" | cut -d'"' -f2)"
caps_installer="$(grep -oE '^APP_IMAGE_CAPABILITIES_ALL="[^"]*"' "$COMPOSE_DIR/install.sh" | cut -d'"' -f2)"
check "install.sh's image capabilities are the Dockerfile's label" "${caps_installer:-none}" "${caps_dockerfile:-missing}"
out="$(LOCAL_PLANE=2 bash "$RB/rollback.sh" --dry-run 0.6.0 2>&1)"
check_not "no warning when the target speaks this sandbox plane" "$out" "code runs stop"
out="$(LOCAL_PLANE=1 bash "$RB/rollback.sh" --dry-run 0.6.0 2>&1)"
check "warns when the target is older than this sandbox plane" "$out" "0.6.0 is older than the release that put the sandbox"
check "says code execution stops and the app keeps working" "$out" "the app, chat and search keep"
check "says how to keep code execution" "$out" "git checkout v0.6.0 -- deployment/docker-compose"
out="$(LOCAL_PLANE=1 bash "$RB/rollback.sh" --dry-run 0.6.0-slim 2>&1)"
check "a slim image comes from the same release tag" "$out" "git checkout v0.6.0 -- deployment/docker-compose"
out="$(LOCAL_PLANE= bash "$RB/rollback.sh" --dry-run 0.6.0 2>&1)"
check "an image with no label is older" "$out" "0.6.0 is older than the release"
out="$(REGISTRY_CONFIG='{"config":{"Labels":{"'"$plane_label"'": "2"}}}' bash "$RB/rollback.sh" --dry-run 0.6.0 2>&1)"
check_not "reads the label from the registry without pulling" "$out" "code runs stop"
out="$(REGISTRY_CONFIG='{"linux/amd64":{"config":{"Labels":{"org.opencontainers.image.version":"0.6.0"}}}}' \
  bash "$RB/rollback.sh" --dry-run 0.6.0 2>&1)"
check "a registry image without the label is older" "$out" "0.6.0 is older than the release"
out="$(bash "$RB/rollback.sh" --dry-run 0.6.0 2>&1)"
check "says so when it cannot read the target's labels" "$out" "Could not read the labels of pipeshubai/pipeshub-ai:0.6.0"
check "and still says how to keep code execution" "$out" "./install.sh --yes --upgrade"
if [[ "$before" == "$(cat "$RB/.env")" ]]; then pass "the warning leaves .env untouched"; else fail "the warning leaves .env untouched"; fi
# At a terminal it asks first; no is no rollback and no change. (script(1) gives the run a terminal.)
if command -v script >/dev/null 2>&1; then
  out="$(printf 'n\n' | LOCAL_PLANE=1 PATH="$PATH" python3 "$SCRIPT_DIR/in_terminal.py" bash "$RB/rollback.sh" 0.6.0 2>&1)"
  check "asks at a terminal and stops on no" "$out" "not rolled back. To keep code execution"
  if [[ "$before" == "$(cat "$RB/.env")" ]]; then pass "a no leaves .env untouched"; else fail "a no leaves .env untouched"; fi
  out="$(printf 'y\n' | LOCAL_PLANE=1 PATH="$PATH" python3 "$SCRIPT_DIR/in_terminal.py" bash "$RB/rollback.sh" 0.6.0 2>&1)"
  check "rolls back on yes" "$out" "rolled back to 0.6.0"
  printf 'IMAGE_TAG=0.7.0\nAPP_PORT=3000\nDATA_STORE=neo4j\n' >"$RB/.env"
  printf '2026-01-01T00:00:00Z 0.6.0\n2026-02-01T00:00:00Z 0.7.0\n' >"$RB/.pipeshub-image-history"
fi
dockerfile_plane="$(sed -nE 's/^LABEL ai\.pipeshub\.sandbox-plane\.version="([0-9]+)"$/\1/p' "$ROOT/Dockerfile")"
rollback_plane="$(sed -nE 's/^SANDBOX_PLANE_VERSION=([0-9]+)$/\1/p' "$ROLLBACK")"
if [[ -n "$dockerfile_plane" && "$dockerfile_plane" == "$rollback_plane" ]]; then
  pass "the image's sandbox-plane label is the one rollback.sh expects ($dockerfile_plane)"
else
  fail "the image's sandbox-plane label ($dockerfile_plane) is the one rollback.sh expects ($rollback_plane)"
fi

# The older version never becomes healthy: the installer says so only when it is asked to (PIPESHUB_REQUIRE_HEALTHY).
cp "$RB/install.sh" "$TMP_ROOT/stub-install.sh"
cat >"$RB/install.sh" <<'STUB'
#!/usr/bin/env bash
tag="$(sed -n 's/^IMAGE_TAG=//p' "$(dirname "$0")/.env")"
echo "$tag $* healthy=${PIPESHUB_REQUIRE_HEALTHY:-}" >>"$INSTALL_LOG"
case " $UNHEALTHY " in *" $tag "*) [[ "${PIPESHUB_REQUIRE_HEALTHY:-}" != 1 ]] ;; esac
STUB
export INSTALL_LOG="$TMP_ROOT/install.log"
rollback_with() { # rollback_with <tags that never become healthy>
  printf 'IMAGE_TAG=0.7.0\nAPP_PORT=3000\nDATA_STORE=neo4j\n' >"$RB/.env"
  printf '2026-01-01T00:00:00Z 0.6.0\n' >"$RB/.pipeshub-image-history"; : >"$INSTALL_LOG"
  out="$(UNHEALTHY="$1" LOCAL_PLANE=2 bash "$RB/rollback.sh" 0.6.0 </dev/null 2>&1)"; rc=$?
}
rollback_with "0.6.0"
if [[ $rc -ne 0 ]]; then pass "a rollback that never becomes healthy exits non-zero"; else fail "a rollback that never becomes healthy exits non-zero"; fi
check "and says plainly that it failed" "$out" "rollback to 0.6.0 FAILED. PipesHub runs 0.7.0 again"
check_not "and never that it rolled back" "$out" "rolled back to"
check "and puts .env back" "$(cat "$RB/.env")" "IMAGE_TAG=0.7.0"
check "and starts the earlier version again from the image it has" "$(sed -n 2p "$INSTALL_LOG")" "0.7.0 --yes --upgrade --no-pull healthy=1"
check_not "and does not record the version that never ran" "$(sed 1d "$RB/.pipeshub-image-history")" " 0.6.0"
rollback_with "0.6.0 0.7.0"
if [[ $rc -ne 0 ]]; then pass "and exits non-zero when neither version starts"; else fail "and exits non-zero when neither version starts"; fi
check "saying that both failed" "$out" "and 0.7.0 did not become healthy again either"
rollback_with ""
if [[ $rc -eq 0 ]]; then pass "a healthy rollback exits 0"; else fail "a healthy rollback exits 0"; fi
check "and says so" "$out" "rolled back to 0.6.0"
check "and starts nothing twice" "[$(wc -l <"$INSTALL_LOG" | tr -d ' ')]" "[1]"
cp "$TMP_ROOT/stub-install.sh" "$RB/install.sh"

rm -f "$RB/.env"
out="$(bash "$RB/rollback.sh" 0.6.0 2>&1)"
check "refuses outside a deployment directory" "$out" "is this a PipesHub deployment directory?"

echo
echo "== upgrade_seed: KB list parsing =="
seed_parse() { # seed_parse <json> -> newline-separated names
  python3 - "$SEED" "$1" <<'PY'
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("seed", sys.argv[1])
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
payload = json.loads(sys.argv[2])
# Stub only the transport, so the real list_kbs unwrapping is what runs.
mod.call = lambda *a, **k: (200, payload, {})
print("\n".join(sorted(mod.kb_name(e) for e in mod.list_kbs("http://stub", "token"))))
PY
}
out="$(seed_parse '[{"kbName":"alpha"},{"kbName":"beta"}]')"
check "parses a bare list" "$out" "alpha"
out="$(seed_parse '{"knowledgeBases":[{"kbName":"alpha"}]}')"
check "parses {knowledgeBases:[...]}" "$out" "alpha"
out="$(seed_parse '{"data":[{"name":"alpha"}]}')"
check "parses {data:[...]} with a name field" "$out" "alpha"
out="$(seed_parse '{"data":{"knowledgeBases":[{"title":"alpha"}]}}')"
check "parses a nested data.knowledgeBases" "$out" "alpha"
out="$(seed_parse '{"unexpected":true}')"
check_not "yields nothing for an unrecognised shape" "$out" "alpha"

echo
echo "== health_probe: reporting and exit status =="
PROBE="$COMPOSE_DIR/tests/health_probe.sh"

out="$(bash "$PROBE" 2>&1)"; rc=$?
check "refuses without PROBE_URL" "$out" "PROBE_URL is not set"
if [[ $rc -eq 2 ]]; then pass "exits 2 on a configuration error"; else fail "exits 2 on a configuration error (got $rc)"; fi

# A port nothing listens on: must fail, and must say so rather than hanging.
# A port nothing listens on: the kernel hands out a free one, which is released at once.
DEAD_PORT="$(python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
out="$(PROBE_URL=http://127.0.0.1:${DEAD_PORT} PROBE_RETRIES=1 PROBE_TIMEOUT=3 bash "$PROBE" 2>&1)"; rc=$?
check "reports an unreachable deployment" "$out" "unreachable"
check_not "does not emit a doubled status code" "$out" "000000"
if [[ $rc -eq 1 ]]; then pass "exits 1 when the deployment is down"; else fail "exits 1 when the deployment is down (got $rc)"; fi

# A stub server lets the healthy and degraded paths be tested without a stack.
PROBE_DIR="$TMP_ROOT/probe"; mkdir -p "$PROBE_DIR"
# A tiny routing stub, since python -m http.server cannot serve two paths with
# different bodies. It lets the healthy and degraded branches be tested without
# standing up a real deployment.
cat >"$PROBE_DIR/stub.py" <<'PY'
import http.server, os, sys, threading
root, port = sys.argv[1], int(sys.argv[2])
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        if self.path.startswith("/api/v1/health/services"):
            body = open(os.path.join(root, "health.json"), "rb").read()
            ctype = "application/json"
        elif self.path == "/":
            body, ctype = b"<html>ok</html>", "text/html"
        else:
            self.send_response(404); self.end_headers(); return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
srv = http.server.HTTPServer(("127.0.0.1", port), H)   # port 0: the kernel picks a free one
with open(os.path.join(root, "port"), "w") as f:       # the shell reads it once the socket is listening
    f.write(str(srv.server_port))
srv.serve_forever()
PY

printf '%s' '{"services":{"query":"healthy","connector":"healthy","indexing":"healthy","docling":"healthy","embedding":"unhealthy"}}' >"$PROBE_DIR/health.json"
rm -f "$PROBE_DIR/port"
python3 "$PROBE_DIR/stub.py" "$PROBE_DIR" 0 &
STUB_PID=$!
for _ in $(seq 1 50); do [[ -s "$PROBE_DIR/port" ]] && break; sleep 0.1; done
STUB_PORT="$(cat "$PROBE_DIR/port")"
for _ in $(seq 1 30); do
  curl -sf --max-time 1 "http://127.0.0.1:${STUB_PORT}/" >/dev/null 2>&1 && break
  sleep 0.2
done

out="$(PROBE_URL=http://127.0.0.1:${STUB_PORT} PROBE_RETRIES=1 bash "$PROBE" 2>&1)"; rc=$?
check "passes when the core services are healthy" "$out" "PASS  deployment is serving"
if [[ $rc -eq 0 ]]; then pass "exits 0 when healthy"; else fail "exits 0 when healthy (got $rc)"; fi
check_not "does not require embedding to be healthy" "$out" "FAIL"

printf '%s' '{"services":{"query":"healthy","connector":"unhealthy","indexing":"healthy","docling":"healthy"}}' >"$PROBE_DIR/health.json"
out="$(PROBE_URL=http://127.0.0.1:${STUB_PORT} PROBE_RETRIES=1 bash "$PROBE" 2>&1)"; rc=$?
check "names the unhealthy service" "$out" "connector='unhealthy'"
if [[ $rc -eq 1 ]]; then pass "exits 1 when a core service is down"; else fail "exits 1 when a core service is down (got $rc)"; fi
check "still reports the front door separately" "$out" "front door: HTTP 200"

out="$(PROBE_URL=http://127.0.0.1:${STUB_PORT} PROBE_RETRIES=1 PROBE_SERVICES=query bash "$PROBE" 2>&1)"
check "PROBE_SERVICES narrows what must be healthy" "$out" "PASS  deployment is serving"

kill "$STUB_PID" 2>/dev/null; wait "$STUB_PID" 2>/dev/null

echo
echo "== connector_coverage: test discovery =="

# Both naming conventions must count. `any(a or b)` on two globs silently
# ignores b, because a glob returns a generator and a generator is always truthy.
COV_DIR="$TMP_ROOT/cov"; mkdir -p "$COV_DIR"
for pair in "suffix_style:thing_integration_test.py" "prefix_style:test_thing.py" "helpers_only:thing_test_utils.py" "empty:"; do
  d="$COV_DIR/${pair%%:*}"; f="${pair#*:}"
  mkdir -p "$d"; [[ -n "$f" ]] && : >"$d/$f"
done

cov_out="$(python3 - "$SCRIPTS/connector_coverage.py" "$COV_DIR" <<'PY'
import importlib.util, pathlib, sys
spec = importlib.util.spec_from_file_location("cov", sys.argv[1])
cov = importlib.util.module_from_spec(spec); spec.loader.exec_module(cov)
cov.INTEGRATION = pathlib.Path(sys.argv[2])
found = cov.tested_connectors()
print("SUFFIX_FOUND" if "suffix_style" in found else "SUFFIX_MISSING")
print("PREFIX_FOUND" if "prefix_style" in found else "PREFIX_MISSING")
print("HELPERS_EXCLUDED" if "helpers_only" not in found else "HELPERS_COUNTED")
print("EMPTY_EXCLUDED" if "empty" not in found else "EMPTY_COUNTED")
PY
)"
check "counts foo_integration_test.py" "$cov_out" "SUFFIX_FOUND"
check "counts test_foo.py" "$cov_out" "PREFIX_FOUND"
check "does not count a bare _test_utils helper" "$cov_out" "HELPERS_EXCLUDED"
check "does not count an empty directory" "$cov_out" "EMPTY_EXCLUDED"

# --check must fail loudly on a connector that is not in the baseline.
cov_check="$(cd "$ROOT" && python3 scripts/connector_coverage.py --check 2>&1)"; cov_rc=$?
if [[ $cov_rc -eq 0 ]]; then pass "--check passes against the committed baseline"; else fail "--check passes against the committed baseline (got $cov_rc: $cov_check)"; fi

BASE_TMP="$TMP_ROOT/baseline.json"
printf '%s' '{"uncovered_connectors": []}' >"$BASE_TMP"
cov_check="$(cd "$ROOT" && python3 - <<PY 2>&1
import importlib.util, pathlib, sys
spec = importlib.util.spec_from_file_location("cov", "scripts/connector_coverage.py")
cov = importlib.util.module_from_spec(spec); spec.loader.exec_module(cov)
cov.BASELINE = pathlib.Path("$BASE_TMP")
sys.exit(cov.check(cov.build_report()))
PY
)"; cov_rc=$?
check "--check reports connectors missing from the baseline" "$cov_check" "no integration test"
if [[ $cov_rc -ne 0 ]]; then pass "--check exits non-zero on a new gap"; else fail "--check exits non-zero on a new gap"; fi

echo
echo "== install variants: deploy type and graph database choices =="
# docker is the stub from the rollback section, so these stop at input checks.
SMOKE="$SCRIPT_DIR/published_hub_smoke.sh"
if bash -n "$SMOKE" 2>/dev/null; then pass "published_hub_smoke.sh parses"; else fail "published_hub_smoke.sh parses"; fi

# The smoke stands in for the root install.sh, which downloads beside docker-compose.yml only what its own ``compose_download_files`` names. The smoke
# stages exactly that set, read from install.sh, so a file the compose file needs that install.sh does not download is missing in the smoke as in a real
# install (and fails it). Run the smoke's staging step against a temporary directory.
ROOT_INSTALLER="$COMPOSE_DIR/../../install.sh"
STAGE_FN="$(sed -n '/^stage_install_downloads() {/,/^}/p' "$SMOKE")"
stage() { bash -c "$STAGE_FN; stage_install_downloads '$ROOT_INSTALLER' '$1' '$2' '$3'" 2>&1; }
listed() { bash -c "$(sed -n '/^compose_download_files() {/,/^}/p;/^store_override_files() {/,/^}/p' "$ROOT_INSTALLER"); { compose_download_files '$1'; store_override_files '$COMPOSE_DIR/install.sh'; } | sort"; }

STAGE_WORK="$(mktemp -d)"
if [[ -n "$STAGE_FN" ]] && stage "$COMPOSE_DIR" "$COMPOSE_DIR/docker-compose.yml" "$STAGE_WORK" >/dev/null; then
  staged="$(cd "$STAGE_WORK" && find . -type f | sed 's|^\./||' | sort)"
  want="$(listed "$COMPOSE_DIR/docker-compose.yml")"
  if [[ -n "$want" && "$staged" == "$want" ]]; then pass "the smoke stages exactly what install.sh downloads ($(echo "$want" | wc -l) file(s))"; else fail "the smoke stages exactly what install.sh downloads (staged: $(echo $staged), install.sh: $(echo $want))"; fi
else
  fail "the smoke stages exactly what install.sh downloads (the staging step is missing or failed)"
fi
# a bind-mounted file the compose file names that install.sh does not download is not staged: the smoke sees what a real install sees
EXTRA_SRC="$(mktemp -d)"; mkdir -p "$EXTRA_SRC/seccomp" "$EXTRA_SRC/x"; : > "$EXTRA_SRC/seccomp/p.json"; : > "$EXTRA_SRC/x/y.conf"
printf 'services:\n  a:\n    security_opt:\n      - seccomp=./seccomp/p.json\n    volumes:\n      - ./x/y.conf:/etc/y.conf:ro\n' > "$EXTRA_SRC/compose.yml"
EXTRA_WORK="$(mktemp -d)"
stage "$EXTRA_SRC" "$EXTRA_SRC/compose.yml" "$EXTRA_WORK" >/dev/null
if [[ -e "$EXTRA_WORK/seccomp/p.json" && ! -e "$EXTRA_WORK/x/y.conf" ]]; then pass "a bind mount install.sh does not download is not staged by the smoke"; else fail "a bind mount install.sh does not download is not staged by the smoke"; fi
# a file install.sh does download that is missing beside the compose file stops the smoke with a clear message
rm "$EXTRA_SRC/seccomp/p.json"
out="$(stage "$EXTRA_SRC" "$EXTRA_SRC/compose.yml" "$EXTRA_WORK" || true)"
check "the smoke refuses a downloaded file that is not beside the compose file" "$out" "which is not beside the compose file"
# a path that leaves the install directory is refused
printf 'services:\n  a:\n    security_opt:\n      - seccomp=./../outside.json\n' > "$EXTRA_SRC/escape.yml"
out="$(stage "$EXTRA_SRC" "$EXTRA_SRC/escape.yml" "$EXTRA_WORK" || true)"
check "the smoke refuses a path that leaves the install directory" "$out" "leaves the install directory"
rm -rf "$STAGE_WORK" "$EXTRA_SRC" "$EXTRA_WORK"

out="$(PIPESHUB_DEPLOY_TYPE=medium bash "$SMOKE" 2>&1)"
check "first-run smoke rejects an unknown deploy type" "$out" "must be slim, full or eval"

out="$(PIPESHUB_DEPLOY_TYPE=eval PIPESHUB_GRAPH_DB=mysql bash "$SMOKE" 2>&1)"
check "first-run smoke rejects an unknown graph database" "$out" "must be neo4j or arango"

out="$(PIPESHUB_DEPLOY_TYPE=eval PIPESHUB_GRAPH_DB=arango bash "$SMOKE" 2>&1)"
check "first-run smoke refuses eval with ArangoDB, which eval never runs" "$out" "eval installs always use Neo4j"

out="$(PIPESHUB_GRAPH_DB=mysql PIPESHUB_BASE_VERSION=1 PIPESHUB_TARGET_VERSION=2 bash "$UPGRADE" 2>&1)"
check "upgrade smoke rejects an unknown graph database" "$out" "must be neo4j or arango"

echo
echo "== footprint (S1): budget check and process attribution =="
FOOT="$SCRIPT_DIR/footprint.py"
if bash -n "$SCRIPT_DIR/footprint.sh" 2>/dev/null; then pass "footprint.sh parses"; else fail "footprint.sh parses"; fi
out="$(PIPESHUB_DEPLOY_TYPE=medium bash "$SCRIPT_DIR/footprint.sh" 2>&1)"
check "footprint rejects an unknown deploy type" "$out" "must be eval, slim or full"

make_footprint() { # make_footprint <path> <app MiB> <mongo MiB>
  cat >"$1" <<JSON
{"label": "eval-test", "containers_mb": {"pipeshub-ai": $2, "mongodb": $3, "redis": 20},
 "app_processes": {"query": {"rss_mb": 900, "pss_mb": 700, "processes": 2},
                   "harness-worker": {"rss_mb": 500, "pss_mb": 400, "processes": 1}}}
JSON
}
make_footprint "$TMP_ROOT/fp-ok.json" 4000 1000
out="$(python3 "$FOOT" check "$TMP_ROOT/fp-ok.json" 2>&1)"; rc=$?
if [[ $rc -eq 0 ]]; then pass "footprint check passes within the eval budget"; else fail "footprint check passes within the eval budget ($out)"; fi
make_footprint "$TMP_ROOT/fp-app.json" 4700 500
out="$(python3 "$FOOT" check "$TMP_ROOT/fp-app.json" 2>&1)"; rc=$?
if [[ $rc -eq 1 ]]; then pass "footprint check fails when the app is over 4.5 GB"; else fail "footprint check fails when the app is over 4.5 GB"; fi
check "footprint names the app budget" "$out" "app container"
make_footprint "$TMP_ROOT/fp-total.json" 4000 3800
out="$(python3 "$FOOT" check "$TMP_ROOT/fp-total.json" 2>&1)"; rc=$?
if [[ $rc -eq 1 ]]; then pass "footprint check fails when the total is over 7.5 GB"; else fail "footprint check fails when the total is over 7.5 GB"; fi
out="$(python3 "$FOOT" render "$TMP_ROOT/fp-ok.json" 2>&1)"
check "footprint table lists the harness worker" "$out" "| \`harness-worker\` | 400 / 500 |"
out="$(python3 - "$FOOT" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("fp", sys.argv[1])
fp = importlib.util.module_from_spec(spec); spec.loader.exec_module(fp)
rows = fp.parse_proc_listing(
    "1\t0\t4000\t-\t/bin/bash /app/process_monitor.sh\n"
    "10\t1\t200000\t150000\tpython -m app.query_main\n"
    "11\t10\t100000\t50000\t/usr/bin/python3 -c from multiprocessing import spawn\n"
    "12\t1\t300000\t300000\tpython -m app.harness_main\n")
g = fp.group_processes(rows)
print(g["query"]["processes"], round(g["query"]["pss_mb"]), round(g["harness-worker"]["pss_mb"]))
print(round(fp.parse_size_mb("1.5GiB")), round(fp.parse_size_mb("512MiB")))
PY
)"
check "footprint charges a worker child to its service" "$out" "2 195 293"
check "footprint parses docker stats sizes" "$out" "1536 512"

echo
P="$(wc -l <"$PASS_FILE" | tr -d ' ')"; F="$(wc -l <"$FAIL_FILE" | tr -d ' ')"
echo "Results: ${P} passed, ${F} failed"
[[ "$F" -eq 0 ]] || { echo; echo "Failed:"; sed 's/^/  - /' "$FAIL_FILE"; exit 1; }

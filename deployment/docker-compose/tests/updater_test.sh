#!/usr/bin/env bash
# ==============================================================================
# Tests for scripts/pipeshub-updater.sh, the one-click upgrade's host helper.
# Pure bash: docker, curl, launchctl and install.sh are stubs; no network.
#
# Run: bash deployment/docker-compose/tests/updater_test.sh
# ==============================================================================
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HELPER="$(cd "$SCRIPT_DIR/.." && pwd)/scripts/pipeshub-updater.sh"
TMP_ROOT="$(mktemp -d)"
trap 'rm -rf "$TMP_ROOT"' EXIT
PASS=0
FAIL=0
pass() { PASS=$((PASS + 1)); echo "  ok   $1"; }
fail() { FAIL=$((FAIL + 1)); echo "  FAIL $1"; }
check() { # args: name haystack needle
  case "$2" in *"$3"*) pass "$1" ;; *) fail "$1 (wanted: $3; got: $2)" ;; esac
}
refute() { # args: name haystack needle
  case "$2" in *"$3"*) fail "$1 (did not want: $3)" ;; *) pass "$1" ;; esac
}

# A fresh install folder with the helper, a stub installer and stub docker/curl on PATH.
# FAKE_RUNNING: the running image's version label. FAKE_RELEASE: GitHub's answer (empty: 404).
# FAKE_INSTALL_EXIT: the stub installer's exit code.
setup() { # args: IMAGE_TAG
  WORK="$(mktemp -d "$TMP_ROOT/install.XXXXXX")"
  mkdir -p "$WORK/scripts" "$WORK/updates/inbox" "$WORK/updates/outbox" "$WORK/bin"
  cp "$HELPER" "$WORK/scripts/"
  printf 'IMAGE_TAG=%s\n' "$1" >"$WORK/.env"
  cat >"$WORK/install.sh" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >>"$(dirname "$0")/install.args"
printf 'run=%s\n' "${PIPESHUB_UPDATER_RUN:-}" >>"$(dirname "$0")/install.args"
exit "${FAKE_INSTALL_EXIT:-0}"
EOF
  chmod +x "$WORK/install.sh"
  cat >"$WORK/bin/docker" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >>"$FAKE_LOG"
[[ "$1 $2" == "image inspect" ]] && printf '%s\n' "${FAKE_RUNNING:-}"
EOF
  cat >"$WORK/bin/curl" <<'EOF'
#!/usr/bin/env bash
printf 'curl %s\n' "$*" >>"$FAKE_LOG"
[[ -n "${FAKE_RELEASE:-}" ]] || exit 22
printf '%s' "$FAKE_RELEASE"
EOF
  chmod +x "$WORK/bin/docker" "$WORK/bin/curl"
  export FAKE_LOG="$WORK/fake.log" FAKE_RUNNING=1.3.0 FAKE_INSTALL_EXIT=0 PIPESHUB_UPDATER_SETTLE_SECS=0
  export FAKE_RELEASE='{"tag_name": "v1.4.0", "draft": false, "prerelease": false}'
  : >"$FAKE_LOG"
}
run() { PATH="$WORK/bin:$PATH" timeout 20 bash "$WORK/scripts/pipeshub-updater.sh" "$@" 2>&1; }
status() { cat "$WORK/updates/outbox/status.json" 2>/dev/null || true; }
args() { cat "$WORK/install.args" 2>/dev/null || true; }

echo "== a request for a newer published release runs the upgrade"
setup slim
printf '1.4.0\n' >"$WORK/updates/inbox/request"
run >/dev/null
check "a slim install upgrades to the slim tag, without prompts" "$(args)" "--upgrade --version 1.4.0-slim --yes"
check "and tells the installer it was started by this helper" "$(args)" "run=1"
check "it reports success" "$(status)" '"state":"succeeded","version":"1.4.0","reason":""'
check "rollback.sh can go back to the release that ran" "$(cat "$WORK/.pipeshub-image-history")" " 1.3.0-slim"
[[ ! -e "$WORK/updates/inbox/request" ]] && pass "the request is gone" || fail "the request is gone"
[[ ! -e "$WORK/.pipeshub-upgrade.lock" ]] && pass "the lock is released" || fail "the lock is released"
check "it asked GitHub about exactly that release" "$(cat "$FAKE_LOG")" "releases/tags/v1.4.0"

echo "== a full install keeps the full image"
setup latest
printf '1.4.0' >"$WORK/updates/inbox/request"
run >/dev/null
check "the plain release tag" "$(args)" "--upgrade --version 1.4.0 --yes"
check "history records the release, not the rolling tag" "$(cat "$WORK/.pipeshub-image-history")" " 1.3.0"

echo "== refusals: nothing is installed"
for case in "1.2.0|not-newer" "1.3.0|not-newer" "1.4.0; rm -rf /|not-a-release" "latest|not-a-release" "v1.4.0|not-a-release"; do
  setup slim
  printf '%s\n' "${case%%|*}" >"$WORK/updates/inbox/request"
  run >/dev/null
  check "\"${case%%|*}\" is refused as ${case##*|}" "$(status)" "\"state\":\"refused\""
  check "with that reason" "$(status)" "\"reason\":\"${case##*|}\""
  [[ -z "$(args)" ]] && pass "and the installer never ran" || fail "and the installer never ran"
done
setup slim
printf '1.4.0; rm -rf /\n' >"$WORK/updates/inbox/request"
run >/dev/null
refute "a refused request's text is never written back" "$(status)" "rm -rf"

setup slim
export FAKE_RELEASE=""
printf '1.4.0\n' >"$WORK/updates/inbox/request"
run >/dev/null
check "a release GitHub does not have is refused" "$(status)" '"reason":"not-published"'
setup slim
export FAKE_RELEASE='{"tag_name": "v1.4.0", "draft": false, "prerelease": true}'
printf '1.4.0\n' >"$WORK/updates/inbox/request"
run >/dev/null
check "so is a pre-release" "$(status)" '"reason":"not-published"'
setup slim
export FAKE_RUNNING=""
printf '1.4.0\n' >"$WORK/updates/inbox/request"
run >/dev/null
check "a local build (no version label) is never upgraded" "$(status)" '"reason":"unknown-current"'

echo "== the app cannot point the helper at other files"
setup slim
printf 'secret-1.4.0\n' >"$TMP_ROOT/secret"
ln -s "$TMP_ROOT/secret" "$WORK/updates/inbox/request"
run >/dev/null
check "a link is not followed" "$(status)" '"reason":"not-a-release"'
[[ -f "$TMP_ROOT/secret" && ! -e "$WORK/updates/inbox/request" ]] && pass "the link is removed and its target kept" \
  || fail "the link is removed and its target kept"
setup slim
mkfifo "$WORK/updates/inbox/request"
out="$(run)"; rc=$?
[[ $rc -eq 0 ]] && pass "a pipe in place of the request does not hang the helper" || fail "a pipe does not hang the helper (rc $rc: $out)"
setup slim
: >"$WORK/updates/inbox/.leftover"
run >/dev/null
[[ -z "$(ls -A "$WORK/updates/inbox")" ]] && pass "anything else in the inbox is cleared (launchd reruns while it is not empty)" \
  || fail "anything else in the inbox is cleared"
[[ -z "$(status)" ]] && pass "and with no request nothing is reported" || fail "and with no request nothing is reported"

echo "== one upgrade at a time"
started() { ps -o lstart= -p "$1" | tr -s ' '; }
setup slim
mkdir "$WORK/.pipeshub-upgrade.lock"
printf '%s\n%s\n' "$$" "$(started $$)" >"$WORK/.pipeshub-upgrade.lock/owner"
printf '{"state":"running","version":"1.4.0"}\n' >"$WORK/updates/outbox/status.json"
printf '1.4.0\n' >"$WORK/updates/inbox/request"
run >/dev/null
[[ -z "$(args)" ]] && pass "a second request while one runs does nothing" || fail "a second request while one runs does nothing"
check "and leaves the running report alone" "$(status)" '"state":"running"'
[[ -f "$WORK/updates/inbox/request" ]] && pass "the request waits in the inbox for the next run" \
  || fail "the request waits in the inbox for the next run"
setup slim
mkdir "$WORK/.pipeshub-upgrade.lock"
printf '999999999\nMon Jan  1 00:00:00 2024\n' >"$WORK/.pipeshub-upgrade.lock/owner"
printf '1.4.0\n' >"$WORK/updates/inbox/request"
run >/dev/null
check "a lock left by a process that is gone is taken over" "$(args)" "--version 1.4.0-slim"
setup slim
mkdir "$WORK/.pipeshub-upgrade.lock"
printf '%s\nMon Jan  1 00:00:00 2024\n' "$$" >"$WORK/.pipeshub-upgrade.lock/owner"
printf '1.4.0\n' >"$WORK/updates/inbox/request"
run >/dev/null
check "so is one whose pid now belongs to a process started later (a reboot)" "$(args)" "--version 1.4.0-slim"

echo "== a failed upgrade is reported, not rolled back"
setup slim
export FAKE_INSTALL_EXIT=1
printf '1.4.0\n' >"$WORK/updates/inbox/request"
run >/dev/null
check "failed, with the reason" "$(status)" '"state":"failed","version":"1.4.0","reason":"upgrade-failed"'
[[ "$(grep -c -- '--upgrade' "$WORK/install.args")" == 1 ]] && pass "the installer ran once: no automatic rollback" \
  || fail "the installer ran once: no automatic rollback"
check "the log names the upgrade" "$(cat "$WORK/.pipeshub-upgrade.log")" "upgrade 1.3.0 -> 1.4.0-slim"

echo "== setting up the watcher"
setup slim
cat >"$WORK/bin/launchctl" <<'EOF'
#!/usr/bin/env bash
printf 'launchctl %s\n' "$*" >>"$FAKE_LOG"
EOF
chmod +x "$WORK/bin/launchctl"
out="$(HOME="$TMP_ROOT/home" PIPESHUB_UPDATER_OS=Darwin PIPESHUB_LAUNCHD_DIR="$WORK/agents" run --install)"
plist="$(cat "$WORK"/agents/ai.pipeshub.updater.*.plist 2>/dev/null || true)"
check "macOS: a launchd agent watches the inbox" "$plist" "<key>QueueDirectories</key><array><string>$WORK/updates/inbox</string></array>"
check "and runs this helper" "$plist" "<string>/bin/bash</string><string>$WORK/scripts/pipeshub-updater.sh</string>"
check "it is loaded for the user" "$(cat "$FAKE_LOG")" "launchctl bootstrap gui/"
check "the app is told one-click upgrades work" "$(cat "$WORK/updates/outbox/helper.json")" '{"protocol":1}'
check "and the operator is told" "$out" "One-click upgrades are set up"
: >"$FAKE_LOG"
HOME="$TMP_ROOT/home" PIPESHUB_UPDATER_OS=Darwin PIPESHUB_LAUNCHD_DIR="$WORK/agents" PIPESHUB_UPDATER_RUN=1 run --install >/dev/null
refute "an upgrade the watcher started never reloads it (that would stop the upgrade)" "$(cat "$FAKE_LOG")" "bootout"
HOME="$TMP_ROOT/home" PIPESHUB_UPDATER_OS=Darwin PIPESHUB_LAUNCHD_DIR="$WORK/agents" run --remove >/dev/null
[[ -z "$(ls "$WORK/agents")" && ! -e "$WORK/updates/outbox/helper.json" ]] && pass "--remove takes the agent and the marker away" \
  || fail "--remove takes the agent and the marker away"

setup slim
out="$(HOME="$TMP_ROOT/home-docs" PIPESHUB_UPDATER_OS=Darwin PIPESHUB_LAUNCHD_DIR="$WORK/agents" bash -c '
  mkdir -p "$HOME/Documents/pipeshub" && cp -R "'"$WORK"'/." "$HOME/Documents/pipeshub/" &&
  PATH="'"$WORK"'/bin:$PATH" bash "$HOME/Documents/pipeshub/scripts/pipeshub-updater.sh" --install' 2>&1)"
check "macOS: an install under Documents is skipped, with the reason" "$out" "keeps background helpers out of Documents"

setup slim
out="$(PIPESHUB_UPDATER_OS=Linux PIPESHUB_SYSTEMD_RUNTIME="$TMP_ROOT/no-systemd" run --install)"
check "Linux without systemd is skipped, with the reason" "$out" "does not run systemd"
[[ ! -e "$WORK/updates/outbox/helper.json" ]] && pass "and the app keeps showing the command" || fail "and the app keeps showing the command"
if [[ "$(id -u)" != 0 ]]; then
  mkdir -p "$TMP_ROOT/systemd-run"
  out="$(PIPESHUB_UPDATER_OS=Linux PIPESHUB_SYSTEMD_RUNTIME="$TMP_ROOT/systemd-run" run --install)"
  check "Linux without root is skipped, with the reason" "$out" "needs root"
fi
out="$(PIPESHUB_UPDATER_OS=FreeBSD run --install)"
check "another system is skipped, with the reason" "$out" "FreeBSD is not supported yet"

echo "== the systemd units"
setup slim
units="$(cd "$WORK" && bash -c 'source scripts/pipeshub-updater.sh; systemd_units path; echo ---; systemd_units service')"
check "a path unit starts the helper when a request appears" "$units" "PathExists=$WORK/updates/inbox/request"
check "the service runs this helper once per request" "$units" "Type=oneshot"
check "as root, with HOME set (systemd sets it only for a named user; install.sh needs it)" "$units" "User=root"
check "with this helper" "$units" "ExecStart=/bin/bash $WORK/scripts/pipeshub-updater.sh"
check "and room for a slow image pull" "$units" "TimeoutStartSec=3h"

echo
echo "updater_test: $PASS passed, $FAIL failed"
[[ $FAIL -eq 0 ]]

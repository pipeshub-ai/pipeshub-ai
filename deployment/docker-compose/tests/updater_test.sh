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
# FAKE_RUNNING: the running app container's version label. FAKE_RELEASE: GitHub's answer (empty: 404).
# FAKE_INSTALL_EXIT: the stub installer's exit code. FAKE_STAYS: set, the installer leaves the old container
# running. FAKE_INSTALL_SLEEP: seconds the installer takes. FAKE_IMAGE: the image ref the container was started
# from. FAKE_UNLABELED: the new release's image has no version label (1: started from its release tag; rolling: from slim).
setup() { # args: IMAGE_TAG
  WORK="$(mktemp -d "$TMP_ROOT/install.XXXXXX")"
  mkdir -p "$WORK/scripts" "$WORK/updates/inbox" "$WORK/updates/outbox" "$WORK/bin"
  cp "$HELPER" "$WORK/scripts/"
  printf 'IMAGE_TAG=%s\n' "$1" >"$WORK/.env"
  cat >"$WORK/install.sh" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >>"$(dirname "$0")/install.args"
printf 'run=%s\n' "${PIPESHUB_UPDATER_RUN:-}" >>"$(dirname "$0")/install.args"
printf 'verify=%s\n' "${PIPESHUB_IMAGE_VERIFY:-}" >>"$(dirname "$0")/install.args"
if [[ -n "${FAKE_INSTALL_SLEEP:-}" ]]; then
  rm -f "$(dirname "$0")/updates/outbox/status.json"; sleep "$FAKE_INSTALL_SLEEP"
  cp "$(dirname "$0")/updates/outbox/status.json" "$(dirname "$0")/install.saw" 2>/dev/null
fi
if [[ -n "${FAKE_UNLABELED:-}" ]]; then
  : >"$(dirname "$0")/running.version"
  if [[ "$FAKE_UNLABELED" == rolling ]]; then tag=slim; else tag="$3"; fi
  printf 'pipeshubai/pipeshub-ai:%s@sha256:new\n' "$tag" >"$(dirname "$0")/running.image"
elif [[ -z "${FAKE_STAYS:-}" ]]; then printf '%s\n' "${3%-slim}" >"$(dirname "$0")/running.version"; fi
exit "${FAKE_INSTALL_EXIT:-0}"
EOF
  chmod +x "$WORK/install.sh"
  cat >"$WORK/bin/docker" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >>"$FAKE_LOG"
case "$*" in
  "ps -q --filter label=com.docker.compose.service=pipeshub-ai") printf 'other\nmine\n' ;;
  "inspect other "*working_dir*) printf '/somewhere/else\n' ;;
  "inspect mine "*working_dir*) printf '%s\n' "$FAKE_WORK" ;;
  "inspect mine "*image.version*)
    if [[ -f "$FAKE_WORK/running.version" ]]; then cat "$FAKE_WORK/running.version"; else printf '%s\n' "${FAKE_RUNNING:-}"; fi ;;
  "inspect mine "*Config.Image*)
    if [[ -f "$FAKE_WORK/running.image" ]]; then cat "$FAKE_WORK/running.image"; else printf '%s\n' "${FAKE_IMAGE:-}"; fi ;;
esac
EOF
  cat >"$WORK/bin/curl" <<'EOF'
#!/usr/bin/env bash
printf 'curl %s\n' "$*" >>"$FAKE_LOG"
[[ -n "${FAKE_RELEASE:-}" ]] || exit 22
printf '%s' "$FAKE_RELEASE"
EOF
  chmod +x "$WORK/bin/docker" "$WORK/bin/curl"
  export FAKE_LOG="$WORK/fake.log" FAKE_WORK="$WORK" FAKE_RUNNING=1.3.0 FAKE_INSTALL_EXIT=0 PIPESHUB_UPDATER_SETTLE_SECS=0
  unset FAKE_STAYS FAKE_INSTALL_SLEEP FAKE_UNLABELED
  export FAKE_IMAGE="pipeshubai/pipeshub-ai:slim@sha256:old"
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
check "a container that does not say its release (no label, a rolling tag) is never upgraded" "$(status)" '"reason":"unknown-current"'
setup slim
export FAKE_RUNNING="" FAKE_IMAGE="pipeshubai/pipeshub-ai:1.3.0-slim@sha256:old"
printf '1.4.0\n' >"$WORK/updates/inbox/request"
run >/dev/null
check "one with no label started from a release tag (as published 1.3.0) is read from the tag and upgraded" "$(args)" "--version 1.4.0-slim"
check "and that release is what rollback.sh goes back to" "$(cat "$WORK/.pipeshub-image-history")" " 1.3.0-slim"
setup slim
printf 'IMAGE_SOURCE=local\nIMAGE_TAG=slim\n' >"$WORK/.env"
printf '1.4.0\n' >"$WORK/updates/inbox/request"
run >/dev/null
check "nor is one built from source, version label or not" "$(status)" '"reason":"local-build"'
[[ -z "$(args)" ]] && pass "and the installer never ran" || fail "and the installer never ran"
setup slim
printf "IMAGE_SOURCE=local\nNOTE='text\nIMAGE_SOURCE=prebuilt\n'\nIMAGE_TAG=slim\n" >"$WORK/.env"
printf '1.4.0\n' >"$WORK/updates/inbox/request"
run >/dev/null
check "a line inside a quoted value over several lines is that value's text, as install.sh reads it" "$(status)" '"reason":"local-build"'

echo "== the release that runs is the running container's, not the one .env names"
setup slim
printf 'IMAGE_TAG=slim\nPIPESHUB_APP_PINNED=pipeshubai/pipeshub-ai:1.4.0-slim\n' >"$WORK/.env"
printf '1.4.0\n' >"$WORK/updates/inbox/request"
run >/dev/null
check "after an upgrade that died once .env was pinned, a retry still runs" "$(args)" "--version 1.4.0-slim"
check "it reads only this install's container" "$(cat "$FAKE_LOG")" "inspect mine"
setup slim
printf '  export IMAGE_TAG="slim" # small image\n' >"$WORK/.env"
printf '1.4.0\n' >"$WORK/updates/inbox/request"
run >/dev/null
check "an exported, quoted IMAGE_TAG is read as install.sh reads it" "$(args)" "--version 1.4.0-slim"

setup 1.4.0
printf '1.4.0\n' >"$WORK/updates/inbox/request"
run >/dev/null
check "a release tag .env already moved on is recorded as the release that ran" "$(cat "$WORK/.pipeshub-image-history")" " 1.3.0"
refute "not as the tag .env names" "$(cat "$WORK/.pipeshub-image-history")" " 1.4.0"

echo "== a request whose text has not landed yet is waited for"
setup slim
: >"$WORK/updates/inbox/request"
( for _ in $(seq 50); do
    if [[ -e "$WORK/.pipeshub-upgrade-request" ]]; then
      sleep 0.3; cp "$WORK/updates/outbox/status.json" "$WORK/status.meanwhile" 2>/dev/null
      printf '1.4.0\n' >>"$WORK/.pipeshub-upgrade-request"; break
    fi
    sleep 0.1
  done ) &
run >/dev/null
wait
check "it runs once the text arrives" "$(args)" "--version 1.4.0-slim"
check "and meanwhile the app already reads it as running" "$(cat "$WORK/status.meanwhile" 2>/dev/null)" '"state":"running"'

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
started() { LC_ALL=C TZ=UTC ps -o lstart= -p "$1" | tr -s ' '; }
setup slim
mkdir "$WORK/.pipeshub-upgrade.lock"
printf '%s\n%s\n' "$$" "$(started $$)" >"$WORK/.pipeshub-upgrade.lock/owner"
printf '{"state":"running","version":"1.4.0"}\n' >"$WORK/updates/outbox/status.json"
printf '1.4.0\n' >"$WORK/updates/inbox/request"
TZ=Asia/Tokyo run >/dev/null   # the holder's and the reader's time zones differ: cron, systemd, a login shell
[[ -z "$(args)" ]] && pass "a second request while one runs does nothing" || fail "a second request while one runs does nothing"
check "and leaves the running report alone" "$(status)" '"state":"running"'
[[ -f "$WORK/updates/inbox/request" ]] && pass "the request waits in the inbox for the next run" \
  || fail "the request waits in the inbox for the next run"
setup slim
# as the helper wrote it before: the start time in the language and time zone of whoever ran it
mkdir "$WORK/.pipeshub-upgrade.lock"
printf '%s\n%s\n' "$$" "$(TZ=Asia/Tokyo ps -o lstart= -p $$ | tr -s ' ')" >"$WORK/.pipeshub-upgrade.lock/owner"
printf '1.4.0\n' >"$WORK/updates/inbox/request"
TZ=Asia/Tokyo run >/dev/null
[[ -z "$(args)" ]] && pass "a live lock written by the earlier helper is kept" || fail "a live lock written by the earlier helper is kept"
setup slim
mkdir "$WORK/.pipeshub-upgrade.lock"
printf '999999999\nMon Jan  1 00:00:00 2024\n' >"$WORK/.pipeshub-upgrade.lock/owner"
printf '1.4.0\n' >"$WORK/updates/inbox/request"
run >/dev/null
check "a lock left by a process that is gone is taken over" "$(args)" "--version 1.4.0-slim"
setup slim
mkdir "$WORK/.pipeshub-upgrade.lock"
printf '%s\nMon Jan  1 00:00:00 2024\n' "$$" >"$WORK/.pipeshub-upgrade.lock/owner"
touch -t 202401010000 "$WORK/.pipeshub-upgrade.lock/owner"   # written before this process started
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
setup slim
export FAKE_STAYS=1
printf '1.4.0\n' >"$WORK/updates/inbox/request"
run >/dev/null
check "an installer that exits 0 with the old release still running is a failure" "$(status)" '"state":"failed","version":"1.4.0","reason":"not-running"'
setup slim
export FAKE_UNLABELED=1
printf '1.4.0\n' >"$WORK/updates/inbox/request"
run >/dev/null
check "a new container with no version label, started from the release tag, is that release" "$(status)" '"state":"succeeded"'
setup slim
export FAKE_UNLABELED=rolling
printf '1.4.0\n' >"$WORK/updates/inbox/request"
run >/dev/null
check "one that names no release at all is not a success: what runs cannot be confirmed" "$(status)" '"state":"failed","version":"1.4.0","reason":"not-running"'

echo "== the inbox"
setup slim
mkdir -p "$WORK/updates/inbox/junk"
printf '1.4.0\n' >"$WORK/updates/inbox/request"
(cd "$WORK" && bash -c 'source scripts/pipeshub-updater.sh; clear_inbox')
[[ -f "$WORK/updates/inbox/request" && ! -e "$WORK/updates/inbox/junk" ]] \
  && pass "clearing it keeps a request that arrived meanwhile, for the next run" \
  || fail "clearing it keeps a request that arrived meanwhile, for the next run"

echo "== --hold, for install.sh --uninstall"
setup slim
run --hold $$ >/dev/null && pass "no upgrade running: uninstall takes the lock" || fail "no upgrade running: uninstall takes the lock"
printf '1.4.0\n' >"$WORK/updates/inbox/request"
run >/dev/null
[[ -z "$(args)" ]] && pass "and no upgrade starts while it holds it" || fail "and no upgrade starts while it holds it"
run --hold $$ >/dev/null && fail "a running upgrade: uninstall is refused" || pass "a running upgrade: uninstall is refused"
setup slim
mkdir "$WORK/.pipeshub-upgrade.lock"
printf '999999\nMon Jan  1 00:00:00 2001\n' >"$WORK/.pipeshub-upgrade.lock/owner"
run --hold $$ >/dev/null && pass "a lock whose owner is gone is taken over" || fail "a lock whose owner is gone is taken over"

echo "== a long upgrade keeps reporting"
setup slim
export FAKE_INSTALL_SLEEP=3 PIPESHUB_UPDATER_HEARTBEAT_SECS=1
printf '1.4.0\n' >"$WORK/updates/inbox/request"
run >/dev/null
unset PIPESHUB_UPDATER_HEARTBEAT_SECS
check "the helper renews its running report while the installer works" "$(cat "$WORK/install.saw" 2>/dev/null)" '"state":"running","version":"1.4.0"'
check "and the last word is the outcome" "$(status)" '"state":"succeeded"'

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
printf '1.4.0\n' >"$WORK/updates/inbox/request"
PIPESHUB_UPDATER_OS=Darwin PIPESHUB_LAUNCHD_DIR="$WORK/agents" run --remove >/dev/null
[[ ! -e "$WORK/updates/inbox/request" ]] && pass "and drops a waiting request, so turning it on again never acts on an old click" \
  || fail "and drops a waiting request, so turning it on again never acts on an old click"

setup slim
printf 'IMAGE_SOURCE=local\n' >"$WORK/.env"
printf '{"protocol":1}\n' >"$WORK/updates/outbox/helper.json"
out="$(PIPESHUB_UPDATER_OS=Darwin PIPESHUB_LAUNCHD_DIR="$WORK/agents" run --install)"
check "an install built from source is skipped, with the reason" "$out" "builds the app from source"
[[ ! -e "$WORK/updates/outbox/helper.json" ]] && pass "and a helper set up before is taken away" || fail "and a helper set up before is taken away"

setup slim
out="$(HOME="$TMP_ROOT/home-docs" FAKE_WORK="$TMP_ROOT/home-docs/Documents/pipeshub" PIPESHUB_UPDATER_OS=Darwin PIPESHUB_LAUNCHD_DIR="$WORK/agents" bash -c '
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
printf '#!/usr/bin/env bash\n[[ "$1" == -u ]] && echo 0 || exec /usr/bin/id "$@"\n' >"$WORK/bin/id"
chmod +x "$WORK/bin/id"
mkdir -p "$TMP_ROOT/systemd-run"
chmod o+w "$WORK/install.sh"
out="$(PIPESHUB_UPDATER_OS=Linux PIPESHUB_SYSTEMD_RUNTIME="$TMP_ROOT/systemd-run" run --install)"
check "Linux: an install whose files every user can write is skipped, since root runs them later" "$out" "writable by every user"
chmod o-w "$WORK/install.sh"
: >"$WORK/scripts/other.sh"
chmod o+w "$WORK/scripts/other.sh"
out="$(PIPESHUB_UPDATER_OS=Linux PIPESHUB_SYSTEMD_RUNTIME="$TMP_ROOT/systemd-run" run --install)"
check "so is one with any such file, named or not" "$out" "scripts/other.sh is writable by every user"
chmod o-w "$WORK/scripts/other.sh"
rm -f "$WORK/bin/id"
setup slim
export FAKE_RUNNING=""
out="$(PIPESHUB_UPDATER_OS=Darwin PIPESHUB_LAUNCHD_DIR="$WORK/agents" run --install)"
check "an app image that does not say its release is skipped, with the reason" "$out" "does not say which release it is"
setup slim
cat >"$WORK/bin/launchctl" <<'EOF2'
#!/usr/bin/env bash
printf 'launchctl %s\n' "$*" >>"$FAKE_LOG"
EOF2
chmod +x "$WORK/bin/launchctl"
PIPESHUB_UPDATER_OS=Darwin PIPESHUB_LAUNCHD_DIR="$WORK/agents" run --install >/dev/null
export FAKE_RUNNING=""
PIPESHUB_UPDATER_OS=Darwin PIPESHUB_LAUNCHD_DIR="$WORK/agents" run --install >/dev/null
[[ -z "$(ls "$WORK/agents" 2>/dev/null)" ]] && pass "a skip takes away a watcher set up before, not only the marker" \
  || fail "a skip takes away a watcher set up before, not only the marker"

echo "== image-signature settings"
setup slim
cat >"$WORK/bin/launchctl" <<'EOF2'
#!/usr/bin/env bash
EOF2
chmod +x "$WORK/bin/launchctl"
PIPESHUB_IMAGE_VERIFY=require PIPESHUB_UPDATER_OS=Darwin PIPESHUB_LAUNCHD_DIR="$WORK/agents" run --install >/dev/null
check "the setting install.sh ran with is kept for the helper" "$(cat "$WORK/.pipeshub-updater.env" 2>/dev/null)" "PIPESHUB_IMAGE_VERIFY=require"
PIPESHUB_UPDATER_OS=Darwin PIPESHUB_LAUNCHD_DIR="$WORK/agents" run --install >/dev/null
check "a later install.sh run without it keeps it" "$(cat "$WORK/.pipeshub-updater.env" 2>/dev/null)" "PIPESHUB_IMAGE_VERIFY=require"
PIPESHUB_IMAGE_VERIFY=warn PIPESHUB_UPDATER_OS=Darwin PIPESHUB_LAUNCHD_DIR="$WORK/agents" run --install >/dev/null
check "one that sets it replaces it" "$(cat "$WORK/.pipeshub-updater.env" 2>/dev/null)" "PIPESHUB_IMAGE_VERIFY=warn"
PIPESHUB_IMAGE_VERIFY='' PIPESHUB_UPDATER_OS=Darwin PIPESHUB_LAUNCHD_DIR="$WORK/agents" run --install >/dev/null
refute "one that sets it empty (install.sh's default) drops it" "$(cat "$WORK/.pipeshub-updater.env" 2>/dev/null)" "PIPESHUB_IMAGE_VERIFY"
PIPESHUB_SIGNER_REPOSITORY=acme/pipeshub PIPESHUB_SIGNER_WORKFLOW=build.yml PIPESHUB_UPDATER_OS=Darwin PIPESHUB_LAUNCHD_DIR="$WORK/agents" \
  run --install >/dev/null
check "a distribution's own signer is kept too" "$(cat "$WORK/.pipeshub-updater.env" 2>/dev/null)" \
  "PIPESHUB_SIGNER_REPOSITORY=acme/pipeshub"
cat >"$WORK/bin/launchctl" <<'EOF2'
#!/usr/bin/env bash
[[ "$1" != bootstrap ]] || cat "$FAKE_WORK/.pipeshub-updater.env" >>"$FAKE_WORK/at-start" 2>/dev/null
EOF2
PIPESHUB_IMAGE_VERIFY=require PIPESHUB_UPDATER_OS=Darwin PIPESHUB_LAUNCHD_DIR="$WORK/agents" run --install >/dev/null
check "and saved before the watcher starts, so a request it acts on at once uses them" \
  "$(cat "$WORK/at-start" 2>/dev/null)" "PIPESHUB_IMAGE_VERIFY=require"
PIPESHUB_IMAGE_VERIFY=require PIPESHUB_UPDATER_OS=Darwin PIPESHUB_LAUNCHD_DIR="$WORK/agents" run --install >/dev/null
printf 'EVIL=1\nPIPESHUB_IMAGE_VERIFY=require\n' >"$WORK/.pipeshub-updater.env"
printf '1.4.0\n' >"$WORK/updates/inbox/request"
run >/dev/null
check "an upgrade the helper runs checks signatures as strictly" "$(args)" "verify=require"
PIPESHUB_UPDATER_OS=Darwin PIPESHUB_LAUNCHD_DIR="$WORK/agents" run --remove >/dev/null
[[ ! -e "$WORK/.pipeshub-updater.env" ]] && pass "--remove drops the saved settings" || fail "--remove drops the saved settings"
export FAKE_RUNNING=1.3.0
out="$(PIPESHUB_UPDATER_OS=FreeBSD run --install)"
check "another system is skipped, with the reason" "$out" "FreeBSD is not supported yet"

echo "== the systemd units"
setup slim
units="$(cd "$WORK" && bash -c 'source scripts/pipeshub-updater.sh; systemd_units path; echo ---; systemd_units service')"
check "a path unit starts the helper when a request appears" "$units" "PathExists=$WORK/updates/inbox/request"
check "the service runs this helper once per request" "$units" "Type=oneshot"
check "as root, with HOME set (systemd sets it only for a named user; install.sh needs it)" "$units" "User=root"
check "with this helper" "$units" "ExecStart=/bin/bash $WORK/scripts/pipeshub-updater.sh"
check "and no time limit that could stop a long Qdrant storage walk partway" "$units" "TimeoutStartSec=infinity"

echo
echo "updater_test: $PASS passed, $FAIL failed"
[[ $FAIL -eq 0 ]]

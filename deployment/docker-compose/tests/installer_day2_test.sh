#!/usr/bin/env bash
# ==============================================================================
# Upgrades and day-2 commands of the Compose installers. Pure bash: docker and
# curl are stubs on PATH; no Docker, no network.
#
# Run: bash deployment/docker-compose/tests/installer_day2_test.sh
# ==============================================================================
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
ROOT_INSTALLER="$COMPOSE_DIR/../../install.sh"
INSTALLER="$COMPOSE_DIR/install.sh"
TMP_ROOT="$(mktemp -d)"
trap 'rm -rf "$TMP_ROOT"' EXIT

PASS_FILE="$TMP_ROOT/.pass"; FAIL_FILE="$TMP_ROOT/.fail"
: >"$PASS_FILE"; : >"$FAIL_FILE"
pass() { printf '  ok   - %s\n' "$1"; echo x >>"$PASS_FILE"; }
fail() { printf '  FAIL - %s\n' "$1"; echo "$1" >>"$FAIL_FILE"; }
check() { # desc actual expected_substring
  case "$2" in *"$3"*) pass "$1" ;; *) fail "$1"; printf '         wanted: %s\n         got: %s\n' "$3" "$2" ;; esac
}
refute() { # desc actual unwanted_substring
  case "$2" in *"$3"*) fail "$1"; printf '         did not want: %s\n' "$3" ;; *) pass "$1" ;; esac
}
check_exact() { # desc actual expected
  if [[ "$2" == "$3" ]]; then pass "$1"; else fail "$1"; printf '         expected: %s\n         got: %s\n' "$3" "$2"; fi
}

# A helper that is not there (yet) would leave its case passing for nothing. bash 3.2 has no command_not_found_handle.
set -E
# Only what the suite itself calls: a child shell may well end with 127 on purpose.
not_found() { # args: status command line
  local word
  [[ $1 == 127 ]] || return 0
  for word in $2; do [[ "$word" == [A-Za-z_]*=* ]] || break; done
  type "$word" >/dev/null 2>&1 || fail "command not found: $2 (line $3)"
}
trap 'not_found $? "$BASH_COMMAND" $LINENO' ERR

with_updater() { mkdir -p "$1/scripts"; cp "$COMPOSE_DIR/scripts/pipeshub-updater.sh" "$1/scripts/"; }

# A docker stand-in. HAVE: the images on this "machine". HEALTHY=1: the app answers healthy. UP_FAILS=1: nothing starts.
# Every call is written to $DOCKER_LOG. Nothing it does reaches a real daemon.
BIN="$TMP_ROOT/bin"; mkdir -p "$BIN"
cat >"$BIN/docker" <<'STUB'
#!/usr/bin/env bash
echo "docker $*" >>"${DOCKER_LOG:-/dev/null}"
# QVOL: a folder standing for a Qdrant volume an earlier release wrote, so the installer walks it up. Q_FAIL names the
# step that fails: stop, marker, copy, baseline, clear or open:<release>. Q_CUT names one where the installer is
# killed instead, and Q_CUT_ALL=1 kills the run that started it too.
q_step() { # args: step
  if [[ "${Q_CUT:-}" == "$1" ]]; then
    [[ "${Q_CUT_ALL:-}" != 1 ]] || kill -9 "$(ps -o ppid= -p "$PPID" | tr -d ' ')"
    kill -9 "$PPID"; exit 1
  fi
  [[ "${Q_FAIL:-}" != "$1" ]] || exit 1
}
# An install on etcd: ETCD_VOL, its volume exists; STORE_RECORD, a file that stands for stores.record, in the app's
# container or (NO_APP=1) on the data volume alone; COPIES=1, the start copies etcd and records redis.
if [[ -e "${PLAIN:-/nonexistent}" && "$*" == "run --rm "*" auth "* ]]; then exit 1; fi
if [[ -n "${CRASHER:-}" && "$*" == "ps -aq --filter label=com.docker.compose.project=pxh-day2-test" ]] && grep -q " up " "$DOCKER_LOG"; then
  echo cid-crasher; exit 0
fi
case "$*" in
  "volume inspect "*_etcd_data) [[ -n "${ETCD_VOL:-}" ]]; exit ;;
  "volume inspect "*_pipeshub_data) [[ -n "${STORE_RECORD:-}" ]]; exit ;;
  *" ps -a -q "*) [[ "${STORE_PS_FAILS:-0}" != 1 ]] || exit 1; [[ ";${STORE_STATES:-}" != *";${!#}="* ]] || echo "cid-${!#}-full"; [[ -z "${STORE_STATES:-}" ]] || exit 0 ;;
  # CRASHER: a MongoDB container that appears with the start and has restarted over and over.
  "inspect cid-crasher "*RestartCount*StartedAt*) echo "7 t9"; exit 0 ;;
  "inspect cid-crasher "*Name*) echo /pipeshub-ai-mongodb-1; exit 0 ;;
  "inspect cid-crasher "*ExitCode*) echo 14; exit 0 ;;
  # BASE_STATES: "service=restarts running started-at" for the containers that existed before the run started anything.
  "ps -aq --filter label=com.docker.compose.project=pxh-day2-test")
    b=";${BASE_STATES:-}"; while [[ "$b" == *";"*"="* ]]; do b="${b#*;}"; echo "cid-${b%%=*}"; done; exit 0 ;;
  "ps -aq --filter label=com.docker.compose.project=pipeshub-ai") cat "${CONTAINERS:-/dev/null}" 2>/dev/null; exit 0 ;;
  "inspect cid-"*) s="${2#cid-}"; all=";${BASE_STATES:-};"; all="${all#*;$s=}"; echo "${all%%;*}"; exit 0 ;;
  "inspect "*" cid-"*) s="${!#}"; s="${s#cid-}"; s="${s%-full}"; all=";${STORE_STATES:-};"; all="${all#*;$s=}"; echo "${all%%;*}"; exit 0 ;;
  # etcd as rollback.sh sees it. AUTH_OFF is there once authentication is off; NO_ETCD, no container; NO_CERTS, no volume.
  "ps -aq "*"service=etcd "*) [[ -n "${NO_ETCD:-}" ]] || echo etcdid; exit 0 ;;
  # PLAIN: the etcd that runs is an older release's, on plain http, until this release's files recreate it.
  *" run --rm --no-deps -T etcd-tls") exit 0 ;;
  *" up -d --no-deps etcd") [[ -z "${ETCD_UP_FAILS:-}" ]] || exit 1; rm -f "${PLAIN:-/nonexistent}"; exit 0 ;;
  "inspect -f {{.Config.Image}} etcdid") echo quay.io/etcd:test; exit 0 ;;
  "inspect -f {{.Config.Image}} appid") echo "${APP_IMAGE:-pipeshubai/pipeshub-ai:9.9.9}"; exit 0 ;;
  "network ls "*com.docker.compose.network=pipeshub) echo net-id; exit 0 ;;
  "volume ls "*com.docker.compose.volume=etcd_tls_pipeshub_ai) [[ -n "${NO_CERTS:-}" ]] || echo pxh_etcd_tls_app; exit 0 ;;
  "run --rm "*" auth status") if [[ -e "${AUTH_OFF:-/nonexistent}" ]]; then echo "Authentication Status: false"; else echo "Authentication Status: true"; fi; exit 0 ;;
  "run --rm "*" auth disable") [[ -z "${DISABLE_FAILS:-}" ]] || exit 1; [[ -n "${DISABLE_LIES:-}" ]] || : >"$AUTH_OFF"
    [[ -z "${CUT_AT_DISABLE:-}" ]] || kill -9 "$PPID"; exit 0 ;;
  # The app as rollback.sh asks about it. BAD_TAG: while .env names it the app restarts for ever. NO_APP_EVER: there is none.
  "ps -aq "*oneoff=False*) [[ -n "${NO_APP_EVER:-}" ]] || echo appid; exit 0 ;;
  "inspect -f "*RestartCount*" appid")
    if [[ -n "${BAD_TAG:-}" ]] && grep -qx "IMAGE_TAG=${BAD_TAG}" "${BAD_ENV:-.env}" 2>/dev/null; then echo "${BAD_STATE:-restarting unhealthy 7}"; else echo "running healthy 0"; fi; exit 0 ;;
  "logs --tail 500 appid") echo "boom: cannot reach the store"; exit 0 ;;
  "ps -aq "*service=pipeshub-ai*) [[ -z "${STORE_RECORD:-}" || -n "${NO_APP:-}" ]] || echo appid; exit 0 ;;
  "cp appid:"*/stores.record" "*)
    [[ "$2" == "appid:${STORE_DIR:-/data/pipeshub}/stores.record" && -f "${STORE_RECORD:-/nonexistent}" ]] && cp "$STORE_RECORD" "${!#}"; exit ;;
  "create "*_pipeshub_data:/data:ro*) echo recordid; exit 0 ;;
  "cp "*-store-record-reader:/data*/stores.record" "*)
    [[ -z "${KILL_READ:-}" ]] || { printf '%s' "${!#}" >"$DOCKER_LOG.copy"; kill -TERM "$PPID"; exit 1; }
    under="${STORE_DIR:-/data/pipeshub}"; under="${under#/data/pipeshub}"
    [[ "$2" == *":/data${under}/stores.record" && -f "${STORE_RECORD:-/nonexistent}" ]] && cp "$STORE_RECORD" "${!#}"; exit ;;
esac
[[ -z "${UP_SECS:-}" || " $* " != *" up "* ]] || sleep "$UP_SECS"
[[ -z "${UP_ECHO:-}" || " $* " != *" up "* ]] || echo "UP-CALLED" >&2
[[ -z "${FLAG_PROBE:-}" || " $* " != *" up "* ]] || echo "env FLAG_NO_PULL=${FLAG_NO_PULL-unset}" >>"${DOCKER_LOG:-/dev/null}"
if [[ -n "${COPIES:-}" && " $* " == *" up "* ]]; then printf 'format=1\nkey-value=redis\n' >"$STORE_RECORD"; fi
if [[ -n "${QVOL:-}" ]]; then
  last="${!#}"
  case " $* " in
    *" config --images qdrant "*) echo "qdrant/qdrant:v1.20.2"; exit 0 ;;
    " volume inspect "*_qdrant_storage*|" image inspect qdrant/"*) exit 0 ;;
    *" stop pipeshub-ai qdrant "*) q_step stop; exit 0 ;;
    " run -d "*) v="${*: -2:1}"; q_step "open:${v##*:v}"; exit 0 ;;
    *" --entrypoint du "*) printf '10\t/qdrant/storage\n'; exit 0 ;;
    *" --entrypoint tar "*) q_step copy; echo copy; exit 0 ;;
    *" --entrypoint rm "*) q_step clear; rm -f "$QVOL/${last##*/}"; exit 0 ;;
    *" --entrypoint sh "*":/qdrant/storage:ro "*) [[ ! -f "$QVOL/${last##*/}" ]] || cat "$QVOL/${last##*/}"; exit 0 ;;
    *" --entrypoint sh "*)
      case "${last##*/}" in *qdrant-version) [[ -e "$QVOL/${last##*/}" ]] || q_step marker ;; *upgrade-baseline) q_step baseline ;; esac
      printf '%s\n' "${*: -2:1}" >"$QVOL/${last##*/}"; exit 0 ;;
    " inspect -f {{.State.Running}} "*) echo true; exit 0 ;;
    *" exec -T qdrant cat "*) cat "$QVOL/${last##*/}" 2>/dev/null; exit 0 ;;
    " exec "*"-qdrant-upgrade "*" GET /readyz "*) printf 'HTTP/1.0 200 OK\r\n'; exit 0 ;;
    " exec "*"-qdrant-upgrade "*" GET /collections "*) printf 'HTTP/1.0 200 OK\r\n\r\n{"result":{"collections":[]},"status":"ok"}'; exit 0 ;;
    " exec "*"-qdrant-upgrade "*) echo none; exit 0 ;;
  esac
fi
case "${1:-} ${2:-}" in
  "--version "*) echo "Docker version 27.0.0"; exit 0 ;;
  "compose version") echo "2.34.0"; exit 0 ;;
  "info "*) exit 0 ;;
  "volume inspect") exit 1 ;;
  "volume "*|"ps "*) exit 0 ;;
  "image inspect")
    # DIGESTS: the registry digest every image here has, for the runs that are to pin what they pulled.
    if [[ -n "${DIGESTS:-}" && "$*" == *RepoDigests* ]]; then ref="${!#}"; echo "${ref%:*}@${DIGESTS}"; exit 0; fi
    case "$*" in *ai.pipeshub.capabilities*) echo "sandbox-broker,secret-key-file,agent-harness"; exit 0 ;; esac
    for i in "$@"; do
      case " ${HAVE:-} " in *" $i "*) exit 0 ;; esac
      if grep -qxF "$i" "${DOCKER_LOG}.pulled" 2>/dev/null; then exit 0; fi
    done; exit 1 ;;
  "manifest inspect") [[ "${MANIFEST_OK:-1}" == 1 ]]; exit ;;
  "buildx "*|"run "*) exit 1 ;;
esac
case " $* " in
  *" ps "*"-a "*|*" ps -a "*) echo "pipeshub-ai  Up" ;;
  *" config -q "*) exit 0 ;;
  *" config --services "*) printf 'pipeshub-ai\nredis\n'; exit 0 ;;
  *" config --images ") printf 'pipeshubai/pipeshub-ai:%s\nexample/built:1\nredis:7\nmongo:8\n' "${IMAGE_TAG:-latest}"; exit 0 ;;
  *" config --images "*) exit 0 ;;
  *" config "*) printf 'services:\n  local:\n    image: example/built:1\n    pull_policy: build\n'; [[ -n "${PLANT:-}" ]] && cat "$PLANT"; exit 0 ;;
  *" logs "*) [[ -n "${PLANT:-}" ]] && cat "$PLANT"; echo "log line for ${!#}"; exit 0 ;;
  *" exec "*python3*) [[ "${HEALTHY:-0}" == 1 ]]; exit ;;
  # ORG_EXISTS=1: the app answers that the first organisation was created.
  *" exec "*/api/v1/org/exists*) [[ "${HEALTHY:-0}" == 1 ]] || exit 1; echo "{\"exists\":$([[ "${ORG_EXISTS:-0}" == 1 ]] && echo true || echo false)}"; exit 0 ;;
  *" exec "*) [[ "${HEALTHY:-0}" == 1 ]] || exit 1; echo '{"services":{"query":"healthy"}}'; exit 0 ;;
  # A pull that works brings the images of the tag asked for.
  *" pull "*) [[ "${PULL_FAILS:-0}" != 1 ]] || exit 1
    printf 'pipeshubai/pipeshub-ai:%s\npipeshubai/pipeshub-sandbox:%s\n' "${IMAGE_TAG:-latest}" "${IMAGE_TAG:-latest}" >>"${DOCKER_LOG}.pulled"; exit 0 ;;
  *" up "*) [[ "${UP_FAILS:-0}" != 1 ]]; exit ;;
esac
exit 0
STUB
# A cosign on this machine must not be asked about these made-up digests: the installer prefers it to the image.
printf '#!/bin/sh\nexit 0\n' >"$BIN/cosign"; chmod +x "$BIN/cosign"
# curl: serves the files of $RELEASE_TREE as the release's raw files, $LATEST as the latest release, and answers the
# local health probe. URL_FAILS: a URL containing it is missing.
cat >"$BIN/curl" <<'STUB'
#!/usr/bin/env bash
out=""; url=""; args=("$@")
for ((i=0; i<${#args[@]}; i++)); do
  case "${args[$i]}" in -o) out="${args[$((i+1))]}" ;; http://*|https://*) url="${args[$i]}" ;; esac
done
echo "$url" >>"${CURL_LOG:-/dev/null}"
case "$url" in
  http://localhost*) exit 0 ;;
  */releases/latest) [[ -n "${LATEST:-}" ]] || exit 22; printf '{"tag_name": "%s"}\n' "$LATEST"; exit 0 ;;
esac
[[ -n "${URL_FAILS:-}" && "$url" == *"$URL_FAILS"* ]] && exit 22
src="${RELEASE_TREE:-/nonexistent}/${url##*/deployment/docker-compose/}"
[[ -f "$src" ]] || exit 22
if [[ -n "$out" ]]; then cp "$src" "$out"; else cat "$src"; fi
STUB
chmod +x "$BIN/docker" "$BIN/curl"
export PATH="$BIN:$PATH"
export PIPESHUB_IMAGE_CAPABILITIES="sandbox-broker,secret-key-file,agent-harness" PIPESHUB_GVISOR=skip \
  PIPESHUB_UPDATE_HELPER=off HEALTH_WAIT_SECS=0
unset PIPESHUB_VERSION PIPESHUB_REF PIPESHUB_DIR PIPESHUB_NO_PULL PIPESHUB_PUBLIC_URL PIPESHUB_IMAGE IMAGE_TAG
# Never the real docker: the stand-in must be the one found.
[[ "$(command -v docker)" == "$BIN/docker" && "$(command -v curl)" == "$BIN/curl" ]] || { echo "stubs are not first on PATH" >&2; exit 1; }

PIN="pipeshubai/pipeshub-ai:slim@sha256:0a0a"
SPIN="pipeshubai/pipeshub-sandbox:slim@sha256:0b0b"
new_install() { # args: dir [IMAGE_TAG]
  mkdir -p "$1"; cp "$INSTALLER" "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/env.template" "$1/"
  printf '%s\n' DEPLOY_TYPE=slim "IMAGE_TAG=${2:-slim}" SECRET_KEY=abcdefghijklmnopqrstuvwxyz0123456789 MONGO_PASSWORD=mongopw123 \
    REDIS_PASSWORD=redispw123 NEO4J_PASSWORD=neo4jpw123 APP_PORT=47391 COMPOSE_PROJECT_NAME=pxh-day2-test DATA_STORE=neo4j \
    KV_STORE_TYPE=redis MESSAGE_BROKER=redis SANDBOX_MODE=docker COMPOSE_PROFILES=graph-neo4j,sandbox \
    "PIPESHUB_APP_PINNED=${PIN/:slim@/:${2:-slim}@}" "PIPESHUB_SANDBOX_PINNED=${SPIN/:slim@/:${2:-slim}@}" >"$1/.env"
}
val() { grep -E "^$2=" "$1/.env" | tail -1 | cut -d= -f2-; }
run_in() { # args: dir installer-args...
  local dir="$1"; shift; : >"$DOCKER_LOG"; : >"${DOCKER_LOG}.pulled"; rc=0
  out="$(cd "$dir" && bash ./install.sh "$@" </dev/null 2>&1)" || rc=$?
}
export DOCKER_LOG="$TMP_ROOT/docker.log" CURL_LOG="$TMP_ROOT/curl.log"
export HAVE="$PIN $SPIN pipeshubai/pipeshub-ai:slim pipeshubai/pipeshub-sandbox:slim redis:7 mongo:8"

echo "== Root installer: no release found =="
work="$TMP_ROOT/norelease"; mkdir -p "$work"; cp "$ROOT_INSTALLER" "$work/install.sh"
: >"$CURL_LOG"; rc=0
out="$(PIPESHUB_DIR="$work/pipeshub" LATEST="" bash "$work/install.sh" --yes </dev/null 2>&1)" || rc=$?
check_exact "stops with status 1" "$rc" 1
check "and says why and what to set" "$out" "PIPESHUB_REF=vX.Y.Z"
refute "and asks for no file from main" "$(cat "$CURL_LOG")" "/main/"
[[ ! -e "$work/pipeshub/install.sh" ]] && pass "and downloads nothing" || fail "and downloads nothing"

echo "== A plain restart keeps the version =="
work="$TMP_ROOT/restart"; new_install "$work"
HEALTHY=1 run_in "$work" --yes
check_exact "a healthy run exits 0" "$rc" 0
refute "pulls nothing" "$(cat "$DOCKER_LOG")" " pull "
check_exact "keeps the pinned digest" "$(val "$work" PIPESHUB_APP_PINNED)" "$PIN"
check "starts the stack" "$(cat "$DOCKER_LOG")" " up -d"
HEALTHY=1 run_in "$work" --upgrade --yes
check "--upgrade pulls" "$(cat "$DOCKER_LOG")" " pull pipeshub-ai"
new_install "$work"
HAVE="$HAVE pipeshubai/pipeshub-ai:9.9.9 pipeshubai/pipeshub-sandbox:9.9.9" HEALTHY=1 run_in "$work" --version 9.9.9 --yes
check_exact "--version alone changes the version" "$(val "$work" IMAGE_TAG)" 9.9.9
check "and pulls it" "$(cat "$DOCKER_LOG")" " pull pipeshub-ai"
new_install "$work"; grep -v PINNED "$work/.env" >"$work/.env.t" && mv "$work/.env.t" "$work/.env"
HAVE="" HEALTHY=1 run_in "$work" --yes
check_exact "a rolling tag with no pin and no local image is refused" "$rc" 1
check "naming --upgrade" "$out" "may give a newer release"
refute "and nothing is started" "$(cat "$DOCKER_LOG")" " up -d"

echo "== A pull that fails changes nothing =="
files_of() { (cd "$1" && cat .env docker-compose.yml install.sh .pipeshub-release 2>/dev/null | cksum); }
work="$TMP_ROOT/pull-fails"; new_install "$work"; before="$(files_of "$work")"
PULL_FAILS=1 HEALTHY=1 run_in "$work" --upgrade --version 9.9.9 --yes
check_exact "a clone: the run fails" "$rc" 1
check "naming every missing image" "$out" "pipeshubai/pipeshub-ai:9.9.9"
refute "but not one this host builds" "$out" "example/built"
check_exact ".env and the files are as they were" "$(files_of "$work")" "$before"
refute "nothing is started, stopped or recreated" "$(cat "$DOCKER_LOG")" " up "
work="$TMP_ROOT/pull-fails-third"; new_install "$work"; before="$(files_of "$work")"
HAVE="pipeshubai/pipeshub-ai:9.9.9 redis:7" PULL_FAILS=1 run_in "$work" --upgrade --version 9.9.9 --yes
check_exact "a store image alone missing: the run fails" "$rc" 1
check "naming it" "$out" "mongo:8"
check_exact "with nothing changed" "$(files_of "$work")" "$before"

echo "== Root installer on an existing install =="
work="$TMP_ROOT/rerun"; mkdir -p "$work/pipeshub"; cp "$ROOT_INSTALLER" "$work/install.sh"
printf '#!/usr/bin/env bash\necho "LOCAL args=[$*] nopull=${PIPESHUB_NO_PULL:-}"\n' >"$work/pipeshub/install.sh"
: >"$work/pipeshub/docker-compose.yml"; echo IMAGE_TAG=slim >"$work/pipeshub/.env"; : >"$CURL_LOG"
out="$(PIPESHUB_DIR="$work/pipeshub" LATEST=v9.9.9 bash "$work/install.sh" --yes </dev/null 2>&1)"
check "runs the files that are there" "$out" "LOCAL args=[--yes]"
check "telling an older installer not to pull" "$out" "nopull=1"
check_exact "downloads nothing" "$(cat "$CURL_LOG")" ""

# A release: the files an upgrade fetches. Its installer records how it was run.
make_release() { # args: dir [exit-status] [starts: 1 to mark containers started] [lies: 1 to save no version]
  mkdir -p "$1/neo4j" "$1/seccomp" "$1/scripts"
  cp "$COMPOSE_DIR/docker-compose.yml" "$1/"; echo "# release 9.9.9" >>"$1/docker-compose.yml"
  cp "$COMPOSE_DIR/neo4j/memory-entrypoint.sh" "$1/neo4j/"; cp "$COMPOSE_DIR/seccomp/qdrant-io-uring.json" "$1/seccomp/"
  cp "$COMPOSE_DIR"/scripts/local-ai-model.sh "$COMPOSE_DIR"/scripts/pipeshub-updater.sh "$1/scripts/"
  cp "$COMPOSE_DIR/rollback.sh" "$1/"; echo "# release 9.9.9" >>"$1/rollback.sh"
  {
    printf '#!/usr/bin/env bash\n# /scripts/local-ai-model.sh /scripts/pipeshub-updater.sh\n'
    printf 'echo "NEW args=[$*] keep=${PIPESHUB_KEEP_FILES:-}"\n'
    [[ "${3:-0}" != 1 ]] || printf ': >"$PIPESHUB_STARTED_MARK"\n'
    # As the real installer does when it succeeds: the version asked for is the one saved.
    [[ "${2:-0}" != 0 || "${4:-0}" == 1 ]] || cat <<'SAVE'
prev=""
for a in "$@"; do
  [[ "$prev" != --version ]] || { f="$(dirname "$0")/.env"; sed "s/^IMAGE_TAG=.*/IMAGE_TAG=${a#v}/" "$f" >"$f.t" && cat "$f.t" >"$f"; rm -f "$f.t"; }
  prev="$a"
done
SAVE
    printf 'exit %s\n' "${2:-0}"
  } >"$1/install.sh"
}
standalone() { # args: dir -> a standalone install from release v1.0.0
  new_install "$1" "1.0.0"; echo v1.0.0 >"$1/.pipeshub-release"; echo "# files 1.0.0" >>"$1/docker-compose.yml"
}
snapshot() { (cd "$1" && cat docker-compose.yml install.sh .pipeshub-release | cksum); }

echo "== An upgrade moves the deployment files with the image =="
rel="$TMP_ROOT/release"; make_release "$rel"
work="$TMP_ROOT/upgrade"; standalone "$work"; : >"$CURL_LOG"
RELEASE_TREE="$rel" run_in "$work" --upgrade --version 9.9.9-slim --yes
check_exact "exits with the new installer's status" "$rc" 0
check "the new release's installer runs with the same arguments" "$out" "NEW args=[--upgrade --version 9.9.9-slim --yes] keep=1"
check "files come from the release's tag" "$(cat "$CURL_LOG")" "/v9.9.9/deployment/docker-compose/docker-compose.yml"
check "compose file replaced" "$(cat "$work/docker-compose.yml")" "# release 9.9.9"
check "rollback.sh replaced" "$(cat "$work/rollback.sh")" "# release 9.9.9"
[[ -x "$work/neo4j/memory-entrypoint.sh" ]] && pass "helper files downloaded, executable" || fail "helper files downloaded, executable"
check_exact "the marker names the new release" "$(cat "$work/.pipeshub-release")" v9.9.9
check "the old set is kept" "$(cat "$work/.pipeshub-releases/v1.0.0/docker-compose.yml")" "# files 1.0.0"

work="$TMP_ROOT/upgrade-pinned"; standalone "$work"; before="$(snapshot "$work")"; : >"$CURL_LOG"
HEALTHY=1 RELEASE_TREE="$rel" run_in "$work" --upgrade --yes
check_exact "--upgrade of a pinned release keeps its files" "$(snapshot "$work")" "$before"
work="$TMP_ROOT/upgrade-rolling"; standalone "$work"; sed 's/^IMAGE_TAG=.*/IMAGE_TAG=slim/' "$work/.env" >"$work/.env.t" && mv "$work/.env.t" "$work/.env"
RELEASE_TREE="$rel" LATEST=v9.9.9 run_in "$work" --upgrade --yes
check_exact "a rolling tag takes the latest release's files" "$(cat "$work/.pipeshub-release")" v9.9.9

echo "== ... all of them or none =="
for missing in neo4j/memory-entrypoint.sh install.sh seccomp/qdrant-io-uring.json; do
  work="$TMP_ROOT/partial-${missing##*/}"; standalone "$work"; before="$(snapshot "$work")"
  RELEASE_TREE="$rel" URL_FAILS="$missing" run_in "$work" --upgrade --version 9.9.9 --yes
  check_exact "$missing missing: the run fails" "$rc" 1
  check_exact "$missing missing: no file changed" "$(snapshot "$work")" "$before"
  refute "$missing missing: nothing is started or pulled" "$(cat "$DOCKER_LOG")" " up "
done
bad="$TMP_ROOT/release-cut"; make_release "$bad"; printf 'if true; then\n' >"$bad/install.sh"
work="$TMP_ROOT/cut"; standalone "$work"; before="$(snapshot "$work")"
RELEASE_TREE="$bad" run_in "$work" --upgrade --version 9.9.9 --yes
check_exact "a cut script is refused, nothing changed" "$rc $(snapshot "$work")" "1 $before"
work="$TMP_ROOT/nolatest"; standalone "$work"; sed 's/^IMAGE_TAG=.*/IMAGE_TAG=slim/' "$work/.env" >"$work/.env.t" && mv "$work/.env.t" "$work/.env"
before="$(snapshot "$work")"; LATEST="" run_in "$work" --upgrade --yes
check_exact "latest release unreadable: stops, nothing changed" "$rc $(snapshot "$work")" "1 $before"

work="$TMP_ROOT/pull-fails-standalone"; standalone "$work"; before="$(files_of "$work")"
RELEASE_TREE="$rel" PULL_FAILS=1 run_in "$work" --upgrade --version 9.9.9 --yes
check_exact "a standalone install whose pull fails: the run fails" "$rc" 1
check_exact "with .env, compose file, installer and marker as they were" "$(files_of "$work")" "$before"
refute "and nothing restarted" "$(cat "$DOCKER_LOG")" " up "
[[ -z "$(find "$work" -maxdepth 1 -name '.download.*')" ]] && pass "no download folder is left" || fail "no download folder is left"

echo "== An edited file is kept and named =="
work="$TMP_ROOT/edited"; standalone "$work"
printf '%s\tdocker-compose.yml\n' "$(cksum <"$work/docker-compose.yml")" >"$work/.pipeshub-files.cksum"
echo "# my own change" >>"$work/docker-compose.yml"
HAVE="$HAVE pipeshubai/pipeshub-ai:9.9.9" RELEASE_TREE="$rel" run_in "$work" --upgrade --version 9.9.9 --yes
check_exact "the upgrade goes on" "$rc" 0
check "says which file was edited" "$out" "You edited docker-compose.yml"
check "keeps the edited copy" "$(cat "$work"/.pipeshub-releases/edited-*/docker-compose.yml 2>/dev/null)" "# my own change"
check "records the new files" "$(cat "$work/.pipeshub-files.cksum")" "$(cksum <"$work/docker-compose.yml")"
work="$TMP_ROOT/unedited"; standalone "$work"
printf '%s\tdocker-compose.yml\n' "$(cksum <"$work/docker-compose.yml")" >"$work/.pipeshub-files.cksum"
RELEASE_TREE="$rel" run_in "$work" --upgrade --version 9.9.9 --yes
refute "an untouched file is not reported" "$out" "You edited"

refused="$TMP_ROOT/release-refused"; make_release "$refused" 7
work="$TMP_ROOT/refused"; standalone "$work"; before="$(snapshot "$work")"
RELEASE_TREE="$refused" run_in "$work" --upgrade --version 9.9.9 --yes
check_exact "new installer stops before starting: its status" "$rc" 7
check_exact "and the old files are back" "$(snapshot "$work")" "$before"
started="$TMP_ROOT/release-started"; make_release "$started" 1 1
work="$TMP_ROOT/started"; standalone "$work"
RELEASE_TREE="$started" run_in "$work" --upgrade --version 9.9.9 --yes
check_exact "started then unhealthy: the new files stay with the new containers" "$rc $(cat "$work/.pipeshub-release")" "1 v9.9.9"

work="$TMP_ROOT/keep"; standalone "$work"; before="$(snapshot "$work")"; : >"$CURL_LOG"
HEALTHY=1 RELEASE_TREE="$rel" run_in "$work" --yes
check_exact "a plain restart of a standalone install moves no file" "$(snapshot "$work")" "$before"
refute "and downloads none" "$(cat "$CURL_LOG")" "raw.githubusercontent"

fn_of() { awk -v fn="$1" '$0 ~ "^"fn"\\(\\) \\{"{g=1} g{print} g&&/^\}/{exit}' "$2"; }
for fn in compose_download_files installer_download_files; do
  check_exact "$fn is the same in both installers" "$(fn_of "$fn" "$INSTALLER")" "$(fn_of "$fn" "$ROOT_INSTALLER")"
done

echo "== Root installer: --upgrade keeps the old set and ships rollback.sh =="
work="$TMP_ROOT/wrapper-upgrade"; mkdir -p "$work/pipeshub"; cp "$ROOT_INSTALLER" "$work/install.sh"
echo IMAGE_TAG=1.0.0-slim >"$work/pipeshub/.env"; echo "# old installer" >"$work/pipeshub/install.sh"; echo "# old compose" >"$work/pipeshub/docker-compose.yml"
wrel="$TMP_ROOT/release-wrapper"; make_release "$wrel"
cp "$COMPOSE_DIR"/scripts/*.sh "$wrel/scripts/"   # the wrapper runs only helper copies it knows
: >"$CURL_LOG"; rc=0
out="$(PIPESHUB_DIR="$work/pipeshub" RELEASE_TREE="$wrel" bash "$work/install.sh" --upgrade --version 9.9.9 --yes </dev/null 2>&1)" || rc=$?
check "downloads the release of the version asked for" "$(cat "$CURL_LOG")" "/v9.9.9/deployment/docker-compose/install.sh"
refute "without asking which is latest" "$(cat "$CURL_LOG")" "releases/latest"
[[ -x "$work/pipeshub/rollback.sh" ]] && pass "rollback.sh is installed" || fail "rollback.sh is installed"
check_exact "the old files are kept under their release" "$(cat "$work/pipeshub/.pipeshub-releases/v1.0.0/docker-compose.yml" 2>/dev/null)" "# old compose"
check_exact "the marker names the new one" "$(cat "$work/pipeshub/.pipeshub-release" 2>/dev/null)" v9.9.9
: >"$CURL_LOG"; echo IMAGE_TAG=1.0.0 >"$work/pipeshub/.env"; echo v1.0.0 >"$work/pipeshub/.pipeshub-release"
PIPESHUB_DIR="$work/pipeshub" RELEASE_TREE="$wrel" bash "$work/install.sh" --upgrade --yes </dev/null >/dev/null 2>&1
check "--upgrade with a pinned version keeps files and image on it" "$(cat "$CURL_LOG")" "/v1.0.0/"

wfail="$TMP_ROOT/release-wfail"; make_release "$wfail" 1; cp "$COMPOSE_DIR"/scripts/*.sh "$wfail/scripts/"
work="$TMP_ROOT/wrapper-fails"; mkdir -p "$work/pipeshub"; cp "$ROOT_INSTALLER" "$work/install.sh"
echo IMAGE_TAG=1.0.0 >"$work/pipeshub/.env"; echo "# old installer" >"$work/pipeshub/install.sh"; echo "# old compose" >"$work/pipeshub/docker-compose.yml"
rc=0; out="$(PIPESHUB_DIR="$work/pipeshub" RELEASE_TREE="$wfail" bash "$work/install.sh" --upgrade --version 9.9.9 --yes </dev/null 2>&1)" || rc=$?
check_exact "a new installer that stops before starting: status 1" "$rc" 1
check_exact "and the old files are back" "$(cat "$work/pipeshub/docker-compose.yml" "$work/pipeshub/install.sh")" "# old compose
# old installer"

work="$TMP_ROOT/wrapper-edited"; mkdir -p "$work/pipeshub"; cp "$ROOT_INSTALLER" "$work/install.sh"
echo IMAGE_TAG=1.0.0-slim >"$work/pipeshub/.env"; echo "# old installer" >"$work/pipeshub/install.sh"; echo "# old compose" >"$work/pipeshub/docker-compose.yml"
printf '%s\tdocker-compose.yml\n' "$(cksum <"$work/pipeshub/docker-compose.yml")" >"$work/pipeshub/.pipeshub-files.cksum"
echo "# my own change" >>"$work/pipeshub/docker-compose.yml"
out="$(PIPESHUB_DIR="$work/pipeshub" RELEASE_TREE="$wrel" bash "$work/install.sh" --upgrade --version 9.9.9 --yes </dev/null 2>&1)"
check "the one-line installer says which file was edited" "$out" "You edited docker-compose.yml"
check "and keeps the edited copy" "$(cat "$work"/pipeshub/.pipeshub-releases/edited-*/docker-compose.yml 2>/dev/null)" "# my own change"

echo "== rollback.sh: the configured repository, local images, and the files =="
work="$TMP_ROOT/rollback"; mkdir -p "$work/.pipeshub-releases/v1.0.0"; cp "$COMPOSE_DIR/rollback.sh" "$work/"
printf 'IMAGE_TAG=9.9.9\nPIPESHUB_IMAGE=registry.example/mirror/app\nAPP_PORT=3000\n' >"$work/.env"
printf '#!/usr/bin/env bash\necho "current $PIPESHUB_KEEP_FILES" >>"%s/ran"\n' "$work" >"$work/install.sh"
printf '#!/usr/bin/env bash\necho "old $PIPESHUB_KEEP_FILES" >>"%s/ran"\n' "$work" >"$work/.pipeshub-releases/v1.0.0/install.sh"
echo "# compose 9.9.9" >"$work/docker-compose.yml"; echo "# compose 1.0.0" >"$work/.pipeshub-releases/v1.0.0/docker-compose.yml"
echo v9.9.9 >"$work/.pipeshub-release"
: >"$DOCKER_LOG"; rc=0
out="$(HAVE="registry.example/mirror/app:1.0.0 pipeshubai/pipeshub-sandbox:1.0.0" MANIFEST_OK=0 bash "$work/rollback.sh" 1.0.0 </dev/null 2>&1)" || rc=$?
check_exact "images on this machine need no registry" "$rc" 0
check "it checks the configured repository" "$(cat "$DOCKER_LOG")" "registry.example/mirror/app:1.0.0"
refute "not the public one" "$(cat "$DOCKER_LOG")" "pipeshubai/pipeshub-ai:"
check "the compose file of the target is back" "$(cat "$work/docker-compose.yml")" "# compose 1.0.0"
check_exact "its installer ran, told to fetch nothing" "$(cat "$work/ran")" "old 1"
check_exact "the marker follows" "$(cat "$work/.pipeshub-release")" v1.0.0
check "the replaced set is kept" "$(cat "$work/.pipeshub-releases/v9.9.9/docker-compose.yml")" "# compose 9.9.9"
printf '#!/usr/bin/env bash\ngrep -q "IMAGE_TAG=9.9.9" "%s/.env"\n' "$work" >"$work/.pipeshub-releases/v1.0.0/install.sh"
sed 's/^IMAGE_TAG=.*/IMAGE_TAG=9.9.9/' "$work/.env" >"$work/.env.t" && mv "$work/.env.t" "$work/.env"
echo v9.9.9 >"$work/.pipeshub-release"; echo "# compose 9.9.9" >"$work/docker-compose.yml"
printf '#!/usr/bin/env bash\ntrue\n' >"$work/install.sh"; cp "$work/install.sh" "$work/.pipeshub-releases/v9.9.9/install.sh"
rc=0; out="$(HAVE="registry.example/mirror/app:1.0.0 pipeshubai/pipeshub-sandbox:1.0.0" bash "$work/rollback.sh" 1.0.0 </dev/null 2>&1)" || rc=$?
check_exact "a rollback that fails exits 1" "$rc" 1
check_exact "with the files, marker and tag as before" "$(cat "$work/docker-compose.yml") $(cat "$work/.pipeshub-release") $(val "$work" IMAGE_TAG)" "# compose 9.9.9 v9.9.9 9.9.9"

echo "== rollback.sh asks Docker whether the app came up, whatever the target's installer says =="
# Every installer here ends with 0, as one does that is from before PIPESHUB_REQUIRE_HEALTHY.
crash_rollback() { # args: dir -> an install on 9.9.9, rolled back to 1.0.0
  rollback_case "$1"; crash_rollback_run "$1"
}
crash_rollback_run() { # args: dir
  rc=0
  out="$(cd "$1" && HAVE="pipeshubai/pipeshub-ai:1.0.0 pipeshubai/pipeshub-sandbox:1.0.0" PIPESHUB_ROLLBACK_WAIT_SECS="${WAIT:-600}" \
    bash ./rollback.sh 1.0.0 </dev/null 2>&1)" || rc=$?
}
rollback_case() { # args: dir
  mkdir -p "$1/.pipeshub-releases/v1.0.0"; cp "$COMPOSE_DIR/rollback.sh" "$1/"
  printf 'IMAGE_TAG=9.9.9\nAPP_PORT=3000\n' >"$1/.env"
  printf '#!/usr/bin/env bash\ntrue\n' >"$1/install.sh"; cp "$1/install.sh" "$1/.pipeshub-releases/v1.0.0/install.sh"
  echo "# compose 9.9.9" >"$1/docker-compose.yml"; echo "# compose 1.0.0" >"$1/.pipeshub-releases/v1.0.0/docker-compose.yml"
  echo v9.9.9 >"$1/.pipeshub-release"
}
state_of() { echo "$(cat "$1/docker-compose.yml") $(cat "$1/.pipeshub-release") $(grep '^IMAGE_TAG=' "$1/.env")"; }
work="$TMP_ROOT/rb-up"; BAD_TAG="" crash_rollback "$work"
check_exact "an app that comes up: status 0" "$rc" 0
check "and says so" "$out" "rolled back to 1.0.0"
work="$TMP_ROOT/rb-crash"; BAD_TAG=1.0.0 crash_rollback "$work"
check_exact "an app that keeps restarting: status 1" "$rc" 1
check "says the rollback did not work" "$out" "ROLLBACK FAILED"
check "and what it saw" "$out" "restarted 7 times"
check "and that no data was deleted" "$out" "No data was deleted"
refute "and does not claim success" "$out" "rolled back to 1.0.0"
check "and keeps what the app logged" "$(cat "$work/.pipeshub-rollback-failed.log" 2>/dev/null)" "boom: cannot reach the store"
check "saying where" "$out" ".pipeshub-rollback-failed.log"
check_exact "readable by its owner only" "$(ls -l "$work/.pipeshub-rollback-failed.log" 2>/dev/null | cut -c1-10)" "-rw-------"
check_exact "the newer files and tag are back" "$(state_of "$work")" "# compose 9.9.9 v9.9.9 IMAGE_TAG=9.9.9"
check "and it says the newer version runs again" "$out" "runs 9.9.9 again"
work="$TMP_ROOT/rb-slow"; WAIT=1 BAD_TAG=1.0.0 BAD_STATE="running starting 0" crash_rollback "$work"
check "an app that never becomes healthy fails once the time is up" "$rc:$out" "1:"
check "naming its state" "$out" "running, health starting"
work="$TMP_ROOT/rb-gone"; WAIT=1 NO_APP_EVER=1 crash_rollback "$work"
check "no app container at all is not a success" "$rc:$out" "1:"
check "and when the newer one does not come up either, it says what to do" "$out" "did not become healthy again either"
check "naming the log command" "$out" "docker compose -p pipeshub-ai logs pipeshub-ai"

# .env values are read without the quotes around them, as Compose and the installer read them.
for line in "COMPOSE_PROJECT_NAME='custom'" 'COMPOSE_PROJECT_NAME="custom"' "export COMPOSE_PROJECT_NAME='custom' # note" 'COMPOSE_PROJECT_NAME=custom # note'; do
  work="$TMP_ROOT/rb-quoted"; rm -rf "$work"; rollback_case "$work"; printf '%s\n' "$line" >>"$work/.env"; : >"$DOCKER_LOG"
  BAD_TAG="" crash_rollback_run "$work"
  check "$line: the app is looked for in that project" "$(cat "$DOCKER_LOG")" "label=com.docker.compose.project=custom --filter"
done
work="$TMP_ROOT/rb-quoted-tag"; rollback_case "$work"; printf "IMAGE_TAG='9.9.9'\n" >"$work/.env"
BAD_TAG="" crash_rollback_run "$work"
check "a quoted IMAGE_TAG names the version that runs" "$out" "current : 9.9.9"
# A wait with a leading zero is a number of seconds, not an octal one.
work="$TMP_ROOT/rb-zero"; BAD_TAG=1.0.0 WAIT=08 crash_rollback "$work"
check "a wait of 08: the crash is still seen" "$rc:$out" "1:"
check "and said" "$out" "ROLLBACK FAILED"
refute "nothing is rolled back to" "$out" "rolled back to 1.0.0"

echo "== Ctrl-C while rollback.sh starts or waits says where things stand =="
# On a real terminal: rollback.sh runs in DIR, ^C is typed once WHEN is on the screen.
press_ctrl_c() { # args: dir when
  HAVE="pipeshubai/pipeshub-ai:1.0.0 pipeshubai/pipeshub-sandbox:1.0.0" python3 -I - "$1" "$2" <<'PTY'
import os, pty, select, signal, sys, time
pid, fd = pty.fork()
if pid == 0:
    os.chdir(sys.argv[1])
    # A suite started in the background hands down an ignored SIGINT, which bash then cannot trap.
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    os.execvp("bash", ["bash", "./rollback.sh", "1.0.0"])
seen, sent, deadline = b"", False, time.time() + 40
while time.time() < deadline:
    if select.select([fd], [], [], 1)[0]:
        try:
            data = os.read(fd, 4096)
        except OSError:
            break
        if not data:
            break
        seen += data
    if not sent and sys.argv[2].encode() in seen:
        os.write(fd, b"\x03")
        sent = True
else:
    os.killpg(pid, signal.SIGKILL)
status = os.waitpid(pid, 0)[1]
print(seen.decode(errors="replace").replace("\r", ""))
print("status=%d" % (os.WEXITSTATUS(status) if os.WIFEXITED(status) else 128 + os.WTERMSIG(status)))
PTY
}
crash_late() { # args: dir
  export TERM_SENT="$1/term-sent"; rc=0; out="$(cd "$1" && HAVE="pipeshubai/pipeshub-ai:1.0.0 pipeshubai/pipeshub-sandbox:1.0.0" bash ./rollback.sh 1.0.0 </dev/null 2>&1)" || rc=$?
}
again() { printf '  %q 1.0.0' "$(cd "$1" && pwd -P)/rollback.sh"; }
# Runs the command the screen gave, as it stands, from somewhere else.
run_printed() { # args: output
  local line; line="$(grep -E '^  .*/rollback\.sh 1\.0\.0$' <<<"$1")"; rc=0
  out="$(cd "$TMP_ROOT" && HAVE="pipeshubai/pipeshub-ai:1.0.0 pipeshubai/pipeshub-sandbox:1.0.0" bash -c "${line:-false}" </dev/null 2>&1)" || rc=$?
}
# An installer that marks the start, as one from this release on does.
MARKS='#!/usr/bin/env bash
[[ -z "${PIPESHUB_STARTED_MARK:-}" ]] || : >"$PIPESHUB_STARTED_MARK"'
for kind in older marking; do
  work="$TMP_ROOT/rb-int-$kind"; rollback_case "$work"
  [[ $kind == older ]] || printf '%s\n' "$MARKS" >"$work/.pipeshub-releases/v1.0.0/install.sh"
  out="$(BAD_TAG=1.0.0 BAD_STATE="running starting 0" press_ctrl_c "$work" "waiting up to")"
  check "^C in the wait (${kind} installer): status 130" "$out" "status=130"
  check "says it is not finished (${kind})" "$out" "the rollback to 1.0.0 is not finished"
  check_exact "with the command on its own line (${kind})" "$(grep -cxF -- "$(again "$work")" <<<"$out")" 1
  run_printed "$out"
  check_exact "and that command finishes it (${kind})" "$rc $(state_of "$work")" "0 # compose 1.0.0 v1.0.0 IMAGE_TAG=1.0.0"
done
work="$TMP_ROOT/rb-int-inst"; rollback_case "$work"
printf '%s\n[[ ! -e began ]] || exit 0\n: >began\ntrap "exit 130" INT\necho INSTALLING\nfor i in {1..30}; do sleep 1; done\n' "$MARKS" >"$work/.pipeshub-releases/v1.0.0/install.sh"
out="$(press_ctrl_c "$work" INSTALLING)"
check "^C in the installer: stops there" "$out" "status=130"
check "saying it is not finished" "$out" "the rollback to 1.0.0 is not finished"
refute "and does not go on to start the newer version again" "$out" "starting 9.9.9 again"
run_printed "$out"
check_exact "the command then finishes it, though that installer had marked the start" "$rc $(state_of "$work")" "0 # compose 1.0.0 v1.0.0 IMAGE_TAG=1.0.0"
work="$TMP_ROOT/rb-int-back"; rollback_case "$work"
printf '#!/usr/bin/env bash\nexit 1\n' >"$work/.pipeshub-releases/v1.0.0/install.sh"
out="$(BAD_TAG=9.9.9 BAD_STATE="running starting 0" press_ctrl_c "$work" "waiting up to")"
check "^C while the newer version starts again: says the files are back" "$out" ".env and files of 9.9.9 are back"
check_exact "and how to start it" "$(grep -cxF -- "  $(printf '%q' "$(cd "$work" && pwd -P)/install.sh")" <<<"$out")" 1
check_exact "they are" "$(state_of "$work")" "# compose 9.9.9 v9.9.9 IMAGE_TAG=9.9.9"
# A TERM that arrives once the outcome is settled: an `rm` sends it as it removes the file named TERM_AT.
late="$TMP_ROOT/late-term"; mkdir -p "$late"
cat >"$late/rm" <<'RM'
#!/usr/bin/env bash
/bin/rm "$@"; rc=$?
for a; do
  if [[ "$a" == *"/$TERM_AT" && "$(ps -o command= -p "$PPID")" == *rollback.sh* ]]; then : >"$TERM_SENT"; kill -TERM "$PPID"; fi
done
exit $rc
RM
chmod +x "$late/rm"
for at in .pipeshub-swap .pipeshub-upgrade.lock; do
  work="$TMP_ROOT/rb-late$at"; rollback_case "$work"; with_updater "$work"
  TERM_AT="$at" PATH="$late:$PATH" crash_late "$work"
  check_exact "TERM after the rollback is settled (${at}): it was sent" "$([[ -e "$work/term-sent" ]] && echo sent)" sent
  check_exact "TERM after the rollback is settled (${at}): it ends as done" "$rc" 0
  check "and says so (${at})" "$out" "rolled back to 1.0.0"
  refute "and not that it failed (${at})" "$out" "the rollback to 1.0.0 failed"
done
work="$TMP_ROOT/rb-late-back"; rollback_case "$work"; with_updater "$work"
printf '#!/usr/bin/env bash\nexit 1\n' >"$work/.pipeshub-releases/v1.0.0/install.sh"
TERM_AT=.pipeshub-upgrade.lock PATH="$late:$PATH" crash_late "$work"
check_exact "TERM once the newer version runs again: it was sent" "$([[ -e "$work/term-sent" ]] && echo sent)" sent
check "TERM once the newer version runs again: it still says so" "$rc:$out" "runs 9.9.9 again"
refute "and nothing that says it may not" "$out" "may not be running"

echo "== rollback.sh turns etcd authentication off for a release that cannot use it =="
etcd_case() { # args: dir [kv] -> an install on 9.9.9 with etcd-tls, rolled back to 1.0.0 without it
  rollback_case "$1"; printf 'KV_STORE_TYPE=%s\n' "${2:-etcd}" >>"$1/.env"
  printf '# compose 9.9.9\nservices:\n  etcd-tls:\n' >"$1/docker-compose.yml"
}
etcd_rollback() { # args: dir
  : >"$DOCKER_LOG"; rc=0
  out="$(cd "$1" && AUTH_OFF="$1/auth-off" HAVE="pipeshubai/pipeshub-ai:1.0.0 pipeshubai/pipeshub-sandbox:1.0.0" \
    bash ./rollback.sh 1.0.0 </dev/null 2>&1)" || rc=$?
}
line_of() { grep -n -- "$1" "$DOCKER_LOG" | sed -n 1p | cut -d: -f1; }
untouched() { echo "$(sed -n 1p "$1/docker-compose.yml") $(grep '^IMAGE_TAG=' "$1/.env") $(ls -a "$1" | grep -c 'before-rollback\|pipeshub-swap')"; }
work="$TMP_ROOT/et-ok"; etcd_case "$work"; etcd_rollback "$work"
check_exact "on etcd: the rollback succeeds" "$rc" 0
check "authentication is turned off with the app's certificate, on the project's network" "$(cat "$DOCKER_LOG")" \
  "run --rm --network net-id -v pxh_etcd_tls_app:/certs:ro --entrypoint etcdctl quay.io/etcd:test --endpoints=https://etcd:2379"
[[ "$(line_of '^stop appid')" -lt "$(line_of 'auth disable')" ]] && pass "after the app is stopped" || fail "after the app is stopped"
check "and the user is told" "$out" "etcd authentication is off"
check_exact "the target's files are in place" "$(cat "$work/docker-compose.yml")" "# compose 1.0.0"
work="$TMP_ROOT/et-fail"; etcd_case "$work"; DISABLE_FAILS=1 etcd_rollback "$work"
check "disabling fails: the rollback stops" "$rc:$out" "1:"
check "saying what this run changed" "$out" "This run changed no file and no setting"
check_exact "and nothing is" "$(untouched "$work")" "# compose 9.9.9 IMAGE_TAG=9.9.9 0"
check "the app is started again" "$(cat "$DOCKER_LOG")" "start appid"
check "and the user is told that" "$out" "PipesHub (9.9.9) is started again"
work="$TMP_ROOT/et-lies"; etcd_case "$work"; DISABLE_LIES=1 etcd_rollback "$work"
check_exact "still on after disabling: stops too" "$rc $(untouched "$work")" "1 # compose 9.9.9 IMAGE_TAG=9.9.9 0"
work="$TMP_ROOT/et-nocerts"; etcd_case "$work"; NO_CERTS=1 etcd_rollback "$work"
check_exact "without the certificate volume: stops" "$rc $(untouched "$work")" "1 # compose 9.9.9 IMAGE_TAG=9.9.9 0"
check "and the app is started again" "$(cat "$DOCKER_LOG")" "start appid"
work="$TMP_ROOT/et-down"; etcd_case "$work"; ETCD_RUNNING=false etcd_rollback "$work"
check "a stopped etcd is started first" "$rc:$(cat "$DOCKER_LOG")" "up -d --no-deps etcd"
work="$TMP_ROOT/et-cut"; etcd_case "$work"; CUT_AT_DISABLE=1 etcd_rollback "$work" 2>/dev/null
check_exact "killed at the disable: nothing was switched" "$(sed -n 1p "$work/docker-compose.yml")" "# compose 9.9.9"
rm -rf "$work/.pipeshub-upgrade.lock"; etcd_rollback "$work"
check_exact "run again: done" "$rc $(cat "$work/docker-compose.yml")" "0 # compose 1.0.0"
refute "without disabling twice" "$(cat "$DOCKER_LOG")" "auth disable"
check "etcd is recreated from this release's files, with its certificates, before it is asked" \
  "$(etcd_case "$TMP_ROOT/et-order"; etcd_rollback "$TMP_ROOT/et-order"; grep -oE 'stop appid|run --rm --no-deps -T etcd-tls|up -d --no-deps etcd$|auth status|auth disable' "$DOCKER_LOG" | tr '\n' ' ')" \
  "stop appid run --rm --no-deps -T etcd-tls up -d --no-deps etcd auth status auth disable auth status "
work="$TMP_ROOT/et-off"; etcd_case "$work"; : >"$work/auth-off"; etcd_rollback "$work"
check_exact "authentication that is already off counts as done" "$rc $(grep -c 'auth disable' "$DOCKER_LOG")" "0 0"
# Cut while the older release starts: it has put its own etcd in place and never writes the started mark.
cut_start() { # args: dir -> a rollback killed by the target's installer once, which leaves a plain etcd
  etcd_case "$1"
  cat >"$1/.pipeshub-releases/v1.0.0/install.sh" <<'CUT'
#!/usr/bin/env bash
[[ ! -e "$CUT_ONCE" ]] || exit 0
: >"$CUT_ONCE"; : >"$PLAIN"
p=$PPID; pids=""
while [[ "$(ps -o command= -p "$p" 2>/dev/null)" == *rollback.sh* ]]; do pids="$pids $p"; p="$(ps -o ppid= -p "$p" | tr -d ' ')"; done
kill -9 $pids
CUT
  CUT_ONCE="$1/cut-once" PLAIN="$1/plain" etcd_rollback "$1" 2>/dev/null
  rm -rf "$1/.pipeshub-upgrade.lock"
}
work="$TMP_ROOT/et-plain"; cut_start "$work"
check_exact "cut during the older release's start: etcd is left plain" "$([[ -e "$work/plain" ]] && echo plain)" plain
CUT_ONCE="$work/cut-once" PLAIN="$work/plain" etcd_rollback "$work"
check_exact "the same command again finishes the rollback" "$rc $(cat "$work/docker-compose.yml")" "0 # compose 1.0.0"
work="$TMP_ROOT/et-plain-fail"; cut_start "$work"
CUT_ONCE="$work/cut-once" PLAIN="$work/plain" ETCD_UP_FAILS=1 etcd_rollback "$work"
check "an earlier cut run, and etcd does not start now: fails" "$rc:$out" "1:"
refute "without saying nothing was changed" "$out" "Nothing was changed"
refute "nor that no file was" "$out" "changed no file"
check "but that an earlier run was cut off" "$out" "An earlier run was cut off"
check "and what to do" "$out" "run this command again"
check "and the way out where it still cannot" "$out" "run ./install.sh first"
refute "an app of an unknown release is not started" "$(cat "$DOCKER_LOG")" "start appid"
# The app container can be the other release's, whatever .env names: it is not started under this release's name.
work="$TMP_ROOT/et-other"; etcd_case "$work"; APP_IMAGE=pipeshubai/pipeshub-ai:1.0.0 DISABLE_FAILS=1 etcd_rollback "$work"
refute "an app container of another release is not started on a failure" "$(cat "$DOCKER_LOG")" "start appid"
refute "nor said to be this one" "$out" "PipesHub (9.9.9) is started again"
check "it is named, with the way out" "$out" "pipeshubai/pipeshub-ai:1.0.0, not 9.9.9"
check "and what to do about it" "$out" "Run ./install.sh, then this command again"
work="$TMP_ROOT/et-pinned"; etcd_case "$work"; APP_IMAGE=pipeshubai/pipeshub-ai:9.9.9@sha256:abc DISABLE_FAILS=1 etcd_rollback "$work"
check "a container pinned by digest is still this release's" "$out" "PipesHub (9.9.9) is started again"
work="$TMP_ROOT/et-cut-off"; etcd_case "$work"; CUT_AT_DISABLE=1 etcd_rollback "$work" 2>/dev/null; rm -rf "$work/.pipeshub-upgrade.lock"
ETCD_UP_FAILS=1 etcd_rollback "$work"
refute "cut right after the disable: a later failure does not say nothing was changed either" "$out" "Nothing was changed"
# Back on the newer release, what is said about etcd authentication is what etcd answers.
quick="$TMP_ROOT/quick"; mkdir -p "$quick"; printf '#!/usr/bin/env bash\nexit 0\n' >"$quick/sleep"; chmod +x "$quick/sleep"
work="$TMP_ROOT/et-back-on"; etcd_case "$work"
printf '#!/usr/bin/env bash\n[[ "$*" != *--no-pull* ]] || rm -f "$AUTH_OFF"\n' >"$work/install.sh"
BAD_TAG=1.0.0 PATH="$quick:$PATH" etcd_rollback "$work"
check "authentication on again: PipesHub runs as before" "$rc:$out" "runs 9.9.9 again, as before"
work="$TMP_ROOT/et-back-off"; etcd_case "$work"; BAD_TAG=1.0.0 PATH="$quick:$PATH" etcd_rollback "$work"
check_exact "still off: status 1" "$rc" 1
refute "it does not say as before" "$out" "as before"
check "it says authentication is off" "$out" "etcd authentication, which this run turned off, is not on again"
check "and what to do" "$out" "docker compose -p pipeshub-ai restart pipeshub-ai"
work="$TMP_ROOT/et-both-down"; etcd_case "$work"; printf '#!/usr/bin/env bash\n[[ "$*" != *--no-pull* ]] || exit 1\n' >"$work/install.sh"
BAD_TAG=1.0.0 PATH="$quick:$PATH" etcd_rollback "$work"
check "the newer release does not come up either: authentication is off until it starts" "$out" "etcd authentication stays off until 9.9.9 starts"
work="$TMP_ROOT/et-left"; etcd_case "$work"; chmod 555 "$work/.pipeshub-releases"; etcd_rollback "$work"; chmod 755 "$work/.pipeshub-releases"
check "stopped after authentication went off: the app is started again" "$out" "PipesHub (9.9.9) is started again"
check "and that turns it on again is said" "$out" "It turns etcd authentication on again as it starts"
work="$TMP_ROOT/et-said"; etcd_case "$work"; etcd_rollback "$work"
check "at the disable: says what turns it on if the run stops here" "$out" "If this run stops before 1.0.0 runs, ./install.sh starts this release again, which turns it back on"

work="$TMP_ROOT/et-dry"; etcd_case "$work"; : >"$DOCKER_LOG"
out="$(cd "$work" && HAVE="pipeshubai/pipeshub-ai:1.0.0 pipeshubai/pipeshub-sandbox:1.0.0" bash ./rollback.sh --dry-run 1.0.0 </dev/null 2>&1)" || true
check "a dry run says authentication would be turned off" "$out" "would turn etcd authentication off"
refute "and stops nothing" "$(cat "$DOCKER_LOG")" "stop appid"
work="$TMP_ROOT/et-has"; etcd_case "$work"; printf '# compose 1.0.0\nservices:\n  etcd-tls:\n' >"$work/.pipeshub-releases/v1.0.0/docker-compose.yml"
etcd_rollback "$work"
check_exact "a target that has etcd-tls: rolled back" "$rc" 0
refute "and authentication is left on" "$(cat "$DOCKER_LOG")" "auth "
printf 'format=1\nkey-value=redis\n' >"$TMP_ROOT/record-redis"; printf 'format=1\nkey-value=etcd\n' >"$TMP_ROOT/record-etcd"
work="$TMP_ROOT/et-redis"; etcd_case "$work" redis; STORE_RECORD="$TMP_ROOT/record-redis" etcd_rollback "$work"
refute "on Redis, whatever etcd left behind: nothing is done to etcd" "$rc $(cat "$DOCKER_LOG")" "auth "
work="$TMP_ROOT/et-rec"; etcd_case "$work" redis; STORE_RECORD="$TMP_ROOT/record-etcd" etcd_rollback "$work"
check "the record in use says etcd: turned off" "$(cat "$DOCKER_LOG")" "auth disable"

echo "== Exit status follows health =="
work="$TMP_ROOT/health"; new_install "$work"
HEALTHY=0 run_in "$work" --yes
check_exact "an unhealthy app: status 1" "$rc" 1
HEALTHY=0 PIPESHUB_ALLOW_UNHEALTHY=1 run_in "$work" --yes
check_exact "PIPESHUB_ALLOW_UNHEALTHY=1: status 0" "$rc" 0
HEALTHY=0 PIPESHUB_ALLOW_UNHEALTHY=1 PIPESHUB_REQUIRE_HEALTHY=1 run_in "$work" --yes
check_exact "rollback's and the helper's demand wins" "$rc" 1

echo "== The closing text says that PipesHub did not become ready when a container keeps restarting =="
work="$TMP_ROOT/crash-banner"; new_install "$work"
CRASHER=1 HEALTHY=0 HEALTH_WAIT_SECS=1 run_in "$work" --yes
check_exact "status 1" "$rc" 1
check "says that it did not become ready" "$out" "PipesHub did not become ready"
check "and which container, and how often it restarted" "$out" "pipeshub-ai-mongodb-1 restarted 7 times during this run"
refute "not what it is doing now, which nothing looked at" "$out" "pipeshub-ai-mongodb-1 keeps restarting"
check "with its log command" "$out" "docker logs --tail 50 pipeshub-ai-mongodb-1"
refute "not that containers are running" "$out" "containers are running"
refute "nor that waiting will help" "$out" "Open the URL below in a few minutes"
HEALTHY=0 HEALTH_WAIT_SECS=1 run_in "$work" --yes
check "with nothing restarting it is only not ready yet" "$out" "not confirmed ready yet"

echo "== A store that is not ready when the start fails =="
# STORE_STATES: "service=status health restarts exit-code" for each store that has a container.
work="$TMP_ROOT/slow-store"; new_install "$work"
UP_FAILS=1 STORE_STATES="neo4j=running unhealthy 0 0;redis=running healthy 0 0" run_in "$work" --yes
check_exact "the run fails" "$rc" 1
check "naming the slow store" "$out" "neo4j is not ready yet"
check "saying nothing was deleted" "$out" "Nothing was deleted"
check "and to run the same command again" "$out" "run the same command again: it carries on from here"
check "ending with that" "$out" "Run the same command again once they show healthy."
refute "not with an error to fix" "$out" "Fix the error above"
check "with the command that shows its progress" "$out" "logs -f neo4j"
refute "a healthy store is not named" "$out" "redis is not ready"
refute "and it is not called a crash" "$out" "keeps stopping"
UP_FAILS=1 STORE_STATES="neo4j=running starting 0 0;mongodb=restarting starting 4 14" run_in "$work" --yes
check "a store in a restart loop is named with its exit code" "$out" "mongodb keeps stopping (restarted 4 times, last exit code 14)"
check "as a failure, not slowness" "$out" "not only slow"
check "with an error to fix, though another is only slow" "$out" "Fix the error above and re-run install.sh."
refute "and is not told to just wait" "$out" "mongodb is not ready yet"
UP_FAILS=1 STORE_STATES="redis=running starting 2 0" run_in "$work" --yes
check "one that is running again after restarts too" "$out" "redis keeps stopping (restarted 2 times)"
UP_FAILS=1 STORE_STATES="postgres=exited unhealthy 0 137" run_in "$work" --yes
check "an exited store too" "$out" "postgres keeps stopping (exit code 137)"
UP_FAILS=1 STORE_STATES="redis=running healthy 3 0" run_in "$work" --yes
refute "a store that restarted earlier and is healthy now is not named" "$out" "redis keeps stopping"
UP_FAILS=1 run_in "$work" --yes
check_exact "with no store containers the run still just fails" "$rc" 1
refute "and names none" "$out" "is not ready yet"
STORE_PS_FAILS=1 UP_FAILS=1 STORE_STATES="neo4j=running unhealthy 0 0" run_in "$work" --yes
check_exact "Docker not answering for a store: still status 1" "$rc" 1
check "and the run still says what to do" "$out" "Fix the error above and re-run install.sh."
UP_FAILS=1 STORE_STATES="kafka-1=created none 0 0;etcd=paused healthy 0 0" run_in "$work" --yes
check "a store that was never started is named" "$out" "kafka-1 was created but never started"
check "a paused one too, whatever its last health was" "$out" "etcd is paused"
check "with the command that resumes it" "$out" "unpause etcd"
refute "neither is called slow" "$out" "is not ready yet"
refute "nor a crash" "$out" "keeps stopping"
check "and there is something to fix" "$out" "Fix the error above"
UP_FAILS=1 STORE_STATES="neo4j=running starting 0 0" run_in "$work" --yes
check "a store still starting is not what failed the start" "$out" "Fix the error above"
# A store that is healthy again is not evidence of why `up` failed: a taken port or a missing image look the same. Its
# health log keeps checks that timed out ("-TT-") from before, so those are not evidence either.
UP_FAILS=1 STORE_STATES="mongodb=running healthy 0 0 t1 -TT-" run_in "$work" --yes
check "every store healthy: there is something to fix" "$out" "Fix the error above"
refute "and no store is blamed for having been slow" "$out" "too slowly"
UP_FAILS=1 STORE_STATES="neo4j=running unhealthy 0 0;redis=paused healthy 0 0" run_in "$work" --yes
check "a slow store beside a paused one: there is something to fix" "$out" "Fix the error above"
refute "waiting is not enough then" "$out" "once they show healthy"
: >"$DOCKER_LOG"
UP_FAILS=1 run_in "$work" --yes
check "before the start: how long a database may take" "$out" "up to 4 minutes"
check "that a crash is reported sooner" "$out" "one that crashes is reported sooner"
spaced="$TMP_ROOT/slow store"; new_install "$spaced"
UP_FAILS=1 STORE_STATES="neo4j=running unhealthy 0 0;mongodb=exited unhealthy 0 1" run_in "$spaced" --yes
quoted="$(printf '%q' "$(cd "$spaced" && pwd)/.env")"
check "a folder with a space: the progress command can be pasted" "$out" "--env-file ${quoted} logs -f neo4j"
check "and the one for a failure" "$out" "--env-file ${quoted} logs mongodb"
built="$TMP_ROOT/slow-build/deployment/docker-compose"; new_install "$built"
: >"$TMP_ROOT/slow-build/Dockerfile"; cp "$COMPOSE_DIR/docker-compose.build.neo4j.yml" "$built/"
UP_FAILS=1 STORE_STATES="neo4j=running unhealthy 0 0" run_in "$built" --build --yes
check_exact "a source build that cannot start: status 1" "$rc" 1
check "it was a build" "$(cat "$DOCKER_LOG")" " up -d --build"
check "it names the slow store" "$out" "neo4j is not ready yet"
check "and says how long one may take" "$out" "up to 4 minutes"
# Containers from before the run keep a lifetime count of restarts.
work="$TMP_ROOT/old-restarts"; new_install "$work"
UP_FAILS=1 BASE_STATES="neo4j=3 true t1" STORE_STATES="neo4j=running unhealthy 3 0 t1" run_in "$work" --yes
check "restarts from before this run are not a crash loop" "$out" "neo4j is not ready yet"
refute "and are not reported" "$out" "keeps stopping"
UP_FAILS=1 BASE_STATES="neo4j=3 true t1" STORE_STATES="neo4j=running starting 5 0 t2" run_in "$work" --yes
check "only those since it started are" "$out" "neo4j keeps stopping (restarted 2 times)"
UP_FAILS=1 BASE_STATES="neo4j=7 false t1" STORE_STATES="neo4j=running starting 2 0 t2" run_in "$work" --yes
check "a container that was stopped counts from its start" "$out" "neo4j keeps stopping (restarted 2 times)"
# The broker switch and MongoDB's fixes start containers too, and wait for stores.
PIPESHUB_AGENT_HARNESS=on UP_ECHO=1 UP_FAILS=1 run_in "$work" --upgrade --yes
check "a start before the main one happens here" "$out" "Starting the sandbox broker"
refute "and the wait is announced before anything starts" "${out%%up to 4 minutes*}" "UP-CALLED"

echo "== While a start waits for a store =="
# The installer speaks every 30 seconds; a copy with 1 s is what the stand-in can wait for.
soon() { sed 's/local after=30 every=30 /local after=1 every=1 /' "$1/install.sh" >"$1/i" && mv "$1/i" "$1/install.sh"; }
waiting="neo4j=running starting 0 0 t1;redis=running healthy 0 0 t1;mongodb=restarting starting 2 1 t1;etcd=paused healthy 0 0 t1"
work="$TMP_ROOT/waiting"; new_install "$work"; soon "$work"
check_exact "the copy is the quick one" "$(grep -c 'local after=1 every=1 ' "$work/install.sh")" 1
UP_SECS=4 UP_FAILS=1 STORE_STATES="$waiting" run_in "$work" --yes
check_exact "the status of the start is unchanged" "$rc" 1
check "a store that is not healthy is named, with how long of how long" "$out" "Waiting for neo4j: 0m0"
check "with the limit" "$out" "of up to 4m00s"
check "and the command for its log" "$out" "logs -f neo4j"
check_exact "said once for it" "$(grep -c 'Its log: .* logs -f neo4j' <<<"$out")" 1
check "a restarting one as such" "$out" "Waiting for mongodb: it keeps restarting (restarted 2 times"
check "a paused one as such" "$out" "etcd is paused"
refute "a healthy one is not named" "$out" "Waiting for redis"
refute "no log line is printed" "$out" "log line for neo4j"
refute "no cursor control" "$(grep 'Waiting for' <<<"$out")" $'\033['"[0-9;]*[A-HJK]"
UP_SECS=4 HEALTHY=1 STORE_STATES="neo4j=running starting 0 0 t1" run_in "$work" --yes
check_exact "a start that succeeds still exits 0" "$rc" 0
check "having said what it waited for" "$out" "Waiting for neo4j: "
work="$TMP_ROOT/waiting-short"; new_install "$work"
UP_SECS=3 UP_FAILS=1 STORE_STATES="$waiting" run_in "$work" --yes
refute "a start under 30 seconds is quiet" "$out" "Waiting for "
refute "about every store" "$out" "keeps restarting"

# The words, at the times they are said.
words="$TMP_ROOT/words.sh"
fn_text() { awk -v start="$1() {" 'index($0, start) == 1 { on = 1; if (/}$/) { print; exit } } on { print } on && /^}/ { exit }' "$INSTALLER"; }
{ printf 'set -euo pipefail\n'
  grep '^STORE_START_SECONDS=' "$INSTALLER"
  fn_text duration_shown; fn_text report_waiting_stores
  printf '%s\n' 'compose_shown() { echo "docker compose"; }' 'warn() { echo "! $*"; }' 'info() { echo "> $*"; }' \
    'store_states() { printf "%s\n" "neo4j running starting 0 0" "kafka-1 ${KAFKA} 0 0"; }' \
    'for at in 30 90 240 270; do KAFKA="created none"; (( at < 240 )) || KAFKA="running starting"; echo "@$at"; report_waiting_stores "$at"; done'
} >"$words"
got="$(bash "$words" 2>&1)" || true
check_exact "each store's own time, the log command once, and no promise of when it ends" "$got" "@30
! Waiting for neo4j: 0m30s of up to 4m00s
>   Its log: docker compose logs -f neo4j
@90
! Waiting for neo4j: 1m30s of up to 4m00s
@240
! Waiting for neo4j: 4m00s, over its 4m00s. The start will fail soon unless it answers.
! Waiting for kafka-1: 2m30s of up to 4m00s
>   Its log: docker compose logs -f kafka-1
@270
! Waiting for neo4j: 4m30s, over its 4m00s. The start will fail soon unless it answers.
! Waiting for kafka-1: 3m00s of up to 4m00s"

echo "== The watch on a start leaves nothing behind =="
watch_script="$TMP_ROOT/watched.sh"
{ printf 'set -euo pipefail\n'
  for f in with_store_watch watch_stores stop_watch guard_watch; do fn_text "$f" | sed 's/local after=30 every=30 /local after=1 every=1 /'; done
  printf '%s\n' 'report_waiting_stores() { echo "waiting ${1}s"; [[ -z "${PROBE_FAILS:-}" ]] || { false; exit 9; }; }' \
    'rc=0; with_store_watch bash -c "$UP" -- --progress "${MODE:-plain}" || rc=$?' \
    'echo "rc=$rc jobs=$(jobs -p)"'
} >"$watch_script"
# Without pgrep every "nothing is left" below would pass unseen.
command -v pgrep >/dev/null || fail "pgrep is needed to check what a watch leaves behind"
left() { sleep 2; pgrep -f "$watch_script" | tr '\n' ' '; }
got="$(UP='sleep 3; echo from-up; exit 7' bash "$watch_script" 2>"$TMP_ROOT/watch.err")"
check_exact "status and output are the command's own" "$got" "$(printf 'from-up\nrc=7 jobs=')"
check "what it says goes to stderr" "$(cat "$TMP_ROOT/watch.err")" "waiting "
check_exact "and nothing is left" "$(left)" ""
got="$(PROBE_FAILS=1 UP='sleep 3; echo ok' bash "$watch_script" 2>/dev/null)"
check_exact "a probe that fails changes nothing" "$got" "$(printf 'ok\nrc=0 jobs=')"
got="$(MODE=tty UP='sleep 3; echo ok' bash "$watch_script" 2>&1)"
check_exact "nothing is printed into Compose's redrawn display" "$got" "$(printf 'ok\nrc=0 jobs=')"
# Ctrl-C goes to the whole process group; the watch, a background job, ignores it and has to see the script gone.
set -m
UP='sleep 30' bash "$watch_script" >/dev/null 2>&1 &
group=$!
set +m
sleep 2; kill -INT -- "-$group" 2>/dev/null; wait "$group" 2>/dev/null || true
check_exact "after Ctrl-C nothing is left" "$(left)" ""
set -m
UP='sleep 30' bash "$watch_script" >/dev/null 2>&1 &
group=$!
set +m
sleep 2; kill -KILL "$group" 2>/dev/null; wait "$group" 2>/dev/null || true
check_exact "and after the script is killed the watch ends too" "$(left)" ""
kill -KILL -- "-$group" 2>/dev/null || true   # the stand-in's own sleep, started here

# A start that ends at once stops the watch before it has settled; it must not run what the script does on exit.
quick="$TMP_ROOT/quick.sh"
{ printf 'set -euo pipefail\n'
  for f in with_store_watch watch_stores stop_watch guard_watch; do fn_text "$f"; done
  printf '%s\n' 'report_waiting_stores() { :; }' "trap 'echo left >>\"$TMP_ROOT/quick.log\"' EXIT" \
    'for i in {1..100}; do with_store_watch true --progress plain; done'
} >"$quick"
: >"$TMP_ROOT/quick.log"
bash "$quick" 2>"$TMP_ROOT/quick.err"
check_exact "the script's own exit work runs once, however fast the starts end" "$(grep -c left "$TMP_ROOT/quick.log")" 1
check_exact "and stopping the watch says nothing" "$(cat "$TMP_ROOT/quick.err")" ""

# The start ends while the watch is waiting for Docker to answer: the question ends with the watch, so that nothing holds
# the output of whoever called the installer. Nothing else the script started is touched.
slow="$TMP_ROOT/slow-probe.sh"
{ printf 'set -euo pipefail\n'
  grep '^STORE_START_SECONDS=' "$INSTALLER"
  for f in duration_shown store_states restarts_this_run report_waiting_stores stop_watch guard_watch with_store_watch watch_stores; do
    fn_text "$f" | sed 's/local after=30 every=30 /local after=1 every=1 /'
  done
  printf '%s\n' 'compose_shown() { echo "docker compose"; }; warn() { :; }; info() { :; }' \
    "docker() { bash -c 'echo \$\$ >>\"$TMP_ROOT/asked\"; exec sleep 20'; }" \
    'COMPOSE_FILES=(-f c.yml); PROJECT_NAME=p; ENV_FILE=e' 'sleep 30 >/dev/null 2>&1 &' 'other=$!' \
    'with_store_watch bash -c "sleep 3" -- --progress plain' \
    'kill -0 "$other" && echo "the other one runs"' 'kill "$other"'
} >"$slow"
: >"$TMP_ROOT/asked"
began=$SECONDS
got="$(bash "$slow" 2>&1)"
check_exact "a Docker that does not answer holds nothing of the caller's" "$(( SECONDS - began < 12 )) [$got]" "1 [the other one runs]"
running=""; for p in $(cat "$TMP_ROOT/asked"); do kill -0 "$p" 2>/dev/null && running+="$p "; done
check_exact "Docker was asked, and no question is left" "$([[ -s "$TMP_ROOT/asked" ]] && echo asked) [$running]" "asked []"
# The installer itself is killed while the watch waits for Docker: nothing of it is left to hold the caller's output.
sed 's/^with_store_watch bash -c .*/with_store_watch bash -c "exec sleep 15 >\/dev\/null 2>\&1" -- --progress plain/' "$slow" >"$TMP_ROOT/killed.sh"
: >"$TMP_ROOT/asked"
began=$SECONDS
got="$(bash "$TMP_ROOT/killed.sh" 2>&1 >/dev/null & script=$!; sleep 4; kill -KILL "$script" 2>/dev/null; wait "$script" 2>/dev/null)" || true
check_exact "killed while Docker does not answer: the caller's output closes" "$(( SECONDS - began < 12 ))" 1
running=""; for p in $(cat "$TMP_ROOT/asked"); do kill -0 "$p" 2>/dev/null && running+="$p "; done
check_exact "and the question is gone" "$([[ -s "$TMP_ROOT/asked" ]] && echo asked) [$running]" "asked []"

echo "== A start on a terminal =="
terminal_script="$TMP_ROOT/terminal.sh"
{ printf 'set -euo pipefail\n'
  for f in compose_up _compose_start stop_if_interrupted; do fn_text "$f"; done
  printf '%s\n' 'with_store_watch() { echo "watched: $*"; "$@"; }' 'mark_started() { :; }' 'warn() { echo "! $*"; }' "SCRIPT_DIR=$TMP_ROOT/terminal" \
    'docker() { echo "docker $*"; [[ " $* " != *" create "* ]] || return "${CREATE_RC:-0}"; return "${UP_RC:-0}"; }' \
    '_PROGRESS=(--progress "${MODE:-tty}"); _UP_ARGS=(--no-build); COMPOSE_FILES=(-f c.yml); PROJECT_NAME=p; ENV_FILE=e' \
    'rc=0; compose_up || rc=$?; echo "rc=$rc"'
} >"$terminal_script"
base="compose --progress tty -f c.yml -p p --env-file e"
plain="compose --progress plain -f c.yml -p p --env-file e"
check_exact "images and containers with Compose's display, then a start that can be spoken beside" \
  "$(bash "$terminal_script" 2>&1)" "$(printf 'docker %s create --no-build\nwatched: docker %s up -d --no-build\ndocker %s up -d --no-build\nrc=0' "$base" "$plain" "$plain")"
check_exact "a create that fails leaves the start as it was, to report it" \
  "$(CREATE_RC=1 UP_RC=3 bash "$terminal_script" 2>&1 | grep -v '^! ')" "$(printf 'docker %s create --no-build\nwatched: docker %s up -d --no-build\ndocker %s up -d --no-build\nrc=3' "$base" "$base" "$base")"
check "and says why it is tried again" "$(CREATE_RC=1 bash "$terminal_script" 2>&1)" "Trying once more as part of the start"
rc=0; out="$(CREATE_RC=143 bash "$terminal_script" 2>&1)" || rc=$?
check_exact "a create stopped with TERM is not followed by a start" \
  "$rc $(grep -v '^! ' <<<"$out")" "$(printf '143 docker %s create --no-build' "$base")"
check_exact "captured output: no create" \
  "$(MODE=plain bash "$terminal_script" 2>&1)" "$(printf 'watched: docker %s up -d --no-build\ndocker %s up -d --no-build\nrc=0' "$plain" "$plain")"

echo "== Ctrl-C during a start =="
# On a real terminal, with a `docker` that handles the signal itself and exits 130, as Compose does: the shell then
# goes on, unless the installer looks at the status.
int="$TMP_ROOT/interrupt"; mkdir -p "$int/bin"
cat >"$int/bin/docker" <<'FAKE'
#!/usr/bin/env python3
import os, signal, subprocess, sys, time
verb = next(a for a in sys.argv[1:] if a in ("create", "up"))
with open(os.environ["CALLS"], "a") as calls:
    calls.write(verb + "\n")
if verb == os.environ["STOP_AT"]:
    signal.signal(signal.SIGINT, lambda *_: sys.exit(int(os.environ.get("STOP_STATUS", "130"))))
    time.sleep(1)
    # ps, not pgrep: macOS leaves the caller's ancestors, the script itself among them, out of pgrep.
    running = subprocess.run(["ps", "-A", "-o", "command="], capture_output=True, text=True).stdout.splitlines()
    with open(os.environ["CALLS"] + ".shells", "w") as shells:
        shells.write("%d\n" % running.count("bash " + os.environ["SCRIPT"]))
    print("WORKING", flush=True)
    time.sleep(60)
FAKE
chmod +x "$int/bin/docker"
{ printf 'set -euo pipefail\n'
  for f in compose_up _compose_start compose_up_with_mongo_heal stop_if_interrupted with_store_watch watch_stores stop_watch guard_watch; do fn_text "$f"; done
  printf '%s\n' 'mark_started() { :; }; report_waiting_stores() { :; }; compose_logs_tail() { :; }' \
    'warn() { echo "! $*"; }; error() { echo "x $*"; }; success() { :; }' \
    'apply_mongo_rseq_tunable() { echo REPAIR; return 1; }; repair_redis_aof() { echo REPAIR; return 1; }' \
    "SCRIPT_DIR=$int; _PROGRESS=(--progress tty); _UP_ARGS=(); COMPOSE_FILES=(-f c.yml); PROJECT_NAME=p; ENV_FILE=e" \
    'compose_up_with_mongo_heal up || true; echo "WENT-ON"'
} >"$int/run.sh"
ctrl_c() { # args: the step it is pressed in
  : >"$int/calls"
  PATH="$int/bin:$PATH" CALLS="$int/calls" SCRIPT="$int/run.sh" STOP_AT="$1" python3 -I - "$int/run.sh" <<'PTY'
import os, pty, select, signal, sys, time
pid, fd = pty.fork()
if pid == 0:
    os.execvp("bash", ["bash", sys.argv[1]])
seen, sent, deadline = b"", False, time.time() + 30
while time.time() < deadline:
    if select.select([fd], [], [], 1)[0]:
        try:
            data = os.read(fd, 4096)
        except OSError:
            break
        if not data:
            break
        seen += data
    if not sent and b"WORKING" in seen:
        os.write(fd, b"\x03")
        sent = True
else:
    os.killpg(pid, signal.SIGKILL)
status = os.waitpid(pid, 0)[1]
print(seen.decode(errors="replace").replace("\r", ""))
print("status=%d" % (os.WEXITSTATUS(status) if os.WIFEXITED(status) else 128 + os.WTERMSIG(status)))
PTY
}
for step in create up; do
  got="$(ctrl_c "$step")"
  check "Ctrl-C in ${step} ends the run with its status" "$got" "status=130"
  check_exact "and nothing is started after it (${step})" "$(tr '\n' ' ' <"$int/calls")" "$([[ $step == create ]] && echo 'create ' || echo 'create up ')"
  refute "no repair is tried (${step})" "$got" "REPAIR"
  refute "and the run does not go on (${step})" "$got" "WENT-ON"
  got="$(STOP_STATUS=1 ctrl_c "$step")"
  check "Ctrl-C in ${step} that Docker answers with another status still stops the run" "$got" "status=130"
  check_exact "with nothing started after it (${step})" "$(tr '\n' ' ' <"$int/calls")" "$([[ $step == create ]] && echo 'create ' || echo 'create up ')"
  refute "and no retry or repair (${step})" "$got" "REPAIR"
  # The script itself, and during the start the watch and its guard: none of them outlives it.
  check_exact "the watch and its guard run beside the start only (${step})" \
    "$(cat "$int/calls.shells")" "$([[ $step == create ]] && echo 1 || echo 3)"
  sleep 3
  check_exact "and neither is left after Ctrl-C (${step})" "$(ps -A -o command= | grep -cxF "bash $int/run.sh" || true)" 0
done

echo "== A stopped start ends the installer, whichever step started it =="
stopped="$TMP_ROOT/stopped.sh"
{ printf 'set -euo pipefail\n'
  for f in compose_up _compose_start stop_if_interrupted migrate_sandbox_to_broker; do fn_text "$f"; done
  printf '%s\n' 'mark_started() { :; }; with_store_watch() { "$@"; }; docker() { echo "compose output"; return "${UP_RC:-0}"; }' \
    'info() { :; }; success() { :; }; warn() { echo "! $*"; }; wait_service_healthy() { return 0; }' \
    'persist_env_var() { echo "saved $1=$2"; }; sync_docker_proxy_app_token() { :; }; remove_legacy_socket_proxies() { :; }' \
    "SCRIPT_DIR=$TMP_ROOT/stopped; _PROGRESS=(--progress plain); _UP_ARGS=(); COMPOSE_FILES=(-f c.yml); PROJECT_NAME=p; ENV_FILE=e" \
    "COMPOSE_FILES_SHOWN='-f c.yml'; SANDBOX_BROKER_WAIT_SECS=1; RELEASED_NOTE='a container was removed'" \
    '"$@"; echo "WENT-ON"'
} >"$stopped"
for code in 130 143; do
  rc=0; out="$(UP_RC=$code bash "$stopped" migrate_sandbox_to_broker 2>&1)" || rc=$?
  check_exact "the move to the sandbox broker, stopped with ${code}: that status" "$rc" "$code"
  refute "no setting is saved and nothing goes on (${code})" "$out" "saved SANDBOX_MODE"
  refute "nothing goes on (${code})" "$out" "WENT-ON"
  rc=0; out="$(UP_RC=$code bash "$stopped" compose_up --quiet 2>&1)" || rc=$?
  check_exact "a quiet restart, stopped with ${code}: that status" "$rc" "$code"
  check "and it still says what was removed (${code})" "$out" "a container was removed"
  refute "without Compose's output (${code})" "$out" "compose output"
done
check_exact "a quiet restart that fails is only a failure" "$(UP_RC=1 bash "$stopped" eval 'compose_up --quiet || echo failed' 2>&1)" "$(printf 'failed\nWENT-ON')"
check_exact "nobody throws away what compose_up says" "$(grep -cE 'compose_up[^|&;]*>' "$INSTALLER" || true)" 0

echo "== The watch beside a quick start leaves nothing on the screen =="
quick="$TMP_ROOT/quick.sh"
{ printf 'set -euo pipefail\n'
  for f in with_store_watch guard_watch stop_watch; do fn_text "$f"; done
  printf '%s\n' 'watch_stores() { while :; do sleep 1; done; }' \
    'for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do with_store_watch true --progress plain; done'
} >"$quick"
check_exact "twenty quick starts: nothing on stderr" "$(bash "$quick" 2>&1)" ""

echo "== The watch and what it runs are ended on a machine without ps =="
if [[ -r /proc/self/stat ]]; then
  nops="$TMP_ROOT/nops.sh"
  { printf 'set -euo pipefail\n'; fn_text stop_watch
    printf '%s\n' 'ps() { return 127; }' '( sleep 30 & echo $! >"$1"; wait ) &' 'tree=$!; sleep 1; stop_watch "$tree"; sleep 1' \
      'kill -0 "$(cat "$1")" 2>/dev/null && echo left || echo gone'
  } >"$nops"
  check_exact "the command the watch was waiting for is gone too" "$(bash "$nops" "$TMP_ROOT/nops.pid" 2>/dev/null)" gone
else
  echo "  skip - no /proc here (macOS always has ps)"
fi

echo "== After a failed start, a store that only waited is told apart from one Docker could not start =="
unready="$TMP_ROOT/unready.sh"
{ printf 'set -euo pipefail\n'
  for f in report_unready_stores start_failed_advice; do fn_text "$f"; done
  printf '%s\n' 'compose_shown() { echo "docker compose"; }; store_states() { printf "%s\n" "kafka-1 created none 0 ${KAFKA_CODE}" "zookeeper running unhealthy 0 0"; }' \
    'warn() { echo "! $*"; }; error() { echo "x $*"; }; STORE_START_SECONDS=240; PROJECT_NAME=p' \
    'report_unready_stores; start_failed_advice'
} >"$unready"
# Exit code 0: it waited. 128, as Docker records a published port that is taken: Docker could not start it.
got="$(KAFKA_CODE=0 bash "$unready" 2>&1)"
check "slow store and one waiting for it: run the same command again" "$(tail -1 <<<"$got")" "once they show healthy"
check "the waiting one is said to have waited" "$got" "kafka-1 was created but never started: it was waiting"
refute "not that Docker could not start it" "$got" "Docker could not start"
got="$(KAFKA_CODE=128 bash "$unready" 2>&1)"
check "slow store and one Docker could not start: fix the error" "$(tail -1 <<<"$got")" "Fix the error above"
check "which is named as such, with the code" "$got" "Docker could not start kafka-1 (exit code 128)"
refute "and not said to have waited" "$got" "it was waiting"

echo "== A MongoDB conversion is given longer than other starts =="
conv="$TMP_ROOT/convert"; mkdir -p "$conv"
{ printf 'set -euo pipefail\n'
  for f in migrate_mongo_to_replset wait_for_converted_mongo stop_if_interrupted mongo_counts_js; do fn_text "$f"; done
  printf '%s\n' "ENV_FILE=$conv/.env; PROJECT_NAME=p; COMPOSE_FILE=c.yml; COMPOSE_FILES=(-f c.yml); COMPOSE_FILES_SHOWN='-f c.yml'; FLAG_YES=true" \
    "MONGO_BACKUP_DIR=$conv/backups; BOLD=''; RESET=''; $(grep '^MONGO_CONVERT_WAIT_SECS=' "$INSTALLER")" \
    'info() { echo "> $*"; }; success() { echo "+ $*"; }; warn() { echo "! $*"; }; error() { echo "x $*"; }; die() { error "$*"; exit 1; }' \
    'external_store_override() { return 1; }; volume_exists() { return 0; }; project_has_mongodb() { return 0; }' \
    'mongo_probe_name() { echo probe; }; start_mongo_probe() { return 0; }; stop_mongo_probe() { :; }' \
    'mongo_container_ids() { echo c1; }; sleep() { SECONDS=$((SECONDS + $1)); }; mark_started() { echo MARKED; }' \
    "date() { if [[ \"\$1\" == +%s && -n \"\${DATE_JUMPS:-}\" && -e $conv/counted ]]; then echo \$(( \$(command date +%s) + 86400 )); else command date \"\$@\"; fi; }" \
    'docker() { case "$*" in' \
    '  "inspect -f {{join"*) echo mongod ;;' \
    '  "inspect -f {{.State.Status}}"*) if (( SECONDS < ${HEALTHY_AT:-0} )); then echo "${STATE:-running unhealthy 0}"; else echo "running healthy 0"; fi ;;' \
    '  *replset.countDocuments*) echo 0 ;;' \
    '  *mongodump*) echo dump ;;' \
    "  \"exec probe mongosh\"*) node $conv/mongosh.js \"\${!#}\" \"\${BEFORE:-$conv/base.json}\" ;;" \
    '  *"config --images"*) echo mongo:8 ;;' \
    '  *" up -d mongodb") echo STARTING; [[ -z "${HOLD_UP:-}" ]] || python3 -I -c "$HOLD_UP"; return "${UP_RC:-0}" ;;' \
    "  *\"exec -T mongodb\"*) : >$conv/counted; node $conv/mongosh.js \"\${!#}\" \"\${AFTER:-$conv/base.json}\" ;;" \
    '  esac; }' \
    'migrate_mongo_to_replset'
} >"$conv/run.sh"
# mongosh's db over a JSON file of collections, matching as MongoDB's documentation says: $lte on a date matches a date,
# or an array holding one, and never a missing field; a TTL index expires by the earliest date of an array.
cat >"$conv/mongosh.js" <<'JS'
const [, , script, file] = process.argv;
const data = JSON.parse(require("fs").readFileSync(file, "utf8"));
const at = (v) => v && typeof v === "object" && "ago" in v ? new Date(Date.now() - v.ago * 1000) : v;
const match = (doc, q) => Object.entries(q).every(([k, want]) => {
  if (k === "$nor") return !want.some((sub) => match(doc, sub));
  if (k === "$and") return want.every((sub) => match(doc, sub));
  const got = [].concat(doc[k] === undefined ? [] : doc[k]).map(at);
  if (want && want.$lte instanceof Date) return got.some((v) => v instanceof Date && v <= want.$lte);
  return got.includes(want);
});
const collection = (c) => ({
  getIndexes: () => c.indexes || [],
  countDocuments: (q = {}) => c.docs.filter((d) => match(d, q)).length,
});
const database = (name) => ({
  auth() {},
  getCollectionInfos: () => Object.keys(data).filter((n) => n.startsWith(name + "."))
    .map((n) => ({name: n.slice(name.length + 1), options: data[n].options || {}})),
  getCollection: (coll) => collection(data[name + "." + coll]),
});
const db = {
  adminCommand: () => ({databases: [...new Set(Object.keys(data).map((n) => n.split(".")[0]))].map((name) => ({name}))}),
  getSiblingDB: database,
};
new Function("db", "print", script)(db, (text) => console.log(text));
JS
# A state of the database: the base one, changed. Ages are in seconds; the outbox keeps published events 7 days.
state() { # args: file python-statements-on-d
  python3 -I -c '
import json, sys
day = 86400
ttl = lambda field, seconds, **more: dict({"key": {field: 1}, "expireAfterSeconds": seconds}, **more)
d = {
    "app.users": {"docs": [{"n": 1}, {"n": 2}, {"n": 3}]},
    "app.outboxevents": {
        "indexes": [ttl("publishedAt", 7 * day, partialFilterExpression={"status": "published"})],
        "docs": [{"status": "pending"}, {"status": "failed"},
                 {"status": "published", "publishedAt": {"ago": day}},
                 {"status": "published", "publishedAt": {"ago": 7 * day - 120}},
                 # Outside the partial filter, so never deleted however old the field is.
                 {"status": "failed", "publishedAt": {"ago": 30 * day}}]},
    "app.sessions": {"indexes": [ttl("expiresAt", 0)], "docs": [{"expiresAt": {"ago": -30 * day}}, {"expiresAt": {"ago": -60}}]},
    "app.seen": {"options": {"expireAfterSeconds": 3600}, "docs": [{"_id": {"ago": 0}}, {"_id": {"ago": 3500}}]},
    "app.ring": {"options": {"capped": True}, "docs": [{"n": 1}, {"n": 2}]},
}
exec(sys.argv[2])
json.dump(d, open(sys.argv[1], "w"))
' "$conv/$1" "$2"
}
state base.json ""
converting() { rm -f "$conv/counted"; rc=0; out="$(env "$@" bash "$conv/run.sh" 2>&1)" || rc=$?; }
compared() { state after.json "$1"; converting AFTER="$conv/after.json"; }
compared ""
check_exact "nothing changed: verified" "$rc $(grep -c '5 collections verified' <<<"$out")" "0 1"
compared 'del d["app.outboxevents"]["docs"][3]; del d["app.sessions"]["docs"][1]; del d["app.seen"]["docs"][1]'
check_exact "documents that expired during the wait are no difference" "$rc" 0
compared 'del d["app.outboxevents"]["docs"][0]'
check_exact "a lost pending outbox event fails" "$rc $(grep -c '^app.outboxevents 4' <<<"$out")" "1 1"
compared 'del d["app.outboxevents"]["docs"][2]'
check_exact "a lost published event far from its expiry fails" "$rc" 1
compared 'del d["app.outboxevents"]["docs"][4]'
check_exact "a lost old event the partial filter keeps fails" "$rc" 1
compared 'del d["app.sessions"]["docs"][0]'
check_exact "so does a lost session with a month left" "$rc" 1
compared 'del d["app.users"]["docs"][0]'
check_exact "a lost document where nothing expires fails" "$rc" 1
compared 'del d["app.ring"]["docs"][0]'
check_exact "a lost document of a capped collection fails: nothing writes to it here" "$rc" 1
compared 'del d["app.sessions"]'
check_exact "a collection that is gone fails" "$rc $(grep -c '^app.sessions 1' <<<"$out")" "1 1"
# The count ran past the moment the documents were counted up to: what expires may be gone by expiry.
late() { state after.json "$1"; converting AFTER="$conv/after.json" DATE_JUMPS=1; }
late 'del d["app.outboxevents"]["docs"][2]'
check_exact "counted too late: an expiring collection is not reported as a loss" "$rc" 0
check "but as one that could not be compared" "$out" "could not be compared"
check "and it is not counted as verified" "$out" "4 collections verified"
check "by name" "$out" "app.outboxevents"
late 'del d["app.users"]["docs"][0]'
check_exact "a collection without expiry is still compared" "$rc" 1
late 'del d["app.outboxevents"]'
check_exact "and an expiring one that is gone is still a loss" "$rc" 1
converting HEALTHY_AT=500
check_exact "healthy after 8 minutes: converted" "$rc" 0
check "and the collections are compared" "$out" "5 collections verified"
check "saying meanwhile how long it has waited" "$out" "Waiting for MongoDB"
converting HEALTHY_AT=100000
check "never healthy: the run fails once the time is up" "$rc:$out" "1:"
check "and says so" "$out" "did not become a writable replica-set primary"
converting HEALTHY_AT=100000 STATE="exited unhealthy 0"
check "one that has exited fails at once" "$rc:$out" "1:"
refute "without the wait" "$out" "Waiting for MongoDB"
converting HEALTHY_AT=100000 STATE="restarting unhealthy 4"
check "one that has restarted 4 times fails at once" "$rc:$out" "1:"
refute "without the wait either" "$out" "Waiting for MongoDB"
converting UP_RC=1
check "MongoDB was marked as started before it was started, so a failure keeps the new files" \
  "$(grep -oE 'MARKED|STARTING' <<<"$out" | tr '\n' ' ')" "MARKED STARTING "
converting UP_RC=130
check_exact "Ctrl-C while Compose starts it: status 130" "$rc" 130
refute "and no failure is reported" "$out" "did not become"

# ^C while `up` itself runs, answered as Docker does before its plugins are loaded: an error, and status 1.
hold='import signal,sys,time
signal.signal(signal.SIGINT, lambda *_: sys.exit(1))
print("WORKING", flush=True)
time.sleep(30)'
got="$(HOLD_UP="$hold" python3 -I - "$conv/run.sh" <<'PY'
import os, pty, select, signal, sys, time
pid, fd = pty.fork()
if pid == 0:
    os.execvp("bash", ["bash", sys.argv[1]])
seen, began, sent = b"", time.time(), False
while time.time() - began < 25:
    if select.select([fd], [], [], 1)[0]:
        try:
            data = os.read(fd, 4096)
        except OSError:
            break
        if not data:
            break
        seen += data
    if not sent and b"WORKING" in seen:
        os.write(fd, b"\x03")
        sent = True
else:
    os.killpg(pid, signal.SIGKILL)
status = os.waitpid(pid, 0)[1]
print(seen.decode(errors="replace").replace("\r", ""))
print("status=%d" % (os.WEXITSTATUS(status) if os.WIFEXITED(status) else 128 + os.WTERMSIG(status)))
PY
)"
check "Ctrl-C as the conversion's start begins, answered with status 1: still 130" "$got" "status=130"
refute "and no failed primary is reported" "$got" "did not become"

# On a terminal, ^C reaches the installer while it sleeps between two questions.
sed 's/sleep() { SECONDS=$((SECONDS + $1)); }; *//; s/sleep() { SECONDS=$((SECONDS + $1)); }/:/' "$conv/run.sh" >"$conv/tty.sh"
got="$(HEALTHY_AT=100000 python3 - "$conv/tty.sh" <<'PY'
import os, pty, select, signal, sys, time
pid, fd = pty.fork()
if pid == 0:
    os.execvp("bash", ["bash", sys.argv[1]])
seen, began, sent = b"", time.time(), False
while time.time() - began < 25:
    if not sent and time.time() - began > 4:
        os.write(fd, b"\x03"); sent = True
    if select.select([fd], [], [], 0.2)[0]:
        try:
            data = os.read(fd, 4096)
        except OSError:
            break
        if not data:
            break
        seen += data
done, status = os.waitpid(pid, os.WNOHANG)
if not done:
    os.kill(pid, signal.SIGKILL); _, status = os.waitpid(pid, 0)
code = os.WEXITSTATUS(status) if os.WIFEXITED(status) else 128 + os.WTERMSIG(status)
print(code, "failure-reported" if b"did not become" in seen else "quiet")
PY
)"
check_exact "Ctrl-C in the conversion's wait: status 130, no failure text" "$got" "130 quiet"

echo "== No .env line reaches what the installer works out for itself =="
inject="$TMP_ROOT/inject"; mkdir -p "$inject"
printf '%s\n' "_NOT_STARTED=' neo4j=BASH_VERSINFO[\$(touch\${IFS}$inject/ran)0]'" '_LOG_SHOWN=x' '_PRIVATE=1' 'KEPT=yes' >"$inject/.env"
{ printf 'set -euo pipefail\n'
  sed -n '/^# ── Reading \.env/,/^# The one-line installer and rollback.sh ask this/p' "$INSTALLER"
  grep '^STORE_START_SECONDS=' "$INSTALLER"
  for f in duration_shown report_waiting_stores; do fn_text "$f"; done
  printf '%s\n' 'compose_shown() { echo c; }; warn() { echo "$*"; }; info() { :; }' 'store_states() { echo "neo4j running starting 0 0 -"; }' \
    'load_env_file "$1"' 'echo "private=${_PRIVATE-unset} not_started=${_NOT_STARTED-unset} kept=${KEPT-unset}"' 'report_waiting_stores 5'
} >"$inject/run.sh"
out="$(bash "$inject/run.sh" "$inject/.env" 2>&1)" || true
check "a name of the installer's own is not taken from .env" "$out" "private=unset not_started=unset kept=yes"
[[ ! -e "$inject/ran" ]] && pass "so nothing in one is run" || fail "so nothing in one is run"
check "and the report is made" "$out" "Waiting for neo4j"

echo "== The report after a Redis log repair =="
repaired_report() { # args: service cut backup -> what the report says, the store running and not ready
  (
    eval "$(grep '^STORE_START_SECONDS=' "$INSTALLER")"
    eval "$(for f in compose_shown restarts_this_run store_states report_unready_stores; do
      awk -v start="$f() {" 'index($0, start) == 1 { on = 1 } on { print } on && /}$/ && (/^}/ || index($0, start) == 1) { exit }' "$INSTALLER"; done)"
    COMPOSE_FILES=(-f x.yml) COMPOSE_FILES_SHOWN="-f x.yml" PROJECT_NAME=p ENV_FILE=.env
    _RESTART_BASELINE="" _REDIS_AOF_CUT="$2" _REDIS_AOF_BACKUP="$3" only="$1"
    warn() { echo "$*"; }; error() { echo "$*"; }
    docker() { case "$1" in compose) [[ "${!#}" != "$only" ]] || echo c1 ;; inspect) echo "running unhealthy 0 0 t1" ;; esac; }
    report_unready_stores
  )
}
out="$(repaired_report redis 1528 /b/redis.tar)"
refute "after a cut, Redis is not said to be untouched" "$out" "Nothing was deleted"
check "it says what was cut" "$out" "1528 bytes"
check "and where the log as it was is" "$out" "/b/redis.tar"
out="$(repaired_report neo4j 1528 /b/redis.tar)"
check "another store's data is as it was" "$out" "Nothing was deleted: its data is where it was"
check "and the cut is still said" "$out" "/b/redis.tar"
out="$(repaired_report redis "" /b/redis.tar)"
check "a repair that failed says where the copy is" "$out" "tried to repair"
refute "and does not claim Redis is untouched" "$out" "Nothing was deleted"
out="$(repaired_report redis "" "")"
check "without a repair the assurance stands" "$out" "Nothing was deleted"
refute "and no repair is spoken of" "$out" "append-only"

echo "== .env is replaced whole, by rename =="
work="$TMP_ROOT/atomic"; new_install "$work"
mv "$work/.env" "$work/real.env"; ln -s real.env "$work/.env"; chmod 600 "$work/real.env"; cp "$work/real.env" "$work/env.before"
mkdir -p "$work/bin"
# A disk that fills while the new file is written: the write into the temporary file stops partway.
printf '#!/usr/bin/env bash\nif [[ $# -eq 0 ]]; then head -c 10; exit 1; fi\nexec /bin/cat "$@"\n' >"$work/bin/cat"; chmod +x "$work/bin/cat"
cat >"$work/fn.sh" <<'EOF'
die() { echo "DIE $*"; exit 1; }
for f in env_copy_left env_assignments write_env_file persist_env_var; do
  eval "$(awk -v start="$f() {" 'index($0, start) == 1 { on = 1 } on { print } on && /^}/ { exit }' "$1")"
done
ENV_FILE="$2"; persist_env_var COMPOSE_PROJECT_NAME "$3"
EOF
rc=0; out="$(PATH="$work/bin:$PATH" bash "$work/fn.sh" "$INSTALLER" "$work/.env" other 2>&1)" || rc=$?
check_exact "a write cut short stops the save" "$rc" 1
check_exact ".env is whole" "$(cmp -s "$work/real.env" "$work/env.before" && echo same)" same
check_exact "and no partial file is left" "$(cd "$work" && ls -A | grep -c 'env\.tmp')" 0
bash "$work/fn.sh" "$INSTALLER" "$work/.env" other >/dev/null 2>&1
[[ -L "$work/.env" ]] && pass "a linked .env stays a link" || fail "a linked .env stays a link"
check "its target takes the value" "$(cat "$work/real.env")" "COMPOSE_PROJECT_NAME=other"
check_exact "mode 600" "$(ls -l "$work/real.env" | cut -c1-10)" "-rw-------"
work="$TMP_ROOT/atomic-reconfigure"; new_install "$work"; chmod 600 "$work/.env"
mv "$work/.env" "$work/real.env"; ln -s real.env "$work/.env"
HEALTHY=1 run_in "$work" --reconfigure --yes --print-env-only
check_exact "--reconfigure through a link exits 0" "$rc" 0
[[ -L "$work/.env" ]] && pass "and the link is kept" || fail "and the link is kept"
check "with the new .env behind it" "$(cat "$work/real.env")" "generated by install.sh"
check_exact "no staging file is left" "$(cd "$work" && ls -A | grep -cE 'env\.(tmp|new)\.')" 0

echo "== The upgrade lock and an unfinished restore =="
hold() { # args: dir -> a lock owned by a live process that is not above the installer
  sleep 600 & HOLDER=$!; mkdir -p "$1/.pipeshub-upgrade.lock"
  # The start time written as the helper writes it, whichever way that is.
  printf '%s\n%s\n' "$HOLDER" "$(bash -c '. "$1"; proc_start "$2"' _ "$COMPOSE_DIR/scripts/pipeshub-updater.sh" "$HOLDER")" \
    >"$1/.pipeshub-upgrade.lock/owner"
}
release() { kill "$HOLDER" 2>/dev/null; wait "$HOLDER" 2>/dev/null || true; }
work="$TMP_ROOT/locked"; new_install "$work"; mkdir -p "$work/scripts"; cp "$COMPOSE_DIR/scripts/pipeshub-updater.sh" "$work/scripts/"
cp "$work/.env" "$work/env.before"; hold "$work"
for args in "--yes" "--upgrade --yes" "--stop"; do
  # shellcheck disable=SC2086
  run_in "$work" $args
  check_exact "$args while another run holds the lock: status 1" "$rc" 1
  check "$args says so" "$out" "is running in"
  refute "$args changes no container" "$(cat "$DOCKER_LOG")" " up "
done
check_exact ".env is as it was" "$(cmp -s "$work/.env" "$work/env.before" && echo same)" same
HEALTHY=1 run_in "$work" --status
check_exact "--status only reads, so it runs" "$rc" 0
release
HEALTHY=1 run_in "$work" --yes
check_exact "a lock left by a finished run is taken over" "$rc" 0
work="$TMP_ROOT/parent-lock"; new_install "$work"; mkdir -p "$work/scripts"; cp "$COMPOSE_DIR/scripts/pipeshub-updater.sh" "$work/scripts/"
: >"$DOCKER_LOG"; rc=0
out="$(cd "$work" && HEALTHY=1 bash -c 'bash scripts/pipeshub-updater.sh --hold "$$" && bash ./install.sh --yes' </dev/null 2>&1)" || rc=$?
check_exact "a lock its parent holds is this run's" "$rc" 0
work="$TMP_ROOT/broken-helper"; new_install "$work"; mkdir -p "$work/scripts"; echo "not a script" >"$work/scripts/pipeshub-updater.sh"
HEALTHY=1 run_in "$work" --yes
check_exact "a damaged helper with no lock stops nothing" "$rc" 0
mkdir -p "$work/.pipeshub-upgrade.lock"; printf '1\nlong ago\n' >"$work/.pipeshub-upgrade.lock/owner"
run_in "$work" --yes
check "with a lock there it is not taken as free" "$rc:$out" "1:"
work="$TMP_ROOT/restore-marker"; new_install "$work"; : >"$work/.restore-incomplete"
for args in "--yes" "--upgrade --yes"; do
  # shellcheck disable=SC2086
  run_in "$work" $args
  check "$args after an unfinished restore is refused" "$rc:$out" "1:"
  check "$args says to finish it" "$out" "pipeshub-backup.sh restore"
  refute "$args starts nothing" "$(cat "$DOCKER_LOG")" " up "
done
run_in "$work" --stop
check_exact "--stop goes on" "$rc" 0
work="$TMP_ROOT/rollback-locked"; new_install "$work" 9.9.9; cp "$COMPOSE_DIR/rollback.sh" "$work/"; cp "$work/.env" "$work/env.before"
: >"$work/.restore-incomplete"; rc=0; out="$(cd "$work" && bash ./rollback.sh 1.0.0 </dev/null 2>&1)" || rc=$?
check "rollback.sh refuses after an unfinished restore" "$rc:$out" "1:"
check_exact "leaving .env" "$(cmp -s "$work/.env" "$work/env.before" && echo same)" same
rm "$work/.restore-incomplete"; mkdir -p "$work/scripts"; cp "$COMPOSE_DIR/scripts/pipeshub-updater.sh" "$work/scripts/"; hold "$work"
rc=0; out="$(cd "$work" && HAVE="$HAVE pipeshubai/pipeshub-ai:1.0.0" bash ./rollback.sh 1.0.0 </dev/null 2>&1)" || rc=$?
release
check "rollback.sh waits for the lock" "$out" "is running"
check_exact "leaving .env" "$(cmp -s "$work/.env" "$work/env.before" && echo same)" same
work="$TMP_ROOT/wrapper-locked"; mkdir -p "$work/pipeshub/scripts"; cp "$ROOT_INSTALLER" "$work/install.sh"
echo IMAGE_TAG=1.0.0 >"$work/pipeshub/.env"; echo "# old compose" >"$work/pipeshub/docker-compose.yml"
cp "$COMPOSE_DIR/scripts/pipeshub-updater.sh" "$work/pipeshub/scripts/"; hold "$work/pipeshub"; : >"$CURL_LOG"
rc=0; out="$(PIPESHUB_DIR="$work/pipeshub" bash "$work/install.sh" --upgrade --version 9.9.9 --yes </dev/null 2>&1)" || rc=$?
release
check "the one-line installer waits for the lock" "$rc:$out" "1:"
check_exact "replacing and downloading nothing" "$(cat "$work/pipeshub/docker-compose.yml") $(cat "$CURL_LOG")" "# old compose "

echo "== --status and --logs =="
work="$TMP_ROOT/status"; new_install "$work"
HEALTHY=1 run_in "$work" --status
check_exact "status of a healthy app exits 0" "$rc" 0
check "and shows the version" "$out" "Image tag:       slim"
refute "and starts nothing" "$(cat "$DOCKER_LOG")" " up "
HEALTHY=0 run_in "$work" --status
check_exact "unhealthy: 1" "$rc" 1
echo PIPESHUB_SETUP_TOKEN=day2-setup-token-0123456789 >>"$work/.env"
HEALTHY=1 run_in "$work" --status
check "--status shows the setup token while there is no organisation" "$out" "day2-setup-token-0123456789"
HEALTHY=1 ORG_EXISTS=1 run_in "$work" --status
refute "and not once the first organisation exists" "$out" "day2-setup-token-0123456789"
HEALTHY=0 run_in "$work" --status
check "or when the app cannot say" "$out" "day2-setup-token-0123456789"
rc=0; out="$(cd "$work" && HEALTHY=1 bash ./install.sh --status --json </dev/null 2>/dev/null)" || rc=$?
refute "--status --json shows no setting's value, the token included" "$out" "day2-setup-token-0123456789"
run_in "$work" --logs redis
check "--logs names the service" "$(cat "$DOCKER_LOG")" "logs --tail 200 redis"
run_in "$work" --logs
check_exact "--logs alone exits 0" "$rc" 0
run_in "$work" --status --upgrade
check_exact "not combined with a change" "$rc" 1

echo "== --status --json =="
work="$TMP_ROOT/json"; new_install "$work"
: >"$DOCKER_LOG"; rc=0; out="$(cd "$work" && HEALTHY=1 bash ./install.sh --status --json </dev/null 2>/dev/null)" || rc=$?
check_exact "healthy: status 0" "$rc" 0
check "one object saying so" "$out" '{"installed":true,"healthy":true'
check "with each service's health" "$out" '"services":{"query":"healthy"}'
python3 -I -c 'import json,sys; json.loads(sys.argv[1])' "$out" 2>/dev/null && pass "it is valid JSON" || fail "it is valid JSON"
for s in mongopw123 redispw123 neo4jpw123 abcdefghijklmnopqrstuvwxyz0123456789; do refute "no $s in it" "$out" "$s"; done
rc=0; out="$(cd "$work" && HEALTHY=0 bash ./install.sh --status --json </dev/null 2>/dev/null)" || rc=$?
check_exact "unhealthy: 1" "$rc $(printf '%s' "$out" | grep -o '"healthy":false')" '1 "healthy":false'
work="$TMP_ROOT/copyleft"; new_install "$work"; cp "$work/.env" "$work/.env.pipeshub-previous"
rc=0; out="$(cd "$work" && bash ./install.sh --status --json </dev/null 2>/dev/null)" || rc=$?
check_exact "a half-saved .env: could not tell" "$rc $out" '4 {"installed":true,"healthy":null,"dockerAnswers":null}'
work="$TMP_ROOT/none"; mkdir -p "$work"; cp "$INSTALLER" "$COMPOSE_DIR/docker-compose.yml" "$work/"
rc=0; out="$(cd "$work" && bash ./install.sh --status --json </dev/null 2>/dev/null)" || rc=$?
check_exact "not installed: 3" "$rc $out" '3 {"installed":false}'
run_in "$work" --status
check_exact "and 3 without --json" "$rc" 3
work="$TMP_ROOT/none-wrapper"; mkdir -p "$work"; cp "$ROOT_INSTALLER" "$work/install.sh"; : >"$CURL_LOG"
rc=0; out="$(PIPESHUB_DIR="$work/pipeshub" bash "$work/install.sh" --status --json </dev/null 2>/dev/null)" || rc=$?
check_exact "the one-line installer says the same, and downloads nothing" "$rc $out $(cat "$CURL_LOG")" '3 {"installed":false} '

echo "== --support-bundle holds only what is known to be safe =="
work="$TMP_ROOT/bundle"; new_install "$work"
# Passwords people choose: $, quotes, a backslash, #, spaces and a newline.
cat >>"$work/.env" <<'ENV'
OPENAI_API_KEY="zz-quoted-secret-value"
export CUSTOM_THING=plainlooking-but-private
SHORT_PASSWORD=q7Zp
# OLD_TOKEN=commented-out-value-99
PW_DOLLAR='pw31$leak31q'
PW_DQUOTE='pw32"leak32q'
PW_SQUOTE="pw33'leak33q"
PW_BACKSLASH='pw34\leak34q'
PW_HASH='pw35 # leak35q'
PW_NEWLINE="pw36first36q
pw36second36q="
TLS_PEM="-----BEGIN CERTIFICATE-----
MIIBmultilinesecretline=
-----END CERTIFICATE-----"
MONGO_URI=mongodb://admin:uri-embedded-pw@mongodb:27017/?authSource=admin
LOG_LEVEL=redis://:hidden-in-a-safe-key@redis
ENV
echo "SECRET_KEY=previous-secret-from-a-backup-file" >"$work/.env.bak.1"
# What a service, Compose or Docker could print: each secret as written, doubled, escaped, URL-encoded and in base64.
cat >"$TMP_ROOT/plant" <<'PLANT'
mongopw123 redispw123 neo4jpw123 abcdefghijklmnopqrstuvwxyz0123456789 zz-quoted-secret-value plainlooking-but-private
pw31$leak31q pw31$$leak31q pw32"leak32q pw32\"leak32q pw33'leak33q pw33''leak33q pw34\leak34q pw34\\leak34q
pw35 # leak35q pw36first36q pw36second36q= MIIBmultilinesecretline= uri-embedded-pw hidden-in-a-safe-key
pw31%24leak31q cHczMSRsZWFrMzFx bW9uZ29wdzEyMw== q7Zp commented-out-value-99 previous-secret-from-a-backup-file
never-in-env-pw shell-exported-secret-here
PLANT
PLANT="$TMP_ROOT/plant" MY_API_TOKEN=shell-exported-secret-here run_in "$work" --support-bundle
check_exact "exits 0" "$rc" 0
bundle="$(ls "$work"/pipeshub-support-*.tar.gz 2>/dev/null | sed -n 1p)"
[[ -n "$bundle" ]] && pass "writes a bundle where it was run" || fail "writes a bundle where it was run"
x="$TMP_ROOT/extracted"; mkdir -p "$x"; [[ -z "$bundle" ]] || tar -xzf "$bundle" -C "$x"
everything="$(find "$x" -type f -exec cat {} +)"
check "shows the settings that only name a choice" "$everything" "DATA_STORE=neo4j"
check "and that others are set" "$everything" "OPENAI_API_KEY=<set>"
check "a safe key holding something else is only set" "$everything" "LOG_LEVEL=<set>"
check "lists the services" "$(cat "$x"/*/services.txt 2>/dev/null)" "redis"
check "and the images" "$(cat "$x"/*/images.txt 2>/dev/null)" "mongo:8"
for s in mongopw123 redispw123 neo4jpw123 abcdefghijklmnopqrstuvwxyz0123456789 zz-quoted-secret-value plainlooking-but-private \
         q7Zp commented-out-value-99 previous-secret-from-a-backup-file uri-embedded-pw hidden-in-a-safe-key \
         never-in-env-pw shell-exported-secret-here leak31q leak32q leak33q leak34q leak35q pw36first36q pw36second36q \
         MIIBmultilinesecretline cHczMSRsZWFrMzFx bW9uZ29wdzEyMw==; do
  refute "no $s anywhere in it" "$everything" "$s"
done
refute "no rendered configuration or log text" "$(ls -R "$x")" "compose-config"
refute "no log folder" "$(ls -R "$x")" ".log"
refute "docker is not asked to render the configuration or print logs" "$(grep -E ' (config|logs)( |$)' "$DOCKER_LOG" | grep -vE 'config (--services|--images|-q)')" "compose"
[[ -z "$(find "$x" -name '.env*')" ]] && pass "no .env file in it" || fail "no .env file in it"
mode="$(stat -c %a "$bundle" 2>/dev/null || stat -f %Lp "$bundle" 2>/dev/null)"
check_exact "readable by its owner only" "$mode" 600
: >"$CURL_LOG"; PLANT="$TMP_ROOT/plant" run_in "$work" --support-bundle
check_exact "it calls curl for nothing" "$(cat "$CURL_LOG")" ""
check "git ignores a bundle" "$(cd "$COMPOSE_DIR" && git check-ignore pipeshub-support-20000101T000000Z.tar.gz 2>/dev/null || echo "not ignored (or not a checkout)")" "pipeshub-support"

echo "== A public URL over plain HTTP =="
fresh() { # args: url extra-args...
  local url="$1"; shift
  work="$TMP_ROOT/url"; rm -rf "$work"; mkdir -p "$work"; cp "$INSTALLER" "$COMPOSE_DIR/docker-compose.yml" "$work/"
  PIPESHUB_DEPLOY_TYPE=slim PIPESHUB_PROJECT=pxh-url PIPESHUB_PORT=47393 PIPESHUB_PUBLIC_URL="$url" \
    run_in "$work" --yes --print-env-only "$@"
}
fresh http://pipeshub.example.com
check_exact "refused" "$rc" 1
check "naming the HTTPS options" "$out" "Caddy"
check "and the flag" "$out" "--allow-http"
[[ ! -f "$work/.env" ]] && pass "before .env is written" || fail "before .env is written"
fresh HTTP://10.0.0.5:3000
check_exact "a private address is plain HTTP too" "$rc" 1
fresh http://pipeshub.example.com --allow-http
check_exact "--allow-http accepts it" "$rc $(val "$work" FRONTEND_PUBLIC_URL)" "0 http://pipeshub.example.com"
PIPESHUB_ALLOW_HTTP=1 fresh http://pipeshub.example.com
check_exact "so does PIPESHUB_ALLOW_HTTP=1" "$rc" 0
fresh https://pipeshub.example.com
check_exact "https is accepted" "$rc" 0
fresh http://localhost:3000
check_exact "so is http on this machine" "$rc" 0
fresh http://pipeshub.example.com --allow-http
run_in "$work" --reconfigure --yes --print-env-only
check_exact "an install that already uses the URL can be reconfigured" "$rc" 0

# A standalone install pins the digest of its own tag.
NEW_REL="$TMP_ROOT/release-r"; make_release "$NEW_REL"
WREL="$TMP_ROOT/release-rw"; make_release "$WREL"; cp "$COMPOSE_DIR"/scripts/*.sh "$WREL/scripts/"
no_lock() { [[ ! -e "$2/.pipeshub-upgrade.lock" ]] && pass "$1" || fail "$1"; }
wrapper_install() { # args: dir -> a standalone install for the one-line installer, from release v1.0.0
  mkdir -p "$1/pipeshub"; cp "$ROOT_INSTALLER" "$1/install.sh"; with_updater "$1/pipeshub"
  printf 'IMAGE_TAG=1.0.0\n' >"$1/pipeshub/.env"; echo v1.0.0 >"$1/pipeshub/.pipeshub-release"
  echo "# old installer" >"$1/pipeshub/install.sh"; echo "# old compose" >"$1/pipeshub/docker-compose.yml"
}
wrapper() { # args: dir installer-args...
  local dir="$1"; shift; rc=0
  out="$(PIPESHUB_DIR="$dir/pipeshub" RELEASE_TREE="${TREE:-$WREL}" bash "$dir/install.sh" "$@" </dev/null 2>&1)" || rc=$?
}
rollback_install() { # args: dir -> an install on 9.9.9 with the files of 1.0.0 kept
  mkdir -p "$1/.pipeshub-releases/v1.0.0"; cp "$COMPOSE_DIR/rollback.sh" "$1/"; with_updater "$1"
  printf 'IMAGE_TAG=9.9.9\nAPP_PORT=3000\n' >"$1/.env"
  printf '#!/usr/bin/env bash\ntrue\n' >"$1/install.sh"; cp "$1/install.sh" "$1/.pipeshub-releases/v1.0.0/install.sh"
  echo "# compose 9.9.9" >"$1/docker-compose.yml"; echo "# compose 1.0.0" >"$1/.pipeshub-releases/v1.0.0/docker-compose.yml"
  echo v9.9.9 >"$1/.pipeshub-release"
}
rb() { # args: dir target
  rc=0; out="$(cd "$1" && HAVE="pipeshubai/pipeshub-ai:$2 pipeshubai/pipeshub-sandbox:$2 pipeshubai/pipeshub-ai:v$2" MANIFEST_OK=0 \
    bash ./rollback.sh "$2" </dev/null 2>&1)" || rc=$?
}

echo "== The upgrade lock is given back =="
work="$TMP_ROOT/rel-ok"; new_install "$work"; with_updater "$work"
HEALTHY=1 run_in "$work" --yes; no_lock "after a run that works" "$work"
PULL_FAILS=1 run_in "$work" --upgrade --version 9.9.9 --yes; no_lock "after a run that stops" "$work"
work="$TMP_ROOT/rel-files"; standalone "$work"; with_updater "$work"
RELEASE_TREE="$NEW_REL" run_in "$work" --upgrade --version 9.9.9 --yes; no_lock "after an upgrade that moves the files" "$work"
work="$TMP_ROOT/rel-wrapper"; wrapper_install "$work"
wrapper "$work" --upgrade --version 9.9.9 --yes; no_lock "after the one-line installer's upgrade" "$work/pipeshub"
work="$TMP_ROOT/rel-wrapper-err"; wrapper_install "$work"
TREE="$TMP_ROOT/nothing" wrapper "$work" --upgrade --version 9.9.9 --yes; no_lock "after its download fails" "$work/pipeshub"
work="$TMP_ROOT/rel-rollback"; rollback_install "$work"; rb "$work" 1.0.0; check_exact "rollback exits 0" "$rc" 0; no_lock "after rollback.sh" "$work"

echo "== A lock nobody holds and this user cannot take over =="
stuck() { # args: dir -> a lock of a dead owner in a folder this user cannot write to, like root's
  mkdir -p "$1/.pipeshub-upgrade.lock"; printf '999999\nlong ago\n' >"$1/.pipeshub-upgrade.lock/owner"; chmod 555 "$1/.pipeshub-upgrade.lock"
}
work="$TMP_ROOT/stuck"; new_install "$work"; with_updater "$work"; stuck "$work"
run_in "$work" --yes; chmod 755 "$work/.pipeshub-upgrade.lock"
check "the installer says it was left behind" "$rc:$out" "left behind"
check "and names what to remove" "$out" "rm -rf '$work/.pipeshub-upgrade.lock'"
work="$TMP_ROOT/stuck-w"; wrapper_install "$work"; stuck "$work/pipeshub"
wrapper "$work" --upgrade --version 9.9.9 --yes; chmod 755 "$work/pipeshub/.pipeshub-upgrade.lock"
check "so does the one-line installer" "$rc:$out" "rm -rf '$work/pipeshub/.pipeshub-upgrade.lock'"
work="$TMP_ROOT/stuck-r"; rollback_install "$work"; stuck "$work"
rb "$work" 1.0.0; chmod 755 "$work/.pipeshub-upgrade.lock"
check "so does rollback.sh" "$rc:$out" "rm -rf '$work/.pipeshub-upgrade.lock'"
work="$TMP_ROOT/takeover"; new_install "$work"; with_updater "$work"; mkdir -p "$work/.pipeshub-upgrade.lock/takeover"
printf '999999\nlong ago\n' >"$work/.pipeshub-upgrade.lock/owner"
run_in "$work" --yes
check "a half-done takeover: says what to remove" "$rc:$out" "rm -rf '$work/.pipeshub-upgrade.lock'"

echo "== A lock taken as root belongs to the owner of the folder =="
rootbin="$TMP_ROOT/rootbin"; mkdir -p "$rootbin"
printf '#!/bin/sh\n[ "$1" = -u ] && { echo 0; exit 0; }\nexec /usr/bin/id "$@"\n' >"$rootbin/id"
printf '#!/bin/sh\necho "$*" >>"%s/chown.log"\n' "$TMP_ROOT" >"$rootbin/chown"; chmod +x "$rootbin/id" "$rootbin/chown"
work="$TMP_ROOT/rootlock"; new_install "$work"; with_updater "$work"
owner="$(stat -c '%u:%g' "$work" 2>/dev/null || stat -f '%u:%g' "$work")"; : >"$TMP_ROOT/chown.log"
PATH="$rootbin:$PATH" bash "$work/scripts/pipeshub-updater.sh" --hold "$$" >/dev/null 2>&1
check "the helper's lock" "$(cat "$TMP_ROOT/chown.log")" "-R $owner $work/.pipeshub-upgrade.lock"
rm -rf "$work/.pipeshub-upgrade.lock"; : >"$TMP_ROOT/chown.log"
PATH="$rootbin:$PATH" bash -c 'compose_dir="$1"; die() { exit 1; }; say() { :; }
  eval "$(awk "/^(proc_start|take_upgrade_lock)\(\)/{g=1} g{print} g&&(/^}/||/^proc_start.*}/){g=0}" "$2")"; take_upgrade_lock' \
  _ "$work" "$COMPOSE_DIR/scripts/pipeshub-backup.sh" >/dev/null 2>&1
check "the backup's lock" "$(cat "$TMP_ROOT/chown.log")" "-R $owner $work/.pipeshub-upgrade.lock"

echo "== An unfinished restore is looked for once the lock is held =="
restore_starts_then() { # args: dir -> a helper whose --hold finds a restore begun just before
  mkdir -p "$1/scripts"; printf '#!/bin/sh\n: >"%s/.restore-incomplete"\nexit 0\n' "$1" >"$1/scripts/pipeshub-updater.sh"
}
work="$TMP_ROOT/late-marker"; new_install "$work"; restore_starts_then "$work"
run_in "$work" --yes; check "the installer" "$rc:$out" "1:"; refute "starts nothing" "$(cat "$DOCKER_LOG")" " up "
work="$TMP_ROOT/late-marker-w"; wrapper_install "$work"; restore_starts_then "$work/pipeshub"; : >"$CURL_LOG"
wrapper "$work" --upgrade --version 9.9.9 --yes
check "the one-line installer" "$rc:$out" "A restore did not finish"; check_exact "downloads nothing" "$(cat "$CURL_LOG")" ""
work="$TMP_ROOT/late-marker-r"; rollback_install "$work"; restore_starts_then "$work"
rb "$work" 1.0.0; check "rollback.sh" "$rc:$out" "restore did not finish"
work="$TMP_ROOT/marker-w"; wrapper_install "$work"; : >"$work/pipeshub/.restore-incomplete"; : >"$CURL_LOG"
wrapper "$work" --upgrade --version 9.9.9 --yes
check "the one-line installer refuses an unfinished restore" "$rc:$out" "A restore did not finish"
check_exact "replacing nothing" "$(cat "$work/pipeshub/docker-compose.yml") $(cat "$CURL_LOG")" "# old compose "
wrapper "$work" --yes
check "also when it runs the files as they are" "$rc:$out" "A restore did not finish"
wrapper "$work" --stop; check "--stop goes on" "$out" "running it as it is"
work="$TMP_ROOT/uninstall-marker"; new_install "$work"; : >"$work/.restore-incomplete"
run_in "$work" --uninstall --yes --delete-postgres
check_exact "removing everything removes the restore marker" "$rc $(ls -a "$work" | grep -c restore-incomplete)" "0 0"

echo "== An upgrade that is cut off =="
crash="$TMP_ROOT/crash"; mkdir -p "$crash"
for c in mv cp; do
  printf '#!/bin/bash\nif [[ "${CRASH%%:*}" == %s ]]; then n=$(( $(cat "$CRASH_N" 2>/dev/null || echo 0) + 1 )); echo $n >"$CRASH_N"; [[ $n != "${CRASH#*:}" ]] || { kill -9 $PPID; sleep 1; exit 9; }; fi\nexec %s "$@"\n' \
    "$c" "$(command -v $c)" >"$crash/$c"; chmod +x "$crash/$c"
done
export CRASH_N="$TMP_ROOT/crash.n"
state() { # args: dir -> "files/marker": which release the compose file and installer are of, and the marker
  local f=1.0.0
  ! grep -q "release 9.9.9" "$1/docker-compose.yml" || f=9.9.9
  if grep -q "^echo \"NEW" "$1/install.sh"; then [[ $f == 9.9.9 ]] || f=mixed; else [[ $f == 1.0.0 ]] || f=mixed; fi
  echo "$f/$(cat "$1/.pipeshub-release")"
}
for c in mv cp; do
  n=0; bad=""; cut=0
  while (( ++n < 40 )); do
    work="$TMP_ROOT/cut-$c-$n"; standalone "$work"; with_updater "$work"; rm -f "$CRASH_N"
    PATH="$crash:$PATH" CRASH="$c:$n" RELEASE_TREE="$NEW_REL" run_in "$work" --upgrade --version 9.9.9 --yes 2>/dev/null
    (( $(cat "$CRASH_N" 2>/dev/null || echo 0) >= n )) || break
    cut=$((cut + 1))
    HEALTHY=1 RELEASE_TREE="$NEW_REL" run_in "$work" --yes
    s="$(state "$work")"
    [[ "$s" == 1.0.0/v1.0.0 || "$s" == 9.9.9/v9.9.9 ]] || bad="$bad plain:$c$n:$s"
    kept="$work/.pipeshub-releases/v1.0.0/docker-compose.yml"
    [[ ! -f "$kept" ]] || ! grep -q "release 9.9.9" "$kept" || bad="$bad kept-after-plain:$c$n"
    # The same upgrade again, then back.
    RELEASE_TREE="$NEW_REL" run_in "$work" --upgrade --version 9.9.9 --yes
    s="$(state "$work")"; [[ "$s" == 9.9.9/v9.9.9 ]] || bad="$bad again:$c$n:$s"
    grep -q "# files 1.0.0" "$kept" 2>/dev/null || bad="$bad kept:$c$n"
  done
  check_exact "killed at each $c ($cut points): files of one release, the old set whole" "$bad" ""
  (( cut > 1 )) && pass "$c: the kill was reached" || fail "$c: the kill was reached"
done
# A release whose installer is the real one, with one line added where the replaced installer has the lock and has started
# nothing. $PPID alone is not the run that replaced the files: bash 3.2 puts a subshell between them and bash 5 does not.
killing_release() { # args: dir shell-line
  make_release "$1"
  awk -v line="$2" '{ print } $0 == "update_release_files" { print "[[ -z \"${PIPESHUB_STARTED_MARK:-}\" ]] || { " line "; }" }' \
    "$INSTALLER" >"$1/install.sh"
}
# Killed while the new installer runs, before it starts anything: the next run has the old files back.
both='kill -9 "$(sed -n "s/^owner=//p" "$SCRIPT_DIR/.pipeshub-swap")" $$'
killer="$TMP_ROOT/release-killer"; killing_release "$killer" "$both"
for had in "with the lock helper" "without the lock helper"; do
  work="$TMP_ROOT/cut-child-${had// /-}"; standalone "$work"; [[ "$had" != with\ * ]] || with_updater "$work"; before="$(snapshot "$work")"
  RELEASE_TREE="$killer" run_in "$work" --upgrade --version 9.9.9 --yes 2>/dev/null
  check_exact "$had, killed before anything started: the run was cut off" "$([[ -f "$work/.pipeshub-swap" ]] && echo cut)" cut
  HEALTHY=1 run_in "$work" --yes
  check_exact "$had, killed before anything started: the old files are back" "$rc $(snapshot "$work")" "0 $before"
done
# Only the new installer is killed, and it held the lock: undoing the upgrade must leave what takes a dead lock over.
killer="$TMP_ROOT/release-child-killer"; killing_release "$killer" 'kill -9 $$'
work="$TMP_ROOT/dead-lock"; standalone "$work"; before="$(snapshot "$work")"
RELEASE_TREE="$killer" run_in "$work" --upgrade --version 9.9.9 --yes 2>/dev/null
check_exact "the new installer killed: the old files are back" "$rc $(snapshot "$work")" "137 $before"
check_exact "and it left its lock" "$([[ -d "$work/.pipeshub-upgrade.lock" ]] && echo left)" left
RELEASE_TREE="$NEW_REL" run_in "$work" --upgrade --version 9.9.9 --yes
check_exact "and the next upgrade takes it over" "$rc $(cat "$work/.pipeshub-release")" "0 v9.9.9"
refute "without calling the kept lock helper your edit" "$out" "You edited scripts/pipeshub-updater.sh"
# The one-line installer restores what it copied, image digests among it, when the new installer stops before starting.
repin="$TMP_ROOT/release-repin"; make_release "$repin"
printf '#!/usr/bin/env bash\n# /scripts/local-ai-model.sh /scripts/pipeshub-updater.sh\nsed "s/^PIPESHUB_APP_PINNED=.*/PIPESHUB_APP_PINNED=other/" "$(dirname "$0")/.env" >"$(dirname "$0")/e" && mv "$(dirname "$0")/e" "$(dirname "$0")/.env"\nexit 1\n' >"$repin/install.sh"
work="$TMP_ROOT/repin"; wrapper_install "$work"; echo 'PIPESHUB_APP_PINNED=mine@sha256:1' >>"$work/pipeshub/.env"
TREE="$repin" wrapper "$work" --upgrade --version 9.9.9 --yes
check_exact "the one-line installer puts the image digest back" "$rc $(val "$work/pipeshub" PIPESHUB_APP_PINNED)" "1 mine@sha256:1"
for c in mv cp; do
  n=0; bad=""; cut=0
  while (( ++n < 40 )); do
    work="$TMP_ROOT/wcut-$c-$n"; wrapper_install "$work"; rm -f "$CRASH_N"
    PATH="$crash:$PATH" CRASH="$c:$n" wrapper "$work" --upgrade --version 9.9.9 --yes 2>/dev/null
    (( $(cat "$CRASH_N" 2>/dev/null || echo 0) >= n )) || break
    cut=$((cut + 1)); d="$work/pipeshub"
    wrapper "$work" --yes
    s="$(cat "$d/.pipeshub-release"):$(grep -c 'old compose' "$d/docker-compose.yml"):$(grep -c 'old installer' "$d/install.sh")"
    [[ "$s" == v1.0.0:1:1 || "$s" == v9.9.9:0:0 ]] || bad="$bad plain:$c$n:$s"
    wrapper "$work" --upgrade --version 9.9.9 --yes
    grep -q "old compose" "$d/.pipeshub-releases/v1.0.0/docker-compose.yml" 2>/dev/null || bad="$bad kept:$c$n"
  done
  check_exact "the one-line installer killed at each $c ($cut points)" "$bad" ""
  (( cut > 1 )) && pass "$c: the kill was reached" || fail "$c: the kill was reached"
done
for c in mv cp; do
  n=0; bad=""; cut=0
  while (( ++n < 40 )); do
    work="$TMP_ROOT/rcut-$c-$n"; rollback_install "$work"; rm -f "$CRASH_N"
    PATH="$crash:$PATH" CRASH="$c:$n" rb "$work" 1.0.0 2>/dev/null
    (( $(cat "$CRASH_N" 2>/dev/null || echo 0) >= n )) || break
    cut=$((cut + 1))
    rb "$work" 1.0.0
    s="$rc:$(cat "$work/.pipeshub-release"):$(cat "$work/docker-compose.yml"):$(val "$work" IMAGE_TAG)"
    [[ "$s" == "0:v1.0.0:# compose 1.0.0:1.0.0" ]] || bad="$bad $c${n}[$s]"
    grep -q "compose 9.9.9" "$work/.pipeshub-releases/v9.9.9/docker-compose.yml" 2>/dev/null || bad="$bad kept:$c$n"
  done
  check_exact "rollback.sh killed at each $c ($cut points), run again: done" "$bad" ""
  (( cut > 1 )) && pass "$c: the kill was reached" || fail "$c: the kill was reached"
done

echo "== An edited IMAGE_TAG is not ignored =="
work="$TMP_ROOT/edited-tag"; new_install "$work" 9.9.9
sed "s|^PIPESHUB_APP_PINNED=.*|PIPESHUB_APP_PINNED=pipeshubai/pipeshub-ai:1.0.0@sha256:0a0a|" "$work/.env" >"$work/.env.t" && mv "$work/.env.t" "$work/.env"
cp "$work/.env" "$work/env.before"
HEALTHY=1 run_in "$work" --yes
check_exact "stops" "$rc" 1
check "saying both versions" "$out" "IMAGE_TAG in .env is 9.9.9, but PIPESHUB_APP_PINNED there is the image of 1.0.0"
check "and the command" "$out" "--upgrade --version 9.9.9"
check_exact "changes nothing" "$(cmp -s "$work/.env" "$work/env.before" && echo same) $(grep -c ' up \| pull ' "$DOCKER_LOG")" "same 0"
HAVE="$HAVE pipeshubai/pipeshub-ai:9.9.9 pipeshubai/pipeshub-sandbox:9.9.9" HEALTHY=1 run_in "$work" --upgrade --version 9.9.9 --yes
check_exact "which works" "$rc" 0

echo "== An unreadable .env stops before any change =="
work="$TMP_ROOT/unread-w"; wrapper_install "$work"; chmod 000 "$work/pipeshub/.env"; : >"$CURL_LOG"
LATEST=v9.9.9 wrapper "$work" --upgrade --yes
check "the one-line installer says so" "$rc:$out" "Cannot read"
check_exact "downloading and replacing nothing" "$(cat "$work/pipeshub/docker-compose.yml") $(cat "$CURL_LOG")" "# old compose "
chmod 600 "$work/pipeshub/.env"
work="$TMP_ROOT/unread"; new_install "$work"; chmod 000 "$work/.env"
run_in "$work" --yes; check "the installer" "$rc:$out" "Cannot read"; refute "starts nothing" "$(cat "$DOCKER_LOG")" " up "
rc=0; out="$(cd "$work" && bash ./install.sh --status --json </dev/null 2>/dev/null)" || rc=$?
check_exact "--status --json: could not tell, not unhealthy" "$rc $out" '4 {"installed":true,"healthy":null,"dockerAnswers":null}'
run_in "$work" --status
check "--status says why" "$rc:$out" "4:"
check "and to use sudo" "$out" "with sudo"
run_in "$work" --logs; check_exact "--logs: status 1" "$rc" 1
cp "$ROOT_INSTALLER" "$TMP_ROOT/one-line.sh"  # away from a checkout, it looks only at PIPESHUB_DIR
rc=0; out="$(PIPESHUB_DIR="$work" bash "$TMP_ROOT/one-line.sh" --status --json </dev/null 2>/dev/null)" || rc=$?
check_exact "the one-line installer answers the same" "$rc $out" '4 {"installed":true,"healthy":null,"dockerAnswers":null}'
cp "$COMPOSE_DIR/rollback.sh" "$work/"; rc=0; out="$(cd "$work" && bash ./rollback.sh 1.0.0 </dev/null 2>&1)" || rc=$?
check "rollback.sh" "$rc:$out" "Cannot read"
chmod 600 "$work/.env"

echo "== The read-only commands never ask for a password =="
# A socket the user cannot use: the installer looks for /var/run/docker.sock, so this copy looks elsewhere.
sock="$TMP_ROOT/s"; (cd "$TMP_ROOT" && python3 -I -c 'import socket; socket.socket(socket.AF_UNIX).bind("s")')
deny="$TMP_ROOT/deny"; mkdir -p "$deny"
printf '#!/bin/sh\n[ "$1" = info ] && exit 1\ncase "$*" in "compose version"*|--version*) exec "%s" "$@" ;; esac\nexit 1\n' "$BIN/docker" >"$deny/docker"
printf '#!/bin/sh\necho "$*" >>"%s/sudo.log"\nexit 1\n' "$TMP_ROOT" >"$deny/sudo"; chmod +x "$deny/docker" "$deny/sudo"
work="$TMP_ROOT/nosudo"; new_install "$work"; sed "s|/var/run/docker.sock|$sock|g" "$work/install.sh" >"$work/i" && mv "$work/i" "$work/install.sh"
for args in "--status --json" "--status" "--logs" "--support-bundle"; do
  : >"$TMP_ROOT/sudo.log"; rc=0
  # shellcheck disable=SC2086
  out="$(cd "$work" && PATH="$deny:$PATH" bash ./install.sh $args </dev/null 2>/dev/null)" || rc=$?
  check_exact "$args: sudo only with -n" "$(grep -cv '^-n ' "$TMP_ROOT/sudo.log")" 0
  [[ "$args" != "--status --json" ]] || check "and it reports that Docker does not answer" "$rc $out" '4 {"installed":true,"healthy":null,"dockerAnswers":false,'
  [[ "$args" != "--status" ]] || check_exact "--status without Docker: could not tell" "$rc" 4
done
printf '#!/bin/sh\necho "$*" >>"%s/sudo.log"\nexit 0\n' "$TMP_ROOT" >"$deny/sudo"; : >"$TMP_ROOT/sudo.log"
(cd "$work" && PATH="$deny:$PATH" bash ./install.sh --status </dev/null >/dev/null 2>&1) || true
check_exact "where sudo needs no password it is used" "$(grep -c '^-n .*\./install\.sh --status$' "$TMP_ROOT/sudo.log")" 1

echo "== curl | bash without a terminal reads no line of the script as an answer =="
# This copy finds no terminal, whatever the tests run on.
sed 's|/dev/tty|/nonexistent/tty|g' "$ROOT_INSTALLER" >"$TMP_ROOT/piped.sh"
asks='#!/usr/bin/env bash
read -r answer || answer=""
echo "answer=[$answer]"'
work="$TMP_ROOT/piped-asis"; wrapper_install "$work"; printf '%s\n' "$asks" >"$work/pipeshub/install.sh"
out="$(cat "$TMP_ROOT/piped.sh" | PIPESHUB_DIR="$work/pipeshub" bash 2>&1)" || true
check "running an install as it is" "$out" "answer=[]"
work="$TMP_ROOT/piped-up"; wrapper_install "$work"; asking="$TMP_ROOT/release-asks"; make_release "$asking"; cp "$COMPOSE_DIR"/scripts/*.sh "$asking/scripts/"
printf '%s\n# /scripts/local-ai-model.sh /scripts/pipeshub-updater.sh\n' "$asks" >"$asking/install.sh"
out="$(cat "$TMP_ROOT/piped.sh" | PIPESHUB_DIR="$work/pipeshub" RELEASE_TREE="$asking" bash -s -- --upgrade --version 9.9.9 2>&1)" || true
check "upgrading" "$out" "answer=[]"

echo "== Small things =="
work="$TMP_ROOT/vprefix"; new_install "$work"
HAVE="$HAVE pipeshubai/pipeshub-ai:9.9.9 pipeshubai/pipeshub-sandbox:9.9.9" HEALTHY=1 run_in "$work" --version v9.9.9 --yes
check_exact "--version v9.9.9 is 9.9.9" "$rc $(val "$work" IMAGE_TAG)" "0 9.9.9"
work="$TMP_ROOT/v-w"; wrapper_install "$work"; : >"$CURL_LOG"; wrapper "$work" --upgrade --version v9.9.9 --yes
check "also for the one-line installer" "$(cat "$CURL_LOG")" "/v9.9.9/deployment"
work="$TMP_ROOT/v-r"; rollback_install "$work"; rb "$work" 1.0.0 >/dev/null; rollback_install "$work"
rc=0; out="$(cd "$work" && HAVE="pipeshubai/pipeshub-ai:1.0.0 pipeshubai/pipeshub-sandbox:1.0.0" MANIFEST_OK=0 bash ./rollback.sh v1.0.0 </dev/null 2>&1)" || rc=$?
check_exact "and rollback.sh" "$rc $(val "$work" IMAGE_TAG)" "0 1.0.0"
work="$TMP_ROOT/twice"; new_install "$work"; printf 'pipeshubai/pipeshub-ai:9.9.9\n' >/dev/null
PULL_FAILS=1 HAVE="redis:7" run_in "$work" --upgrade --version 9.9.9 --yes
check_exact "each missing image is named once" "$(printf '%s' "$out" | grep -o 'mongo:8' | wc -l | tr -d ' ')" 1
for url in "pipeshub.example.com:3000" "http:/pipeshub.example.com" "ftp://pipeshub.example.com"; do
  fresh "$url"; check "$url is not a public URL" "$rc:$out" "1:"
done
work="$TMP_ROOT/quoted"; rollback_install "$work"
printf 'IMAGE_TAG=9.9.9\nNOTE="first\nIMAGE_TAG=inside-a-value\nlast"\nAPP_PORT=3000\n' >"$work/.env"
rb "$work" 1.0.0
check "rollback.sh leaves a line inside a quoted value" "$(cat "$work/.env")" "IMAGE_TAG=inside-a-value"
check_exact "and moves the setting" "$rc $(grep -c '^IMAGE_TAG=1.0.0$' "$work/.env")" "0 1"
peek="$TMP_ROOT/peek"; mkdir -p "$peek"
printf '#!/bin/sh\nfor f; do case "$f" in *.env.tmp.*) [ -s "$f" ] && ls -l "$f" | cut -c5-10 | grep -q r && echo open >>"%s/peek.log" ;; esac; done\nexec /bin/chmod "$@"\n' "$TMP_ROOT" >"$peek/chmod"; chmod +x "$peek/chmod"
work="$TMP_ROOT/mode"; new_install "$work"; chmod 644 "$work/.env"; : >"$TMP_ROOT/peek.log"
PATH="$peek:$PATH" HEALTHY=1 run_in "$work" --upgrade --yes
rollback_install "$TMP_ROOT/mode-r"; chmod 644 "$TMP_ROOT/mode-r/.env"; PATH="$peek:$PATH" rb "$TMP_ROOT/mode-r" 1.0.0
check_exact "no copy of .env is ever readable by others" "$(cat "$TMP_ROOT/peek.log")" ""

echo "== An existing install that names no graph store keeps the one it ran =="
# What a later default for new installs would look like.
later() { sed 's/DEFAULT_GRAPH="neo4j";  DEFAULT_BROKER/DEFAULT_GRAPH="arango";  DEFAULT_BROKER/' "$1/install.sh" >"$1/i" && mv "$1/i" "$1/install.sh"; }
for case_ in "" "NEO4J_URI=bolt://db.example:7687"; do
  work="$TMP_ROOT/legacy-${#case_}"; new_install "$work"; later "$work"
  grep -v -e '^DATA_STORE=' -e '^COMPOSE_PROFILES=' "$work/.env" >"$work/.env.t"; mv "$work/.env.t" "$work/.env"; [[ -z "$case_" ]] || echo "$case_" >>"$work/.env"
  HEALTHY=1 run_in "$work" --reconfigure --yes --print-env-only
  check_exact "--reconfigure ${case_:+with an external Neo4j }writes the store it ran" "$rc $(val "$work" DATA_STORE)" "0 neo4j"
done
work="$TMP_ROOT/legacy-engines"; new_install "$work"; grep -v '^DATA_STORE=' "$work/.env" >"$work/.env.t"; mv "$work/.env.t" "$work/.env"
HEALTHY=1 run_in "$work" --disable-engines --yes
check_exact "the engine-only path writes it before it restarts the app" "$(val "$work" DATA_STORE)" neo4j

echo "== The one-line installer does not take an older release's word that it started =="
old_rel="$TMP_ROOT/release-old"; make_release "$old_rel"; cp "$COMPOSE_DIR"/scripts/*.sh "$old_rel/scripts/"
downgrade() { # args: dir installer-args... -> from 1.0.0 to a release whose installer ends 0 whatever happened
  wrapper_install "$1"; local dir="$1"; shift
  BAD_ENV="$dir/pipeshub/.env" TREE="$old_rel" wrapper "$dir" "$@"
}
BAD_TAG=9.9.9 PIPESHUB_ROLLBACK_WAIT_SECS=1 downgrade "$TMP_ROOT/dg-crash" --upgrade --version 9.9.9 --yes
check "an app that keeps restarting: the run fails" "$rc:$out" "1:"
check "saying what it saw" "$out" "restarted 7 times"
check "that no data was deleted" "$out" "No data was deleted"
check "and how to go back" "$out" "--version 1.0.0"
BAD_TAG=9.9.9 PIPESHUB_ROLLBACK_WAIT_SECS=08 downgrade "$TMP_ROOT/dg-zero" --upgrade --version 9.9.9 --yes
check "a wait of 08: the run still fails on the app" "$rc:$out" "1:"
check "and says why" "$out" "did not come up"
check_exact "leaving no record of an unfinished swap" "$([[ -e "$TMP_ROOT/dg-zero/pipeshub/.pipeshub-swap" ]] && echo left)" ""
dg="$TMP_ROOT/dg-quoted"; wrapper_install "$dg"; printf "export COMPOSE_PROJECT_NAME='custom' # note\n" >>"$dg/pipeshub/.env"; : >"$DOCKER_LOG"
BAD_ENV="$dg/pipeshub/.env" BAD_TAG="" TREE="$old_rel" wrapper "$dg" --upgrade --version 9.9.9 --yes
check "a quoted, exported project name is the one asked about" "$(cat "$DOCKER_LOG")" "label=com.docker.compose.project=custom --filter"
BAD_TAG="" downgrade "$TMP_ROOT/dg-ok" --upgrade --version 9.9.9 --yes
check_exact "one that comes up: status 0" "$rc" 0
BAD_TAG=9.9.9 PIPESHUB_ROLLBACK_WAIT_SECS=1 downgrade "$TMP_ROOT/dg-stop" --upgrade --version 9.9.9 --stop
check_exact "a command that starts nothing is not asked about" "$rc" 0
# The way back is copied from the screen: a line of its own, naming the variant the install ran.
for tags in 1.0.0-slim=1.0.0-slim slim=1.0.0-slim latest=1.0.0; do
  dg="$TMP_ROOT/dg-way-${tags%=*}"; wrapper_install "$dg"; printf 'IMAGE_TAG=%s\n' "${tags%=*}" >"$dg/pipeshub/.env"
  BAD_ENV="$dg/pipeshub/.env" BAD_TAG=9.9.9-slim PIPESHUB_ROLLBACK_WAIT_SECS=1 TREE="$old_rel" wrapper "$dg" --upgrade --version 9.9.9-slim --yes
  back="  curl -fsSL https://get.pipeshub.com/install | PIPESHUB_DIR=$(printf '%q' "$dg/pipeshub") bash -s -- --version ${tags#*=}"
  check_exact "from ${tags%=*}, the way back is a command on its own line for ${tags#*=}" "$rc $(grep -cxF -- "$back" <<<"$out")" "1 1"
done
new_rel="$TMP_ROOT/release-knows"; make_release "$new_rel"; cp "$COMPOSE_DIR"/scripts/*.sh "$new_rel/scripts/"
printf '# PIPESHUB_REQUIRE_HEALTHY\n' >>"$new_rel/install.sh"
wrapper_install "$TMP_ROOT/dg-knows"; BAD_ENV="$TMP_ROOT/dg-knows/pipeshub/.env" BAD_TAG=9.9.9 TREE="$new_rel" wrapper "$TMP_ROOT/dg-knows" --upgrade --version 9.9.9 --yes
check_exact "an installer that checks health itself is believed" "$rc" 0
# It failed after it had replaced a container, with the tag unchanged: only PIPESHUB_REF was given.
fail_rel="$TMP_ROOT/release-old-fail"; make_release "$fail_rel" 1; cp "$COMPOSE_DIR"/scripts/*.sh "$fail_rel/scripts/"
printf '#!/usr/bin/env bash\n[[ -z "${REPLACES:-}" ]] || echo new-id >>"$CONTAINERS"\nexit 1\n' >"$fail_rel/install.sh"
old_fails() { # args: dir
  wrapper_install "$1"; echo old-id >"$1/containers"
  CONTAINERS="$1/containers" TREE="$fail_rel" PIPESHUB_REF=v9.9.9 wrapper "$1" --upgrade --yes
}
REPLACES=1 old_fails "$TMP_ROOT/dg-started"
check_exact "an older installer that failed after replacing a container: its files stay" \
  "$rc $(grep -c 'old installer' "$TMP_ROOT/dg-started/pipeshub/install.sh")" "1 0"
refute "and nobody is told nothing was started" "$out" "Nothing was started"
check "but that containers may have been" "$out" "may have started containers"
REPLACES="" old_fails "$TMP_ROOT/dg-nothing"
check "one that failed before creating anything: the earlier files are back" \
  "$rc $(cat "$TMP_ROOT/dg-nothing/pipeshub/install.sh")" "1 # old installer"
fn_text() { sed -n "/^$1() {/,/^}/p" "$2"; }
for f in service_id app_came_up; do
  check_exact "the one-line installer asks as rollback.sh does: $f" \
    "$(fn_text "$f" "$ROOT_INSTALLER")" "$(fn_text "$f" "$COMPOSE_DIR/rollback.sh")"
done

echo "== The one-line upgrade of an install made by a released installer =="
real="$TMP_ROOT/real-release"; mkdir -p "$real"; cp -R "$COMPOSE_DIR/." "$real/"; rm -rf "$real/tests"
released_tags_missing() { # args: repository-folder -> the release tags this test installs from that it lacks
  local tag missing=""
  for tag in v1.0.0 v1.2.0 v1.3.0; do
    git -C "$1" rev-parse -q --verify "refs/tags/${tag}^{commit}" >/dev/null 2>&1 || missing="$missing $tag"
  done
  printf '%s' "${missing# }"
}
MISSING_TAGS="$(released_tags_missing "$COMPOSE_DIR")"
if [[ -z "$MISSING_TAGS" ]]; then
  for ref in v1.0.0 v1.2.0 v1.3.0 origin/main; do
    work="$TMP_ROOT/real-${ref//\//_}"; new_install "$work/pipeshub" 1.0.0-slim; cp "$ROOT_INSTALLER" "$work/install.sh"
    while IFS= read -r f; do
      case "$f" in tests/*) continue ;; esac
      mkdir -p "$work/pipeshub/$(dirname "$f")"; git -C "$COMPOSE_DIR" show "$ref:./$f" >"$work/pipeshub/$f"
    done < <(git -C "$COMPOSE_DIR" ls-tree -r --name-only "$ref" .)
    check "$ref: its own installer is in place" "$(head -1 "$work/pipeshub/install.sh" 2>/dev/null)" "bash"
    : >"$DOCKER_LOG"; : >"${DOCKER_LOG}.pulled"; TREE="$real" HEALTHY=1 wrapper "$work" --upgrade --version 9.9.9-slim --yes
    check_exact "$ref: the upgrade succeeds on the new version" "$rc $(val "$work/pipeshub" IMAGE_TAG) $(cat "$work/pipeshub/.pipeshub-release")" "0 9.9.9-slim v9.9.9"
    cmp -s "$work/pipeshub/docker-compose.yml" "$COMPOSE_DIR/docker-compose.yml" && cmp -s "$work/pipeshub/install.sh" "$INSTALLER" \
      && pass "$ref: with the new files" || fail "$ref: with the new files"
    check "$ref: and starts it" "$(cat "$DOCKER_LOG")" " up -d"
    refute "$ref: nothing is taken for a cut-off run" "$out" "was cut off"
  done
else
  fail "release tags missing from this checkout: ${MISSING_TAGS}. Fetch them: git fetch origin tag v1.0.0 tag v1.2.0 tag v1.3.0 (in CI, check out with fetch-depth: 0)"
fi
git init -q "$TMP_ROOT/no-tags"
check_exact "a checkout without the release tags is told which" "$(released_tags_missing "$TMP_ROOT/no-tags")" "v1.0.0 v1.2.0 v1.3.0"

echo "== A storage upgrade that stops part way leaves one release, which the next run finishes or keeps =="
# Where the new files must be left (the storage was opened by a newer Qdrant, which the old files cannot run) and where
# the old ones must be back.
upgrade_of() { # args: kind(one-line|self) dir -> an install on 1.0.0-slim, then `upgrade` moves it to 9.9.9-slim
  local f
  if [[ "$1" == one-line ]]; then
    new_install "$2/pipeshub" 1.0.0-slim; cp "$ROOT_INSTALLER" "$2/install.sh"; grep -v PINNED "$2/pipeshub/.env" >"$2/e" && mv "$2/e" "$2/pipeshub/.env"
    while IFS= read -r f; do
      case "$f" in tests/*) continue ;; esac
      mkdir -p "$2/pipeshub/$(dirname "$f")"; git -C "$COMPOSE_DIR" show "v1.3.0:./$f" >"$2/pipeshub/$f"
    done < <(git -C "$COMPOSE_DIR" ls-tree -r --name-only v1.3.0 .)
  elif [[ "$1" == clone ]]; then
    # A git checkout records no release: its files never move, only .env.
    new_install "$2/pipeshub" 1.0.0-slim
  else
    new_install "$2/pipeshub" 1.0.0-slim; echo v1.0.0 >"$2/pipeshub/.pipeshub-release"; echo "# files 1.0.0" >>"$2/pipeshub/docker-compose.yml"
  fi
  mkdir -p "$2/qvol"
}
upgrade() { # args: kind dir
  if [[ "$1" == one-line ]]; then TREE="$real" HEALTHY=1 wrapper "$2" --upgrade --version 9.9.9-slim --yes
  else RELEASE_TREE="$real" HEALTHY=1 run_in "$2/pipeshub" --upgrade --version 9.9.9-slim --yes; fi
}
pair_of() { # args: dir -> which files are in place, the tag and the pin
  local files=old
  ! cmp -s "$1/pipeshub/docker-compose.yml" "$COMPOSE_DIR/docker-compose.yml" || files=new
  printf '%s %s %s' "$files" "$(val "$1/pipeshub" IMAGE_TAG)" "$(val "$1/pipeshub" PIPESHUB_APP_PINNED)"
}
storage_case() { # args: kind old|new name env-assignments...
  local kind="$1" want="$2" name="$3" work="$TMP_ROOT/walk-$1-$3" was; shift 3
  upgrade_of "$kind" "$work"; was="$(pair_of "$work")"
  local setting
  for setting in "$@"; do export "${setting?}"; done
  QVOL="$work/qvol" QDRANT_STEP_READY_SECS=20 upgrade "$kind" "$work"
  for setting in "$@"; do unset "${setting%%=*}"; done
  [[ "$rc" -ne 0 ]] && pass "$kind, $name: the upgrade fails" || fail "$kind, $name: the upgrade fails"
  # A run that was killed with its parent is put right by the next one.
  if [[ " $* " != *Q_CUT_ALL* ]]; then
    if [[ "$want" == old ]]; then check_exact "$kind, $name: the old files, tag and digest are back" "$(pair_of "$work")" "$was"
    else check_exact "$kind, $name: the new files and their tag stay together" "$(pair_of "$work" | cut -d' ' -f1-2)" "new 9.9.9-slim"; fi
  fi
  if [[ "$want" == new ]]; then
    QVOL="$work/qvol" HEALTHY=1 run_in "$work/pipeshub" --yes
    check_exact "$kind, $name: a plain run finishes it" \
      "$rc $(pair_of "$work" | cut -d' ' -f1-2) $(cat "$work/qvol/.pipeshub-qdrant-opened" 2>/dev/null)" "0 new 9.9.9-slim 1.20.2"
    check "$kind, $name: and starts it" "$(cat "$DOCKER_LOG")" " up -d"
  elif [[ " $* " == *Q_CUT_ALL* ]]; then
    # --print-env-only goes no further than undoing the cut upgrade and reading the files.
    HEALTHY=1 run_in "$work/pipeshub" --print-env-only --yes
    check_exact "$kind, $name: the next run puts the old files, tag and digest back" "$(pair_of "$work")" "$was"
  else
    HEALTHY=1 run_in "$work/pipeshub" --print-env-only --yes
    check_exact "$kind, $name: a plain run is not refused" "$rc $(pair_of "$work")" "0 $was"
    QVOL="$work/qvol" upgrade "$kind" "$work"
    check_exact "$kind, $name: the upgrade then succeeds" "$rc $(pair_of "$work" | cut -d' ' -f1-2)" "0 new 9.9.9-slim"
  fi
}
if [[ -z "$MISSING_TAGS" ]]; then
  # Every step through ./install.sh, which restores for itself; the one-line installer has its own restore, so one step
  # of each side there. The killed runs go through both.
  for step in stop marker copy open:1.15.5 baseline; do storage_case self old "$step" "Q_FAIL=$step"; done
  for step in open:1.16.3 open:1.17.1 open:1.18.3 open:1.19.2 open:1.20.2 clear; do storage_case self new "$step" "Q_FAIL=$step"; done
  storage_case self new up UP_FAILS=1
  storage_case one-line old copy Q_FAIL=copy
  for step in stop copy baseline; do storage_case clone old "$step" "Q_FAIL=$step"; done
  storage_case one-line new open:1.18.3 Q_FAIL=open:1.18.3
  for kind in one-line self; do
    storage_case "$kind" old "killed at baseline" Q_CUT=baseline
    storage_case "$kind" new "killed at open:1.18.3" Q_CUT=open:1.18.3
    storage_case "$kind" old "all killed at baseline" Q_CUT=baseline Q_CUT_ALL=1
    storage_case "$kind" new "all killed at open:1.18.3" Q_CUT=open:1.18.3 Q_CUT_ALL=1
  done
fi

echo "== A recorded branch name, and a journal that points outside the folder =="
cut_swap() { # args: dir key=value... -> a replacement cut off: new compose file in place, the old one kept
  local dir="$1"; shift; new_install "$dir" 1.0.0; mkdir -p "$dir/.pipeshub-releases/feat_x"; cp "$COMPOSE_DIR/rollback.sh" "$dir/"
  echo "# old compose" >"$dir/.pipeshub-releases/feat_x/docker-compose.yml"
  printf '%s\n' old=feat/x keep=feat_x mark=.pipeshub-started.1 env= was=1.0.0 \
    "app_pin=PIPESHUB_APP_PINNED=$(val "$dir" PIPESHUB_APP_PINNED)" "sandbox_pin=PIPESHUB_SANDBOX_PINNED=$(val "$dir" PIPESHUB_SANDBOX_PINNED)" \
    owner=999999 owner_since= file=docker-compose.yml "$@" >"$dir/.pipeshub-swap"
}
for script in inner one-line rollback; do
  work="$TMP_ROOT/branch-$script"; cut_swap "$work" file=scripts/pipeshub-updater.sh; with_updater "$work"
  case "$script" in
    inner) HEALTHY=1 run_in "$work" --print-env-only --yes ;;
    one-line) cp "$ROOT_INSTALLER" "$TMP_ROOT/one-line.sh"; rc=0; out="$(PIPESHUB_DIR="$work" LATEST="" bash "$TMP_ROOT/one-line.sh" --yes </dev/null 2>&1)" || rc=$? ;;
    rollback) rc=0; out="$(cd "$work" && bash ./rollback.sh --dry-run 1.0.0 </dev/null 2>&1)" || rc=$? ;;
  esac
  check_exact "$script: a cut-off replacement of a branch install is undone" \
    "$(cat "$work/docker-compose.yml") $(cat "$work/.pipeshub-release" 2>/dev/null)" "# old compose feat/x"
  check_exact "$script: and keeps the lock helper the old release did not ship" \
    "$([[ -f "$work/scripts/pipeshub-updater.sh" ]] && echo kept)" kept
done
for bad in keep=.. keep=a/b mark=../m env=../e file=../outside file=/etc/outside file=a/../../outside; do
  work="$TMP_ROOT/bad-journal"; rm -rf "${work:?}"; cut_swap "$work" "$bad"; : >"$TMP_ROOT/outside"
  HEALTHY=1 run_in "$work" --print-env-only --yes
  check "a journal with $bad is refused" "$rc:$out" "is damaged"
done
eval "$(sed -n '/^kept_name()/,/^}/p' "$INSTALLER")"
check_exact "a branch's files are kept in one folder" "$(kept_name feat/a/b) $(kept_name ..) $(kept_name .)" "feat_a_b previous previous"

echo "== The tag and both image digests are saved in one write of .env =="
# Killed right after each write of .env in turn. It must hold the old choice whole or the new one whole, and a plain
# restart with signatures required must keep it: never the new app image beside the old sandbox.
save="$TMP_ROOT/one-write"; mkdir -p "$save/bin"
cat >"$save/bin/mv" <<EOF
#!/bin/sh
$(command -v mv) "\$@" || exit 1
for a; do :; done
[ "\$a" -ef "\$SAVE_ENV" ] || exit 0
echo w >>"\$SAVE_ENV.writes"
[ "\$(wc -l <"\$SAVE_ENV.writes" | tr -d ' ')" != "\$SAVE_KILL" ] || kill -9 \$PPID
EOF
chmod +x "$save/bin/mv"
choice() { printf '%s %s %s' "$(val "$1" IMAGE_TAG)" "$(val "$1" PIPESHUB_APP_PINNED)" "$(val "$1" PIPESHUB_SANDBOX_PINNED)"; }
new_app="pipeshubai/pipeshub-ai:9.9.9-slim@sha256:9b9b"; new_box="pipeshubai/pipeshub-sandbox:9.9.9-slim@sha256:9b9b"
new_choice="9.9.9-slim $new_app $new_box"
kept_have="$HAVE"; export HAVE="$HAVE $new_app $new_box ${PIN/:slim@/:1.0.0-slim@} ${SPIN/:slim@/:1.0.0-slim@}"
bad=""; n=0
while (( ++n < 20 )); do
  work="$save/$n"; new_install "$work" 1.0.0-slim; old_choice="$(choice "$work")"
  SAVE_ENV="$work/.env" SAVE_KILL="$n" PATH="$save/bin:$PATH" DIGESTS=sha256:9b9b PIPESHUB_IMAGE_VERIFY=require HEALTHY=1 \
    run_in "$work" --upgrade --version 9.9.9-slim --yes 2>/dev/null
  writes="$(cat "$work/.env.writes" 2>/dev/null | wc -l | tr -d ' ')"
  (( writes >= n )) || break
  got="$(choice "$work")"
  [[ "$got" == "$old_choice" || "$got" == "$new_choice" ]] || bad="$bad [write $n: $got]"
  PIPESHUB_IMAGE_VERIFY=require HEALTHY=1 run_in "$work" --yes
  after="$(choice "$work")"
  [[ "$rc" == 0 && ( "$after" == "$old_choice" || "$after" == "$new_choice" ) ]] || bad="$bad [plain run after write $n: $rc $after]"
done
export HAVE="$kept_have"
check_exact "killed at each write of .env: the old choice whole or the new one, also after a plain restart" "$bad" ""
check_exact "and the upgrade that is not killed saves the new one" "$rc $(choice "$work")" "0 $new_choice"
(( n > 1 )) && pass "the kill was reached" || fail "the kill was reached"

echo "== An install that moves from etcd to Redis keeps etcd until the copy is recorded =="
KEPT="graph-neo4j,kv-etcd,sandbox"
etcd_install() { # args: name COMPOSE_PROFILES record(etcd|redis|none) [KV_STORE_TYPE]
  work="$TMP_ROOT/etcd-$1"; new_install "$work"
  sed "s|^COMPOSE_PROFILES=.*|COMPOSE_PROFILES=$2|; s|^KV_STORE_TYPE=.*|KV_STORE_TYPE=${4:-redis}|" "$work/.env" >"$work/.env.t" && mv "$work/.env.t" "$work/.env"
  record="$work/record"; [[ "$3" == none ]] || printf 'format=1\nkey-value=%s\n' "$3" >"$record"
}
profiles() { val "$work" COMPOSE_PROFILES; }
has_etcd() { [[ ",$(profiles)," == *,kv-etcd,* ]] && echo yes || echo no; }
on_etcd() { ETCD_VOL=1 STORE_RECORD="$record" HEALTHY=1 run_in "$work" "$@"; }

etcd_install switched "$KEPT" etcd; on_etcd --upgrade --yes
check_exact "switched in .env, record says etcd: etcd stays" "$rc $(has_etcd)" "0 yes"
check "and it says why" "$out" "until PipesHub has copied them"
refute "and not that it can go" "$out" "Before you remove its container"
etcd_install norecord "$KEPT" none; on_etcd --upgrade --yes
check_exact "no record yet, .env asked for etcd before: etcd stays" "$rc $(has_etcd)" "0 yes"
etcd_install removed graph-neo4j,sandbox etcd; on_etcd --upgrade --yes
check_exact "kv-etcd taken out by hand, record says etcd: it is put back" "$rc $(has_etcd)" "0 yes"
etcd_install reconfigure "$KEPT" none etcd
PIPESHUB_KV_STORE=redis on_etcd --reconfigure --yes
check_exact "moved by --reconfigure: etcd stays" "$rc $(val "$work" KV_STORE_TYPE) $(has_etcd)" "0 redis yes"
etcd_install copies "$KEPT" etcd; COPIES=1 on_etcd --upgrade --yes
check "a copy made during the run: it says etcd can go" "$out" "Before you remove its container"
refute "and not that it was never started" "$out" "etcd is not started"
check "and that the volume is kept" "$out" "pxh-day2-test_etcd_data is kept"
on_etcd --upgrade --yes
check_exact "and the next run drops the profile" "$rc $(has_etcd)" "0 no"
etcd_install done "$KEPT" redis; on_etcd --upgrade --yes
check_exact "record says redis: no etcd" "$rc $(has_etcd)" "0 no"
check "and it says etcd can go" "$out" "Before you remove its container"
refute "removing no volume" "$(cat "$DOCKER_LOG")" "volume rm"
refute "and not taking volumes down" "$(cat "$DOCKER_LOG")" "down -v"
etcd_install nocontainer "$KEPT" redis; NO_APP=1 on_etcd --upgrade --yes
check_exact "no app container: the record is read from the volume" "$rc $(has_etcd)" "0 no"
etcd_install printenv "$KEPT" etcd; on_etcd --print-env-only --yes
check_exact "--print-env-only keeps etcd" "$rc $(has_etcd)" "0 yes"
refute "and starts no container to read the record" "$(cat "$DOCKER_LOG")" "docker run"
etcd_install leftover graph-neo4j,sandbox none; on_etcd --upgrade --yes
check_exact "an etcd volume and no evidence: no etcd" "$rc $(has_etcd)" "0 no"
check "but it is said" "$out" "There is an etcd volume"
check "and until when adding kv-etcd still copies" "$out" "before PipesHub's first start on Redis"
work="$TMP_ROOT/etcd-always-redis"; new_install "$work"; HEALTHY=1 run_in "$work" --upgrade --yes
check_exact "always on Redis: no etcd" "$rc $(has_etcd)" "0 no"
refute "and nothing said about it" "$out" "etcd volume"
work="$TMP_ROOT/etcd-new"; new_install "$work"; rm "$work/.env"; HEALTHY=1 run_in "$work" --yes
check_exact "a new install: no etcd" "$rc $(has_etcd)" "0 no"

echo "-- a line that refers to another is judged by what it says --"
by_reference() { # args: KEY value -> the KEY line of $work/.env becomes a reference to REFERRED, set above it
  grep -v "^$1=" "$work/.env" >"$work/.env.t"; printf "REFERRED='%s'\n%s=\${REFERRED}\n" "$2" "$1" >>"$work/.env.t"
  mv "$work/.env.t" "$work/.env"
}
etcd_install refprofiles "$KEPT" none; by_reference COMPOSE_PROFILES "$KEPT"; on_etcd --upgrade --yes
check "profiles by reference name kv-etcd: etcd is kept" "$rc $out" "until PipesHub has copied them"
refute "and they are not rewritten without it" "$(cat "$work/.env")" "COMPOSE_PROFILES=graph-neo4j,sandbox"
etcd_install refkv graph-neo4j,sandbox none; by_reference KV_STORE_TYPE redis; on_etcd --upgrade --yes
check "KV_STORE_TYPE by reference says redis: no etcd" "$rc $out" "There is an etcd volume"
etcd_install refimage "$KEPT" redis; pinned="$(val "$work" PIPESHUB_APP_PINNED)"; by_reference PIPESHUB_APP_PINNED "$pinned"
NO_APP=1 on_etcd --upgrade --yes
check "a pin by reference: the record is read through that image" "$(grep '^docker create' "$DOCKER_LOG")" "nocopy $pinned"

echo "-- and what else is read from .env stays as it was: a tag by reference is refused over a pin, and nothing written --"
etcd_install reftag "$KEPT" redis; by_reference IMAGE_TAG "$(val "$work" IMAGE_TAG)"; cp "$work/.env" "$work/.env.before"
for opt in --reconfigure ""; do
  on_etcd ${opt:+"$opt"} --yes
  check "${opt:-a plain start}: a tag by reference over a pin is refused" "$rc $out" "Nothing was changed."
  check_exact "${opt:-a plain start}: .env is as it was" "$(cmp -s "$work/.env" "$work/.env.before" && echo same || echo changed)" same
  refute "${opt:-a plain start}: nothing is pulled" "$(cat "$DOCKER_LOG")" " pull"
done
for ref in "COMPOSE_PROFILES $KEPT yes" "KV_STORE_TYPE redis no" "KV_STORE_TYPE etcd yes"; do
  read -r key value etcd <<<"$ref"
  profiles_were=graph-neo4j,sandbox; [[ "$key" == COMPOSE_PROFILES ]] && profiles_were="$KEPT"
  etcd_install "reconf-$key-$value" "$profiles_were" none; by_reference "$key" "$value"; on_etcd --reconfigure --yes
  check_exact "--reconfigure with $key by reference ($value)" "$rc" 0
  check_exact "$key by reference ($value): etcd started" "$(has_etcd)" "$etcd"
  [[ "$key" != KV_STORE_TYPE ]] || check_exact "$key by reference ($value): the store it names is written" "$(val "$work" KV_STORE_TYPE)" "$value"
  refute "$key: no reference is written back" "$(grep -E "^(COMPOSE_PROFILES|KV_STORE_TYPE)=" "$work/.env")" '$'
  on_etcd --upgrade --yes
  check_exact "$key: and the file written is read by the next run" "$rc" 0
done

echo "-- the wizard's defaults are the stores a line resolves to, also with no volume or another one to go by --"
for ref in "KV_STORE_TYPE etcd" "DATA_STORE arangodb" "MESSAGE_BROKER kafka"; do
  read -r key value <<<"$ref"
  etcd_install "store-$key" graph-neo4j,sandbox none; by_reference "$key" "$value"
  STORE_RECORD="$record" HEALTHY=1 run_in "$work" --reconfigure --yes
  check_exact "--reconfigure keeps $key=$value given by reference" "$rc $(val "$work" "$key")" "0 $value"
done

echo "-- the record is in the folder PIPESHUB_DATA_DIR names --"
for no_app in "" 1; do
  how="${no_app:+from the volume}"; how="${how:-from the app container}"
  etcd_install "dir$no_app" "$KEPT" redis; echo "PIPESHUB_DATA_DIR=/data/pipeshub/sub" >>"$work/.env"
  STORE_DIR=/data/pipeshub/sub NO_APP="$no_app" on_etcd --upgrade --yes
  check_exact "$how: a record in the named folder counts" "$rc $(has_etcd)" "0 no"
  etcd_install "otherdir$no_app" "$KEPT" redis; echo "PIPESHUB_DATA_DIR=/data/pipeshub/sub" >>"$work/.env"
  NO_APP="$no_app" on_etcd --upgrade --yes
  check_exact "$how: a record left in the default folder does not" "$rc $(has_etcd)" "0 yes"
done
etcd_install dirref "$KEPT" redis; echo "PIPESHUB_DATA_DIR=/data/pipeshub/sub" >>"$work/.env"
by_reference PIPESHUB_DATA_DIR /data/pipeshub/sub; STORE_DIR=/data/pipeshub/sub on_etcd --upgrade --yes
check_exact "a folder given by reference" "$rc $(has_etcd)" "0 no"
etcd_install diroutside "$KEPT" redis; echo "PIPESHUB_DATA_DIR=/srv/pipeshub" >>"$work/.env"
STORE_DIR=/srv/pipeshub NO_APP=1 on_etcd --upgrade --yes
check_exact "a folder outside the volume, no app container: no record" "$rc $(has_etcd)" "0 yes"
refute "and no container is made to look" "$(cat "$DOCKER_LOG")" "docker create"
for bad in /data/pipeshub/../x relative/folder "/data/pipeshub/a:b" "/data/pipeshub/a b"; do
  etcd_install dirbad "$KEPT" redis; echo "PIPESHUB_DATA_DIR='$bad'" >>"$work/.env"
  STORE_DIR="$bad" on_etcd --upgrade --yes
  check_exact "PIPESHUB_DATA_DIR '$bad': no record" "$rc $(has_etcd)" "0 yes"
  refute "PIPESHUB_DATA_DIR '$bad': no path of it is read" "$(cat "$DOCKER_LOG")" "stores.record"
  rm -rf "${work:?}"
done

echo "-- the record read as the app reads it; anything unknown is no record --"
for rec in 'format=1\nkey-value=etcd\r\n' 'format=1\nkey-value = etcd  \n' 'format=1\nkey-value=etc\n' 'format=1\nkey-value=a-newer-store\n' \
    'format=1\nkey-value=redis\nkey-value=etcd\n' 'key-value=redis\n' 'format=1\nkey-value=redis' 'format=2\nkey-value=redis\n' \
    'format=1\ngraph=no-such\nkey-value=redis\n'; do
  etcd_install badrec "$KEPT" none; printf "$rec" >"$record"; on_etcd --upgrade --yes
  check_exact "record '${rec}': etcd stays" "$rc $(has_etcd)" "0 yes"
  refute "record '${rec}': not said to be done with" "$out" "Before you remove its container"
  rm -rf "${work:?}"
done
etcd_install pgrec "$KEPT" none; printf 'format=1\nkey-value=postgres\n' >"$record"; on_etcd --upgrade --yes
check_exact "record says postgres: no etcd" "$rc $(has_etcd)" "0 no"
etcd_install mixedcase "$KEPT" etcd Redis; on_etcd --upgrade --yes
check_exact "KV_STORE_TYPE=Redis: etcd stays" "$rc $(has_etcd)" "0 yes"
etcd_install etcdcase graph-neo4j,sandbox etcd Etcd; on_etcd --upgrade --yes
check_exact "KV_STORE_TYPE=Etcd: etcd is started" "$rc $(has_etcd)" "0 yes"

echo "-- a --reconfigure that stops after writing .env --"
etcd_install stopped "$KEPT" none etcd; printf '%s\n' NEO4J_HEAP_INITIAL=8G NEO4J_HEAP_MAX=2G >>"$work/.env"
PIPESHUB_KV_STORE=redis on_etcd --reconfigure --yes
check "it stops after the write" "$rc $out" "must be <= NEO4J_HEAP_MAX"
check_exact "and .env already keeps etcd" "$(val "$work" KV_STORE_TYPE) $(has_etcd)" "redis yes"
etcd_install nopro graph-neo4j,sandbox none etcd
PIPESHUB_KV_STORE=redis on_etcd --reconfigure --yes
check_exact ".env said etcd without the profile: etcd stays" "$rc $(has_etcd)" "0 yes"

echo "-- values in .env are never run --"
etcd_install injected graph-neo4j,sandbox none; m="$work/ran"
printf '%s\n' "ETCD_CAN_GO=\"touch $m.can\"" "ETCD_COPY_PENDING=\"touch $m.pending\"" "FLAG_NO_PULL=\"touch $m.flag\"" \
  "_AT_EXIT=\"touch $m.exit\"" >>"$work/.env"
on_etcd --rotate-signing-secrets --yes
check_exact "nothing in .env was run" "$rc $(cd "$work" && ls ran.* 2>/dev/null | tr '\n' ' ')" "0 "
etcd_install claimed graph-neo4j,sandbox none; echo 'ETCD_CAN_GO=true' >>"$work/.env"; on_etcd --rotate-signing-secrets --yes
refute "ETCD_CAN_GO in .env says nothing" "$out" "Before you remove its container"

echo "-- and said when the start is not healthy --"
etcd_install unhealthy "$KEPT" redis; ETCD_VOL=1 STORE_RECORD="$record" HEALTHY="" HEALTH_WAIT_SECS=1 run_in "$work" --upgrade --yes
check "unhealthy start: it still says etcd can go" "$out" "Before you remove its container"

echo "-- reading the record starts nothing it should not --"
etcd_install printvol "$KEPT" redis; NO_APP=1 on_etcd --print-env-only --yes
refute "--print-env-only without an app container makes none" "$(cat "$DOCKER_LOG")" "docker create"
etcd_install nopull "$KEPT" redis; NO_APP=1 on_etcd --upgrade --yes
check "the record is read from the volume without pulling" "$(grep '^docker create' "$DOCKER_LOG")" "--pull=never"
refute "and by a container that is never started" "$(cat "$DOCKER_LOG")" "docker run"
reader=pxh-day2-test-store-record-reader
check "without filling an empty volume" "$(grep '^docker create' "$DOCKER_LOG")" "pxh-day2-test_pipeshub_data:/data:ro,nocopy"
check_exact "one left by a stopped run is removed, then this one" \
  "$(grep -E "^docker (rm -v|create --name) $reader" "$DOCKER_LOG" | awk 'NR <= 3 {printf "%s ", $2}')" "rm create rm "
etcd_install killed "$KEPT" redis; KILL_READ=1 NO_APP=1 on_etcd --upgrade --yes
check_exact "and its temporary file" "$([[ -e "$(cat "$DOCKER_LOG.copy")" ]] && echo left || echo removed)" removed
check_exact "a read stopped by a signal removes its container" \
  "$(sed -n "/^docker cp $reader/,\$p" "$DOCKER_LOG" | grep -c "^docker rm -v $reader" | sed 's/^[1-9].*/removed/')" removed

# The record is judged by the app's rules, whose names it must share.
check_exact "the installer knows the store names the app writes" \
  "$(sed -n 's/^ *names\["[a-z-]*"\] = " \(.*\) "$/\1/p' "$INSTALLER" | tr '\n' ' ')" \
  "$(sed -n "s/^ *names: \[\(.*\)\],$/\1/p" "$COMPOSE_DIR/../../backend/nodejs/apps/src/libs/config/store-record.ts" | tr -d "'," | tr '\n' ' ')"

echo "-- an engines-only change --"
etcd_install engines "$KEPT" etcd; on_etcd --disable-engines --yes
# The message is what shows etcd was looked at on this path, whose --enable-engines half saves COMPOSE_PROFILES.
check_exact "it succeeds" "$rc" 0
check "and still counts the settings as in etcd" "$out" "until PipesHub has copied them"
check "without saying it starts etcd" "$out" "this run does not start"
etcd_install engines-done "$KEPT" redis; on_etcd --disable-engines --yes
check "an engines-only change: says etcd can go" "$rc $out" "Before you remove its container"

echo "-- the installer's switches are not decided by .env --"
switches="$(sed -n '/^_ENV_SWITCHES="/,/"$/p' "$INSTALLER" | tr -d '\\"' | sed 's/^_ENV_SWITCHES=//' | tr -s ' \n' '  ')"
# What the script runs as a command (and also assigns true or false) or evals has to be in the list.
runs="$(grep -vE '^[[:space:]]*#' "$INSTALLER" | grep -oE '(^[[:space:]]*|(\bif|\belif|\bwhile|\bthen|\belse|\bdo|!|&&|\|\||;|\{|\()[[:space:]]+(![[:space:]]+)?)\$\{?[A-Za-z_][A-Za-z0-9_]*(:-[a-z]*)?\}?([[:space:]]*(;|&&|\|\||\)|$))' | sed -E 's/.*\$\{?([A-Za-z_][A-Za-z0-9_]*).*/\1/' | sort -u)"
bools="$(grep -oE '\b[A-Za-z_][A-Za-z0-9_]*=(true|false)\b' "$INSTALLER" | cut -d= -f1 | sort -u)"
evals="$(grep -oE 'eval "\$[A-Za-z_][A-Za-z0-9_]*"' "$INSTALLER" | sed -E 's/.*\$([A-Za-z0-9_]+)"/\1/' | sort -u)"
missing=""
for n in $(comm -12 <(echo "$runs") <(echo "$bools")) $evals; do [[ " $switches " == *" $n "* ]] || missing+="$n "; done
check_exact "every switch the script runs is kept from .env" "$missing" ""
for n in HOST_REACHABLE _engines_broker_release_differs _engines_proxy_has_token; do
  check "$n is kept from .env" " $switches " " $n "
done
[[ " $switches " == *" FLAG_NO_PULL "* && " $switches " == *" _AT_EXIT "* ]] && pass "and the list is read" || fail "and the list is read"
hostile() { local n; for n in $switches ETCD_CAN_GO _AT_EXIT FLAG_NO_PULL; do printf '%s="touch %s.%s"\n' "$n" "$m" "$n"; done; }
ran() { (cd "$work" && ls ran.* 2>/dev/null | tr '\n' ' '); }
for opt in --upgrade --reconfigure --rotate-signing-secrets --print-env-only --stop --uninstall --doctor --status --logs \
    --support-bundle --enable-engines --disable-engines; do
  etcd_install "switch$opt" "$KEPT" redis; m="$work/ran"; hostile >>"$work/.env"; on_etcd "$opt" --yes
  check_exact "$opt: no value in .env is run" "$(ran)" ""
done
etcd_install switchbad "$KEPT" redis; m="$work/ran"; { hostile; echo 'not a line'; } >>"$work/.env"; on_etcd --upgrade --yes
check_exact "a refused .env: nothing is run on the way out" "$rc $(ran)" "1 "
etcd_install refs "$KEPT" redis
printf '%s\n' '_BASE=/srv' 'MY_DIR=${_BASE}/data' 'READY=yes' 'MY_READY=${READY}' 'IS_X=1' 'MY_X="${IS_X}"' >>"$work/.env"
on_etcd --upgrade --yes
check_exact "a later line may use any name set above it" "$rc" 0
printf 'CUSTOM_READY=${READY}\n' >"$work/extra.env"
PIPESHUB_ENV_EXTRA="$work/extra.env" on_etcd --upgrade --yes
check_exact "so may a line of PIPESHUB_ENV_EXTRA" "$rc" 0
etcd_install composeenv "$KEPT" redis; printf 'FLAG_NO_PULL=true\n' >>"$work/.env"
FLAG_PROBE=1 on_etcd --upgrade --yes
check_exact "Compose is not given the installer's value in place of the file's" "$rc $(grep '^env FLAG_NO_PULL=' "$DOCKER_LOG" | sort -u)" "0 env FLAG_NO_PULL=unset"
etcd_install callerenv "$KEPT" redis; m="$work/ran"
(for n in $switches; do [[ "$n" == _* ]] || export "$n=touch $m.$n"; done; export _AT_EXIT="touch $m.exit" _bind_kept="touch $m.bind"; on_etcd --upgrade --yes)
check_exact "nor is a value in the caller's environment run" "$(ran)" ""

echo "-- no line of .env reaches what reads it --"
# An array that exists: with set -u, naming one that does not fails before the subscript is run.
loader="$(sed -n '/^# ── Reading \.env/,/^# The one-line installer and rollback.sh ask this/p' "$INSTALLER" \
  | grep -vE '^[[:space:]]*(#|printf)' | sed -e "s/'[^']*'/''/g" -e 's/[[:space:]]#[[:space:]].*$//' -e 's/KEY=value//')"
used="$({ grep -E '^[[:space:]]*local ' <<<"$loader" | sed -E 's/^[[:space:]]*local( -[a-z]+)* //; s/=("[^"]*"|\([^)]*\)|[^ ;]*)//g; s/;.*//' | tr ' ' '\n'
  grep -oE '(^|[;&|({[:space:]])[A-Za-z_][A-Za-z0-9_]*\+?=' <<<"$loader" | sed -E 's/^[;&|({[:space:]]//; s/\+?=$//'
  grep -oE '(^|[^\\])\$\{?[#!]?[A-Za-z_][A-Za-z0-9_]*' <<<"$loader" | sed -E 's/.*\$\{?[#!]?//'
  grep -oE '\bfor [A-Za-z_][A-Za-z0-9_]* in\b' <<<"$loader" | awk '{print $2}'
  grep -oE '\bread -r( -u[0-9])? [A-Za-z_][A-Za-z0-9_]*' <<<"$loader" | awk '{print $NF}'
} | grep -E '^[A-Za-z_][A-Za-z0-9_]*$' | sort -u | tr '\n' ' ')"
kept="$(sed -n '/^_ENV_LOADER_NAMES="/,/"$/p' "$INSTALLER" | tr -d '\\"' | sed 's/^_ENV_LOADER_NAMES=//' | tr -s ' \n' '  ')"
missing=""; for n in $used; do [[ " $kept " == *" $n "* ]] || missing+="$n "; done
check_exact "every variable the loading code uses is out of a file's reach" "$missing" ""
check "and the names are read from the code" " $used" " _le_key "
env_case() { # args: name lines... -> an install whose .env ends in them; $m.case is what a run line would leave
  etcd_install "$1" "$KEPT" redis; shift; m="$work/ran"
  local line; for line in "$@"; do printf '%s\n' "${line//@MARK@/$m.case}" >>"$work/.env"; done
}
bad='BASH_VERSINFO[$(touch @MARK@)0]'
env_case seen "_ENV_SEEN=' $bad '" "_ENV_SWITCHES='$bad'"; on_etcd --upgrade --yes
check_exact "names given to the lists the loader goes by are not expanded" "$rc $(ran)" "0 "
for n in _le_n SECONDS OPTIND RANDOM HEALTH_WAIT_SECS QDRANT_STEP_READY_SECS SANDBOX_BROKER_WAIT_SECS ENGINES_DOCTOR_WAIT_SECS; do
  env_case "number-$n" "$n='$bad'" 'AFTER=1'; on_etcd --upgrade --yes
  check_exact "$n set to a command runs nothing and stops nothing" "$rc $(ran)" "0 "
done
env_case posix 'POSIXLY_CORRECT=1' 'AFTER=1'; on_etcd --upgrade --yes
check_exact "POSIXLY_CORRECT does not change the bash that runs the installer" "$rc" 0
env_case number-said "HEALTH_WAIT_SECS=900s"; on_etcd --upgrade --yes
check "a setting that is not a number is said, with its line" "$rc $out" "HEALTH_WAIT_SECS is not a whole number"
hostile_loader() { local n; for n in $used; do printf "%s='BASH_VERSINFO[\$(touch %s.%s)0]'\n" "$n" "$m" "$n"; done; printf "BASH_ENV='\$(touch %s.bashenv)'\n" "$m"; }
for opt in --upgrade --reconfigure --rotate-signing-secrets --print-env-only --stop --enable-engines --disable-engines; do
  etcd_install "loader$opt" "$KEPT" redis; m="$work/ran"; hostile_loader >>"$work/.env"; on_etcd "$opt" --yes
  check_exact "$opt: no loader name in .env runs anything" "$(ran)" ""
  # --enable-engines then stops at its own check, as no app is running here: that is past the loading of .env.
  if [[ "$opt" == --enable-engines ]]; then check "$opt: and the file is read" "$out" "PipesHub is not running"
  else
    check_exact "$opt: and the run goes through" "$rc" 0
    refute "$opt: and the file is not refused" "$out" "Nothing was changed."
  fi
done
etcd_install loaderextra "$KEPT" redis; m="$work/ran"; hostile_loader >"$work/extra.env"
PIPESHUB_ENV_EXTRA="$work/extra.env" on_etcd --upgrade --yes
check_exact "nor in PIPESHUB_ENV_EXTRA" "$rc $(ran)" "0 "
refute "which is not refused either" "$out" "Nothing was changed."
etcd_install loadercaller "$KEPT" redis; m="$work/ran"
(for n in $used; do case "$n" in IFS|LC_ALL|BASH_REMATCH) continue ;; esac; export "$n=BASH_VERSINFO[\$(touch $m.$n)0]"; done
  on_etcd --upgrade --yes; printf '%s' "$out" >"$work/out"; echo "$rc" >"$work/rc")
check_exact "nor in the caller's environment" "$(cat "$work/rc") $(ran)" "0 "
refute "nor is anything refused for it" "$(cat "$work/out")" "Nothing was changed."
env_case stillread '_le_n=5' 'IFS=:' 'MINE=${_le_n}${IFS}' 'HEALTH_WAIT_SECS=900s' 'ALSO=${HEALTH_WAIT_SECS}'; on_etcd --upgrade --yes
check_exact "a later line can still use such a line, and nothing is refused" "$rc" 0
# Every name the script has in arithmetic is one a file cannot set, or one checked before it is used.
names="$(python3 - "$INSTALLER" <<'PY'
import re, sys
kept, end = [], None
for line in open(sys.argv[1], encoding="utf-8"):
    if end:
        end = None if line.strip() == end else end
        continue
    if line.lstrip().startswith("#"):
        continue
    kept.append(line)
    here = re.search(r"<<-?\s*['\"]?([A-Z_]{2,})", line)
    end = here.group(1) if here else None
text = "".join(kept)
found = re.findall(r"\$?\(\((.*?)\)\)(?!\))", text)
for match in re.finditer(r"\[\[[^\]\n]*? (\S+) -(?:eq|ne|lt|le|gt|ge) (\S+)", text):
    found += match.groups()
names = set()
for expression in found:
    expression = re.sub(r'\$\{#[^}]*\}|\$\([^)]*\)|\d+#|0x[0-9A-Fa-f]+|"[^"]*\s[^"]*"', "", expression)
    names |= set(re.findall(r"(?<![A-Za-z0-9_#])([A-Za-z_][A-Za-z0-9_]*)", expression))
assigned = {n for n in names if re.search(r"(?<![A-Za-z0-9_])%s\+?=|\b(local|for|read)\b[^#\n]*\b%s\b" % (n, n), text)}
# APP_PORT is checked as a number where it is read for arithmetic.
print(" ".join(sorted(assigned - {"EUID", "BASH_REMATCH", "APP_PORT"})))
PY
)"
numbers="$(sed -n '/^_ENV_NUMBERS="/,/"$/p' "$INSTALLER" | tr -d '\\"' | sed 's/^_ENV_NUMBERS=//' | tr -s ' \n' '  ')"
missing=""; for n in $names; do [[ " $switches $numbers $kept " == *" $n "* ]] || missing+="$n "; done
check_exact "every name used in arithmetic is kept from .env or checked" "${names:+found} $missing" "found "

echo "== A rewrite of the image digests that fails leaves .env as it was =="
fake="$TMP_ROOT/cut-awk"; mkdir -p "$fake"; printf '#!/bin/sh\necho "IMAGE_TAG=1.0.0"\nexit 2\n' >"$fake/awk"; chmod +x "$fake/awk"
for f in "$INSTALLER" "$ROOT_INSTALLER" "$COMPOSE_DIR/rollback.sh"; do
  work="$TMP_ROOT/pins-awk"; rm -rf "${work:?}"; mkdir -p "$work/tmp"
  printf '%s\n' IMAGE_TAG=1.0.0 PIPESHUB_APP_PINNED=new MONGO_PASSWORD=keepme >"$work/.env"
  rc=0; (eval "$(sed -n '/^write_env_file()/,/^}/p;/^saved_line()/,/^}/p;/^put_pins_back()/,/^}/p' "$f")"
    # Its temporary copies where they can be counted: macOS mktemp, given no name, does not use TMPDIR.
    mktemp() { command mktemp "$work/tmp/copy.XXXXXX"; }
    PATH="$fake:$PATH" put_pins_back "$work/.env" PIPESHUB_APP_PINNED=old "") || rc=$?
  check_exact "${f#"$COMPOSE_DIR"/}: a half-written rewrite is not saved" \
    "$rc $(tr '\n' ' ' <"$work/.env")" "1 IMAGE_TAG=1.0.0 PIPESHUB_APP_PINNED=new MONGO_PASSWORD=keepme "
  check_exact "${f#"$COMPOSE_DIR"/}: and no copy of .env is left" "$(find "$work" \( -name '.env?*' -o -path "$work/tmp/*" \) | wc -l | tr -d ' ')" 0
done

echo "== A swap whose owner still runs is nobody else's to undo =="
eval "$(sed -n '/^version_tag()/,/^}/p;/^saved_line()/,/^}/p' "$INSTALLER")"
live_swap() { # args: dir owner-pid -> new files in place, the old ones kept, the journal of an unfinished swap
  new_install "$1" 1.0.0; mkdir -p "$1/.pipeshub-releases/v1.0.0"; echo "# old compose" >"$1/.pipeshub-releases/v1.0.0/docker-compose.yml"
  echo v9.9.9 >"$1/.pipeshub-release"
  printf 'old=v1.0.0\nkeep=v1.0.0\nmark=.pipeshub-started.1\nenv=\nwas=%s\napp_pin=%s\nowner=%s\nowner_since=%s\nfile=docker-compose.yml\n' \
    "$(version_tag "$1/.env")" "$(saved_line "$1/.env" PIPESHUB_APP_PINNED)" "$2" \
    "$(LC_ALL=C TZ=UTC ps -o lstart= -p "$2" 2>/dev/null | tr -s ' ')" >"$1/.pipeshub-swap"
}
work="$TMP_ROOT/live"; live_swap "$work" $$
HEALTHY=1 run_in "$work" --yes
refute "the installer leaves it" "$(cat "$work/docker-compose.yml")" "# old compose"
check_exact "and leaves the release it names" "$(cat "$work/.pipeshub-release")" v9.9.9
work="$TMP_ROOT/dead"; live_swap "$work" $$
sed 's/^owner=.*/owner=999999/' "$work/.pipeshub-swap" >"$work/j" && mv "$work/j" "$work/.pipeshub-swap"
HEALTHY=1 run_in "$work" --yes
check "one whose owner is gone is undone" "$(cat "$work/docker-compose.yml")" "# old compose"
work="$TMP_ROOT/reused"; live_swap "$work" $$
sed 's/^owner_since=.*/owner_since=Mon Jan  1 00:00:00 2001/' "$work/.pipeshub-swap" >"$work/j" && mv "$work/j" "$work/.pipeshub-swap"
HEALTHY=1 run_in "$work" --yes
check "so is one whose number another process has now" "$(cat "$work/docker-compose.yml")" "# old compose"

echo "== An installer that ends well without upgrading is not believed =="
lying="$TMP_ROOT/lying"; make_release "$lying" 0 0 1
work="$TMP_ROOT/lie-wrapper"; wrapper_install "$work"
TREE="$lying" wrapper "$work" --upgrade --version 9.9.9 --yes
check_exact "the one-line installer fails" "$rc" 1
check "and says it was not upgraded" "$out" "not upgraded"
check "and puts the old files back" "$(cat "$work/pipeshub/docker-compose.yml")" "# old compose"
work="$TMP_ROOT/lie-inner"; standalone "$work"
RELEASE_TREE="$lying" run_in "$work" --upgrade --version 9.9.9 --yes
check_exact "so does an install upgrading itself" "$rc" 1

echo "== A .env value is the one the containers had, or the run stops =="
# Sourcing .env (which installers up to now did, exporting what Compose then used) is run here on the values of this
# table only. Compose's reading of each line was recorded with `docker compose config`; PIPESHUB_TEST_COMPOSE=<docker>
# checks the records against a real Compose (config only: no daemon is asked).
ENVT="$TMP_ROOT/envcases"; mkdir -p "$ENVT"; : >"$ENVT/seen"
sed -n '/^# ── Reading \.env/,/^# The one-line installer and rollback.sh ask this/p' "$INSTALLER" >"$ENVT/loader.sh"
envcase() { # args: same|may|R  the lines  Compose's reading of K (recorded: `docker compose config`, 2.34)
  local n o lc label key; label="$(printf '%q' "$2")"; printf '%s\n' "$2" >"$ENVT/e"
  for lc in C en_US.UTF-8; do
    o=$(cd "$ENVT" && env -i HOME=/h LC_ALL="$lc" bash -c 'set -euo pipefail; set -a; . ./e >/dev/null 2>&1; printf %s "$K"; printf .' 2>/dev/null) && o="ok:${o%.}" || o=ERR
    n=$(cd "$ENVT" && env -i HOME=/h LC_ALL="$lc" PATH="$PATH" bash -c 'set -euo pipefail; . ./loader.sh; load_env_file ./e; printf %s "$K"; printf .' 2>err) && n="ok:${n%.}" || n=REF
    if [[ "$n" == REF ]]; then echo refused; else echo taken; fi >>"$ENVT/seen"
    if [[ "$n" != REF ]]; then
      [[ "$o" == "$n" && "$3" == "$n" ]] || fail "$lc: $label is taken, but the containers had $(printf '%q' "$o") and Compose reads $(printf '%q' "$3")"
    elif [[ "$1" == same ]]; then
      fail "$lc: $label reads alike everywhere and is refused"
    else
      grep -q 'line [0-9]*:' "$ENVT/err" || fail "$lc: $label is refused without its line"
      key="$(sed -n 's/.*line [0-9]*: \([A-Za-z_][A-Za-z0-9_]*\) .*/\1/p' "$ENVT/err" | sed -n 1p)"
      [[ -z "$key" || "$key" == is || "$key" == has ]] || { grep -q "docker inspect .*grep '^${key}='" "$ENVT/err" && grep -q "${key}='value'" "$ENVT/err"; } \
        || fail "$lc: $label is refused without the command that shows the value and how to write it"
    fi
  done
}
# shellcheck disable=SC2016
env_table() {
envcase same K=plain123 ok:plain123
envcase same K=A_b.c:/@%+=,-d ok:A_b.c:/@%+=,-d
envcase same K=c2VjcmV0== ok:c2VjcmV0==
envcase same K=pa\#ss ok:pa\#ss
envcase same K=\#Lead1ng\# ok:\#Lead1ng\#
envcase same K=\#x ok:\#x
envcase same K=p\{a\}\*\?\[0\] ok:p\{a\}\*\?\[0\]
envcase same K=pa\^ss! ok:pa\^ss!
envcase same K=https://h.example/p ok:https://h.example/p
envcase same K=\'single\ \$x\ \`y\`\ \\z\ \"q\"\' ok:single\ \$x\ \`y\`\ \\z\ \"q\"
envcase same K=\'two\ words\ \#\ not\ a\ comment\' ok:two\ words\ \#\ not\ a\ comment
envcase R K=\'C:\\cache\\\' ERR
envcase same K=\'C:\\cache\\\\\' ok:C:\\cache\\\\
envcase same K=\'C:\\ca\\che\' ok:C:\\ca\\che
envcase R K=\'it\\\'s\' ok:it\'s
envcase same K=\"dq\ words\" ok:dq\ words
envcase same K=\"pa\#ss\ !\^\*\" ok:pa\#ss\ !\^\*
envcase same K=\"it\'s\" ok:it\'s
envcase same K=\"\" ok:
envcase same K=\'\' ok:
envcase same K= ok:
envcase R K=\ \#\ only\ a\ comment ok:\#\ only\ a\ comment
envcase same K=val\ \#\ note ok:val
envcase same K=\"val\"\ \#\ note ok:val
envcase same K=\'val\'\ \#\ note ok:val
envcase R K=\"val\"\#note ok:val
envcase R K=\"a\"b ok:a
envcase R K=\'a\'b ok:a
envcase R K=back\\slash9 ok:back\\slash9
envcase R K=it\'s\'9 ok:it\'s\'9
envcase R K=qu\"o\"te9 ok:qu\"o\"te9
envcase R K=pa\$\$wd ok:pa\$wd
envcase R K=\~/dir ok:~/dir
envcase R K=\~ ok:~
envcase R K=a:\~/b ok:a:~/b
envcase same K=a\~b ok:a~b
envcase R K=pa\;ss ok:pa\;ss
envcase R K=pa\&ss ok:pa\&ss
envcase R K=pa\|ss ok:pa\|ss
envcase R K=pa\<ss ok:pa\<ss
envcase R K=pa\>ss ok:pa\>ss
envcase R K=\(pa\) ok:\(pa\)
envcase R K=pa\`echo\ x\` ok:pa\`echo\ x\`
envcase R K=pa\$\(echo\ x\) ok:pa\$\(echo\ x\)
envcase R K=two\ words ok:two\ words
envcase R K=\ \ padded ok:padded
envcase R K=C:\\cache ok:C:\\cache
envcase R K=trail\\ ok:trail\\
envcase R K=a\\\ b ok:a\\\ b
envcase same K=\$HOME ok:/h
envcase may K=pa\$ ok:pa\$
envcase R K=pa\$1 ok:pa\$1
envcase R K=pa\$n ok:pa
envcase R K=pa\$line ok:pa
envcase R K=pa\$key ok:pa
envcase R K=pa\$name ok:pa
envcase R K=pa\$rest ok:pa
envcase R K=pa\$_le_n ok:pa
envcase R K=pa\$word1 ok:pa
envcase may K=\$\{X:+y\} ok:
envcase R K=\$\{X:\?y\} ERR
envcase may K=\$\{UNSET_ONE:-def\} ok:def
envcase may K=\"\$\{UNSET_ONE:-def\}\" ok:def
envcase may K=\$\{UNSET_ONE:-\~x\} ok:~x
envcase same K=\"a\\\"b\" ok:a\"b
envcase same K=\"a\\\$b\" ok:a\$b
envcase same K=\"a\\\\b\" ok:a\\b
envcase R K=\"a\\nb\" ok:a$'\n'b
envcase R K=\"a\\tb\" ok:a$'\t'b
envcase may K=\"a\\qb\" ok:a\\qb
envcase R K=\"a\`b\" ok:a\`b
envcase R K=\"a\\\`b\" ok:a\\\`b
envcase R K=\"pa\$\$\" ok:pa\$
envcase same K=x=y ok:x=y
envcase R K=val$'\t'\#\ note ok:val$'\t'\#\ note
envcase R K=val\ $'\t'\#note ok:val\ $'\t'\#note
envcase may K=val$'\t'\ \#note ok:val
envcase same K=\"val\"$'\t'\#\ note ok:val
envcase same K=val\ \  ok:val
envcase same export\ K=v ok:v
envcase same \ \ K=v ok:v
envcase same K=\"v\"\ \ \  ok:v
envcase same K=a\ \#b\ \#c ok:a
envcase R K=v\ \'x\' ok:v\ \'x\'
envcase R K\ =v ok:v
envcase R K+=v ERR
envcase R K.x=v ok:
envcase R K ok:
envcase same K=\'first$'\n'second\' ok:first$'\n'second
envcase same K=\"first$'\n'second\ \#\ x\" ok:first$'\n'second\ \#\ x
envcase same K=\"first$'\n'$'\n'third\" ok:first$'\n'$'\n'third
envcase may K=\"first$'\n'sec\\ond\" ok:first$'\n'sec\\ond
envcase R K=\'open ERR
envcase R K=v$'\r' ok:v
envcase may K=\"a$'\r'$'\n'b\" ok:a$'\r'$'\n'b
envcase same A=base$'\n'K=\$A-x ok:base-x
envcase same A=base$'\n'K=\"\$\{A\}y\" ok:basey
envcase R K=\$A$'\n'A=later ok:
envcase R K=Pass12\$_ ok:Pass12
envcase R K=pa\$SHLVL ok:pa
envcase R K=pa\$PWD ok:pa
envcase R K=pa\$\{RANDOM:-x\} ok:pax
envcase R K=pa\$\{SECONDS\} ok:pa
envcase R K=pa\$\{SCRIPT_DIR:-x\} ok:pax
envcase R $'_=x\nK=$_' ok:x
envcase R $'K=x\302\240' ok:x
envcase R $'K=\302\240x' ok:x
envcase R $'K=x\v' ok:x
envcase R $'K=x\f' ok:x
envcase R $'K=x\342\200\250' ok:x
envcase R $'K=x\302\205' ok:x
envcase R $'K=x\342\200\200 # c' ok:x
envcase R $'K="a"\302\240' ok:a
envcase may $'K=\'x\v\'' $'ok:x\v'
envcase same $'K=a\302\240b' $'ok:a\302\240b'
envcase same $'K="x\302\240"' $'ok:x\302\240'
envcase same $'K=\'\302\240 x\'' $'ok:\302\240 x'
envcase R export\ K=pw\{a\,b\}9 ok:pw\{a\,b\}9
envcase R export\ K=a\{1..3\} ok:a\{1..3\}
envcase may export\ K=a\{x\} ok:a\{x\}
envcase may export\ K=p\* ok:p\*
envcase same K=pw\{a\,b\}9 ok:pw\{a\,b\}9
envcase same export\ K=plain-1 ok:plain-1
envcase same K=\"it\'s\\\$5\" ok:it\'s\$5
envcase same K=\"\\\$HOME\" ok:\$HOME
envcase same K=\"\\\$\{X\}\" ok:\$\{X\}
envcase same K=\"a\\\$\\\$b\" ok:a\$\$b
envcase same K=\"a\\\\\$HOME\" ok:a\\/h
envcase same K=\"\\\\\\\$a\" ok:\\\$a
envcase same K=\"x\\\\\" ok:x\\
envcase same K=\"a\\\\\\\"b\" ok:a\\\"b
envcase same K=\"say\ \\\"hi\\\"\" ok:say\ \"hi\"
envcase same $'A=base\nK="$A\\$A"' ok:base\$A
envcase R K=\"a\\\$b\\\`c\" ok:a\$b\\\`c
}
env_table
check_exact "every case of the table ran, and some were taken" "$(wc -l <"$ENVT/seen" | tr -d ' ') $(grep -c '^taken' "$ENVT/seen" | awk '{ print ($1 > 30) }')" "268 1"
pass "the table's values are compared"
if [[ -n "${PIPESHUB_TEST_COMPOSE:-}" ]]; then
  printf 'services: {a: {image: x}}\n' >"$ENVT/compose.yml"
  envcase() {
    local c; printf '%s\n' "$2" >"$ENVT/e"
    c="$(cd "$ENVT" && env -i PATH=/usr/bin:/bin HOME=/h DOCKER_HOST=tcp://127.0.0.1:1 DOCKER_CONFIG="${DOCKER_CONFIG:-/h/.docker}" "$PIPESHUB_TEST_COMPOSE" compose -f compose.yml --env-file e config --environment 2>/dev/null)" \
      && c="ok:$(printf '%s\n' "$c" | awk '/^K=/{p=1; sub(/^K=/,""); print; next} p && !/^(A|HOME|PATH|DOCKER_HOST|DOCKER_CONFIG|PWD|COMPOSE_PROJECT_NAME|SHLVL|_|OTEL_[A-Z_]*)=/{print}')" || c=ERR
    check_exact "Compose still reads $(printf '%q' "$2") as recorded" "$c" "$3"
  }
  env_table
fi

echo "== A .env line that would change a value stops everything before it starts =="
for bad in 'EXTRA_PASSWORD=s3cret\word' 'EXTRA_PASSWORD=#s3cret w' 'EXTRA_PASSWORD=pa$s3cretword' 'EXTRA_PASSWORD="s3cretword' "EXTRA_PASSWORD='s3cret' word"; do
  for args in "--yes" "--upgrade --yes" "--reconfigure --yes"; do
    work="$TMP_ROOT/badenv"; rm -rf "$work"; new_install "$work"; echo "$bad" >>"$work/.env"; line="$(wc -l <"$work/.env" | tr -d ' ')"
    before="$(cksum <"$work/.env")"
    # shellcheck disable=SC2086
    HEALTHY=1 run_in "$work" $args
    [[ "$rc" != 0 ]] && pass "$args refuses $bad" || fail "$args refuses $bad"
    check "$args names the line and key of $bad" "$out" "line ${line}: EXTRA_PASSWORD"
    refute "$args prints no value of $bad" "$out" "s3cret"
    refute "$args starts nothing with $bad" "$(cat "$DOCKER_LOG")" " up -d"
    check_exact "$args leaves .env as it was with $bad" "$(cksum <"$work/.env")" "$before"
  done
done
work="$TMP_ROOT/shellenv"; new_install "$work"; echo "RUN=\$(touch $work/ran)" >>"$work/.env"
HEALTHY=1 run_in "$work" --yes
[[ "$rc" != 0 && ! -e "$work/ran" ]] && pass "text that looks like shell code is refused, not run" || fail "text that looks like shell code is refused, not run"
HEALTHY=1 run_in "$work" --stop
check_exact "--stop still goes on" "$rc $(grep -c ' down' "$DOCKER_LOG")" "0 1"
for line in 'NEO4J_PASSWORD=back\slash9' "NEO4J_PASSWORD=it's'9" 'NEO4J_PASSWORD=pa$$wd'; do
  work="$TMP_ROOT/oneline-bad"; rm -rf "$work"; wrapper_install "$work"; echo "$line" >>"$work/pipeshub/.env"
  : >"$DOCKER_LOG"; TREE="$real" HEALTHY=1 wrapper "$work" --upgrade --version 9.9.9 --yes
  [[ "$rc" != 0 ]] && pass "the one-line upgrade refuses $line" || fail "the one-line upgrade refuses $line"
  check "$line: naming the key" "$out" "NEO4J_PASSWORD"
  check_exact "$line: before a file is replaced" "$(cat "$work/pipeshub/docker-compose.yml") $(ls "$work/pipeshub/.pipeshub-releases" 2>/dev/null)" "# old compose "
  refute "$line: and starts nothing" "$(cat "$DOCKER_LOG")" " up -d"
done
work="$TMP_ROOT/rb-bad"; rollback_install "$work"; cp "$INSTALLER" "$work/install.sh"; echo 'NEO4J_PASSWORD=back\slash9' >>"$work/.env"
rb "$work" 1.0.0
check "rollback.sh says what is wrong with .env" "$rc:$out" "NEO4J_PASSWORD"
refute "and not that a version did not start" "$out" "did not become healthy"
check_exact "and replaces nothing" "$(cat "$work/docker-compose.yml") $(val "$work" IMAGE_TAG)" "# compose 9.9.9 9.9.9"

echo "== What to do about a refused line =="
work="$TMP_ROOT/advice"; new_install "$work"; echo 'NEO4J_PASSWORD=back\s3cret' >>"$work/.env"
HEALTHY=1 run_in "$work" --yes
check "the value in use may differ" "$out" "can differ from the line as typed"
check "with the command that shows it" "$out" "docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' \$(docker ps -aq --filter label=com.docker.compose.project=pxh-day2-test) | grep '^NEO4J_PASSWORD='"
refute "and no value" "$out" "s3cret"
check "a value with a quote and a dollar has a way to be written" "$out" 'write NEO4J_PASSWORD="value" with \$ for $'

echo "== A start time where ps has none =="
eval "$(sed -n '/^proc_started()/,/^}/p' "$INSTALLER")"
nops="$TMP_ROOT/nops"; mkdir -p "$nops"; printf '#!/bin/sh\nexit 1\n' >"$nops/ps"; chmod +x "$nops/ps"
if [[ -d /proc/$$ ]]; then
  [[ -n "$(PATH="$nops:$PATH" proc_started $$)" ]] && pass "comes from /proc" || fail "comes from /proc"
else
  check_exact "is empty, not wrong, without /proc" "$(PATH="$nops:$PATH" proc_started $$)" ""
fi

echo "== A script that stops short does not exit 0 =="
for f in "$INSTALLER" "$ROOT_INSTALLER" "$COMPOSE_DIR/rollback.sh"; do
  { sed -n '/^_FINISHED=false$/,/^trap on_exit EXIT$/p' "$f"; grep -m1 '^set -' "$f"; printf '_AT_EXIT=true\necho "${unset_name}"\n'; } >"$TMP_ROOT/short.sh"
  rc=0; bash "$TMP_ROOT/short.sh" >/dev/null 2>&1 || rc=$?
  [[ "$rc" != 0 ]] && grep -q '^trap on_exit EXIT$' "$TMP_ROOT/short.sh" && pass "${f#"$COMPOSE_DIR"/}: an unset variable" || fail "${f#"$COMPOSE_DIR"/}: an unset variable"
done
check_exact "the one-line installer cut off in transit does not exit 0" \
  "$(rc=0; sed '/^note "Launching installer/,$d' "$ROOT_INSTALLER" | sed '1,/^trap on_exit EXIT/!d' | bash >/dev/null 2>&1 || rc=$?; [[ $rc != 0 ]] && echo failed)" failed

echo "== The printed sudo command keeps the settings =="
work="$TMP_ROOT/sudo-hint"; wrapper_install "$work"; chmod 000 "$work/pipeshub/.env"
PIPESHUB_VERSION=9.9.9 PIPESHUB_PUBLIC_URL="https://a b.example" PIPESHUB_SETUP_TOKEN=s3cretvalue wrapper "$work" --upgrade --yes
chmod 600 "$work/pipeshub/.env"
check_exact "an unreadable .env stops it" "$rc" 1
check "the folder is carried" "$out" "PIPESHUB_DIR=$work/pipeshub"
check "so is the version" "$out" "PIPESHUB_VERSION=9.9.9"
check "quoted" "$out" 'PIPESHUB_PUBLIC_URL=https://a\ b.example'
check "a secret is named" "$out" "PIPESHUB_SETUP_TOKEN"
refute "and not printed" "$out" "s3cretvalue"

echo "== Only this machine's own address may be plain HTTP =="
for url in "http://127.0.0.1@evil.com" "http://127.0.0.1.nip.io" "http://localhost.evil.com" "http://LOCALHOST.EVIL.COM:8080/x" "http://[::1]@evil.com" "http://evil.com/@localhost" "http://1270.0.0.1" "http://127.999.0.1" "http://evil.com\\@127.0.0.1" "http://[::1].evil.com"; do
  work="$TMP_ROOT/url"; rm -rf "$work"; new_install "$work"
  PIPESHUB_PUBLIC_URL="$url" HEALTHY=1 run_in "$work" --reconfigure --yes --print-env-only
  check_exact "$url is refused" "$rc" 1
  check "$url: as plain HTTP" "$out" "plain HTTP"
done
for url in "http://LOCALHOST:3000" "http://127.0.0.1:47391/app" "http://127.5.6.7" "http://[::1]:3000" "http://user@localhost:3000"; do
  work="$TMP_ROOT/url"; rm -rf "$work"; new_install "$work"
  PIPESHUB_PUBLIC_URL="$url" HEALTHY=1 run_in "$work" --reconfigure --yes --print-env-only
  check_exact "$url is this machine" "$rc" 0
done

P="$(wc -l <"$PASS_FILE" | tr -d ' ')"; F="$(wc -l <"$FAIL_FILE" | tr -d ' ')"
echo; echo "Results: ${P} passed, ${F} failed"
[[ "$F" -eq 0 ]] || { sed 's/^/  - /' "$FAIL_FILE"; exit 1; }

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
. "$SCRIPT_DIR/roomy_mac.sh"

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
  "inspect cid-"*) s="${2#cid-}"; all=";${BASE_STATES:-};"; all="${all#*;$s=}"; echo "${all%%;*}"; exit 0 ;;
  "inspect "*" cid-"*) s="${!#}"; s="${s#cid-}"; s="${s%-full}"; all=";${STORE_STATES:-};"; all="${all#*;$s=}"; echo "${all%%;*}"; exit 0 ;;
  # APP_IMAGE_ID: the image id of the app's container, which is there when this is set.
  "inspect -f {{.Image}} "*) echo "${APP_IMAGE_ID:-}"; exit 0 ;;
  # APP_ID_FILE: holds the id of the app's container.
  "ps -aq "*service=pipeshub-ai*) [[ -z "${APP_IMAGE_ID:-}" ]] || { echo appid; exit 0; }
    [[ -z "${APP_ID_FILE:-}" ]] || { cat "$APP_ID_FILE"; exit 0; }
    [[ -z "${STORE_RECORD:-}" || -n "${NO_APP:-}" ]] || echo appid; exit 0 ;;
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
    # The image the first Compose file names, as Compose answers; that of 2.x for a file which is no more than a stub.
    *" config --images qdrant "*)
      image="$(sed -n 's/^ *image: *\(qdrant\/qdrant:[^ }"]*\).*/\1/p' "$(sed -E -e 's/^.* -f ([^ ]+).*$/\1/' -e t -e 's/.*/docker-compose.yml/' <<<"${*:1:4}")" 2>/dev/null | sed -n 1p)"
      echo "${image:-qdrant/qdrant:v1.20.2}"; exit 0 ;;
    " volume inspect "*_qdrant_storage*|" image inspect qdrant/"*) exit 0 ;;
    *" stop pipeshub-ai qdrant "*) q_step stop; exit 0 ;;
    " run -d "*) v="${*: -2:1}"; q_step "open:${v##*:v}"; exit 0 ;;
    *" --entrypoint du "*) printf '10\t/qdrant/storage\n'; exit 0 ;;
    *" --entrypoint tar "*) q_step copy; echo copy; exit 0 ;;
    *" --entrypoint rm "*) q_step clear; rm -f "$QVOL/${last##*/}"; exit 0 ;;
    " volume ls -q "*) [[ -z "${VOLUMES:-}" ]] || { echo "$VOLUMES"; exit 0; }; printf 'pxh-day2-test_qdrant_storage\npipeshub-ai_qdrant_storage\n'; exit 0 ;;
    # Q_NO_READ=1: no image can be run to read the volume.
    *":/qdrant/storage:ro --entrypoint sh "*)
      [[ -z "${Q_NO_READ:-}" ]] || exit 125
      while (( $# )) && [[ "$1" != -c ]]; do shift; done
      script="$2"; shift 3; on_disk=()
      for f in "$@"; do on_disk+=("${f/#\/qdrant\/storage/$QVOL}"); done
      sh -c "$script" _ ${on_disk[@]+"${on_disk[@]}"}; exit ;;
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
    # LABELS="version|capabilities" of the images here, those of a 2.x unless a test says otherwise; "unreadable", none.
    # LABELS_PIN: those of a pinned digest, when they differ from the tag's.
    [[ "$*" != *labels:* || "$*" != *@sha256:* || -z "${LABELS_PIN:-}" ]] || { echo "labels:${LABELS_PIN}"; exit 0; }
    if [[ "$*" == *labels:* ]]; then
      ref="$3"
      # LOCAL_ONLY=1: an image that is not here has no labels to read, as with docker.
      [[ -z "${LOCAL_ONLY:-}" || " ${HAVE:-} " == *" $ref "* ]] || grep -qxF "$ref" "${DOCKER_LOG}.pulled" 2>/dev/null || exit 1
      # LABELS_PULLED: those of a tag once it has been pulled.
      [[ -z "${LABELS_PULLED:-}" ]] || ! grep -qxF "$ref" "${DOCKER_LOG}.pulled" 2>/dev/null || { echo "labels:${LABELS_PULLED}"; exit 0; }
      [[ "${LABELS-}" != unreadable ]] || exit 1
      # Unless a test says otherwise, an image tagged 0.x or 1.x is one, and any other is a 2.x.
      if [[ -n "${LABELS+set}" ]]; then echo "labels:${LABELS}"
      elif [[ "${ref%@*}" =~ :v?([01]\.[0-9][^:/]*)$ ]]; then echo "labels:${BASH_REMATCH[1]}|"
      else echo "labels:2.0.0|sandbox-broker"
      fi
      exit 0
    fi
    # IMAGE_IDS="ref=id;..." the ids of the images here.
    if [[ "$*" == *"{{.Id}}"* ]]; then
      ref="${!#}"; all=";${IMAGE_IDS:-};"; [[ "$all" == *";$ref="* ]] || exit 1; all="${all#*;$ref=}"; echo "${all%%;*}"; exit 0
    fi
    # DIGESTS: the registry digest every image here has, for the runs that are to pin what they pulled.
    if [[ -n "${DIGESTS:-}" && "$*" == *RepoDigests* ]]; then ref="${!#}"; echo "${ref%:*}@${DIGESTS}"; exit 0; fi
    case "$*" in *ai.pipeshub.capabilities*) echo "sandbox-broker,secret-key-file,agent-harness"; exit 0 ;; esac
    for i in "$@"; do
      case " ${HAVE:-} " in *" $i "*) exit 0 ;; esac
      if grep -qxF "$i" "${DOCKER_LOG}.pulled" 2>/dev/null; then exit 0; fi
    done; exit 1 ;;
  "manifest inspect") [[ "${MANIFEST_OK:-1}" == 1 ]]; exit ;;
  "buildx imagetools") [[ -n "${REGISTRY_JSON:-}" ]] || exit 1; echo "$REGISTRY_JSON"; exit 0 ;;
  "buildx "*|"run "*) exit 1 ;;
esac
case " $* " in
  *" ps "*"-a "*|*" ps -a "*) echo "pipeshub-ai  Up" ;;
  *" config -q "*) exit 0 ;;
  *" config --services "*) printf 'pipeshub-ai\nredis\n'; exit 0 ;;
  *" config --images ") printf 'pipeshubai/pipeshub-ai:%s\nexample/built:1\nexample/off:1\nexample/scaled:1\nredis:7\nmongo:8\n' "${IMAGE_TAG:-latest}"; exit 0 ;;
  *" config --images "*) exit 0 ;;
  *" config "*) printf 'services:\n  pipeshub-ai:\n    image: %s\n    x-note:\n      replicas: 0\n  redis:\n    image: "redis:7"\n  mongodb:\n    image: mongo:8\n' "${OVERRIDE_IMAGE:-${PIPESHUB_APP_PINNED:-pipeshubai/pipeshub-ai:${IMAGE_TAG:-latest}}}"
    printf '  off:\n    deploy:\n      replicas: 0\n    image: example/off:1\n  scaled:\n    image: example/scaled:1\n    scale: 0\n  mongo-copy:\n    image: mongo:8\n    scale: 0\n  local:\n    image: example/built:1\n    pull_policy: build\n'; [[ -n "${PLANT:-}" ]] && cat "$PLANT"; exit 0 ;;
  *" logs "*) [[ -n "${PLANT:-}" ]] && cat "$PLANT"; echo "log line for ${!#}"; exit 0 ;;
  *" exec "*python3*) [[ "${HEALTHY:-0}" == 1 ]]; exit ;;
  # ORG_EXISTS=1: the app answers that the first organisation was created.
  *" exec "*/api/v1/org/exists*) [[ "${HEALTHY:-0}" == 1 ]] || exit 1; echo "{\"exists\":$([[ "${ORG_EXISTS:-0}" == 1 ]] && echo true || echo false)}"; exit 0 ;;
  *" exec "*) [[ "${HEALTHY:-0}" == 1 ]] || exit 1; echo '{"services":{"query":"healthy"}}'; exit 0 ;;
  # A pull that works brings the images of the tag asked for.
  *" pull "*) [[ "${PULL_FAILS:-0}" != 1 ]] || exit 1
    [[ "${1:-}" != pull ]] || printf '%s\n' "${!#}" >>"${DOCKER_LOG}.pulled"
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
  https://get.pipeshub.com/install)
    if [[ -n "$out" ]]; then cp "${ONE_LINER:-/nonexistent}" "$out"; else cat "${ONE_LINER:-/nonexistent}"; fi; exit ;;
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
refute "nor one of a service scaled to 0" "$out" "example/off"
refute "in the short form too" "$out" "example/scaled"
check_exact ".env and the files are as they were" "$(files_of "$work")" "$before"
refute "nothing is started, stopped or recreated" "$(cat "$DOCKER_LOG")" " up "
work="$TMP_ROOT/pull-fails-third"; new_install "$work"; before="$(files_of "$work")"
HAVE="pipeshubai/pipeshub-ai:9.9.9 redis:7" PULL_FAILS=1 run_in "$work" --upgrade --version 9.9.9 --yes
check_exact "a store image alone missing: the run fails" "$rc" 1
check "naming it, though a service scaled to 0 has the same image" "$out" "mongo:8"
refute "and not one that is here, its name in quotes" "$out" "redis:7"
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
  cp "$COMPOSE_DIR"/docker-compose.postgres-docstore.yml "$COMPOSE_DIR"/docker-compose.postgres-graph.yml "$1/"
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
for fn in compose_download_files installer_download_files store_override_files; do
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
work="$TMP_ROOT/rollback"; mkdir -p "$work/.pipeshub-releases/v8.0.0"; cp "$COMPOSE_DIR/rollback.sh" "$work/"
printf 'IMAGE_TAG=9.9.9\nPIPESHUB_IMAGE=registry.example/mirror/app\nAPP_PORT=3000\n' >"$work/.env"
printf '#!/usr/bin/env bash\necho "current $PIPESHUB_KEEP_FILES" >>"%s/ran"\n' "$work" >"$work/install.sh"
printf '#!/usr/bin/env bash\necho "old $PIPESHUB_KEEP_FILES" >>"%s/ran"\n' "$work" >"$work/.pipeshub-releases/v8.0.0/install.sh"
echo "# compose 9.9.9" >"$work/docker-compose.yml"; echo "# compose 8.0.0" >"$work/.pipeshub-releases/v8.0.0/docker-compose.yml"
echo v9.9.9 >"$work/.pipeshub-release"
: >"$DOCKER_LOG"; rc=0
out="$(HAVE="registry.example/mirror/app:8.0.0 pipeshubai/pipeshub-sandbox:8.0.0" MANIFEST_OK=0 bash "$work/rollback.sh" 8.0.0 </dev/null 2>&1)" || rc=$?
check_exact "images on this machine need no registry" "$rc" 0
check "it checks the configured repository" "$(cat "$DOCKER_LOG")" "registry.example/mirror/app:8.0.0"
refute "not the public one" "$(cat "$DOCKER_LOG")" "pipeshubai/pipeshub-ai:"
check "the compose file of the target is back" "$(cat "$work/docker-compose.yml")" "# compose 8.0.0"
check_exact "its installer ran, told to fetch nothing" "$(cat "$work/ran")" "old 1"
check_exact "the marker follows" "$(cat "$work/.pipeshub-release")" v8.0.0
check "the replaced set is kept" "$(cat "$work/.pipeshub-releases/v9.9.9/docker-compose.yml")" "# compose 9.9.9"
printf '#!/usr/bin/env bash\ngrep -q "IMAGE_TAG=9.9.9" "%s/.env"\n' "$work" >"$work/.pipeshub-releases/v8.0.0/install.sh"
sed 's/^IMAGE_TAG=.*/IMAGE_TAG=9.9.9/' "$work/.env" >"$work/.env.t" && mv "$work/.env.t" "$work/.env"
echo v9.9.9 >"$work/.pipeshub-release"; echo "# compose 9.9.9" >"$work/docker-compose.yml"
printf '#!/usr/bin/env bash\ntrue\n' >"$work/install.sh"; cp "$work/install.sh" "$work/.pipeshub-releases/v9.9.9/install.sh"
rc=0; out="$(HAVE="registry.example/mirror/app:8.0.0 pipeshubai/pipeshub-sandbox:8.0.0" bash "$work/rollback.sh" 8.0.0 </dev/null 2>&1)" || rc=$?
check_exact "a rollback that fails exits 1" "$rc" 1
check_exact "with the files, marker and tag as before" "$(cat "$work/docker-compose.yml") $(cat "$work/.pipeshub-release") $(val "$work" IMAGE_TAG)" "# compose 9.9.9 v9.9.9 9.9.9"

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
    # A suite started in the background hands down an ignored SIGINT, which bash then cannot trap.
    signal.signal(signal.SIGINT, signal.SIG_DFL)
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
    # A suite started in the background hands down an ignored SIGINT, which bash then cannot trap.
    signal.signal(signal.SIGINT, signal.SIG_DFL)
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
    # A suite started in the background hands down an ignored SIGINT, which bash then cannot trap.
    signal.signal(signal.SIGINT, signal.SIG_DFL)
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
: >"$work/.restore-incomplete"; rc=0; out="$(cd "$work" && bash ./rollback.sh 8.0.0 </dev/null 2>&1)" || rc=$?
check "rollback.sh refuses after an unfinished restore" "$rc:$out" "1:"
check_exact "leaving .env" "$(cmp -s "$work/.env" "$work/env.before" && echo same)" same
rm "$work/.restore-incomplete"; mkdir -p "$work/scripts"; cp "$COMPOSE_DIR/scripts/pipeshub-updater.sh" "$work/scripts/"; hold "$work"
rc=0; out="$(cd "$work" && HAVE="$HAVE pipeshubai/pipeshub-ai:8.0.0" bash ./rollback.sh 8.0.0 </dev/null 2>&1)" || rc=$?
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
with_updater() { mkdir -p "$1/scripts"; cp "$COMPOSE_DIR/scripts/pipeshub-updater.sh" "$1/scripts/"; }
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
rollback_install() { # args: dir -> an install on 9.9.9 with the files of 8.0.0 kept
  mkdir -p "$1/.pipeshub-releases/v8.0.0"; cp "$COMPOSE_DIR/rollback.sh" "$1/"; with_updater "$1"
  printf 'IMAGE_TAG=9.9.9\nAPP_PORT=3000\n' >"$1/.env"
  printf '#!/usr/bin/env bash\ntrue\n' >"$1/install.sh"; cp "$1/install.sh" "$1/.pipeshub-releases/v8.0.0/install.sh"
  echo "# compose 9.9.9" >"$1/docker-compose.yml"; echo "# compose 8.0.0" >"$1/.pipeshub-releases/v8.0.0/docker-compose.yml"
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
work="$TMP_ROOT/rel-rollback"; rollback_install "$work"; rb "$work" 8.0.0; check_exact "rollback exits 0" "$rc" 0; no_lock "after rollback.sh" "$work"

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
rb "$work" 8.0.0; chmod 755 "$work/.pipeshub-upgrade.lock"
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

echo "== Nothing goes back from 2.0 to 1.x =="
back_refused() { # args: what was asked, dir -> it failed, said why and where to read more, and left .env and the files
  check "$1: refused" "$rc:$out" "1:"
  check "$1: saying why" "$out" "2.0 converts the search data (Qdrant)"
  check "$1: and what to do instead" "$out" "ADVANCED_DEPLOYMENT.md#going-back-to-1x"
  check_exact "$1: .env and the files are as they were" "$(state_sum "$2")" "$before"
  refute "$1: nothing is started" "$(cat "$DOCKER_LOG")" " up "
}
state_sum() { (cd "$1" && cat .env docker-compose.yml install.sh .pipeshub-release .pipeshub-image-history 2>/dev/null || true) | cksum; }
for back in 1.3.0 1.3.0-slim v1.0.0 0.7.1 1.4.0-rc.1; do
  work="$TMP_ROOT/back-$back"; rollback_install "$work"; before="$(state_sum "$work")"; : >"$DOCKER_LOG"
  rb "$work" "$back"; back_refused "rollback.sh $back" "$work"
done
work="$TMP_ROOT/back-last"; rollback_install "$work"; : >"$DOCKER_LOG"
printf '2026-01-01T00:00:00Z 1.3.0\n' >"$work/.pipeshub-image-history"; before="$(state_sum "$work")"
rb "$work" ""; back_refused "rollback.sh with no version, after an upgrade from 1.3.0" "$work"
# 2.x records in .env which Qdrant opened the data. A rolling tag, or one from before an upgrade that stopped, says nothing.
opened_by_2x="QDRANT_STORAGE_VERSION=1.20.2"
for on in slim 1.3.0; do
  work="$TMP_ROOT/back-rb-$on"; rollback_install "$work"; printf 'IMAGE_TAG=%s\n%s\n' "$on" "$opened_by_2x" >"$work/.env"
  before="$(state_sum "$work")"; : >"$DOCKER_LOG"; rb "$work" 1.2.0; back_refused "rollback.sh on $on, data opened by 2.x" "$work"
done
for on in 1.3.0 "'1.3.0'" slim; do
  work="$TMP_ROOT/back-1x"; rm -rf "${work:?}"; rollback_install "$work"; printf 'IMAGE_TAG=%s\nAPP_PORT=3000\n' "$on" >"$work/.env"
  rb "$work" 1.2.0; check_exact "an install on $on whose data is from 1.x goes back within 1.x" "$rc $(val "$work" IMAGE_TAG)" "0 1.2.0"
done
# An upgrade that stopped while it converted the data: .env does not name the new Qdrant yet, only that 2.x began.
work="$TMP_ROOT/back-rb-half"; rollback_install "$work"; printf 'IMAGE_TAG=slim # rolling\nPIPESHUB_DATA_2X=true # by 2.x\n' >"$work/.env"
before="$(state_sum "$work")"; : >"$DOCKER_LOG"; rb "$work" 1.2.0; back_refused "rollback.sh after a conversion that stopped part way" "$work"
work="$TMP_ROOT/back-inner-half"; new_install "$work" slim; UP_FAILS=1 run_in "$work" --yes
check_exact "a first start that fails has marked the data" "$rc $(val "$work" PIPESHUB_DATA_2X) $(val "$work" QDRANT_STORAGE_VERSION)" "1 true "
before="$(state_sum "$work")"; run_in "$work" --upgrade --version 1.3.0 --yes; back_refused "./install.sh after it" "$work"
HEALTHY=1 run_in "$work" --reconfigure --yes --print-env-only; check_exact "--reconfigure keeps the mark" "$(val "$work" PIPESHUB_DATA_2X)" true
work="$TMP_ROOT/back-rb-built"; rollback_install "$work"; echo IMAGE_SOURCE=local >>"$work/.env"
rb "$work" 1.3.0; check_exact "rollback.sh: a tag that names an image built here is not a release" "$rc" 0
work="$TMP_ROOT/back-race"; rollback_install "$work"; printf 'IMAGE_TAG=1.3.0\n' >"$work/.env"; mkdir -p "$work/scripts"; : >"$DOCKER_LOG"
printf '#!/bin/sh\nprintf "IMAGE_TAG=2.0.0\\n" >"%s/.env"\n' "$work" >"$work/scripts/pipeshub-updater.sh"
rb "$work" 1.2.0; before="$(state_sum "$work")"; back_refused "rollback.sh when an upgrade to 2.0 ends as it takes the lock" "$work"
check_exact "leaving the upgraded version" "$(val "$work" IMAGE_TAG) $(cat "$work/.pipeshub-release")" "2.0.0 v9.9.9"
work="$TMP_ROOT/back-race-2x"; rollback_install "$work"; mkdir -p "$work/scripts"; : >"$DOCKER_LOG"
printf '#!/bin/sh\nprintf "IMAGE_TAG=9.9.10\\n" >"%s/.env"\n' "$work" >"$work/scripts/pipeshub-updater.sh"
rb "$work" 8.0.0; check "an upgrade within 2.x that ends as it takes the lock stops the rollback too" "$rc:$out" "changed the version from 9.9.9 to 9.9.10"
check_exact "leaving that version, and no history" "$(val "$work" IMAGE_TAG) $(cat "$work/.pipeshub-release" "$work/.pipeshub-image-history" 2>/dev/null)$(grep -c ' up ' "$DOCKER_LOG")" "9.9.10 v9.9.90"
for on in 2.0.0 2.0.0-rc.1-slim slim 1.3.0; do
  work="$TMP_ROOT/back-inner-$on"; new_install "$work" "$on"
  [[ "$on" == 2.* ]] || echo "$opened_by_2x" >>"$work/.env"
  before="$(state_sum "$work")"; run_in "$work" --upgrade --version 1.2.0 --yes; back_refused "./install.sh on $on" "$work"
done
work="$TMP_ROOT/back-inner-1x"; new_install "$work" slim
run_in "$work" --upgrade --version 1.2.0 --print-env-only --yes; refute "a rolling tag whose data is from 1.x is not refused" "$out" "cannot go back"
work="$TMP_ROOT/back-built"; new_install "$work" local; printf 'IMAGE_SOURCE=local\n%s\n' "$opened_by_2x" >>"$work/.env"; before="$(state_sum "$work")"
PIPESHUB_IMAGE_SOURCE=prebuilt run_in "$work" --upgrade --version 1.3.0 --yes; back_refused "from an image built here to the published 1.3.0" "$work"
work="$TMP_ROOT/back-build-now/deployment/docker-compose"; new_install "$work" 2.0.0; : >"$TMP_ROOT/back-build-now/Dockerfile"
cp "$COMPOSE_DIR/docker-compose.build.neo4j.yml" "$work/"; HEALTHY=1 PIPESHUB_IMAGE_SOURCE=local run_in "$work" --upgrade --version 1.3.0 --yes
check_exact "a tag for an image that this run builds is not a release" "$rc $(val "$work" IMAGE_SOURCE) $(val "$work" IMAGE_TAG)" "0 local 1.3.0"
check "which is a build" "$(cat "$DOCKER_LOG")" " up -d --build"
HEALTHY=1 run_in "$work" --upgrade --version 1.2.0 --yes
check_exact "nor is one for an image built here earlier" "$rc $(val "$work" IMAGE_SOURCE) $(val "$work" IMAGE_TAG)" "0 local 1.2.0"
work="$TMP_ROOT/back-wizard-source"; new_install "$work" local; printf 'IMAGE_SOURCE=local\n%s\n' "$opened_by_2x" >>"$work/.env"
before="$(state_sum "$work")"; : >"$DOCKER_LOG"; rc=0
out="$(cd "$work" && printf '1\n%.0s' {1..30} | PIPESHUB_DEPLOY_TYPE=slim PIPESHUB_GRAPH_DB=neo4j PIPESHUB_BROKER=redis PIPESHUB_KV_STORE=redis \
  PIPESHUB_STORES=classic bash ./install.sh --reconfigure --version 1.3.0 2>&1)" || rc=$?
check "the wizard asks for the source" "$out" "Image source?"; back_refused "1.3.0 with the published image as the wizard's answer" "$work"
work="$TMP_ROOT/back-wizard"; new_install "$work" 2.0.0; before="$(state_sum "$work")"; : >"$DOCKER_LOG"; rc=0
out="$(cd "$work" && printf '1.3.0\n%.0s' {1..30} | PIPESHUB_DEPLOY_TYPE=slim PIPESHUB_GRAPH_DB=neo4j PIPESHUB_BROKER=redis PIPESHUB_KV_STORE=redis \
  PIPESHUB_STORES=classic PIPESHUB_IMAGE_SOURCE=prebuilt bash ./install.sh --reconfigure 2>&1)" || rc=$?
check "the wizard asks for the tag" "$out" "Image tag to deploy?"; back_refused "1.3.0 as the wizard's answer" "$work"
old_1x="$TMP_ROOT/release-1x"; make_release "$old_1x"; sed '/^x-pipeshub-files:/d; s/pipeshub-qdrant-version/x/; s/APP_BIND_ADDRESS/x/g; s/DOC_STORE/x/; s#qdrant/qdrant:v[0-9.]*#qdrant/qdrant:v1.15#' "$old_1x/docker-compose.yml" >"$old_1x/c" && mv "$old_1x/c" "$old_1x/docker-compose.yml"
for ask in "--upgrade --version 1.3.0" "--upgrade"; do
  work="$TMP_ROOT/back-one-line${ask//[^0-9]/}"; wrapper_install "$work"; : >"$DOCKER_LOG"
  cp "$COMPOSE_DIR/docker-compose.yml" "$work/pipeshub/"; printf 'IMAGE_TAG=2.0.0-rc.1\n' >"$work/pipeshub/.env"; before="$(state_sum "$work/pipeshub")"
  # With no version, a candidate's next release is the latest one, which can still be a 1.x.
  LATEST=v1.3.0 TREE="$old_1x" wrapper "$work" $ask --yes; back_refused "the one-line installer, $ask" "$work/pipeshub"
done
on_2x() { # args: dir IMAGE_TAG -> a standalone install that runs a candidate of 2.0
  new_install "$1" "$2"; echo "$opened_by_2x" >>"$1/.env"; echo v2.0.0-rc.1 >"$1/.pipeshub-release"; before="$(state_sum "$1")"
}
for ask in "2.0.0-rc.1 --upgrade --version latest" "2.0.0-rc.1 --upgrade --version slim" "slim --upgrade" "latest --upgrade"; do
  work="$TMP_ROOT/back-latest-${ask//[^a-z0-9]/}"; on_2x "$work" "${ask%% *}"
  LATEST=v1.3.0 RELEASE_TREE="$old_1x" run_in "$work" ${ask#* } --yes; back_refused "./install.sh ${ask#* } on ${ask%% *}, latest release 1.3.0" "$work"
  check_exact "with nothing left of the download" "$(find "$work" -maxdepth 1 -name '.download*')" ""
done
for leave in --stop --doctor; do
  for by in inner one-line one-line-ref; do
    work="$TMP_ROOT/leave$leave-$by"; on_2x "$work/pipeshub" 2.0.0; cp "$ROOT_INSTALLER" "$work/install.sh"; : >"$CURL_LOG"
    case "$by" in
      inner) PIPESHUB_VERSION=1.3.0 RELEASE_TREE="$old_1x" run_in "$work/pipeshub" "$leave" ;;
      one-line) PIPESHUB_VERSION=1.3.0 TREE="$old_1x" wrapper "$work" "$leave" ;;
      one-line-ref) PIPESHUB_REF=v1.3.0 TREE="$old_1x" wrapper "$work" "$leave" ;;
    esac
    [[ "$leave" == --doctor ]] || check_exact "$leave with a version named goes on ($by)" "$rc" 0
    check_exact "$leave leaves the files of this install ($by)" "$(state_sum "$work/pipeshub") $(cat "$work/pipeshub/.pipeshub-release")" "$before v2.0.0-rc.1"
    refute "$leave downloads none ($by)" "$(cat "$CURL_LOG")" "/v1.3.0/"
  done
done
work="$TMP_ROOT/back-new"; wrapper_install "$work"; rm "$work/pipeshub/.env" "$work/pipeshub/docker-compose.yml"
TREE="$old_1x" wrapper "$work" --version 1.3.0 --yes; refute "a new install of 1.x is not refused" "$out" "cannot go back"

echo "== A rolling tag or a typed one does not lead back to 1.x =="
ONE_X='|' TWO_X='2.0.0|sandbox-broker'
reg() { printf '{"linux/amd64":{"config":{"Labels":{%s}}}}' "$1"; }
REG_1X="$(reg '"org.opencontainers.image.version":""')"
REG_2X="$(reg '"ai.pipeshub.capabilities":"sandbox-broker","org.opencontainers.image.version":"2.0.0"')"
no_up() { refute "$1: nothing is started" "$(cat "$DOCKER_LOG")" " up -d"; }
for ask in "slim --upgrade --version latest" "latest --upgrade --version slim" "latest --no-pull --version latest" "slim --upgrade"; do
  work="$TMP_ROOT/to1x-${ask//[^a-z0-9]/}"; new_install "$work" "${ask%% *}"; echo "$opened_by_2x" >>"$work/.env"
  LABELS="$ONE_X" HEALTHY=1 run_in "$work" ${ask#* } --yes
  check "./install.sh ${ask#* } on ${ask%% *}, the image is a 1.x: refused" "$rc:$out" "1:"; check "  and says why" "$out" "cannot go back"
  no_up "  ${ask#* }"; check_exact "  .env keeps its tag" "$(val "$work" IMAGE_TAG)" "${ask%% *}"
done
for typed in 1.3.0 "'1.2.0'" v1.3.0-slim; do
  for flags in "" --upgrade --no-pull; do
    work="$TMP_ROOT/typed-${typed//[^a-z0-9]/}${flags}"; new_install "$work" 1.3.0; echo "$opened_by_2x" >>"$work/.env"; sed -i.bak "s/^IMAGE_TAG=.*/IMAGE_TAG=$typed/" "$work/.env"; before="$(state_sum "$work")"
    HEALTHY=1 run_in "$work" $flags --yes; back_refused "./install.sh $flags with IMAGE_TAG=$typed typed into .env" "$work"
  done
done
work="$TMP_ROOT/typed-over"; new_install "$work" 1.3.0; echo "$opened_by_2x" >>"$work/.env"
HEALTHY=1 run_in "$work" --upgrade --version 9.9.9 --yes; check_exact "naming a 2.x release over it goes on" "$rc $(val "$work" IMAGE_TAG)" "0 9.9.9"
for labels in "$TWO_X" '|sandbox-broker'; do
  work="$TMP_ROOT/to2x${labels//[^a-z0-9]/x}"; new_install "$work" slim; echo "$opened_by_2x" >>"$work/.env"
  LABELS="$labels" HEALTHY=1 run_in "$work" --upgrade --version latest --yes
  check_exact "latest with labels '$labels' is 2.x: goes on" "$rc $(val "$work" IMAGE_TAG)" "0 latest"
  refute "  without a warning about the release" "$out" "Cannot tell which release"
done
work="$TMP_ROOT/to2x-version-only"; new_install "$work" slim; echo "$opened_by_2x" >>"$work/.env"
LABELS='2.0.0|' HEALTHY=1 run_in "$work" --upgrade --version latest --yes
check "a version label alone does not make an image 2.x, since a base image can carry one" "$rc:$out" "1:"
no_up "  a version label alone"
for mark in "$opened_by_2x" PIPESHUB_DATA_2X=true; do
  work="$TMP_ROOT/to-unknown-${mark%%=*}"; new_install "$work" slim; echo "$mark" >>"$work/.env"
  LABELS=unreadable HEALTHY=1 run_in "$work" --no-pull --version latest --yes
  check "labels that cannot be read, data marked by ${mark%%=*}: refused" "$rc:$out" "1:"
  check "  asking for a release by number" "$out" "--upgrade --version X.Y.Z"
  no_up "  unreadable labels"; check_exact "  .env keeps its tag" "$(val "$work" IMAGE_TAG)" slim
done
work="$TMP_ROOT/to-unknown-unmarked"; new_install "$work" slim
for try in first second; do
  LABELS=unreadable HEALTHY=1 run_in "$work" --no-pull --version latest --yes
  check "labels that cannot be read on unmarked data, $try run: refused" "$rc:$out" "1:"
  check "  says nothing shows the image is 2.x" "$out" "Cannot tell which release"
  refute "  and does not say 2.0 has opened the data" "$out" "2.0 has opened the data"
  no_up "  unmarked, unreadable, $try"
done
work="$TMP_ROOT/to-1x-1x"; new_install "$work" slim; echo PIPESHUB_DATA_2X=false >>"$work/.env"; before="$(state_sum "$work")"
LABELS="$ONE_X" HEALTHY=1 run_in "$work" --upgrade --version latest --yes
check "a mark that is not true says nothing: a 1.x to a 1.x is refused" "$rc:$out" "1:"
check_exact "  and nothing changes" "$(state_sum "$work")" "$before"
for mark in false 0 no; do
  work="$TMP_ROOT/mark-$mark"; new_install "$work" 1.3.0; printf 'PIPESHUB_DATA_2X=%s\n%s\n' "$mark" "$opened_by_2x" >>"$work/.env"; before="$(state_sum "$work")"; : >"$DOCKER_LOG"
  HEALTHY=1 run_in "$work" --upgrade --version 1.2.0 --yes; back_refused "PIPESHUB_DATA_2X=$mark beside data opened by Qdrant 1.20" "$work"
  work="$TMP_ROOT/mark-rb-$mark"; rollback_install "$work"; printf 'PIPESHUB_DATA_2X=%s\n%s\n' "$mark" "$opened_by_2x" >>"$work/.env"; before="$(state_sum "$work")"; : >"$DOCKER_LOG"
  rb "$work" 1.2.0; back_refused "rollback.sh with PIPESHUB_DATA_2X=$mark beside data opened by Qdrant 1.20" "$work"
done

for tag in latest slim; do
  for src in registry local; do
    work="$TMP_ROOT/rb-$tag-$src"; rollback_install "$work"; echo PIPESHUB_DATA_2X=true >>"$work/.env"; before="$(state_sum "$work")"
    if [[ $src == registry ]]; then LABELS="$TWO_X" REGISTRY_JSON="$REG_1X" rb "$work" "$tag"; else LABELS="$ONE_X" rb "$work" "$tag"; fi
    back_refused "rollback.sh $tag, a 1.x by the $src image" "$work"
  done
  work="$TMP_ROOT/rb-$tag-2x"; rollback_install "$work"; echo PIPESHUB_DATA_2X=true >>"$work/.env"
  work="$TMP_ROOT/rb-$tag-nopull"; rollback_install "$work"; echo PIPESHUB_DATA_2X=true >>"$work/.env"
  PIPESHUB_NO_PULL=true LABELS="$TWO_X" REGISTRY_JSON="$REG_1X" rb "$work" "$tag"
  check_exact "rollback.sh $tag with PIPESHUB_NO_PULL: the 2.x here counts, not the registry's 1.x" "$rc $(val "$work" IMAGE_TAG)" "0 $tag"
  work="$TMP_ROOT/rb-$tag-2x"
  LABELS="$ONE_X" REGISTRY_JSON="$REG_2X" rb "$work" "$tag"; check_exact "rollback.sh $tag that leads to a 2.x, with an old copy here, goes on" "$rc $(val "$work" IMAGE_TAG)" "0 $tag"
done
work="$TMP_ROOT/rb-unknown"; rollback_install "$work"; echo PIPESHUB_DATA_2X=true >>"$work/.env"; before="$(state_sum "$work")"; : >"$DOCKER_LOG"
LABELS=unreadable rb "$work" latest; check "rollback.sh latest that cannot be read, on data marked 2.x: refused" "$rc:$out" "1:"
check "  asking for a release by number" "$out" "./rollback.sh X.Y.Z"
check_exact "  .env and the files are as they were" "$(state_sum "$work")" "$before"; no_up "  rollback.sh latest"
work="$TMP_ROOT/rb-unknown-unmarked"; rollback_install "$work"; printf 'IMAGE_TAG=slim\nAPP_PORT=3000\n' >"$work/.env"
LABELS=unreadable rb "$work" latest; check_exact "on unmarked data it goes on" "$rc $(val "$work" IMAGE_TAG)" "0 latest"
work="$TMP_ROOT/rb-mirror"; rollback_install "$work"; printf 'PIPESHUB_DATA_2X=true\nPIPESHUB_IMAGE=mirror.local/pipeshub\n' >>"$work/.env"; before="$(state_sum "$work")"
: >"$DOCKER_LOG"; REGISTRY_JSON="$REG_1X" rb "$work" slim; back_refused "rollback.sh slim from a private mirror" "$work"
check "which is the image it asked about" "$(cat "$DOCKER_LOG")" "imagetools inspect mirror.local/pipeshub:slim"

echo "== A new install of 1.x is left to that release's own installer =="
blank() { work="$TMP_ROOT/$1"; mkdir -p "$work"; cp "$INSTALLER" "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/env.template" "$work/"; before="$(ls -A "$work")"; }
first_run() { PIPESHUB_DEPLOY_TYPE=slim PIPESHUB_PROJECT=pxh-day2-test PIPESHUB_PORT=47391 PIPESHUB_STORES=classic HEALTHY=1 run_in "$work" --yes "$@"; }
left_alone() { # args: what was asked
  check "$1: refused" "$rc:$out" "1:"
  check "  pointing at its own installer" "$out" "https://get.pipeshub.com/install"
  check_exact "  nothing is written in the folder" "$(ls -A "$work")" "$before"
  no_up "  $1"
}
for asked in 1.3.0 1.3.0-slim v1.2.0 0.9.1; do
  blank "new-$asked"; first_run --version "$asked"; left_alone "a new install with --version $asked"
  number="${asked#v}"; check "  by name" "$out" "PIPESHUB_REF=v${number%-slim} bash -s -- --version ${number}"
done
blank new-env; PIPESHUB_VERSION=1.3.0 first_run; left_alone "a new install with PIPESHUB_VERSION=1.3.0"
blank new-print; first_run --version 1.3.0 --print-env-only; left_alone "--print-env-only of 1.3.0"
blank new-typed; : >"$DOCKER_LOG"; rc=0
# eval: its memory floor is low enough that no prompt about RAM comes before the tag on a small runner.
out="$(cd "$work" && printf '1.3.0\n%.0s' {1..30} | PIPESHUB_DEPLOY_TYPE=eval PIPESHUB_GRAPH_DB=neo4j PIPESHUB_BROKER=redis PIPESHUB_KV_STORE=redis \
  PIPESHUB_STORES=classic PIPESHUB_IMAGE_SOURCE=prebuilt bash ./install.sh 2>&1)" || rc=$?
check "the wizard asks for the tag of a new install" "$out" "Image tag to deploy?"; left_alone "1.3.0 typed for a new install"
for tag in slim latest; do
  blank "new-$tag"; LABELS="$ONE_X" first_run --version "$tag"; left_alone "a new install of '$tag' whose image is a 1.x"
  check "  after pulling the image to read it" "$(cat "$DOCKER_LOG")" "pull pipeshubai/pipeshub-ai:${tag}"
  LABELS="$ONE_X" first_run --version "$tag"; left_alone "  and the run after it, with '$tag' again"
done
blank new-2x; LABELS="$TWO_X" first_run --version latest
check_exact "a rolling tag that is a 2.x installs" "$rc $(val "$work" IMAGE_TAG)" "0 latest"
blank new-unread; LABELS=unreadable first_run
check "one whose labels cannot be read is not started" "$rc:$out" "1:"
check "  and says why" "$out" "Cannot tell which release"
no_up "  a new install of an image that says nothing"
work="$TMP_ROOT/new-built/deployment/docker-compose"; mkdir -p "$work"; : >"$TMP_ROOT/new-built/Dockerfile"
cp "$INSTALLER" "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/env.template" "$COMPOSE_DIR/docker-compose.build.neo4j.yml" "$work/"
PIPESHUB_IMAGE_SOURCE=local first_run --version 1.3.0
check_exact "a new build from source may be tagged 1.3.0" "$rc $(val "$work" IMAGE_TAG)" "0 1.3.0"

echo "== An existing 1.x install is upgraded to 2.x or left as it is =="
folder_sum() { (cd "$1" && find . -type f -exec cksum {} + | sort) | cksum; }
on_1x() { # args: dir [IMAGE_TAG]
  new_install "$1" "${2:-1.3.0}"; echo v1.3.0 >"$1/.pipeshub-release"; echo "# files of 1.3.0" >>"$1/docker-compose.yml"
}
left_as_is() { # args: what was asked, dir, then the arguments
  local asked="$1" dir="$2" first; shift 2
  before="$(folder_sum "$dir")"
  HEALTHY=1 run_in "$dir" "$@"; first="$rc:$out"
  check "$asked: refused" "$first" "1:"
  check "  saying this runs 2.x only, and that nothing changed" "$out" "which runs 2.x only. Nothing was changed."
  check_exact "  no file in the folder changes" "$(folder_sum "$dir")" "$before"
  check_exact "  no container, volume or image changes" "$(grep -E ' (up|stop|down|rm|create|run|pull)( |$)' "$DOCKER_LOG")" ""
  HEALTHY=1 run_in "$dir" "$@"
  check_exact "  and the second run is the same" "$rc:$out" "$first"
}
for ask in "--yes" "--upgrade --yes" "--reconfigure --yes" "--upgrade --version 1.3.1 --yes" "--version 1.2.0 --yes" \
    "--rotate-signing-secrets --yes" "--upgrade --store-users --yes"; do
  work="$TMP_ROOT/is1x-${ask//[^a-z0-9]/}"; on_1x "$work"; left_as_is "./install.sh $ask on a 1.3.0 install" "$work" $ask
done
for ask in "--yes" "--reconfigure --yes"; do
  work="$TMP_ROOT/is1x-slim${ask//[^a-z0-9]/}"; on_1x "$work" slim; LABELS="$ONE_X" left_as_is "./install.sh $ask on a slim install whose image is a 1.x" "$work" $ask
done
echo "-- what only reads or stops goes on --"
for ask in "--status" "--status --json" "--logs" "--support-bundle" "--stop" "--doctor" "--help" "--print-env-only --yes" "--uninstall --yes"; do
  work="$TMP_ROOT/read1x-${ask//[^a-z0-9]/}"; on_1x "$work"
  HEALTHY=1 run_in "$work" $ask; refute "$ask on a 1.x install is not refused for its release" "$out" "which runs 2.x only"
  case "$ask" in
    --help) check_exact "  and succeeds" "$rc" 0 ;;
    --stop) check "  and stops it" "$(cat "$DOCKER_LOG")" " down --remove-orphans" ;;
    "--print-env-only --yes") check_exact "  and succeeds, on the same release" "$rc $(val "$work" IMAGE_TAG)" "0 1.3.0" ;;
    "--uninstall --yes") check "  and removes it" "$(cat "$DOCKER_LOG")" " down" ;;
    --logs) check "  and shows the logs" "$(cat "$DOCKER_LOG")" " logs " ;;
  esac
done
echo "-- and it upgrades --"
for ask in "--upgrade --version 2.0.0" "--version 2.0.0"; do
  work="$TMP_ROOT/up2-${ask//[^a-z0-9]/}"; new_install "$work" 1.3.0
  LABELS_PIN="$ONE_X" HEALTHY=1 run_in "$work" $ask --yes
  check_exact "./install.sh $ask on a 1.3.0 install" "$rc $(val "$work" IMAGE_TAG)" "0 2.0.0"
  check "  starts it" "$(cat "$DOCKER_LOG")" " up -d"
done
work="$TMP_ROOT/up2-slim"; new_install "$work" slim
LABELS_PIN="$ONE_X" HEALTHY=1 run_in "$work" --upgrade --yes
check_exact "--upgrade on a slim install of 1.x, where slim is now a 2.x" "$rc $(val "$work" IMAGE_TAG) $(grep -c ' up -d' "$DOCKER_LOG")" "0 slim 1"
work="$TMP_ROOT/up2-helper"; new_install "$work" 1.3.0
PIPESHUB_UPDATER_RUN=1 HEALTHY=1 run_in "$work" --upgrade --version 2.0.0 --yes
check_exact "as the one-click helper runs it" "$rc $(val "$work" IMAGE_TAG)" "0 2.0.0"
work="$TMP_ROOT/up2-bundle"; new_install "$work" 1.3.0; printf 'pipeshub-offline-bundle 1\nversion 2.0.0\n' >"$work/b.manifest"
HEALTHY=1 run_in "$work" --upgrade --offline-bundle "$work/b.manifest" --yes
refute "an offline upgrade to a 2.0.0 bundle is not refused for the release" "$out" "which runs 2.x only"
check "  and reads the bundle" "$out" "b.manifest"
work="$TMP_ROOT/up2-bundle-stay"; new_install "$work" 1.3.0; printf 'pipeshub-offline-bundle 1\nversion 2.0.0\n' >"$work/b.manifest"
left_as_is "a 2.0.0 bundle without --upgrade, which does not move the install" "$work" --offline-bundle "$work/b.manifest" --yes
work="$TMP_ROOT/up2-oneline"; wrapper_install "$work"
LATEST=v2.0.0 TREE="$old_1x" wrapper "$work" --upgrade --version 2.0.0 --yes
check_exact "the one-line installer, --upgrade --version 2.0.0 on a 1.x install" "$rc $(grep -c 'Installing from ref: v2.0.0' <<<"$out")" "0 1"
echo "-- the two ways out work as printed --"
as_printed() { # args: output, the line before -> the command under it
  sed -n "/$2/{n;s/^ *//;p;}" <<<"$1"
}
two_x="$TMP_ROOT/release-2x"; make_release "$two_x"
one_line() { # args: folder -> the start of the printed one-line upgrade
  printf 'd="$(mktemp -d)" && curl -fsSL https://get.pipeshub.com/install -o "$d/install.sh" && PIPESHUB_DIR=%q bash "$d/install.sh" --upgrade --version' "$1"
}
for marker in "" v2.1.3; do
  work="$TMP_ROOT/way-up$marker"; on_1x "$work" 1.3.0-slim; rm "$work/.pipeshub-release"; want=slim
  if [[ -n "$marker" ]]; then echo "$marker" >"$work/.pipeshub-release"; want="${marker#v}-slim"; fi
  HEALTHY=1 run_in "$work" --yes
  cmd="$(as_printed "$out" "Either upgrade to 2.x")"
  check_exact "the upgrade command of a folder, files ${marker:-not recorded}: the one-line installer, to this release" "$cmd" "$(one_line "$work") $want"
  check "  nothing changed, it says" "$out" "Nothing was changed."
  check "  staying is a section of the guide" "$out" "ADVANCED_DEPLOYMENT.md#stay-on-1x"
  refute "  no command moves a file" "$out" "mv "
  refute "  nor pipes a download into a shell" "$out" "| bash"
  refute "  nor into one with settings" "$out" "| PIPESHUB"
  rc=0; out="$(cd "$TMP_ROOT" && ONE_LINER="$ROOT_INSTALLER" RELEASE_TREE="$two_x" LATEST=v2.0.0 bash -c "${cmd:-false}" </dev/null 2>&1)" || rc=$?
  check_exact "  as printed, from elsewhere, it upgrades" "$rc $(val "$work" IMAGE_TAG) $(grep -c "NEW args=\[--upgrade --version $want\]" <<<"$out")" "0 $want 1"
done
echo "-- the steps to stay on 1.x, as the guide prints them --"
steps="$(sed -n '/^### Stay on 1\.x/,/^### Going back/p' "$COMPOSE_DIR/ADVANCED_DEPLOYMENT.md" | sed -n '/^```bash/,/^```$/p' | sed '1d;$d')"
check_exact "the guide keeps the heading that released installers link to" "$(grep -cx '### Stay on 1\.x' "$COMPOSE_DIR/ADVANCED_DEPLOYMENT.md")" 1
check "the guide has them" "$steps" "get.pipeshub.com/install"
refute "  and they pipe no download into a shell" "$steps" "| bash"
stay_folder() { # args: name -> a 1.x install that runs the files of 2.x
  work="$TMP_ROOT/$1/pipeshub"; new_install "$work" 1.3.0; echo v2.0.0 >"$work/.pipeshub-release"; cp "$INSTALLER" "$work/install.sh"
}
follow() { # runs the guide's steps on $work
  rc=0; out="$(cd "$TMP_ROOT" && ONE_LINER="${ONE_LINER_FILE:-$ROOT_INSTALLER}" RELEASE_TREE="$old_1x" bash -c "$(sed "s#cd ~/pipeshub.*#cd $(printf '%q' "$work")#" <<<"$steps")" </dev/null 2>&1)" || rc=$?
}
on_old() { grep -c '# release 9.9.9' "$work/docker-compose.yml"; }
stay_folder steps-ok; follow
check_exact "followed: 1.3.0's installer runs on 1.3.0's files" "$rc $(on_old) $(grep -c 'NEW args=\[--upgrade --version 1.3.0\]' <<<"$out")" "0 1 1"
follow; check_exact "  and again" "$rc $(on_old)" "0 1"
check "  the file of 2.x is kept" "$(cat "$work/docker-compose.yml.2x")" "pipeshub-qdrant-version"
stay_folder steps-nonet; before="$(folder_sum "$work")"; ONE_LINER_FILE="$TMP_ROOT/none" follow
check_exact "the installer cannot be downloaded: it stops, nothing changed" "$([[ $rc != 0 ]] && echo stopped) $(folder_sum "$work")" "stopped $before"
follow; check_exact "  and works when run again" "$rc $(on_old)" "0 1"
stay_folder steps-nofiles; URL_FAILS=v1.3.0 follow
check_exact "the release files cannot be downloaded: it stops" "$([[ $rc != 0 ]] && echo stopped)" stopped
check "  and the Compose file is back" "$(cat "$work/docker-compose.yml")" "pipeshub-qdrant-version"
follow; check_exact "  and works when run again" "$rc $(on_old)" "0 1"
stay_folder steps-edited; mv "$work/docker-compose.yml" "$work/docker-compose.yml.2x"; { cat "$old_1x/docker-compose.yml"; echo "# an edit of the owner"; } >"$work/docker-compose.yml"
before="$(cksum <"$work/docker-compose.yml")"; URL_FAILS=v1.3.0 follow
check_exact "  an edited 1.x Compose file is not written over" "$([[ $rc != 0 ]] && echo stopped) $(cksum <"$work/docker-compose.yml")" "stopped $before"
stay_folder steps-cut; mv "$work/docker-compose.yml" "$work/docker-compose.yml.2x"; follow
check_exact "cut off after the file was set aside: run again" "$rc $(on_old)" "0 1"

# 1.3.0's installer runs and its start fails: the folder must not be left with files of two releases.
old_1x_down="$TMP_ROOT/release-1x-down"; make_release "$old_1x_down" 1; cp "$old_1x/docker-compose.yml" "$old_1x_down/"
of_2x() { (cd "$work" && cat install.sh docker-compose.yml .pipeshub-release | cksum); }
stay_folder steps-down; before="$(of_2x)"; old_1x="$old_1x_down" follow
check_exact "1.3.0 does not start: it fails" "$([[ $rc != 0 ]] && echo failed)" failed
check_exact "  and the installer, the Compose file and the release file are all those of 2.x" "$(of_2x)" "$before"
check "  saying containers of it may have started" "$out" "may have started some containers"
refute "  not that nothing was started" "$out" "Nothing was started"
HEALTHY=1 run_in "$work" --upgrade --version 2.0.0 --yes
refute "  the next upgrade starts no 1.x Compose file" "$(cat "$work/docker-compose.yml")" "# release 9.9.9"
# The download of the installer is cut off and reported as complete: it ran, did nothing and succeeded.
printf '#!/usr/bin/env bash\n' >"$TMP_ROOT/empty-installer"
stay_folder steps-short; before="$(of_2x)"; ONE_LINER_FILE="$TMP_ROOT/empty-installer" follow
check_exact "an installer that does nothing: not reported as success" "$([[ $rc != 0 ]] && echo failed) $(of_2x)" "failed $before"
check "a new 1.x install after deleting the data goes into a folder of its own" "$(sed -n '/^If you do not need the data/p' "$COMPOSE_DIR/ADVANCED_DEPLOYMENT.md")" 'mv pipeshub pipeshub-2.x'
# An upgrade to 2.x that ends between the steps' look at the data and the installer's lock.
mkdir -p "$TMP_ROOT/race-bin"
cat >"$TMP_ROOT/race-bin/curl" <<'STUB'
#!/usr/bin/env bash
if [[ "$*" == *get.pipeshub.com/install* ]]; then
  { cat "$UPGRADED"; echo "# of the other upgrade"; } >docker-compose.yml; echo PIPESHUB_DATA_2X=true >>.env; echo 1.20.2 >"$QVOL/.pipeshub-qdrant-version"
fi
exec "$REAL_CURL" "$@"
STUB
chmod +x "$TMP_ROOT/race-bin/curl"
stay_folder steps-race; export QVOL="$TMP_ROOT/q-steps-race"; mkdir -p "$QVOL"; echo 1.15.5 >"$QVOL/.pipeshub-qdrant-version"
real_path="$PATH"; export UPGRADED="$COMPOSE_DIR/docker-compose.yml" REAL_CURL="$BIN/curl" PATH="$TMP_ROOT/race-bin:$PATH"
follow; PATH="$real_path"; unset QVOL UPGRADED REAL_CURL
check_exact "an upgrade to 2.x ends while the steps run: 1.x is not started" "$([[ $rc != 0 ]] && echo stopped) $(grep -c 'NEW args=' <<<"$out")" "stopped 0"
check "  saying why" "$out" "This install cannot go back"
check_exact "  and the other upgrade's Compose file stays" "$(tail -n 1 "$work/docker-compose.yml")" "# of the other upgrade"
# One that has begun to convert the data needs the Compose file no more: it holds the lock, and ends during the download.
cat >"$TMP_ROOT/race-bin/curl" <<'STUB'
#!/usr/bin/env bash
if [[ "$*" == *get.pipeshub.com/install* ]]; then echo 1.20.2 >"$QVOL/.pipeshub-qdrant-version"; rm -rf .pipeshub-upgrade.lock; fi
exec "$REAL_CURL" "$@"
STUB
for owner in "$$" ""; do
  stay_folder "steps-locked${owner:+-live}"; export QVOL="$TMP_ROOT/q-steps-locked${owner:+-live}"; mkdir -p "$QVOL" "$work/.pipeshub-upgrade.lock"
  echo 1.15.5 >"$QVOL/.pipeshub-qdrant-version"; [[ -z "$owner" ]] || echo "$owner" >"$work/.pipeshub-upgrade.lock/owner"; before="$(folder_sum "$work")"
  export REAL_CURL="$BIN/curl" PATH="$TMP_ROOT/race-bin:$PATH"; follow; PATH="$real_path"; unset QVOL REAL_CURL
  check_exact "an upgrade is converting the data (its lock ${owner:+has an owner}$([[ -n "$owner" ]] || echo "has no owner yet")): the steps stop" "$([[ $rc != 0 ]] && echo stopped) $(grep -c 'NEW args=' <<<"$out") $(folder_sum "$work")" "stopped 0 $before"
  check "  saying why" "$out" "an upgrade, backup or restore is running"
done
# The file stays where the running upgrade needs it: nothing is moved, not even for a moment.
stay_folder steps-locked-file; mkdir "$work/.pipeshub-upgrade.lock"; echo "$$" >"$work/.pipeshub-upgrade.lock/owner"
printf '#!/bin/sh\necho "mv $*" >>"$MV_LOG"\nexec /bin/mv "$@"\n' >"$TMP_ROOT/race-bin/mv"; chmod +x "$TMP_ROOT/race-bin/mv"; export MV_LOG="$TMP_ROOT/mv.log"; : >"$MV_LOG"
rm "$TMP_ROOT/race-bin/curl"; PATH="$TMP_ROOT/race-bin:$PATH"; follow; PATH="$real_path"
check_exact "  and no file is moved while it runs" "$rc $(grep -c docker-compose "$MV_LOG")" "1 0"; rm "$TMP_ROOT/race-bin/mv"; unset MV_LOG
# Cut off between the move and the installer: the file is back whatever ended them.
for cut in "mktemp fails" "a signal"; do
  stay_folder "steps-${cut//[^a-z]/}"; before="$(folder_sum "$work")"
  if [[ "$cut" == mktemp* ]]; then tool=mktemp; printf '#!/bin/sh\nexit 1\n' >"$TMP_ROOT/race-bin/mktemp"
  else tool=curl; printf '#!/bin/sh\nkill -TERM $PPID\n' >"$TMP_ROOT/race-bin/curl"; fi
  chmod +x "$TMP_ROOT/race-bin/$tool"; PATH="$TMP_ROOT/race-bin:$PATH"; follow; PATH="$real_path"; rm "$TMP_ROOT/race-bin/$tool"
  check_exact "$cut before the installer runs: the Compose file is back" "$([[ $rc != 0 ]] && echo stopped) $(folder_sum "$work")" "stopped $before"
done
# Another run took the lock after these steps looked, and is about to put its files in place.
printf '#!/usr/bin/env bash\nmkdir -p "$PIPESHUB_DIR/.pipeshub-upgrade.lock"; echo %s >"$PIPESHUB_DIR/.pipeshub-upgrade.lock/owner"; exit 1\n' "$$" >"$TMP_ROOT/loses-the-lock"
stay_folder steps-loser; ONE_LINER_FILE="$TMP_ROOT/loses-the-lock" follow
check_exact "steps whose installer finds the lock taken leave the Compose file to the run that has it" "$([[ $rc != 0 ]] && echo stopped) $(ls "$work/docker-compose.yml" 2>/dev/null)" "stopped "
stay_folder steps-dead-lock; with_updater "$work"; mkdir "$work/.pipeshub-upgrade.lock"; echo 99999999 >"$work/.pipeshub-upgrade.lock/owner"; follow
check_exact "a lock whose run is gone does not stop them" "$rc $(on_old)" "0 1"
echo "-- the steps look at the search data first --"
for rec in "version 1.20.2" "opened 1.16.3" "version junk" "version blank" "noread" "mark" "tag" "storage" "exported mark" "commented project" "blanks project" "crlf project"; do
  work_name="steps-${rec//[^a-z0-9]/}"; stay_folder "$work_name"
  export QVOL="$TMP_ROOT/q-$work_name"; mkdir -p "$QVOL"
  case "$rec" in
    noread) echo 1.15.5 >"$QVOL/.pipeshub-qdrant-version"; export Q_NO_READ=1 ;;
    mark) echo PIPESHUB_DATA_2X=true >>"$work/.env" ;;
    "exported mark") echo '  export PIPESHUB_DATA_2X=true' >>"$work/.env" ;;
    # As the installer reads it: the volume of this name is there, and no other.
    "commented project") echo 'export COMPOSE_PROJECT_NAME="team" # primary' >>"$work/.env"; echo 1.20.2 >"$QVOL/.pipeshub-qdrant-version"; export VOLUMES=team_qdrant_storage ;;
    tag) sed -i.bak 's/^IMAGE_TAG=.*/IMAGE_TAG=2.0.0/' "$work/.env" && rm -f "$work/.env.bak" ;;
    storage) echo QDRANT_STORAGE_VERSION=1.20.2 >>"$work/.env" ;;
    "blanks project") printf 'COMPOSE_PROJECT_NAME=team \t \n' >>"$work/.env"; echo 1.20.2 >"$QVOL/.pipeshub-qdrant-version"; export VOLUMES=team_qdrant_storage ;;
    "crlf project") printf 'COMPOSE_PROJECT_NAME="team"  \r\n' >>"$work/.env"; echo 1.20.2 >"$QVOL/.pipeshub-qdrant-version"; export VOLUMES=team_qdrant_storage ;;
    "version blank") : >"$QVOL/.pipeshub-qdrant-version" ;;
    *) echo "${rec#* }" >"$QVOL/.pipeshub-qdrant-${rec%% *}" ;;
  esac
  before="$(folder_sum "$work")"; : >"$DOCKER_LOG"; follow; unset QVOL Q_NO_READ VOLUMES
  check_exact "steps with $rec: they stop with nothing changed" "$([[ $rc != 0 ]] && echo stopped) $(folder_sum "$work")" "stopped $before"
  check "  and say why" "$out" "Stopped before changing anything"
done
for rec in 1.15.5 none; do
  stay_folder "steps-old-${rec//./}"; export QVOL="$TMP_ROOT/q-old-${rec//./}"; mkdir -p "$QVOL"
  [[ $rec == none ]] || echo "$rec" >"$QVOL/.pipeshub-qdrant-version"
  follow; unset QVOL; check_exact "steps with a volume of record $rec: go on" "$rc $(on_old)" "0 1"
done
if command -v zsh >/dev/null 2>&1; then
  stay_folder steps-zsh; export QVOL="$TMP_ROOT/q-zsh"; mkdir -p "$QVOL"; echo 1.20.2 >"$QVOL/.pipeshub-qdrant-version"; before="$(folder_sum "$work")"
  rc=0; out="$(cd "$TMP_ROOT" && ONE_LINER="$ROOT_INSTALLER" RELEASE_TREE="$old_1x" zsh -f -i -c "$(sed "s#cd ~/pipeshub.*#cd $(printf '%q' "$work")#" <<<"$steps")" </dev/null 2>&1)" || rc=$?
  check "the steps pasted into macOS's zsh, where # starts no comment, look at the data" "$out" "Stopped before changing anything"
  check_exact "  and stop too" "$([[ $rc != 0 ]] && echo stopped) $(folder_sum "$work")" "stopped $before"
  unset QVOL
fi

echo "== A failed upgrade removes what it added, and nothing of the owner's =="
work="$TMP_ROOT/added"; wrapper_install "$work"; echo "# mine" >"$work/pipeshub/docker-compose.override.yml"
listing() { (cd "$work/pipeshub" && find . -type f ! -path './.pipeshub-releases/*' | sort && cat .env docker-compose.yml docker-compose.override.yml install.sh .pipeshub-release) | cksum; }
before="$(listing)"; bad="$TMP_ROOT/release-bad"; make_release "$bad" 1
TREE="$bad" wrapper "$work" --upgrade --version 9.9.9 --yes
check_exact "after a failed upgrade the folder holds what it held" "$([[ $rc != 0 ]] && echo failed) $(listing)" "failed $before"

echo "== A folder with files of two releases =="
mixed() { # args: name -> 2.x installer and release file, the Compose file of 1.x
  work="$TMP_ROOT/$1"; new_install "$work" 2.0.0; echo v2.0.0 >"$work/.pipeshub-release"; cp "$old_1x/docker-compose.yml" "$work/"
}
for ask in "--yes" "--version 2.0.0 --no-pull --yes" "--upgrade --no-pull --yes"; do
  mixed "mixed${ask//[^a-z0-9]/}"; before="$(folder_sum "$work")"
  HEALTHY=1 run_in "$work" $ask
  check "./install.sh $ask on it: refused" "$rc:$out" "1:"
  check "  saying the files are of two releases" "$out" "files of two releases"
  check_exact "  nothing changes" "$(folder_sum "$work")" "$before"
  no_up "  $ask"
done
mixed mixed-repair
RELEASE_TREE="$two_x" HEALTHY=1 run_in "$work" --upgrade --version 2.0.0 --yes
check "--upgrade fetches the release's files again" "$(cat "$work/docker-compose.yml")" "pipeshub-qdrant-version"
check_exact "  and upgrades" "$rc" 0
work="$TMP_ROOT/mixed-nomarker"; new_install "$work" 2.0.0; cp "$old_1x/docker-compose.yml" "$work/"; echo PIPESHUB_DATA_2X=true >>"$work/.env"
HEALTHY=1 run_in "$work" --yes
check "with no release file, data marked 2.x says the same" "$rc:$out" "1:"
no_up "  no release file"
# What an owner did to the Qdrant of a 2.x file says nothing about the file's release. args: what sed-or-awk-program
own_file() {
  work="$TMP_ROOT/own-file-$((++own_n))"; new_install "$work" 2.0.0; echo v2.0.0 >"$work/.pipeshub-release"
  "${@:2}" "$COMPOSE_DIR/docker-compose.yml" >"$work/docker-compose.yml"
  HEALTHY=1 run_in "$work" --yes
  refute "$1: the file is not taken for one of 1.x" "$out" "files of two releases"
}
own_n=0
no_guard='s/pipeshub-qdrant-version/x/g'
own_file "Qdrant taken out" awk '/^  [a-z]/{skip = ($1 == "qdrant:")} /^[a-z]/{skip = 0} !skip'
check_exact "  and the run goes on" "$rc" 0
own_file "an own Qdrant without the guard" sed "$no_guard; s#qdrant/qdrant:v[0-9.]*#qdrant/qdrant:v1.18.0#"
own_file "its release in a variable" sed "$no_guard; s#qdrant/qdrant:v[0-9.]*#qdrant/qdrant:\${QDRANT_TAG:-v1.20.2}#"
own_file "a mirror without a release in the tag" sed "$no_guard; s#qdrant/qdrant:v[0-9.]*#registry.example.com:5000/vector-db#"
# Only install.sh was replaced: nothing says 2.x yet, and this run would start the 2.x app on the services of 1.x.
lone() { # args: name release-file installer-args... -> the 1.3.0 install with this installer
  work="$TMP_ROOT/lone-$1"; new_install "$work" 1.3.0; cp "$old_1x/docker-compose.yml" "$work/"
  [[ "$2" == none ]] || echo "$2" >"$work/.pipeshub-release"
  shift 2; before="$(folder_sum "$work")"
  HEALTHY=1 run_in "$work" "$@"
}
lone upgrade none --upgrade --version 2.0.0 --yes; lone_is() {
  check "$1: refused" "$rc:$out" "1:"
  check "  saying the files are of two releases" "$out" "files of two releases"
  check_exact "  nothing changes" "$(folder_sum "$work")" "$before"
  check_exact "  and no container, volume or image does" "$(grep -E ' (up|stop|down|rm|create|run)( |$)' "$DOCKER_LOG" | grep -v 'run --rm .*:ro ')" ""
}
lone_is "a 1.x Compose file under this installer, --upgrade"
lone version none --version 2.0.0 --yes; lone_is "the same with --version"
lone nopull v1.3.0 --upgrade --version 2.0.0 --no-pull --yes; lone_is "with a release file of 1.x and --no-pull"
lone noenv none --yes; rm -f "$work/.env"; before="$(folder_sum "$work")"
HEALTHY=1 run_in "$work" --version 2.0.0 --yes; lone_is "without an .env"
lone status none --status; refute "--status there is not refused" "$out" "files of two releases"
lone stop none --stop; check_exact "  nor is --stop" "$rc" 0
# The command it prints names the version asked for, else the one of .env, and gets the owner out.
way() { lone "way-$((++way_n))" "$@"; cmd="$(as_printed "$out" "after a backup of your data")"; }
way_n=0
way none --upgrade --version 2.0.0 --yes
check "asked for 2.0.0, the command names it" "$cmd" "--upgrade --version 2.0.0"
way none --upgrade --version 2.0.0-slim --yes
check "asked for 2.0.0-slim, it names that" "$cmd" "--upgrade --version 2.0.0-slim"
mixed way-saved; sed -i.bak 's/^IMAGE_TAG=.*/IMAGE_TAG=2.0.0-slim/' "$work/.env" && rm -f "$work/.env.bak"; HEALTHY=1 run_in "$work" --yes
check "with nothing asked, the 2.x release of .env" "$out" "--upgrade --version 2.0.0-slim"
work="$TMP_ROOT/way-slim"; new_install "$work" 1.3.0-slim; cp "$old_1x/docker-compose.yml" "$work/"; HEALTHY=1 run_in "$work" --upgrade --version slim --yes
check "a slim install stays slim" "$out" "--upgrade --version slim"
refute "  offline advice only for an offline run" "$out" "Without internet access"
way none --upgrade --version 2.0.0 --no-pull --yes
check "a run without downloads is told how to do it offline" "$out" "copy the deployment/docker-compose files"
work="$TMP_ROOT/way-noenv"; new_install "$work" 1.3.0; cp "$old_1x/docker-compose.yml" "$work/"; rm -f "$work/.env"
HEALTHY=1 run_in "$work" --version 2.0.0 --yes
check "without an .env there is nothing to upgrade" "$out" "install.sh\" --version 2.0.0"
refute "  so it does not say --upgrade" "$out" "--upgrade"

# A checkout has its releases in git.
src="$TMP_ROOT/way-src"; mkdir -p "$src/deployment/docker-compose"; : >"$src/Dockerfile"; cp "$ROOT_INSTALLER" "$src/install.sh"
g() { git -C "$src" -c user.name=t -c user.email=t@example.com -c commit.gpgsign=false -c tag.gpgsign=false "$@" >/dev/null 2>&1; }
printf '.env*\n.pipeshub*\n' >"$src/.gitignore"; printf '#!/usr/bin/env bash\necho "OLD args=[$*]"\n' >"$src/deployment/docker-compose/install.sh"
chmod +x "$src/deployment/docker-compose/install.sh"; g init -q; g add -A; g commit -qm old; g tag v1.3.0
new_install "$src/deployment/docker-compose" 1.3.0; mv "$src/deployment/docker-compose/.env" "$TMP_ROOT/way.env"
cp "$COMPOSE_DIR/docker-compose.external-neo4j.yml" "$src/deployment/docker-compose/"; g add -A; g commit -qm new
for remote in origin upstream; do
  clone="$TMP_ROOT/way-clone-$remote"; git clone -q "$src" "$clone" >/dev/null 2>&1; work="$clone/deployment/docker-compose"; cp "$TMP_ROOT/way.env" "$work/.env"
  fetch=""
  if [[ $remote == upstream ]]; then
    git -C "$clone" remote rename origin upstream; git -C "$clone" tag -d v1.3.0 >/dev/null
    fetch="git -C $(printf '%q' "$clone") fetch upstream tag v1.3.0 && "
  fi
  HEALTHY=1 run_in "$work" --yes
  cmd="$(as_printed "$out" "or stay on 1.x")"
  check_exact "in a checkout with the remote $remote, staying is a checkout of that release" "$cmd" \
    "${fetch}git -C $(printf '%q' "$clone") checkout v1.3.0 && $(printf '%q' "$work/install.sh") --upgrade --version 1.3.0"
  check "  the upgrade is its own installer" "$out" "$(printf '%q' "$work/install.sh") --upgrade --version latest"
  refute "  no override to warn of" "$out" "1.x does not ship"
  rc=0; out="$(cd "$TMP_ROOT" && bash -c "${cmd:-false}" </dev/null 2>&1)" || rc=$?
  check_exact "  as printed, it runs 1.3.0's installer" "$rc $(grep -o 'OLD args=\[--upgrade --version 1.3.0\]' <<<"$out")" "0 OLD args=[--upgrade --version 1.3.0]"
  check_exact "  with .env kept" "$(val "$work" IMAGE_TAG)" 1.3.0
done
# A checkout of 2.x whose Compose file stayed 1.x's, as a merge can leave it: its installer fetches no files, git has them.
clone="$TMP_ROOT/way-mixed"; git clone -q "$src" "$clone" >/dev/null 2>&1; work="$clone/deployment/docker-compose"
cp "$TMP_ROOT/way.env" "$work/.env"; cp "$old_1x/docker-compose.yml" "$work/"
HEALTHY=1 run_in "$work" --upgrade --version 2.0.0 --yes
check "a checkout with a 1.x Compose file: refused" "$rc:$out" "1:"
cmd="$(as_printed "$out" "after a backup of your data")"
refute "  not sent back to the same installer" "$cmd" "install.sh"
rc=0; (cd "$TMP_ROOT" && bash -c "${cmd:-false}") >/dev/null 2>&1 </dev/null || rc=$?
check_exact "  as printed, the command puts 2.x's file there" "$rc $(cmp -s "$work/docker-compose.yml" "$COMPOSE_DIR/docker-compose.yml" && echo same)" "0 same"
check_exact "  and git keeps the other" "$(git -C "$clone" show 'stash@{0}:deployment/docker-compose/docker-compose.yml' | cmp -s - "$old_1x/docker-compose.yml" && echo kept)" kept
check "  it says to run the installer again" "$out" "Then run ./install.sh again"
rc=0; (cd "$TMP_ROOT" && bash -c "${cmd:-false}") >/dev/null 2>&1 </dev/null || rc=$?
check_exact "  a second paste loses nothing" "$rc $(git -C "$clone" stash list | wc -l | tr -d ' ')" "0 1"
HEALTHY=1 run_in "$work" --upgrade --version 2.0.0 --yes
check_exact "  after which the upgrade works" "$rc $(val "$work" IMAGE_TAG)" "0 2.0.0"
# A checkout of 1.x that got only the installer of 2.x: 2.x's Compose file alone would miss the files it mounts.
clone="$TMP_ROOT/way-old-head"; git clone -q "$src" "$clone" >/dev/null 2>&1; work="$clone/deployment/docker-compose"
c() { git -C "$clone" -c user.name=t -c user.email=t@example.com -c commit.gpgsign=false -c tag.gpgsign=false "$@" >/dev/null 2>&1; }
mkdir -p "$work/seccomp"; echo '{}' >"$work/seccomp/mounted.json"; c add -A; c commit -qm two; c tag v2.0.0
c checkout -q v1.3.0; cp "$old_1x/docker-compose.yml" "$work/"; c add -A; c commit -qm one
cp "$TMP_ROOT/way.env" "$work/.env"; cp "$INSTALLER" "$work/install.sh"; echo "# mine" >>"$work/docker-compose.yml"
HEALTHY=1 run_in "$work" --upgrade --version latest --yes
check "a checkout of 1.x with this installer, no release named: refused" "$rc:$out" "1:"
check "  it says what to fill in" "$out" "in place of X.Y.Z"
# Where the command cannot finish, this installer has to stay: 1.x's own would start the older Qdrant on the data.
unfinished() { # args: what -> runs $cmd
  rc=0; (cd "$TMP_ROOT" && bash -c "${cmd:-true}") >/dev/null 2>&1 </dev/null || rc=$?
  check "  $1: the command fails" "$rc" "1"
  check_exact "    this installer and the owner's edit are still there" "$(cmp -s "$work/install.sh" "$INSTALLER" && tail -1 "$work/docker-compose.yml")" "# mine"
  HEALTHY=1 run_in "$work" --yes; check "    and it still refuses" "$rc:$out" "1:"
  check "    with nothing changed" "$out" "Nothing was changed."; no_up "  $1"
}
cmd="$(as_printed "$out" "after a backup of your data")"; unfinished "X.Y.Z left as it is"
HEALTHY=1 run_in "$work" --upgrade --version 2.0.7 --yes
cmd="$(as_printed "$out" "after a backup of your data")"; unfinished "a release that is not there"
HEALTHY=1 run_in "$work" --upgrade --version 2.0.0 --yes
refute "  no advice for offline where git has the release" "$out" "Without internet access"
cmd="$(as_printed "$out" "after a backup of your data")"
echo older >"$work/older"; c add -A; c stash push -- deployment/docker-compose/older
mkdir -p "$work/seccomp"; echo own >"$work/seccomp/mounted.json"; unfinished "a file of the owner's in the way"
check_exact "    an older stash is left alone" "$(git -C "$clone" stash list | wc -l | tr -d ' ')" 1
rm -rf "$work/seccomp"; c stash drop
rc=0; (cd "$TMP_ROOT" && bash -c "${cmd:-false}") >/dev/null 2>&1 </dev/null || rc=$?
check_exact "  as printed, the command brings the whole release" "$rc $(cmp -s "$work/docker-compose.yml" "$COMPOSE_DIR/docker-compose.yml" && echo same) $(ls "$work/seccomp")" "0 same mounted.json"
check "  the owner's edit is in the stash" "$(git -C "$clone" show 'stash@{0}:deployment/docker-compose/docker-compose.yml')" "# mine"
check "  and .env stays" "$(cat "$work/.env")" "IMAGE_TAG=1.3.0"
HEALTHY=1 run_in "$work" --upgrade --version 2.0.0 --yes
check_exact "  after which the upgrade works" "$rc $(val "$work" IMAGE_TAG)" "0 2.0.0"
work="$TMP_ROOT/way-override"; on_1x "$work"; cp "$COMPOSE_DIR/docker-compose.external-neo4j.yml" "$work/"
printf 'PIPESHUB_COMPOSE_OVERRIDES=docker-compose.external-neo4j.yml\nNEO4J_URI=bolt://db.local:7687\nNEO4J_USERNAME=neo4j\n' >>"$work/.env"
HEALTHY=1 run_in "$work" --yes
check "an override that 1.x lacks is named beside the way back" "$out" "1.x does not ship docker-compose.external-neo4j.yml"
echo "-- a pull that fails --"
blank pull-fails; PULL_FAILS=1 HAVE="redis:7" first_run
refute "a new install whose pull fails is told about the pull, not about 1.x" "$out" "1.x release"
check_exact "  and fails" "$rc" 1
work="$TMP_ROOT/pull-fails-up"; new_install "$work" slim; before="$(folder_sum "$work")"
PULL_FAILS=1 HAVE="redis:7" HEALTHY=1 run_in "$work" --upgrade --yes
check_exact "an upgrade whose pull fails changes nothing" "$rc $(folder_sum "$work")" "1 $before"

echo "== The data volume's own record decides before a way back is offered =="
record() { QVOL="$TMP_ROOT/qv-$1"; mkdir -p "$QVOL"; shift; while (( $# )); do printf '%s\n' "$2" >"$QVOL/.pipeshub-qdrant-$1"; shift 2; done; }
for rec in "version 1.20.2" "opened 1.20.2" "version 1.16.3 opened 1.15.5"; do
  work="$TMP_ROOT/vol-${rec//[^a-z0-9]/}"; on_1x "$work"; record "${rec//[^a-z0-9]/}" $rec; before="$(folder_sum "$work")"
  QVOL="$QVOL" HEALTHY=1 run_in "$work" --yes
  check ".env from before the upgrade, the volume records $rec: cannot go back" "$rc:$out" "1:"
  check "  and says so" "$out" "cannot go back"
  refute "  and offers no stay" "$out" "stay on 1.x"
  check_exact "  and nothing changes" "$(folder_sum "$work")" "$before"
done
for rec in "version 1.15.5" ""; do
  work="$TMP_ROOT/vol-old${rec//[^a-z0-9]/}"; on_1x "$work"; record "old${rec//[^a-z0-9]/}" $rec
  QVOL="$QVOL" HEALTHY=1 run_in "$work" --yes
  check "a volume with ${rec:-no record}: staying is offered" "$out" "or stay on 1.x"
done
work="$TMP_ROOT/vol-hint"; on_1x "$work"; record hint version 1.20.2; QVOL="$QVOL" HEALTHY=1 run_in "$work" --yes
check_exact "  and the way on is a command on a line of its own" "$(as_printed "$out" "To go on with 2.x instead:")" "$(one_line "$work") latest"
work="$TMP_ROOT/vol-wins"; on_1x "$work"; echo PIPESHUB_DATA_2X=true >>"$work/.env"; record wins version 1.15.5
QVOL="$QVOL" HEALTHY=1 run_in "$work" --yes
check "the volume of 1.x put back under a marked .env: staying is offered" "$out" "or stay on 1.x"
work="$TMP_ROOT/vol-noread"; on_1x "$work"; record noread version 1.20.2
QVOL="$QVOL" Q_NO_READ=1 HEALTHY=1 run_in "$work" --yes
check "a volume that cannot be read: refused" "$rc:$out" "1:"
check "  says what could not be read" "$out" "Could not read the record of the volume pxh-day2-test_qdrant_storage"
check "  offers the upgrade" "$out" "--upgrade --version"
refute "  and no stay" "$out" "or stay on 1.x"
work="$TMP_ROOT/vol-junk"; on_1x "$work"; record junk version "not a release"
QVOL="$QVOL" HEALTHY=1 run_in "$work" --yes
refute "a record that names no release: no stay" "$out" "or stay on 1.x"
for empty in blank zeros; do
  work="$TMP_ROOT/vol-$empty"; on_1x "$work"; record "$empty"
  if [[ $empty == blank ]]; then : >"$QVOL/.pipeshub-qdrant-version"; else printf '\0\0\0\0\0\0' >"$QVOL/.pipeshub-qdrant-version"; fi
  QVOL="$QVOL" HEALTHY=1 run_in "$work" --yes
  check "a record that is there but $empty: cannot be read" "$out" "Could not read the record of the volume"
  refute "  so no stay is offered" "$out" "or stay on 1.x"
  work="$TMP_ROOT/vol-rb-$empty"; rollback_install "$work"; printf 'IMAGE_TAG=slim\nAPP_PORT=3000\n' >"$work/.env"; before="$(state_sum "$work")"
  : >"$DOCKER_LOG"; QVOL="$QVOL" rb "$work" 1.2.0
  check "  and rollback.sh refuses over it" "$rc:$out" "1:"
  check_exact "  changing nothing" "$(state_sum "$work")" "$before"
done
work="$TMP_ROOT/vol-external"; on_1x "$work"; cp "$COMPOSE_DIR/docker-compose.external-qdrant.yml" "$work/"; record external version 1.20.2
printf 'PIPESHUB_COMPOSE_OVERRIDES=docker-compose.external-qdrant.yml\nQDRANT_HOST=q.local\nQDRANT_API_KEY=k123456\n' >>"$work/.env"
QVOL="$QVOL" HEALTHY=1 run_in "$work" --yes
check "with an external Qdrant a volume left here says nothing" "$out" "or stay on 1.x"
blank vol-new; record new version 1.20.2; QVOL="$QVOL" first_run --version 1.3.0
check "a new 1.x over a converted volume: cannot go back" "$rc:$out" "1:"
check "  says so" "$out" "cannot go back"
refute "  and gives no command to install it" "$out" "get.pipeshub.com/install"
# A tag that names no release says it is a 1.x only once it is pulled.
for rec in 1.20.2 1.15.5; do
  blank "vol-new-rolling-$rec"; record "newrolling$rec" version "$rec"; rm -f "$DOCKER_LOG.pulled"
  QVOL="$QVOL" LABELS="1.3.0|" first_run --version latest
  check "a new install whose latest is a 1.x, volume of $rec: refused" "$rc:$out" "1:"
  if [[ "$rec" == 1.20* ]]; then
    refute "  with no command to install 1.x" "$out" "get.pipeshub.com/install | PIPESHUB_REF"
    check "  and where to read how to go back" "$out" "ADVANCED_DEPLOYMENT.md#going-back-to-1x"
  else check "  with the command to install 1.x" "$out" "get.pipeshub.com/install | PIPESHUB_REF"
  fi
done
work="$TMP_ROOT/vol-rb"; rollback_install "$work"; printf 'IMAGE_TAG=slim\nAPP_PORT=3000\n' >"$work/.env"; record rb version 1.20.2; before="$(state_sum "$work")"
: >"$DOCKER_LOG"; QVOL="$QVOL" rb "$work" 1.2.0; back_refused "rollback.sh over a converted volume with nothing in .env" "$work"
work="$TMP_ROOT/vol-rb-old"; rollback_install "$work"; record rbold version 1.15.5
QVOL="$QVOL" rb "$work" 1.2.0; check_exact "rollback.sh over a volume of 1.x goes on" "$rc $(val "$work" IMAGE_TAG)" "0 1.2.0"
work="$TMP_ROOT/vol-rb-race"; rollback_install "$work"; record rbrace version 1.15.5; mkdir -p "$work/scripts"; before="$(state_sum "$work")"; : >"$DOCKER_LOG"
printf '#!/bin/sh\necho 1.20.2 >"%s/.pipeshub-qdrant-version"\n' "$QVOL" >"$work/scripts/pipeshub-updater.sh"
QVOL="$QVOL" rb "$work" 1.2.0; back_refused "rollback.sh when 2.x converts the volume as it takes the lock" "$work"
# --print-env-only starts nothing, but the command it prints does.
work="$TMP_ROOT/vol-print"; new_install "$work" slim; record print version 1.20.2; before="$(folder_sum "$work")"
QVOL="$QVOL" Q_NO_READ=1 run_in "$work" --upgrade --version 1.3.0 --print-env-only --yes
check "--print-env-only of 1.3.0 over a record that cannot be read: refused" "$rc:$out" "1:"
check "  saying why" "$out" "Could not read the record of the volume"
check_exact "  and nothing changes" "$(folder_sum "$work")" "$before"
work="$TMP_ROOT/vol-print-same"; on_1x "$work"; QVOL="$QVOL" Q_NO_READ=1 run_in "$work" --print-env-only --yes
check_exact "  of the release that is here: goes on" "$rc $(val "$work" IMAGE_TAG)" "0 1.3.0"

echo "== An image that carries the capabilities label is 2.x, whatever its number =="
mine=registry.local/pipeshub
on_mine() { # args: dir tag [mark]
  new_install "$1" "$2"; sed -i.bak '/_PINNED=/d' "$1/.env"; printf 'PIPESHUB_IMAGE=%s\n' "$mine" >>"$1/.env"
  [[ "${3:-marked}" != marked ]] || printf 'PIPESHUB_DATA_2X=true\nQDRANT_STORAGE_VERSION=1.20.2\n' >>"$1/.env"
}
for build in "1.7.2 2.0.0|caps" "0.3.1 0.3.1|caps" "1.5.0-rc.5 1.5.0-rc.5|caps" "stable 1.7.2|caps"; do
  tag="${build%% *}"
  for mark in marked unmarked; do
    for ask in "--yes" "--upgrade --yes"; do
      work="$TMP_ROOT/mine-${tag//./}-$mark${ask//[^a-z]/}"; on_mine "$work" "$tag" "$mark"
      HAVE="redis:7 mongo:8 $mine:$tag" LABELS="${build#* }" HEALTHY=1 run_in "$work" $ask; first="$rc"
      [[ "$rc" == 0 ]] || tail -n 12 <<<"$out"
      HAVE="redis:7 mongo:8 $mine:$tag" LABELS="${build#* }" HEALTHY=1 run_in "$work" $ask
      [[ "$rc" == 0 ]] || tail -n 12 <<<"$out"
      check_exact "your own $tag with labels ${build#* }, $mark, $ask, twice" "$first $rc $(val "$work" IMAGE_TAG)" "0 0 $tag"
    done
  done
done
work="$TMP_ROOT/mine-files"; on_mine "$work" 1.7.2; echo v2.0.0 >"$work/.pipeshub-release"; files="$(cksum <"$work/docker-compose.yml")"
HAVE="redis:7 mongo:8 $mine:1.3.0" LABELS="2.0.0|caps" RELEASE_TREE="$old_1x" HEALTHY=1 run_in "$work" --upgrade --version 1.3.0 --yes
check_exact "your own 2.x build numbered 1.3.0 takes no files of that release" "$rc $(val "$work" IMAGE_TAG) $(cksum <"$work/docker-compose.yml")" "0 1.3.0 $files"
work="$TMP_ROOT/mine-away"; on_mine "$work" 1.7.2; : >"$DOCKER_LOG"; rm -f "$DOCKER_LOG.pulled"
LOCAL_ONLY=1 HAVE="redis:7 mongo:8" LABELS="2.0.0|caps" HEALTHY=1 run_in "$work" --yes
check_exact "an image not on this host is pulled and read before its number counts" "$rc $(grep -c "^docker pull $mine:1.7.2" "$DOCKER_LOG" | sed 's/[2-9]/1/')" "0 1"
blank mine-new; PIPESHUB_IMAGE="$mine" LABELS="2.0.0|caps" first_run --version 1.7.2
check_exact "a new install of your own 1.7.2 build of 2.x" "$rc $(val "$work" IMAGE_TAG)" "0 1.7.2"
work="$TMP_ROOT/mine-moved"; on_mine "$work" 1.7.1; rm -f "$DOCKER_LOG.pulled"
HAVE="redis:7 mongo:8 $mine:1.7.2" LABELS="$ONE_X" LABELS_PULLED="2.0.0|caps" HEALTHY=1 run_in "$work" --upgrade --version 1.7.2 --yes
check_exact "your own 1.7.2, a 2.x in the registry and an older 1.x here: the upgrade reads the registry's" "$rc $(val "$work" IMAGE_TAG)" "0 1.7.2"
work="$TMP_ROOT/mine-kept"; on_mine "$work" 1.7.1; rm -f "$DOCKER_LOG.pulled"
HAVE="redis:7 mongo:8 $mine:1.7.2" LABELS="$ONE_X" LABELS_PULLED="2.0.0|caps" HEALTHY=1 run_in "$work" --upgrade --version 1.7.2 --no-pull --yes
check "  with --no-pull the one here counts" "$rc:$out" "1:"
refute "  and nothing is pulled" "$(cat "$DOCKER_LOG")" "docker pull"
work="$TMP_ROOT/mine-saved-nopull"; on_mine "$work" 1.7.1; echo 'PIPESHUB_NO_PULL="true"' >>"$work/.env"; rm -f "$DOCKER_LOG.pulled"
HAVE="redis:7 mongo:8 $mine:1.7.2" LABELS="2.0.0|caps" HEALTHY=1 run_in "$work" --upgrade --version 1.7.2 --yes
check_exact "  PIPESHUB_NO_PULL saved in .env counts too" "$rc $(val "$work" IMAGE_TAG) $(grep -c "docker pull $mine:1.7.2" "$DOCKER_LOG")" "0 1.7.2 0"
work="$TMP_ROOT/mine-rb-nopull"; rollback_install "$work"; printf 'PIPESHUB_DATA_2X=true\nPIPESHUB_NO_PULL=true\n' >>"$work/.env"
LABELS="$TWO_X" REGISTRY_JSON="$REG_1X" rb "$work" slim; check_exact "  and for rollback.sh" "$rc $(val "$work" IMAGE_TAG)" "0 slim"
# A file of the operator's names the app's image: that image counts, and the saved tag does not.
custom_image() { # args: dir, image
  new_install "$1" 1.3.0; sed -i.bak '/_PINNED=/d' "$1/.env"; printf 'services:\n  pipeshub-ai:\n    image: %s\n' "$2" >"$1/custom.yml"
  echo PIPESHUB_COMPOSE_OVERRIDES=custom.yml >>"$1/.env"; : >"$DOCKER_LOG"
}
work="$TMP_ROOT/override-2x"; custom_image "$work" mirror.local/app:2.0.0
OVERRIDE_IMAGE=mirror.local/app:2.0.0 HAVE="redis:7 mongo:8 mirror.local/app:2.0.0" HEALTHY=1 run_in "$work" --yes
check_exact "an override that names a 2.x image, beside IMAGE_TAG=1.3.0: starts" "$rc $(grep -c ' up -d' "$DOCKER_LOG")" "0 1"
for ask in "--version 1.3.0" "--upgrade --version 1.3.0"; do
  work="$TMP_ROOT/override-asked${ask//[^a-z]/}"; custom_image "$work" mirror.local/app:2.0.0; sed -i.bak 's/^IMAGE_TAG=.*/IMAGE_TAG=2.0.0/' "$work/.env"; echo PIPESHUB_DATA_2X=true >>"$work/.env"
  OVERRIDE_IMAGE=mirror.local/app:2.0.0 HAVE="redis:7 mongo:8 mirror.local/app:2.0.0" HEALTHY=1 run_in "$work" $ask --yes
  check "  $ask beside it, on data of 2.x: refused" "$rc:$out" "1:"
  check_exact "    and neither saved nor started" "$(val "$work" IMAGE_TAG) $(grep -c ' up ' "$DOCKER_LOG")" "2.0.0 0"
done
work="$TMP_ROOT/override-own"; custom_image "$work" mirror.local/app:prod
OVERRIDE_IMAGE=mirror.local/app:prod LABELS="|" HAVE="redis:7 mongo:8 mirror.local/app:prod" HEALTHY=1 run_in "$work" --yes
check_exact "  one that names no release: starts" "$rc $(grep -c ' up -d' "$DOCKER_LOG")" "0 1"
work="$TMP_ROOT/override-1x"; custom_image "$work" mirror.local/app:prod; sed -i.bak 's/^IMAGE_TAG=.*/IMAGE_TAG=2.0.0/' "$work/.env"
OVERRIDE_IMAGE=mirror.local/app:prod LABELS="1.3.0|" HAVE="redis:7 mongo:8 mirror.local/app:prod" HEALTHY=1 run_in "$work" --yes
check "  one of 1.x beside IMAGE_TAG=2.0.0: refused" "$rc:$out" "which a file in PIPESHUB_COMPOSE_OVERRIDES names, is of 1.x"
refute "    and nothing starts" "$(cat "$DOCKER_LOG")" " up "
work="$TMP_ROOT/override-1x-pinned"; custom_image "$work" "mirror.local/app:1.3.0@sha256:$(printf '%064d' 7)"
OVERRIDE_IMAGE="mirror.local/app:1.3.0@sha256:$(printf '%064d' 7)" LABELS="$ONE_X" HEALTHY=1 run_in "$work" --yes
check "  one of 1.x by its tag, with a digest: refused" "$rc:$out" "which a file in PIPESHUB_COMPOSE_OVERRIDES names, is of 1.x"
work="$TMP_ROOT/override-1x-print"; custom_image "$work" mirror.local/app:1.3.0; before="$(folder_sum "$work")"
OVERRIDE_IMAGE=mirror.local/app:1.3.0 HAVE="mirror.local/app:1.3.0" run_in "$work" --print-env-only --yes
check "  --print-env-only prints no command that starts one of 1.x" "$rc:$out" "which a file in PIPESHUB_COMPOSE_OVERRIDES names, is of 1.x"
check_exact "    and saves nothing" "$(folder_sum "$work")" "$before"
work="$TMP_ROOT/override-1x-ours"; custom_image "$work" pipeshubai/pipeshub-ai:slim
OVERRIDE_IMAGE=pipeshubai/pipeshub-ai:slim LABELS="$ONE_X" HAVE="redis:7 mongo:8 pipeshubai/pipeshub-ai:slim" HEALTHY=1 run_in "$work" --yes
check "  PipesHub's own without labels, which is of 1.x: refused" "$rc:$out" "which a file in PIPESHUB_COMPOSE_OVERRIDES names, is of 1.x"
work="$TMP_ROOT/override-1x-bare"; custom_image "$work" pipeshubai/pipeshub-ai
OVERRIDE_IMAGE=pipeshubai/pipeshub-ai LABELS="$ONE_X" HAVE="redis:7 mongo:8 pipeshubai/pipeshub-ai" HEALTHY=1 run_in "$work" --yes
check "  the same with no tag: refused" "$rc:$out" "which a file in PIPESHUB_COMPOSE_OVERRIDES names, is of 1.x"
for ask in "--upgrade" "--upgrade --no-pull"; do
  work="$TMP_ROOT/override-rolling${ask//[^a-z]/}"; custom_image "$work" pipeshubai/pipeshub-ai:slim; sed -i.bak 's/^IMAGE_TAG=.*/IMAGE_TAG=2.0.0/' "$work/.env"; rm -f "$DOCKER_LOG.pulled"
  OVERRIDE_IMAGE=pipeshubai/pipeshub-ai:slim LABELS="$ONE_X" LABELS_PULLED="2.0.0|caps" HAVE="redis:7 mongo:8 pipeshubai/pipeshub-ai:slim" HEALTHY=1 run_in "$work" $ask --yes
  check_exact "  $ask with a slim that is a 2.x in the registry and an older 1.x here" "$rc $(grep -c 'docker pull pipeshubai/pipeshub-ai:slim' "$DOCKER_LOG")" "$([[ "$ask" == *no-pull ]] && echo 1 0 || echo 0 1)"
done
work="$TMP_ROOT/override-reconfigure"; custom_image "$work" mirror.local/app:2.0.0
OVERRIDE_IMAGE=mirror.local/app:2.0.0 HAVE="redis:7 mongo:8 mirror.local/app:2.0.0" HEALTHY=1 run_in "$work" --reconfigure --yes
check_exact "  --reconfigure beside a saved IMAGE_TAG=1.3.0: starts" "$rc $(grep -c ' up -d' "$DOCKER_LOG")" "0 1"
OVERRIDE_IMAGE=mirror.local/app:2.0.0 HAVE="redis:7 mongo:8 mirror.local/app:2.0.0" HEALTHY=1 run_in "$work" --reconfigure --version 1.2.0 --yes
check "  --reconfigure --version 1.2.0, now that 2.x has started: refused" "$rc:$out" "This install cannot go back from 1.3.0 to 1.2.0"
# A run that switches engines starts the files COMPOSE_FILE names.
for ask in "--enable-engines" "--disable-engines" "--upgrade --enable-engines --no-pull"; do
  work="$TMP_ROOT/override-site${ask//[^a-z]/}"; custom_image "$work" mirror.local/app:1.3.0; mv "$work/custom.yml" "$work/site.yml"
  sed -i.bak -e 's/^IMAGE_TAG=.*/IMAGE_TAG=2.0.0/' -e '/^PIPESHUB_COMPOSE_OVERRIDES=/d' "$work/.env"; echo COMPOSE_FILE=docker-compose.yml:site.yml >>"$work/.env"
  OVERRIDE_IMAGE=mirror.local/app:1.3.0 HAVE="redis:7 mongo:8 mirror.local/app:1.3.0" HEALTHY=1 run_in "$work" $ask --yes
  check "  $ask with a 1.x image in a file of COMPOSE_FILE: refused" "$rc:$out" "which a file in COMPOSE_FILE or PIPESHUB_COMPOSE_OVERRIDES names, is of 1.x"
  check_exact "    after reading that file" "$(grep -c -- '-f docker-compose.yml -f site.yml .*config pipeshub-ai' "$DOCKER_LOG") $(grep -c ' up ' "$DOCKER_LOG")" "1 0"
done
# --add-claude-code starts nothing, and reads the image of the saved tag.
for named in COMPOSE_FILE=docker-compose.yml:custom.yml PIPESHUB_COMPOSE_OVERRIDES=custom.yml; do
  work="$TMP_ROOT/override-claude-${named%%=*}"; custom_image "$work" mirror.local/app:1.3.0
  sed -i.bak -e 's/^IMAGE_TAG=.*/IMAGE_TAG=2.0.0/' -e '/^PIPESHUB_COMPOSE_OVERRIDES=/d' "$work/.env"; echo "$named" >>"$work/.env"
  OVERRIDE_IMAGE=mirror.local/app:1.3.0 HAVE="redis:7 mongo:8 mirror.local/app:1.3.0 pipeshubai/pipeshub-ai:2.0.0" HEALTHY=1 run_in "$work" --add-claude-code --yes
  refute "  --add-claude-code with a 1.x image in a file of ${named%%=*}: not refused for it" "$out" "is of 1.x"
  check "    and goes on to its own steps" "$out" "Claude Code"
done
work="$TMP_ROOT/override-other"; custom_image "$work" mirror.local/app:2.0.0
left_as_is "  an override that names no image leaves IMAGE_TAG=1.3.0 refused" "$work" --yes
work="$TMP_ROOT/mine-reposwitch"; new_install "$work" slim; rm -f "$DOCKER_LOG.pulled"
PIPESHUB_IMAGE="$mine" HAVE="redis:7 mongo:8 $mine:slim" LABELS="$ONE_X" LABELS_PULLED="2.0.0|caps" HEALTHY=1 run_in "$work" --yes
check_exact "a run that changes only the repository reads its slim from the registry" "$rc $(val "$work" PIPESHUB_IMAGE)" "0 $mine"
work="$TMP_ROOT/mine-reposwitch-number"; new_install "$work" 1.7.2; rm -f "$DOCKER_LOG.pulled"
PIPESHUB_IMAGE="$mine" HAVE="redis:7 mongo:8 $mine:1.7.2" LABELS="$ONE_X" LABELS_PULLED="2.0.0|caps" HEALTHY=1 run_in "$work" --yes
check_exact "  and a numbered tag too" "$rc $(val "$work" PIPESHUB_IMAGE)" "0 $mine"
# The pin of an install is of the repository it ran; a run that is given another one drops it.
work="$TMP_ROOT/mine-newrepo"; new_install "$work" 1.3.0; rm -f "$DOCKER_LOG.pulled"
check "the install of this case has a pin" "$(val "$work" PIPESHUB_APP_PINNED)" ":1.3.0@sha256:"
PIPESHUB_IMAGE="$mine" HAVE="redis:7 mongo:8 $mine:1.3.0" LABELS_PIN="$ONE_X" LABELS="2.0.0|caps" HEALTHY=1 run_in "$work" --upgrade --version 1.3.0 --yes
check_exact "moving to your own repository's 1.3.0, a 2.x build: its image is read, not the old pin's" "$rc $(val "$work" IMAGE_TAG)" "0 1.3.0"
work="$TMP_ROOT/mine-samerepo"; new_install "$work" 1.3.0
PIPESHUB_IMAGE=pipeshubai/pipeshub-ai LABELS_PIN="$ONE_X" LABELS="2.0.0|caps" HEALTHY=1 run_in "$work" --yes
check "  given the repository it runs already, the pin still counts" "$rc:$out" "1:"
work="$TMP_ROOT/mine-rb"; rollback_install "$work"; printf 'PIPESHUB_DATA_2X=true\nPIPESHUB_IMAGE=%s\n' "$mine" >>"$work/.env"
rc=0; out="$(cd "$work" && HAVE="$mine:1.7.2 pipeshubai/pipeshub-sandbox:1.7.2" LABELS="2.0.0|caps" MANIFEST_OK=0 bash ./rollback.sh 1.7.2 </dev/null 2>&1)" || rc=$?
check_exact "rollback.sh to your own 1.7.2 build of 2.x" "$rc $(val "$work" IMAGE_TAG)" "0 1.7.2"
for source in "" local; do
  work="$TMP_ROOT/mine-rb-files$source"; rollback_install "$work"; printf 'PIPESHUB_DATA_2X=true\nPIPESHUB_IMAGE=%s\nIMAGE_SOURCE=%s\n' "$mine" "$source" >>"$work/.env"
  mkdir -p "$work/.pipeshub-releases/v1.7.2"; cp "$work/install.sh" "$old_1x/docker-compose.yml" "$work/.pipeshub-releases/v1.7.2/"
  before="$(state_sum "$work")"; : >"$DOCKER_LOG"
  rc=0; out="$(cd "$work" && HAVE="$mine:1.7.2 pipeshubai/pipeshub-sandbox:1.7.2" LABELS="2.0.0|caps" MANIFEST_OK=0 bash ./rollback.sh 1.7.2 </dev/null 2>&1)" || rc=$?
  back_refused "rollback.sh to a 2.x image whose kept files are of 1.x, source '$source'" "$work"
  check "  naming the files" "$out" "files kept from 1.7.2 are of 1.x"
done
check_exact "rollback.sh and install.sh tell the files of 1.x by the same rule" "$(INSTALLER="$COMPOSE_DIR/rollback.sh" fn_text compose_is_1x)" "$(fn_text compose_is_1x)"

echo "== An image that nothing identifies is not started, whatever ran before =="
public=pipeshubai/pipeshub-ai
for labels in unreadable '|'; do
  name="${labels//[^a-z]/x}"
  work="$TMP_ROOT/ran-pin$name"; new_install "$work" slim; echo PIPESHUB_DATA_2X=true >>"$work/.env"
  LABELS="$labels" HEALTHY=1 run_in "$work" --yes; first="$rc"; LABELS="$labels" HEALTHY=1 run_in "$work" --yes
  check_exact "labels '$labels', marked data and a saved pin of that tag: refused, twice" "$first $rc" "1 1"
  refute "  without a docker tag command for PipesHub's own images" "$out" "docker tag"
  check "  naming the upgrade instead" "$out" "--upgrade --version"
  work="$TMP_ROOT/ran-app$name"; on_mine "$work" a1b2c3d
  HAVE="redis:7 mongo:8 $mine:a1b2c3d" IMAGE_IDS="$mine:a1b2c3d=sha256:aaa" APP_IMAGE_ID=sha256:aaa LABELS="$labels" HEALTHY=1 run_in "$work" --yes
  check "labels '$labels', the app's container is of that image: refused all the same" "$rc:$out" "1:"
  check "  naming a way any registry has" "$out" "docker tag $mine:a1b2c3d $mine:X.Y.Z && ./install.sh --version X.Y.Z --no-pull"
  check_exact "  .env keeps its tag" "$(val "$work" IMAGE_TAG)" a1b2c3d
  no_up "  labels '$labels', a container of that image"
done
work="$TMP_ROOT/ran-nolabel"; on_mine "$work" a1b2c3d unmarked
HAVE="redis:7 mongo:8 $mine:a1b2c3d" LABELS='|' HEALTHY=1 run_in "$work" --yes
check "an unlabelled build on an unmarked install: the way to name it is given too" "$out" "docker tag $mine:a1b2c3d $mine:X.Y.Z"
work="$TMP_ROOT/ran-named"; on_mine "$work" a1b2c3d
HAVE="redis:7 mongo:8 $mine:2.0.0" LABELS=unreadable HEALTHY=1 run_in "$work" --version 2.0.0 --no-pull --yes
check_exact "and that way works" "$rc $(val "$work" IMAGE_TAG)" "0 2.0.0"
work="$TMP_ROOT/own-slim"; new_install "$work" slim; echo v1.3.0 >"$work/.pipeshub-release"
LABELS='|' HEALTHY=1 run_in "$work" --yes
check "a 1.x slim install of PipesHub's own image: refused" "$rc:$out" "1:"
refute "  and is not told to tag its image as another release" "$out" "docker tag"
check "  but to upgrade" "$out" "Either upgrade to 2.x"
check "  or stay" "$out" "stay on 1.x"
work="$TMP_ROOT/base-label"; new_install "$work" slim
LABELS='24.04|' HEALTHY=1 run_in "$work" --yes
check "a base image's version label does not make an image 2.x" "$rc:$out" "1:"
no_up "  a 24.04 label"
for own_label in '24.04|' '2.0.0|' '|'; do
  for mark in marked plain; do
    work="$TMP_ROOT/own-label-$mark-${own_label//[^0-9]/}"; on_mine "$work" nightly "$mark"
    LABELS="$own_label" HEALTHY=1 run_in "$work" --yes
    check "a build of one's own labelled '${own_label}' on a $mark install: refused" "$rc:$out" "1:"
    check "  with how to name its release" "$out" "docker tag $mine:nightly $mine:X.Y.Z"
  done
done

echo "== After an upgrade that failed once the data was marked, 1.x is still not started =="
failed_upgrade() { # args: name -> a 1.3.0 install whose upgrade to 2.0.0 failed; its app container is still there
  work="$TMP_ROOT/$1"; new_install "$work" 1.3.0
  export IMAGE_IDS="$public:1.3.0=sha256:old;$public:1=sha256:old" APP_IMAGE_ID=sha256:old
}
for how in up q cut; do
  for then in "--version 1.3.0" "--upgrade --version 1.3.0" typed "typed 1"; do
    failed_upgrade "failed-$how-${then//[^a-z0-9]/}"
    case "$how" in
      up) UP_FAILS=1 HEALTHY=1 run_in "$work" --upgrade --version 2.0.0 --yes ;;
      *) QVOL="$TMP_ROOT/qf-$how-${then//[^a-z0-9]/}"; export QVOL; mkdir -p "$QVOL"
         if [[ $how == q ]]; then Q_FAIL=open:1.17.1 HEALTHY=1 run_in "$work" --upgrade --version 2.0.0 --yes
         else Q_CUT=open:1.17.1 HEALTHY=1 run_in "$work" --upgrade --version 2.0.0 --yes 2>/dev/null; fi ;;
    esac
    check_exact "[$how] the upgrade fails, with the data marked" "$([[ $rc != 0 ]] && echo failed) $(val "$work" PIPESHUB_DATA_2X)" "failed true"
    case "$then" in
      typed*) v=1.3.0; [[ $then != "typed 1" ]] || v=1; sed -i.bak "s/^IMAGE_TAG=.*/IMAGE_TAG=$v/" "$work/.env"; LABELS_PIN='|' LABELS='|' HEALTHY=1 run_in "$work" --yes ;;
      *) HEALTHY=1 run_in "$work" $then --yes ;;
    esac
    check "  then $then: refused" "$rc:$out" "1:"
    no_up "  [$how] $then"
    refute "  and the walk is not carried on for it" "$(cat "$DOCKER_LOG")" " run -d "
    unset QVOL IMAGE_IDS APP_IMAGE_ID
  done
done

echo "== A rollback that fails keeps the app's log =="
failing_target() { # args: dir [the installer's line that replaces the container]
  rollback_install "$1"; echo old >"$1/app.id"
  printf '#!/usr/bin/env bash\n%s\nexit 1\n' "${2:-echo new >app.id}" >"$1/.pipeshub-releases/v8.0.0/install.sh"
}
kept_log() { echo "$1/.pipeshub-rollback-failed.log"; }
work="$TMP_ROOT/rb-log"; failing_target "$work"
APP_ID_FILE="$work/app.id" rb "$work" 8.0.0; log_file="$(kept_log "$work")"
check_exact "the failed version's log is kept" "$(cat "$log_file" 2>/dev/null)" "log line for new"
check_exact "readable by its owner alone" "$(ls -l "$log_file" 2>/dev/null | cut -c1-10)" "-rw-------"
check "and named" "$out" "what the app had logged when this failed: $(cd "$work" && pwd)/.pipeshub-rollback-failed.log"
check_exact "git leaves it out" "$(git -C "$COMPOSE_DIR" check-ignore -q .pipeshub-rollback-failed.log && echo ignored)" ignored
work="$TMP_ROOT/rb-log-same"; failing_target "$work" true; echo stale >"$(kept_log "$work")"
APP_ID_FILE="$work/app.id" rb "$work" 8.0.0
check_exact "a container from before the rollback has nothing about it: no file, not even an older one" "$rc $(ls "$(kept_log "$work")" 2>/dev/null)" "1 "
refute "and none is named" "$out" "what the app had logged"

echo "== Ctrl-C and TERM in a rollback =="
press_ctrl_c() { # args: dir when -> what the terminal showed, then status=N
  HAVE="pipeshubai/pipeshub-ai:8.0.0 pipeshubai/pipeshub-sandbox:8.0.0" MANIFEST_OK=0 python3 -I - "$1" "$2" <<'PTY'
import os, pty, select, signal, sys, time
pid, fd = pty.fork()
if pid == 0:
    os.chdir(sys.argv[1])
    # A suite started in the background hands down an ignored SIGINT, which bash then cannot trap.
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    os.execvp("bash", ["bash", "./rollback.sh", "8.0.0"])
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
        time.sleep(0.3)
        os.write(fd, b"\x03")
        sent = True
else:
    os.kill(pid, signal.SIGKILL)
status = os.waitpid(pid, 0)[1]
print(seen.decode("utf-8", "replace").replace("\r", ""))
print("status=%d" % (os.WEXITSTATUS(status) if os.WIFEXITED(status) else 128 + os.WTERMSIG(status)))
PTY
}
MARK=': >"$PIPESHUB_STARTED_MARK"'
waits() { printf '#!/usr/bin/env bash\n[[ ! -e began ]] || exit 0\n: >began\ntrap "exit 130" INT\n%s\necho INSTALLING\nfor i in {1..30}; do sleep 1; done\n' "$1"; }
printed() { # args: output script -> the command the screen gave
  grep -E "^  (.* )?/.*/$2( 8\.0\.0)?$" <<<"$1" | tail -1
}
run_printed() { # args: command -> run as it stands, from somewhere else
  rc=0; out="$(cd "$TMP_ROOT" && HAVE="pipeshubai/pipeshub-ai:8.0.0 pipeshubai/pipeshub-sandbox:8.0.0" MANIFEST_OK=0 bash -c "${1:-false}" </dev/null 2>&1)" || rc=$?
}
work="$TMP_ROOT/int-before"; rollback_install "$work"; waits true >"$work/.pipeshub-releases/v8.0.0/install.sh"
shown="$(press_ctrl_c "$work" INSTALLING)"
check "^C before the target starts: status 130" "$shown" "status=130"
check "says it was not started, and what the next run does" "$shown" "8.0.0 was not started. The next run puts .env and the files of 9.9.9 back first"
refute "and does not go on to start the newer version" "$shown" "ROLLBACK FAILED"
run_printed "$(printed "$shown" rollback.sh)"
check_exact "the command, run from elsewhere, rolls back" "$rc $(val "$work" IMAGE_TAG) $(cat "$work/docker-compose.yml")" "0 8.0.0 # compose 8.0.0"
work="$TMP_ROOT/int-after"; rollback_install "$work"; waits "$MARK" >"$work/.pipeshub-releases/v8.0.0/install.sh"
chmod +x "$work/.pipeshub-releases/v8.0.0/install.sh" "$work/install.sh"
shown="$(press_ctrl_c "$work" INSTALLING)"
check "^C once the target has begun: says it stays" "$shown" "8.0.0 had begun to start, so .env and the files stay on it"
run_printed "$(printed "$shown" install.sh)"
check_exact "and the command finishes on it" "$rc $(val "$work" IMAGE_TAG) $(cat "$work/docker-compose.yml")" "0 8.0.0 # compose 8.0.0"
work="$TMP_ROOT/int-back"; rollback_install "$work"; echo "exit 1" >"$work/.pipeshub-releases/v8.0.0/install.sh"
waits true >"$work/install.sh"
shown="$(press_ctrl_c "$work" INSTALLING)"
check "^C while the newer version starts again: says the files are back" "$shown" ".env and files of 9.9.9 are back"
check_exact "and how to start it" "$(printed "$shown" install.sh)" "  $(printf '%q' "$(cd "$work" && pwd -P)/install.sh")"
check_exact "which they are" "$(val "$work" IMAGE_TAG) $(cat "$work/docker-compose.yml")" "9.9.9 # compose 9.9.9"
work="$TMP_ROOT/term"; rollback_install "$work"; printf '#!/usr/bin/env bash\nkill -TERM "$(cat run.pid)"\nexit 143\n' >"$work/.pipeshub-releases/v8.0.0/install.sh"
cp "$work/.env" "$work/other.env"
rc=0; out="$(cd "$work" && PIPESHUB_ENV_FILE=other.env PIPESHUB_PROJECT=second HAVE="pipeshubai/pipeshub-ai:8.0.0 pipeshubai/pipeshub-sandbox:8.0.0" MANIFEST_OK=0 bash -c 'echo $$ >run.pid; exec bash ./rollback.sh 8.0.0' </dev/null 2>&1)" || rc=$?
check_exact "TERM: status 143" "$rc" 143
check "with the settings this run had, as absolute paths" "$out" "  PIPESHUB_ENV_FILE=$(printf '%q' "$(cd "$work" && pwd)/other.env") PIPESHUB_PROJECT=second $(printf '%q' "$(cd "$work" && pwd)/rollback.sh") 8.0.0"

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
rb "$work" 8.0.0; check "rollback.sh" "$rc:$out" "restore did not finish"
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
  awk -v line="$2" '{ print } $0 ~ /^ *update_release_files$/ { print "[[ -z \"${PIPESHUB_STARTED_MARK:-}\" ]] || { " line "; }" }' \
    "$INSTALLER" >"$1/install.sh"
}
# Killed while the new installer runs, before it starts anything: the next run has the old files back.
both='kill -9 "$(sed -n "s/^owner=//p" "$SCRIPT_DIR/.pipeshub-swap")" $$'
killer="$TMP_ROOT/release-killer"; killing_release "$killer" "$both"
for had in "with the lock helper" "without the lock helper"; do
  work="$TMP_ROOT/cut-child-${had// /-}"; standalone "$work"; [[ "$had" != with\ * ]] || with_updater "$work"
  # The plain run below starts what was there with this installer, which runs 2.x only.
  sed -i.bak 's/1\.0\.0/2.0.0/g' "$work/.env" && rm -f "$work/.env.bak"; before="$(snapshot "$work")"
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
refute "and calls no file of the undone upgrade your edit" "$out" "You edited"
# The one-line installer restores what it copied, image digests among it, when the new installer stops before starting.
repin="$TMP_ROOT/release-repin"; make_release "$repin"
printf '#!/usr/bin/env bash\n# /scripts/local-ai-model.sh /scripts/pipeshub-updater.sh\nsed "s/^PIPESHUB_APP_PINNED=.*/PIPESHUB_APP_PINNED=other/" "$(dirname "$0")/.env" >"$(dirname "$0")/e" && mv "$(dirname "$0")/e" "$(dirname "$0")/.env"\nexit 1\n' >"$repin/install.sh"
work="$TMP_ROOT/repin"; wrapper_install "$work"; echo 'PIPESHUB_APP_PINNED=mine@sha256:1' >>"$work/pipeshub/.env"
TREE="$repin" wrapper "$work" --upgrade --version 9.9.9 --yes
check_exact "the one-line installer puts the image digest back" "$rc $(val "$work/pipeshub" PIPESHUB_APP_PINNED)" "1 mine@sha256:1"
check_exact "and keeps no checksums of the files it took back out" "$([[ -e "$work/pipeshub/.pipeshub-files.cksum" ]] && echo left)" ""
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
    PATH="$crash:$PATH" CRASH="$c:$n" rb "$work" 8.0.0 2>/dev/null
    (( $(cat "$CRASH_N" 2>/dev/null || echo 0) >= n )) || break
    cut=$((cut + 1))
    rb "$work" 8.0.0
    s="$rc:$(cat "$work/.pipeshub-release"):$(cat "$work/docker-compose.yml"):$(val "$work" IMAGE_TAG)"
    [[ "$s" == "0:v8.0.0:# compose 8.0.0:8.0.0" ]] || bad="$bad $c${n}[$s]"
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
cp "$COMPOSE_DIR/rollback.sh" "$work/"; rc=0; out="$(cd "$work" && bash ./rollback.sh 8.0.0 </dev/null 2>&1)" || rc=$?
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
work="$TMP_ROOT/v-r"; rollback_install "$work"; rb "$work" 8.0.0 >/dev/null; rollback_install "$work"
rc=0; out="$(cd "$work" && HAVE="pipeshubai/pipeshub-ai:8.0.0 pipeshubai/pipeshub-sandbox:8.0.0" MANIFEST_OK=0 bash ./rollback.sh v8.0.0 </dev/null 2>&1)" || rc=$?
check_exact "and rollback.sh" "$rc $(val "$work" IMAGE_TAG)" "0 8.0.0"
work="$TMP_ROOT/twice"; new_install "$work"; printf 'pipeshubai/pipeshub-ai:9.9.9\n' >/dev/null
PULL_FAILS=1 HAVE="redis:7" run_in "$work" --upgrade --version 9.9.9 --yes
check_exact "each missing image is named once" "$(printf '%s' "$out" | grep -o 'mongo:8' | wc -l | tr -d ' ')" 1
for url in "pipeshub.example.com:3000" "http:/pipeshub.example.com" "ftp://pipeshub.example.com"; do
  fresh "$url"; check "$url is not a public URL" "$rc:$out" "1:"
done
work="$TMP_ROOT/quoted"; rollback_install "$work"
printf 'IMAGE_TAG=9.9.9\nNOTE="first\nIMAGE_TAG=inside-a-value\nlast"\nAPP_PORT=3000\n' >"$work/.env"
rb "$work" 8.0.0
check "rollback.sh leaves a line inside a quoted value" "$(cat "$work/.env")" "IMAGE_TAG=inside-a-value"
check_exact "and moves the setting" "$rc $(grep -c '^IMAGE_TAG=8.0.0$' "$work/.env")" "0 1"
peek="$TMP_ROOT/peek"; mkdir -p "$peek"
printf '#!/bin/sh\nfor f; do case "$f" in *.env.tmp.*) [ -s "$f" ] && ls -l "$f" | cut -c5-10 | grep -q r && echo open >>"%s/peek.log" ;; esac; done\nexec /bin/chmod "$@"\n' "$TMP_ROOT" >"$peek/chmod"; chmod +x "$peek/chmod"
work="$TMP_ROOT/mode"; new_install "$work"; chmod 644 "$work/.env"; : >"$TMP_ROOT/peek.log"
PATH="$peek:$PATH" HEALTHY=1 run_in "$work" --upgrade --yes
rollback_install "$TMP_ROOT/mode-r"; chmod 644 "$TMP_ROOT/mode-r/.env"; PATH="$peek:$PATH" rb "$TMP_ROOT/mode-r" 8.0.0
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

echo "== The one-line upgrade of an install made by a released installer =="
real="$TMP_ROOT/real-release"; mkdir -p "$real"; cp -R "$COMPOSE_DIR/." "$real/"; rm -rf "$real/tests"
# On its input: Linux takes no single argument of 128 KB, which the Compose file is over.
compose_release() { # args: the file's text
  bash -c "$(fn_text compose_is_1x)"$'\n''if compose_is_1x "$(cat)"; then echo 1.x; else echo 2.x; fi' <<<"$1"
}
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
# The names that tell the Compose files of 1.x and 2.x apart are in this release's, and in that of every 2.x tag here.
check_exact "this release's Compose file is one of 2.x" "$(compose_release "$(cat "$COMPOSE_DIR/docker-compose.yml")")" 2.x
for name in APP_BIND_ADDRESS DOC_STORE pipeshub-qdrant-version; do
  check "  it has $name" "$(grep -v '^ *#' "$COMPOSE_DIR/docker-compose.yml")" "$name"
done
# Released installers judge a later release's file by this line for good, so no release may drop it.
for file in docker-compose.yml docker-compose.prod-legacy.yml; do
  check_exact "$file has the line that marks it as one of 2.x" "$(grep -cE '^x-pipeshub-files: [0-9]+$' "$COMPOSE_DIR/$file")" 1
done
check_exact "that line alone is enough" "$(compose_release $'x-pipeshub-files: 2\nservices:\n  pipeshub-ai:\n    image: x')" 2.x
check_exact "  and without it such a file is one of 1.x" "$(compose_release $'services:\n  pipeshub-ai:\n    image: x')" 1.x
for ref in $(git -C "$COMPOSE_DIR" tag -l 'v[01].*' 'v2.*'); do
  file="$(git -C "$COMPOSE_DIR" show "$ref:./docker-compose.yml" 2>/dev/null)" && grep -q '^  pipeshub-ai:' <<<"$file" || continue
  want=1.x; [[ "$ref" != v2.* ]] || want=2.x
  check_exact "$ref: its Compose file is one of $want" "$(compose_release "$file")" "$want"
done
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
  local digest="sha256:9b9b" now
  now="new 9.9.9-slim pipeshubai/pipeshub-ai:9.9.9-slim@${digest}"
  export DIGESTS="$digest"
  local setting
  for setting in "$@"; do export "${setting?}"; done
  QVOL="$work/qvol" QDRANT_STEP_READY_SECS=20 upgrade "$kind" "$work"
  for setting in "$@"; do unset "${setting%%=*}"; done
  [[ "$rc" -ne 0 ]] && pass "$kind, $name: the upgrade fails" || fail "$kind, $name: the upgrade fails"
  # A run that was killed with its parent is put right by the next one.
  if [[ " $* " != *Q_CUT_ALL* ]]; then
    if [[ "$want" == old ]]; then check_exact "$kind, $name: the old files, tag and digest are back" "$(pair_of "$work")" "$was"
    else check_exact "$kind, $name: the new files, tag and digest stay together" "$(pair_of "$work")" "$now"; fi
  fi
  if [[ "$want" == new ]]; then
    QVOL="$work/qvol" HEALTHY=1 run_in "$work/pipeshub" --yes
    check_exact "$kind, $name: a plain run finishes it" \
      "$rc $(pair_of "$work") $(cat "$work/qvol/.pipeshub-qdrant-opened" 2>/dev/null)" "0 $now 1.20.2"
    check "$kind, $name: and starts it" "$(cat "$DOCKER_LOG")" " up -d"
  elif [[ " $* " == *Q_CUT_ALL* ]]; then
    # --print-env-only goes no further than undoing the cut upgrade and reading the files.
    HEALTHY=1 run_in "$work/pipeshub" --print-env-only --yes
    check_exact "$kind, $name: the next run puts the old files, tag and digest back" "$(pair_of "$work")" "$was"
  else
    HEALTHY=1 run_in "$work/pipeshub" --print-env-only --yes
    check_exact "$kind, $name: a plain run is not refused" "$rc $(pair_of "$work")" "0 $was"
    QVOL="$work/qvol" upgrade "$kind" "$work"
    check_exact "$kind, $name: the upgrade then succeeds" "$rc $(pair_of "$work")" "0 $now"
  fi
  unset DIGESTS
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
  echo "of the new files" >"$work/.pipeshub-files.cksum"
  case "$script" in
    inner) HEALTHY=1 run_in "$work" --print-env-only --yes ;;
    one-line) cp "$ROOT_INSTALLER" "$TMP_ROOT/one-line.sh"; rc=0; out="$(PIPESHUB_DIR="$work" LATEST="" bash "$TMP_ROOT/one-line.sh" --yes </dev/null 2>&1)" || rc=$? ;;
    rollback) rc=0; out="$(cd "$work" && bash ./rollback.sh --dry-run 1.0.0 </dev/null 2>&1)" || rc=$? ;;
  esac
  check_exact "$script: a cut-off replacement of a branch install is undone" \
    "$(cat "$work/docker-compose.yml") $(cat "$work/.pipeshub-release" 2>/dev/null)" "# old compose feat/x"
  check_exact "$script: and keeps the lock helper the old release did not ship" \
    "$([[ -f "$work/scripts/pipeshub-updater.sh" ]] && echo kept)" kept
  check_exact "$script: and drops the checksums of the files it undid" "$([[ -e "$work/.pipeshub-files.cksum" ]] && echo left)" ""
done
work="$TMP_ROOT/rollback-manifest"; rollback_install "$work"; echo "of the 9.9.9 files" >"$work/.pipeshub-files.cksum"
HEALTHY=1 rb "$work" 8.0.0
check_exact "rollback.sh to files kept without checksums drops the newer ones" \
  "$rc $([[ -e "$work/.pipeshub-files.cksum" ]] && echo left)" "0 "
# Each way a rollback gives up puts the files back: the target's checksums must not stay beside them.
for at in files env start; do
  work="$TMP_ROOT/rollback-fail-$at"; rollback_install "$work"; kept="$work/.pipeshub-releases/v8.0.0"
  echo "of the 8.0.0 files" >"$kept/.pipeshub-files.cksum"
  bin="$work/bin"; mkdir -p "$bin"
  # files: a kept file cannot be copied. env: .env cannot be replaced. start: the target's installer fails.
  case "$at" in
    files) printf '#!/bin/sh\ncase "$*" in *v8.0.0/docker-compose.yml*) exit 1 ;; esac\nexec %s "$@"\n' "$(command -v cp)" >"$bin/cp" ;;
    env) printf '#!/bin/sh\ncase "$*" in *.env.tmp.*"/.env") exit 1 ;; esac\nexec %s "$@"\n' "$(command -v mv)" >"$bin/mv" ;;
    start) printf '#!/usr/bin/env bash\nexit 1\n' >"$kept/install.sh" ;;
  esac
  chmod +x "$bin"/* 2>/dev/null || true
  HEALTHY=1 PATH="$bin:$PATH" rb "$work" 8.0.0
  check_exact "rollback.sh, $at fails: the files are back, without the target's checksums" \
    "$rc $(cat "$work/docker-compose.yml") $([[ -e "$work/.pipeshub-files.cksum" ]] && echo left)" "1 # compose 9.9.9 "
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
kept_have="$HAVE"; export HAVE="$HAVE $new_app $new_box ${PIN/:slim@/:2.0.0-slim@} ${SPIN/:slim@/:2.0.0-slim@}"
bad=""; n=0
while (( ++n < 20 )); do
  work="$save/$n"; new_install "$work" 2.0.0-slim; old_choice="$(choice "$work")"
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

echo "== A full temporary disk stops a save: no copy of .env stays, and the message names the disk and .env =="
# ulimit -f stands in for the full disk: with XFSZ ignored, a write past it fails as it would on one.
full="$TMP_ROOT/full-tmp"; mkdir -p "$full"
{ echo 'set -euo pipefail'; echo 'die() { echo "$*"; exit 1; }'
  # As in the installer, _AT_EXIT runs on the way out: it removes the staged copy.
  echo '_AT_EXIT=""; trap '\''eval "$_AT_EXIT"'\'' EXIT'
  echo 'mktemp() { if (( $# )); then command mktemp "$@"; else command mktemp "$FULL/tmp/copy.XXXXXX"; fi; }'
  for fn in env_assignments env_copy_left env_line_value write_env_file persist_env_var persist_requested_image_source; do
    sed -n "/^${fn}()/,/^}/p" "$INSTALLER"
  done
  echo 'ENV_FILE="$FULL/.env"; _REQUESTED_SOURCE_VARS=("IMAGE_TAG=$TAG")'
  echo "trap '' XFSZ; ulimit -f 4"
  echo '"$@"'; } >"$full/save.sh"
full_save() { # args: .env-bytes tag command... -> rc, out, and what is left
  local size="$1" tag="$2"; shift 2
  rm -rf "${full:?}/tmp"; mkdir -p "$full/tmp"
  { echo IMAGE_TAG=1.0.0; awk -v n="$((size - 16 - 2 - 13))" 'BEGIN { printf "#"; for (i = 0; i < n; i++) printf "x"; print "" }'; printf '#MARK-SECRET\n'; } >"$full/.env"
  cp "$full/.env" "$full/.env.before"
  rc=0; out="$(FULL="$full" TAG="$tag" bash "$full/save.sh" "$@" 2>&1)" || rc=$?
}
left() { printf '%s %s %s' "$rc" "$(cmp -s "$full/.env" "$full/.env.before" && echo unchanged)" "$(find "$full" -name 'copy.*' -o -name '.env.tmp.*' | wc -l | tr -d ' ')"; }
full_save 8000 2.0.0 persist_env_var IMAGE_TAG 2.0.0
check_exact "one setting: .env unchanged and no copy of it left" "$(left)" "1 unchanged 0"
check "naming the temporary disk" "$out" "disk that holds $full/tmp "
refute "and showing nothing of .env" "$out" "MARK-SECRET"
full_save 8000 2.0.0 persist_requested_image_source
check_exact "the version settings: .env unchanged and no copy of it left" "$(left)" "1 unchanged 0"
check "naming the temporary disk" "$out" "disk that holds $full/tmp "
refute "and showing nothing of .env" "$out" "MARK-SECRET"
refute "and not saying .env cannot be read" "$out" "Cannot read"
# The copy of .env fits and the setting added to it does not.
full_save 4090 2.0.0-and-a-longer-tag persist_requested_image_source
check_exact "a setting that does not fit: .env unchanged and no copy of it left" "$(left)" "1 unchanged 0"
check "naming .env" "$out" "$full/.env was left unchanged"
refute "not a temporary copy" "$out" "copy."
refute "and showing nothing of .env" "$out" "MARK-SECRET"
# .env that cannot be read when it is copied, or only in part: the copy must not be taken for the whole file.
for fault in gone part; do
  case "$fault" in
    gone) def='mktemp() { if (( $# )); then command mktemp "$@"; else mv "$FULL/.env" "$FULL/.env.away"; command mktemp "$FULL/tmp/copy.XXXXXX"; fi; }' ;;
    part) def='reads=0; read() { if [[ "${!#}" == line ]] && (( ++reads > 2 )); then line=""; return 1; fi; builtin read "$@"; }' ;;
  esac
  rm -rf "${full:?}/tmp" "${full:?}/.env" "${full:?}/.env.away"; mkdir -p "$full/tmp"
  printf 'IMAGE_TAG=1.0.0\nSECRET=a\nB=2\n' >"$full/.env"; cp "$full/.env" "$full/.env.before"
  { grep -v -e ulimit -e '^"\$@"$' "$full/save.sh"; printf '%s\n' "$def" '"$@"'; } >"$full/read.sh"
  rc=0; out="$(FULL="$full" TAG=2.0.0 bash "$full/read.sh" persist_env_var IMAGE_TAG 2.0.0 2>&1)" || rc=$?
  kept="$full/.env"; [[ "$fault" != gone ]] || kept="$full/.env.away"
  check_exact ".env $fault while it is copied: the save fails and keeps every line" "$rc $(cat "$kept")" "1 $(cat "$full/.env.before")"
  [[ "$fault" != gone ]] || check_exact "and writes no .env of the one setting" "$([[ -e "$full/.env" ]] && echo written)" ""
  check "and says that it could not be read" "$out" "could not be read"
done
# .env is read as bytes: in a UTF-8 locale, bash 5's `read` joins these lines with the next and macOS's awk stops at them.
rm -rf "${full:?}/tmp"; mkdir -p "$full/tmp"
printf '# caf\351\nIMAGE_TAG=1.0.0\nNAME=Caf\351\nB=2\n' >"$full/.env"
printf '# caf\351\nIMAGE_TAG=2.0.0\nNAME=Caf\351\nB=2\n' >"$full/.env.expected"
rc=0; out="$(LC_ALL=C.UTF-8 FULL="$full" TAG=2.0.0 bash "$full/save.sh" persist_env_var IMAGE_TAG 2.0.0 2>&1)" || rc=$?
check_exact "a .env with Latin-1 letters at the end of a line is saved, the setting replaced in its place" \
  "$rc $(cmp -s "$full/.env" "$full/.env.expected" && echo as-expected)" "0 as-expected"
# A saved password with such a letter is read back whole: read as absent, it would be replaced and the database locked out.
for key in NEO4J_PASSWORD MONGO_PASSWORD REDIS_PASSWORD; do for run in "--reconfigure --yes" --yes; do
  work="$TMP_ROOT/latin-$key${run%% *}"; new_install "$work"
  { grep -v "^$key=" "$work/.env"; printf '%s=pw12caf\351pw34\n' "$key"; } >"$work/.env.latin"; mv "$work/.env.latin" "$work/.env"
  ended="$(export LC_ALL=C.UTF-8; HEALTHY=1 run_in "$work" $run; echo "$rc")"
  check_exact "$run runs with a Latin-1 letter in $key" "$ended" 0
  check_exact "$run keeps a $key with a Latin-1 letter" \
    "$(LC_ALL=C grep -a "^$key=" "$work/.env" | od -An -tx1 | tr -d ' \n')" "$(printf '%s=pw12caf\351pw34\n' "$key" | od -An -tx1 | tr -d ' \n')"
done; done

echo "== --reconfigure keeps the settings that the wizard does not ask about =="
# Every line the .env template writes as it stands, or as a comment to uncomment, is a setting the operator may have changed.
fixed="$(sed -n '/^  cat > "$_ENV_STAGE" <[<]ENVFILE$/,/^ENVFILE$/p' "$INSTALLER" | grep -E '^(# )?[A-Z_0-9]+=[^$ ]*$' | sed 's/^# //' | cut -d= -f1)"
listed="$(sed -n '/^SAVED_FIRST_ENV_KEYS=(/,/^)/p' "$INSTALLER" | sed 1d | tr -d ')' | tr -s ' ' '\n' | sed '/^$/d')"
check_exact "each of them is in SAVED_FIRST_ENV_KEYS, and nothing else is" \
  "$(sort <<<"$listed")" "$(sort <<<"$fixed")"
work="$TMP_ROOT/keeps-settings"; new_install "$work"
for key in $fixed; do printf '%s=mine-%s\n' "$key" "$key"; done >>"$work/.env"
(export AWS_ACCESS_KEY_ID=from-the-shell; HEALTHY=1 run_in "$work" --reconfigure --yes --print-env-only; echo "$rc" >"$work/rc"; printf '%s' "$out" >"$work/out")
check_exact "--reconfigure exits 0" "$(cat "$work/rc")" 0
check_exact "and keeps every one of them, once" "$(for key in $fixed; do grep -E "^$key=" "$work/.env"; done)" \
  "$(for key in $fixed; do printf '%s=mine-%s\n' "$key" "$key"; done)"
refute "and prints none of the secrets" "$(cat "$work/out")" "mine-AWS_SECRET_ACCESS_KEY"
work="$TMP_ROOT/keeps-defaults"; new_install "$work"
printf '%s\n' LOG_LEVEL= "LOG_MAX_FILE=''" 'BOT_TOKEN="a\"b"' "NEO4J_DATABASE='my db'" >>"$work/.env"
HEALTHY=1 run_in "$work" --reconfigure --yes --print-env-only
check_exact "an empty setting gets the default again" "$rc $(val "$work" LOG_LEVEL) $(val "$work" LOG_MAX_FILE)" "0 info 15"
check_exact "a value with a space stays quoted" "$(val "$work" NEO4J_DATABASE)" "'my db'"
check "a value that cannot be carried over is named" "$out" "BOT_TOKEN was not carried over"
refute "without showing it" "$out" 'a\"b'
check_exact "and its line stays in the new .env, empty" "$(grep -c '^BOT_TOKEN=$' "$work/.env")" 1
check_exact "no temporary copy is left" "$(find "$work" -name '.env.new.*')" ""
cp "$work/.env" "$work/first"; HEALTHY=1 run_in "$work" --reconfigure --yes --print-env-only
check_exact "a setting at its default keeps its place" "$(grep -n '^OMP_NUM_THREADS=' "$work/.env")" "$(grep -n '^OMP_NUM_THREADS=' "$work/first")"
work="$TMP_ROOT/keeps-extra"; new_install "$work"
printf '%s\n' LOG_LEVEL=debug OMP_NUM_THREADS=8 "PIPESHUB_SKIP_SLACKBOT='true'" >>"$work/.env"; printf 'export LOG_LEVEL=warn\n# OMP_NUM_THREADS=4\nNOTE="a\n# OMP_NUM_THREADS=5\nb"\nTHREADS_NOTE=${OMP_NUM_THREADS}\n' >"$work/extra.env"
PIPESHUB_ENV_EXTRA=extra.env HEALTHY=1 run_in "$work" --reconfigure --yes --print-env-only
check_exact "PIPESHUB_ENV_EXTRA wins over the saved value, its comments do not" \
  "$rc $(grep -cE '^(export )?LOG_LEVEL=debug' "$work/.env") $(val "$work" OMP_NUM_THREADS)" "0 0 8"
check_exact "and is the last one in .env" "$(grep -E '^(export )?LOG_LEVEL=' "$work/.env" | tail -1)" "export LOG_LEVEL=warn"
check_exact "a saved setting stands before the extra file's lines, which may refer to it" \
  "$(grep -oE '^(OMP_NUM_THREADS|THREADS_NOTE)=' "$work/.env" | tr '\n' ' ')" "OMP_NUM_THREADS= THREADS_NOTE= "
check_exact "and none of its lines is taken out" "$(grep -A2 '^NOTE=' "$work/.env" | tr '\n' ' ')" 'NOTE="a # OMP_NUM_THREADS=5 b" '
check "a Slack bot that stays off is named" "$out" "The Slack bot stays off"
check_exact "PIPESHUB_SKIP_SLACKBOT set by hand stays while the deployment type does" "$(val "$work" PIPESHUB_SKIP_SLACKBOT)" "'true'"
PIPESHUB_DEPLOY_TYPE=eval HEALTHY=1 run_in "$work" --reconfigure --yes --print-env-only
PIPESHUB_DEPLOY_TYPE=slim HEALTHY=1 run_in "$work" --reconfigure --yes --print-env-only
check_exact "and follows the type when that changes" "$rc $(val "$work" DEPLOY_TYPE) $(val "$work" PIPESHUB_SKIP_SLACKBOT)" "0 slim false"
work="$TMP_ROOT/keeps-neo4j"; new_install "$work"; cp "$COMPOSE_DIR/docker-compose.external-neo4j.yml" "$work/"
printf '%s\n' PIPESHUB_COMPOSE_OVERRIDES=docker-compose.external-neo4j.yml NEO4J_USERNAME=extuser NEO4J_DATABASE=extdb \
  NEO4J_URI=bolt://graph.example.com:7687 >>"$work/.env"
HEALTHY=1 run_in "$work" --reconfigure --yes --print-env-only
check_exact "an external Neo4j keeps its login and database" "$rc $(val "$work" NEO4J_USERNAME) $(val "$work" NEO4J_DATABASE)" "0 extuser extdb"
PIPESHUB_COMPOSE_OVERRIDES='' HEALTHY=1 run_in "$work" --reconfigure --replace-overrides --yes --print-env-only
check_exact "back on the bundled Neo4j its own login is used" "$rc $(val "$work" NEO4J_USERNAME) $(val "$work" NEO4J_DATABASE)" "0 neo4j neo4j"
check "and a warning says so" "$out" "NEO4J_USERNAME is neo4j again"
printf '%s\n' NEO4J_USERNAME=extuser >>"$work/.env"; HEALTHY=1 run_in "$work" --reconfigure --yes --print-env-only
check_exact "another login is kept, as it may have been added to the bundled one" "$rc $(val "$work" NEO4J_USERNAME)" "0 extuser"
check "but named, as the external database may have gone in an earlier run" "$out" "NEO4J_USERNAME was kept and is not neo4j"
check_exact "without its value" "$(grep -c extuser <<<"$out")" 0
printf '%s\n' NEO4J_USERNAME=neo4j NEO4J_DATABASE=extdb >>"$work/.env"; HEALTHY=1 run_in "$work" --reconfigure --yes --print-env-only
check "a database that is not neo4j is named too" "$out" "NEO4J_DATABASE was kept and is not neo4j"
printf '%s\n' 'NEO4J_USERNAME=extuser # note' >>"$work/.env"; HEALTHY=1 run_in "$work" --reconfigure --yes --print-env-only
check_exact "a login that cannot be carried over is not called kept" \
  "$(grep -c 'NEO4J_USERNAME was kept' <<<"$out") $(grep -c 'NEO4J_USERNAME was not carried over' <<<"$out")" "0 1"

# The keys carried over from the old .env are written by the installer's main shell, with its EXIT trap still to print.
{ echo 'set -euo pipefail'; echo 'die() { echo "$*"; exit 1; }'; echo "trap 'echo leaving' EXIT"
  echo '_carried="$(awk '\''BEGIN { for (i = 0; i < 300; i++) print "K" i "=MARK-SECRET-xxxxxxxxxxxxxxxx" }'\'')"'
  echo 'ENV_FILE="$FULL/.env"; _ENV_STAGE="$FULL/stage"; : >"$_ENV_STAGE"'
  echo "trap '' XFSZ; ulimit -f 4"
  awk 'index($0, "[[ -z \"$_carried\" ]] ||") { on = 1 } on { print; if (!/\\$/) exit }' "$INSTALLER"; } >"$full/carry.sh"
rc=0; out="$(FULL="$full" bash "$full/carry.sh" 2>&1)" || rc=$?
check "carried keys that do not fit stop the run" "$rc $out" "1 "
refute "without showing them" "$out" "xxxx"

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
rb "$work" 8.0.0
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

#!/usr/bin/env bash
# local-setup-kind-cluster.sh deletes the namespace (database volumes and the
# Secret holding the encryption key) only when FORCE_FRESH=1 or there is nothing
# to lose. The whole script runs with stub helm, kubectl, kind and docker.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
SCRIPT="${KIND_SCRIPT:-$ROOT/deployment/helm/local-setup-kind-cluster.sh}"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
PASS_FILE="$TMP/pass"; FAIL_FILE="$TMP/fail"; : >"$PASS_FILE"; : >"$FAIL_FILE"
pass() { printf '  ok   - %s\n' "$1"; echo x >>"$PASS_FILE"; }
fail() { printf '  FAIL - %s\n' "$1"; printf '%s\n' "$1" >>"$FAIL_FILE"; }
check() { if eval "$2"; then pass "$1"; else fail "$1"; fi; }

STUB="$TMP/stub"; mkdir -p "$STUB"
CALLS="$TMP/calls"

# `upgrade` fails, which ends the script once every decision has been made.
cat >"$STUB/helm" <<'STUB_END'
#!/usr/bin/env bash
echo "helm $*" >>"$CALLS"
case "$1" in
  status)
    case "$FAKE_STATUS" in
      none) echo "Error: release: not found" >&2; exit 1 ;;
      error) echo "Error: Kubernetes cluster unreachable" >&2; exit 1 ;;
      garbled) echo "NAME: pipeshub-ai" ;;
      *) printf 'NAME: pipeshub-ai\nSTATUS: %s\n' "$FAKE_STATUS" ;;
    esac ;;
  history)
    printf 'REVISION\tUPDATED \tSTATUS          \tCHART\n'
    for row in $FAKE_HISTORY; do
      printf '%s       \tMon     \t%-16s\tpipeshub-ai\n' "${row%%:*}" "${row#*:}"
    done ;;
  upgrade) exit 1 ;;
esac
STUB_END
cat >"$STUB/kubectl" <<'STUB_END'
#!/usr/bin/env bash
echo "kubectl $*" >>"$CALLS"
case " $* " in
  *" get secret "*)
    [[ "$FAKE_SECRET" != error ]] || { echo "Unable to connect to the server" >&2; exit 1; }
    case " $* " in
      *jsonpath*) printf 'YWJj' ;;
      *) if [[ "$FAKE_SECRET" == present ]]; then echo "secret/pipeshub-ai-secrets"
         elif [[ " $* " != *--ignore-not-found* ]]; then exit 1; fi ;;
    esac ;;
  *" get pvc "*)
    [[ "$FAKE_CLAIMS" != error ]] || { echo "Unable to connect to the server" >&2; exit 1; }
    [[ -n "$FAKE_CLAIMS" ]] || exit 0
    ! grep -q "^kubectl delete namespace" "$CALLS" || exit 0
    case " $* " in
      *jsonpath*) printf '%s\n' "$FAKE_CLAIMS" ;;
      *) echo "persistentvolumeclaim/data-pipeshub-ai-mongodb-0" ;;
    esac ;;
  *" get namespace "*) ! grep -q "^kubectl delete namespace" "$CALLS" ;;
esac
STUB_END
printf '#!/usr/bin/env bash\n[ "$1 $2" = "get clusters" ] && echo pipeshub\nexit 0\n' >"$STUB/kind"
printf '#!/usr/bin/env bash\nexit 0\n' >"$STUB/docker"
printf '#!/usr/bin/env bash\nexit 0\n' >"$STUB/sleep"
chmod +x "$STUB/helm" "$STUB/kubectl" "$STUB/kind" "$STUB/docker" "$STUB/sleep"

# status [secret: present|absent|error] [claim phases, "error", or empty] -> runs the script
run() {
  : >"$CALLS"
  env -i HOME="$TMP" PATH="$STUB:/usr/bin:/bin" CALLS="$CALLS" \
    FAKE_STATUS="$1" FAKE_SECRET="${2:-present}" FAKE_CLAIMS="${3-Bound}" \
    FAKE_HISTORY="${HISTORY-1:superseded 2:deployed 3:pending-upgrade}" \
    FORCE_FRESH="${FORCE_FRESH:-0}" bash "$SCRIPT" >"$TMP/out" 2>&1
  echo $? >"$TMP/rc"
}
deletes() { grep -E '^(helm (uninstall|delete)|kubectl .*delete (namespace|secret|pvc))' "$CALLS"; }
installs() { grep -q '^helm upgrade' "$CALLS"; }
# name: the script stopped, deleted nothing and installed nothing
stops() {
  check "$1: nothing is deleted" '! deletes >/dev/null'
  check "$1: nothing is installed" '! installs && [[ "$(cat "$TMP/rc")" != 0 ]]'
}
says() {
  local text="$2"
  check "$1: it prints '$text'" 'grep -qF -- "$text" "$TMP/out"'
}

record="kubectl -n pipeshub-local delete secret -l owner=helm,name=pipeshub-ai,status"

echo "== an interrupted first install with nothing to lose is cleaned up =="
for claims in "" Pending; do
  run pending-install absent "$claims"
  check "pending-install, claims '${claims:-none}': the namespace is deleted" 'deletes | grep -q "delete namespace pipeshub-local"'
  check "pending-install, claims '${claims:-none}': it installs" installs
done

echo "== a stuck release with data is never deleted =="
run pending-install present ""; stops "pending-install with the app Secret"
says "pending-install with the app Secret" "$record=pending-install"
run pending-install absent Bound; stops "pending-install with a bound claim"
run pending-install absent $'Pending\nBound'; stops "pending-install with one bound claim"
run pending-install absent Lost; stops "pending-install with a lost claim"
run pending-upgrade; stops pending-upgrade
says pending-upgrade "helm rollback pipeshub-ai 2 -n pipeshub-local"
run pending-upgrade absent ""; stops "pending-upgrade with no Secret or claim"
HISTORY="1:failed 2:pending-upgrade" run pending-upgrade; stops "pending-upgrade never deployed"
says "pending-upgrade never deployed" "$record=pending-upgrade"
run pending-rollback; stops pending-rollback
says pending-rollback "helm rollback pipeshub-ai 2 -n pipeshub-local"
run uninstalling; stops uninstalling
says uninstalling "$record=uninstalling"
run uninstalling absent ""; stops "uninstalling with no Secret or claim"

echo "== a query that fails or cannot be read stops the script =="
run error absent ""; stops "helm status fails"
run garbled absent ""; stops "helm status without a STATUS line"
run pending-install error ""; stops "pending-install, Secret query fails"
run pending-install absent error; stops "pending-install, claim query fails"
# Carrying on here would write a new encryption key over the existing data.
run deployed error Bound; stops "deployed, Secret query fails"
run deployed absent error; stops "deployed, claim query fails"

echo "== healthy states install without deleting =="
for state in deployed failed; do
  run "$state"
  check "$state: nothing is deleted" '! deletes >/dev/null'
  check "$state: it installs" installs
done
run none absent ""
check "no release: nothing is deleted" '! deletes >/dev/null'
check "no release: it installs" installs
run none absent Bound; stops "claims without the app Secret"

echo "== FORCE_FRESH=1 deletes =="
for state in deployed none; do
  FORCE_FRESH=1 run "$state"
  check "FORCE_FRESH=1 ($state): the namespace is deleted" 'deletes | grep -q "delete namespace pipeshub-local"'
  check "FORCE_FRESH=1 ($state): it installs" installs
done

passed="$(wc -l <"$PASS_FILE" | tr -d ' ')"; failed="$(wc -l <"$FAIL_FILE" | tr -d ' ')"
echo "kind_setup_data_test: ${passed} passed, ${failed} failed"
[[ "$failed" == 0 ]]

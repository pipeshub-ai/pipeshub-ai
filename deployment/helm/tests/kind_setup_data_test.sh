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
      norevision) printf 'NAME: pipeshub-ai\nSTATUS: deployed\n' ;;
      *) printf 'NAME: pipeshub-ai\nSTATUS: %s\nREVISION: 3\n' "$FAKE_STATUS" ;;
    esac ;;
  history)
    [[ "$FAKE_HISTORY" != error ]] || { echo "Error: cluster unreachable" >&2; exit 1; }
    printf 'REVISION\tUPDATED\tSTATUS\n'; for r in $FAKE_HISTORY; do printf '%s\tnow\tany\n' "$r"; done ;;
  get|upgrade)
    if [[ "$1" == upgrade ]]; then
      [[ " $* " == *" --dry-run=server "* && "$FAKE_PLANNED" != error ]] || exit 1
      FAKE_RECORDED="$FAKE_PLANNED"
    elif [[ " $* " == *" --revision "* ]]; then
      FAKE_RECORDED="$FAKE_EARLIER"
    fi
    [[ ( "$1" == upgrade || "$2" == manifest ) && "$FAKE_MANIFEST" != error ]] || { echo "Error: cluster unreachable" >&2; exit 1; }
    [[ "$FAKE_MANIFEST" != nokey ]] || { echo "kind: Service"; exit 0; }
    # As the chart renders it: the Secret, unless it is managed elsewhere, and the volume that names it.
    [[ "$FAKE_MANIFEST" == external ]] || cat <<YAML
---
kind: Secret
metadata:
  name: $FAKE_NAME
  labels:
    app.kubernetes.io/name: pipeshub-ai
type: Opaque
data:
  secret-key: "$FAKE_RECORDED"
  mongodb-password: "YWJj"
YAML
    cat <<YAML
---
kind: Deployment
metadata:
  name: pipeshub-ai
spec:
        - name: config
          configMap:
            name: something-else
        - name: aux
          valueFrom:
            secretKeyRef:
              key: secret-key
              name: aux-secret
        - name: secret-key
          secret:
            secretName: $FAKE_NAME
            items:
              - key: secret-key
YAML
    ;;
esac
STUB_END
cat >"$STUB/kubectl" <<'STUB_END'
#!/usr/bin/env bash
echo "kubectl $*" >>"$CALLS"
case " $* " in
  *" get secret sh.helm.release."*|*" get configmap sh.helm.release."*) printf '%s' "$FAKE_RECORD_VERSION" ;;
  *" get secret "*)
    # Any other name is a Secret that does not exist.
    [[ " $* " == *" secret $FAKE_NAME "* || " $* " == *-mongodb\ * ]] || exit 0
    [[ "$FAKE_SECRET" != error ]] || { echo "Unable to connect to the server" >&2; exit 1; }
    case " $* " in
      *jsonpath*"$FAKE_FIELD}"*) [[ "$FAKE_FIELD_MODE" == empty ]] || { echo "Unable to connect to the server" >&2; exit 1; } ;;
      *resourceVersion*) [[ "$FAKE_SECRET" != present ]] || printf 41 ;;
      *jsonpath*) printf 'YWJj' ;;
      *) if [[ "$FAKE_SECRET" == present ]]; then echo "secret/$FAKE_NAME"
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
    FAKE_MANIFEST="${MANIFEST:-chart}" FAKE_NAME="${NAME:-pipeshub-ai-secrets}" FAKE_RECORDED="${RECORDED:-YWJj}" \
    FAKE_FIELD="${FIELD:-none}" FAKE_FIELD_MODE="${FIELD_MODE:-error}" \
    FAKE_HISTORY="${HISTORY-2 3}" FAKE_EARLIER="${EARLIER:-YWJj}" FAKE_PLANNED="${PLANNED:-YWJj}" \
    FAKE_RECORD_VERSION="${RECORD_VERSION-77}" HELM_DRIVER="${DRIVER:-}" ${TARGET[@]+"${TARGET[@]}"} \
    FORCE_FRESH="${FORCE_FRESH:-0}" bash "$SCRIPT" >"$TMP/out" 2>&1
  echo $? >"$TMP/rc"
}
deletes() { grep -E '^(helm (uninstall|delete)|kubectl .*delete (namespace|secret|pvc))' "$CALLS"; }
installs() { grep '^helm upgrade' "$CALLS" | grep -v -- --dry-run >/dev/null; }
# name: the script stopped, deleted nothing and installed nothing
stops() {
  check "$1: nothing is deleted" '! deletes >/dev/null'
  check "$1: nothing is installed" '! installs && [[ "$(cat "$TMP/rc")" != 0 ]]'
}
says() {
  local text="$2"
  check "$1: it prints '$text'" 'grep -qxF -- "  $text" "$TMP/out"'
}

unchanged() { # kind, object, version, namespace, cluster
  echo "V=\"\$(kubectl --context kind-$5 -n $4 get $1 $2 --ignore-not-found -o jsonpath='{.metadata.resourceVersion}')\" && [ \"\$V\" = '$3' ] && "
}
rollback() { # release, namespace, cluster, Secret, its version
  echo "$(unchanged secret "$4" "$5" "$2" "$3")helm status $1 -n $2 --kube-context kind-$3 | grep -qx 'REVISION: 3' && helm rollback $1 3 -n $2 --kube-context kind-$3"
}
restore="$(rollback pipeshub-ai pipeshub-local pipeshub pipeshub-ai-secrets 41)"
restore_gone="$(rollback pipeshub-ai pipeshub-local pipeshub pipeshub-ai-secrets "")"
fresh="NAMESPACE=pipeshub-local RELEASE_NAME=pipeshub-ai FORCE_FRESH=1 ./deployment/helm/local-setup-kind-cluster.sh"

echo "== an interrupted first install with nothing to lose is cleaned up =="
for claims in "" Pending; do
  run pending-install absent "$claims"
  check "pending-install, claims '${claims:-none}': the namespace is deleted" 'deletes | grep -q "delete namespace pipeshub-local"'
  check "pending-install, claims '${claims:-none}': it installs" installs
done

echo "== a stuck release with data is never deleted =="
run pending-install present ""; stops "pending-install with the app Secret"
run pending-install absent Bound; stops "pending-install with a bound claim"
says "pending-install with a bound claim" "$restore_gone"
run pending-install absent $'Pending\nBound'; stops "pending-install with one bound claim"
run pending-install absent Lost; stops "pending-install with a lost claim"
for state in pending-install pending-upgrade pending-rollback uninstalling; do
  run "$state"; stops "$state"
  says "$state" "$restore"
  says "$state" "CLUSTER_NAME=pipeshub $fresh"
  # Helm's record can hold the only copy of the encryption key.
  check "$state: it never tells anyone to delete a record" '! grep -q "kubectl.*delete" "$TMP/out"'
  run "$state" absent ""; [[ "$state" == pending-install ]] || stops "$state with no Secret or claim"
done
TARGET=(CLUSTER_NAME=two NAMESPACE=other RELEASE_NAME=mine)
NAME=mine-pipeshub-ai-secrets run pending-upgrade; stops "another cluster and namespace"
says "another cluster and namespace" "$(rollback mine other two mine-pipeshub-ai-secrets 41)"
says "another cluster and namespace" "CLUSTER_NAME=two NAMESPACE=other RELEASE_NAME=mine FORCE_FRESH=1 ./deployment/helm/local-setup-kind-cluster.sh"

echo "== the Secret is found by the name the release uses =="
# The chart names it <release>-pipeshub-ai-secrets when the release name lacks "pipeshub-ai".
NAME=mine-pipeshub-ai-secrets run pending-install present ""; stops "a renamed release, first install interrupted"
NAME=mine-pipeshub-ai-secrets run deployed present Bound
check "a renamed release: its credentials are reused" 'grep -q "Reusing credentials from existing mine-pipeshub-ai-secrets" "$TMP/out"'
check "a renamed release: it installs" installs
NAME=mine-pipeshub-ai-secrets run none present Bound
check "a renamed release that is gone: its Secret is still found" 'grep -q "Reusing credentials from existing mine-pipeshub-ai-secrets" "$TMP/out"'
TARGET=()
MANIFEST=external NAME=my-own run pending-install present ""; stops "your own Secret, first install interrupted"
MANIFEST=external NAME=my-own run deployed present Bound
check "your own Secret: its credentials are reused" 'grep -q "Reusing credentials from existing my-own" "$TMP/out"'
for state in pending-install deployed; do
  MANIFEST=error run "$state" absent ""; stops "$state, the release's manifest cannot be read"
  MANIFEST=nokey run "$state" absent ""; stops "$state, the manifest names no Secret"
done

echo "== a rollback is offered only where it brings the right key =="
record=sh.helm.release.v1.pipeshub-ai.v3
forget() { echo "$(unchanged "$1" "$record" 77 pipeshub-local pipeshub)kubectl --context kind-pipeshub -n pipeshub-local delete $1 $record"; }
RECORDED=b3RoZXI= run pending-upgrade; stops "the interrupted revision has another key"
check "the interrupted revision has another key: no rollback" '! grep -q "helm rollback" "$TMP/out"'
says "the interrupted revision has another key" "$(forget secret)"
check "the interrupted revision has another key: it says to correct EXTRA_HELM_ARGS" 'grep -q "credentials out of EXTRA_HELM_ARGS" "$TMP/out"'
DRIVER=configmap RECORDED=b3RoZXI= run pending-upgrade; says "Helm keeps its records in ConfigMaps" "$(forget configmap)"
DRIVER=sql RECORDED=b3RoZXI= run pending-upgrade; stops "Helm keeps its records in SQL"
check "Helm keeps its records in SQL: no kubectl command, but the record's name" '! grep -q "kubectl.*delete" "$TMP/out" && grep -q "$record" "$TMP/out"'
RECORD_VERSION="" RECORDED=b3RoZXI= run pending-upgrade
check "the record is already gone: no command to delete one" '! grep -q "kubectl.*delete" "$TMP/out"'
for state in pending-upgrade failed; do
  RECORDED=b3RoZXI= run "$state" absent Bound; stops "$state, Secret gone, revisions disagree about the key"
  check "$state, Secret gone, revisions disagree about the key: no rollback" '! grep -q "helm rollback" "$TMP/out" && grep -q "from a backup" "$TMP/out"'
  HISTORY=3 run "$state" absent Bound
  check "$state, Secret gone, no earlier revision to compare: no rollback" '! grep -q "helm rollback" "$TMP/out"'
  HISTORY=error run "$state" absent Bound; stops "$state, Secret gone, the history cannot be read"
done

echo "== a printed command does nothing once the object has changed =="
# The printed line itself, against a cluster where the Secret is present (version 41) or gone, or cannot be read.
replay() { # secret state; runs the last run's rollback line with a helm that succeeds
  mkdir -p "$TMP/replay"; cp "$STUB/kubectl" "$TMP/replay/"
  printf '#!/usr/bin/env bash\n[ "$1" = status ] && echo "REVISION: 3"\n[ "$1" = rollback ] && echo ran >"$RAN"\nexit 0\n' >"$TMP/replay/helm"
  chmod +x "$TMP/replay/helm"; rm -f "$TMP/ran"; grep "helm rollback" "$TMP/out" >"$TMP/line"
  env PATH="$TMP/replay:/usr/bin:/bin" RAN="$TMP/ran" CALLS="$CALLS" FAKE_NAME=pipeshub-ai-secrets FAKE_FIELD=none \
    FAKE_FIELD_MODE=error FAKE_SECRET="$1" bash "$TMP/line" >/dev/null 2>&1
}
run pending-upgrade
replay present; check "the Secret is as it was: it rolls back" '[[ -f "$TMP/ran" ]]'
sed -i.bak "s/= '41'/= '40'/" "$TMP/out"; replay present; check "the Secret was edited: no rollback" '[[ ! -f "$TMP/ran" ]]'
run pending-upgrade absent Bound
replay absent; check "the Secret is still gone: it rolls back" '[[ -f "$TMP/ran" ]]'
replay present; check "the Secret was put back meanwhile: no rollback" '[[ ! -f "$TMP/ran" ]]'
replay error; check "the Secret cannot be read: no rollback" '[[ ! -f "$TMP/ran" ]]'

echo "== an override that would replace the key is refused =="
PLANNED=b3RoZXI= run deployed; stops "EXTRA_HELM_ARGS carries another key"
check "EXTRA_HELM_ARGS carries another key: it says so" 'grep -q "EXTRA_HELM_ARGS sets a key or password that differs" "$TMP/out"'
PLANNED=error run deployed; stops "Helm cannot render the upgrade"
MANIFEST=external NAME=my-own run pending-upgrade absent Bound; stops "your own Secret is gone, stuck release"
check "your own Secret is gone, stuck release: it says to create it again" 'grep -q "Secret my-own is not part of this release" "$TMP/out"'
MANIFEST=external NAME=my-own run deployed absent Bound; stops "your own Secret is gone"
check "your own Secret is gone: it says to create it again" 'grep -q "Secret my-own is not part of this release" "$TMP/out"'
check "your own Secret is gone: no rollback is offered" '! grep -q "helm rollback" "$TMP/out"'

echo "== a query that fails or cannot be read stops the script =="
run error absent ""; stops "helm status fails"
run garbled absent ""; stops "helm status without a STATUS line"
run norevision absent ""; stops "helm status without a REVISION line"
run pending-install error ""; stops "pending-install, Secret query fails"
run pending-install absent error; stops "pending-install, claim query fails"
# Carrying on here would write a new encryption key over the existing data.
run deployed error Bound; stops "deployed, Secret query fails"
run deployed absent error; stops "deployed, claim query fails"
for field in secret-key mongodb-password redis-password neo4j-password qdrant-api-key mongodb-passwords; do
  FIELD="$field" run deployed; stops "deployed, reading $field fails"
done
FIELD=secret-key FIELD_MODE=empty run deployed; stops "deployed, the Secret has no secret-key"
FIELD=mongodb-passwords FIELD_MODE=empty run deployed
check "deployed, no app-user password: it falls back and installs" installs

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
check "claims without the app Secret or a release: no rollback is offered" '! grep -q "helm rollback" "$TMP/out"'
run deployed absent Bound; stops "a release whose Secret is gone"
says "a release whose Secret is gone" "$restore_gone"

echo "== FORCE_FRESH=1 deletes =="
for state in deployed none; do
  FORCE_FRESH=1 run "$state"
  check "FORCE_FRESH=1 ($state): the namespace is deleted" 'deletes | grep -q "delete namespace pipeshub-local"'
  check "FORCE_FRESH=1 ($state): it installs" installs
done

passed="$(wc -l <"$PASS_FILE" | tr -d ' ')"; failed="$(wc -l <"$FAIL_FILE" | tr -d ' ')"
echo "kind_setup_data_test: ${passed} passed, ${failed} failed"
[[ "$failed" == 0 ]]

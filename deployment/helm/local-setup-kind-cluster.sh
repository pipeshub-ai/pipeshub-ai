#!/usr/bin/env bash
# Kind Kubernetes Cluster Setup for PipesHub-AI
# Usage: ./local-setup-kind-cluster.sh

set -euo pipefail

CLUSTER_NAME="${CLUSTER_NAME:-pipeshub}"
KUBECTL_CONTEXT="kind-${CLUSTER_NAME}"
RELEASE_NAME="${RELEASE_NAME:-pipeshub-ai}"
NAMESPACE="${NAMESPACE:-pipeshub-local}"
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
CHART_DIR="${SCRIPT_DIR}/pipeshub-ai"
# shellcheck source=scripts/wait-for-release.sh
source "${SCRIPT_DIR}/scripts/wait-for-release.sh"

# Customization knobs (all overridable from the environment):
#   APP_IMAGE      Full image ref to deploy. Defaults to pipeshubai/pipeshub-ai:slim, the
#                  ~1.3 GB smaller image (models download on first use). Use
#                  pipeshubai/pipeshub-ai:latest for the image with the model built in.
#   VALUES_FILE    Helm values file to layer on top of the chart defaults.
#                  Defaults to the bundled values-local.yaml preset. Set to an
#                  empty string to skip and supply all overrides via --set.
#   EXTRA_HELM_ARGS  Extra args appended to every `helm upgrade --install` call,
#                  e.g. EXTRA_HELM_ARGS="-f my-overrides.yaml --set image.tag=slim".
#                  Re-running against a release that already runs Kafka is refused (the preset now uses Redis, and
#                  queued Kafka events would be lost): keep Kafka with EXTRA_HELM_ARGS="--set messageBroker.type=kafka".
#   FORCE_FRESH      Set to 1 to delete the namespace (and PVCs) before install.
#                  Use when you need a clean slate; omit on re-runs to keep data.
#                  Without it the namespace is deleted only for an interrupted first install that left no app Secret
#                  and no bound volume claim; any other stuck release stops the script with the command to run.
APP_IMAGE="${APP_IMAGE:-pipeshubai/pipeshub-ai:slim}"
FORCE_FRESH="${FORCE_FRESH:-0}"
VALUES_FILE="${VALUES_FILE:-${CHART_DIR}/values-local.yaml}"
EXTRA_HELM_ARGS="${EXTRA_HELM_ARGS:-}"

APP_IMAGE_REPO="${APP_IMAGE%:*}"
APP_IMAGE_TAG="${APP_IMAGE##*:}"
if [[ "${APP_IMAGE_REPO}" == "${APP_IMAGE_TAG}" ]]; then
  # No tag in APP_IMAGE; default to "latest" so Helm has something to set.
  APP_IMAGE_TAG="latest"
fi

echo "Kind Kubernetes Setup for PipesHub-AI"
echo "======================================"
echo ""

if ! command -v kind >/dev/null 2>&1; then
  echo "Kind not found, installing..."
  if [[ "${OSTYPE}" == darwin* ]]; then
    if command -v brew >/dev/null 2>&1; then
      brew install kind
    else
      echo "Error: Homebrew required. Install from https://brew.sh"
      exit 1
    fi
  else
    curl -fsSLo ./kind https://kind.sigs.k8s.io/dl/v0.20.0/kind-linux-amd64
    echo "513a7213d6d3332dd9ef27c24dab35e5ef10a04fa27274fe1c14d8a246493ded  ./kind" | sha256sum -c - \
      || { rm -f ./kind; echo "Error: kind failed its pinned checksum; nothing was installed."; exit 1; }
    chmod +x ./kind
    sudo mv ./kind /usr/local/bin/kind
  fi
fi
echo "Kind: installed"

if ! command -v kubectl >/dev/null 2>&1; then
  echo "kubectl not found, installing..."
  if [[ "${OSTYPE}" == darwin* ]]; then
    if command -v brew >/dev/null 2>&1; then
      brew install kubectl
    else
      echo "Error: Homebrew required. Install from https://brew.sh"
      exit 1
    fi
  else
    curl -fsSLo kubectl https://dl.k8s.io/release/v1.28.0/bin/linux/amd64/kubectl
    echo "4717660fd1466ec72d59000bb1d9f5cdc91fac31d491043ca62b34398e0799ce  kubectl" | sha256sum -c - \
      || { rm -f kubectl; echo "Error: kubectl failed its pinned checksum; nothing was installed."; exit 1; }
    chmod +x kubectl
    sudo mv kubectl /usr/local/bin/
  fi
fi
echo "kubectl: installed"

if ! command -v helm >/dev/null 2>&1; then
  echo "Error: helm is required. Install from https://helm.sh/docs/intro/install/"
  exit 1
fi
echo "helm: installed"

if ! docker info >/dev/null 2>&1; then
  echo "Error: Docker is not running. Please start Docker first."
  exit 1
fi
echo "Docker: running"
echo ""

if kind get clusters | grep "^${CLUSTER_NAME}$" >/dev/null; then
  echo "Cluster '${CLUSTER_NAME}' already exists, reusing it."
else
  echo "Creating Kubernetes cluster..."
  kind create cluster --name "${CLUSTER_NAME}" --config - <<'EOF'
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
nodes:
- role: control-plane
- role: worker
- role: worker
kubeadmConfigPatches:
- |
  kind: InitConfiguration
  nodeRegistration:
    kubeletExtraArgs:
      node-labels: "ingress-ready=true"
EOF
  echo "Cluster created."
fi
echo ""

kubectl config use-context "${KUBECTL_CONTEXT}" >/dev/null

echo "Waiting for nodes..."
kubectl wait --for=condition=Ready nodes --all --timeout=180s
kubectl get nodes
echo ""

generate_hex() {
  local length="$1" hex
  if command -v openssl >/dev/null 2>&1; then
    hex="$(openssl rand -hex "$((length / 2))")" || hex=""
  else
    # tr never ends: head stops it, and under pipefail its SIGPIPE status would end this set -e script.
    hex="$( set +o pipefail; LC_ALL=C tr -dc 'a-f0-9' </dev/urandom | head -c "${length}" )" || hex=""
  fi
  # Without pipefail a tr that failed part-way looks like success, and Helm would store the short credential for good.
  if [[ "${#hex}" -ne "${length}" || "${hex}" == *[!0-9a-f]* ]]; then
    echo "Error: could not generate a ${length}-character random credential (got ${#hex} characters)." >&2
    return 1
  fi
  printf '%s\n' "${hex}"
}

read_k8s_secret() {
  local secret_name="$1" secret_key="$2"
  # macOS BSD base64 historically only accepted -D; modern macOS (Big Sur+)
  # also accepts -d like GNU coreutils. Pick the right flag at call time so
  # this works on both older Macs and Linux without spawning a probe.
  local b64_decode_flag="-d"
  [[ "${OSTYPE}" == darwin* ]] && b64_decode_flag="-D"
  # A missing Secret or entry is empty; a read that fails stops the script.
  local value
  value="$(query_cluster get secret "${secret_name}" --ignore-not-found -o "jsonpath={.data.${secret_key}}")" || return 1
  [[ -z "${value}" ]] || base64 "${b64_decode_flag}" <<<"${value}"
}

# The queries below decide what may be overwritten or deleted, so a query that fails stops the script: it is not
# the same answer as "nothing there".
query_cluster() {
  kubectl -n "${NAMESPACE}" "$@" || {
    echo "Error: 'kubectl -n ${NAMESPACE} $*' failed; nothing was changed. Check the cluster and run this again." >&2
    return 1
  }
}

# "<status> <revision>" of the release, empty when there is no such release.
release_status() {
  local output status revision
  if ! output="$(helm status "${RELEASE_NAME}" -n "${NAMESPACE}" 2>&1)"; then
    [[ "${output}" == *"release: not found"* ]] && return 0
    printf '%s\n' "${output}" >&2
    echo "Error: could not read the status of release ${RELEASE_NAME}; nothing was changed." >&2
    return 1
  fi
  status="$(printf '%s\n' "${output}" | awk -F': ' '/^STATUS:/{print $2}')"
  revision="$(printf '%s\n' "${output}" | awk -F': ' '/^REVISION:/{print $2}')"
  if [[ -z "${status}" || ! "${revision}" =~ ^[0-9]+$ ]]; then
    echo "Error: 'helm status ${RELEASE_NAME}' reported no status or revision; nothing was changed." >&2
    return 1
  fi
  printf '%s %s\n' "${status}" "${revision}"
}

release_manifest() { # [revision]
  local manifest
  if ! manifest="$(helm get manifest "${RELEASE_NAME}" -n "${NAMESPACE}" ${1:+--revision "$1"})" || [[ -z "${manifest}" ]]; then
    echo "Error: could not read the manifest of release ${RELEASE_NAME}; nothing was changed." >&2
    return 1
  fi
  printf '%s\n' "${manifest}"
}

# The Secret the app reads its key from, as the release names it: the chart derives the name from the release name, and
# secretManagement.existingSecrets replaces it with one of your own.
app_secret_name() { # manifest
  local name
# Only the chart's own SECRET_KEY variable or secret-key volume counts: extraEnv may read an entry of that name
  # from another Secret.
  name="$(awk '
    /^ *- / { item = ($2 == "name:") ? $3 : ""; gsub(/"/, "", item) }
    !found && ((item == "SECRET_KEY" && $1 == "name:") || (item == "secret-key" && $1 == "secretName:")) {
      n = $2; gsub(/"/, "", n); print n; found = 1 }' <<<"$1")"
  if [[ -z "${name}" ]]; then
    echo "Error: could not tell which Secret release ${RELEASE_NAME} reads its key from; nothing was changed." >&2
    return 1
  fi
  printf '%s\n' "${name}"
}

# One entry (base64) of the app Secret as the release records it; empty when the release does not manage that Secret.
recorded_entry() { # manifest, entry
  awk -v secret="${APP_SECRET_NAME}" -v entry="$2:" '
    /^---/ { kind = 0; named = 0 }
    /^kind: Secret$/ { kind = 1 }
    kind && /^  name: / { n = $2; gsub(/"/, "", n); named = (n == secret) }
    named && $1 == entry { v = $2; gsub(/"/, "", v); print v }' <<<"$1"
}

# Would applying the recorded revision again replace a credential that the stored data depends on?
recorded_credentials_differ() { # manifest
  local entry recorded live
  for entry in secret-key mongodb-password redis-password neo4j-password; do
    recorded="$(recorded_entry "$1" "${entry}")"
    live="$(query_cluster get secret "${APP_SECRET_NAME}" --ignore-not-found -o "jsonpath={.data.${entry}}")" || exit 1
    [[ -z "${recorded}" || -z "${live}" || "${recorded}" == "${live}" ]] || return 0
  done
  return 1
}

# Do all the revisions Helm still keeps record the same key? When the Secret is gone there is nothing to compare the
# latest one with, and it may be an upgrade that was given another key and stopped before using it.
recorded_key_is_certain() { # status, revision, manifest
  local key history revision manifest earlier=0
  key="$(recorded_entry "$3" secret-key)"
  history="$(helm history "${RELEASE_NAME}" -n "${NAMESPACE}" --max 256)" || {
    echo "Error: could not read the history of release ${RELEASE_NAME}; nothing was changed." >&2
    exit 1
  }
  for revision in $(awk '$1 ~ /^[0-9]+$/ { print $1 }' <<<"${history}"); do
    [[ "${revision}" != "$2" ]] || continue
    manifest="$(release_manifest "${revision}")" || exit 1
    [[ "$(recorded_entry "${manifest}" secret-key)" == "${key}" ]] || return 1
    earlier=1
  done
  [[ "$1" == deployed || "$2" == 1 || "${earlier}" == 1 ]]
}

# resourceVersion of an object, empty when it does not exist. It changes with every write to the object.
object_version() { # kind, name
  query_cluster get "$1" "$2" --ignore-not-found -o 'jsonpath={.metadata.resourceVersion}'
}

# The commands below are copied and run later, so they name the cluster, namespace and release themselves, and first
# check that the object the advice was based on has not changed since. A check that fails to run stops them too.
print_unchanged_check() { # kind, name, resourceVersion (empty: it must still be missing)
  printf "  V=\"\$(kubectl --context %q -n %q get %s %q --ignore-not-found -o jsonpath='{.metadata.resourceVersion}')\" && [ \"\$V\" = '%s' ] && " \
    "${KUBECTL_CONTEXT}" "${NAMESPACE}" "$1" "$2" "$3"
}

print_restore_command() { # revision, resourceVersion of the app Secret
  # Rolling back to the revision that was interrupted applies its own manifest again. Helm then deletes nothing, because
  # it only removes what the target lacks, and it creates what is missing, the app Secret with its original key included.
  # That holds only while it is still the latest revision, so the command checks that too.
  print_unchanged_check secret "${APP_SECRET_NAME}" "$2"
  printf "helm status %q -n %q --kube-context %q | grep -qx 'REVISION: %s' && helm rollback %q %s -n %q --kube-context %q\n" \
    "${RELEASE_NAME}" "${NAMESPACE}" "${KUBECTL_CONTEXT}" "$1" \
    "${RELEASE_NAME}" "$1" "${NAMESPACE}" "${KUBECTL_CONTEXT}"
}

# Removes Helm's record of the interrupted revision only, and only the record that was looked at.
print_forget_command() { # revision
  local kind record="sh.helm.release.v1.${RELEASE_NAME}.v$1" version
  case "${HELM_DRIVER:-secret}" in
    secret|secrets) kind=secret ;;
    configmap|configmaps) kind=configmap ;;
    *)
      echo "  Helm does not keep its records in this cluster (HELM_DRIVER=${HELM_DRIVER}). Where it does, remove the record"
      echo "  ${record} of namespace ${NAMESPACE}, and no other. With HELM_DRIVER=sql that is one row of releases_v1."
      return 0 ;;
  esac
  version="$(object_version "${kind}" "${record}")" || exit 1
  if [[ -z "${version}" ]]; then
    echo "  (none: ${kind} ${record} is already gone)"
    return 0
  fi
  print_unchanged_check "${kind}" "${record}" "${version}"
  printf 'kubectl --context %q -n %q delete %s %q\n' "${KUBECTL_CONTEXT}" "${NAMESPACE}" "${kind}" "${record}"
}

print_recreate_secret() {
  echo "Secret ${APP_SECRET_NAME} is not part of this release, so Helm cannot put it back. Create it again from where you"
  echo "keep it, with the original secret-key: a new key cannot read the stored data."
}

print_uncertain_key() {
  echo "Secret ${APP_SECRET_NAME} is gone, and nothing shows that the key Helm recorded last is the one the stored data was"
  echo "written with. Put the Secret back from a backup, with the original secret-key."
}

print_fresh_command() {
  printf '  CLUSTER_NAME=%q NAMESPACE=%q RELEASE_NAME=%q FORCE_FRESH=1 ./deployment/helm/local-setup-kind-cluster.sh\n' \
    "${CLUSTER_NAME}" "${NAMESPACE}" "${RELEASE_NAME}"
}

stop_for_stuck_release() { # status, revision, manifest, app Secret (empty when it is gone)
  local version
  # Read before the comparison: a change made after it must stop the printed command.
  version="$(object_version secret "${APP_SECRET_NAME}")" || exit 1
  echo "Error: Helm release ${RELEASE_NAME} is in status '$1' and the namespace holds data; nothing was deleted."
  if [[ -z "$4" && -z "$(recorded_entry "$3" secret-key)" ]]; then
    print_recreate_secret
  elif [[ -z "$4" ]] && ! recorded_key_is_certain "$1" "$2" "$3"; then
    print_uncertain_key
  elif [[ -n "$4" ]] && recorded_credentials_differ "$3"; then
    echo "The interrupted revision was given other credentials than Secret ${APP_SECRET_NAME} holds. The Secret has the ones"
    echo "the stored data was written with, so do not roll back to that revision: keep a copy of the Secret, take the other"
    echo "credentials out of EXTRA_HELM_ARGS, make sure no other helm command is still working on this release, and remove"
    echo "only Helm's record of the interrupted revision:"
    print_forget_command "$2"
  else
    echo "Make sure no other helm command is still working on this release, then run:"
    print_restore_command "$2" "${version}"
  fi
  echo "and run this script again."
  echo "To delete the data and start over instead:"
  print_fresh_command
  exit 1
}

reset_namespace_for_fresh_install() {
  echo "Resetting namespace '${NAMESPACE}' to clear stale PVC state..."
  helm uninstall "${RELEASE_NAME}" -n "${NAMESPACE}" >/dev/null 2>&1 || true
  kubectl delete secret -n "${NAMESPACE}" -l "owner=helm,name=${RELEASE_NAME}" >/dev/null 2>&1 || true
  kubectl delete namespace "${NAMESPACE}" --ignore-not-found --wait=true --timeout=600s >/dev/null 2>&1 || true
  for _ in {1..60}; do
    if ! kubectl get namespace "${NAMESPACE}" >/dev/null 2>&1; then
      break
    fi
    sleep 2
  done
  kubectl create namespace "${NAMESPACE}" >/dev/null 2>&1 || true
}

echo "Building chart dependencies..."
helm dependency build "${CHART_DIR}"
echo ""

IMAGE_PULL_POLICY="IfNotPresent"
echo "App image: ${APP_IMAGE}"
echo "Ensuring app image is available locally..."
if ! docker image inspect "${APP_IMAGE}" >/dev/null 2>&1; then
  docker pull "${APP_IMAGE}"
fi
echo "Loading app image into kind nodes..."
# kind load uses `docker save -o $TMPDIR/images.tar`. On hosts where /tmp is tmpfs
# (most systemd distros default to ~half of RAM), a large image can exceed that
# budget and fail with "disk quota exceeded". Point TMPDIR at disk-backed storage.
KIND_LOAD_TMPDIR="${HOME}/.cache/pipeshub-kind"
mkdir -p "${KIND_LOAD_TMPDIR}"
set +e
TMPDIR="${KIND_LOAD_TMPDIR}" kind load docker-image "${APP_IMAGE}" --name "${CLUSTER_NAME}"
KIND_LOAD_RC=$?
set -e
if [[ "${KIND_LOAD_RC}" -ne 0 ]]; then
  echo "Warning: failed to preload image into kind nodes (exit ${KIND_LOAD_RC})."
  echo "Falling back to pulling image directly from registry in cluster."
  IMAGE_PULL_POLICY="Always"
fi
rm -rf "${KIND_LOAD_TMPDIR}" || true
echo ""

kubectl get namespace "${NAMESPACE}" >/dev/null 2>&1 || kubectl create namespace "${NAMESPACE}" >/dev/null

if [[ "${FORCE_FRESH}" == "1" ]]; then
  echo "FORCE_FRESH=1: wiping namespace before install..."
  reset_namespace_for_fresh_install
fi

RELEASE_STATE="$(release_status)"
read -r EXISTING_STATUS EXISTING_REVISION <<<"${RELEASE_STATE}"
MANIFEST=""
if [[ -n "${EXISTING_STATUS}" ]]; then
  MANIFEST="$(release_manifest)"
  APP_SECRET_NAME="$(app_secret_name "${MANIFEST}")"
elif [[ "${RELEASE_NAME}" == *pipeshub-ai* ]]; then
  APP_SECRET_NAME="${RELEASE_NAME}-secrets" # the chart's own naming, see pipeshub-ai.fullname
else
  APP_SECRET_NAME="${RELEASE_NAME}-pipeshub-ai-secrets"
fi
if [[ "${EXISTING_STATUS}" == pending-* || "${EXISTING_STATUS}" == uninstalling ]]; then
  APP_SECRET="$(query_cluster get secret "${APP_SECRET_NAME}" --ignore-not-found -o name)"
  CLAIM_PHASES="$(query_cluster get pvc -o jsonpath='{range .items[*]}{.status.phase}{"\n"}{end}')"
  # A claim that is not Pending has, or had, a volume behind it.
  if [[ "${EXISTING_STATUS}" == pending-install && -z "${APP_SECRET}" ]] \
    && ! grep -qvE '^(Pending)?$' <<<"${CLAIM_PHASES}"; then
    echo "Found an interrupted first install with no data, cleaning it up..."
    reset_namespace_for_fresh_install
  else
    stop_for_stuck_release "${EXISTING_STATUS}" "${EXISTING_REVISION}" "${MANIFEST}" "${APP_SECRET}"
  fi
fi

REUSE_SECRETS=0
APP_SECRET=""
CLAIMS=""
if [[ "${FORCE_FRESH}" != "1" ]]; then
  APP_SECRET="$(query_cluster get secret "${APP_SECRET_NAME}" --ignore-not-found -o name)"
  [[ -n "${APP_SECRET}" ]] || CLAIMS="$(query_cluster get pvc -o name)"
fi
if [[ -n "${APP_SECRET}" ]]; then
  REUSE_SECRETS=1
  echo "Reusing credentials from existing ${APP_SECRET_NAME} (matches PVC-initialized passwords)."
  SECRET_KEY="$(read_k8s_secret "${APP_SECRET_NAME}" secret-key)"
  if [[ -z "${SECRET_KEY}" ]]; then
    echo "Error: Secret ${APP_SECRET_NAME} has no secret-key; nothing was changed. A new key could not read the stored data."
    exit 1
  fi
  MONGO_ROOT_PASSWORD="$(read_k8s_secret "${APP_SECRET_NAME}" mongodb-password)"
  REDIS_PASSWORD="$(read_k8s_secret "${APP_SECRET_NAME}" redis-password)"
  NEO4J_PASSWORD="$(read_k8s_secret "${APP_SECRET_NAME}" neo4j-password)"
  QDRANT_API_KEY="$(read_k8s_secret "${APP_SECRET_NAME}" qdrant-api-key)"
  # Recover the MongoDB app-user password from the Bitnami sub-chart secret.
  # With a single user (the only configuration we install) the comma-separated
  # `mongodb-passwords` blob is exactly that one password. Avoids depending on
  # python3 / jq for parsing `helm get values` output.
  MONGO_APP_PASSWORD="$(read_k8s_secret "${RELEASE_NAME}-mongodb" mongodb-passwords)"
  if [[ -z "${MONGO_APP_PASSWORD}" ]]; then
    echo "Warning: could not recover MongoDB app-user password from previous install."
    echo "         Falling back to the root password for mongodb.auth.passwords[0]."
    echo "         If MongoDB rejects app-user auth after upgrade, re-run with:"
    print_fresh_command
    MONGO_APP_PASSWORD="${MONGO_ROOT_PASSWORD}"
  fi
elif grep -qE 'mongodb|neo4j|redis' <<<"${CLAIMS}"; then
  echo "Error: MongoDB/Neo4j/Redis PVCs exist but ${APP_SECRET_NAME} is missing."
  echo "Reinstalling with new passwords will cause authentication failures."
  if [[ -n "${EXISTING_STATUS}" && -z "$(recorded_entry "${MANIFEST}" secret-key)" ]]; then
    print_recreate_secret
  elif [[ -n "${EXISTING_STATUS}" ]] && ! recorded_key_is_certain "${EXISTING_STATUS}" "${EXISTING_REVISION}" "${MANIFEST}"; then
    print_uncertain_key
  elif [[ -n "${EXISTING_STATUS}" ]]; then
    echo "Helm still holds the Secret in its record of the release. To put it back, run this and then this script again:"
    print_restore_command "${EXISTING_REVISION}" ""
  fi
  echo "To delete the data and start over instead:"
  print_fresh_command
  exit 1
fi

if [[ "${REUSE_SECRETS}" != "1" ]]; then
  SECRET_KEY="$(generate_hex 64)"
  MONGO_ROOT_PASSWORD="$(generate_hex 24)"
  MONGO_APP_PASSWORD="$(generate_hex 24)"
  REDIS_PASSWORD="$(generate_hex 24)"
  NEO4J_PASSWORD="$(generate_hex 24)"
fi

# Releases created before the chart required a key hold the shared default,
# which the chart now refuses. Qdrant data is not bound to the key, so rotate.
case "${QDRANT_API_KEY:-}" in
  ""|api_key|qdrant|your_qdrant_api_key|your_qdrant_secret_api_key)
    QDRANT_API_KEY="$(generate_hex 64)"
    ;;
esac

for _required in SECRET_KEY MONGO_ROOT_PASSWORD MONGO_APP_PASSWORD REDIS_PASSWORD NEO4J_PASSWORD QDRANT_API_KEY; do
  if [[ -z "${!_required}" ]]; then
    echo "Error: failed to resolve ${_required}; nothing was changed. If Secret ${APP_SECRET_NAME} is your own, it has no such"
    echo "entry and this script cannot upgrade the release: run 'helm upgrade' with your own values instead."
    exit 1
  fi
done

HELM_BASE_ARGS=(
  --namespace "${NAMESPACE}"
  --create-namespace
)

# Layer the local preset (or whatever VALUES_FILE points at) first so any
# subsequent --set overrides win.
if [[ -n "${VALUES_FILE}" ]]; then
  if [[ ! -f "${VALUES_FILE}" ]]; then
    echo "Error: VALUES_FILE='${VALUES_FILE}' does not exist."
    exit 1
  fi
  echo "Using Helm values file: ${VALUES_FILE}"
  HELM_BASE_ARGS+=( -f "${VALUES_FILE}" )
fi

HELM_BASE_ARGS+=(
  # Image (resolved from APP_IMAGE env var; both halves overridden so a custom
  # registry/repo works just as well).
  --set image.repository="${APP_IMAGE_REPO}"
  --set image.tag="${APP_IMAGE_TAG}"
  --set image.pullPolicy="${IMAGE_PULL_POLICY}"
  # Secrets generated above (kept out of the preset for security).
  --set secretKey="${SECRET_KEY}"
  --set mongodb.auth.rootPassword="${MONGO_ROOT_PASSWORD}"
  --set "mongodb.auth.usernames[0]=pipeshub"
  --set "mongodb.auth.passwords[0]=${MONGO_APP_PASSWORD}"
  --set "mongodb.auth.databases[0]=pipeshub"
  --set redis.auth.password="${REDIS_PASSWORD}"
  --set neo4j.auth.password="${NEO4J_PASSWORD}"
  --set qdrant.apiKey="${QDRANT_API_KEY}"
)

# Allow callers to inject extra --set / -f overrides without editing the script.
if [[ -n "${EXTRA_HELM_ARGS}" ]]; then
  # shellcheck disable=SC2206
  EXTRA_ARGS_ARR=( ${EXTRA_HELM_ARGS} )
  HELM_BASE_ARGS+=( "${EXTRA_ARGS_ARR[@]}" )
fi

# EXTRA_HELM_ARGS comes last and wins, so it can carry another key or password than the stored data was written with.
# Ask Helm what it would apply, and compare that with the Secret.
if [[ "${REUSE_SECRETS}" == "1" ]]; then
  PLANNED="$(helm upgrade --install "${RELEASE_NAME}" "${CHART_DIR}" "${HELM_BASE_ARGS[@]}" --set replicaCount=0 --dry-run=server)" || {
    echo "Error: Helm could not render this upgrade; nothing was changed."
    exit 1
  }
  if recorded_credentials_differ "${PLANNED}"; then
    echo "Error: EXTRA_HELM_ARGS sets a key or password that differs from Secret ${APP_SECRET_NAME}; nothing was changed."
    echo "The stored data was written with the ones in the Secret. Take the others out of EXTRA_HELM_ARGS and run this again."
    exit 1
  fi
fi

echo "Deploying infrastructure first (app replicas = 0)..."
helm upgrade --install "${RELEASE_NAME}" "${CHART_DIR}" \
  --timeout 30m \
  "${HELM_BASE_ARGS[@]}" \
  --set replicaCount=0

echo "Waiting for infrastructure services to become ready..."
wait_for_release_infra "${RELEASE_NAME}" "${NAMESPACE}" 15m

echo "Infrastructure is ready. Deploying app (replicas = 1)..."
kubectl delete pod -n "${NAMESPACE}" -l "app.kubernetes.io/instance=${RELEASE_NAME},app.kubernetes.io/component=main" --ignore-not-found >/dev/null 2>&1 || true

echo "Waiting 45s for dependency stabilization..."
sleep 45

for attempt in 1 2 3; do
  helm upgrade --install "${RELEASE_NAME}" "${CHART_DIR}" \
    --timeout 35m \
    "${HELM_BASE_ARGS[@]}" \
    --set replicaCount=1

  if kubectl rollout status deployment/"${RELEASE_NAME}" -n "${NAMESPACE}" --timeout=20m; then
    break
  fi

  if [[ "${attempt}" -eq 3 ]]; then
    echo "Error: app deployment failed after retries."
    echo "Recent app pod logs:"
    kubectl logs -n "${NAMESPACE}" -l "app.kubernetes.io/instance=${RELEASE_NAME},app.kubernetes.io/component=main" --tail=120 || true
    exit 1
  fi

  echo "App deployment attempt ${attempt} failed. Restarting app pod and retrying in 30 seconds..."
  kubectl rollout restart deployment/"${RELEASE_NAME}" -n "${NAMESPACE}" >/dev/null 2>&1 || true
  sleep 30
done

echo ""
echo "Helm deploy complete."
echo ""

echo "Verifying pod readiness..."
kubectl wait --namespace "${NAMESPACE}" --for=condition=Ready pods \
  -l "app.kubernetes.io/instance=${RELEASE_NAME}" --timeout=1200s
echo "All release pods are Ready."
echo ""

echo "Deployment Status"
echo "================="
echo ""
echo "Pods:"
kubectl get pods -n "${NAMESPACE}" -l "app.kubernetes.io/instance=${RELEASE_NAME}"
echo ""
echo "Services:"
kubectl get svc -n "${NAMESPACE}" -l "app.kubernetes.io/instance=${RELEASE_NAME}"
echo ""

if command -v curl >/dev/null 2>&1; then
  echo "Running API health check..."
  kubectl port-forward -n "${NAMESPACE}" "svc/${RELEASE_NAME}" 3001:3001 >/tmp/pipeshub-port-forward.log 2>&1 &
  PORT_FORWARD_PID=$!
  sleep 5
  if curl -fsS http://127.0.0.1:3001/api/v1/health >/dev/null; then
    echo "Health endpoint is responding: /api/v1/health"
  else
    echo "Warning: health endpoint did not respond yet."
    echo "Try again with: kubectl port-forward -n ${NAMESPACE} svc/${RELEASE_NAME} 3001:3001"
  fi
  kill "${PORT_FORWARD_PID}" >/dev/null 2>&1 || true
  wait "${PORT_FORWARD_PID}" 2>/dev/null || true
  echo ""
fi

echo "Setup Complete"
echo "=============="
echo ""
echo "Access the application:"
echo "  kubectl port-forward -n ${NAMESPACE} svc/${RELEASE_NAME} 3001:3001"
echo "  Open http://localhost:3001"
echo ""
echo "Connector OAuth (only when setting up integrations):"
echo "  kubectl port-forward -n ${NAMESPACE} svc/${RELEASE_NAME} 3001:3001 8088:8088"
echo ""
echo "Re-run without wiping data: ./deployment/helm/local-setup-kind-cluster.sh"
echo "Full reset (deletes PVCs):  FORCE_FRESH=1 ./deployment/helm/local-setup-kind-cluster.sh"
echo ""
echo "View logs:"
echo "  kubectl logs -n ${NAMESPACE} -l app.kubernetes.io/instance=${RELEASE_NAME} -f"
echo ""
echo "Delete release:"
echo "  helm uninstall ${RELEASE_NAME} -n ${NAMESPACE}"
echo "Delete cluster:"
echo "  kind delete cluster --name ${CLUSTER_NAME}"

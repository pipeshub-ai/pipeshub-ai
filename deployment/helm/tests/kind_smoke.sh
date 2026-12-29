#!/usr/bin/env bash
# ==============================================================================
# Install the chart into a throwaway kind cluster and check the app comes up.
# ==============================================================================
# check_chart.sh proves the manifests are well formed. This proves they run:
# the published image starts against the databases the chart deploys, every
# core service reports healthy, and the UI loads.
#
# Unlike local-setup-kind-cluster.sh (the interactive developer setup), this
# uses a single node and lets it pull the image itself, so the ~9 GB app image
# exists once rather than once per node, which is what fits a CI runner. It
# fails instead of warning, and always deletes its cluster.
#
#   bash deployment/helm/tests/kind_smoke.sh
#   SMOKE_VARIANT=arangodb-redis bash deployment/helm/tests/kind_smoke.sh
#
# Optional env:
#   SMOKE_VARIANT   neo4j-kafka (default) | arangodb-redis | eks
#                   eks uses values-eks.yaml on a 3-worker cluster, scaled down
#                   arangodb-redis and eks run the code sandbox on the DinD
#                   sidecar and check it (a run, the proxy policy, the
#                   sidecar's usage route)
#   SMOKE_REQUIRE_USAGE=1  fail when docker-proxy does not serve
#                   /_pipeshub/usage (an image older than the route skips it)

#   APP_IMAGE       image to install (default pipeshubai/pipeshub-ai:slim). One that exists in the local Docker
#                   store (docker image inspect succeeds, e.g. built from this tree) is loaded into the cluster with
#                   kind load and installed with pullPolicy IfNotPresent, so nothing is pulled
#   SMOKE_HARDENED  1 installs the hardened profile (default 0: the chart's default profile)
#   KIND_CLUSTER    cluster name (default pipeshub-helm-smoke-<pid>)
#   SMOKE_PORT      local port for the port-forward (default 13001)
#   HELM_TIMEOUT    how long helm waits for every pod to be Ready (default 30m)
#   SMOKE_ROLLOUT   1 runs the rolling-update availability step on any variant; it runs by default on eks (the
#                   variant with several nodes), where the app is scaled to two replicas and upgraded
#   SMOKE_KEEP=1    leave the cluster running
#   SMOKE_DIAG      directory to write pod state and logs to on failure
# ==============================================================================
set -euo pipefail

CHART="$(cd "$(dirname "${BASH_SOURCE[0]}")/../pipeshub-ai" && pwd)"
VARIANT="${SMOKE_VARIANT:-neo4j-kafka}"
APP_IMAGE="${APP_IMAGE:-pipeshubai/pipeshub-ai:slim}"
# The hardened profile runs the app on a read-only root, which only an image built from this tree supports; the
# published image is the last release's, so CI installs the chart's default profile, as a new install gets.
HARDENED="${SMOKE_HARDENED:-0}"
HARDENED_VALUE="$([[ "$HARDENED" == 1 ]] && echo true || echo false)"
CLUSTER="${KIND_CLUSTER:-pipeshub-helm-smoke-$$}"
PORT="${SMOKE_PORT:-13001}"
HELM_TIMEOUT="${HELM_TIMEOUT:-30m}"
DIAG="${SMOKE_DIAG:-}"
NAMESPACE="pipeshub-smoke"
# Matches the chart name, so the app Service is simply "pipeshub-ai".
RELEASE="pipeshub-ai"
LOG_PREFIX="kind_smoke"

die() { echo "${LOG_PREFIX}: $*" >&2; exit 1; }

[[ "$HARDENED" == 0 || "$HARDENED" == 1 ]] || die "SMOKE_HARDENED must be 0 or 1 (got ${HARDENED})"

for tool in kind kubectl helm docker curl python3 openssl; do
  command -v "$tool" >/dev/null 2>&1 || die "$tool is required"
done
docker info >/dev/null 2>&1 || die "docker daemon is not running"

VALUES_FILE="$CHART/values-local.yaml"
KIND_NODES=1
case "$VARIANT" in
  neo4j-kafka)
    # The local preset's broker is Redis; this leg keeps Kafka under test.
    VARIANT_ARGS=(--set messageBroker.type=kafka)
    ;;
  arangodb-redis)
    # Also the code sandbox on a small DinD sidecar (requests = limits).
    VARIANT_ARGS=(
      --set neo4j.enabled=false
      --set arango.enabled=true
      --set "arango.auth.rootPassword=$(openssl rand -hex 12)"
      --set messageBroker.type=redis
      --set config.sandboxMode=docker
      --set config.sandboxAllowLocal=false
      --set sandbox.dind.enabled=true
      --set sandbox.dind.resources.requests.cpu=1
      --set sandbox.dind.resources.requests.memory=1Gi
      --set sandbox.dind.resources.limits.cpu=1
      --set sandbox.dind.resources.limits.memory=1Gi
      --set sandbox.dind.storage.sizeLimit=8Gi
    )
    ;;
  eks)
    VARIANT_ARGS=(-f "$CHART/../tests/values-eks-kind.yaml")
    # The default profile runs the DinD sidecar in the app pod, which a first install must ask for.
    if [[ "$HARDENED" == 0 ]]; then VARIANT_ARGS+=(--set config.sandboxMode=docker); fi
    VALUES_FILE="$CHART/values-eks.yaml"
    KIND_NODES=3
    ;;
  *)
    die "SMOKE_VARIANT must be neo4j-kafka, arangodb-redis, or eks (got ${VARIANT})"
    ;;
esac

# The rollout step needs two schedulable nodes (the control-plane is tainted) and two app pods that fit them.
ROLLOUT_SCALE_ARGS=(
  --set replicaCount=2 --set persistence.enabled=false
  --set resources.requests.cpu=200m --set sandbox.dind.resources.requests.cpu=100m
  # The chart rolls surge first (pipeshub-ai.appRollout), so a third app pod runs during the rollout. The runner has 16 GB:
  # each app container is held to 4Gi (values-local.yaml allows 6Gi). A starting app passes 3Gi for a moment and was killed
  # there; three pods at their peak together with the stores used 10.4 GB.
  --set resources.requests.memory=512Mi --set resources.limits.memory=4Gi
)
if [[ "${SMOKE_ROLLOUT:-}" == "1" && "$KIND_NODES" -lt 2 ]]; then KIND_NODES=2; fi

WORK="$(mktemp -d "${TMPDIR:-/tmp}/pipeshub-kind-smoke.XXXXXX")"
PF_PID=""
BG_PIDS=()   # the rollout step's sampler and monitor: stopped and reaped on any exit, before WORK (their stop file) is removed

dump_failure() {
  echo "----- pods -----" >&2
  kubectl get pods -n "$NAMESPACE" -o wide >&2 || true
  echo "----- app logs (tail 120) -----" >&2
  kubectl logs -n "$NAMESPACE" "svc/${RELEASE}" -c pipeshub-ai --tail 120 >&2 || true
  if [[ -n "$DIAG" ]]; then
    mkdir -p "$DIAG"
    kubectl get pods,svc,pvc,events -n "$NAMESPACE" -o wide >"$DIAG/state.txt" 2>&1 || true
    kubectl describe pods -n "$NAMESPACE" >"$DIAG/describe-pods.txt" 2>&1 || true
    for pod in $(kubectl get pods -n "$NAMESPACE" -o name 2>/dev/null); do
      kubectl logs -n "$NAMESPACE" "$pod" --all-containers --previous >"$DIAG/${pod#pod/}.previous.log" 2>/dev/null || true
      kubectl logs -n "$NAMESPACE" "$pod" --all-containers >"$DIAG/${pod#pod/}.log" 2>&1 || true
    done
    if [[ -f "$WORK/health.json" ]]; then cp "$WORK/health.json" "$DIAG/" || true; fi
  fi
}

cleanup() {
  local ec=$?
  if [[ -n "$PF_PID" ]]; then kill "$PF_PID" >/dev/null 2>&1 || true; fi
  local pid
  for pid in ${BG_PIDS[@]+"${BG_PIDS[@]}"}; do kill "$pid" >/dev/null 2>&1 || true; wait "$pid" 2>/dev/null || true; done
  if [[ "$ec" -ne 0 ]]; then
    dump_failure || true
  fi
  if [[ "${SMOKE_KEEP:-}" == "1" ]]; then
    echo "${LOG_PREFIX}: SMOKE_KEEP=1, cluster ${CLUSTER} left running"
  else
    kind delete cluster --name "$CLUSTER" >/dev/null 2>&1 || true
  fi
  rm -rf "$WORK"
  exit "$ec"
}
trap cleanup EXIT

echo "${LOG_PREFIX}: variant=${VARIANT} image=${APP_IMAGE} hardened=${HARDENED_VALUE} cluster=${CLUSTER}"

if [[ "$KIND_NODES" -gt 1 ]]; then
  {
    echo "kind: Cluster"
    echo "apiVersion: kind.x-k8s.io/v1alpha4"
    echo "nodes:"
    echo "- role: control-plane"
    for ((n = 0; n < KIND_NODES; n++)); do echo "- role: worker"; done
  } >"$WORK/kind.yaml"
  kind create cluster --name "$CLUSTER" --config "$WORK/kind.yaml" --wait 180s
else
  kind create cluster --name "$CLUSTER" --wait 180s
fi
kubectl config use-context "kind-${CLUSTER}" >/dev/null

# An image built from this tree is in the local store and in no registry: the cluster cannot pull it, so it is loaded.
# One that is only published is left to the node to pull.
IMAGE_ARGS=()
if docker image inspect "$APP_IMAGE" >/dev/null 2>&1; then
  echo "${LOG_PREFIX}: loading the local image ${APP_IMAGE} into the cluster"
  kind load docker-image "$APP_IMAGE" --name "$CLUSTER"
  IMAGE_ARGS=(--set image.pullPolicy=IfNotPresent)
fi

helm dependency build "$CHART" >/dev/null

# What the image can run (its ai.pipeshub.capabilities label), so the chart renders what that image supports: the
# published image is the last release's, which may be older than the label ("none"). From a local copy, else from the
# registry's config without pulling; unreadable leaves the chart's default (this release's image).
image_capabilities() {
  local out
  if out="$(docker image inspect "$APP_IMAGE" --format '{{ index .Config.Labels "ai.pipeshub.capabilities" }}' 2>/dev/null)"; then
    [[ -z "$out" || "$out" == "<no value>" ]] && out=none
    printf '%s' "$out"
    return 0
  fi
  if out="$(docker buildx imagetools inspect "$APP_IMAGE" --format '{{ json .Image }}' 2>/dev/null)" && [[ -n "$out" ]]; then
    out="$(printf '%s' "$out" | grep -oE '"ai\.pipeshub\.capabilities": *"[^"]*"' | sed -n 1p | sed -E 's/.*: *"([^"]*)"/\1/')"
    printf '%s' "${out:-none}"
  fi
}
CAPABILITIES="$(image_capabilities || true)"
CAPABILITY_ARGS=()
if [[ -n "$CAPABILITIES" ]]; then
  CAPABILITY_ARGS=(--set-string "image.capabilities=${CAPABILITIES//,/\\,}")
  echo "${LOG_PREFIX}: image capabilities: ${CAPABILITIES}"
fi
# Every image with the label serves /_pipeshub/usage; without this a refused call would pass as an old image.
if [[ -n "$CAPABILITIES" && "$CAPABILITIES" != none ]]; then SMOKE_REQUIRE_USAGE="${SMOKE_REQUIRE_USAGE:-1}"; fi

# values-local.yaml is the preset the README gives for kind. The overrides only
# supply secrets and trim CPU requests so every pod schedules on one 4-CPU node.
echo "${LOG_PREFIX}: installing (helm waits up to ${HELM_TIMEOUT} for every pod to be Ready)"
if ! helm install "$RELEASE" "$CHART" \
  --namespace "$NAMESPACE" --create-namespace \
  -f "$VALUES_FILE" \
  --set hardened="$HARDENED_VALUE" \
  --set podDisruptionBudget.enabled=true \
  --set image.repository="${APP_IMAGE%:*}" \
  --set image.tag="${APP_IMAGE##*:}" \
  --set secretKey="$(openssl rand -hex 32)" \
  --set mongodb.auth.rootPassword="$(openssl rand -hex 12)" \
  --set 'mongodb.auth.usernames[0]=pipeshub' \
  --set "mongodb.auth.passwords[0]=$(openssl rand -hex 12)" \
  --set 'mongodb.auth.databases[0]=pipeshub' \
  --set redis.auth.password="$(openssl rand -hex 12)" \
  --set neo4j.auth.password="$(openssl rand -hex 12)" \
  --set qdrant.apiKey="$(openssl rand -hex 32)" \
  --set neo4j.resources.requests.cpu=250m \
  --set qdrant.resources.requests.cpu=250m \
  --set arango.resources.requests.cpu=250m \
  ${VARIANT_ARGS[@]+"${VARIANT_ARGS[@]}"} \
  ${CAPABILITY_ARGS[@]+"${CAPABILITY_ARGS[@]}"} \
  ${IMAGE_ARGS[@]+"${IMAGE_ARGS[@]}"} \
  --wait --timeout "$HELM_TIMEOUT"; then
  die "helm install did not become Ready within ${HELM_TIMEOUT}"
fi

kubectl get pods -n "$NAMESPACE"

# A few restarts are normal while the databases come up; a pod that is still
# restarting after helm reported Ready is not.
RESTARTS_BEFORE="$(kubectl get pods -n "$NAMESPACE" -l app.kubernetes.io/component=main \
  -o jsonpath='{range .items[*]}{.status.containerStatuses[0].restartCount}{"\n"}{end}' | sed -n 1p)"

kubectl port-forward -n "$NAMESPACE" "svc/${RELEASE}" "${PORT}:3001" >"$WORK/port-forward.log" 2>&1 &
PF_PID=$!

# Readiness only checks the Node API; the Python services report through
# /health/services and can lag behind it on a cold start.
HEALTH_URL="http://127.0.0.1:${PORT}/api/v1/health/services"
deadline=$((SECONDS + 600))
healthy=0
while (( SECONDS < deadline )); do
  if curl --connect-timeout 5 --max-time 30 -sf "$HEALTH_URL" -o "$WORK/health.json" \
    && python3 - "$WORK/health.json" <<'PY'
import json, sys
services = (json.load(open(sys.argv[1], encoding="utf-8")).get("services") or {})
required = ("query", "connector", "indexing", "docling")
missing = [f"{k}={services.get(k)!r}" for k in required if services.get(k) != "healthy"]
if missing:
    print("kind_smoke: waiting on " + ", ".join(missing), file=sys.stderr)
    sys.exit(1)
PY
  then
    healthy=1
    break
  fi
  sleep 15
done
[[ "$healthy" -eq 1 ]] || die "core services did not all report healthy at ${HEALTH_URL}"

UI_CODE="$(curl --connect-timeout 5 --max-time 30 -s -o /dev/null -w '%{http_code}' \
  "http://127.0.0.1:${PORT}/" || echo fail)"
[[ "$UI_CODE" == "200" ]] || die "UI returned HTTP ${UI_CODE} (expected 200)"

RESTARTS_AFTER="$(kubectl get pods -n "$NAMESPACE" -l app.kubernetes.io/component=main \
  -o jsonpath='{range .items[*]}{.status.containerStatuses[0].restartCount}{"\n"}{end}' | sed -n 1p)"
if [[ "${RESTARTS_AFTER:-0}" != "${RESTARTS_BEFORE:-0}" ]]; then
  die "app restarted after it was Ready (${RESTARTS_BEFORE} -> ${RESTARTS_AFTER} restarts)"
fi

# embedding is reported but not required, matching the installer and the
# compose healthcheck: on slim it downloads its model on first use, and it is
# unused when a hosted embedding model is configured.
echo "${LOG_PREFIX}: services $(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["services"])' "$WORK/health.json")"

# The app pod. `deploy/${RELEASE}` is ambiguous: the Arango pod carries the
# deployment's selector labels too, so kubectl may pick it.
APP_POD="$(kubectl get pods -n "$NAMESPACE" -l "app.kubernetes.io/instance=${RELEASE},app.kubernetes.io/component=main" \
  --field-selector=status.phase=Running -o jsonpath='{.items[0].metadata.name}')"
[[ -n "$APP_POD" ]] || die "no running app pod"

# pdb_allows_eviction: the budget must let the app pod be moved. With one replica (values-local) or two (eks), a node
# drain has to be able to evict it. The PDB status lags the pods' readiness, so poll disruptionsAllowed rather than
# read it once, then ask the API server to evict the pod as a dry run (nothing is deleted): 201, not 429.
pdb_allows_eviction() {
  local allowed="" until=$((SECONDS + 180))
  while (( SECONDS < until )); do
    allowed="$(kubectl get pdb "$RELEASE" -n "$NAMESPACE" -o jsonpath='{.status.disruptionsAllowed}' 2>/dev/null || true)"
    [[ "$allowed" =~ ^[1-9][0-9]*$ ]] && break
    sleep 3
  done
  [[ "$allowed" =~ ^[1-9][0-9]*$ ]] || die "pdb_allows_eviction: the budget allows ${allowed:-no} disruptions (expected at least 1)"
  local reply
  reply="$(printf '{"apiVersion":"policy/v1","kind":"Eviction","metadata":{"name":"%s","namespace":"%s"}}' "$APP_POD" "$NAMESPACE" \
    | kubectl create --raw "/api/v1/namespaces/${NAMESPACE}/pods/${APP_POD}/eviction?dryRun=All" -f - 2>&1)" \
    || die "pdb_allows_eviction: the dry-run eviction of ${APP_POD} was refused: ${reply}"
  echo "${LOG_PREFIX}: pdb_allows_eviction: disruptionsAllowed=${allowed}, dry-run eviction of ${APP_POD} accepted"
}
pdb_allows_eviction

# Runs a script from stdin with the app container's Python; images differ in
# whether they name it python3 or python.
APP_PYTHON='p=$(command -v python3 || command -v python || ls /usr/local/bin/python3 /app/.venv/bin/python 2>/dev/null | head -n1); [ -n "$p" ] || { echo "no python in the app container (PATH=$PATH)" >&2; exit 127; }; exec "$p" -'

if [[ "$VARIANT" == "eks" ]]; then
  MONGO_POD="${RELEASE}-mongodb-0"
  QDRANT_POD="${RELEASE}-qdrant-0"
  REDIS_POD="${RELEASE}-redis-master-0"
  kubectl exec -n "$NAMESPACE" "$MONGO_POD" -- mongosh --quiet --username root \
    --password "$(kubectl get secret -n "$NAMESPACE" "${RELEASE}-secrets" -o jsonpath='{.data.mongodb-password}' | base64 -d)" \
    --authenticationDatabase admin --eval 'const s=rs.status(); if (s.members.filter(m => m.health===1).length < 3) quit(1)' \
    || die "mongo replica set does not have 3 healthy members"
  kubectl exec -n "$NAMESPACE" "$APP_POD" -c pipeshub-ai -- python -c '
import json, os, urllib.request
key = os.environ["QDRANT_API_KEY"]
req = urllib.request.Request("http://pipeshub-ai-qdrant:6333/cluster", headers={"api-key": key})
body = json.load(urllib.request.urlopen(req, timeout=30))
peers = (body.get("result") or {}).get("peers") or {}
print("peers", len(peers))
if len(peers) < 3:
    raise SystemExit(1)
' || die "qdrant does not have 3 peers"
  kubectl exec -n "$NAMESPACE" "$APP_POD" -c pipeshub-ai -- python -c '
import json, os, urllib.request
key = os.environ["QDRANT_API_KEY"]
create = urllib.request.Request(
    "http://pipeshub-ai-qdrant:6333/collections/kind_smoke",
    data=b"{\"vectors\":{\"size\":4,\"distance\":\"Cosine\"}}",
    headers={"api-key": key, "Content-Type": "application/json"},
    method="PUT",
)
urllib.request.urlopen(create, timeout=30).read()
req = urllib.request.Request("http://pipeshub-ai-qdrant:6333/collections/kind_smoke", headers={"api-key": key})
params = ((json.load(urllib.request.urlopen(req, timeout=30)).get("result") or {}).get("config") or {}).get("params") or {}
print(params.get("replication_factor"))
if params.get("replication_factor") != 2:
    raise SystemExit(1)
' || die "qdrant replication_factor is not 2"
  kubectl exec -n "$NAMESPACE" "$REDIS_POD" -- redis-cli INFO replication | grep 'connected_slaves:1' >/dev/null \
    || die "redis replica is not connected"
  kubectl exec -n "$NAMESPACE" "$REDIS_POD" -- redis-cli CONFIG GET maxmemory-policy | grep noeviction >/dev/null \
    || die "redis maxmemory-policy is not noeviction"
fi

if [[ "$VARIANT" == "eks" || "$VARIANT" == "arangodb-redis" ]]; then
  # arangodb-redis asks for config.sandboxMode=docker, so it keeps the app pod's sidecar when hardened.
  if [[ "$HARDENED" == 1 && "$VARIANT" == "eks" ]]; then
    # D1: the daemon is in the sandbox-broker pod; the app pods have none.
    app_containers="$(kubectl get deploy -n "$NAMESPACE" "$RELEASE" -o jsonpath='{.spec.template.spec.containers[*].name}')"
    [[ " $app_containers " != *" dind "* ]] || die "the app pod still runs the dind sidecar"
    [[ " $app_containers " != *" docker-proxy "* ]] || die "the app pod still runs the docker-proxy sidecar"
    kubectl exec -n "$NAMESPACE" "$APP_POD" -c pipeshub-ai -- test ! -e /var/run/dind/docker.sock \
      || die "the app container can see the DinD daemon socket"
    kubectl exec -i -n "$NAMESPACE" "deploy/${RELEASE}-sandbox-broker" -c sandbox-broker -- python - <<'PY' || die "sandbox run_code via the broker's DinD failed"
import os
os.environ.setdefault("DOCKER_HOST", "unix:///var/run/dind/docker.sock")
import docker
client = docker.from_env()
image = os.environ["SANDBOX_DOCKER_IMAGE"]
client.images.pull(image)
out = client.containers.run(image, ["python", "-c", "print(1+1)"], network_mode="none", remove=True)
text = out.decode() if isinstance(out, bytes) else str(out)
if "2" not in text:
    raise SystemExit(text)
print(text)
PY
  else
  # The default profile's sandbox runs in the app pod's DinD sidecar, reached only through docker-proxy.
  kubectl exec -i -n "$NAMESPACE" "$APP_POD" -c pipeshub-ai -- sh -c "$APP_PYTHON" <<'PY' || die "sandbox run_code via DinD and docker-proxy failed"
import asyncio, os, sys
os.environ.setdefault("DOCKER_HOST", "tcp://127.0.0.1:2375")
import docker
sys.path.insert(0, "/app/python")
from app.sandbox.manager import get_executor
try:  # The app's own client, which sends its credential to docker-proxy.
    from app.harness.sandbox.docker_client import proxied_docker_client as connect
except ImportError:  # An image before 2.0: its docker-proxy asks for none.
    connect = docker.from_env
client = connect()
image = os.environ["SANDBOX_DOCKER_IMAGE"]
# The app's own runner, as when a chat runs code: it pulls the image and starts the container docker-proxy has to admit.
result = asyncio.run(get_executor().execute("print(1+1)", "python", timeout_seconds=300))
if not result.success or result.stdout.strip() != "2":
    raise SystemExit(f"run_code: exit {result.exit_code} {result.error or ''} {result.stdout}{result.stderr}")
print(result.stdout)
limits = {"mem_limit": 512 * 2**20, "nano_cpus": 500_000_000, "pids_limit": 256}
try:
    client.containers.create(image, ["true"], privileged=True, network_mode="none", **limits)
except docker.errors.APIError as exc:
    if exc.status_code != 403 or "privileged" not in str(exc.explanation):
        raise
else:
    raise SystemExit("docker-proxy admitted a privileged container")
if os.path.exists("/var/run/dind/docker.sock"):
    raise SystemExit("the app container can see the DinD daemon socket")
# The code sandbox cap is sized from the dind sidecar's limits.
if not os.environ.get("SANDBOX_HOST_MEMORY_BYTES", "").isdigit():
    raise SystemExit("SANDBOX_HOST_MEMORY_BYTES is not the dind memory limit")
PY
  # The live limit reads the sidecar's own cgroup through docker-proxy. containerd gives a privileged container the node's
  # cgroup view, where /sys/fs/cgroup is not the sidecar's; the app then counts its sandbox containers instead.
  sidecar_cgroup="$(kubectl exec -n "$NAMESPACE" "$APP_POD" -c dind -- cat /proc/1/cgroup)" || die "cannot read the dind sidecar's cgroup"
  kubectl exec -i -n "$NAMESPACE" "$APP_POD" -c pipeshub-ai -- env SMOKE_REQUIRE_USAGE="${SMOKE_REQUIRE_USAGE:-0}" \
    SIDECAR_CGROUP="$sidecar_cgroup" sh -c "$APP_PYTHON" <<'PY' \
    || die "the app has no live reading of the dind sidecar"
import asyncio, json, os, sys, time, urllib.error, urllib.request
from types import SimpleNamespace
host = os.environ.get("DOCKER_HOST", "tcp://127.0.0.1:2375").replace("tcp://", "http://")
token = os.environ.get("DOCKER_PROXY_TOKEN", "")
def get(path):
    asked = urllib.request.Request(host + path, headers={"Authorization": f"Bearer {token}"} if token else {})
    try:
        with urllib.request.urlopen(asked, timeout=10) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as exc:
        return exc.code, None
if os.environ.get("SANDBOX_DOCKER_TOPOLOGY") != "dind-sidecar":
    raise SystemExit("SANDBOX_DOCKER_TOPOLOGY is not dind-sidecar")
status, body = get("/_pipeshub/usage")
if status == 403 and os.environ["SMOKE_REQUIRE_USAGE"] != "1":
    print("docker-proxy predates /_pipeshub/usage; usage check skipped")
    raise SystemExit(0)
sidecar = (body or {}).get("sidecar")
if status != 200 or not sidecar:
    raise SystemExit(f"/_pipeshub/usage: HTTP {status} {body}")
if sidecar["ageS"] >= 15:
    raise SystemExit(f"the sidecar stats are {sidecar['ageS']} s old")
if get("/containers/x/stats")[0] != 403:
    raise SystemExit("docker-proxy forwarded a per-container stats call")
size = int(os.environ["SANDBOX_HOST_MEMORY_BYTES"])
if sidecar["memLimitBytes"] == size:
    time.sleep(6)
    status, body = get("/_pipeshub/usage")
    if (body or {}).get("sidecar", {}).get("cpuUtil") is None:
        raise SystemExit(f"no CPU rate on the second read: {body}")
    print("sidecar", json.dumps(body["sidecar"]))
    raise SystemExit(0)
if os.environ["SIDECAR_CGROUP"].strip() == "0::/":
    raise SystemExit(f"memLimitBytes {sidecar['memLimitBytes']} is not the dind limit, though the sidecar sees its own cgroup")
# The app's own choice and reader, while the app's own runner holds 64 MiB.
sys.path.insert(0, "/app/python")
from app.agent_loop_lib.sandbox.host_reading import resolve_sidecar_mode
from app.agent_loop_lib.sandbox.live_settings import LiveSettings
from app.sandbox.manager import get_executor
settings = SimpleNamespace(host_memory_bytes=size, host_cpu_millis=int(os.environ["SANDBOX_HOST_CPU_MILLIS"]))
mode = resolve_sidecar_mode(SimpleNamespace(settings=settings), LiveSettings.from_env())
if mode.mode != "on:sidecar-containers":
    raise SystemExit(f"the live limit is {mode.mode}: {mode.reason}")
async def most_counted():
    code = "import time; held = b'x' * (64 * 2**20); time.sleep(15)"
    run = asyncio.create_task(get_executor().execute(code, "python", timeout_seconds=120))
    most = 0
    while not run.done():
        sample = await asyncio.to_thread(mode.reader.read)
        if sample.mem_available is not None:
            most = max(most, sample.mem_total - sample.mem_available)
        await asyncio.sleep(1)
    if not run.result().success:
        raise SystemExit(f"run_code: {run.result().error or run.result().stderr}")
    return most
most = asyncio.run(most_counted())
if most < 64 * 2**20:
    raise SystemExit(f"a sandbox holding 64 MiB was counted as {most} bytes")
print("sidecar sees the node's cgroups; sandbox containers are counted instead:", most, "bytes")
PY
  fi
fi

# A release rename is refused on upgrade: the chart reads the installed Deployment and StatefulSets with lookup, which
# only the API server answers (a client dry run cannot), so the server dry run must fail and name the way out. The real
# upgrade is never run, and allowRename=true must let the same rename through the dry run. Runs in the ci:e2e job.
rename_refused() {
  local out rc=0
  out="$(helm upgrade "$RELEASE" "$CHART" --namespace "$NAMESPACE" --reuse-values --dry-run=server \
    --set fullnameOverride=renamed-smoke 2>&1)" || rc=$?
  [[ "$rc" != 0 ]] || die "rename_refused: a dry-run upgrade that sets fullnameOverride was not refused"
  for want in 'allowRename=true' 'renamed-smoke'; do
    [[ "$out" == *"$want"* ]] || die "rename_refused: the refusal does not mention '${want}': ${out}"
  done
  helm upgrade "$RELEASE" "$CHART" --namespace "$NAMESPACE" --reuse-values --dry-run=server \
    --set fullnameOverride=renamed-smoke --set allowRename=true >/dev/null 2>&1 \
    || die "rename_refused: allowRename=true did not let the renamed dry-run upgrade through"
  echo "${LOG_PREFIX}: rename_refused ok"
}
rename_refused

# The parsing service passes its liveness probe on the shallow /health/live route (the parsing_liveness step). Only an
# image that lists live-probes in its label has the route; any other logs why the step did not run.
parsing_liveness() {
  local caps="$CAPABILITIES" path restarts ready pod
  case ",${caps// /}," in
    *,live-probes,*) ;;
    *) echo "${LOG_PREFIX}: parsing_liveness skipped: image capabilities (${caps:-unknown}) do not list live-probes"; return 0 ;;
  esac
  echo "${LOG_PREFIX}: parsing_liveness: enabling the parsing service"
  # Trimmed so it schedules beside everything else on the one 4-CPU node; the service itself is unchanged.
  # kindnet does not enforce NetworkPolicy, so the parsing pods reach the paid-result routes in log mode, not deny.
  helm upgrade "$RELEASE" "$CHART" --namespace "$NAMESPACE" --reuse-values \
    --set parsing.enabled=true \
    --set config.internalRoutesPublicAccess=log \
    --set parsing.resources.requests.cpu=250m \
    --set parsing.resources.requests.memory=1Gi \
    --set parsing.resources.limits.cpu=2 \
    --set parsing.resources.limits.memory=4Gi \
    --wait --timeout 15m || die "helm upgrade with parsing.enabled=true did not become Ready"
  local selector="app.kubernetes.io/instance=${RELEASE},pipeshub.ai/workload=parsing"
  path="$(kubectl get deploy -n "$NAMESPACE" -l "$selector" \
    -o jsonpath='{.items[0].spec.template.spec.containers[0].livenessProbe.httpGet.path}')"
  [[ "$path" == "/health/live" ]] || die "the parsing liveness probe asks '${path}', expected /health/live"
  pod="$(kubectl get pods -n "$NAMESPACE" -l "$selector" -o jsonpath='{.items[0].metadata.name}')"
  local port period threshold probe="{.items[0].spec.template.spec.containers[0].livenessProbe"
  # The probe names its port ("parsing"); the number is the container port of that name.
  port="$(kubectl get deploy -n "$NAMESPACE" -l "$selector" \
    -o jsonpath='{.items[0].spec.template.spec.containers[0].ports[?(@.name=="parsing")].containerPort}')"
  period="$(kubectl get deploy -n "$NAMESPACE" -l "$selector" -o jsonpath="${probe}.periodSeconds}")"
  threshold="$(kubectl get deploy -n "$NAMESPACE" -l "$selector" -o jsonpath="${probe}.failureThreshold}")"
  [[ "$port" =~ ^[0-9]+$ && "$period" =~ ^[0-9]+$ && "$threshold" =~ ^[0-9]+$ ]] \
    || die "the parsing liveness probe has no readable port/period/threshold (${port:-?}/${period:-?}/${threshold:-?})"
  # The route itself, asked from inside the pod: a 404 or a hang fails here, not only after the kubelet's failure window.
  kubectl exec -n "$NAMESPACE" "$pod" -- python3 -c \
    "import sys,urllib.request as u; r=u.urlopen('http://127.0.0.1:${port}/health/live', timeout=5); sys.exit(0 if r.status==200 else 1)" \
    || die "GET /health/live on the parsing pod did not answer 200"
  # Then what the kubelet saw: the probe has to have failed ${threshold} times in a row (one period apart) to restart the
  # pod, so watch one period longer than that window.
  sleep $(( (threshold + 1) * period ))
  ready="$(kubectl get pod -n "$NAMESPACE" "$pod" -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}')"
  restarts="$(kubectl get pod -n "$NAMESPACE" "$pod" -o jsonpath='{.status.containerStatuses[0].restartCount}')"
  [[ "$ready" == "True" ]] || die "the parsing pod is not Ready"
  [[ "$restarts" == "0" ]] || die "the parsing pod restarted ${restarts} time(s) under the /health/live probe"
  echo "${LOG_PREFIX}: parsing_liveness ok (path ${path}, Ready, 0 restarts)"
}
if [[ "$VARIANT" == "neo4j-kafka" ]]; then parsing_liveness; fi

# rollout_keeps_ready: a rolling update must never leave the app with no Ready pod, and must not restart one. A
# starting app pod holds its node's CPU at the limit for about two minutes; placed beside a serving pod it used to starve
# that pod's probes until it was restarted. Scales the app to two replicas (persistence off and requests sized for kind,
# for this step only: two pods share a kind node's CPU and a ReadWriteOnce volume cannot serve two), upgrades it with a
# changed pod template, and has rollout_gap.py poll the app pods every 2 s until the rollout is complete and no app pod
# is Terminating. A poll that failed, a window with no Ready pod, or any restart of the app container of any pod seen
# (the old ones included) fails the step. A SMOKE_ROLLOUT=1 cluster has two workers (see KIND_NODES), so the spread has
# a second node to use.
rollout_keeps_ready() {
  local label="app.kubernetes.io/instance=${RELEASE},app.kubernetes.io/component=main"
  local samples="$WORK/rollout.jsonl" stop="$WORK/rollout.stop" window="$WORK/rollout.window.json" tool
  tool="${ROLLOUT_GAP_TOOL:-$(dirname "${BASH_SOURCE[0]}")/rollout_gap.py}"
  local interval="${ROLLOUT_POLL_INTERVAL:-2}" min_polls="${ROLLOUT_MIN_POLLS:-10}" max_gap
  # Two app observations may be the interval plus one slow namespace read (15 s) and selector read (30 s) apart
  # (rollout_gap.py DEFAULT_MAX_GAP).
  max_gap="$(python3 -c 'import sys; print(45 + float(sys.argv[1]))' "$interval")"
  helm upgrade "$RELEASE" "$CHART" --namespace "$NAMESPACE" --reuse-values \
    "${ROLLOUT_SCALE_ARGS[@]}" \
    --wait --timeout "$HELM_TIMEOUT" >/dev/null || die "rollout_keeps_ready: scaling the app to 2 replicas failed"
  kubectl rollout status "deploy/${RELEASE}" -n "$NAMESPACE" --timeout "$HELM_TIMEOUT" >/dev/null \
    || die "rollout_keeps_ready: the 2-replica app did not settle"
  rm -f "$samples" "$stop"
  python3 "$tool" snapshot "$NAMESPACE" "$window" || die "rollout_keeps_ready: cannot snapshot the pods"
  python3 "$tool" sample "$NAMESPACE" "$label" "$samples" "$stop" --interval "$interval" &
  local sampler=$! rc=0
  BG_PIDS+=("$sampler")
  # The upgrade waits for a valid baseline poll: otherwise the first poll could already contain a restart that the
  # upgrade caused, and the baseline would absorb it.
  local waited=0
  until grep -q '"ready"' "$samples" 2>/dev/null; do
    kill -0 "$sampler" 2>/dev/null || die "rollout_keeps_ready: the sampler exited before its first poll"
    (( waited += 1 )) && sleep 1
    (( waited <= ${ROLLOUT_BASELINE_TIMEOUT:-60} )) || { kill "$sampler" 2>/dev/null || true; die "rollout_keeps_ready: no baseline poll within ${ROLLOUT_BASELINE_TIMEOUT:-60}s"; }
  done
  # Disk and memory at the rollout's peak: a runner that is short of either shows up here, not as a mystery timeout.
  (
    while [[ ! -e "$stop" ]]; do
      echo "${LOG_PREFIX}: rollout peak $(date +%T): $(df -h / | awk 'NR==2 {print "disk used " $3 " of " $2 ", free " $4}'), $(free -m | awk '/^Mem:/ {print "mem used " $3 " MB, available " $7 " MB"}')"
      for _ in $(seq 20); do [[ -e "$stop" ]] || sleep 1; done
    done
  ) &
  local monitor=$!
  BG_PIDS+=("$monitor")
  helm upgrade "$RELEASE" "$CHART" --namespace "$NAMESPACE" --reuse-values \
    --set-string "podAnnotations.rollout-check=$(date +%s)" \
    --wait --timeout "$HELM_TIMEOUT" >/dev/null || rc=$?
  if [[ "$rc" -eq 0 ]]; then
    kubectl rollout status "deploy/${RELEASE}" -n "$NAMESPACE" --timeout "$HELM_TIMEOUT" >/dev/null || rc=$?
  fi
  : >"$stop"
  kill "$monitor" 2>/dev/null || true
  wait "$monitor" 2>/dev/null || true
  wait "$sampler" || die "rollout_keeps_ready: the sampler failed"
  BG_PIDS=()
  [[ "$rc" -eq 0 ]] || die "rollout_keeps_ready: the upgrade did not complete (${rc})"
  python3 "$tool" check "$samples" --min-samples "$min_polls" --max-gap "$max_gap" || die "rollout_keeps_ready: the rollout was not available or not observed (exit $?)"
  # Only this window counts: an install-time OOM that recovered, or an old eviction event, is history.
  python3 "$tool" window-check "$NAMESPACE" "$window" "$samples" \
    || die "rollout_keeps_ready: a pod was evicted or OOMKilled during the rollout (exit $?)"
  echo "${LOG_PREFIX}: rollout_keeps_ready ok"
}
if [[ "$VARIANT" == "eks" || "${SMOKE_ROLLOUT:-}" == "1" ]]; then rollout_keeps_ready; fi

echo "${LOG_PREFIX}: ok (variant=${VARIANT}, core services healthy, UI 200)"

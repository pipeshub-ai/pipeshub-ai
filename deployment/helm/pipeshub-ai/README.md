# PipesHub-AI Helm Chart

Production-ready Helm chart for deploying PipesHub-AI with optional enterprise features.

## Prerequisites

- Kubernetes 1.24+
- Helm 3.11+ (3.14+ for upgrade commands that use `--reset-then-reuse-values`)
- (Optional) External Secrets Operator for `secretManagement.externalSecrets`
- An open-file limit of at least 64000 for containers on the nodes that run the data stores. Kubernetes has no
  per-pod setting: a container gets the limit of the node's container runtime (`LimitNOFILE` of containerd's
  systemd unit). See [Open-file limits](#open-file-limits).

## Configuration presets

Ready-to-use values files live next to this chart. Pick the one that
matches your target environment and override secrets/hosts via `--set` (or
your own values file layered on top).

| Preset | File | Use for | Footprint |
|--------|------|---------|-----------|
| Local  | `values-local.yaml` | kind, minikube, k3d, k3s, Docker Desktop | 1× app (slim image), single-node Mongo replica set, 1× Redis (also the message broker, Redis Streams)/Qdrant/Neo4j, RWO storage. No Kafka or ZooKeeper unless `--set messageBroker.type=kafka` |
| AWS EKS | `values-eks.yaml` | Amazon EKS. No NFS. One command: `deployment/helm/aws/deploy.sh --domain HOST --region REGION --inbound-cidrs RANGES`. Guide: [docs/deployment/aws-eks.md](../../../docs/deployment/aws-eks.md) | gp3 per database, MongoDB ×3, Redis master+replica, Qdrant ×3, Neo4j ×1 |
| Google GKE | `values-gke.yaml` | GKE Standard, routed by a GKE Gateway. Guide: [docs/deployment/gke.md](../../../docs/deployment/gke.md) | persistent disk per database, MongoDB ×3, Redis primary+replica, Qdrant ×3, Neo4j ×1, Filestore for the app |
| Azure AKS | `values-aks.yaml` | AKS Standard, routed by the application routing Gateway API. Guide: [docs/deployment/aks.md](../../../docs/deployment/aks.md) | managed disk per database, MongoDB ×3, Redis primary+replica, Qdrant ×3, Neo4j ×1, Azure Files for the app |
| Cloud HA | `values-cloud.yaml` | Any other cluster that already has RWX storage | 2× app, Bitnami Mongo ×3 data members (no arbiter), Redis master + replica as the message broker. Not for EKS |
| OpenShift | `values-openshift.yaml` | OpenShift and OKD 4.x (not yet tested on a cluster) | Platform settings over the chart's defaults, and MongoDB with 3 data members and no arbiter; see `docs/deployment/openshift.md` |
| k3s | `values-k3s.yaml` | One k3s server (not yet tested on a host) | 1 replica of everything, Traefik, local-path; see `docs/deployment/k3s.md` |

Each file or its guide documents what you have to set.

## Quick start

### 1. Build chart dependencies

MongoDB and Redis are vendored in `deployment/helm/vendor`. This packages those local charts. It does not log in to Docker Hub.

```bash
helm dependency build ./deployment/helm/pipeshub-ai
```

### Released images: set `image.capabilities=none`

The chart's default, `image.capabilities=auto`, assumes an image that can use the sandbox broker and the agent
harness. No image published up to 1.3.0 (`slim`, `latest` and the version tags) can, and none carries the
`ai.pipeshub.capabilities` label. The commands below therefore set `image.capabilities=none`: the key reaches the app
as an environment variable, code runs through a Docker daemon beside the app pod instead of the sandbox broker (where
`config.sandboxMode` uses one), and the agent harness is off.

For a release after 1.3, leave the flag out. With a version tag, `auto` also has the app read `secretKey` from a file.
With a moving tag (`slim`, `latest`), a custom tag or a digest the key stays a variable; `auto,secret-key-file` moves it
to the file when you know the image reads it (see [Production Checklist](#production-checklist)).

Under `hardened`, also set `securityContext.readOnlyRootFilesystem=false`, because releases up to 1.3.0 write a log
file under `/app` at start.

### 2a. Local (single replica)

> The release name below (`pipeshub-ai`) is intentional: it matches the chart
> name so the rendered Service is also `pipeshub-ai` (otherwise the chart's
> fullname template prefixes the release name and you get
> `<release>-pipeshub-ai`). All sample `port-forward` / ingress snippets below
> assume this convention.

```bash
helm upgrade --install pipeshub-ai ./deployment/helm/pipeshub-ai \
  --namespace pipeshub-local --create-namespace \
  -f ./deployment/helm/pipeshub-ai/values-local.yaml \
  --set hardened=true \
  --set image.capabilities=none \
  --set securityContext.readOnlyRootFilesystem=false \
  --set secretKey="$(openssl rand -hex 32)" \
  --set mongodb.auth.rootPassword="change-me" \
  --set redis.auth.password="change-me" \
  --set neo4j.auth.password="change-me" \
  --set qdrant.apiKey="$(openssl rand -hex 32)" \
  --set "mongodb.auth.usernames[0]=pipeshub" \
  --set "mongodb.auth.passwords[0]=$(openssl rand -hex 16)" \
  --set "mongodb.auth.databases[0]=pipeshub"
```

Creating the first account asks for a one-time setup token, so nobody else can claim the new install. Releases up to
1.3.0 do not ask: until an account exists, anyone who reaches the app can create it. The chart's NOTES show how to read
the token:

```bash
kubectl get secret pipeshub-ai-secrets --namespace pipeshub-local -o jsonpath='{.data.setup-token}' | base64 -d
```

Set it yourself with `setupToken` (16 to 256 printable ASCII characters; letters, digits, `-` and `_` are safest). Otherwise it is derived from `secretKey`, so `helm template`
and GitOps renders agree. Pods read it when they start: after changing only `setupToken`, restart them
(`kubectl rollout restart deployment/pipeshub-ai -n pipeshub-local`). With existing or external secrets, add `setup-token` to the app
secret, or read the one the app logs at every start until the first account exists (every app pod logs the same one):

```bash
kubectl logs --namespace <namespace> -l app.kubernetes.io/instance=<release>,app.kubernetes.io/component=main \
  -c pipeshub-ai --prefix --tail=-1 | grep "Setup token"
```

A token the app is given (yours, or the one the chart derives) works again if the organisation is later deleted, which
only its administrator can do; change it then if that matters. A token the app makes itself does not. Sign-up attempts are limited to 10 a minute per caller address:
behind a proxy, set the chart value `trustProxy` (already `1` when `ingress.enabled`), or others' attempts count against
yours.

Every preset runs the slim image (~1.3 GB smaller; the embedding model downloads on first use):
`image.variant: slim` makes the default tag `<appVersion>-slim`, and `values-local.yaml` uses Docker Hub's `slim`
tag. For the full image, with the model built in (nodes that cannot reach the model hub), add:

```bash
  --set image.variant=""        # or, with values-local.yaml: --set image.tag=latest
```

For kind/minikube the image must be loaded into the cluster first:

```bash
kind load docker-image pipeshubai/pipeshub-ai:slim --name pipeshub      # kind
minikube image load pipeshubai/pipeshub-ai:slim                         # minikube
```

Or use the bundled bootstrap script which handles cluster creation + image
loading + Helm install in one go:

```bash
# Defaults: cluster=pipeshub, namespace=pipeshub-local, image=pipeshubai/pipeshub-ai:slim
EXTRA_HELM_ARGS="--set image.capabilities=none" \
./deployment/helm/local-setup-kind-cluster.sh

# Override image / namespace / preset via env vars:
APP_IMAGE=pipeshubai/pipeshub-ai:latest \
NAMESPACE=pipeshub-dev \
EXTRA_HELM_ARGS="--set image.capabilities=none" \
./deployment/helm/local-setup-kind-cluster.sh

# Layer custom overrides on top of values-local.yaml:
EXTRA_HELM_ARGS="-f my-overrides.yaml --set neo4j.enabled=false --set image.capabilities=none" \
./deployment/helm/local-setup-kind-cluster.sh

# Wipe namespace + PVCs and reinstall from scratch:
EXTRA_HELM_ARGS="--set image.capabilities=none" FORCE_FRESH=1 ./deployment/helm/local-setup-kind-cluster.sh
```

Re-running the bootstrap script **reuses existing secrets** when the release is already installed, so MongoDB/Neo4j PVC passwords stay in sync. Use `FORCE_FRESH=1` only when you want a clean slate.

If an earlier run or `helm` command was interrupted and left the release in a `pending-*` or `uninstalling` state, the script does not delete anything: it prints the command that recovers the release, and you run the script again. Usually that is a `helm rollback` to the interrupted revision itself: it deletes nothing, and puts back what is missing, the Secret with the encryption key included. The command first checks that this is still the latest revision, because rolling back over a newer one can delete what that one added. If the interrupted run was given other credentials than the ones in use, the script prints a command that removes only Helm's record of that run. If the release uses a Secret of your own and it is gone, the script says to create it again with the original key. It cleans up by itself only after an interrupted first install that left no app Secret and no bound volume claim.

**Local access (port-forward from your laptop):**

```bash
# UI + API — enough for everyday use
kubectl port-forward -n pipeshub-local svc/pipeshub-ai 3001:3001

# Add 8088 only for connector OAuth / integration setup
kubectl port-forward -n pipeshub-local svc/pipeshub-ai 3001:3001 8088:8088
```

Query (8000), indexing (8091), embedding (8002), and docling (8081) run inside the pod; the Node API on 3001 calls them in-cluster. You do not need to forward those ports for normal UI use.

### 2b. Cloud (HA)

`values-cloud.yaml` is for a cluster that has no preset of its own. Amazon EKS, and any other cluster that has one under
[Configuration presets](#configuration-presets), uses that preset and its guide instead.

Set three variables for your cluster first: a block storage class for the data stores, a `ReadWriteMany` storage class
for the shared app volume, and your ingress class.

**1. Install with no public address**, because the first person who signs up becomes the administrator. The command
names the public host, but the preset keeps the Ingress off until step 3:

```bash
BLOCK_CLASS=longhorn
RWX_CLASS=rook-cephfs
INGRESS_CLASS=nginx

helm upgrade --install pipeshub-ai ./deployment/helm/pipeshub-ai \
  --namespace pipeshub --create-namespace \
  -f ./deployment/helm/pipeshub-ai/values-cloud.yaml \
  --set hardened=true \
  --set image.capabilities=none \
  --set securityContext.readOnlyRootFilesystem=false \
  --set sandbox.dind.enabled=true \
  --set config.sandboxMode=docker \
  --set global.storageClass="$BLOCK_CLASS" \
  --set persistence.storageClass="$RWX_CLASS" \
  --set ingress.className="$INGRESS_CLASS" \
  --set 'ingress.hosts[0].host=pipeshub.example.com' \
  --set 'ingress.hosts[0].paths[0].path=/' \
  --set 'ingress.hosts[0].paths[0].pathType=Prefix' \
  --set config.frontendPublicUrl=https://pipeshub.example.com \
  --set config.allowedOrigins=https://pipeshub.example.com \
  --set secretKey="$(openssl rand -hex 32)" \
  --set mongodb.auth.rootPassword="..." \
  --set redis.auth.password="..." \
  --set neo4j.auth.password="..." \
  --set qdrant.apiKey="$(openssl rand -hex 32)" \
  --set "mongodb.auth.usernames[0]=pipeshub" \
  --set "mongodb.auth.passwords[0]=..." \
  --set "mongodb.auth.databases[0]=pipeshub"
```

**2. Create the administrator account** through a port-forward: open `http://localhost:3001` and sign up. If the page
asks for a setup token, [step 2a](#2a-local-single-replica) shows how to read it (the namespace here is `pipeshub`).

```bash
kubectl port-forward -n pipeshub svc/pipeshub-ai 3001:3001
```

**3. Publish it** once you can sign in. This keeps every value of step 1 and adds the Ingress:

```bash
helm upgrade pipeshub-ai ./deployment/helm/pipeshub-ai \
  --namespace pipeshub \
  --reset-then-reuse-values \
  --set ingress.enabled=true
```

A later upgrade that passes `-f values-cloud.yaml` again must also pass `--set ingress.enabled=true`, or it removes the
Ingress.

**Upgrading.** Earlier versions of this preset turned the Ingress on themselves. If your release uses it, add
`--set ingress.enabled=true` to the upgrade, or set it in your own values file; otherwise an upgrade that passes this
preset removes the Ingress and the public address stops answering. The notes that `helm upgrade` prints say so when your
values still name `ingress.hosts`. Argo CD and other tools that render without the cluster show no such note, so set the
value before you sync.

`sandbox.dind.enabled=true` runs a Docker daemon for code execution in a **privileged** container. With
`config.sandboxMode=docker`, which an image without the sandbox broker needs, it sits in the application pod. If your
cluster does not allow that, use `--set config.sandboxMode=off` in place of both to turn code execution off.

The `$(openssl ...)` values above are for the first install. Save the `secretKey` and the passwords. A later
`helm upgrade` passes the same passwords; leave `secretKey` and `qdrant.apiKey` out to keep the ones the release holds.
A different `secretKey` is refused, since what is already stored could not be decrypted (see
[Uninstall and reinstall](#uninstall-and-reinstall) for tools that cannot read the cluster).

The ingress template defaults `serviceName` to the chart's rendered Service
name and `port` to `3001`, so you do not need to override either unless you
want to point at a different Service or expose port 8088 (see below).

### Public exposure

Only **port 3001** (UI + Node API) is exposed via the Ingress by default. Query (8000), indexing (8091), and connector (8088) stay on the in-cluster `ClusterIP` Service because the Node API calls them directly inside the cluster. Docling (8081) and the embedding server (8002) listen on the pod's loopback only: Docling answers only the pod's own services' parse token, and the embedding server only the key they derive from `SECRET_KEY`.

**When to expose 8088:** if you use OAuth-based connectors (Google, Microsoft, Slack, ...) or receive provider webhooks. Add a second ingress host *and* set `config.connectorPublicBackend` to that public URL so OAuth callbacks resolve correctly:

```bash
  --set 'ingress.hosts[1].host=pipeshub-connector.example.com' \
  --set 'ingress.hosts[1].paths[0].path=/' \
  --set 'ingress.hosts[1].paths[0].pathType=Prefix' \
  --set 'ingress.hosts[1].paths[0].port=8088' \
  --set config.connectorPublicBackend=https://pipeshub-connector.example.com
```

If you don't use OAuth/webhooks, omit `config.connectorPublicBackend` entirely — it's optional and only consumed when something external needs to call port 8088.

Provider-specific values for the storage classes. A provider that has its own preset under
[Configuration presets](#configuration-presets) takes its classes from that preset.

| Provider | `global.storageClass` (block, stateful pods) | `persistence.storageClass` (RWX, shared app PVC) |
|----------|----------------------------------------------|--------------------------------------------------|
| AWS EKS | use [values-eks.yaml](values-eks.yaml); do not create an EFS class | not used |
| GCP GKE  | `standard-rwo`                               | `filestore-csi`                                  |
| Azure AKS| `managed-csi`                                | `azurefile-csi`                                  |
| On-prem  | any block (Longhorn/Ceph)                    | any RWX (NFS, CephFS, GlusterFS)                 |

The chart **refuses to install** when `replicaCount > 1` (or `replicaRange.max > 1`) and persistence is not
`ReadWriteMany` — to avoid silently leaving replicas stuck on `Multi-Attach`.

With `persistence.enabled`, files kept with Local storage (the default storage
type) are on this volume (`PIPESHUB_LOCAL_STORAGE_DIR=/data/pipeshub/local-storage`)
and survive pod restarts. Without it they live in the pod and are lost when it
restarts, so choose S3 or Azure Blob storage in the app's storage settings.

With more than one app replica the app refuses Local storage, since each pod
would keep its own files, unless `persistence.accessModes` includes
`ReadWriteMany`: every pod then mounts the same volume, and the chart tells the
app so (`PIPESHUB_LOCAL_STORAGE_SHARED=true`). The files are then the same on
every pod, but moving or deleting a folder is not coordinated across pods, so
the app keeps warning (start-up log and the health report) that two pods doing
it at once can leave records pointing at missing files. S3 or Azure Blob
storage avoids this.

**Upgrading.** Before this change Local storage kept its files under the pod's
home directory (`/home/user/.local/<mountName>`), an emptyDir, so they did not
outlive the pod. If you mounted your own volume there (`extraVolumeMounts` /
`volumeMounts` at `/home/user/.local`), keep that mount and set
`PIPESHUB_LOCAL_STORAGE_DIR=/home/user/.local` in `extraEnv`. Do not only copy
the files to `/data/pipeshub/local-storage`: each document records the full
path of its file (and of each earlier version), so a copy in another folder is
not found under the old records, and there is no migration of those paths. An
`extraEnv` entry for that name replaces the chart's value (the chart then also
leaves `PIPESHUB_LOCAL_STORAGE_SHARED` unset; set it in `extraEnv` too if your
folder is shared by every pod).

## App pod count

The app Deployment runs `replicaCount` pods. If a controller you run sets the count instead, give its range in
`replicaRange.min` and `replicaRange.max` (both, whole numbers, min at least 1); `replicaCount` is then unused. A
`helm upgrade` renders the pod count the Deployment has in the cluster, so it does not reset the count that controller
chose (a scale the controller makes between the render and the apply is undone until its next sync). A render that cannot read the cluster (a first install, `helm template`, Argo CD, Flux) leaves `spec.replicas`
unset, so a GitOps sync does not reset it either; a first install starts one pod and the controller scales it into
the range. One exception: a client-side `kubectl apply` (Argo CD's default sync) removes a field it applied before, so
if an earlier apply set `spec.replicas`, the first sync without it resets the Deployment to one pod. Before that sync,
delete `replicas` from the last-applied configuration (`kubectl apply edit-last-applied deployment/<release> -n
<namespace>`); the live count does not change, and later syncs leave it alone. The chart sizes from the range what depends on the pod count: the disruption budget from `min`; the
ReadWriteMany check above, the code sandbox's share of an external Docker daemon and `PIPESHUB_APP_MAX_REPLICAS` from
`max`. A build of the chart can set
the range in its templates instead (`pipeshub-ai.hooks.replicaRange` in `templates/_edition.tpl`) and then leaves
`spec.replicas` unset for the controller it ships; the chart refuses a `replicaRange` set as well. Each preset also names itself in `preset` (`default`, `local`, `cloud` or
`eks`); the chart renders nothing from it.

**Upgrading.** Earlier releases of this chart rendered a HorizontalPodAutoscaler from `autoscaling.*`. The chart no
longer renders one and ignores those values: an upgrade deletes the HPA and runs `replicaCount` pods. To keep an
autoscaler, run your own against the Deployment and give its range in `replicaRange`, in the same upgrade. The
upgrade's notes name the HorizontalPodAutoscaler it deletes (read from the cluster, so not under `helm template`). With
a `replicaRange` of your own, the Deployment keeps the pod count it has at the time of the upgrade, so handing the
count to your controller does not reset it.

**The app Deployment's selector also matches the store and broker pods.** It selects `app.kubernetes.io/name` and
`app.kubernetes.io/instance` only, which the release's MongoDB, Neo4j, Qdrant, Redis, etcd and sandbox-broker pods
carry too. So:

- Do not point a HorizontalPodAutoscaler at it with a `Resource` or `Pods` metric. The autoscaler reads those per pod
  through the Deployment's selector, which it cannot narrow. CPU or memory averages the store pods in, and a per-pod
  metric only the app pods emit is no safer: on a scale-up the autoscaler counts each selected pod without the metric
  (every store pod) as zero, so it can keep fewer app replicas than the load needs. An `External` or `Object` metric
  with a `Value` target counts ready pods through the selector too. Use an `External` or `Object` metric with an
  `AverageValue` target (for example the queue depth): the autoscaler divides it by the Deployment's own replica count
  and reads no pods.
- Do not run `kubectl exec deploy/<release fullname>` or `kubectl logs deploy/<release fullname>`: kubectl picks any
  pod the selector matches, which can be a store pod. Use the Service, which selects the app pods only
  (`kubectl exec svc/<release fullname> -c pipeshub-ai -- …`), or, when your role may not read Services, the labels
  (`kubectl get pods -l app.kubernetes.io/instance=<release>,app.kubernetes.io/component=main`).

The Service, the disruption budget and the network policy already select `app.kubernetes.io/component: main`. A
Deployment's selector cannot be changed in place, so moving it is left to a future major release, as an opt-in step.

## Message broker

Every preset uses Redis Streams (`messageBroker.type: redis`) on the release's Redis, so there are no Kafka or
ZooKeeper pods. Redis then holds queued work, not a cache: the chart's Redis sets `maxmemory-policy noeviction` and a
`maxmemory` below its container limit (`redis.commonConfiguration`, `redis.master.resources`), so a backlog makes
Redis refuse new writes instead of dropping events or being OOM-killed, and the chart refuses an override that drops
either line. Raise `maxmemory` and the limits together.

`messageBroker.type` is `redis`, `kafka` or `postgres`; any other value is refused. Kafka stays available with
`--set messageBroker.type=kafka`. Redis is the default for new installs only: a release that already runs Kafka is
not moved by an upgrade to a preset that uses Redis. The upgrade is refused while the Kafka StatefulSet exists, since
events still queued there would never be read, and moving an existing release from Kafka to Redis Streams is not
supported yet. Keep Kafka with `--set messageBroker.type=kafka`.

The chart checks the Redis broker settings by reading what each Redis pod ends up running: the last
`maxmemory-policy` across `redis.commonConfiguration`, `redis.<role>.configuration` and `redis.<role>.extraFlags` must
be `noeviction` (any case), and the last `maxmemory` must be above zero and not above that role's memory limit (when the role sets one). An
upgrade with plain `--reuse-values` takes the previous chart's defaults, which lack these settings, and is refused: use
`--reset-then-reuse-values` (Helm 3.14 or later) or pass your values files.

**Checks that read the cluster.** The Kafka refusal above, and the autoscaler warning under "App pod count", read the
release's live objects with `lookup`, which only a real `helm install` or `helm upgrade` can do. `helm template`
and GitOps tools that render without cluster access (Argo CD, `helm template | kubectl apply`) skip them: render a
Kafka release with the Redis default there and it renders without Kafka and without any refusal. Use
`helm upgrade --dry-run=server` or a real upgrade, or set `messageBroker.type` explicitly in your values.

## MongoDB topology

Every preset runs MongoDB as a replica set, so multi-document transactions work
and `REPLICA_SET_AVAILABLE` is `true`. The chart derives both that flag and the
`replicaSet=` parameter of `MONGO_URI` from `mongodb.architecture`.

| Preset | Members | `MONGO_URI` write concern | Durable agent runs |
|--------|---------|---------------------------|--------------------|
| Local | 1 data member, oplog 1 GB | `w=majority` | on |
| Cloud HA, AWS EKS, AKS, GKE, OpenShift | 3 data members, no arbiter (PSS) | `w=majority` | on |
| Chart defaults (`values.yaml`) | 2 data members + arbiter (PSA) | server default (`w:1` with an arbiter) | off: Node's journal probe refuses an arbiter (`GET /api/v1/health` → `agentHarness.reason: arbiter`) |

`w=majority` is only rendered for arbiter-free sets: with an arbiter, one data
member down stalls every majority write. Prefer PSS for anything that must not
lose acknowledged writes on failover.

### Upgrading a release that runs an arbiter (Cloud HA, OpenShift)

`values-cloud.yaml` and `values-openshift.yaml` no longer deploy an arbiter.
The upgrade adds a third data member, which copies its data from the primary;
no data moves and the existing volumes stay. The MongoDB members do not
restart; the app pods do, to pick up `w=majority` in `MONGO_URI`. Helm removes
the arbiter StatefulSet, but the replica-set config still lists it.

**Finish right after `helm upgrade`.** Until the arbiter is removed, the set
counts it as a voter that never answers: if any one member is down, there is no
primary and every write stops. Durable agent runs also stay off until then
(`GET /api/v1/health` answers `agentHarness.reason: arbiter`).

Run the commands below on the primary. `<release>-mongodb-0` is the primary
unless a failover happened; `db.hello().primary` on any member names it, and
`rs.reconfig` and `rs.remove` fail with `NotWritablePrimary` anywhere else.
Define this once in your shell, with the primary's pod:

```bash
on_primary() {
  kubectl exec -n <ns> <release>-mongodb-0 -- mongosh -u root -p "$MONGO_ROOT_PASSWORD" \
    --authenticationDatabase admin --quiet --eval "$1"
}
```

1. Check that the three data members vote. Wait until `<release>-mongodb-2`
   is `SECONDARY` (`on_primary 'rs.status().members.forEach(m => print(m.name, m.stateStr))'`),
   then list the config:

   ```bash
   on_primary 'rs.conf().members.forEach(m => print(m.host, "votes:", m.votes, "priority:", m.priority))'
   ```

   Each of the three `<release>-mongodb-N` hosts must show `votes: 1`. A new
   member whose first copy took longer than the image waits keeps `votes: 0`
   and `priority: 0`, and it is not given its vote later. Give it the vote:

   ```bash
   on_primary 'c = rs.conf(); x = c.members.find(m => m.host.startsWith("<release>-mongodb-2.")); x.votes = 1; x.priority = 1; rs.reconfig(c)'
   ```

2. Remove the arbiter:

   ```bash
   on_primary 'rs.remove("<release>-mongodb-arbiter-0.<release>-mongodb-arbiter-headless.<ns>.svc.cluster.local:27017")'
   ```

3. Run the check of step 1 again: three hosts, each with `votes: 1`, and no
   arbiter.

### Standalone MongoDB to a replica set

Releases installed from the old standalone `values-local.yaml` keep their data
in a PVC named `<release>-mongodb`. Switching that release to a replica set
would make Helm delete the PVC, so the upgrade stops with one of:

- `PVC <release>-mongodb holds data from a standalone MongoDB ...` (this chart)
- `PASSWORDS ERROR: ... "mongodb-replica-set-key"` (Bitnami: an upgrade must be given the key)

To stay standalone, add `--set mongodb.architecture=standalone` (durable agent
runs stay unavailable). To convert, move the data across:

```bash
NS=<ns>; REL=<release>; PW=<mongodb.auth.rootPassword>
# 1. Back up (this file is your restore point).
kubectl exec -n $NS deploy/$REL-mongodb -- mongodump --quiet --archive --gzip \
  -u root -p "$PW" --authenticationDatabase admin > pipeshub-mongo.archive.gz
# 2. Remove the standalone Deployment and its PVC.
kubectl delete -n $NS deployment $REL-mongodb
kubectl delete -n $NS pvc $REL-mongodb
# 3. Upgrade once with a replica-set key; later upgrades read it from the secret.
helm upgrade $REL . -n $NS -f values-local.yaml <your usual --set flags> \
  --set mongodb.auth.replicaSetKey="$(openssl rand -hex 32)"
# 4. Restore into the new primary, then restart the app.
kubectl wait -n $NS --for=condition=Ready pod/$REL-mongodb-0 --timeout=300s
kubectl exec -i -n $NS $REL-mongodb-0 -c mongodb -- mongorestore --quiet --archive --gzip --drop \
  -u root -p "$PW" --authenticationDatabase admin < pipeshub-mongo.archive.gz
kubectl rollout restart -n $NS deployment/$REL-pipeshub-ai
```

## Open-file limits

mongod and Qdrant keep the open-file limit they are started with. Where containerd runs with systemd's defaults
that is 1024 soft (and 524288 hard), and mongod at 1024 stops accepting connections and then crashes once its
collections, indexes and client connections pass it. The chart's own MongoDB (`mongodb.builtin`) and Qdrant
containers raise their soft limit before the server starts, to `mongodb.builtin.openFiles` (64000) and
`qdrant.openFiles` (50000); that needs no privilege while the node's hard limit is at least that high. When it is
lower the container says so on stderr (`open files: the hard limit is ...`) and starts on the hard limit: raise
`LimitNOFILE` of the node's container runtime.

The other stores raise their own soft limit to the hard one at startup (Redis to what `maxclients` needs, the
JVM for Neo4j, Kafka and ZooKeeper, arangod, etcd), so they need only the node's hard limit.

The Bitnami MongoDB subchart (`mongodb.enabled`, the default) is vendored unchanged and does not raise the
limit: its mongod runs on the node's soft limit. Check what a pod really has, for any store:

```bash
kubectl exec <pod> -- sh -c 'grep "open files" /proc/1/limits'
```

## Message broker: Redis Streams or Kafka

`messageBroker.type` is `redis` (Redis Streams on the Redis store, the default) or `kafka` (a Kafka StatefulSet and
ZooKeeper), or `postgres` for the app's PostgreSQL runtime (nothing is deployed for it by this value); any other value is refused. The local preset (`values-local.yaml`, what
`deployment/helm/local-setup-kind-cluster.sh` installs) uses Redis, so a local install runs no Kafka or ZooKeeper
pods. To run Kafka there: `--set messageBroker.type=kafka` (the `kafka` and `zookeeper` sections of the preset then
apply, and the kind script waits for them as well).

Redis then holds queued work, not a cache. The preset's Redis sets `maxmemory-policy noeviction` and a `maxmemory`
(768mb) below its memory limit (1536Mi), so a backlog makes Redis refuse writes instead of dropping queued events or
being OOM-killed. If you override `redis.commonConfiguration`, keep those two lines and keep `maxmemory` below
`redis.master.resources.limits.memory`.

**Upgrading a release that runs Kafka.** An upgrade whose values now say `redis` is refused while the release's Kafka
StatefulSet exists: events still queued in Kafka would never be read, and moving an existing release from Kafka to
Redis Streams is not supported yet. Keep Kafka by adding `--set messageBroker.type=kafka` to the upgrade. Nothing is
changed when the upgrade is refused. `--reuse-values` and `--reset-then-reuse-values` (Helm 3.14 or later) keep a `type=kafka` the release was installed with; a new values file, such as this chart's `values-local.yaml`, needs the flag. `messageBroker.type` is read in any case (`Redis`, `KAFKA`) and rendered lowercase.

The check reads the live StatefulSet with Helm's `lookup`, which works on `helm install`/`helm upgrade` (and
`--dry-run=server`) but returns nothing under `helm template`, `helm install --dry-run=client`, and tools that
render with `helm template` such as Argo CD. In those the chart cannot see the release, so the check does not run:
set `messageBroker.type=kafka` in your values for a release that runs Kafka, and do not rely on the render to refuse.

## Redis: standalone, self-hosted cluster, or AWS MemoryDB

By default the chart deploys the bundled Bitnami `redis` subchart in
`replication` mode (`redis.mode: standalone`) — no extra configuration
needed.

To point at ElastiCache with cluster mode disabled (one primary, automatic
failover, and a primary endpoint the app can use as a normal Redis), skip
in-cluster Redis and set the host. Celery uses the same endpoint:

```bash
helm upgrade --install pipeshub-ai ./deployment/helm/pipeshub-ai \
  ... \
  --set redis.enabled=false \
  --set redis.builtin.enabled=false \
  --set redis.mode=standalone \
  --set redis.external.enabled=true \
  --set redis.external.host=master.my-redis.abc.use1.cache.amazonaws.com \
  --set redis.clientTls.enabled=true \
  --set redis.auth.password="<the AUTH token>"
```

To point at a self-hosted Redis Cluster or AWS MemoryDB instead, skip the
bundled subchart and give the app the external endpoints. Cluster mode has
no Celery transport, so also set `celery.brokerUrl` to a standalone Redis:

```bash
helm upgrade --install pipeshub-ai ./deployment/helm/pipeshub-ai \
  ... \
  --set redis.enabled=false \
  --set redis.mode=cluster \
  --set redis.external.enabled=true \
  --set redis.external.clusterEndpoints="my-cluster.abcdef.memorydb.us-east-1.amazonaws.com:6379" \
  --set redis.clientTls.enabled=true \
  --set redis.auth.password="<the cluster/MemoryDB AUTH token>"
```

| Value | Purpose |
|---|---|
| `redis.enabled` | Set `false` to skip deploying the Bitnami subchart entirely (wired via `condition: redis.enabled` in `Chart.yaml`). Leave `true` for the default bundled Redis. |
| `redis.mode` | `standalone` (default) or `cluster`. Any other value is resolved via `redis.providerModule`, e.g. an enterprise-only MemoryDB provider that adds IAM auth rotation. |
| `redis.external.enabled` / `redis.external.host` | Standalone primary, such as ElastiCache with cluster mode disabled. Requires `redis.mode=standalone`. Do not set `clusterEndpoints` as well. |
| `redis.external.clusterEndpoints` | External Redis Cluster or MemoryDB. Comma-separated `host:port` list. Requires a cluster-capable `redis.mode`. |
| `redis.clientTls.*` | TLS for the app's client connection to `redis.external.host` or `redis.external.clusterEndpoints`. Deliberately not named `redis.tls` — that key is reserved by the Bitnami subchart for its own in-cluster server TLS and configures a different thing. |
| `redis.keyNamespace` | Prefix applied inside key builders (not a client-level prefix) so multiple releases/tenants can share one Redis/MemoryDB. Covers the config KV store and its invalidation channel, the session/app cache, the accessible-records cache, retry counters, leases, and the BullMQ crawling queue. It does **not** cover Redis Streams topic or consumer-group names, so setting it together with `MESSAGE_BROKER=redis` is **rejected at startup** rather than silently letting two releases consume each other's messages. Use a separate Redis per deployment for the stream broker, or `MESSAGE_BROKER=kafka`. |
| `redis.clusterScaleReads` | `master` (default) \| `slave` \| `all` — cluster-mode read distribution. |
| `redis.providerModule` | npm/Python module path for a `REDIS_MODE` this chart doesn't know natively (enterprise providers). |
| `celery.brokerUrl` / `celery.resultBackend` | Celery has no Redis Cluster transport; required whenever `redis.mode` isn't `standalone` — point these at a plain standalone Redis (can be a small dedicated instance, does not need to be the same backend as the KV/cache/streams Redis). |

Redis Cluster and MemoryDB never support `SELECT` (`REDIS_DB`); it is only
honoured when `redis.mode` is `standalone` (and a non-standalone `redis.mode` requires `redis.external.enabled=true` — the bundled subchart is a replication deployment, not a Redis Cluster). Use `redis.keyNamespace` for
isolation instead.

## Qdrant API key

Qdrant and the app share one API key, stored as `qdrant-api-key` in the
release Secret. The chart has no default for it. With chart-created secrets
(the inline mode) it refuses to render unless `qdrant.apiKey` is set, and it
refuses the old shared defaults (`api_key`, `qdrant`, `your_qdrant_api_key`,
`your_qdrant_secret_api_key`). ArangoDB likewise refuses `arango.auth.rootPassword=root`.

Generate the key once and keep it with your other secrets:

```bash
openssl rand -hex 32
```

On a later `helm upgrade` against the cluster you may leave `qdrant.apiKey`
unset: the chart reuses the key already in `<release fullname>-secrets`
(or `pipeshub-ai-secrets` for the release name used above). `helm template`,
`--dry-run=client` and Argo CD cannot read the cluster, so they need the
key in values every time.

### Upgrading a release that still uses `api_key`

Inline-mode releases (the default `secretManagement`) installed from earlier
chart versions without `qdrant.apiKey` run with the public default `api_key`.
The first upgrade to this chart fails until you set a new key. Releases on
`existingSecrets` or `externalSecrets` upgrade without one; rotate the key in
your secret store as described at the end of this section. Qdrant stores no data under the key; it only checks it on each
request, so collections stay readable after the change.

The commands below use `--reset-then-reuse-values` (Helm 3.14 or later). On an older Helm, pass your values files and
`--set` flags instead.

In inline mode, both the Qdrant StatefulSet and the app Deployment carry a
`checksum/qdrant-api-key` annotation, so changing the key restarts both. Until
both have restarted, requests made with the old key to a pod that has the new
one fail with 401. To avoid that window, stop the app first:

```bash
KEY="$(openssl rand -hex 32)"   # store it before continuing

# 1. App stopped, and its pods gone: a terminating pod still holds the old key.
#    kubectl, not helm: this chart refuses to render while the release holds
#    `api_key`.
kubectl scale deployment/pipeshub-ai -n <namespace> --replicas=0
kubectl wait --for=delete pod -n <namespace> --timeout=10m \
  -l app.kubernetes.io/instance=pipeshub-ai,app.kubernetes.io/component=main

# 2. Qdrant restarted on the new key, app still stopped
helm upgrade pipeshub-ai ./deployment/helm/pipeshub-ai --reset-then-reuse-values \
  --set qdrant.apiKey="$KEY" --set replicaCount=0
kubectl rollout status statefulset/pipeshub-ai-qdrant -n <namespace>

# 3. App back, with your usual replicaCount
helm upgrade pipeshub-ai ./deployment/helm/pipeshub-ai --reset-then-reuse-values \
  --set replicaCount=<n>
```

If you set `replicaRange`, clear it in step 2 as well (`--set replicaRange.min= --set replicaRange.max=`), so the
Deployment renders 0 pods. In step 3, scale the app back up first (`kubectl scale deployment/pipeshub-ai -n <namespace>
--replicas=<n>`), then set the range again: with a range the chart keeps the pod count the Deployment has, and an
autoscaler does not scale a Deployment up from zero.

A single `helm upgrade --set qdrant.apiKey="$KEY"` also works if a short burst
of failed indexing and search requests is acceptable.

The services pick up the new key on the first start. The app pod receives it
as `QDRANT_API_KEY`. The Node.js process writes it to the KV store
(`/services/qdrant`) during startup, before its health check passes. The
Python services start only after that check, and read the key once when they
connect to Qdrant. There is no KV migration to run. The KV entry is shared by
every app pod, and an old pod that is still running can write its old key back
when certain admin requests reach it. Stopping the app first, as above, avoids
pods with mixed keys.

`helm rollback` restores the previous Secret, and the annotation restarts both
sides again.

With `existingSecrets` or `externalSecrets` the chart neither reads nor checks
the key, and adds no checksum annotation. After rotating the key there, restart
both sides yourself:

```bash
kubectl rollout restart statefulset/pipeshub-ai-qdrant deployment/pipeshub-ai -n <namespace>
```

## Rolling updates of the app

An upgrade that changes the app pod template starts the new pod first and removes the old one only when the new one is Ready:
`maxUnavailable` is always 0 and `maxSurge` at least 1 (`rollingUpdate.maxSurge`, default 1; 0, 0.0, -0.0, +0 and `0%` become 1, and
`rollingUpdate.maxUnavailable` is not used). With a surge of 0 and `maxUnavailable: 1`, an app that runs one pod loses its only
Ready pod first, and its address answers 503 until the new pod has started (about 3 minutes on a node that must pull the image).

The cost is room for one more app pod while the rollout runs: an app pod requests about 6 CPU (app 2, Docker-in-Docker 4), so the
node group must be able to add a node. Without room the new pod stays Pending and the rollout waits while the old pods keep
serving. A pod count held by an autoscaler (`replicaRange`) is unaffected: the autoscaler adds pods to the Deployment, and the
surge pod is on top of its count.

While the old and the new pod both run, a sync may still be running in the old one. The chart sets `PIPESHUB_APP_MAX_PODS` (the
most app pods plus the surge pods) so the new pod's start-up check leaves alone a sync whose progress is still moving, and marks
failed only one with no progress for the stale window (`CONNECTOR_SYNC_STALE_AFTER_SEC`, 30 minutes), as it does with several pods.
A sync started in the same pod is the exception: when the app container restarts after a crash, its one connectors process is gone,
so the sync it left is marked failed and resumed at once. On a release of one app pod (`PIPESHUB_APP_MAX_REPLICAS` 1), a sync another
pod started whose progress has not moved for 5 minutes is marked failed and resumed then: a running sync moves its progress every
minute, so that pod has been replaced and is gone.

When the app pod mounts a disk of its own, the values are used as given: a ReadWriteOnce app volume (`persistence.enabled` without
`ReadWriteMany` in `persistence.accessModes`), `sandbox.dind.storage.existingClaim` while the DinD sidecar runs in the app pod
(not broker mode), or a `persistentVolumeClaim` in `volumes` or `extraVolumes` (any claim counts, as the chart cannot read its
access mode). A new pod on another node cannot attach the disk while the old pod holds it, so a forced surge would wait forever.
They are also used as given when a release of at most one app pod keeps a data volume, even a ReadWriteMany one: that is how one
pod keeps local blob storage, which the app allows only while one pod serves, so a forced surge would have two pods serve the same
files. To release the disk (or the files) first, set `rollingUpdate.maxSurge: 0` and `rollingUpdate.maxUnavailable: 1`; the app
is then down until the new pod is Ready. To roll without downtime, leave the defaults (one pod, a ReadWriteMany volume), use a
ReadWriteMany class with more than one pod, or turn `persistence` off.

On EKS behind the AWS Load Balancer Controller (`values-eks.yaml`, `ingress.albHealthCheck: true`), the load balancer checks every
target group, the connector's 8088 included, on the pod's port 3001 (with `target-type: ip`; instance targets keep the
controller's port) at the app's readiness path: the one the kubelet uses for the
image (`/api/v1/health/ready` when `image.capabilities` lists `ready-probes`, otherwise `/api/v1/health`). It marks a target
healthy after two checks 10 seconds apart. An `alb.ingress.kubernetes.io/healthcheck-path` or `-port` in `ingress.annotations` wins.
Label the namespace so a new pod is Ready only when the load balancer also finds it healthy, before the rollout, because the
label is read when a pod is created:

```bash
kubectl label namespace <namespace> elbv2.k8s.aws/pod-readiness-gate-inject=enabled
```

## Which stores a release uses

The chart names every store to the app, so a new default in the application never moves a release to an empty store.
The graph database, key-value store, broker and Redis mode are in the pods' `env`. The document store (`DOC_STORE`),
vector store (`VECTOR_DB_TYPE`), `REDIS_DB` and `REDIS_KV_PREFIX` come from the `<fullname>-store-defaults`
ConfigMap, which the pods read before `extraEnvFrom`: an `extraEnv` or `extraEnvFrom` entry of the same name wins.
The sandbox broker reads the app's configuration store but gets neither, so with `config.sandboxMode=broker` keep the
default `REDIS_DB` and `REDIS_KV_PREFIX`.
The crawl scheduler is not named: unless you set `CRAWL_SCHEDULER`, it follows `redis.mode`, except that with
`PIPESHUB_STORE=postgres` it is `postgres`.
Do not change which store a running release uses without moving its data first.

The app does not start an existing install on a Redis that holds none of its settings (no `/services/secretKeys`, while
the database holds an organisation): a changed `REDIS_DB` or `REDIS_KV_PREFIX`, another Redis, settings still in an etcd
that was not reached, lost Redis data, or a database restored without it. The log says how to go on in each case. To
start with empty settings on purpose, set the printed `PIPESHUB_STORES_CHANGE=empty-...` through `extraEnv` (where the
store record says the settings are in etcd, the printed `move-...` code instead). Scale the app to 0 pods before that upgrade,
and remove the setting after the start: a pod that does not share the data volume accepts the same code again.

The app also records the stores it runs on in `stores.record` on its data volume, once an organisation exists, and
refuses to start on others, printing a code. After moving the data, set `PIPESHUB_STORES_CHANGE` to that code through
`extraEnv`. This does not notice a move to another, empty server of the same kind, and with
`persistence.enabled: false` the record does not survive the pod. Only the app pod checks it.

The app starts without comparing the stores when `stores.record` is missing, cannot be read, or was written by a newer
release; the last two are logged and the file is left as it is. Stores changed before the first start on a release
with the record are not noticed.

## Upgrading Qdrant

The chart runs Qdrant `v1.20.2-unprivileged`. Qdrant converts its storage one minor release at a time and has no
downgrade: 1.17 refuses storage that 1.16 has not moved off RocksDB, and 1.18 removes RocksDB
([Qdrant upgrades](https://qdrant.tech/documentation/upgrades/)). A release on an older Qdrant (1.15 before this
chart) therefore steps through the latest patch of every minor in between, waiting at each step until every Qdrant
pod is Ready. With a replication factor of 2 (the chart's default for more than one replica) Qdrant serves
throughout; a single replica is down while its pod restarts. Neither Qdrant nor its own Helm chart walks the steps
for you, so the loop below does: it reads the release the StatefulSet runs and upgrades one minor at a time from
there.

```bash
NS=pipeshub REL=pipeshub-ai
FLAGS=(-f my-values.yaml)   # the -f files and --set values you install with
# A run stopped after helm upgrade but before its rollout finished has the next template applied already: wait for
# it, so the release read below is the one the pods run, not one they have yet to reach.
running="$(kubectl -n "$NS" rollout status "statefulset/$REL-qdrant" --timeout=2h >&2 &&
  kubectl -n "$NS" get statefulset "$REL-qdrant" \
  -o jsonpath='{.spec.template.spec.containers[?(@.name=="qdrant")].image}')"
from="$(printf '%s' "$running" | sed -n 's/.*:v\{0,1\}1\.\([0-9]*\)\..*/\1/p')"
echo "running $running (minor ${from:?not a Qdrant 1.x tag})"
for step in v1.16.3-unprivileged@sha256:9dfabc51ededc48158899a288a19a04de1ab54a11d8c512e1c40eebbd5e2bc92 \
            v1.17.1-unprivileged@sha256:9ccb41c57d4297b082bfadeeb985359234c0497e6456a11b824a63a0e7a9cf65 \
            v1.18.3-unprivileged@sha256:affb67e1d6f2f93d7d20b90d238a7d4b974d36351c162e73bda794e4b2e03483 \
            v1.19.2-unprivileged@sha256:efb96a9425a90d2d5a1a0a474156280df1892dcdf1af3e8515bd2589b1bfd88b \
            v1.20.2-unprivileged@sha256:f60765106f26981dabc593d88fe4d0c8138893442c7c59d62257390891b65277; do
  minor="${step#v1.}"; minor="${minor%%.*}"
  # From the minor already running: that release is applied again first, so every pod runs this chart's guard and
  # readiness probe before any newer release is submitted.
  [ "$minor" -ge "$from" ] || continue
  helm upgrade "$REL" deployment/helm/pipeshub-ai -n "$NS" "${FLAGS[@]}" \
    --set qdrant.image.tag="${step%@*}" --set qdrant.image.digest="${step#*@}" || break
  kubectl -n "$NS" rollout status "statefulset/$REL-qdrant" --timeout=2h || break
  if [ "$minor" -eq 16 ]; then
    # 1.17 opens only storage 1.16 has moved off RocksDB: every pod's volume must record that move before 1.17 is
    # submitted, or one replica could reach 1.17 while another is refused.
    release="${step#v}"; release="${release%%-*}"
    # A failed or empty lookup would check no pod at all and let 1.17 through: stop unless it names a pod count.
    replicas="$(kubectl -n "$NS" get statefulset "$REL-qdrant" -o jsonpath='{.spec.replicas}')" \
      || { echo "could not read the Qdrant replica count; run this again" >&2; break; }
    case "$replicas" in
      ''|*[!0-9]*|0) echo "unexpected Qdrant replica count '$replicas'; run this again" >&2; break ;;
    esac
    # Counted in the shell, not with $(seq ...), whose failure or short output would leave pods unchecked; and 1.17
    # goes ahead only if the number of pods checked is the replica count.
    undrained=""; checked=0; i=0
    while [ "$i" -lt "$replicas" ]; do
      kubectl -n "$NS" exec "$REL-qdrant-$i" -c qdrant -- sh -c \
        '[ "$(head -n 1 /qdrant/storage/.pipeshub-qdrant-drained 2>/dev/null)" = "$1" ]' _ "$release" \
        || undrained="$undrained $REL-qdrant-$i"
      checked=$((checked + 1)); i=$((i + 1))
    done
    [ "$checked" -eq "$replicas" ] || { echo "checked $checked of $replicas Qdrant pods; run this again" >&2; break; }
    [ -z "$undrained" ] || { echo "not yet moved off RocksDB:$undrained; wait for those pods to become ready, then run this again" >&2; break; }
  fi
done
```

On EKS, for a release that `deploy.sh` or `install.sh` installed, use
`FLAGS=(--reset-then-reuse-values --set qdrant.storageGuard.checkRunningImage=true)` (Helm 3.14 or later). The second flag
turns the check below on again after a step back that turned it off, which would otherwise stay stored. The scripts also set values that are in no file, and `values-eks.yaml` alone would undo
`values-eks-single-az.yaml`, which keeps the load balancer internal. The two `qdrant.image` values then stay stored:
clear them after the last step with `--set qdrant.image.tag=null --set qdrant.image.digest=null` on the next upgrade.
If you kept the app stopped with `replicaCount=0`, that stays stored as well: set `replicaCount` to your usual number in
that upgrade, and check that the app pods start.

Otherwise use your values files, not `--reuse-values`: that flag replaces this chart's defaults with the previous chart's,
so settings this chart added are missing (Helm 3.14+ has `--reset-then-reuse-values`, which keeps them). After the
last step, later upgrades need no `qdrant.image` flags. The app is upgraded at the first step and runs against each
release in between; it reads the server's version and uses only what that release supports.

Take a volume snapshot of every Qdrant PVC first. Compare each collection's exact point count
(`POST /collections/{name}/points/count` with `{"exact": true}` and the API key) before the first step and after
the last; they should match. The counts are comparable only if nothing writes vectors in between, so keep the app
stopped for the whole walk: add `--set replicaCount=0` to every step, scale it to
0 before the first count (`kubectl scale deployment/<release> -n <namespace> --replicas=0`), and upgrade once more
with your usual values after the last count. With `replicaRange` set, the chart keeps the live count of 0 and an
autoscaler does not scale up from zero, so scale the Deployment back up yourself (`kubectl scale ... --replicas=<n>`). Do not stop on a difference at a step in between: 1.18.3 has counted
fewer points than 1.17.1 and 1.19.2 on the same storage.

Two checks keep a release from skipping a step:

- **At `helm upgrade`,** the chart reads the image the release's Qdrant StatefulSet runs (Helm `lookup`) and
  fails the upgrade, before anything changes, when the new image is an older minor or more than one minor newer.
  The message names the next step's tag and digest. A plain `helm upgrade` of a release on Qdrant 1.15 therefore
  stops there and points to the loop. `helm template`, a client-side `--dry-run` and GitOps controllers such as
  Argo CD cannot read the cluster and skip this check; a tag that names no release (a mirror's own tag, a digest
  alone) skips it too. `qdrant.storageGuard.checkRunningImage: false` turns it off.
- **On every Qdrant start,** a `qdrant-storage-guard` init container (`files/qdrant-storage-guard.sh`, the same
  script Compose runs) checks the pod's volume. It keeps the release that last started on the volume in
  `/qdrant/storage/.pipeshub-qdrant-version`, and the Qdrant container's readiness probe (the same script with
  `--record-opened`, ready while `/readyz` answers 200) records in `/qdrant/storage/.pipeshub-qdrant-opened` the
  release that finished opening it. The probe writes the record before it reports the pod ready, so once
  `kubectl rollout status` returns, the release is recorded and the next step may start (except in recovery mode,
  below, which reports ready and records nothing). Qdrant 1.16.3 answers `/readyz` before it has moved the storage
  off RocksDB, which 1.17.1 needs finished, so on 1.16 the probe also waits until no segment holds RocksDB data (an
  `.sst` file or a non-empty RocksDB log): the pod stays not ready, and the loop's `rollout status` waits, until then.
  The probe scans only until it has recorded that, so a pod that is ready stays ready without scanning again. The record alone is not trusted for that move: when a
  later release is to start on a volume at 1.16, the init container scans the volume itself and refuses while
  RocksDB data remains, so a record written by an earlier chart's probe, or a loop rerun that finds the StatefulSet
  already on 1.16 and goes straight to 1.17.1, cannot start 1.17 on storage 1.16 has not finished. Readiness on 1.16 requires a third record,
  `/qdrant/storage/.pipeshub-qdrant-drained`, which only a successful scan by this chart's guard writes: an opened
  record an older chart's probe wrote, without scanning, is not taken as proof of the move. The probe never scans
  inline: it starts the scan beside itself and answers not ready until the scan has recorded the drain, so a volume that
  takes longer to scan than `qdrant.readinessProbe.timeoutSeconds` still becomes ready once the scan ends. The loop above
  checks that record on every pod before it submits 1.17.1. If a 1.17.1 start is refused anyway (a pod in
  `Init:CrashLoopBackOff` whose guard log names RocksDB, for example after an upgrade outside the loop), go back to
  1.16.3. The StatefulSet then names 1.17.1, so the chart's upgrade check would refuse the step back: turn it off for
  that one upgrade, then run the loop again:

  ```bash
  helm upgrade "$REL" deployment/helm/pipeshub-ai -n "$NS" "${FLAGS[@]}" \
    --set qdrant.image.tag=v1.16.3-unprivileged \
    --set qdrant.image.digest=sha256:9dfabc51ededc48158899a288a19a04de1ab54a11d8c512e1c40eebbd5e2bc92 \
    --set qdrant.storageGuard.checkRunningImage=false
  ```

  A pod whose volume Qdrant 1.17.1 has already opened is never taken back: its guard refuses 1.16.3 on a volume that
  records a newer release, and the loop's drain check keeps any pod from reaching 1.17.1 while another still needs 1.16.

  The guard refuses an image older than the started release (an older patch
  included), more than one minor newer, or one minor newer than a release that started and never became ready
  (its migration may be half done); the pod then stays in `Init:CrashLoopBackOff` and
  `kubectl logs <pod> -c qdrant-storage-guard` says why. The StatefulSet updates one pod at a time and waits for it,
  so the other replicas keep serving on the release they run.

  To recover, set `qdrant.image` back to the release the message names (or step as above). With
  `qdrant.orderedStartup: true` (ordered pod management) also delete the refused pod, not its PVC: the StatefulSet
  keeps waiting for a pod that failed under the old template, and only a new pod picks up the restored one
  ([StatefulSet forced rollback](https://kubernetes.io/docs/concepts/workloads/controllers/statefulset/#forced-rollback)).
  If the refused template was applied without the `helm upgrade` check (a GitOps controller, `helm template`), the
  StatefulSet now names the newer image and the check refuses the step back as a downgrade: pass
  `--set qdrant.storageGuard.checkRunningImage=false` for that one upgrade. The init container still checks the
  volume itself.
  With `--reset-then-reuse-values` the `false` stays stored: add `--set qdrant.storageGuard.checkRunningImage=true` to the
  next upgrade.

  Recovery mode (`QDRANT__STORAGE__RECOVERY_MODE` in `qdrant.env`, or `QDRANT_ALLOW_RECOVERY_MODE: "true"`, with
  which the image's entrypoint enters it on its own after an out-of-memory kill during start-up) reports the pod
  ready without opening the collections, so it records no finished open: the loop's next step is refused and its rollout waits until the
  timeout. `QDRANT_ALLOW_RECOVERY_MODE: "true"` suppresses the record even when Qdrant starts normally, because the probe
  cannot tell a normal start from one the entrypoint switched to recovery. So while it is set, no release is ever
  recorded as finished and the next minor step is always refused. Before you step on, remove both settings, let the
  current release start and become ready, and confirm that `/qdrant/storage/.pipeshub-qdrant-opened` names it. A volume with
  collections and no record predates the guard and is taken to be Qdrant 1.15, which only a 1.15 or 1.16 image may
  open. If a later release already opened it (for example a release upgraded before the guard existed), set
  `qdrant.storageGuard.unmarkedVersion` to that release; it is read only while the volume has no record.

Qdrant's own clients talk to 1.20 unchanged; from 1.20 the nodes authenticate to each other with the release's API
key, which the chart already sets (a cluster holding only a read-only key would lose peer traffic).

### Qdrant and io_uring

From 1.19 Qdrant reads its on-disk structures through io_uring (`QDRANT__STORAGE__PERFORMANCE__IO_URING: auto` in
`qdrant.env`), which issues a query's disk reads together instead of one page fault at a time. The container
runtime's default seccomp profile usually refuses the io_uring calls, and Qdrant then reads through mmap without a
log line; under `hardened` the pod runs that default profile. To allow io_uring:

> [!WARNING]
> The chart's io_uring profiles are for nodes running **Linux 5.1 or later only**. The OCI format cannot make a rule
> depend on the kernel version, so the profiles hold Docker's per-kernel rules as they apply from 5.1 up, including
> `ptrace`, `process_vm_readv` and `process_vm_writev`. Docker allows these only on kernels where `ptrace` cannot
> bypass seccomp. **The chart does not check the node's kernel.** Before you set `qdrant.ioUring.localhostProfile`,
> make sure Qdrant can be scheduled only on 5.1+ nodes (with `qdrant.nodeSelector` on a node label, or an admission
> policy). On an older node, keep the runtime's default profile.

1. Put the chart's profile for the node's architecture, `seccomp/qdrant-io-uring-amd64.json` or
   `seccomp/qdrant-io-uring-arm64.json` (Docker's default profile plus `io_uring_setup`, `io_uring_enter` and
   `io_uring_register`, in the OCI format the runtime reads), on every node Qdrant may run on, which must run
   Linux 5.1 or later (where io_uring exists), under the kubelet's
   seccomp root: usually `/var/lib/kubelet/seccomp/qdrant-io-uring.json`. Do not copy Compose's
   `deployment/docker-compose/seccomp/qdrant-io-uring.json` instead: it is in Docker's format, whose
   per-capability and per-architecture conditions containerd drops, so it would allow every call they gate. A node
   image or DaemonSet that lays down files, or the
   [Security Profiles Operator](https://github.com/kubernetes-sigs/security-profiles-operator), can do it; the
   chart does not, since writing to the node takes a privileged pod. `deployment/helm/tests/seccomp_oci.py`
   regenerates the chart's files from Compose's. The OCI format has no kernel condition, so the files hold Docker's
   per-kernel rules as they apply from 5.1 up (`ptrace` and `process_vm_*` are allowed, as Docker allows them from
   4.8); on an older kernel keep the runtime's default profile.
2. Set `qdrant.ioUring.localhostProfile=qdrant-io-uring.json` (the path under the seccomp root). A
   `qdrant.securityContext.seccompProfile` of your own wins over it: remove that, or make it `type: Localhost` with
   this `localhostProfile` yourself.

Only the Qdrant container gets the profile; the rest of its securityContext is unchanged, and Pod Security
`restricted` allows a Localhost profile. A node without the file cannot start the pod (`CreateContainerError`), so
pin Qdrant to prepared nodes with `qdrant.nodeSelector` if not every node has it. Some node images also turn
io_uring off in the kernel (`/proc/sys/kernel/io_uring_disabled` set to 2); neither this profile nor `Unconfined`
changes that.
`docs/deployment/vector-db-sizing.md` ("Disk and io_uring") shows how to check that Qdrant uses it.

### Vector storage settings

`vectorDb.*` sets the layout, autotune and traffic variables Compose passes to the app (`VECTOR_STORAGE_PRESET`,
`VECTOR_QUANTIZATION`, `VECTOR_MEMORY_*`, `VECTOR_STORAGE_AUTOTUNE*`, `VECTOR_*_CONCURRENCY`,
`QDRANT_OVERSAMPLING`, `QDRANT_WAL_CAPACITY_MB`, `QDRANT_MAX_SEGMENT_SIZE_KB`, `QDRANT_DENSE_DATATYPE` and the rest; `values.yaml` names each). An empty value leaves the variable unset and the
code's default applies, and this release's defaults differ from the last one's in three ways, even if you set nothing:
a collection created on Qdrant 1.19 or later gets the balanced layout (TurboQuant 2-bit pinned, HNSW cached) instead
of int8; a new collection stores its dense vectors as float16 instead of float32 (half the disk for them;
`vectorDb.qdrantDenseDatatype: float32` keeps float32); and the autotuner (`vectorDb.autotune.mode`, `auto` by default) may move an existing collection to a lighter
layout, one step at a time, when the memory report says Qdrant is short of memory. Existing collections are otherwise
not rewritten, and keep the datatype they were created with. Set `vectorDb.autotune.mode: plan` to only log what it would do, or set a layout to fix your own (the
autotuner never overrides it); `docs/deployment/upgrading-vector-storage.md` has the details. Size `qdrant.resources.limits.memory`
from `docs/deployment/vector-db-sizing.md`; the chart passes it to the app as `QDRANT_MEMORY_LIMIT`, which the
memory report and the layout autotuner (`docs/deployment/vector-storage-autotune.md`) compare the index with.

## External stores

Each store is bundled by default. To use one you run, turn the bundled one off, set its `external` block and give
the chart a Secret you created; the chart renders no password for it.

| Store | Set | Secret keys |
| --- | --- | --- |
| MongoDB | `mongodb.enabled=false`, `mongodb.builtin.enabled=false`, `mongodb.external.{enabled,existingSecret}` | `mongodb-uri` (the whole URI) |
| Redis | `redis.enabled=false`, `redis.builtin.enabled=false`, `redis.external.{enabled,host,existingSecret}`, `redis.auth.password=""` | `redis-password` |
| Neo4j | `neo4j.enabled=false`, `neo4j.external.{enabled,uri,existingSecret}`, TLS on (`neo4j.external.tls.enabled`) | `neo4j-password` |
| Qdrant | `qdrant.external.{enabled,host,existingSecret}`, TLS on (`qdrant.external.tls.enabled`) | `qdrant-api-key` |
| Kafka | `messageBroker.type=kafka`, `kafka.external.{enabled,brokers,existingSecret}` | `username`, `password` |

TLS to an external Qdrant and Neo4j is **on by default** and verified against the public CAs, or against
`storeTls.ca` for a private one (one bundle, so put every private CA in it). Turn it off only for a server that has no
TLS, with `qdrant.external.tls.enabled=false` or `neo4j.external.tls.enabled=false`: the API key or password then
crosses the network in the clear. A bundled store's TLS settings do not carry over to an external one. A `neo4j+s://`
URI has its own TLS with the public CAs. External Redis uses TLS with `redis.clientTls.enabled=true` (off by default),
MongoDB with `mongodb+srv://` or `tls=true` in the URI (a private CA: `&tlsCAFile=/etc/pipeshub/store-tls/ca.crt`), and
Kafka by default (`kafka.external.ssl`, public CAs only). Kafka brokers must be host names or IPv4 addresses.

An external Kafka's brokers, TLS and login come from these values at every start, as one set: change any of them and
upgrade. `extraEnv` entries for `KAFKA_BROKERS`, `KAFKA_SSL`, the SASL variables or `KAFKA_CONFIG_FROM_ENV` are refused
with it, so these values are the only source. Pointing at another cluster leaves the events still queued in the old one, and its consumer offsets, behind.

The Qdrant and Neo4j TLS settings and an external Kafka need an application image that reads them: release 1.4.0 or
later. With the default `image.capabilities: auto`, a tag that names such a release has it; for a moving or custom tag, or
a digest, add `external-store-tls` (Qdrant, Neo4j) or `kafka-env-config` (Kafka) to `image.capabilities`. No release up to
1.3.0 has either, and the chart refuses those (external Qdrant and Neo4j work there with TLS off, or for Neo4j a
`neo4j+s://` URI).

The Kafka login comes from a Secret as environment variables, which running pods do not reread. To rotate without an
interruption, create a second login, put it in the Secret, restart the app's Deployments
(`kubectl -n <namespace> rollout restart deployment/<release fullname>`, and the same for parsing and any other worker
Deployments), check they connect, then revoke the old one; a new Secret named in `kafka.external.existingSecret` rolls
them by itself. Changing the password of the only login ends the old one at once, so expect failures until the restart.
With External Secrets, wait until the Secret holds the new value before restarting.

With External Secrets, an `existingSecret` that names the Secret this release creates must have each of its keys in
`remoteRefs` or `extraRemoteRefs`.

The sandbox broker gets `REDIS_DB` and `REDIS_KV_PREFIX` as the app does, from `extraEnv` or one `extraEnvFrom` source.
With several `extraEnvFrom` sources that could hold them (a source under another prefix does not count) the broker takes
them from none: if one does, set the two in `extraEnv`
(defaults `0` and `pipeshub:kv:`). The render is refused where the cluster shows that a source holds one; without
cluster access, or for a source that does not exist yet, nothing checks it. In broker mode an `extraEnv` value of
either that refers to another variable with `$(...)` is refused too.

With `networkPolicy.enabled`, a store whose address is inside `networkPolicy.clusterCidrs` needs a
`networkPolicy.extraEgress` rule. The same is needed for any external store when
`networkPolicy.appExternalEgress` is off or narrowed.

### Switching a running release

Nothing copies data. Point a new install at external stores; for an existing release, move the data yourself first,
with nothing writing while you take the final copy:

1. Note the replica count of each app and worker Deployment. Pause any autoscaler you run on them, then scale them to 0
   (`kubectl -n <namespace> scale "deployment/<release fullname>" --replicas=0`, and the same for parsing and any other
   worker Deployments). Leave the stores running and do not scale them: with
   `persistentVolumeClaimRetentionPolicy.whenScaled=Delete` a StatefulSet deletes the claims of the pods it scales away,
   upgrade or not.
2. Wait until `kubectl -n <namespace> get pods` shows none of them: `scale` returns before the pods stop, and a pod that
   is shutting down can still write.
3. Copy each store you are moving.
4. Run the upgrade. It renders the replica counts of your values, so the new pods start writing at once. To check the
   external store before anything writes to it, add `--set replicaCount=0 --set parsing.replicas=0` (with `replicaRange`
   the live 0 is kept; with `podDisruptionBudget.minAvailable` set, also
   `--set podDisruptionBudget.minAvailable=null`, with `--reset-then-reuse-values` rather than `--reuse-values`, which
   puts the old value back). Once you are satisfied, upgrade again with your replica counts set:
   `--reuse-values` would keep the 0. Then resume the autoscaler. With `replicaRange` the upgrade keeps the count the
   Deployment has, which is 0 here, so scale it back up yourself. Check the data in the app.
   Render this upgrade with `--dry-run=server` before you stop the app, so that a refusal does not arrive during the
   outage.

What is written to the external store after the switch exists only there: `helm rollback` does not copy it back, so
going back later means stopping the app again and copying it back first, or losing it.

An upgrade that would move a running release off its MongoDB, Redis, Neo4j, ArangoDB or Qdrant is refused, naming
the store and the volume claims that stay, until you add `--set <store>.external.dataMoved=true` (`neo4j` for
ArangoDB). The new server otherwise starts empty, and Redis holds the stored configuration and queued events.

To return to the revision before the move, use `helm rollback`. With Helm 3 that fails for ArangoDB and for a
standalone subchart MongoDB (`no PersistentVolumeClaim with the name ... found`, although the claim is kept: Helm 3
cannot take back a claim it left behind). There use Helm 4, or go back by changing values. To go back by changing
values, copy what was written externally back first; the upgrade is refused until you set `<store>.external.dataMovedBack=true`. Each confirmation is
for one move: `dataMoved` set while the store is not external, or `dataMovedBack` while it is, is refused, so set the
old one to `false` when you switch direction (`--reuse-values` keeps it). A values file shared by several releases
confirms the move for all of them. A release whose Redis was external before this chart version is recorded only after
one upgrade with this version, so going back in that first upgrade is not asked about. Going back to the default
MongoDB replica set also needs `mongodb.auth.replicaSetKey`, as its Secret went with the subchart.

An upgrade that turns a bundled store off, for an external one or for `mongodb.builtin` or `redis.builtin`, is
refused while it would delete data: while a volume claim of that store belongs to the release and is not annotated
`helm.sh/resource-policy=keep` (a standalone Bitnami MongoDB or Redis, or the MongoDB backup claim), or while a
StatefulSet of the store has `persistentVolumeClaimRetentionPolicy.whenDeleted=Delete` or still owns one of its claims.
After the policy is `Retain`, Kubernetes removes that owner only for a pod that is ready, and never at zero replicas, so
the refusal names the command that removes it. Other changes that drop a claim,
such as turning a store's persistence or backup off while the store stays on, are not checked, and with
`allowRename=true` neither is an upgrade that leaves every store in the cluster.

`helm upgrade` reads the release's namespace, so its account needs `list` on Deployments, StatefulSets and
PersistentVolumeClaims, and on DaemonSets with `redis.external.enabled`, besides `get` on what it upgrades. With
`allowRename=true` and no external store, listing Deployments is enough. Without a permission the upgrade fails before
it changes anything, with the cluster's message, for example `persistentvolumeclaims is forbidden: User "..." cannot list
resource "persistentvolumeclaims" in API group "" in the namespace "..."`.

With External Secrets, when the external store's password goes into the release's own Secret, switch in two upgrades:
first add only its remote path and wait until the key is in the Secret, then switch. The second one is refused while the
key is missing. Give Redis, Neo4j and Qdrant a key name of their own for this (`redis.external.passwordKey`,
`neo4j.external.passwordKey`, `qdrant.external.apiKeyKey`, listed in `extraRemoteRefs`): the default name is the one the
bundled store reads, and is refused while that store runs. Moving a release to an external Kafka, from the chart's Kafka or from Redis
Streams, is refused, and so is turning an external Kafka off again: queued events are not moved. To change, install anew
on empty stores (an uninstall keeps the Redis claims, and an external Redis is untouched, so empty those too). These
Kafka refusals read the running release: Argo CD, `helm template` and other renders without cluster access are not
protected by them, and `helm rollback` runs none of them. A rollback across such a move leaves the app's stored Kafka
record on the external brokers, because it is replaced only while `kafka.external.enabled` is set; the chart has no
command to correct it, so upgrade forward again.

Where the chart can read the cluster it also refuses a Secret or key named for an external store that is not there.
With `--create-namespace`, create the namespace and the Secrets first. `helm template`, a client-side dry run and
Argo CD cannot read the cluster: there the chart renders without these checks, and it cannot check that the data was
moved, that a standalone claim is annotated, or that the Secrets exist. Check those yourself before you sync a running
release.

### Redis databases and Redis Cluster

PipesHub keeps everything it puts in Redis in one logical database. The chart sets `REDIS_DB` to 0, which every mode
accepts. Another number is deprecated and works only with `redis.mode=standalone` (another mode refuses to start),
and the Redis vector store accepts only database 0. Use `redis.keyNamespace` to separate releases, with the limit
in the Redis table below.

Redis Cluster works with `redis.mode=cluster` and `redis.external.clusterEndpoints`, with two exceptions: Celery has
no cluster transport, so `celery.brokerUrl` must name a non-cluster Redis (set `celery.resultBackend` to it too),
and `VECTOR_DB_TYPE=redis` needs a standalone Redis. The project's cluster tests cover the Python services; the Node API is not tested against a live
cluster by them.

## Secret Management Modes

The examples below show the secret flags only: add them to your install command from step 2a or 2b, in place of the
passwords it passes.

- `inline` (default): chart creates Kubernetes Secret from values
- `existingSecrets`: reference pre-created Kubernetes Secret names
- `externalSecrets`: use External Secrets Operator to create target secret

### What the bundled MongoDB and Redis need

With `existingSecrets` or `externalSecrets` the app reads its passwords from your Secret. The bundled MongoDB and Redis
charts do not unless you tell them: each would create a Secret of its own with a random password, and the app could not
sign in. Set `mongodb.auth.existingSecret` and `redis.auth.existingSecret` to the Secret the app reads. Neo4j and Qdrant
are run by this chart and read that Secret already, as do the chart's own MongoDB and Redis (`mongodb.builtin`,
`redis.builtin`).

That Secret then needs these keys:

| Key | Value |
| --- | --- |
| `secret-key` | `openssl rand -hex 32` |
| `mongodb-username` | `root` |
| `mongodb-password`, `mongodb-root-password` | the same password under both names (hex: it goes into the connection URI unescaped) |
| `mongodb-replica-set-key` | `openssl rand -hex 32` |
| `redis-password` | `openssl rand -hex 24` |
| `neo4j-password` | `openssl rand -hex 24` |
| `qdrant-api-key` | `openssl rand -hex 32`; the chart does not check its value |
| `docker-proxy-token` | `openssl rand -hex 32` (code runs through Docker beside the app pod) |
| `sandbox-broker-component-key`, `docker-proxy-broker-token` | `openssl rand -base64 32` and `openssl rand -hex 32` (sandbox broker) |

Both examples below are a new install on the [cloud preset](#2b-cloud-ha), with `BLOCK_CLASS`, `RWX_CLASS` and
`INGRESS_CLASS` set as there. Add the ingress host and URL flags from that command. They have no public address either:
create the administrator account and then publish, as in steps 2 and 3 there.

### Existing Secrets Example

```bash
kubectl create namespace pipeshub
MONGO_PASSWORD="$(openssl rand -hex 24)"
kubectl create secret generic pipeshub-secrets -n pipeshub \
  --from-literal=secret-key="$(openssl rand -hex 32)" \
  --from-literal=mongodb-username=root \
  --from-literal=mongodb-password="$MONGO_PASSWORD" \
  --from-literal=mongodb-root-password="$MONGO_PASSWORD" \
  --from-literal=mongodb-replica-set-key="$(openssl rand -hex 32)" \
  --from-literal=redis-password="$(openssl rand -hex 24)" \
  --from-literal=neo4j-password="$(openssl rand -hex 24)" \
  --from-literal=qdrant-api-key="$(openssl rand -hex 32)" \
  --from-literal=docker-proxy-token="$(openssl rand -hex 32)" \
  --from-literal=sandbox-broker-component-key="$(openssl rand -base64 32)" \
  --from-literal=docker-proxy-broker-token="$(openssl rand -hex 32)"

helm upgrade --install pipeshub-ai ./deployment/helm/pipeshub-ai \
  --namespace pipeshub \
  -f ./deployment/helm/pipeshub-ai/values-cloud.yaml \
  --set hardened=true \
  --set image.capabilities=none \
  --set securityContext.readOnlyRootFilesystem=false \
  --set sandbox.dind.enabled=true \
  --set config.sandboxMode=docker \
  --set global.storageClass="$BLOCK_CLASS" \
  --set persistence.storageClass="$RWX_CLASS" \
  --set ingress.className="$INGRESS_CLASS" \
  --set secretManagement.existingSecrets.enabled=true \
  --set secretManagement.existingSecrets.appSecretName=pipeshub-secrets \
  --set mongodb.auth.existingSecret=pipeshub-secrets \
  --set redis.auth.existingSecret=pipeshub-secrets
```

The last two lines are for the bundled MongoDB and Redis (the default, `local` and `cloud` presets); the render refuses
without them. See [The bundled MongoDB and Redis](#the-bundled-mongodb-and-redis).

### External Secrets Example

The operator writes the keys above into `<release fullname>-secrets` (`pipeshub-ai-secrets` here), and MongoDB and
Redis are pointed at it. Leave `targetSecretName` unset: MongoDB, Redis and Neo4j credentials are read from that
default name.

```bash
helm upgrade --install pipeshub-ai ./deployment/helm/pipeshub-ai \
  --namespace pipeshub --create-namespace \
  -f ./deployment/helm/pipeshub-ai/values-cloud.yaml \
  --set hardened=true \
  --set image.capabilities=none \
  --set securityContext.readOnlyRootFilesystem=false \
  --set sandbox.dind.enabled=true \
  --set config.sandboxMode=docker \
  --set global.storageClass="$BLOCK_CLASS" \
  --set persistence.storageClass="$RWX_CLASS" \
  --set ingress.className="$INGRESS_CLASS" \
  --set secretManagement.externalSecrets.enabled=true \
  --set secretManagement.externalSecrets.secretStoreRef.name="cluster-secrets" \
  --set secretManagement.externalSecrets.remoteRefs.secretKey="pipeshub/secret-key" \
  --set secretManagement.externalSecrets.remoteRefs.mongodbUsername="pipeshub/mongodb/username" \
  --set secretManagement.externalSecrets.remoteRefs.mongodbPassword="pipeshub/mongodb/password" \
  --set secretManagement.externalSecrets.remoteRefs.redisPassword="pipeshub/redis/password" \
  --set secretManagement.externalSecrets.remoteRefs.neo4jPassword="pipeshub/neo4j/password" \
  --set secretManagement.externalSecrets.remoteRefs.qdrantApiKey="pipeshub/qdrant/api-key" \
  --set secretManagement.externalSecrets.remoteRefs.dockerProxyToken="pipeshub/docker-proxy/token" \
  --set secretManagement.externalSecrets.remoteRefs.sandboxBrokerComponentKey="pipeshub/sandbox-broker/component-key" \
  --set secretManagement.externalSecrets.remoteRefs.dockerProxyBrokerToken="pipeshub/sandbox-broker/docker-proxy-token" \
  --set secretManagement.externalSecrets.remoteRefs.mongodbReplicaSetKey="pipeshub/mongodb/replica-set-key" \
  --set mongodb.auth.existingSecret=pipeshub-ai-secrets \
  --set redis.auth.existingSecret=pipeshub-ai-secrets
```

The last three lines are for the bundled MongoDB and Redis; `pipeshub-ai-secrets` is the Secret the operator creates
for this release name (`externalSecrets.targetSecretName` when you set it).

### The bundled MongoDB and Redis

The Bitnami subcharts generate their own passwords unless told which Secret to read, so with `existingSecrets` or
`externalSecrets` the render fails until they match the app:

- `mongodb.auth.existingSecret=<the app's MongoDB Secret>`. It needs `mongodb-username` (`mongodb.auth.rootUser`,
  `root`), `mongodb-password`, `mongodb-root-password` with the same value, and for a replica set
  `mongodb-replica-set-key`. With `externalSecrets` the chart maps the root password from `remoteRefs.mongodbPassword`
  and the key from `remoteRefs.mongodbReplicaSetKey`.
  The app logs in with `mongodb-username` and `mongodb-password`. To use an account of your own instead of root, name
  it there; the two passwords then differ, and creating the account is yours.
  With `mongodb.auth.usernames` (or `username`) the Secret also needs `mongodb-passwords`, and an app that logs in as
  one of those users needs that user's entry there, in the same position, as its `mongodb-password`.
- `redis.auth.existingSecret=<the app's Redis Secret>` (key `redis-password`, or `redis.auth.existingSecretPasswordKey`).

Passing the same password as `mongodb.auth.rootPassword` / `redis.auth.password` is also accepted. **On a release that
already runs**, the upgrade deletes the subchart's own Secret (`<release>-mongodb`, `<release>-redis`): copy
`mongodb-replica-set-key` and the passwords into yours first. A replica set whose members hold different keys cannot
keep a primary.

A store may read a Secret of its own, as long as it holds the same password. The chart compares the two on the cluster;
under `helm template` or Argo CD it cannot, and refuses unless `secretManagement.allowSeparateStoreSecrets=true`.

### Switching a running release to your own Secrets

An upgrade that stops writing a Secret deletes it. When that Secret is the chart's `<release fullname>-secrets`, or a
bundled store's Secret that you name in `existingSecret`, the upgrade is refused until the live Secret is marked to be
kept. The error prints the command:

```bash
kubectl annotate secret <name> --namespace <namespace> helm.sh/resource-policy=keep
```

`helm template` and Argo CD cannot see the live Secret, so there the chart checks nothing: run the command yourself, and
stop the tool pruning the Secret (Argo CD: annotate it `argocd.argoproj.io/sync-options: Prune=false`), before the
change. The check does not compare your Secret with the running one: give it the same `secretKey`, store passwords and
`mongodb-replica-set-key` first.

Leaving `externalSecrets` is different: the Secret belongs to the ExternalSecret, and Kubernetes deletes it with it. If
the release still uses that Secret (the same name under `existingSecrets`, or back to inline values), the upgrade is
refused until you release it. Save a copy of the Secret first; the file holds your keys, so keep it private. Do not leave
out `--cascade=orphan`: without it the second command deletes the Secret.

```bash
(umask 077; kubectl get secret <name> --namespace <namespace> -o yaml > <name>-backup.yaml)
kubectl delete externalsecret <release fullname>-externalsecret --namespace <namespace> --cascade=orphan
```

Argo CD does not stop this change, and would delete the Secret when it prunes the ExternalSecret. Pause automatic sync,
run the two commands, and only then sync the change.

When you go back to inline values, pass the `secretKey` the app runs now. Left empty, the chart takes whatever its
`<release fullname>-secrets` holds, which after `existingSecrets` can be an older key. If that Secret still holds a
different key, the upgrade is refused. Once the app no longer reads it:

1. Save a copy: `kubectl get secret <release fullname>-secrets --namespace <namespace> -o yaml > old-secret.yaml`
2. Make sure nothing stored is still encrypted with its key.
3. Delete that Secret only, not the PersistentVolumeClaims:
   `kubectl delete secret <release fullname>-secrets --namespace <namespace>`
4. Upgrade with the running `secretKey` and store passwords.

Do not pass the old key as `secretKeyPrevious` to get past the check: images up to 1.3 do not read
`SECRET_KEY_PREVIOUS`, and newer ones would keep trying a key nothing needs.

## Uninstall and reinstall

`helm uninstall` leaves the Secret the chart wrote (`<release fullname>-secrets`, which holds `secretKey`), the app's
file volume and, when used, the ArangoDB and etcd volumes (`helm.sh/resource-policy: keep`). The StatefulSet volumes of
the other stores stay too, as Kubernetes keeps them. Installing again under the same release name and namespace adopts
them: leave `secretKey` empty to reuse the kept key, and pass the same store passwords. An install that passes a
different MongoDB, Neo4j or ArangoDB password than the kept Secret holds is refused. A different `secretKey` is refused
on an install and on an upgrade, unless `secretKeyPrevious` or `secretKeyNext` names the held key (a rotation). So the
commands above, which generate `secretKey`, are for the first install: leave that flag out when you run them again.

`helm uninstall` deletes the rest of the release: the workloads, Services, Ingress and the other Secrets it created
(the bundled MongoDB's `<release name>-mongodb` with its user password and replica set key, unless
`mongodb.auth.existingSecret` names one of yours, the MongoDB keyfile, Kafka login, etcd certificates). With
`externalSecrets` the app's Secret goes with its `ExternalSecret`, and the values in your secret store stay. The
Secrets you created stay. A standalone Bitnami MongoDB (`mongodb.architecture=standalone`) keeps its volume only with
`mongodb.persistence.resourcePolicy=keep`. The install notes list what this release keeps.

The changed-key check reads the live Secret. It does not run under `helm template` or Argo CD, where a different
`secretKey` is applied without a word, and it does not cover a move to `existingSecrets` or `externalSecrets`: put the
same key in your Secret. Images up to 1.3 do not read `SECRET_KEY_PREVIOUS`, so rotate those only with the offline
rewrite in [the rotation guide](../../../docs/secret-key-rotation.md).

`helm rollback` runs none of these checks. It applies the old manifest: rolled back past a key rotation it writes the old
key, and rolled back to a chart without the `keep` annotation it removes it, so a later `helm uninstall` deletes the key
Secret. Back up the Secret before you roll back.

What the volumes hold can only be read with the same `secretKey`, and the stores still expect the same passwords. So
save the Secrets before you uninstall, and back up the app volume if you use Local storage.

The command below saves `pipeshub-ai-secrets` (the encryption key and the passwords the app uses) and, where it exists,
`pipeshub-ai-mongodb` (the bundled MongoDB's user password and replica set key). It uninstalls only if the saved file
holds the key. With `existingSecrets` under a name of your own, use the [steps below](#uninstall-with-your-own-secrets).

```bash
NAMESPACE=pipeshub
BACKUP="$(mktemp "pipeshub-secrets-$(date +%Y%m%d-%H%M%S)-XXXXXX")" \
  && kubectl get secret pipeshub-ai-secrets pipeshub-ai-mongodb --ignore-not-found -n "$NAMESPACE" -o yaml >| "$BACKUP" \
  && grep -q ' secret-key: [A-Za-z0-9+/]' "$BACKUP" \
  && { grep -q '^ *name: pipeshub-ai-mongodb$' "$BACKUP" || echo "pipeshub-ai-mongodb was not found and is not in the backup."; } \
  && helm uninstall pipeshub-ai -n "$NAMESPACE" \
  || echo "Check the messages above: the key was not saved, or the uninstall failed."
```

Keep the file somewhere safe. A reinstall reuses the kept Secret. If that Secret is gone, pass the saved values again
to reinstall on the same volumes. Each one is base64 in the file, for example `secretKey`:

```bash
grep ' secret-key:' "$BACKUP" | awk '{print $2}' | base64 -d
```

### Uninstall with your own Secrets

Your Secrets stay, and the command above stops without uninstalling. The bundled MongoDB may still have a Secret that
the release made, which `helm uninstall` deletes. Look for it:

```bash
kubectl get secret pipeshub-ai-mongodb -n pipeshub
```

If it is not found, run `helm uninstall pipeshub-ai -n pipeshub`. If it is there, this saves it and then uninstalls:

```bash
NAMESPACE=pipeshub
BACKUP="$(mktemp "pipeshub-mongodb-$(date +%Y%m%d-%H%M%S)-XXXXXX")" \
  && kubectl get secret pipeshub-ai-mongodb -n "$NAMESPACE" -o yaml >| "$BACKUP" \
  && grep -q ' mongodb-root-password: [A-Za-z0-9+/]' "$BACKUP" \
  && helm uninstall pipeshub-ai -n "$NAMESPACE" \
  || echo "Check the messages above: the Secret was not saved, or the uninstall failed."
```

To remove everything, delete the Secret and the PersistentVolumeClaims yourself. This destroys the data, and whether a
disk survives its claim depends on the storage class's reclaim policy.


## GitOps (Argo CD, Flux, `helm template`)

`helm template` and Argo CD render without reading the cluster, so anything the chart would generate is new on every sync.
Supply all of them; two renders are then identical. None of the checks against the running release happens there: **a
changed `secretKey` is applied without a word, and the stored credentials can no longer be read** (see
[Uninstall and reinstall](#uninstall-and-reinstall)). Moving a running release to an [external store](#external-stores)
is not checked either: the chart cannot check that the data was moved or that the Secrets you name exist.

A Flux `HelmRelease` installs and upgrades through Helm itself, so the chart can read the cluster there. Supplying the
values is still the way to have Git describe the release.

| Value | When |
| --- | --- |
| `secretKey`, `qdrant.apiKey`, the store passwords | always (or `existingSecrets` / `externalSecrets`) |
| `mongodb.auth.replicaSetKey` (`openssl rand -hex 32`), or `mongodb.auth.existingSecret` | bundled MongoDB replica set |
| `mongodb.builtin.existingKeyfileSecret`: a Secret with `keyfile` (`openssl rand -base64 756`) | `mongodb.builtin.enabled` (the `eks` preset) |
| `dockerProxyToken`, `dockerProxyBrokerToken` (`openssl rand -hex 32`) | `sandboxMode` `docker` or `broker` |
| `sandboxBrokerComponentKey` (`openssl rand -base64 32`) | `sandboxMode=broker` |
| `kafka.auth.password` | `messageBroker.type=kafka` |
| `etcd.tls.existingSecrets.{server,app,sandboxBroker}` | `etcd.enabled` |

On a release that Helm installed, copy the values it runs from its Secrets before you hand it to a GitOps tool:
`secretKey` above all, then the store passwords, the keyfile and the replica set key. What each etcd certificate needs is
written at `etcd.tls.existingSecrets` in `values.yaml`. After you renew them, restart what reads them; Argo CD and
`helm template` cannot tell that they changed:
`kubectl rollout restart deployment --namespace <namespace> -l app.kubernetes.io/instance=<release>`.
`existingKeyfileSecret` and `etcd.tls.existingSecrets` must name Secrets other
than the chart's own.

## Coding sandbox

`config.sandboxMode` picks where `run_code` executes: `broker` (the default with `hardened=true`), `docker` (the default
otherwise),
`e2b` (off-cluster), `local` (no isolation, development only, needs
`config.sandboxAllowLocal=true`), or `off` (no code execution: no code tools,
and no Docker daemon, docker-proxy or sandbox broker even with
`sandbox.dind.enabled=true`, so the release runs no privileged container).
In `e2b` and `off` mode the chart sets `SANDBOX_BROKER_BACKEND` to an empty value, which says that there is no broker:
erasing an organization or a chat then skips the steps that end its sandboxes and remove its sandbox folders. With
`extraEnvFrom` the chart leaves the variable out, because its value may come from there; add
`SANDBOX_BROKER_BACKEND` with an empty value to `extraEnv` when it does not.

In `docker` and `local` mode the chart does not set it, so erasing an organization stays at the step that ends its
sandboxes until you say that there is no broker, with the same empty value in `extraEnv`. Nothing ends the
organization's sandboxes for you then: in `docker` mode the policy proxy removes them once they are older than the run-time cap (see
`config.sandboxMaxRunTimeoutS` below).

A release that ran in `broker` mode before may still have sandboxes and folders, which are skipped too. With
`sandbox.dind.enabled=true` they were in the broker pod's `dind-storage` volume, which went with the pod; delete the
claim yourself if you set `sandbox.dind.storage.existingClaim`. With `config.dockerHost`, remove them by hand on that daemon: first the containers that still use the data volume
(`docker ps -a --filter volume=pipeshub_sandbox_data` lists them, stopped ones too; remove each with `docker rm -f`),
then this release's sandboxes that never used it (`docker ps -a --filter label=io.pipeshub.sandbox-broker.managed=1
--filter label=io.pipeshub.sandbox-broker.install=<namespace>-<release>`), then the volume
(`docker volume rm pipeshub_sandbox_data`). Use the name in `sandboxBroker.dataVolume` if you changed it. Releases that
share the volume lose their sandboxes and folders too.

In `docker` and `broker` modes, package installs in a sandbox go to
`config.sandboxPipIndexUrl` and `config.sandboxNpmRegistry` when set (a mirror
in your network), else to PyPI and npm. `e2b` ignores both settings and
installs from its own default sources. `docker` needs a daemon, and the chart refuses to install without one:

- `sandbox.dind.enabled=true` (the `values-eks.yaml` default) adds two sidecars.
  `dind` is a **privileged** Docker daemon that listens only on a unix socket
  in the `dind-sock` emptyDir. `docker-proxy` runs `python -m app.docker_proxy_main`
  from the application image, which is the same policy proxy the Compose
  stacks use. It listens on `127.0.0.1:<sandbox.dind.port>` (the app's
  `DOCKER_HOST`) and admits only sandbox-shaped requests: creates from the
  allowed images (`config.sandboxDockerImage`, or `sandbox.proxy.allowedImages`)
  with no privileged mode, host mounts, devices or host namespaces, acting
  only on containers it created. Only `dind` and `docker-proxy` mount
  `dind-sock`. The application container cannot reach the daemon directly.
  On a first install the chart refuses `sandbox.dind.enabled=true` while
  `config.sandboxMode` is empty and resolves to `docker`: the privileged daemon
  would sit in the application pod without anyone having chosen it. Set
  `hardened=true` or `config.sandboxMode=broker` to run it in the sandbox-broker
  pod (both need an image that has the broker, so not `image.capabilities=none`),
  or `config.sandboxMode=docker` to accept it. The check reads the cluster,
  so it does not run under `helm template` or in Argo CD, and it never refuses an
  upgrade. In those renders set the mode explicitly yourself.
- `config.dockerHost` points at a daemon you run. Put the same proxy in front
  of it. Never expose a raw dockerd. The proxy has no client authentication
  and listens on 127.0.0.1 unless `DOCKER_PROXY_HOST` is set; when you set it
  to reach the proxy from the app, limit who can connect (a NetworkPolicy).

Releases sharing one daemon do not see each other through the proxy: its
network list and inspect show only the sandbox egress network and this
release's containers on it, and it removes only networks it created. It caps
an upload into a sandbox at `DOCKER_PROXY_MAX_UPLOAD_MB` (default 10240),
drops an upload that stalls for `DOCKER_PROXY_BODY_IDLE_TIMEOUT_S` (120) or
runs past `DOCKER_PROXY_BODY_TIMEOUT_S` (1800), and holds at most
`DOCKER_PROXY_MAX_CONNECTIONS_PER_CLIENT` (512) connections per client address.

`config.sandboxMaxRunTimeoutS` (default 300, 10..3600) is the most seconds one
`run_code` run may take; a larger timeout asked for by the model is lowered to
it. Set the run-time cap only through `config.sandboxMaxRunTimeoutS`; the chart
refuses it in `extraEnv`, which reaches only the app container, so the proxy's
reaper would keep its 420 s age and kill longer runs mid-way. The proxy removes
this release's sandbox containers that are older than the cap (at least 300 s,
the install deadline) plus 120 s, for example after a crashed worker left one
behind. Its containers carry the label
`ai.pipeshub.docker-proxy.instance=<namespace>/<fullname>`. A sandbox
container started by a proxy from before that label (one left over from before
an upgrade) has no instance label and no proxy serves it. The reaper leaves it
alone and logs how many there are, at most once an hour; set
`sandbox.proxy.reapUnlabeled=true` (`DOCKER_PROXY_REAP_UNLABELED`) to remove
them too once past the same age.

With `config.dockerHost` the chart runs no `docker-proxy`: the proxy in front
of your daemon is yours, and its reaper reads its own environment. Give it the
same `SANDBOX_MAX_RUN_TIMEOUT_S` as `config.sandboxMaxRunTimeoutS`, or it
removes runs longer than 300 s mid-way. Leave its `DOCKER_PROXY_REAP_UNLABELED`
off while any stack on that daemon still runs an older version: their sandbox
containers carry no instance label either. Releases that share one daemon should
each have their own proxy with its own `DOCKER_PROXY_INSTANCE`; releases behind
one proxy share its label and can reach each other's sandbox containers.

### How many sandboxes run at once

Each app pod counts its code sandboxes for the whole pod (every query worker
shares the count). Unless `sandbox.capacity.maxTotal` is set, the cap is sized
when the pod starts:

- **With the `dind` sidecar**, from the sidecar's limits, which the app reads
  through `resourceFieldRef`: the smallest of `sandbox.capacity.memoryShare`
  (0.9) x `limits.memory` / 512Mi and 0.75 x `limits.cpu` / 0.5 CPU per run
  (and 25% of the process limit / 256), at least 2. The defaults (2 CPU, 4Gi)
  give 3; the `values-eks.yaml` sidecar (4 CPU, 4Gi) gives 6. Both limits are
  required, and the chart refuses to render without them: a container with no
  limit would be sized from the whole node.
- **With `config.dockerHost`**, from that daemon's size. When more than one pod
  can run (`replicaCount`, or `replicaRange.max` when it is set),
  every pod would size itself from the whole daemon, so the chart sets
  `SANDBOX_CAPACITY_DIVISOR` to that pod count and each pod takes its share.
  With a range the split uses the maximum, so a scaled-down deployment
  runs below the daemon's capacity. `sandbox.capacity.maxTotal` overrides it.

The sidecar's requests equal its limits (`sandbox.dind.resources`), so the
node really has the room the cap assumes. That adds 1.75 CPU / 3.5Gi (defaults)
or 3 CPU / 3Gi (`values-eks.yaml`) to each pod's scheduling footprint compared
with earlier releases; the pod is still Burstable, since the other containers
keep lower requests. The release notes warn when requests and limits differ.

| Value | Default | Meaning |
| --- | --- | --- |
| `sandbox.capacity.maxTotal` | sized | The most sandboxes at once per pod (up to 1024). Empty or 0: sized automatically, and split between pods that share `config.dockerHost`. |
| `sandbox.capacity.maxPerOrg` | none | The most one org may hold at once per pod. |
| `sandbox.capacity.maxPerRequest` | 2 | The most one chat request runs at once; its other calls wait. |
| `sandbox.capacity.minTotal` | 2 | The floor, and the cap until the size is known. |
| `sandbox.capacity.memoryShare` | 0.9 | Share of the sidecar's memory limit (dind only). |
| `sandbox.capacity.cpuFactor` | 0.75 | Share of the CPUs. |
| `sandbox.capacity.slotWaitSeconds` | 120 | How long a run waits for a free sandbox. |
| `sandbox.capacity.pidLimit` | unset | The pod's pids limit (kubelet `podPidsLimit`), which the app cannot read. |
| `sandbox.capacity.memoryOvercommit` | 1 (off) | Count each run at 1/N of its memory limit. With the dind sidecar only while the live limit reads its cgroup, at most 2. |

Sandbox containers are created with `oom_score_adj=1000`, so inside the
sidecar's memory limit the kernel kills a sandbox before `dockerd`.

The app's workers share these counts through files in
`/tmp/pipeshub-sandbox-1000` (the chart does not mount `/tmp`, so it is the
image's, mode 1777). If you mount an `emptyDir` at `/tmp` through
`extraVolumeMounts`, it is writable by every user without the sticky bit, so
the app moves the state to `/root/.cache/pipeshub-sandbox-1000` (the image
account's home; `HOME=/home/user` is an `emptyDir` too) and logs one warning.
Set `SANDBOX_STATE_DIR` through `extraEnv` to choose the place.

### Live limit

With the dind sidecar, each pod also holds new runs back while the sidecar
itself is nearly full. A small loop in the `dind` container writes the
sidecar's own cgroup counters (memory, CPU usage and throttling, pressure, OOM
events) to the socket volume every `exportIntervalSeconds`; `docker-proxy`
serves them to the app as `GET /_pipeshub/usage`, so `dockerd`, its shims and
short runs are all counted. The app never reads the node.

- Memory: the limit shrinks once the sidecar's working set passes `memHigh`
  (0.90) of its limit; above `memHard` (0.95), or on memory pressure or an OOM
  event in the sidecar, it halves, and a new run that would leave less than
  5 % free waits.
- CPU: the limit drops by one per sample after 45 s above `cpuBrake` (0.95)
  or with more than `cpuThrottle` (25 %) of periods throttled.
- It grows back, by doubling steps, only while runs wait for it.

At the default sizes the cap already keeps the sidecar below these lines, so
the live limit stays quiet; it matters when `maxTotal` or `cpuFactor` is
raised above the sidecar's size, or with over-commit. Running code is never
stopped. Waiting runs see the usual "waiting in queue" note; the query
service's sandbox log lines start with `sandbox live limit`. The sidecar's
memory is its own, so runs waiting for it never slow indexing down (in Docker
Compose they do, since sandboxes and indexing share the host).

If the proxy cannot serve the sidecar's counters (a custom `sandbox.dind.image`
without `/bin/sh`, or a node whose cgroup view is not the sidecar's), the app
falls back to the summed stats of its own sandbox containers, and failing that
to the fixed cap. Expect the fallback on clusters that run containerd: it gives
a privileged container, as `dind` is, the node's cgroup view. `dockerd` itself
and the page cache are then not counted, and `memoryOvercommit` has no effect.
`sandbox.dind.liveLimit.enabled=false` removes the loop and
restores the plain `dind` container.

| Value | Default | Meaning |
| --- | --- | --- |
| `sandbox.dind.liveLimit.enabled` | true | Export the sidecar's counters and hold runs back near its limits. |
| `sandbox.dind.liveLimit.exportIntervalSeconds` | 5 | How often the counters are written (2..15; docker-proxy treats counters older than 20 s as missing). |
| `sandbox.dind.liveLimit.memHigh` | 0.90 | Working-set share above which the limit shrinks. |
| `sandbox.dind.liveLimit.memHard` | 0.95 | Share above which it halves and new runs wait (above `memHigh`). |
| `sandbox.dind.liveLimit.cpuBrake` | 0.95 | CPU use, as a share of the sidecar's CPU limit, that brakes. |
| `sandbox.dind.liveLimit.cpuThrottle` | 0.25 | Share of throttled CPU periods that brakes. |

### Load alerts

Admins get a notification, and an email when mail is set up, when code runs in
chat keep waiting for a sandbox (warning) or are refused (critical). Each pod
has its own sandboxes and evaluates its own runs, so each pod has its own
cooldown: the chart sets `SANDBOX_ALERT_SCOPE` to the pod name, and every pod
alerts in the app each time an overload returns but emails each level at most
once a day. With several replicas, each pod alerts
separately, so one overload can bring one alert per pod. A rollout renames the
pods, so a rollout during an overload can send the alert again. The thresholds and `SANDBOX_ALERTS=false`
are set through `extraEnv`; the variables are listed in the Docker Compose
`ADVANCED_DEPLOYMENT.md` ("Load alerts"). On the dind sidecar, memory waits
count at once, since indexing does not share the sidecar's memory.

Mounting a container-runtime socket into the application container would give
the app, and any code it runs, root on the node. At render time the chart refuses
`extraVolumes`/`volumes` and `extraVolumeMounts`/`volumeMounts` that:

- use a `hostPath` of type `Socket`;
- use a `hostPath` that is a Docker, containerd (including k3s), CRI-O, podman or
  cri-dockerd socket, or a directory that holds one, such as `/`, `/run` or
  `/var/run`;
- name one of those sockets in `mountPath`, `subPath` or `subPathExpr`.

These checks are best-effort, not a security boundary. A runtime socket in an
unusual place, or one reached through a symlink, is not recognised. Review any
custom `hostPath`. Where you can, enforce it in the cluster too, for example with
a Kyverno or Gatekeeper policy that forbids `hostPath` volumes on the application
pod.

**Image requirement:** the `docker-proxy` sidecar needs an application image
that contains `app.docker_proxy_main` (the release that added the Compose
Docker proxy, or later). On an older `image.tag` the sidecar crash-loops and
`run_code` fails. Upgrade `image.tag`, or set `sandbox.proxy.image` to a newer
image.

## Rolling updates of the app

A starting app pod runs about nine processes at once and holds its node's CPU at the limit for up to ~135 s. The
chart keeps the app available through that:

| Value | Default | Meaning |
| --- | --- | --- |
| `spreadAcrossNodes` | `true` | prefer one app pod per node: a soft anti-affinity plus a soft topology spread (`ScheduleAnyway`, never leaves a pod Pending). Setting `affinity` replaces both rules, so an `affinity` with only a `nodeAffinity` also drops the spread; to keep it, leave `affinity` empty and use `nodeSelector` or `tolerations`. Off while the app pod holds a claim (a ReadWriteOnce data volume, `sandbox.dind.storage.existingClaim` with the DinD sidecar in the app pod, or any `persistentVolumeClaim` in `volumes` or `extraVolumes`, ReadWriteMany included, since the chart cannot see that claim's access mode): a replacement steered to another node could wait for a disk only one node can attach, so with a shared extra claim the replacement may also land beside the serving pod |
| `healthCheck.livenessProbe.timeoutSeconds`, `.failureThreshold` | `10`, `10` | a starved answer is not a restart: ~145 s of failure at a 15 s period before a restart (was 5 s x 3). A hung pod stays in the Service until readiness fails (~120 s) |
| `rollingUpdate` | `maxSurge: 1`, `maxUnavailable: 0` | add a pod before removing one. A surge of 0 becomes 1 and `maxUnavailable` 0, unless the app pod holds a disk (see "Rolling updates of the app") |

Upgrading from a release that defaulted `spreadAcrossNodes: false` rolls the app once (the pod template changes).
That upgrade can still restart the pod that is serving: its probes are fixed when it was created, so it keeps the old liveness budget (about 35 s) while its replacement starts; the longer budget covers the rollouts after it.
Set `spreadAcrossNodes: false` to keep the old placement.

## Parsing in its own pods

Off by default (the chart renders as without it). `parsing.enabled=true` adds a
Deployment and ClusterIP Service named `<release>-parsing` (port 8092) and a
PodDisruptionBudget, from the same image with `PIPESHUB_ROLE=parsing`, and sets
`USE_PARSING_SERVICE=true` and `PARSING_SERVICE_URL` on the app pods. The pods
carry the label `pipeshub.ai/workload: parsing`.

The parsing pods call the app's paid-result routes under `/internal/`, which the
API refuses to peers it does not trust unless `config.internalRoutesPublicAccess`
is `log` (empty means `deny`). So `parsing.enabled=true` also needs one of:

- `parsing.podCidrs` set to the cluster's pod CIDR (not the Service CIDR), with
  `networkPolicy.enabled=true` (or `hardened=true`) on a CNI that enforces
  NetworkPolicy. The API then trusts that network for the paid-result routes only,
  and the network policy narrows it to the sources it admits on 3001: the app and
  parsing pods, `networkPolicy.ingressControllers` and `networkPolicy.ingress`. A
  `networkPolicy.ingress` rule with no `from` on 3001 admits every source, so the
  chart refuses it alongside a trusted pod network.
- `config.internalRoutesPublicAccess=log`, only on a network where every peer that
  can reach the API is trusted.

With `parsing.nodeEndpoint` pointing at a Node app in another release, the settings above configure this
release's app, not the one the parsing pods call. On that release's app, set `config.internalRoutesTrustedCidrs` to
the parsing pods' pod network **and** `config.internalRoutesTrustedPaths` to a list that covers
`/api/v1/document/internal/paid-results/`, and restrict its ingress on 3001 to the sources you trust, with a network
policy its CNI enforces. This chart cannot see that release, and each omission there fails differently:

- Pod network not trusted (in deny mode): the guard answers the paid-result calls with 404.
- Trusted CIDRs set but `config.internalRoutesTrustedPaths` empty: the guard admits the trusted network on every
  `/internal/` route, not only the paid-result routes (this chart fills the paid-result prefix only in a release that runs
  parsing). The calls succeed, which hides the gap.
- A path list that does not cover the paid-result prefix: 404 again.
- Ingress on 3001 left open: anyone the CIDRs already trust reaches it.
- `networkPolicy.extraEgress` missing on this release: the connection is dropped (no HTTP answer).

The chart refuses to render without one, and its error names what to set.
`values-local.yaml` sets `parsing.podCidrs` to kind's and minikube's pod CIDR
(`10.244.0.0/16`) and k3s's (`10.42.0.0/16`); with `hardened=true`, as the install
commands above use, it renders parsing as it is. The EKS presets set none: their
`networkPolicy.ingress` rule admits every source on 3001 because the ALB targets pod
IPs. On EKS, set `parsing.podCidrs` to the subnets the pods take addresses from
(not the whole VPC) and give that rule a `from` with an `ipBlock` of the ALB's
subnets; the two must not overlap, or the chart refuses the render. When the ALB and
the pods share subnets, deny mode cannot tell them apart: use `log` on a network you
trust. Without parsing, `parsing.podCidrs` is not used.

### Upgrading: `parsing.enabled` needs a trusted pod network or `log`

An empty `config.internalRoutesPublicAccess` now means `deny`. A release that runs
`parsing.enabled=true` with the default guard settings no longer renders until it
sets one of the two choices above, for example:

```bash
# Network policy on, on a CNI that enforces it (Calico, Cilium, the EKS or GKE policy engines):
helm upgrade $REL . -n $NS --reset-then-reuse-values \
  --set parsing.podCidrs=10.244.0.0/16 --set networkPolicy.enabled=true
# Or, only on a network where every peer that can reach the API is trusted:
helm upgrade $REL . -n $NS --reset-then-reuse-values --set config.internalRoutesPublicAccess=log
```

A `values-local.yaml` release with `hardened=true` needs nothing new, unless the
cluster's pod CIDR differs from the preset's: then set yours in `parsing.podCidrs`, or
the parsing pods' calls are refused at run time. An EKS preset release needs one of
the choices above, as described for EKS.

### Paid calls in the application pods: `parsing.podMode`

A parse makes paid model calls (page OCR for a scanned PDF). By default the parsing pod makes them itself
(`parsing.podMode=remoteLegacy`), as before, and nothing changes. With `remotePaidCore` the application pods
make them instead, in a small endpoint on port 8094 (`<fullname>-paid-calls` Service) that the parsing pods call: the
application decides what a record may do (its AI mode and OCR route, signed into the parse grant), holds the model
keys and counts the spend. A record the endpoint cannot take runs as before: no endpoints yet, an older application
whose grant has no plan, or a format whose calls have not moved. A record that opened on the endpoint retries it
(another pod if one refuses a connection, or while the endpoint answers that it is busy or cannot reach Redis). If it
stays unavailable, that parse fails as a transient error and is retried like any other: the retry counts toward
`MAX_DELIVERY_ATTEMPTS` (default 3), because the parse had already started and the record itself may be what made the
endpoint fail. An outage that outlasts those attempts fails the record; reindex it once the endpoint is back.

The call carries a short-lived parse grant bound to one record, and page images or table text, so the hop should be
encrypted. Two ways, one of which is required where pod-to-pod traffic is not already encrypted:

- `parsing.paidCalls.tlsSecretName`: a Secret in the release's namespace with `tls.crt`, `tls.key` and `ca.crt`. The
  endpoint then serves HTTPS, and the parsing pods call `https://<fullname>-paid-calls:8094` and verify its certificate
  against `ca.crt` (verification is never off). The certificate must name the Service (`<fullname>-paid-calls`,
  `<fullname>-paid-calls.<namespace>.svc`). An HTTPS endpoint is verified against its configured host name, never a
  pod's address. The application pods mount only `tls.crt` and `tls.key`, the parsing pods only `ca.crt`; a pod does
  not start while a file it mounts is missing from the Secret, so check that all three are there before you upgrade. Rotate by
  replacing the Secret and restarting the application and parsing pods.
- Leave it empty (plain HTTP, as the chart's other internal Services) only on a cluster whose pod network is encrypted: a
  service mesh with mTLS between the parsing and application pods, or an encrypting CNI. NetworkPolicy limits who can
  connect; it does not encrypt.

Upgrade in this order: roll the application first (it ships the endpoint, its Service and the pod label the Service
selects, so a pod of the previous release never receives a call), then set `parsing.podMode=remotePaidCore`. To go back,
set `remoteLegacy`; the stored results are the same. Azure Document Intelligence orgs: the endpoint serves the VLM route
only in this release, so their scanned PDFs are handled as they are today.

With network policy on, the chart adds one edge: the parsing pods to the application pods on 8094.

| Value | Default | Meaning |
| --- | --- | --- |
| `parsing.enabled` | `false` | render the parsing Deployment, Service and PDB and wire the app to it |
| `parsing.podMode` | `remoteLegacy` | `remoteLegacy`: the parsing pod makes its own paid calls. `remotePaidCore`: the application pods' endpoint does. Nothing else is accepted |
| `parsing.replicas` | `1` | static replica count |
| `parsing.port` | `8092` | Service and container port |
| `parsing.podCidrs` | empty (set by the presets) | the pod network the parsing pods call from; trusted for the paid-result routes with `parsing.enabled` |
| `parsing.resources` | 1 CPU / 2Gi requested | keep the CPU request set; limits 4 CPU / 8Gi |
| `parsing.nodeSelector`, `parsing.tolerations`, `parsing.affinity` | empty | place parse pods on a dedicated node pool |
| `parsing.spreadAcrossNodes` | `true` | prefer one parse pod per node (ignored with `affinity`) |
| `parsing.podDisruptionBudget.*` | enabled, `maxUnavailable: 1` | disruption budget (`maxUnavailable: 0` is refused) |
| `parsing.healthCheck.*` | see `values.yaml` | probes on `/health` |
| `parsing.terminationGracePeriodSeconds` | `120` | time for an in-flight parse to finish |
| `parsing.extraEnv`, `parsing.podAnnotations`, `parsing.podLabels` | empty | extras |
| `parsing.networkPolicy.extraIngress` | empty | with network policy on (`networkPolicy.enabled` or `hardened`), extra ingress rules; the pods' own policy admits the app pods on `parsing.port` and lets them reach DNS, the key-value store and `networkPolicy.appExternalEgress` |

The parsing pods share the app pods' environment (`pipeshub-ai.appEnv`), so they also mount the root key file (`secretKeyAsFile`) and, with etcd, its client certificate. Node and the agent harness do not run there; their settings are set on the app pods only.

## Pod disruption budgets

`podDisruptionBudget` (the app) and `parsing.podDisruptionBudget` (the parsing pods) cap how many pods a node
drain, a node-group upgrade or a node consolidation may take down at once. The app's default is
`maxUnavailable: 1` with `minAvailable: null`, so one pod may move even at `replicaCount: 1` (the pod restarts
elsewhere; run two or more replicas, with a budget that leaves at least one of them up, to avoid that outage). Set `minAvailable` (a number or `N%`) instead to keep
that many pods up. When it is set it wins over `maxUnavailable`.

The chart refuses a budget that would allow no disruption at the lowest replica count (`replicaRange.min`
when it is set, otherwise `replicaCount`; `parsing.replicas` for the parsing pods), because such a budget
pins the pod to its node for good. It follows the Kubernetes disruption controller, which rounds percentages up:

| Setting | Refused when |
| --- | --- |
| `minAvailable`, a number | at least the replica count |
| `minAvailable`, `N%` | `N%` of the replica count, rounded up, is the whole replica count (`50%` at 1 replica, `51%` at 2) |
| `maxUnavailable`, a number | 0 |
| `maxUnavailable`, `N%` | `N` is 0 (`1%` at 1 replica allows one pod) |

A value that is not an integer or `N%` (0 to 100) is refused too, for example the string `"1"`, `"101%"`, an empty
string `""` in the field the budget uses, or an integer above 2147483647. The parsing budget takes only `maxUnavailable`; a
`parsing.podDisruptionBudget.minAvailable` is refused.

**Upgrading.** Earlier releases defaulted `minAvailable: 1`. Plain `--reuse-values` keeps that value, and
`--set podDisruptionBudget.minAvailable=null` does not remove it when the old release set `minAvailable` itself (Helm
puts the old value back), so where the replica floor is 1 (`replicaRange.min` when it is set, otherwise
`replicaCount`; a floor of 0 counts as 1) the upgrade is refused. Use
`--reset-then-reuse-values --set podDisruptionBudget.minAvailable=null` (Helm 3.14 or later) to take the new default
and keep your other values. Without `--reuse-values`, an upgrade that passes no values keeps the previous release's
own values, so a release that set `minAvailable: 1` itself keeps it and is refused the same way. Adding any
`--set` turns that copying off (Helm then uses only the values you pass), so do not add
`--set podDisruptionBudget.minAvailable=null` alone: use `--reset-then-reuse-values` as above, or on Helm 3.11 to 3.13
pass your previous values again (`-f values.yaml`) together with the null override. If the previous release also set
`podDisruptionBudget.maxUnavailable: 0` (the earlier template ignored it while `minAvailable` was set), add
`--set podDisruptionBudget.maxUnavailable=1` to that command, because the budget then uses `maxUnavailable`, and 0 is refused.
A `minAvailable: 0` set by hand was ignored before (zero is falsy in the old template, on every Helm for a value you pass with
`-f` or `--set`) and is now applied, which allows
every pod to be evicted at once: remove it (`minAvailable=null`, by the same routes) if you rely on a `maxUnavailable` to
keep the old one-pod limit. Otherwise nothing needs to change. A
`minAvailable` you set yourself is refused only where it would allow no disruption. An empty string in the field
the budget uses (`minAvailable: ""`, or `maxUnavailable: ""` while `minAvailable` is unset) used to be ignored and is
now refused.

## App probes

| Probe | Path | Why |
| --- | --- | --- |
| startup | `/api/v1/health` | answers once Node does; it never waits for the Python services, so a slow first start (imports, a model download) is not restarted |
| readiness | `/api/v1/health/ready` when `image.capabilities` lists `ready-probes`, else `/api/v1/health`; `healthCheck.readinessProbe.path` wins | the ready route answers 503 until this pod's query, connectors and indexing services (and the Knowledge Hub read service when it runs) have each answered once, so a new pod gets no traffic while they start |
| liveness | `/api/v1/health/live` when `image.capabilities` lists `live-probes`, else `/api/v1/health`; `healthCheck.livenessProbe.path` wins | the live route reads no store, so a slow dependency cannot restart a healthy pod |

The ready route is a startup gate: once every local service has answered it stays ready without asking again. A store
or service that slows down on every pod at once therefore cannot take every pod out of the Service together. A service
that stops later is restarted by the container's process monitor; `/api/v1/health` and `/api/v1/health/services`
report the current state. Services whose address is on another host (for example parsing with `parsing.enabled`) are
not waited for. An image without the ready route answers it 404 and never turns ready: add `ready-probes` to
`image.capabilities` only for an image whose `ai.pipeshub.capabilities` label lists it.

## Search reranker and other app settings

These values are empty by default, which leaves the variable unset, except where the table names a default. An `extraEnv` entry of the same name wins over the value.

| Value | Variable |
| --- | --- |
| `config.hideEmail` | `HIDE_EMAIL` |
| `config.inviteMailsPerHour` | `INVITE_MAILS_PER_HOUR` |
| `config.indexMaxRemoteImages` | `INDEX_MAX_REMOTE_IMAGES` |
| `config.janitorOrgPurgeDryRun` | `JANITOR_ORG_PURGE_DRY_RUN` (`false` erases the data of deleted organizations; `true` only logs. Empty follows the setting stored in the app, so clearing the value does not by itself stop an erase) |
| `config.janitorConversationRecordRedactionDryRun` | `JANITOR_CONVERSATION_RECORD_REDACTION_DRY_RUN` (`false` empties chat answers that cite a file deleted by an earlier version; `true` makes the whole clean-up of deleted files' text report only. Empty follows the switch stored in the app: if that one turns the removal on, an empty value does not turn it off. With no stored switch they are only counted) |
| `config.queryMaxTurnsPerWorker` | `QUERY_MAX_TURNS_PER_WORKER` |
| `config.nodejsWorkers` | `NODEJS_WORKERS` |
| `config.neo4jTransactionTimeout` | `NEO4J_TRANSACTION_TIMEOUT` (seconds one write into Neo4j may last; 900 by default, as with Compose, `0` for no limit) |
| `config.searchContainerFilter` | `SEARCH_CONTAINER_FILTER` |
| `config.reranker.url`, `.model`, `.wireFormat` | `RERANKER_URL`, `RERANKER_MODEL`, `RERANKER_WIRE_FORMAT` |
| `config.reranker.apiKeySecret.name`, `.key` | `RERANKER_API_KEY`, from your own Secret |
| `config.pdfTables.extraction`, `.hybridShadow` | `PDF_TABLE_EXTRACTION`, `PDF_TABLE_HYBRID_SHADOW` |
| `config.pdfTables.maxTablesPerDoc`, `.timeoutS`, `.docSeconds` | `PDF_TABLE_MODEL_MAX_TABLES_PER_DOC`, `PDF_TABLE_MODEL_TIMEOUT_S`, `PDF_TABLE_MODEL_DOC_SECONDS` |
| `config.pdfTables.spoolDir` | `PIPESHUB_TABLE_SPOOL_DIR` (a directory the app can write to, on the pod's own disk; the chart adds no volume for it. Empty uses the container's temp directory) |

```bash
kubectl -n <namespace> create secret generic pipeshub-reranker --from-literal=api-key=<key>
helm upgrade <release> ./pipeshub-ai -n <namespace> --reset-then-reuse-values \
  --set config.reranker.url=https://api.cohere.com/v2/rerank --set config.reranker.model=rerank-v3.5 \
  --set config.reranker.apiKeySecret.name=pipeshub-reranker --set config.reranker.apiKeySecret.key=api-key
```

The reranker is described in [docs/ai-models.md](../../../docs/ai-models.md#reranking-search-results-outside-the-private-modes-experimental-off-by-default). With `networkPolicy` on, the app reaches it through `networkPolicy.appExternalEgress`, which excludes `networkPolicy.clusterCidrs` and link-local addresses and can be narrowed with `ports`. A reranker inside an excluded range or on another port is blocked until you allow it, for example:

```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: pipeshub-to-reranker
  namespace: <namespace>
spec:
  podSelector:
    matchLabels:
      app.kubernetes.io/instance: <release>
      app.kubernetes.io/component: main
  policyTypes: [Egress]
  egress:
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: <reranker namespace>
          podSelector:
            matchLabels:
              <label of the reranker pods>: <value>
      ports:
        - protocol: TCP
          port: 8080
```

Apply it with `kubectl apply -f`. It adds to the chart's own policies and opens the way for the app pods only; `networkPolicy.egress` would open it for the parsing pods too. If the reranker's namespace restricts incoming traffic, allow it there as well.

## High-Value Features

- Secret validation with fail-fast messages
- Optional startup/readiness/liveness probe tuning
- Optional extra volumes and mounts
- Optional service account creation
- Optional PDB, NetworkPolicy
- Product telemetry switch: `telemetry.collection.enabled: false` sets `TELEMETRY_COLLECTION_FLAG=false`
- Update check switch: `updateCheck.enabled: "off"` sets `UPDATE_CHECK=off` (the daily check for a newer release; on by default)

## Security profile: `hardened`

`hardened` (default `false`) picks the defaults that would break a release upgraded from a chart without them
(ADR-OPS-07). The chart never guesses whether a render is an install or an upgrade (`helm template` in GitOps cannot
tell), so:

- **New install:** pass `--set hardened=true`. Without it the profile is still compatibility, but an install into a
  cluster the chart can read is refused when it would put the privileged DinD sidecar in the app pod by default (see
  "Coding sandbox").
- **Upgrade of an existing release:** leave it unset. Nothing below changes until you set it; NOTES says which
  profile the release runs on every `helm upgrade`.

| Value (unset follows `hardened`) | `hardened=false` (compatibility) | `hardened=true` |
|---|---|---|
| `networkPolicy.enabled`, `networkPolicy.namespaceDefaultDeny` | no NetworkPolicy, as before ADR-OPS-04 | default-deny plus one allow per component pair |
| `securityContext.readOnlyRootFilesystem` (app, parsing pods, sandbox broker) | `false` | `true` |
| `storeSecurity.readOnlyRootFilesystem` (Neo4j, Qdrant, ArangoDB, etcd, builtin MongoDB and Redis) | writable root, as before | read-only root; an emptyDir at each path the store writes outside its data volume (values.yaml `storeSecurity`). The `securityContext.readOnlyRootFilesystem` of Neo4j, Qdrant, ArangoDB or etcd wins for that store; builtin MongoDB and Redis follow `storeSecurity` alone. Kafka and ZooKeeper keep their own `securityContext`. The Bitnami subcharts are read-only on both profiles |
| `config.sandboxMode` | `docker` (app-pod DinD behind the policy proxy) | `broker` (a separate sandbox-broker pod) |
| `kafka.auth.enabled` | PLAINTEXT listeners, no login in the app | SCRAM-SHA-512 on both listeners (SEC-D-06) |
| `mongodb.builtin.nonRoot` | the entrypoint starts as root and drops to `mongodb` | `mongodb` (999) from the start, restricted container |
| `qdrant.podSecurityContext` / `securityContext` (empty) | the `-unprivileged` image run as root, so files an earlier root-running image wrote stay writable | uid 1000, non-root, restricted container; a key you set in `qdrant.securityContext` replaces only that key of the restricted container |
| `PIPESHUB_HARDENED` in the app | `false`: the services' compatibility profile | `true`: the hardened profile |

An explicit value for any row wins over `hardened`. Before you turn on `hardened` for an existing release: Qdrant's
volume must be writable by uid 1000 (`fsGroupChangePolicy: OnRootMismatch` hands over only a volume whose root is not
yet group 1000), turning on Kafka's login restarts the brokers one by one onto SASL, and the network policy needs a
CNI that enforces it and the right `networkPolicy.ingressControllers`. What changes in the services is in
[HARNESS-OFF.md](../../../docs/agent-harness-v2/guides/HARNESS-OFF.md), "Security profile".

Unchanged by the profile: the image tag. Empty `image.tag` renders the chart's `appVersion` with the `image.variant`
suffix (`<appVersion>-slim` by default; `<appVersion>` with `image.variant: ""`), where the chart before rendered `latest`; a chart upgrade then moves to that release's image, which is what upgrading the chart means.

## Agent harness

The agent harness (Beta) runs by default: `agentHarness.enabled: true` (it renders `AGENT_HARNESS_WORKER_ENABLED`
and `AGENT_HARNESS_RELAY_ENABLED`) starts the relay, worker and gateways, idle until an org admin turns on Agent
harness in Labs, which is off by default. `--set agentHarness.enabled=false` runs none of them and serves no harness
route, Labs flag or screen. What the switch covers, and the platform
changes every install gets whatever it says (network policy, non-root stores, store credentials):
[HARNESS-OFF.md](../../../docs/agent-harness-v2/guides/HARNESS-OFF.md).

## Metrics

`metrics.enabled` (the default) turns on two per-pod Prometheus endpoints, each on a container port of its own. Scrape the pods (Prometheus' `kubernetes_sd_configs` role `pod`, or a ServiceMonitor or PodMonitor of your own), never the Service's address: that answers from a different replica each time, so with two replicas a counter or gauge alternates between them.

The chart serves the indexing governor's Prometheus metrics (a fixed set of series with closed labels: no pid, pod, org or record label, at most 320 series). Each pod publishes `/metrics` on the container port named `metrics` (`metrics.port`, default `9091`, plain HTTP, no authentication). `metrics.bind` is the address it listens on: `podIP` (the default) binds the pod's own address through the downward API, `0.0.0.0` listens on every interface, and any other IP address is used as given. The chart sets `PIPESHUB_METRICS_ENABLED`, `PIPESHUB_METRICS_PORT` and `PIPESHUB_METRICS_BIND` from these values.

- Point your Prometheus at the container port named `metrics` of the application pods (path `/metrics`; the pods carry the label `app.kubernetes.io/component: main`).
- The chart no longer renders the application `PodMonitor`. If your release had `metrics.podMonitor.enabled`, the upgrade deletes it: create your own `PodMonitor`, or an equivalent scrape configuration, before you upgrade, or scraping stops. The Redis subchart still renders its own `PodMonitor` when `redis.metrics.enabled` and `redis.metrics.podMonitor.enabled` are both true, so keep the PodMonitor CRD installed in that case.
- With `networkPolicy.enabled: true`, add an ingress rule that lets your Prometheus reach the `metrics` port.
- Product telemetry is separate: the services push it to the collector (see `telemetry.collection.enabled`), and the exporter never touches it.

Node serves its event-loop utilization on the container port named `node-metrics` (`metrics.node.port`, default `9090`) at `/metrics`. The Service lists that port too, for a ServiceMonitor (which scrapes the Service's endpoints one by one), and each pod carries `prometheus.io/scrape`, `prometheus.io/port` and `prometheus.io/path` annotations naming it; an annotation names one port, so scrape the governor's `metrics` port by its name. The earlier `monitoring.serviceMonitor` and `telemetry.otlp` values configured nothing and were removed.

**Agent harness metrics.** Node's merged harness route (its own counters such as `pipeshub_auth_attempts_total`, the gateways', the sandbox broker's and the run store's gauges; the alert rules in `deployment/monitoring/prometheus/agent-harness.rules.yml`) listens only on the pod's loopback (`config.agentHarnessInternalPort`) and takes a scrape credential Node rotates, so no Prometheus outside the pod can read it. Set `metrics.harness.enabled=true` and `metrics.harness.remoteWrite.url` (a Prometheus started with `--web.enable-remote-write-receiver`, or any remote-write receiver): each pod then runs a Prometheus agent that scrapes its own Node with the credential Node writes to a memory-backed volume only the two containers share, and remote-writes every series with `pod` and `namespace` labels. Replicas are separate series: the rules add counters with `sum` and read gauges with `max`, which is right for both per-pod and shared series (the sandbox broker and the run store appear once per pod). With NetworkPolicy on and an in-cluster receiver, list it in `metrics.harness.remoteWrite.peers` (and `remoteWrite.port`); `remoteWrite.bearerTokenSecret` names a Secret key for a receiver that wants a token. Design: ADR-OPS-05.

## Store usage reporting

Every store the chart runs starts with its vendor's usage reporting off, so a cluster without internet access makes no
lookups for it. `deployment/helm/tests/test_store_telemetry.py` checks each rendered store container.

| Store | What reports | Switch (default) | Turn it back on |
| --- | --- | --- | --- |
| Qdrant | anonymous usage to telemetry.qdrant.io | `qdrant.env.QDRANT__TELEMETRY_DISABLED: "true"` | `"false"` |
| Neo4j 5 | the server's usage report; Neo4j Browser's usage analytics | `neo4j.env.NEO4J_dbms_usage__report_enabled: "false"`, `neo4j.env.NEO4J_client_allow__telemetry: "false"` | `"true"`. Neo4j refuses to start on a setting name it does not know |
| ArangoDB (before 3.12.10) | telemetrics that arangosh fetches from the server and sends | `arango.telemetricsApi: false` (`--server.telemetrics-api=false`) | `true` |
| MongoDB | mongosh (probes, the initiate job, an operator's shell); mongod 7.0 and later has no free monitoring | `mongodb.mongoshTelemetry: false`: `/etc/mongosh.conf` with `forceDisableTelemetry: true` from the `<release>-mongosh-config` ConfigMap, mounted through `mongodb.extraVolumes`, `mongodb.arbiter.extraVolumes` and `mongodb.hidden.extraVolumes` for the subchart (keep those entries when you set your own) | `true` |
| Redis | nothing: the server has no usage reporting | — | — |

## Validation

```bash
helm lint ./deployment/helm/pipeshub-ai
helm template pipeshub-ai ./deployment/helm/pipeshub-ai \
  -f ./deployment/helm/pipeshub-ai/values-local.yaml \
  --set secretKey="test" \
  --set mongodb.auth.rootPassword="test" \
  --set redis.auth.password="test" \
  --set neo4j.auth.password="test" \
  --set qdrant.apiKey="test" \
  --set "mongodb.auth.usernames[0]=pipeshub" \
  --set "mongodb.auth.passwords[0]=test" \
  --set "mongodb.auth.databases[0]=pipeshub"
```

CI runs two broader checks on every pull request that touches the chart, and
weekly (`.github/workflows/helm-chart.yml`). Both run locally too:

```bash
# Lint, render and schema-check every supported configuration, and confirm
# the misconfigurations the chart refuses are still refused (helm, kubeconform)
bash deployment/helm/tests/check_chart.sh

# Install into a throwaway single-node kind cluster and wait for every core
# service to report healthy (kind, kubectl, helm, docker)
bash deployment/helm/tests/kind_smoke.sh
SMOKE_VARIANT=arangodb-redis bash deployment/helm/tests/kind_smoke.sh
```

## Production Checklist

- Set all passwords, `secretKey` and `qdrant.apiKey` securely. Where the image can, the app reads `secretKey` from a
  file in a Secret volume (`secretKeyAsFile: true`, the default; ADR-KEY-02 D8), so it is not in the pod's environment.
  Releases up to 1.3, and images the chart cannot tell apart (a moving or custom tag), get the `SECRET_KEY` variable
- Running an app image the chart's `auto` does not describe: set `image.capabilities` to its `ai.pipeshub.capabilities` label
  (`docker image inspect <image> --format '{{ index .Config.Labels "ai.pipeshub.capabilities" }}'`), or `none` for an
  image without the label, which includes every image published up to 1.3.0 (under `hardened`, those releases also need
  `securityContext.readOnlyRootFilesystem=false`: they write a log file under `/app` at start). The chart then renders only what that image runs: without `secret-key-file` the key is
  an environment variable, without `sandbox-broker` code runs on `docker` (and `config.sandboxMode=broker` is
  refused), and without `agent-harness` the harness is off
- Configure ingress/TLS
- Enable `podDisruptionBudget` for HA (see Pod disruption budgets)
- Set `hardened=true` (new installs), which turns `networkPolicy` on (ADR-OPS-04); keep it on, on a CNI that enforces it, and set `networkPolicy.ingressControllers`, `clusterCidrs` and, for a KV store outside the cluster, `networkPolicy.sandboxBroker.extraEgress`
- Check the open-file limit the MongoDB pods run with (see Open-file limits); 64000 is what mongod asks for
- Validate upgrade path in non-production first

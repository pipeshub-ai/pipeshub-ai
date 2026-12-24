# Deploy PipesHub on Google Kubernetes Engine

This installs PipesHub on a regional GKE Standard cluster with private nodes. Databases use one SSD persistent disk per pod; the two app pods share a Filestore volume. Traffic comes in through a GKE Gateway.

**This guide has not been tested on a live cluster.** Its manifests and Helm commands are checked against the chart, and its cloud commands against Google's documentation. Try it on a throwaway project first.

What you get:

- MongoDB, three members, replica set `rs0`
- Redis, one primary and one replica. Redis Streams is the event bus, and the same Redis holds the key-value store, encrypted with `secret-key`
- Qdrant, three nodes, each shard kept on two
- Neo4j Community, one node. Community cannot cluster
- The app, two replicas, with code execution in a privileged Docker-in-Docker sidecar on the `app` node pool

The cluster must be a GKE Standard cluster: the sandbox needs a privileged container.

Check the [GKE documentation](https://cloud.google.com/kubernetes-engine/docs) if `gcloud` rejects a flag. Run every command from the root of a clone of this repository.

## 1. Prerequisites

- A Google Cloud project with billing, and rights to create GKE clusters, disks, Filestore instances, addresses and certificates
- `gcloud`, `kubectl`, the [`gke-gcloud-auth-plugin`](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/cluster-access-for-kubectl) that `kubectl` signs in with, `helm` 3.11 or newer, `openssl`
- An Amazon S3 bucket and an access key for it, for uploaded files (see step 7). Google Cloud Storage is not an option, so this is an account outside Google Cloud
- Docker, only for the image check under [Security profile](#security-profile)
- A hostname you can add DNS records for

```bash
export PROJECT_ID=my-project
export REGION=us-central1
export CLUSTER=pipeshub
export NAMESPACE=pipeshub
export PIPESHUB_HOST=pipeshub.example.com
export ADMIN_CIDR=203.0.113.0/24   # where kubectl runs from

gcloud config set project "$PROJECT_ID"
gcloud services enable compute.googleapis.com container.googleapis.com file.googleapis.com \
  certificatemanager.googleapis.com secretmanager.googleapis.com
```

## 2. Create the cluster

`--num-nodes` is per zone, so each pool below is three nodes, one per zone. The pools have a fixed size.

```bash
gcloud container clusters create "$CLUSTER" --region "$REGION" --release-channel regular \
  --num-nodes 1 --machine-type n2-standard-8 --node-labels pipeshub/role=app \
  --enable-ip-alias --enable-dataplane-v2 --gateway-api standard \
  --workload-pool "${PROJECT_ID}.svc.id.goog" \
  --enable-private-nodes \
  --enable-master-authorized-networks --master-authorized-networks "$ADMIN_CIDR"

gcloud container node-pools create data --cluster "$CLUSTER" --region "$REGION" \
  --num-nodes 1 --machine-type n2-standard-8 \
  --node-labels pipeshub/role=data --node-taints pipeshub/role=data:NoSchedule

gcloud container clusters update "$CLUSTER" --region "$REGION" \
  --update-addons=GcePersistentDiskCsiDriver=ENABLED,GcpFilestoreCsiDriver=ENABLED
```

Private nodes need Cloud NAT to reach image registries, model APIs and connected sources:

```bash
gcloud compute routers create pipeshub-router --network default --region "$REGION"
gcloud compute routers nats create pipeshub-nat --router pipeshub-router --router-region "$REGION" \
  --nat-all-subnet-ip-ranges --auto-allocate-nat-external-ips

gcloud container clusters get-credentials "$CLUSTER" --region "$REGION"
kubectl get nodes -L pipeshub/role,topology.kubernetes.io/zone
```

On a VPC other than `default`, set that network in [`deployment/helm/gke/storageclasses.yaml`](../../deployment/helm/gke/storageclasses.yaml) too.

## 3. Address, certificate and TLS policy

```bash
gcloud compute addresses create pipeshub --global

gcloud certificate-manager dns-authorizations create pipeshub --domain="$PIPESHUB_HOST"
gcloud certificate-manager dns-authorizations describe pipeshub \
  --format='value(dnsResourceRecord.name,dnsResourceRecord.type,dnsResourceRecord.data)'
```

Add the CNAME record it prints at your DNS provider. Then:

```bash
gcloud certificate-manager certificates create pipeshub --domains="$PIPESHUB_HOST" --dns-authorizations=pipeshub
gcloud certificate-manager maps create pipeshub
gcloud certificate-manager maps entries create pipeshub --map=pipeshub --certificates=pipeshub --hostname="$PIPESHUB_HOST"
gcloud compute ssl-policies create pipeshub-tls --profile MODERN --min-tls-version 1.2
```

Create an A record for your hostname with this address:

```bash
gcloud compute addresses describe pipeshub --global --format='value(address)'
```

## 4. Storage classes and namespace

```bash
kubectl apply -f deployment/helm/gke/storageclasses.yaml
kubectl create namespace "$NAMESPACE"
kubectl label namespace "$NAMESPACE" pod-security.kubernetes.io/enforce=privileged
```

## 5. Secrets

```bash
kubectl create secret generic pipeshub-ai-secrets -n "$NAMESPACE" \
  --from-literal=secret-key="$(openssl rand -hex 32)" \
  --from-literal=mongodb-username=root \
  --from-literal=mongodb-password="$(openssl rand -hex 24)" \
  --from-literal=redis-password="$(openssl rand -hex 24)" \
  --from-literal=neo4j-password="$(openssl rand -hex 24)" \
  --from-literal=qdrant-api-key="$(openssl rand -hex 24)"
```

`secret-key` encrypts the key-value store. If you lose it or change it, stored credentials cannot be decrypted. Copy the whole Secret, passwords included, to Secret Manager now:

```bash
kubectl get secret -n "$NAMESPACE" pipeshub-ai-secrets -o json |
  gcloud secrets create pipeshub-ai-secrets --replication-policy=automatic --data-file=-
```

## 6. Install

Keep your settings in one file, and pass it to every upgrade.

```bash
cat > pipeshub-gke.yaml <<YAML
image:
  tag: "1.3.0-slim"
  # Releases up to 1.3.0 do not have what the chart's default expects (no ai.pipeshub.capabilities
  # label). For a release that has the label, delete this line.
  capabilities: "none"
secretManagement:
  existingSecrets:
    enabled: true
    appSecretName: pipeshub-ai-secrets
config:
  frontendPublicUrl: "https://${PIPESHUB_HOST}"
  allowedOrigins: "https://${PIPESHUB_HOST}"
httpRoute:
  hostnames:
    - ${PIPESHUB_HOST}
YAML

helm dependency build ./deployment/helm/pipeshub-ai
helm upgrade --install pipeshub-ai ./deployment/helm/pipeshub-ai -n "$NAMESPACE" \
  -f deployment/helm/pipeshub-ai/values-gke.yaml -f pipeshub-gke.yaml \
  --set httpRoute.enabled=false \
  --wait --timeout 30m
```

`--set httpRoute.enabled=false` keeps the app private for this first install. The release name must be `pipeshub-ai`. The first install pulls large images and provisions the Filestore instance; 15 to 20 minutes is normal.

```bash
kubectl get pods -n "$NAMESPACE" -o wide
```

### Security profile

These settings leave `hardened` off. The 1.3.0 image stops at start under it, because its start script writes a log file under `/app`, which is then read-only. Leaving it off has a cost:

- the chart creates **no NetworkPolicies**, so every pod in the cluster can reach the app's ports and the databases (which still ask for their passwords)
- the root file systems of the app and the data stores stay writable
- code runs in the Docker-in-Docker sidecar, not in a separate sandbox broker pod

The full list is in the "Security profile" table of [HARNESS-OFF.md](../agent-harness-v2/guides/HARNESS-OFF.md).

You can turn it on when you run an image that has the `ai.pipeshub.capabilities` label. Images with that label log to stdout only, so nothing writes under `/app` at start. Check the image:

```bash
IMAGE=pipeshubai/pipeshub-ai:1.3.0-slim   # put the tag you want to move to
docker pull "$IMAGE"
docker image inspect --format '{{index .Config.Labels "ai.pipeshub.capabilities"}}' "$IMAGE"
```

An empty line means the image has no label. If it prints a list, set that tag, delete the `capabilities: "none"` line, add the line `hardened: true` to your settings file and upgrade. Read the table first: it changes more than the file systems. This has not been run on a live cluster, so try it on a test install first.

## 7. Create the first admin, before anything is public

Until an admin exists, anyone who reaches the app can create it. No route exists yet, so reach the app through your own connection to the cluster:

```bash
kubectl port-forward -n "$NAMESPACE" svc/pipeshub-ai 3001:3001
```

Open `http://localhost:3001`, create the first admin account and check that you can sign in. Finish all the setup steps on localhost: Storage comes after the AI model step. Then stop the port-forward with Ctrl-C.

**Storage:** if you are asked to choose it, pick Amazon S3, never Local, on 1.3.0. The setup page of that release offers only those two. That release writes Local uploads to a temporary disk inside each pod, not to the shared volume: they are lost when the pod is replaced, and the two pods do not see each other's files. Local is preselected, so change it. Local becomes safe with a release after 1.3.0.

The access key needs `s3:PutObject`, `s3:GetObject` and `s3:DeleteObject` on the bucket; [step 8 of the EKS guide](aws-eks.md#8-store-files-in-s3) shows how to create the bucket and its policy. There is no Google Cloud Storage option, and model providers such as Vertex AI take their own key, which you enter in the product.

## 8. Publish it

Now create the Gateway, then run the upgrade, which adds the route:

```bash
kubectl apply -n "$NAMESPACE" -f deployment/helm/gke/gateway.yaml
```

```bash
helm upgrade pipeshub-ai ./deployment/helm/pipeshub-ai -n "$NAMESPACE" \
  -f deployment/helm/pipeshub-ai/values-gke.yaml -f pipeshub-gke.yaml \
  --wait --timeout 30m
kubectl get gateway,httproute,gcpbackendpolicy,healthcheckpolicy -n "$NAMESPACE"
curl -fsS -o /dev/null -w '%{http_code}\n' "https://${PIPESHUB_HOST}/api/v1/health"
```

The load balancer takes several minutes to start serving. Expect `200`.

### Timeouts and health checks

The load balancer's default backend timeout, 30 seconds, limits the [whole response](https://cloud.google.com/load-balancing/docs/https/request-distribution), so it would cut streamed answers. `values-gke.yaml` raises it to one day with a `GCPBackendPolicy`, gives removed pods 300 seconds to finish their requests, and points the load balancer's health check at the app's readiness path with a `HealthCheckPolicy`.

## 9. Connector OAuth and webhooks

Only the dashboard (port 3001) is public by default. If a connector needs an OAuth callback or a webhook, add a second name: create its certificate and map entry and its A record as in step 3, then add to `pipeshub-gke.yaml` and run the `helm upgrade` command again:

```yaml
httpRoute:
  hostnames:
    - pipeshub.example.com
  connectorHostnames:
    - connect.example.com
config:
  frontendPublicUrl: "https://pipeshub.example.com"
  allowedOrigins: "https://pipeshub.example.com"
  connectorPublicBackend: "https://connect.example.com"
```

## 10. Upgrades

Take a backup first. Update your clone, set the new `image.tag` in `pipeshub-gke.yaml`, then:

```bash
helm dependency build ./deployment/helm/pipeshub-ai
helm upgrade pipeshub-ai ./deployment/helm/pipeshub-ai -n "$NAMESPACE" \
  -f deployment/helm/pipeshub-ai/values-gke.yaml -f pipeshub-gke.yaml \
  --wait --timeout 30m
```

Never change `secret-key`. Before you delete `capabilities: "none"` or turn `hardened` on, read [Security profile](#security-profile). Upgrade GKE node pools one at a time; Neo4j and the Redis primary have one pod each and are briefly unavailable while their node drains.

## 11. Backups and restore

[Backup for GKE](https://cloud.google.com/kubernetes-engine/docs/add-on/backup-for-gke/concepts/backup-for-gke) snapshots the persistent disks and saves the Kubernetes objects:

```bash
gcloud services enable gkebackup.googleapis.com
gcloud container clusters update "$CLUSTER" --region "$REGION" --update-addons=BackupRestore=ENABLED
gcloud beta container backup-restore backup-plans create pipeshub-daily \
  --project="$PROJECT_ID" --location="$REGION" \
  --cluster="projects/${PROJECT_ID}/locations/${REGION}/clusters/${CLUSTER}" \
  --all-namespaces --include-secrets --include-volume-data \
  --cron-schedule="0 3 * * *" --backup-retain-days=30
```

It does **not** copy the data on Filestore. Back that up separately, and on a schedule of your own:

```bash
HANDLE="$(kubectl get pv "$(kubectl get pvc -n "$NAMESPACE" pipeshub-ai -o jsonpath='{.spec.volumeName}')" -o jsonpath='{.spec.csi.volumeHandle}')"
IFS=/ read -r _ FS_ZONE FS_INSTANCE FS_SHARE <<<"$HANDLE"
gcloud filestore backups create "pipeshub-files-$(date +%Y%m%d)" --region="$REGION" \
  --instance="$FS_INSTANCE" --instance-zone="$FS_ZONE" --file-share="$FS_SHARE"
```

Snapshots are crash-consistent and each disk is taken on its own. For a consistent set, stop writes first. Uploaded files are in your S3 bucket, not in these backups; protect them there. A restore without the matching `secret-key` cannot read the key-value store. Test a restore before you rely on it.

## 12. Remove everything

The storage classes keep disks and file shares when claims are deleted, so they are removed by hand, and they cost money until then.

```bash
kubectl delete -n "$NAMESPACE" -f deployment/helm/gke/gateway.yaml     # releases the load balancer
helm uninstall pipeshub-ai -n "$NAMESPACE"
kubectl get pv -o custom-columns=NAME:.metadata.name,CLAIM:.spec.claimRef.name,HANDLE:.spec.csi.volumeHandle
```

Note the handles: they name this install's disks and Filestore instance. **The next commands destroy the data.**

```bash
gcloud container clusters delete "$CLUSTER" --region "$REGION"
gcloud compute disks list --filter='name~^pvc-'        # delete the ones you noted: gcloud compute disks delete NAME --zone ZONE
gcloud filestore instances list                        # delete yours: gcloud filestore instances delete NAME --zone ZONE

gcloud compute routers delete pipeshub-router --region "$REGION"
gcloud compute addresses delete pipeshub --global
gcloud compute ssl-policies delete pipeshub-tls
gcloud certificate-manager maps entries delete pipeshub --map=pipeshub
gcloud certificate-manager maps delete pipeshub
gcloud certificate-manager certificates delete pipeshub
gcloud certificate-manager dns-authorizations delete pipeshub
```

Delete the DNS records, the backup plan and its backups, and, only when you no longer need any backup, the `pipeshub-ai-secrets` entry in Secret Manager.

## Cost drivers

See the [pricing calculator](https://cloud.google.com/products/calculator) for your region. In rough order:

- Six `n2-standard-8` nodes, running all the time
- The Filestore instance, billed at least for the tier's [minimum capacity](https://cloud.google.com/filestore/docs/service-tiers) whatever the claim asks for
- SSD persistent disks: about 600 GiB across the databases, plus node boot disks
- The GKE cluster management fee, the load balancer, Cloud NAT and outbound traffic
- Backups, and model API usage, which this guide does not estimate

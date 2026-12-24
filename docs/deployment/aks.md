# Deploy PipesHub on Azure Kubernetes Service

This installs PipesHub on a zone-spread AKS Standard cluster. Databases use one premium managed disk per pod; the two app pods share an Azure Files share. Traffic comes in through the application routing add-on's [Gateway API implementation](https://learn.microsoft.com/en-us/azure/aks/app-routing-gateway-api). The add-on's older NGINX ingress is [no longer supported](https://learn.microsoft.com/en-us/azure/aks/app-routing-nginx-to-gateway-api-migration) after November 2026; do not use it for a new install.

**This guide has not been tested on a live cluster.** Its manifests and Helm commands are checked against the chart, and its cloud commands against Microsoft's documentation. Try it on a throwaway subscription first.

What you get:

- MongoDB, three members, replica set `rs0`
- Redis, one primary and one replica. Redis Streams is the event bus, and the same Redis holds the key-value store, encrypted with `secret-key`
- Qdrant, three nodes, each shard kept on two
- Neo4j Community, one node. Community cannot cluster
- The app, two replicas, with code execution in a privileged Docker-in-Docker sidecar on the `app` node pool

The sandbox needs a privileged container. A policy that denies privileged containers (Azure Policy or deployment safeguards) must exempt the `pipeshub` namespace.

Check the [AKS documentation](https://learn.microsoft.com/en-us/azure/aks/) if `az` rejects a flag. Run every command from the root of a clone of this repository.

## 1. Prerequisites

- An Azure subscription with rights to create AKS clusters, disks, storage accounts and Key Vaults, and enough vCPU quota for 9 nodes
- `az` 2.86.0 or newer, `kubectl`, `helm` 3.11 or newer, `openssl`
- An Amazon S3 bucket and an access key for it, for uploaded files (see step 6). The setup page of 1.3.0 does not offer Azure Blob Storage, so this is an account outside Azure
- Docker, only for the image check under [Security profile](#security-profile)
- A hostname you can add DNS records for, and a TLS certificate for it (full chain and key, PEM)

```bash
export LOCATION=eastus2
export RESOURCE_GROUP=pipeshub
export CLUSTER=pipeshub
export NAMESPACE=pipeshub
export PIPESHUB_HOST=pipeshub.example.com
export ADMIN_CIDR=203.0.113.0/24   # where kubectl runs from
export VAULT=pipeshub-kv-example   # a globally unique Key Vault name
```

## 2. Create the cluster

The node pools have a fixed size. The two user pools hold the app and the databases.

```bash
az group create --name "$RESOURCE_GROUP" --location "$LOCATION"

az aks create --resource-group "$RESOURCE_GROUP" --name "$CLUSTER" --location "$LOCATION" --tier standard \
  --nodepool-name system --node-count 3 --node-vm-size Standard_D4s_v5 --zones 1 2 3 \
  --network-plugin azure --network-plugin-mode overlay --network-dataplane cilium \
  --enable-oidc-issuer --enable-workload-identity \
  --enable-gateway-api --enable-app-routing-istio \
  --api-server-authorized-ip-ranges "$ADMIN_CIDR" --generate-ssh-keys

az aks nodepool add --resource-group "$RESOURCE_GROUP" --cluster-name "$CLUSTER" --name app --mode User \
  --node-count 3 --node-vm-size Standard_D8s_v5 --zones 1 2 3 --labels pipeshub/role=app
az aks nodepool add --resource-group "$RESOURCE_GROUP" --cluster-name "$CLUSTER" --name data --mode User \
  --node-count 3 --node-vm-size Standard_D8s_v5 --zones 1 2 3 --labels pipeshub/role=data \
  --node-taints pipeshub/role=data:NoSchedule

az aks get-credentials --resource-group "$RESOURCE_GROUP" --name "$CLUSTER"
kubectl get nodes -L pipeshub/role,topology.kubernetes.io/zone
kubectl get gatewayclass approuting-istio
```

The last command must show `ACCEPTED True`.

## 3. Storage classes, namespaces and TLS

```bash
kubectl apply -f deployment/helm/aks/storageclasses.yaml
kubectl create namespace "$NAMESPACE"
kubectl label namespace "$NAMESPACE" pod-security.kubernetes.io/enforce=privileged
kubectl create namespace pipeshub-gateway
kubectl create secret tls pipeshub-tls -n pipeshub-gateway --cert fullchain.pem --key privkey.pem
```

The storage classes use zone-redundant SKUs, which [not every region has](https://learn.microsoft.com/en-us/azure/storage/common/redundancy-regions-zrs); edit the file to `Premium_LRS` there. Azure Files over SMB mounts with the storage account key, so a policy that forbids shared-key access blocks the app volume.

To manage the certificate in Key Vault instead of by hand, see [Azure DNS and TLS for application routing](https://learn.microsoft.com/en-us/azure/aks/app-routing-gateway-api-dns-tls).

## 4. Secrets

```bash
kubectl create secret generic pipeshub-ai-secrets -n "$NAMESPACE" \
  --from-literal=secret-key="$(openssl rand -hex 32)" \
  --from-literal=mongodb-username=root \
  --from-literal=mongodb-password="$(openssl rand -hex 24)" \
  --from-literal=redis-password="$(openssl rand -hex 24)" \
  --from-literal=neo4j-password="$(openssl rand -hex 24)" \
  --from-literal=qdrant-api-key="$(openssl rand -hex 24)"
```

`secret-key` encrypts the key-value store. If you lose it or change it, stored credentials cannot be decrypted. Copy the whole Secret, passwords included, to Key Vault now. With Azure RBAC on the vault (the default), you first need the `Key Vault Secrets Officer` role on it.

```bash
az keyvault create --name "$VAULT" --resource-group "$RESOURCE_GROUP" --location "$LOCATION"
az keyvault secret set --vault-name "$VAULT" --name pipeshub-ai-secrets --file /dev/stdin --output none \
  <<<"$(kubectl get secret -n "$NAMESPACE" pipeshub-ai-secrets -o json)"
```

## 5. Install

Keep your settings in one file, and pass it to every upgrade.

```bash
cat > pipeshub-aks.yaml <<YAML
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
  -f deployment/helm/pipeshub-ai/values-aks.yaml -f pipeshub-aks.yaml \
  --set httpRoute.enabled=false \
  --wait --timeout 30m
```

`--set httpRoute.enabled=false` keeps the app private for this first install. The release name must be `pipeshub-ai`, in the namespace `pipeshub`. The first install pulls large images; 10 to 15 minutes is normal.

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

An empty line means the image has no label.

If it prints a list, set that tag, delete the `capabilities: "none"` line, add the line `hardened: true` to your settings file and upgrade. Read the table first: it changes more than the file systems. This has not been run on a live cluster, so try it on a test install first.

Before you turn `hardened` on, set [LocalDNS](https://learn.microsoft.com/en-us/azure/aks/localdns-custom#disable-localdns-on-a-node-pool) to `Disabled` on every node pool. AKS turns it on by default from Kubernetes 1.37.2; it answers DNS from an address on the node, which the chart's network policies would block, and on this data plane a `NetworkPolicy` [cannot allow a node address](https://learn.microsoft.com/en-us/azure/aks/azure-cni-powered-by-cilium). Changing it reimages the nodes, which briefly stops the single-pod databases.

## 6. Create the first admin, before anything is public

Until an admin exists, anyone who reaches the app can create it. No route exists yet, so reach the app through your own connection to the cluster:

```bash
kubectl port-forward -n "$NAMESPACE" svc/pipeshub-ai 3001:3001
```

Open `http://localhost:3001`, create the first admin account and check that you can sign in. Finish all the setup steps on localhost: Storage comes after the AI model step. Then stop the port-forward with Ctrl-C.

**Storage:** if you are asked to choose it, pick Amazon S3, never Local, on 1.3.0. The setup page of that release offers only those two. That release writes Local uploads to a temporary disk inside each pod, not to the shared volume: they are lost when the pod is replaced, and the two pods do not see each other's files. Local is preselected, so change it. Local becomes safe with a release after 1.3.0.

The access key needs `s3:PutObject`, `s3:GetObject` and `s3:DeleteObject` on the bucket; [step 8 of the EKS guide](aws-eks.md#8-store-files-in-s3) shows how to create the bucket and its policy. The app does not sign in to Azure OpenAI with a managed identity.

## 7. Publish it

Now create the Gateway and its DNS record.

```bash
kubectl apply -n pipeshub-gateway -f deployment/helm/aks/gateway.yaml
kubectl wait --for=condition=programmed gateway/pipeshub-gateway -n pipeshub-gateway --timeout 10m
kubectl get gateway pipeshub-gateway -n pipeshub-gateway -o jsonpath='{.status.addresses[0].value}'
```

Create an A record for your hostname with that address.

The Gateway's Service uses `externalTrafficPolicy: Local` so that the app sees each client's address; sign-in rate limits count by it. Check that it took effect and that no health-probe annotation is left on the Service:

```bash
kubectl get service pipeshub-gateway-approuting-istio -n pipeshub-gateway -o yaml
```

Then run the upgrade, which adds the route:

```bash
helm upgrade pipeshub-ai ./deployment/helm/pipeshub-ai -n "$NAMESPACE" \
  -f deployment/helm/pipeshub-ai/values-aks.yaml -f pipeshub-aks.yaml \
  --wait --timeout 30m
kubectl get httproute -n "$NAMESPACE"
curl -fsS -o /dev/null -w '%{http_code}\n' "https://${PIPESHUB_HOST}/api/v1/health"
curl -s -o /dev/null -w '%{http_code}\n' "http://${PIPESHUB_HOST}/"
```

Expect `200`, then `301`. `values-aks.yaml` turns the route's request timeout off (`timeouts.request: 0s`), so a long streamed answer is not cut.

## 8. Connector OAuth and webhooks

Only the dashboard (port 3001) is public by default. If a connector needs an OAuth callback or a webhook, add a second name: cover it with the certificate, point its A record at the Gateway, then add to `pipeshub-aks.yaml` and run the `helm upgrade` command again:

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

## 9. Upgrades

Take a backup first. Update your clone, set the new `image.tag` in `pipeshub-aks.yaml`, then:

```bash
helm dependency build ./deployment/helm/pipeshub-ai
helm upgrade pipeshub-ai ./deployment/helm/pipeshub-ai -n "$NAMESPACE" \
  -f deployment/helm/pipeshub-ai/values-aks.yaml -f pipeshub-aks.yaml \
  --wait --timeout 30m
```

Never change `secret-key`. Before you delete `capabilities: "none"` or turn `hardened` on, read [Security profile](#security-profile). Neo4j and the Redis primary have one pod each and are briefly unavailable while their node drains. Replace the TLS Secret before the certificate expires.

## 10. Backups and restore

Use [Azure Backup for AKS](https://learn.microsoft.com/en-us/azure/backup/azure-kubernetes-service-backup-overview) on the `pipeshub` and `pipeshub-gateway` namespaces. It snapshots both the managed disks and the SMB file share; it skips NFS shares. Files volumes keep backups for at most 30 days and are not copied out to the vault tier. The backup vault must be in the cluster's region. [Configure it](https://learn.microsoft.com/en-us/azure/backup/azure-kubernetes-service-cluster-backup) in the portal or CLI.

Snapshots are crash-consistent and each disk is taken on its own. For a consistent set, stop writes first. Uploaded files are in your S3 bucket, not in these backups; protect them there. A restore without the matching `secret-key` cannot read the key-value store. Test a restore before you rely on it.

## 11. Remove everything

The storage classes keep disks and file shares when claims are deleted. They live in the cluster's node resource group (`MC_...`) and go with the cluster. **This destroys the data**; restore points in the backup vault and the Key Vault copy of the secrets are separate.

```bash
kubectl delete -n pipeshub-gateway -f deployment/helm/aks/gateway.yaml   # releases the load balancer
helm uninstall pipeshub-ai -n "$NAMESPACE"
kubectl get pv -o custom-columns=NAME:.metadata.name,CLAIM:.spec.claimRef.name,HANDLE:.spec.csi.volumeHandle
az aks show --resource-group "$RESOURCE_GROUP" --name "$CLUSTER" --query nodeResourceGroup --output tsv
az aks delete --resource-group "$RESOURCE_GROUP" --name "$CLUSTER"
```

Then check that no disk or storage account from the list above is left, and delete the DNS records. Delete the resource group (`az group delete --name "$RESOURCE_GROUP"`) only when you no longer need the Key Vault copy of `secret-key` or any backup stored in it. A deleted vault is [kept soft-deleted](https://learn.microsoft.com/en-us/azure/key-vault/general/soft-delete-overview), 90 days by default, and its name cannot be reused until then unless you purge it.

## Cost drivers

See the [pricing calculator](https://azure.microsoft.com/en-us/pricing/calculator/) for your region. In rough order:

- Three `Standard_D4s_v5` and six `Standard_D8s_v5` nodes, running all the time
- Premium zone-redundant disks: about 600 GiB across the databases, plus node OS disks
- The Azure Files premium share
- The AKS Standard tier fee, the load balancer, outbound traffic
- Backups, Key Vault, and model API usage, which this guide does not estimate

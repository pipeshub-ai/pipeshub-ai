# Deploy PipesHub on Amazon EKS

This installs PipesHub on a private EKS cluster. Databases use encrypted EBS gp3 volumes, one per pod. Nothing uses NFS or EFS.

What you get:

- MongoDB 8.0.17, three members, replica set `rs0`
- Redis 7.4, one master and one replica. Redis Streams is the event bus. The same Redis holds the key-value store. Values in that store are encrypted with AES-256-GCM using `secret-key`
- Qdrant, three nodes, each shard kept on two nodes
- Neo4j Community, one node. Community cannot cluster. Backups are EBS snapshots
- The app, two replicas, with code execution in a Docker sandbox on a separate node group

The app pods do not share a disk. Set blob storage to S3 before anyone uploads a file. Files written to local disk exist only on the pod that wrote them.

Existing installs that already use the Bitnami MongoDB and Redis charts should stay on those charts. The data directories and disk names differ. This guide is for a new cluster.

## Quick install: one command

`deployment/helm/aws/deploy.sh` does steps 1 to 10 below for you. It takes 45 to 60 minutes, mostly waiting for EKS.

You need AWS credentials (`aws sts get-caller-identity` works) and a hostname. If `aws` (v2), `eksctl`, `kubectl`, or `helm` is missing or too old, the script offers to install it; see step 1. If the hostname's domain is a public Route 53 zone in the same account, the script also creates the certificate validation record and the DNS record. Otherwise it prints each record for you to add at your DNS provider and waits.

```bash
./deployment/helm/aws/deploy.sh --domain pipeshub.example.com --region us-east-1 \
  --inbound-cidrs 203.0.113.0/24,198.51.100.7/32
```

`--inbound-cidrs` lists the address ranges that may reach the load balancer, for example your office and VPN. A new install with an internet-facing load balancer stops without it, before anything is created: with a release that does not ask for a [setup token](#setup-token), the default image included, anyone who reaches the load balancer before the first administrator exists can create it. Include the public address of the machine you run this from, or the last health check cannot pass. Ranges that cover the internet, such as `0.0.0.0/0`, are refused unless you add `--allow-public-access`. On a new install that flag alone also opens the load balancer to everyone; on an existing one it changes nothing by itself.

To change the ranges later, for example to open the site once the administrator exists, change only that annotation. This keeps everything else the release has, a [connector host](#9-connector-oauth) included (Helm 3.14 or later):

```bash
helm upgrade pipeshub-ai ./deployment/helm/pipeshub-ai -n pipeshub \
  --reset-then-reuse-values \
  --set-string 'ingress.annotations.alb\.ingress\.kubernetes\.io/inbound-cidrs=0.0.0.0/0' \
  --wait --timeout 30m
```

Escape the comma between two ranges as `\,`. If a values file sets the annotation, change it there too, or the next `deploy.sh` run puts the old ranges back. `deploy.sh` with a new `--inbound-cidrs` works as well (`--allow-public-access --inbound-cidrs 0.0.0.0/0` to open the site), but it sets only the dashboard host: a connector host you added by hand is lost unless a values file in `PIPESHUB_EXTRA_VALUES` lists both hosts, the dashboard first.

A later run without `--inbound-cidrs` keeps the ranges in use. An install made before this option existed keeps its open load balancer and gets a warning; pass `--inbound-cidrs` once to limit it. Your own security groups (`alb.ingress.kubernetes.io/security-groups`) and the load balancer's scheme are kept too. With your own security groups, ranges have no effect: AWS Load Balancer Controller ignores them, so the scripts refuse the two together. Limit access in those groups instead. A version of these scripts from before `--inbound-cidrs` does not keep the ranges; if you go back to one, set the annotation in a values file first.

The app image is the slim image of the release named by `appVersion` in `deployment/helm/pipeshub-ai/Chart.yaml`, for example `pipeshubai/pipeshub-ai:1.3.0-slim`. Pass `--image` to use another public tag, such as `pipeshubai/pipeshub-ai:nightly`. A private image also needs a registry token. The token is stored only as a Kubernetes pull secret. It is not written into the chart and it is not printed.

```bash
PIPESHUB_DOCKER_TOKEN='...' ./deployment/helm/aws/deploy.sh \
  --domain pipeshub.example.com \
  --region us-east-1 \
  --inbound-cidrs 203.0.113.0/24 \
  --image myorg/pipeshub-ai:1.2.0
```

`--image` is `account/image` or `account/image:tag`. With no tag, it is that same release, so your registry must hold that tag (`<appVersion>-slim`); name the tag to keep another one. The Docker username defaults to that account. Pass `--docker-username` when the token belongs to a different user, such as a robot account for an organization image. Omit the token and `--image` to deploy the public image. Pass both again on later runs: a run without them switches back to the public image. Prefer `PIPESHUB_DOCKER_TOKEN` over `--docker-token` so the token is not saved in shell history.

**Released images need one more setting.** No image published up to 1.3.0, the default included, reads the encryption
key the way the chart sends it by default (`SECRET_KEY_FILE`). Those releases also write a log file under `/app` at
start, which the read-only root filesystem of a new (hardened) install refuses. Before the command above, put both
settings in a values file and point `PIPESHUB_EXTRA_VALUES` at it, on the first run and on every later one:

```bash
printf 'image:\n  capabilities: none\nsecurityContext:\n  readOnlyRootFilesystem: false\n' > pipeshub-released-image.yaml
export PIPESHUB_EXTRA_VALUES="$PWD/pipeshub-released-image.yaml"
```

`PIPESHUB_EXTRA_VALUES` is one colon-separated list, and setting it again replaces it, so the commands further down
that add a file list this one first.

With it, code runs through a Docker daemon in a privileged container in each app pod rather than in the sandbox broker
pod, and the agent harness is off. The chart README explains
[`image.capabilities`](../../deployment/helm/pipeshub-ai/README.md#released-images-set-imagecapabilitiesnone).

It shows a plan and asks once before creating anything; `--yes` skips the prompt. It then:

1. Creates a KMS key (`alias/<cluster>-eks`) for Kubernetes Secrets
2. Picks three zones that offer `m7i.2xlarge`, picks the EKS default Kubernetes version, and creates the cluster from `cluster.yaml`. The filled-in copy is saved under `~/.pipeshub/eks/`
3. Adds the `gp3` storage class and the AWS Load Balancer Controller, with its own IAM role
4. Requests the ACM certificate and waits until it is issued
5. Creates a private, encrypted, versioned S3 bucket and gives the app access through Pod Identity
6. Runs `install.sh`, which generates the passwords and installs the chart
7. Saves `secret-key` to Secrets Manager as `<cluster>/secret-key`
8. Points the hostname at the load balancer, if no record exists for it or the record already points at this install
9. Sets up daily EBS backups, kept 30 days (`--no-backups` to skip)
10. Checks `https://<domain>/api/v1/health`

When it finishes, it prints the S3 bucket name and region. Open the URL, create the admin account (see the [setup token](#setup-token)), and during onboarding, on the Storage step, choose S3 and enter that bucket and region. Leave the access keys empty. Do this before anyone uploads a file.

Run one PipesHub install per cluster: the saved key, the IAM roles and the backup plan are named after the cluster.

The script protects what it did not create, and the only copy of the encryption key:

- **A release installed by hand.** If `helm install` made the key Secret itself, the upgrade would delete it. The script stops and prints the `kubectl annotate` command that keeps it.
- **`secret-key`.** A saved `<cluster>/secret-key` is compared with the one in the cluster before anything is changed. If they differ, the script changes neither, stops, and prints how to keep either one. If the cluster has no Secret (for example after `--destroy`), it asks to reuse the saved key; `--yes` reuses it. If the release is still there but its Secret is gone, it stops: restore the whole Secret. You need `secretsmanager:DescribeSecret` and `secretsmanager:GetSecretValue`. To install again under the same cluster name after `--purge`, restore the saved key first, which needs `secretsmanager:RestoreSecret`.
- **DNS.** A record for the hostname that points anywhere else is left as it is. The script finishes the install, warns, prints how to move the hostname here, and exits with status 3. That includes a record you point at a CDN in front of the load balancer on purpose: every run then exits 3.
- **S3.** A bucket you name with `--bucket` that already exists is only read, and the script lists what differs from the settings above. Add `--configure-bucket` to apply them. The same holds for a bucket with the default name that you pass with `--bucket`, unless this install has a record that it created it. On the bucket it created, a re-run adds a setting that is missing and leaves a KMS key you have set since. A bucket with those settings missing still works. Reading them needs `s3:ListBucket`, `s3:GetBucketPublicAccessBlock`, `s3:GetEncryptionConfiguration` and `s3:GetBucketVersioning`.

On a cluster it created, the script installs one pinned version of the AWS Load Balancer Controller, and checks the controller's IAM policy against a pinned SHA-256 before using it. A re-run moves the controller to that version, also from a newer one. To run another version, set `LBC_CHART_VERSION` to the chart's version and `LBC_POLICY_SHA256` to the SHA-256 of `docs/install/iam_policy.json` at the tag of the controller in that chart, on every run. `helm show chart eks/aws-load-balancer-controller --version <chart version>` prints that tag as `appVersion`; charts before 3.0.0 number it differently (chart 1.14.0 has v2.14.0).

If a step fails, the script prints the command that failed. Fix the cause and run the same command again. Every step skips what already exists. Run it again later to update the chart.

`./deployment/helm/aws/deploy.sh --help` prints what the command does and the full option list, including `--image`, `--namespace`, `--release`, `--no-backups`, `--destroy`, and `--purge`.

Before asking for confirmation, `--destroy` lists what it will delete and what it leaves. It deletes the DNS record only when the record points at this install's load balancer.

Deleting a cluster deletes the only running copy of `secret-key`, and the disks and backups you keep cannot be read without it. So `--destroy` of a cluster this script created first compares every Secret in the cluster that holds a `secret-key` with `<cluster>/secret-key`. It stops, before deleting anything, if one is missing or different, if the Secrets or releases cannot be listed, if a release has no such Secret, or if a Secret is in the middle of a key rotation, because the second key is not saved. With `--existing-cluster` the Secret stays, so the same checks only warn, except for a Secret that `helm uninstall` would delete. `--discard-unsaved-key` goes on anyway. `--purge` also schedules the saved copy for deletion; Secrets Manager can restore it for 30 days when `--purge` schedules its deletion, and a deletion that was already scheduled keeps its date. It does not delete the `<cluster>/secret-key-<...>` copies saved while repairing or separating keys, and prints the commands that do.

To remove the release and the cluster, and keep the database disks:

```bash
./deployment/helm/aws/deploy.sh --domain pipeshub.example.com --region us-east-1 --destroy
```

To also delete that cluster's database disks, snapshots, S3 bucket, backup vault, and saved `secret-key`:

```bash
./deployment/helm/aws/deploy.sh --domain pipeshub.example.com --region us-east-1 --cluster pipeshub --purge --yes
```

`--purge` implies `--destroy`. It deletes a disk only when the disk is detached and tagged for this cluster (`kubernetes.io/cluster/<name>=owned` and `pipeshub-backup=true`). It deletes only the default bucket `pipeshub-<cluster>-<account>-<region>`. A different `--bucket` is refused. The KMS key is kept so the next deploy can reuse it. The saved `secret-key` can be restored for 30 days when `--purge` schedules its deletion, and a deletion that was already scheduled keeps its date. A new deploy under the same cluster name stops until you restore it, and then offers to reuse it.

The rest of this guide is the same install step by step, for when you want to run or review each part yourself.

## Install into an existing cluster in one zone

Use this when PipesHub joins a cluster you already run, and every pod stays in one availability zone. One node can fail. The whole zone going down takes the service with it. Without `--existing-cluster`, `deploy.sh` builds a new cluster and spreads databases across three zones.

From the repository root, with AWS credentials for the account that owns the cluster:

```bash
./deployment/helm/aws/deploy.sh \
  --domain pipeshub.internal.example.com --region us-east-1 \
  --existing-cluster --cluster my-cluster --zone us-east-1a
```

This creates:

- the S3 bucket `pipeshub-<cluster>-<account>-<region>`: private, SSE-KMS, versioned. Pass `--bucket` for another name. An existing bucket is not changed without `--configure-bucket`.
- the IAM role `PipesHub-<cluster>-S3`, limited to that bucket, with a Pod Identity association for the app's service account.
- the ACM certificate, the Route 53 record when the zone is in this account, and the Helm release.
- a Secrets Manager copy of `secret-key` as `<cluster>/secret-key`.
- the daily EBS backup plan, if the storage class tags volumes `pipeshub-backup=true` through a `tagSpecification_*` parameter and the EBS CSI driver tags them `kubernetes.io/cluster/<cluster>=owned`. Otherwise the script skips it and says so. Put the tag only on a class PipesHub alone uses, or other workloads in the cluster are backed up too.

It does not create or change the cluster, its nodes, add-ons, storage classes, or the AWS Load Balancer Controller. It stops before installing anything if the cluster or the EKS Pod Identity Agent is missing. Remove only PipesHub with the same command plus `--destroy`. That keeps the cluster, the volume claims, the bucket and the saved `secret-key`. `--purge` is refused here.

`--zone` must match `topology.kubernetes.io/zone` on the nodes. The script checks that at least one Ready node is in that zone, then pins every PipesHub pod to it.

Before you run it:

- The EKS Pod Identity Agent add-on is installed. The app gets S3 access through it.
- The EBS CSI driver is installed. Disks are `ReadWriteOnce` and cannot move to another zone.
- `--storage-class` exists, is encrypted, and uses `volumeBindingMode: WaitForFirstConsumer`. The default name is `gp3`. `WaitForFirstConsumer` creates each disk in the zone of the node its pod lands on.
- The AWS Load Balancer Controller is installed.
- The autoscaler can add nodes in that zone. Qdrant and Neo4j each request 4 CPU and 8 GiB, and they will not run on the same node. MongoDB's three members will not run on the same node as each other. Plan for at least four nodes in that zone that can fit a 4 CPU / 8 GiB pod, with CPU left for MongoDB and the app.

`PIPESHUB_EXTRA_VALUES` is a colon-separated list of extra values files, applied after the single-zone overlay. The scripts read the files at the start of a run; a change made while one is running applies to the next. Use it for ElastiCache, a sandbox choice, or your own node pool.

To install only the Helm release and set up S3, the certificate and DNS yourself, point `kubectl` at the cluster and run `install.sh`. The S3 setup is step 8 (Pod Identity). For IRSA, pass an extra values file that sets `serviceAccount.annotations."eks.amazonaws.com/role-arn"`. `PIPESHUB_INGRESS=false` skips the controller check and the chart's Ingress, for when you publish the service yourself.

```bash
FRONTEND_PUBLIC_URL=https://pipeshub.internal.example.com \
  PIPESHUB_HOST=pipeshub.internal.example.com ALB_CERT_ARN=arn:aws:acm:... \
  PIPESHUB_TOPOLOGY=single-az PIPESHUB_ZONE=us-east-1a STORAGE_CLASS=gp3 \
  ./deployment/helm/aws/install.sh
```

The Ingress is an internal ALB. AWS still requires its subnets in two zones. The pods stay in `PIPESHUB_ZONE`. If you upgraded such an install by hand before, [check that its load balancer is still internal](#check-that-an-internal-load-balancer-is-still-internal).

### What happens when one node fails

| Piece | When its node fails |
| --- | --- |
| App | The other replicas keep serving. |
| MongoDB | The replica set keeps serving. |
| Qdrant | The other two nodes keep serving. Each shard is stored on two of the three nodes. |
| Neo4j | Unavailable until the pod starts on another node in the zone and re-attaches its disk. That is typically 5 to 15 minutes. Neo4j Community cannot cluster. |
| Chart-owned Redis | Same restart window. The app talks only to the master, so the replica is not used until the master pod is back. |
| ElastiCache | Failover is automatic and does not wait on a Kubernetes node. |

A node that stops responding gets a `NoExecute` taint, and its pods tolerate that for 300 seconds before they are evicted. Eviction alone does not replace a StatefulSet pod such as Neo4j or Redis: Kubernetes cannot confirm the old pod has stopped, so the replacement waits until the node object is deleted, which on EKS follows the instance being terminated. That is why the restart takes that long. Node auto-repair or Karpenter node repair shortens it. On a node you already know is dead, this taint lets the pod and its volume move immediately:

```bash
kubectl taint nodes <node> node.kubernetes.io/out-of-service=nodeshutdown:NoExecute
```

Remove it once the node is replaced or back, or nothing will schedule there:

```bash
kubectl taint nodes <node> node.kubernetes.io/out-of-service=nodeshutdown:NoExecute-
```

### Redis on ElastiCache

Leave Redis in the cluster, or use one ElastiCache replication group with cluster mode disabled, one replica, automatic failover, in-transit encryption, and an AUTH token. Cluster mode disabled matters: the app's background worker cannot talk to Redis Cluster, so cluster mode would need a second Redis just for that worker.

The network policy is default-deny with one rule per component pair (ADR-OPS-04). ElastiCache is outside the cluster, so the app and the sandbox broker (which logs in to Redis with its own account) each need a rule for port 6379. Save this as `elasticache.yaml` (use your VPC CIDR):

```yaml
redis:
  enabled: false
  builtin:
    enabled: false
  mode: standalone
  external:
    enabled: true
    host: master.my-redis.abc.use1.cache.amazonaws.com
  clientTls:
    enabled: true
networkPolicy:
  extraEgress:
    # values-eks.yaml's Pod Identity rule; a list set here replaces it, so repeat it.
    - to:
        - ipBlock:
            cidr: 169.254.170.23/32
      ports:
        - protocol: TCP
          port: 80
        - protocol: TCP
          port: 2703
    - to:
        - ipBlock:
            cidr: 10.0.0.0/16
      ports:
        - protocol: TCP
          port: 6379
  sandboxBroker:
    extraEgress:
      - to:
          - ipBlock:
              cidr: 10.0.0.0/16
        ports:
          - protocol: TCP
            port: 6379
```

Put the AUTH token in the `redis-password` key of the app Secret (`pipeshub-ai-secrets` unless you set `SECRET_NAME`). Create that Secret before the first install. The script reuses it and does not change `redis-password`. If the script creates the Secret, the password is random and will not match the AUTH token: replace the key and restart the app deployment.

The sandbox broker never gets the Redis password. It logs in as its own Redis user, which the app creates with `ACL SETUSER` on every start and every five minutes. ElastiCache refuses that command, so create the user yourself, once, with role-based access control (a user group on the replication group):

1. In the app container, run `node dist/scripts/component-acl.js --password`. For each component it prints the `ACL SETUSER` line, the user name and its password. The rules after `on` and the password hash are the access string. Some rules are printed inside double quotes, which are for the shell: leave those quotes out of the access string.
2. Create that user in ElastiCache (`aws elasticache create-user` with the name, the password and the access string) and add it to the replication group's user group.
3. Nothing needs a restart. Until the user exists the app logs `agent_harness.component_publish_failed` with `errorType: ComponentLoginMissing` and the step to take, and the broker cannot read its configuration. Once the user exists, the next publish finds the broker's login working and the warning stops.

The password comes from `SANDBOX_BROKER_COMPONENT_KEY`: rotate that key and you create the user again.

A user you created keeps its rules when you upgrade. The broker no longer needs `+scan`, so if your user has it, wait until the new version of the app is running, run step 1 again in its container (the old version prints the old rules), and set the access string with `aws elasticache modify-user --user-id <id> --access-string '<rules>'`. Put the rules in single quotes, without the double quotes inside.

```bash
PIPESHUB_EXTRA_VALUES="$PWD/pipeshub-released-image.yaml:$PWD/elasticache.yaml" ./deployment/helm/aws/deploy.sh \
  --domain pipeshub.internal.example.com --region us-east-1 \
  --existing-cluster --cluster my-cluster --zone us-east-1a
```

### Code execution

`run_code` starts containers in a privileged Docker daemon beside the app pod. `install.sh` labels the namespace `pod-security.kubernetes.io/enforce=privileged` for that daemon. In a shared cluster this is the setting most likely to be rejected.

Three ways to avoid running that daemon on the shared nodes:

- Put the app pods on their own node pool. Set `nodeSelector` and `tolerations` in an extra values file. The single-zone file clears the `pipeshub/role` selector; your file replaces it.
- Set `config.sandboxMode=e2b` and provide `E2B_API_KEY` (see `extraEnv` in `values.yaml`) so code runs outside the cluster. Also set `sandbox.dind.enabled=false`.
- Point `config.dockerHost` at a Docker daemon you run, and set `sandbox.dind.enabled=false`.

## Manual install

Every command below uses these names. Change them once here and paste the block into each new shell:

```bash
export AWS_REGION=us-east-1
export CLUSTER=pipeshub
export NAMESPACE=pipeshub
export ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text)"
```

## 1. Prerequisites

You need:

- An AWS account and a user or role that can create EKS, IAM roles, KMS keys, EBS volumes, S3 buckets, and load balancers
- `aws` CLI v2, `kubectl`, `helm` 3.14 or newer (Helm 4 works), `eksctl` 0.200 or newer, `openssl`, `jq`
- A domain name you can point at an Application Load Balancer
- A clone of this repository. Run every command from its root

Install the tools on macOS or Linux (amd64 or arm64):

```bash
./deployment/helm/aws/install-deps.sh
```

It installs only what is missing or too old, into `~/.pipeshub/bin`, without sudo. Each tool is a pinned version from its official release, checked against the SHA-256 the script carries (not a sum read from the download server); on macOS the AWS CLI package's signature is checked as well. `kubectl` matches the cluster's Kubernetes minor version (1.33 to 1.36 are pinned; another minor is refused with what to do). `--check` only reports. Add `~/.pipeshub/bin` to your `PATH` to use the tools outside the scripts. `curl`, `tar`, `openssl`, and on Linux `unzip` come from the operating system; the script prints the package-manager command if one is missing.

On Windows, use WSL2: run `wsl --install -d Ubuntu` in PowerShell, then clone the repository inside Ubuntu and follow the Linux steps.

Create a KMS key for Kubernetes Secrets:

```bash
aws kms create-key --region "$AWS_REGION" --description pipeshub-eks --query KeyMetadata.Arn --output text
```

Verify: the command prints a key ARN. Copy it.

Check which Kubernetes versions are still in standard support. Versions in extended support cost more per hour:

```bash
aws eks describe-cluster-versions --region "$AWS_REGION" --status standard-support \
  --query 'clusterVersions[].clusterVersion' --output text
```

## 2. Create the cluster

Edit [deployment/helm/aws/cluster.yaml](../../deployment/helm/aws/cluster.yaml):

- `metadata.region` and `metadata.version` (one of the versions from step 1)
- the top-level `availabilityZones` and the `availabilityZones` in each node group: three zones in that region
- `secretsEncryption.keyARN`: the ARN from step 1

The file creates:

- Private node subnets across three zones, public and private API endpoints
- KMS encryption for Kubernetes Secrets
- The EBS CSI driver (with a Pod Identity role), the VPC CNI with network policy, the Pod Identity agent, and metrics-server
- A `system` node group: 2 × `m7i.large`, no taint. CoreDNS and the controllers run here
- A `data` node group: 4 × `m7i.2xlarge` (8 vCPU, 32 GiB), tainted `pipeshub/role=data`
- An `app` node group: 2 × `m7i.2xlarge`, 150 GiB root disk, tainted `pipeshub/role=app`
- A `parsing` node group: 1 × `c7i.2xlarge` (8 vCPU, 16 GiB), tainted `pipeshub/role=parsing`. It stays empty until you turn on [parsing pods](#parsing-in-its-own-pods)
- IMDSv2 only, and pods cannot reach the instance metadata endpoint (`disablePodIMDS`). Neither the app nor sandbox containers can read the node's IAM role

```bash
eksctl create cluster -f deployment/helm/aws/cluster.yaml
```

This takes 20 to 30 minutes. eksctl writes the kubeconfig entry for you.

Verify:

```bash
kubectl get nodes -L pipeshub/role,topology.kubernetes.io/zone
kubectl get csidriver ebs.csi.aws.com
kubectl get pods -n kube-system
```

You should see two `system`, four `data`, two `app` and one `parsing` node, all Ready, across three zones. Every `kube-system` pod should be Running.

## Parsing in its own pods

By default each app pod parses documents itself. For large or PDF-heavy workloads you can move parsing into separate pods on their own node group, so a burst of parsing does not compete with the app for CPU. It is off by default.

The `parsing` node group in `cluster.yaml` is one `c7i.2xlarge`: 8 vCPU and 16 GiB. Parsing a PDF with Docling is CPU-bound, so a compute-optimised type gives more CPU per dollar than `m7i`, and 2 GiB per vCPU is enough for two parses at once per pod. Each parsing pod requests 2 CPU and 4 GiB (limits 4 CPU and 8 GiB), so three fit on a node, and each runs two parses at a time (`parsing.maxConcurrent`). A pod beyond its two parses answers 429 with `Retry-After`, and the indexer retries. The node group is created with the cluster and keeps one node (about 0.36 USD per hour in us-east-1) whether or not you turn parsing on. If you do not plan to use it, set its `minSize` and `desiredCapacity` to 0 in `cluster.yaml` before you create the cluster.

Turn it on with a values file, applied through `PIPESHUB_EXTRA_VALUES`:

```bash
cat > parsing.yaml <<'YAML'
parsing:
  enabled: true
  replicas: 3
  clientConcurrency: "6"   # replicas x maxConcurrent
YAML
PIPESHUB_EXTRA_VALUES="$PWD/pipeshub-released-image.yaml:$PWD/parsing.yaml" ./deployment/helm/aws/deploy.sh \
  --domain pipeshub.example.com --region us-east-1
```

`replicas` is a fixed count. Keep `clientConcurrency` equal to `replicas` times `maxConcurrent`: it is how many parses the app pods keep in flight toward the pool in total. One node holds three pods. For more, raise the node group (`eksctl scale nodegroup --cluster <cluster> --name parsing --nodes 2`, at most its `maxSize`), then `replicas` and `clientConcurrency`. Replicas beyond three per node stay Pending.

Check it:

```bash
kubectl get pods -n "$NAMESPACE" -l pipeshub.ai/workload=parsing -o wide
kubectl get nodes -l pipeshub/role=parsing
```

With `--existing-cluster` the preset does not pin parsing pods to a node group, so they run on any node with room (each requests 2 CPU and 4 GiB). They keep the toleration for the parsing group's taint, so after you add that group they can run there too; to dedicate it to parsing, set `parsing.nodeSelector` to `pipeshub/role: parsing`. To add the node group to a cluster created from an earlier `cluster.yaml`, run `eksctl create nodegroup --config-file deployment/helm/aws/cluster.yaml --include parsing`.

## 3. Storage class and the load balancer controller

```bash
kubectl apply -f deployment/helm/aws/storageclass-gp3.yaml
```

`gp3` is encrypted, waits to bind until a pod is scheduled (so the volume is created in that pod's zone), can be expanded, and is `Retain`. Helm uninstall does not delete database disks. Every volume it creates is tagged `pipeshub-backup=true`, which step 10 uses.

If the cluster already has a `gp3` class with different parameters, delete it first (`kubectl delete storageclass gp3`). Storage class parameters cannot be changed in place. Existing volumes are not affected.

Install the AWS Load Balancer Controller. It gets its AWS permissions from an IAM role for its service account:

```bash
LBC_CHART_VERSION=3.6.3
LBC_VERSION=v3.6.3   # appVersion of that chart; charts before 3.0.0 number it differently
LBC_POLICY_SHA256=16f232c9d9f79366fe949c4550ad517a202380058a9e48d45a4e215044a20a6a
curl -fsSL -o lbc-iam-policy.json \
  "https://raw.githubusercontent.com/kubernetes-sigs/aws-load-balancer-controller/${LBC_VERSION}/docs/install/iam_policy.json"
# Creates the policy only if the download is the file this guide was written for.
[ "$(openssl dgst -sha256 -r lbc-iam-policy.json | cut -d' ' -f1)" = "$LBC_POLICY_SHA256" ] \
  && aws iam create-policy --policy-name PipesHubLBController --policy-document file://lbc-iam-policy.json

eksctl create iamserviceaccount \
  --cluster "$CLUSTER" --region "$AWS_REGION" \
  --namespace kube-system --name aws-load-balancer-controller \
  --role-name PipesHubLBController \
  --attach-policy-arn "arn:aws:iam::${ACCOUNT_ID}:policy/PipesHubLBController" \
  --approve

VPC_ID="$(aws eks describe-cluster --name "$CLUSTER" --region "$AWS_REGION" \
  --query cluster.resourcesVpcConfig.vpcId --output text)"

helm repo add eks https://aws.github.io/eks-charts
helm repo update eks
helm upgrade --install aws-load-balancer-controller eks/aws-load-balancer-controller \
  --version "$LBC_CHART_VERSION" \
  -n kube-system \
  --set clusterName="$CLUSTER" \
  --set region="$AWS_REGION" \
  --set vpcId="$VPC_ID" \
  --set serviceAccount.create=false \
  --set serviceAccount.name=aws-load-balancer-controller \
  --wait
```

`region` and `vpcId` are required here because pods cannot read instance metadata on these nodes.

Verify:

```bash
kubectl get storageclass gp3
kubectl get deployment -n kube-system aws-load-balancer-controller
```

The deployment should show `2/2` ready.

## 4. TLS certificate

Request a public ACM certificate in the cluster region for the name you will use:

```bash
export PIPESHUB_HOST=pipeshub.example.com
aws acm request-certificate --region "$AWS_REGION" --domain-name "$PIPESHUB_HOST" \
  --validation-method DNS --query CertificateArn --output text
```

Copy the ARN. Add the validation CNAME it asks for:

```bash
aws acm describe-certificate --region "$AWS_REGION" --certificate-arn <ARN> \
  --query 'Certificate.DomainValidationOptions[0].ResourceRecord'
```

Verify: after a few minutes, `aws acm describe-certificate ... --query Certificate.Status` returns `ISSUED`. The load balancer is not created until the certificate is issued.

## 5. Secrets

`deployment/helm/aws/install.sh` creates the Kubernetes Secret `pipeshub-ai-secrets` on the first run and never overwrites it. The cluster's KMS key encrypts it at rest. It holds `secret-key`, `mongodb-username`, `mongodb-password`, `redis-password`, `neo4j-password`, `qdrant-api-key`, and `setup-token` (added by a later run if an older Secret lacks it).

To keep these in AWS Secrets Manager instead, install External Secrets Operator, create a Secret with the same name and keys through it, and then run the installer. The installer reuses a Secret that already exists.

`secret-key` encrypts the key-value store. If you lose it or change it, stored credentials cannot be decrypted. Right after step 6, copy it to Secrets Manager:

```bash
kubectl get secret -n "$NAMESPACE" pipeshub-ai-secrets -o jsonpath='{.data.secret-key}' | base64 -d \
  | aws secretsmanager create-secret --region "$AWS_REGION" --name pipeshub/secret-key \
      --secret-string file:///dev/stdin
```

Do not commit it or paste it into a ticket.

## 6. Install

```bash
export FRONTEND_PUBLIC_URL="https://${PIPESHUB_HOST}"
export ALLOWED_ORIGINS="$FRONTEND_PUBLIC_URL"
export ALB_CERT_ARN=arn:aws:acm:us-east-1:111122223333:certificate/your-cert-id
export PIPESHUB_INBOUND_CIDRS=203.0.113.0/24   # the address ranges that may reach the load balancer, comma separated
./deployment/helm/aws/install.sh
```

A new release with an internet-facing load balancer is refused without `PIPESHUB_INBOUND_CIDRS`. Ranges that cover the internet also need `PIPESHUB_ALLOW_PUBLIC_ACCESS=true`. A values file in `PIPESHUB_EXTRA_VALUES` that sets `alb.ingress.kubernetes.io/inbound-cidrs` or `alb.ingress.kubernetes.io/security-groups` counts too. If you run `helm install` with `values-eks.yaml` yourself, set the `inbound-cidrs` annotation: the chart refuses a first install without it (an account that may not read namespaces gets a `Forbidden` error instead of the explanation). `helm upgrade` of a release you already have is not refused for missing ranges (only one that would make an internal load balancer internet-facing is, see [step 11](#11-upgrades)), and a renderer that does not ask the cluster (`helm template`, most GitOps tools) is not checked, so set the annotation there as well.

The script checks the storage class, the EBS driver, the load balancer controller, and the node labels. It labels the namespace so the privileged sandbox can run, creates the Secret, then installs the chart and waits up to 30 minutes. The first install pulls large images; 10 to 15 minutes is normal.

Verify:

```bash
kubectl get pods -n "$NAMESPACE" -o wide
kubectl get ingress -n "$NAMESPACE"
```

Every pod should be `Running` and `Ready`. The `pipeshub-ai-mongodb-initiate-1` job pod should be `Completed`. The ingress `ADDRESS` column shows the ALB hostname after one or two minutes.

Create a CNAME from `PIPESHUB_HOST` to that hostname (or a Route 53 alias record). Then:

```bash
dig +short "$PIPESHUB_HOST"
curl -fsS -o /dev/null -w '%{http_code}\n' "https://${PIPESHUB_HOST}/api/v1/health"
curl -s -o /dev/null -w '%{http_code}\n' "http://${PIPESHUB_HOST}/"
```

Expect `200` from the first call and `301` from the second (HTTP redirects to HTTPS).

<a id="setup-token"></a>Open `FRONTEND_PUBLIC_URL` in a browser and create the first admin account. Releases up to 1.3.0, the default image included, do not ask for a setup token: until an admin exists, anyone who reaches the URL can create it. Later releases ask for the one-time setup token. Read it with:

```bash
kubectl get secret pipeshub-ai-secrets -n "$NAMESPACE" -o jsonpath='{.data.setup-token}' | base64 -d
```

## 7. Check the databases

Each database pod already has its own credentials in its environment, so these commands do not need you to copy passwords.

MongoDB, three healthy members:

```bash
kubectl exec -n "$NAMESPACE" pipeshub-ai-mongodb-0 -c mongodb -- bash -c \
  'mongosh -u "$MONGO_INITDB_ROOT_USERNAME" -p "$MONGO_INITDB_ROOT_PASSWORD" --authenticationDatabase admin --quiet \
   --eval "rs.status().members.map(m => m.name + \" \" + m.stateStr)"'
```

Expect one `PRIMARY` and two `SECONDARY`.

Qdrant, three peers:

```bash
QDRANT_API_KEY="$(kubectl get secret -n "$NAMESPACE" pipeshub-ai-secrets -o jsonpath='{.data.qdrant-api-key}' | base64 -d)"
kubectl port-forward -n "$NAMESPACE" pipeshub-ai-qdrant-0 6333:6333 >/dev/null &
sleep 2
curl -fsS -H "api-key: ${QDRANT_API_KEY}" http://127.0.0.1:6333/cluster | jq '.result.peers | length'
kill %1
unset QDRANT_API_KEY
```

Expect `3`.

Redis, replica connected, and nothing is evicted when memory is full:

```bash
kubectl exec -n "$NAMESPACE" pipeshub-ai-redis-master-0 -- redis-cli INFO replication
kubectl exec -n "$NAMESPACE" pipeshub-ai-redis-master-0 -- redis-cli CONFIG GET maxmemory-policy
```

Expect `connected_slaves:1` and `noeviction`.

The app talks only to the Redis master. The replica is a warm copy on its own disk. If the master pod dies, Kubernetes starts it again on the same disk. The replica is not promoted.

Redis is both the event bus (Streams) and the key-value store. Do not point a second product at this Redis. `FLUSHALL` and `FLUSHDB` are disabled.

Neo4j:

```bash
kubectl exec -n "$NAMESPACE" pipeshub-ai-neo4j-0 -- bash -c \
  'cypher-shell -u neo4j -p "$PIPESHUB_NEO4J_PASSWORD" "RETURN 1 AS ok"'
```

Expect `ok` and `1`.

Sandbox, the Docker daemon in the sandbox-broker pod (`config.sandboxMode: broker`, what a new install from this guide runs):

```bash
kubectl exec -n "$NAMESPACE" svc/pipeshub-ai-sandbox-broker -c dind -- docker info --format '{{.ServerVersion}}'
```

Expect a version number. The first `run_code` call pulls the `pipeshubai/pipeshub-sandbox` image of the same release into that pod's daemon.

The broker reaches that daemon only through the `docker-proxy` sidecar, which refuses anything a sandbox run does not need:

```bash
kubectl exec -n "$NAMESPACE" svc/pipeshub-ai-sandbox-broker -c docker-proxy -- \
  python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:2375/_ping', timeout=3).read())"
```

Expect `b'OK'`. A release that still runs `config.sandboxMode: docker` has both sidecars in the app pods instead: run the two commands against `svc/pipeshub-ai`. If `docker-proxy` is crash-looping, `image.tag` predates the proxy. Upgrade it, or set `sandbox.proxy.image` to a newer app image.

## 8. Store files in S3

Create a private, encrypted bucket:

```bash
export BUCKET="pipeshub-files-${ACCOUNT_ID}"
if [ "$AWS_REGION" = us-east-1 ]; then
  aws s3api create-bucket --bucket "$BUCKET" --region "$AWS_REGION"
else
  aws s3api create-bucket --bucket "$BUCKET" --region "$AWS_REGION" \
    --create-bucket-configuration LocationConstraint="$AWS_REGION"
fi
aws s3api put-public-access-block --bucket "$BUCKET" \
  --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws s3api put-bucket-encryption --bucket "$BUCKET" \
  --server-side-encryption-configuration '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"aws:kms"},"BucketKeyEnabled":true}]}'
aws s3api put-bucket-versioning --bucket "$BUCKET" --versioning-configuration Status=Enabled
```

Give the app's service account access to that bucket only, through EKS Pod Identity:

```bash
cat > pipeshub-s3-policy.json <<EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {"Effect": "Allow", "Action": ["s3:ListBucket", "s3:GetBucketLocation"], "Resource": "arn:aws:s3:::${BUCKET}"},
    {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"], "Resource": "arn:aws:s3:::${BUCKET}/*"},
    {"Effect": "Allow", "Action": ["kms:Decrypt", "kms:GenerateDataKey"], "Resource": "*", "Condition": {"StringEquals": {"kms:ViaService": "s3.${AWS_REGION}.amazonaws.com", "kms:EncryptionContext:aws:s3:arn": "arn:aws:s3:::${BUCKET}"}}}
  ]
}
EOF
aws iam create-policy --policy-name PipesHubS3 --policy-document file://pipeshub-s3-policy.json

eksctl create podidentityassociation \
  --cluster "$CLUSTER" --region "$AWS_REGION" \
  --namespace "$NAMESPACE" --service-account-name pipeshub-ai \
  --role-name PipesHubS3 \
  --permission-policy-arns "arn:aws:iam::${ACCOUNT_ID}:policy/PipesHubS3"

kubectl rollout restart deployment/pipeshub-ai -n "$NAMESPACE"
kubectl rollout status deployment/pipeshub-ai -n "$NAMESPACE" --timeout 15m
```

Pods get Pod Identity credentials when they start, so the restart is required.

Verify:

```bash
kubectl exec -n "$NAMESPACE" svc/pipeshub-ai -c pipeshub-ai -- env | grep AWS_CONTAINER_CREDENTIALS_FULL_URI
```

Expect a line that ends with `169.254.170.23/v1/credentials`. If your role may not read Services, the refusal says
nothing about Pod Identity: run the same check on an app pod named by its labels instead of `svc/pipeshub-ai`:

```bash
# A pod that is shutting down (after a restart) started before the association and has no credentials: skip it.
POD=$(kubectl get pods -n "$NAMESPACE" -l app.kubernetes.io/instance=pipeshub-ai,app.kubernetes.io/component=main \
  -o go-template='{{range .items}}{{if not .metadata.deletionTimestamp}}{{.metadata.name}}{{"\n"}}{{end}}{{end}}' | head -n 1)
kubectl exec -n "$NAMESPACE" "$POD" -c pipeshub-ai -- env | grep AWS_CONTAINER_CREDENTIALS_FULL_URI
```

During onboarding, on the Storage step, choose S3. Enter `$BUCKET` and `$AWS_REGION` from this section. Leave the access key and secret key empty, so the app uses the Pod Identity role. Save before uploading documents or connecting sources.

## 9. Connector OAuth

Only the dashboard is public by default. Add a second host on port 8088 only if a connector needs an OAuth callback or a webhook. Set `config.connectorPublicBackend` to that public URL and list both hosts, because `--set` on a list replaces the whole list.

Both hosts share one load balancer. If it is internal, a provider on the internet cannot deliver webhooks to the second host. An OAuth callback works there for users who can open the dashboard, because their browser makes the request.

After the quick install, set `NAMESPACE` (`pipeshub` by default) and `PIPESHUB_HOST` (the dashboard's host name) first. The command stops if one is missing.

```bash
helm upgrade pipeshub-ai ./deployment/helm/pipeshub-ai \
  -n "${NAMESPACE:?set it to the namespace of the install, pipeshub by default}" --reset-then-reuse-values \
  --set "ingress.hosts[0].host=${PIPESHUB_HOST:?set it to the host name of the dashboard}" \
  --set 'ingress.hosts[0].paths[0].path=/' \
  --set 'ingress.hosts[0].paths[0].pathType=Prefix' \
  --set 'ingress.hosts[1].host=connect.example.com' \
  --set 'ingress.hosts[1].paths[0].path=/' \
  --set 'ingress.hosts[1].paths[0].pathType=Prefix' \
  --set 'ingress.hosts[1].paths[0].port=8088' \
  --set config.connectorPublicBackend=https://connect.example.com \
  --wait --timeout 30m
```

The allowed address ranges apply to this host too: a provider that sends webhooks must be in `alb.ingress.kubernetes.io/inbound-cidrs`. The ACM certificate must cover `connect.example.com` too. Request one for both names, or add a second certificate ARN, comma-separated, in `alb.ingress.kubernetes.io/certificate-arn`.

## 10. Backups and restore

AWS Backup takes daily snapshots of every volume tagged both `pipeshub-backup=true` and `kubernetes.io/cluster/${CLUSTER}=owned`. The `gp3` class adds the first tag and the EBS CSI driver adds the second, so another cluster's volumes stay out of this vault.

```bash
aws backup create-backup-vault --region "$AWS_REGION" --backup-vault-name pipeshub

aws iam create-role --role-name PipesHubBackup --assume-role-policy-document \
  '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"backup.amazonaws.com"},"Action":"sts:AssumeRole"}]}'
aws iam attach-role-policy --role-name PipesHubBackup \
  --policy-arn arn:aws:iam::aws:policy/service-role/AWSBackupServiceRolePolicyForBackup
aws iam attach-role-policy --role-name PipesHubBackup \
  --policy-arn arn:aws:iam::aws:policy/service-role/AWSBackupServiceRolePolicyForRestores

PLAN_ID="$(aws backup create-backup-plan --region "$AWS_REGION" --query BackupPlanId --output text --backup-plan \
  '{"BackupPlanName":"pipeshub-daily","Rules":[{"RuleName":"daily","TargetBackupVaultName":"pipeshub","ScheduleExpression":"cron(0 3 * * ? *)","StartWindowMinutes":60,"CompletionWindowMinutes":240,"Lifecycle":{"DeleteAfterDays":30}}]}')"

aws backup create-backup-selection --region "$AWS_REGION" --backup-plan-id "$PLAN_ID" --backup-selection \
  "{\"SelectionName\":\"pipeshub-ebs\",\"IamRoleArn\":\"arn:aws:iam::${ACCOUNT_ID}:role/PipesHubBackup\",\"Resources\":[\"arn:aws:ec2:*:*:volume/*\"],\"Conditions\":{\"StringEquals\":[{\"ConditionKey\":\"aws:ResourceTag/pipeshub-backup\",\"ConditionValue\":\"true\"},{\"ConditionKey\":\"aws:ResourceTag/kubernetes.io/cluster/${CLUSTER}\",\"ConditionValue\":\"owned\"}]}}"
```

Verify the next morning:

```bash
aws backup list-recovery-points-by-backup-vault --region "$AWS_REGION" --backup-vault-name pipeshub \
  --query 'RecoveryPoints[].[ResourceArn,Status,CreationDate]' --output table
```

Expect one completed recovery point per database volume. Snapshots are crash-consistent. Neo4j has no second node, so its snapshot is the copy you will restore. S3 versioning (step 8) covers uploaded files.

To restore one database volume, for example `data-pipeshub-ai-neo4j-0`:

1. Scale the StatefulSet to 0: `kubectl scale statefulset pipeshub-ai-neo4j -n "$NAMESPACE" --replicas 0`.
2. Find the old volume's zone: `kubectl get pv $(kubectl get pvc -n "$NAMESPACE" data-pipeshub-ai-neo4j-0 -o jsonpath='{.spec.volumeName}') -o jsonpath='{.spec.nodeAffinity}'`.
3. In AWS Backup, restore the recovery point to a new EBS volume in that zone, type gp3, encrypted. Note the new volume id.
4. Delete the claim: `kubectl delete pvc -n "$NAMESPACE" data-pipeshub-ai-neo4j-0`. The old volume stays, because the class is `Retain`.
5. Create a PersistentVolume for the new volume and a claim with the old name bound to it:

   ```yaml
   apiVersion: v1
   kind: PersistentVolume
   metadata:
     name: restored-neo4j-data
   spec:
     capacity: { storage: 100Gi }
     accessModes: [ReadWriteOnce]
     persistentVolumeReclaimPolicy: Retain
     storageClassName: gp3
     csi:
       driver: ebs.csi.aws.com
       volumeHandle: vol-0123456789abcdef0
       fsType: ext4
     nodeAffinity:
       required:
         nodeSelectorTerms:
           - matchExpressions:
               - key: topology.kubernetes.io/zone
                 operator: In
                 values: [us-east-1a]
   ---
   apiVersion: v1
   kind: PersistentVolumeClaim
   metadata:
     name: data-pipeshub-ai-neo4j-0
     namespace: pipeshub
   spec:
     accessModes: [ReadWriteOnce]
     storageClassName: gp3
     volumeName: restored-neo4j-data
     resources:
       requests: { storage: 100Gi }
   ```

6. Scale back to the previous replica count.
7. For MongoDB, confirm `rs.status()` shows three healthy members. For Qdrant, confirm `/cluster` still lists three peers.

Restoring one MongoDB or Qdrant member is rarely needed: delete its claim and pod, and it resyncs from the others.

A wrong or lost `secret-key` cannot be fixed by restoring disks. Restoring an old disk with a new `secret-key` leaves the key-value store unreadable. Keep the copy from step 5.

## 11. Upgrades

Set the new app and sandbox versions, then upgrade:

```bash
helm upgrade pipeshub-ai ./deployment/helm/pipeshub-ai \
  -n "${NAMESPACE:?set it to the namespace of the install, pipeshub by default}" --reset-then-reuse-values \
  --set image.tag=1.3.0-slim \
  --set config.sandboxDockerImage=pipeshubai/pipeshub-sandbox:1.3.0 \
  --wait --timeout 30m
```

Two installs need more than the new tags:

- **Pinned by digest:** a digest wins over the tag. If you set `image.digest`, pass the new release's digest too (`image.digest=sha256:...` in another `--set`), and give the sandbox image as `pipeshubai/pipeshub-sandbox:1.3.0@sha256:...`. Both are in the release notes.
- **Your own registry or mirror:** copy the app and the sandbox image of the new release there first. To keep the sandbox image you run, pass its full reference in `config.sandboxDockerImage`; without one the chart asks for the sandbox image of its own release.

Then check what runs: `kubectl get deployment pipeshub-ai -n "$NAMESPACE" -o jsonpath='{.spec.template.spec.containers[0].image}'`.

The command uses `--reset-then-reuse-values` (Helm 3.14 or later). It keeps every value the release was installed with: the public URL, the ingress hosts, the load balancer's scheme, address ranges, security groups, certificate and TLS policy, the storage classes, node placement, the image repository and the existing Secret. It also takes the new defaults of the chart's `values.yaml`, which plain `--reuse-values` drops.

Do not add `-f values-eks.yaml` to it, here or in any other `helm upgrade` of an installed release. A file given again wins over the stored values, so everything that `values-eks-single-az.yaml`, `PIPESHUB_EXTRA_VALUES` or `install.sh` had changed goes back to the preset, and an internal load balancer becomes internet-facing. The chart refuses that last change unless the upgrade also sets new address ranges or security groups. The check reads the cluster, so it does not run under `helm template` or in most GitOps tools. To take a newer version of the presets themselves, run `deploy.sh` or `install.sh` again with the options and `PIPESHUB_EXTRA_VALUES` of the install. The scripts do not read the stored values, so what you changed by hand since the install, such as a connector host or `replicaCount`, has to be in one of those files, or be set again afterwards.

A release installed with the two [released-image settings](#quick-install-one-command) keeps them through this command. When the new
image's `ai.pipeshub.capabilities` label lists the capabilities, replace both by adding to the command
`--set 'image.capabilities=sandbox-broker\,secret-key-file\,agent-harness'` (the label's value, each comma escaped) and,
on a hardened release, `--set securityContext.readOnlyRootFilesystem=true`. Without them the key stays in an environment
variable, code keeps running beside the app and the agent harness stays off. Also take `pipeshub-released-image.yaml` out
of `PIPESHUB_EXTRA_VALUES`, or the next `deploy.sh` run sets them again. To go back to a release up to 1.3.0, pass
`--set image.capabilities=none` and `--set securityContext.readOnlyRootFilesystem=false`.

Do not pass a new `secret-key`. Take an on-demand backup in AWS Backup first.

MongoDB and Qdrant spread across zones. When you upgrade node groups, drain one node at a time. The disruption budgets allow one database pod down. Neo4j and the Redis master have one pod each and are briefly unavailable while their node drains.

To grow a disk, edit the claim's storage request. The class allows expansion. Do not shrink a disk.

The app runs two pods. Each requests about 6 CPU (2 for the app, 4 for the sandbox's Docker daemon), so one pod fits an `m7i.2xlarge` app node and the two app nodes hold two. To go higher, add app nodes (`eksctl scale nodegroup --cluster <cluster> --name app --nodes <n>`, at most its `maxSize`) or Karpenter or Cluster Autoscaler, then raise `replicaCount` (the upgrade command above with `--set replicaCount=<n>` in place of the two versions). If you run your own autoscaler, raise its maximum instead and set `replicaRange.max` to the same value: the chart does not configure the autoscaler, and sizes from `replicaRange` only what depends on the pod count.

### Check that an internal load balancer is still internal

Earlier versions of this guide passed `-f values-eks.yaml` in the commands of steps 9 and 11. On an install whose load balancer was internal, which is what `--existing-cluster` (`PIPESHUB_TOPOLOGY=single-az`) makes, those commands changed it to internet-facing, also when the upgrade then timed out waiting for the pods. Installs that were internet-facing from the start did not change in this way. If you ran one of those commands on an internal install, check it. `pipeshub` is the default namespace and `pipeshub-ai` the default Ingress name; `kubectl get ingress -A` lists yours if you chose others:

```bash
kubectl get ingress -n pipeshub pipeshub-ai \
  -o jsonpath='{.metadata.annotations.alb\.ingress\.kubernetes\.io/scheme}{"  "}{.status.loadBalancer.ingress[0].hostname}{"\n"}'
```

`internal` and a hostname that starts with `internal-` are right. `internet-facing` means that the load balancer is public, or becomes public as soon as the controller can create it. In the AWS console, look at the **Scheme** column under EC2, Load Balancers. While it was public, the sign-in page could be reached from the ranges in `alb.ingress.kubernetes.io/inbound-cidrs` or through your own security groups, and from the whole internet if neither was set.

To put it back:

1. Make it internal again. The controller replaces the load balancer, so its hostname changes and the site is unavailable for a few minutes:

   ```bash
   kubectl annotate ingress -n pipeshub pipeshub-ai --overwrite alb.ingress.kubernetes.io/scheme=internal
   ```

2. Run `deploy.sh` or `install.sh` again with the options and `PIPESHUB_EXTRA_VALUES` of the install. That stores the scheme in the release and restores the other settings the old command reset, such as node placement. What you had changed by hand before, such as a connector host (step 9) or `replicaCount`, has to be in one of those files, or be set again afterwards.
3. Run the check above again, and see that the DNS record points at the new hostname. `deploy.sh` moves the record when it knows that it belonged to this install; otherwise it prints what to change.

## 12. Troubleshooting

**`helm` times out and the app is not Ready.** Check MongoDB first: `kubectl logs -n "$NAMESPACE" job/pipeshub-ai-mongodb-initiate-1` (the number is the Helm revision). The app waits for the replica set.

**PVC stays Pending.** The pod is in a zone where the volume cannot attach, or `gp3` is missing. Run `kubectl describe pvc -n "$NAMESPACE"`. Confirm the storage class exists and that `ebs-csi-controller` pods are Running in `kube-system`.

**Pod is Pending with a taint or `Insufficient cpu`.** Data pods land only on `pipeshub/role=data`, app pods only on `pipeshub/role=app`. Qdrant and Neo4j each reserve 4 CPUs and 8 GiB, so they cannot share one `m7i.2xlarge`. Qdrant prefers one pod per zone and uses the extra data node when a zone is already full. Check that four `data` nodes exist across three zones.

**Ingress has no address.** Check `kubectl logs -n kube-system deploy/aws-load-balancer-controller`. Common causes: the certificate is not `ISSUED`, the public subnets are missing the `kubernetes.io/role/elb` tag (eksctl adds it), or the controller is missing `region` or `vpcId`.

**Sandbox pod is forbidden.** The namespace must allow privileged pods. DinD is privileged on purpose, and only on the app nodes. Re-run `install.sh`; it re-applies the namespace labels.

**`run_code` cannot pull an image.** The sandbox image is set by `config.sandboxDockerImage`. Check that the tag exists on Docker Hub and that the app nodes have outbound HTTPS through the NAT gateway. The sandbox broker's network policy allows TCP 443 to public addresses only, so a registry reached through a VPC endpoint (a private address) is refused: list its address in `networkPolicy.sandboxBroker.registryEgress.blocks`.

**S3 errors with "could not load credentials".** The pod started before the Pod Identity association existed. Restart the deployment. Confirm the association with `eksctl get podidentityassociation --cluster "$CLUSTER" --region "$AWS_REGION"`.

**"We couldn't confirm your sign-in" and onboarding shows no providers.** The query service logs `Caller role lookup failed: ConnectError` and returns 503. Images up to `0.10.0` look for the Node API at `endpoints.nodejs` in the config store, and fall back to port 3000; the chart runs Node on 3001. `install.sh` writes that key after the release is Ready. If it printed `could not set endpoints.nodejs`, re-run `install.sh` (or the deploy command) once the app pods are Running.

**Login works, then every integration fails after a reinstall.** `secret-key` changed. Restore the previous Secret from Secrets Manager. There is no recovery without that key.

## Remove everything

Keep the database disks:

```bash
./deployment/helm/aws/deploy.sh --domain pipeshub.example.com --region us-east-1 --cluster pipeshub --destroy
```

The command stops if `secret-key` is not saved as `<cluster>/secret-key` or differs from the saved copy, and prints how to save it.

Delete the cluster and this cluster's database disks, snapshots, S3 bucket, backup vault, and saved `secret-key`. Secrets Manager can restore the key for 30 days when `--purge` schedules its deletion, and a deletion that was already scheduled keeps its date. The script prints the command. Everything else is deleted at once:

```bash
./deployment/helm/aws/deploy.sh --domain pipeshub.example.com --region us-east-1 --cluster pipeshub --purge --yes
```

The KMS key `alias/<cluster>-eks` is kept. Disks that are still attached are left in place, and the command tells you to re-run it.

## Security checklist

- HTTP redirects to HTTPS. The ALB terminates TLS with an ACM certificate under the TLS policy `ELBSecurityPolicy-TLS13-1-2-Res-2021-06` (`values-eks.yaml`): TLS 1.3 preferred, TLS 1.2 only with ECDHE + AES-GCM ciphers. Without a policy AWS would accept TLS 1.0 and 1.1. For TLS 1.3 only, set `ALB_SSL_POLICY=ELBSecurityPolicy-TLS13-1-3-2021-06` before `install.sh`, which refuses a policy below TLS 1.2. Clients that cannot do TLS 1.2 with those ciphers can no longer connect. Add a WAFv2 web ACL with the `alb.ingress.kubernetes.io/wafv2-acl-arn` annotation if you want managed rules.
- The load balancer admits only the ranges in `--inbound-cidrs` (`PIPESHUB_INBOUND_CIDRS`). If you set your own security groups on it, those decide instead, and you limit access there. An install made before that option existed stays open until you pass them once.
- Create the first admin account right after install, and keep the setup token to yourself until then.
- Node groups are in private subnets. IMDSv1 is off and pods cannot reach instance metadata. AWS access is only through the Pod Identity and IRSA roles in this guide.
- Node IAM roles have no extra policies. The EBS driver, the load balancer controller, and S3 each use their own role.
- EBS volumes and Kubernetes Secrets are encrypted with KMS. The S3 bucket is private, encrypted, and versioned.
- Network policy is on and default-deny (ADR-OPS-04). The app reaches DNS, its stores on their client ports, the sandbox broker, the internet and the Pod Identity agent, never instance metadata. Each store accepts only its clients. The sandbox broker, which holds the privileged Docker daemon, reaches DNS, its Redis login and public addresses on 443 only: no private address, no metadata, no Pod Identity agent. Only ports 3001 and 8088 accept traffic from outside the namespace. To keep the Docker daemon off the app nodes, give it a tainted node group of its own with `sandbox.nodePool`.
- The sandbox does not install packages unless you set `config.sandboxAllowNetwork=true`. User code itself runs with no network.
- No database port is published on the load balancer.
- `FLUSHALL` and `FLUSHDB` are disabled on Redis. `secret-key` is stored in Secrets Manager as well as in the Secret.
- Restrict the public API endpoint to your office or VPN ranges: `eksctl utils set-public-access-cidrs --cluster "$CLUSTER" --public-access-cidrs <CIDR> --approve`.

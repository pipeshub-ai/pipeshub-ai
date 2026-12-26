# PipesHub on OpenShift and OKD

**Status: not yet tested on a live platform.** The preset renders and its pod settings are checked against the
`restricted-v2` rules; admission and startup have not been observed.

## What the preset does

`deployment/helm/pipeshub-ai/values-openshift.yaml`, for a new install:

- The data stores name no user or group id, so they run under `restricted-v2` with no grant.
- The app keeps uid 1000, which the image needs to read its bundled models. Its service account needs the
  `nonroot-v2` SCC. Nothing needs `anyuid` or `privileged`.
- MongoDB runs three data members and no arbiter, so a write is confirmed by a majority and survives a failover,
  and durable agent runs can start.
- Code execution is off.
- Network policies allow DNS on port 5353 in `openshift-dns` and traffic from the OpenShift routers.
- An Ingress, which OpenShift turns into an edge-terminated Route with the router's certificate.

## Install

**Size the cluster first.** With the settings below, the pods request about 18 CPU and 35 GiB of memory, beside what
OpenShift itself uses, and the two app pods take 4 CPU and 8 GiB each. On a smaller cluster pods stay `Pending`. One app
pod (`replicaCount: 1` in your settings file) brings the total to 13.2 CPU and 27 GiB.

Use the release name `pipeshub-ai`, and a namespace of its own. Grant the app its SCC first:

```bash
oc new-project pipeshub
oc adm policy add-scc-to-user nonroot-v2 -z pipeshub-ai -n pipeshub
```

**1. Create the secrets once.** Keep the file safe and out of version control, and pass it on every upgrade: the data
cannot be read without `secretKey`. The command refuses to overwrite an existing file; do not delete it to run it again.

```bash
(
umask 077
set -C
cat > pipeshub-secrets.yaml <<EOF
secretKey: "$(openssl rand -hex 32)"
mongodb:
  auth:
    rootPassword: "$(openssl rand -hex 16)"
redis:
  auth:
    password: "$(openssl rand -hex 16)"
neo4j:
  auth:
    password: "$(openssl rand -hex 16)"
qdrant:
  apiKey: "$(openssl rand -hex 32)"
EOF
)
```

**2. Save your settings** as `pipeshub-openshift.yaml`:

```yaml
image:
  tag: "1.3.0-slim"
  # What releases up to 1.3.0 cannot do: see below.
  capabilities: "none"
securityContext:
  readOnlyRootFilesystem: false
persistence:
  storageClass: <rwx-class>
  accessModes:
    - ReadWriteMany
ingress:
  enabled: false   # stays off until step 4 is done
  hosts:
    - host: pipeshub.apps.example.com
      paths:
        - path: /
          pathType: Prefix
config:
  frontendPublicUrl: https://pipeshub.apps.example.com
  allowedOrigins: https://pipeshub.apps.example.com
```

Releases up to 1.3.0 need the `image` and `securityContext` lines: they cannot read the secret key from a file, and
they stop at start on a read-only root filesystem. The network policies stay on. The first release after 1.3.0 has both
changes: then set its tag and delete `capabilities` and `securityContext`.

**3. Install with no public address**, because **the first person who signs up becomes the administrator**:

```bash
helm dependency build ./deployment/helm/pipeshub-ai
helm upgrade --install pipeshub-ai ./deployment/helm/pipeshub-ai -n pipeshub --create-namespace \
  -f ./deployment/helm/pipeshub-ai/values-openshift.yaml -f pipeshub-openshift.yaml -f pipeshub-secrets.yaml
```

**4. Create the admin account** through a port-forward: open `http://localhost:3001` and sign up.
Releases after 1.3.0 ask for a one-time setup token. The chart makes it; read it with
`kubectl get secret pipeshub-ai-secrets -n pipeshub -o jsonpath='{.data.setup-token}' | base64 -d`.
On the Storage step, choose Amazon S3, not Local: in this release the chart writes Local uploads to a temporary disk,
and they are lost when the app pod is replaced. The setup page of 1.3.0 offers only those two. The access key needs `s3:PutObject`, `s3:GetObject` and `s3:DeleteObject` on the bucket;
[step 8 of the EKS guide](aws-eks.md#8-store-files-in-s3) shows how to create the bucket and its policy.

```bash
kubectl port-forward -n pipeshub svc/pipeshub-ai 3001:3001
```

**5. Publish it:** in your settings file change `enabled: false` to `enabled: true` under `ingress`, then run the command of
step 3 again. Upgrades use that same command. A release installed while this preset still ran a MongoDB arbiter
must finish its first upgrade as "Upgrading a release that runs an arbiter" in
`deployment/helm/pipeshub-ai/README.md` says, right after the `helm upgrade`: until then, one MongoDB pod down stops
every write.

Without a ReadWriteMany class, run one app pod: set `replicaCount: 1` and `ReadWriteOnce` in the settings file.

## Routers on the host network

Where the routers run on the host network (the `HostNetwork` publishing strategy, usual on bare metal and single-node
clusters), the network policy blocks them and the Route does not answer. If
`oc get ingresscontroller default -n openshift-ingress-operator -o jsonpath='{.status.endpointPublishingStrategy.type}'`
prints `HostNetwork`, add this to the settings file:

```yaml
networkPolicy:
  ingressControllers:
    - namespaceSelector:
        matchLabels:
          policy-group.network.openshift.io/ingress: ""
    - namespaceSelector:
        matchLabels:
          policy-group.network.openshift.io/host-network: ""
```

The second label is the one in OKD's
[`allow-from-hostnetwork` policy](https://docs.okd.io/4.16/networking/network_security/network_policy/about-network-policy.html).
It also admits other traffic from the nodes' network to the app's ports. Not tested with this chart.

## If something does not start

- Pods stay `Pending`: `oc describe pod` names what is short. See the sizes under "Install".
- `oc get events` naming `unable to validate against any security context constraint`: check which service account
  the pod uses. The `nonroot-v2` grant above covers only the app.
- A store that cannot write its files under the assigned uid is the most likely untested failure, Neo4j first.
  Please report it with the pod's log.
- Parsing pods (`parsing.enabled`) use the app image and service account settings; they are not tested here.

# PipesHub on k3s

**Status: not yet tested on a live platform.** The preset renders and passes schema checks.

`deployment/helm/pipeshub-ai/values-k3s.yaml` is for one server: Traefik, the `local-path` storage class and one
replica of everything, with the hardened profile and code execution off. It is not highly available, and its volumes
live on that server's disk, so back them up. Plan for at least 24 GB of memory: the app may
use up to 10 GiB, as it may with Docker Compose, and the stores up to 12 GiB. On a smaller server they can together use
up its memory while indexing.

Several servers need storage that moves between nodes (for example Longhorn or NFS); this preset does not cover that.

## Install

Use the release name `pipeshub-ai`, and a namespace of its own. The hostname must resolve to the server.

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

**2. Save your settings** as `pipeshub-k3s.yaml`:

```yaml
image:
  tag: "1.3.0-slim"
  # What releases up to 1.3.0 cannot do: see below.
  capabilities: "none"
securityContext:
  readOnlyRootFilesystem: false
ingress:
  enabled: false   # stays off until step 4 is done
  hosts:
    - host: pipeshub.example.com
      paths:
        - path: /
          pathType: Prefix
  tls:
    - secretName: pipeshub-tls
      hosts: [pipeshub.example.com]
config:
  frontendPublicUrl: https://pipeshub.example.com
  allowedOrigins: https://pipeshub.example.com
```

Releases up to 1.3.0 need the `image` and `securityContext` lines: they cannot read the secret key from a file, and
they stop at start on a read-only root filesystem. The network policies stay on. The first release after 1.3.0 has both
changes: then set its tag and delete `capabilities` and `securityContext`.

**3. Install with no public address**, because **the first person who signs up becomes the administrator**:

```bash
helm dependency build ./deployment/helm/pipeshub-ai
helm upgrade --install pipeshub-ai ./deployment/helm/pipeshub-ai -n pipeshub --create-namespace \
  -f ./deployment/helm/pipeshub-ai/values-k3s.yaml -f pipeshub-k3s.yaml -f pipeshub-secrets.yaml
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

**5. Add the certificate** for your hostname, with its full chain (or have cert-manager create this Secret):

```bash
kubectl create secret tls pipeshub-tls -n pipeshub --cert=fullchain.pem --key=privkey.pem
```

**6. Publish it:** in your settings file change `enabled: false` to `enabled: true` under `ingress`, then run the command of
step 3 again. Upgrades use that same command.
Then check the certificate; this must succeed without `-k`:

```bash
curl -fsS -o /dev/null https://pipeshub.example.com && echo ok
```

The preset serves HTTPS only. `http://` answers with 404, because Traefik would otherwise carry sign-ins in plain text.
Without the Secret, Traefik serves its own self-signed certificate and browsers warn.

## Large uploads

Traefik 3 stops reading a request after 60 seconds by default, which cuts large or slow uploads. Raise it with a
[HelmChartConfig](https://docs.k3s.io/networking/networking-services) for Traefik:

```yaml
apiVersion: helm.cattle.io/v1
kind: HelmChartConfig
metadata:
  name: traefik
  namespace: kube-system
spec:
  valuesContent: |-
    service:
      spec:
        externalTrafficPolicy: Local   # keeps the visitor's address for the sign-in limits
    ports:
      web:
        transport:
          respondingTimeouts:
            readTimeout: 600s
      websecure:
        transport:
          respondingTimeouts:
            readTimeout: 600s
```

## If the site does not answer

The hardened profile admits only Traefik in `kube-system`. With another ingress controller, set
`networkPolicy.ingressControllers` to its namespace.

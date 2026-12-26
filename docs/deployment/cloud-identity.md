# Signing in to Azure and Google Cloud without a key

PipesHub can use the identity of the server it runs on (a VM's managed identity or service account, or a Kubernetes
workload identity) in place of a stored key. It is a choice an admin makes for each storage setting and each model;
a missing or refused key never falls back to it. Amazon S3 and Bedrock already work this way with IAM roles.

| What | Setting |
| --- | --- |
| Azure Blob Storage | Workspace > Storage, "Use this server's managed or workload identity" |
| Google Cloud Storage | Workspace > Storage, "Use this server's application default credentials" |
| Azure OpenAI | Workspace > AI Models, Sign in with "Microsoft Entra ID" |
| Vertex AI | Workspace > AI Models, Sign in with "Application default credentials" |

Both the Node service (storage) and the Python services (models) need the identity. With several user-assigned
identities on one Azure VM, set `AZURE_CLIENT_ID` to the one PipesHub uses.

## Kubernetes: which pods get the identity

Give it to the service account of the **app and parsing pods** only (the Helm chart's `serviceAccount.annotations`;
Azure Workload Identity also needs the label `azure.workload.identity/use: "true"` in `podLabels` and
`parsing.podLabels`). Never give it to the sandbox broker or to the store pods: the broker runs code that users and
models write, so keep its service account without a role and its nodes without an identity of their own.

The chart's hardened network policy blocks `169.254.0.0/16`, which holds the cloud metadata services. Where the
identity is served from there, allow exactly that address for the app and parsing pods with
`networkPolicy.egress`, which applies to those pods and not to the sandbox broker (the broker reads only
`networkPolicy.sandboxBroker.extraEgress`; add nothing there for this):

| Cluster | Egress to add |
| --- | --- |
| AKS with Workload Identity | None: the token is exchanged with `login.microsoftonline.com` over the internet |
| GKE (without Dataplane V2) | `169.254.169.252/32`, TCP 987 and 988 |
| GKE Dataplane V2 | `169.254.169.254/32`, TCP 80 and 8080 |
| EKS Pod Identity | Already in `values-eks.yaml` |

```yaml
networkPolicy:
  egress:
    - to:
        - ipBlock:
            cidr: 169.254.169.252/32 # the GKE metadata server; see the table
      ports:
        - { protocol: TCP, port: 987 }
        - { protocol: TCP, port: 988 }
```

## Model checks

Testing a model (which saving it does) calls the provider as the server, so only an administrator can run it.

## Azure Blob Storage

**Collections uploads need a PipesHub version that sends Azure's blob type header.** Large files
go straight from PipesHub to Azure over a signed link, and Azure refuses such an upload without its blob type header.
Without it the settings save and check out, and the uploads fail with a message saying so. This applies to an
account key as much as to an identity.

Assign **Storage Blob Data Contributor** on the **storage account**. PipesHub reads and creates its container, reads,
writes, copies, lists and deletes blobs, and signs download and upload links with a user delegation key. Azure only
issues that key to a role held on the storage account (or above): if you narrow the data role to one container, also
assign **Storage Blob Delegator** on the storage account, and create the container yourself first.

Only Azure's blob endpoints over `https` are accepted (`core.windows.net`, `core.usgovcloudapi.net`,
`core.chinacloudapi.cn`). Links signed this way last at most seven days. Saving writes and deletes one small blob,
so a read-only role is refused there and then. The storage account must be in the same Microsoft Entra tenant as the
identity.

## Google Cloud Storage

On the **bucket**, assign **Storage Object Admin** (`roles/storage.objectAdmin`). PipesHub only makes object calls
(create, read, read metadata, list, copy, delete) and never reads or changes the bucket itself, so no bucket role
such as Storage Legacy Bucket Reader is needed. Create the bucket yourself.

With application default credentials, also:

- enable the **IAM Service Account Credentials API**, and
- assign the service account **Service Account Token Creator** (`roles/iam.serviceAccountTokenCreator`) **on itself**,
  so it can sign download and upload links without holding a key.

With a service account key, links are signed with the key and neither of those is needed. With application default
credentials a link lasts at most 12 hours, because Google only guarantees its signing key that long.

If PipesHub could not sign in because the server had no identity yet (for example the metadata service was not
reachable), try again once that is fixed. PipesHub looks again, for storage and for models, so no restart is needed;
Azure can go on repeating a busy answer about a model for up to an hour.

Changing the storage of an existing installation does not move or copy files: those stored before cannot be opened or
downloaded until you switch back.

To roll PipesHub back to a release without Google Cloud Storage once files are stored there, first switch back to the
earlier storage in Workspace > Storage, and do not downgrade the database schema: a downgrade deletes the records of
those files (the objects stay in the bucket). The older release cannot open them. After upgrading again, choose the same
bucket to read them.

Browsers that upload or download directly from the bucket need a CORS rule on it that allows your PipesHub address,
as for S3.

Buckets with **customer-managed encryption keys** work. Google reports an object's ETag as its MD5 only under
Google-managed keys, so for each such object PipesHub signs a link and reads one byte to learn the ETag. That adds a
request (and, with application default credentials, a `signBlob` call) to file checks and clean-up.

## Azure OpenAI

Assign **Cognitive Services OpenAI User** on the Azure OpenAI (or Foundry) resource. The endpoint must be an Azure
one (`*.openai.azure.com`, `*.cognitiveservices.azure.com`, `*.services.ai.azure.com`, or their US government and
China equivalents): a token is not sent to a custom domain or an API gateway. Use an API key for those.

Agents that run through the model gateway cannot use a model without a key. Keep a model with an API key for them.

## Vertex AI

Assign **Vertex AI User** (`roles/aiplatform.user`) on the project, and enter that project id on the model.

## Keys left behind

Saving a storage setting or a model with the server's identity removes the key saved for it. A model that signs in
this way takes no key: a request that sends one is refused, and so is rotating its connection's key; choose a key as
its sign-in first. The Azure OpenAI
environment variables `AZURE_OPENAI_API_KEY` and `AZURE_OPENAI_AD_TOKEN` of the server are never sent for a model.

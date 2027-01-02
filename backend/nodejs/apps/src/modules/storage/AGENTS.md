# Storage — agent guide

This module stores files (uploaded documents, their versions, artifact sets and cached paid results) in the configured blob store: a local disk, Amazon S3, Azure Blob Storage or Google Cloud Storage. Its routes are under `/api/v1/document`. Read this before you change a storage route or controller, a provider, or how a storage failure is answered and logged.

Rules shared by every Node module are in [../AGENTS.md](../AGENTS.md); repo-wide rules are in the root [AGENTS.md](../../../../../../AGENTS.md). Error classes and the error middleware are in [libs/AGENTS.md](../../libs/AGENTS.md) and [libs/middlewares/AGENTS.md](../../libs/middlewares/AGENTS.md). What storage logs is in [docs/logging.md](../../../../../../docs/logging.md), section ["Storage (Node)"](../../../../../../docs/logging.md#storage-node). The storage settings are saved by the configuration manager ([configuration_manager/AGENTS.md](../configuration_manager/AGENTS.md)).

## S3-compatible endpoint

The S3 provider takes the endpoint of an S3-compatible store (MinIO, SeaweedFS) from `PIPESHUB_STORAGE_S3_ENDPOINT` and path-style addressing from `PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE` (`true` or `1`), read in `providers/s3-client.ts`. Do not point storage at a store with `AWS_ENDPOINT_URL_S3`: boto3 and other AWS SDKs read it process-wide, and the Python services run in the same container, so the S3 connector would send its requests to the storage endpoint. Storage follows exactly these, in order: `PIPESHUB_STORAGE_S3_ENDPOINT`, then (only when it is unset, with one warning on first storage use) `AWS_ENDPOINT_URL_S3`, then `AWS_ENDPOINT_URL` (skipped when the environment variable `AWS_IGNORE_CONFIGURED_ENDPOINT_URLS` is `true`, any case; `ignore_configured_endpoint_urls` in the shared AWS config file is not read, because the resolver is synchronous). `AWS_ENDPOINT_URL_S3` is still honoured under that flag: storage read it explicitly before this change, so installs that set it together with the flag keep working. The warning also comes when one of the old variables is set next to the new one, since boto3 still follows it. That holds only while `AWS_IGNORE_CONFIGURED_ENDPOINT_URLS` is not `true`: with the flag, botocore ignores every configured endpoint URL, so an old variable next to the new one is not warned about, and the fallback warning says storage is the variable's only reader. The warning's message is fixed (`LEGACY_ENDPOINT_WARNINGS`); the variable's name is in its `variable` field and its value is never logged. The client is always built with `ignoreConfiguredEndpointUrls`, so the AWS SDK adds no endpoint of its own: an `endpoint_url` in the shared AWS config file (`~/.aws/config`) no longer moves storage, and nothing warns about it. To keep a store when another component needs the old variable, set `PIPESHUB_STORAGE_S3_ENDPOINT` explicitly (for AWS S3 itself, to the regional S3 endpoint). Pinned by `tests/modules/storage/providers/s3-client.endpoint.test.ts`.

## Signing in without a key

Azure Blob (`authMethod: 'identity'` in the stored settings) and Google Cloud Storage (`authMethod: 'applicationDefault'`) can sign in as the server itself. It is always the saved choice: a missing, refused or unknown setting is an error, never a reason to try the server's identity (`providers/azure.provider.ts`, `utils/gcs-client.util.ts`). A token is sent only to Azure's own blob hosts over `https` (`utils/azure-identity.util.ts`), because the account and suffix are typed by an admin. From a Google key file only the client email, private key and project id are used, so the file cannot choose where tokens are requested. The roles each needs are in [docs/deployment/cloud-identity.md](../../../../../../docs/deployment/cloud-identity.md); change that page when a provider starts making a new kind of call.

## How it fits

```mermaid
flowchart LR
  R["storage.routes.ts"] --> C["StorageController<br/>storage.controller.ts"]
  C -->|"per request"| SS["StorageService<br/>storage.service.ts"]
  SS -->|"storageType from /services/storage"| A["StorageServiceAdapter<br/>adapter/base-storage.adapter.ts"]
  A --> L["LocalStorageAdapter"]
  A --> S3["AmazonS3Adapter"]
  A --> AZ["AzureBlobStorageAdapter"]
  A --> G["GoogleCloudStorageAdapter"]
  C -->|"vendor failure"| U["storageUnavailable → 503<br/>cause { status, code }"]
  C --> Repo[("Document repository")]
```

- `StorageController.initializeStorageAdapter` reads the storage settings from the configuration manager's `/internal/storageConfig` route, caches them in the module, and drops the cache when the `/services/storage` key changes (`watchStorageType`). It then builds a `StorageService`, which picks the provider by `storageType` (`s3`, `azureBlob`, `gcs`, `local`).
- Every provider implements `StorageServiceInterface` (`services/storage.service.ts`). Callers use it through `StorageServiceAdapter`, never a provider class directly.
- Document rows (paths, versions, the per-vendor `s3` / `azureBlob` / `gcs` / `local` URL fields) are in the document repository (`libs/repositories/document/`), with a `mongo.ts` and a `pg.ts`.

## Files

| File | What it does |
| --- | --- |
| `routes/storage.routes.ts` | The routes, almost all under `/internal/`, called by the other PipesHub services |
| `controllers/storage.controller.ts` | Upload, read, versions, copy, move, removal, purge, artifact sets, paid results |
| `controllers/storage.upload.service.ts` | Uploads: direct-to-vendor for large files, placeholders, idempotent retries |
| `controllers/ingest-uploads.controller.ts`, `services/ingest-uploads.service.ts` | Signed uploads: links, the copy-and-check step, the local-disk link |
| `controllers/storage.removal.ts` | How stored documents are removed for good: `purgeStoredDocuments`, and `deleteConnectorDocuments` (a connector's release) |
| `controllers/storage.write-window.ts` | `withWriteWindow`, which every byte-changing write runs inside |
| `controllers/storage.fingerprint.ts` | The verified document read (`?verify=1`) |
| `storage.service.ts` | `StorageService`: picks and builds the provider |
| `services/storage.service.ts` | `StorageServiceInterface`: required and optional provider methods |
| `adapter/base-storage.adapter.ts` | `StorageServiceAdapter`: delegates, rejects an optional method the provider lacks |
| `providers/{local-storage,s3,azure,gcs}.provider.ts` | The four providers; `s3-client.ts` is the AWS SDK v3 client they use |
| `providers/vendor-failure.ts` | `vendorFailure`, `storageCause` |
| `utils/utils.ts` | `storageUnavailable`, `writeToStorage`, `getStorageVendor`, `isValidStorageVendor` |
| `utils/s3-health-check.util.ts` | `validateS3Capabilities`, run when an admin saves S3 settings |
| `utils/azure-health-check.util.ts` | `checkAzureBlobAccess`, run when an admin saves Azure Blob settings; with a managed identity it also writes and deletes one blob (a read-only role must not pass); logs the vendor's status and code, never its text |
| `utils/gcs-health-check.util.ts` | `checkGcsAccess`, run when an admin saves Google Cloud Storage settings: writes, signs and deletes one object |
| `utils/azure-identity.util.ts`, `utils/gcs-client.util.ts` | The server-identity clients, the allowed Azure hosts, the key file reader |
| `utils/replicas.ts` | The local-storage replica check: `localStorageSaveRefusal` (refuses saving local storage, unless every replica shares the one folder), `localStorageReplicaProblem` (the problem text, a warning on a shared folder), `storageReplicaProblem` (the /health warning and the start-up log, a warning rather than an error on a shared folder, for a `StorageWarningAudience`: the saved settings are read by `configuredLocalStorageReplicaProblem` unless the boot hooks (`EditionBoot`) supply `storageReplicaProblemReader`, which app.ts installs (`setStorageReplicaProblemReader`) before the storage container's start-up log; /health asks only when it returns the full report, and passes the caller's audience: an instance admin, one org's admin, or anonymous) |
| `../../libs/errors/storage.errors.ts` | `StorageError` and its subclasses; `vendorText` |

## Rules

**A provider wraps a vendor error with `vendorFailure(error)`, never with its text.**
Wrap it as a `StorageError` subclass with a fixed message and `{ ...vendorFailure(error) }` as metadata. `vendorFailure` keeps the vendor's HTTP status and code and puts the text in `originalError`, which the `StorageError` constructor moves out of the metadata into `vendorText`, so the error middleware never logs it. Vendor text can quote the bucket, the object path and the file name. Only the S3 settings check reads `vendorText` (`formatError` in `s3-health-check.util.ts`), for the admin's dialog. Its own lines log `storageCause(error)`, never `formatError`, and `createStorageConfig` answers the save the check refuses itself, so the error middleware never logs the dialog's text. Pinned by `vendor-failure.test.ts` ("provider wraps keep the vendor status and code"), `tests/libs/errors/storage.errors.test.ts`, `s3-health-check.util.test.ts` ("validateS3Capabilities — log lines") and `cm.logging-once.test.ts` ("an S3 storage save the check refuses").

**A vendor failure on a write, a removal or a read check is a 503 from `storageUnavailable`.**
`storageUnavailable(message, error)` returns, it does not throw: write `throw storageUnavailable(...)`, as every call site does, or the handler carries on after the failed write. Inside a `withWriteWindow` callback a `return` leaves only the callback. It is a `ServiceUnavailableError` whose cause is `storageCause(error)`, `{ status, code }`, so the error middleware's WARNING `unavailable` line says why (`AccessDenied`, `SlowDown`, `ENOENT`) and nothing else. The message is for the uploader: `STORAGE_WRITE_FAILED_MESSAGE` for a write, a sentence saying what was kept for a removal or a check. Write nothing to the log yourself. Pinned by `storage.logging-once.test.ts` ("a write storage refuses", "a removal storage refuses").
One exception: a hard delete (`?hard=true`) whose blob cleanup fails logs one WARN with `storageCause`, removes the record anyway and answers 200, so the document is gone even when files are left behind ("a hard delete" in the same test). And an org's paid-results purge (`DELETE /internal/paid-results/:org`) whose `deleteTree` fails is still a 500 with one failure line and no object key or vendor text ("a purge the vendor fails for some keys").

**A connector's storage is released by one run at a time, in bounded steps.**
`deleteConnectorDocuments` (`controllers/storage.removal.ts`) removes the trees under the connector's prefixes, the files of its tagged documents filed elsewhere (every upload to a knowledge base is one), then the rows. A connector can hold millions of each, so no step may hold a list of them all or grow with the org: `deleteTree` deletes one page of objects before it lists the next, and the document repository walks and removes the rows in batches, each inside one index range (`libs/repositories/document/connector-rows/mongo.ts`). A run outlives its caller: a call still waiting after `RELEASE_WAIT_MS` is answered 202 `{ running: true }` and the run goes on; a repeated call joins the run of this process instead of starting a second one, and another replica's run beside it is only double work. Pinned by `storage.removal.release.test.ts` and `tests/stores/mongo-document.itest.ts` ("a connector's rows").

**A vendor read that fails stays a 500.**
A provider's `StorageError` on a read reaches the error middleware as ERROR `internal`, with the vendor status and code in its metadata. Changing that status is a change to docs/logging.md "Storage (Node)" too. A local file gone from the disk is not one of these: it is a 404 with one WARN `not_found` whose cause is `ENOENT` and no path ("a read of a local file"). Only `ENOENT` is a missing file, and only when the file's folder is there both before the open and after it: a missing folder (an unmounted or unprovisioned storage root, or one that disappears or comes back meanwhile) is a 500 logged as `storage.local_folder_missing`. Any other open failure (`ENOTDIR`, `EACCES`, `EMFILE`, `EIO`, an error with no code) is the disk failing, a 500 like a vendor read, because the reader takes a 404 as "the document is gone". An adapter that opens without following links answers `ENOTDIR` with its own refusal (403) instead (`serveFileFromLocalStorage`, pinned by `storage.logging-once.test.ts` "a read of a local file"). Pinned by `storage.logging-once.test.ts` ("a read storage refuses").

**A signed link works for at most one hour.**
`MAX_SIGNED_URL_TTL_SECONDS` holds for every download and upload link on every storage kind, and no setting raises it. `signedLinkLifetimeSeconds` (`utils/signed-link-lifetime.ts`) applies it where the link is signed: `getSignedUrlPromise` in `providers/s3-client.ts`, `sasUrl` in `providers/azure.provider.ts` (both ways of signing in) and `sign` in `providers/gcs.provider.ts`, so sign nowhere else. A download request asking for more, up to 7 days, gets one hour; over 7 days is a 400. A link that must live longer is an address of the app that checks access at the click. The vendors check the expiry when a request starts, so a transfer already running is not cut off; a resume after the hour needs a new link. Local storage signs no link. Pinned by `tests/modules/storage/signed-link-lifetime.test.ts`.

**Per-operation lines are DEBUG, with the object path and never its URL.**
An upload, update, read, copy, rename or removal that worked writes nothing at INFO or above. A signed or object URL is never logged. Ids go in fields (`document_id`, `connector_id`), never in the message. Pinned by `storage.logging-once.test.ts` ("a write that succeeds"). A thrown error's metadata holds no object path either: the error middleware logs it at WARNING or above, and paths hold record names. Pinned by `storage.controller.move-local.test.ts` ("still fails when the files are at neither path").

**A write that changes a stored document's bytes runs inside `withWriteWindow`.**
The window registers a writer token before the first byte and removes it after, so the verified read (`storage.fingerprint.ts`) never trusts a fingerprint taken mid-write. A store timeout on `beginWrite` is a 504 on both document stores (MongoDB through `mapMongoError`), raised before any byte, so the indexing service's keyed upload retries it; renew and end failures are logged and never change the write's outcome. Pinned by `storage.write-window.test.ts` and `storage.internal-upload.mongo-timeout.http.test.ts`.

**A tree move on an object store relocates a few documents at once, each in its own fixed order.**
`moveTreeRemote` runs `relocateDocument` for at most `TREE_MOVE_CONCURRENCY` documents at a time (one at a time on local storage). Within a document the order stays: move its files, save its row, then delete the old folder. Never save the rows in a batch after the loop: a failure would leave rows pointing at files that are gone. Pinned by `storage.controller.relocate.test.ts` ("moveTree, document by document").

**An optional provider method is optional at run time too.**
`StorageServiceAdapter` rejects with "… not implemented for this storage provider" when the configured provider lacks a method (`conditionalCapabilities` instead answers "no conditional operations"). Today only the local provider has `writeObject`, `writeObjectIfAbsent`, `writeObjectIfMatch`, `openObject` and `locateDocuments`, and only S3, Azure and Google Cloud Storage have `objectExists` and `signObjectUrl`. Call one only on a path that runs on a provider that has it, or implement it in every provider.

**A saved S3 URL is the object's address as the S3 client sees it; a read takes only its key.**
`AmazonS3Adapter.getObjectUrl` builds the URL the AWS SDK would use for the key: AWS virtual-hosted or path-style, or the endpoint of an S3-compatible store (`resolveStorageS3Endpoint`: `PIPESHUB_STORAGE_S3_ENDPOINT`, else the older variables it still reads, with any trailing slash dropped; `s3Addressing` passes that value to the client) with the bucket in the path (`resolveStorageS3ForcePathStyle`: `PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE`, else `AWS_S3_FORCE_PATH_STYLE`) or the host name. It equals a presigned URL without its query, which the direct uploads save, so every write saves one form; the localKB materialiser binds a signed download URL to that saved address. Every read, write and removal goes to the configured endpoint and bucket; `extractKeyFromUrl` only takes the key from the saved URL, without its query or fragment. It reads the forms above first, then this bucket under any other http(s) host (the first path segment, else the first host label, equals the bucket), so documents keep reading after the endpoint is renamed or moved; that fallback writes one WARNING per document per process (a bounded set of ids) with `document_id` and the host, never the key. A virtual-hosted name of another bucket (`<other>.s3….amazonaws.com` or `<other>.<endpoint host>`), whatever its path, a `user@` host, a non-http(s) URL or one without a key is a `StorageUrlParseError`, whose metadata holds the URL's origin and `documentId`, never its path. Stored URLs are not rewritten. Pinned by `providers/s3.object-urls.test.ts`, `providers/s3.object-urls.generated.test.ts` and `controllers/storage.upload.s3-endpoint.test.ts`.

**A download with `fileName` checks the object first and is always an attachment.**
`downloadDocument` given `fileName` (the KB record download link) runs `objectExists` before it signs on S3, Azure or Google Cloud Storage: a missing object is a 404 and a failed check a 503 (`storageUnavailable`), so a browser never lands on the bucket's error page. The signed URL then names the file as an attachment (`downloadBaseName` drops control characters and the stored extension, saves double quotes as `_` as browsers did on the old stream download, cuts the name to fit `DOWNLOAD_NAME_MAX_LENGTH` with the extension, and the extension is added back once). A name with nothing usable left falls back to the document's own name, so a named request is never signed without the attachment. On local storage the same name goes to `serveFileFromLocalStorage`. Without `fileName` nothing changes. Pinned by `tests/modules/storage/controllers/storage.download-name.test.ts`.

**Read the stored storage settings with `parseKvObject`.**
`/services/storage` may hold the old two-layer JSON form (`libs/utils/kv-object.utils.ts`). Every reader in this module uses it. An unset key is read as `'{}'`. A missing or empty `storageType` means local, as the onboarding screen says: `StorageService.initialize` reads the key when the caller passes no type or an empty one, and uses `local` when the key names none; `StorageController.getConfiguredStorageType`, which the controller's local-only decisions use (the tree-move lock, the local artifact routes), reads a missing or empty type as `local` too, and boot saves `{"storageType":"local"}` (`getStorageConfig` in `tokens_manager/services/cm.service.ts`). A value that is not JSON is not "unset": it throws, so a broken setting never sends files to the local disk. Pinned by `storage.service.test.ts` ("picks local storage when no storage type is saved") and `storage.controller.move-local.test.ts` ("treats an empty saved storage type as local storage").

**The local mount folder is resolved in one place on each side, and both sides agree.**
`localMountPath` (`providers/local-storage.provider.ts`) gives `<PIPESHUB_LOCAL_STORAGE_DIR>/<mountName>` when that variable is set (the Helm chart sets it to a folder on the data volume, because HOME there is an emptyDir) and the folder under the home directory otherwise. The query service's storage search reads the same files through `_resolve_mount_root` (`backend/python/app/agents/actions/storage_search/storage_search.py`). The folder is stripped of ASCII whitespace only (`" \t\n\r\v\f"`: JavaScript's `trim()` and Python's `strip()` disagree on the rest), a mount name that is not one folder name (`isValidLocalMountName` in `utils/local-mount-name.ts`, `_is_valid_mount_name` in Python: at most 255 bytes in UTF-8, the most a filesystem holds in one name; no `/`, `\` or `:`, no control characters or lone surrogates; not starting with a space and not ending with a space or a dot, which Windows drops, so `.. .` would be `..`; a name already stored is held to that last rule only where it opens on Windows) is refused, and so is a relative folder, on both sides. The same rule refuses a bad name when the storage settings are saved (`localConfigSchema`) and when the local provider starts. Change both together: one table of cases, `tests/modules/storage/providers/local-mount-path.cases.json`, is read by `local-mount-path.test.ts` and by the Python `test_storage_search_mount_root.py`.
- **A GCS upload carries `ifGenerationMatch`** (`writeGcsObject`). It reads the generation first and retries temporary errors itself, because the SDK does not retry a streamed upload. A 412 after a lost answer counts as done only when the object holds the bytes sent; never re-read the generation and overwrite after an attempt that may have landed.
- **A GCS object's ETag is not always its MD5** (`etagOf` in `providers/gcs.provider.ts`). Under a customer-managed key (`kmsKeyName`) or for a composite object, ask a signed GET for it; every place that compares ETags goes through `etagOf`.

**A signed upload writes one temporary key; only a checked copy is kept.**
`/internal/ingest-uploads/{sign,complete,delete}` (`ingest-uploads.routes.ts`) take the organisation from the service token; their bodies are strict and name no org and no key. `sign` gives one PUT link, for 15 minutes, to `{org}/PipesHub/ingest/{connectorId}/{uploadId}/pending`. `complete` copies it to `…/{copyId}/content` (a key no link was made for), reads the copy through and compares its size, SHA-256 and first bytes (`fitsType`) with what was declared, and only then saves it in a document row. The hash is always taken from our copy, never from what the store says of the upload; the extra read is the price of that. S3 also signs the length and hash into the link; Azure signs neither. These files have no `connectorId` tag and are outside every clean-up job's paths: whoever asked for an upload calls `delete`, and calls it again after the link's time, because a link still works until then. `delete` removes a copy's row before its file, so that a copy still being made finds no row and removes itself. A provider serves this with `statUpload`, `inspectUpload`, `promoteUpload` and `removeUpload`; Azure's also removes snapshots and breaks a lease, so that the blob goes whatever state it is in. Pinned by `storage.ingest-uploads.http.test.ts` and "signed uploads" in `tests/stores/storage-adapters.itest.ts`.

**The local upload link is the one storage route without a service token.**
`PUT /ingest-uploads/local` takes its organisation from the `x-upload-token` header, signed with a key of its own (`uploadLinkKey`), so it passes as no other token and no other token passes as it. The token is a header, never part of the URL. The bytes must be `application/octet-stream`, which no body parser reads. `writeUpload` streams them and follows no symlink below the mount, not even one that stays inside it: that could carry a write into another organisation's folder. The link's address is `resolveFrontendPublicUrl` of `frontend.publicEndpoint`, never the request's `Host`. It takes one send at a time per temporary key and a few per organisation and per process (429 with `Retry-After`; the counts are per replica), and nothing when the disk would drop below the floor with everything still arriving. The global rate limiter counts a send with a token that verifies for its upload, not for the client's address. A send is also bound by the server's request timeout, which is shorter than the link's life.

**An S3-compatible store is tested before it is given upload links.**
Once per process, endpoint and bucket, `sign` writes two objects of its own and checks that the store does not act on a header the signature does not cover. A store that does, or cannot be tested just now, gets no link (503); the second kind is asked again shortly. After updating a store, restart the storage service.

**Upload links may name another S3 address than the one storage uses.**
`PIPESHUB_STORAGE_S3_PUBLIC_ENDPOINT`, when set, is used only to sign the upload links clients are given (the host is part of the signature; a service that sends a file itself asks `sign` with `forServer`): for a store clients reach under another name. Use https; http is accepted with a warning, and anything else signs no link. Without it the storage endpoint is signed, with a warning when that is loopback or a one-word host.

## Decisions
- **Several replicas on one shared volume stay a warning** (`PIPESHUB_LOCAL_STORAGE_SHARED`, set by the Helm chart on a ReadWriteMany volume). Saving Local storage is allowed (`localStorageSaveRefusal`), and every replica sees the same files, but the per-org lock around folder moves and purges (`withLocalStorageLock` in the storage controller) covers the API processes of one container (`aloneAmongProcesses`) and no other replica, so `localStorageReplicaProblem` keeps warning, in the start-up log and the health report, that two replicas moving or deleting folders at once can leave records pointing at missing files. Rejected: reusing `LeaderLease` (`libs/repositories/agent-harness/leader-lease`): it is a try-lock with an expiry and no fencing, so a move that outlives its lease races anyway, it would need a renewal loop and a wait queue around every move, and on PostgreSQL its table belongs to the harness migrations that may not have run. The long-term answer for several replicas is S3 or Azure Blob storage. Pinned by `replicas.shared-volume.test.ts`.


- **Folder names keep a trailing space; moves find it from the rows** (#7315). A name cut at 100 characters can end in a space, and the document store keeps `documentPath` trimmed, so the folder on disk is not at the stored path. Rejected: trimming the segment, which would move existing folders and leave old names in search scopes and folder moves. Instead the writer compares paths trimmed, and `moveTreeLocal`, when the stored path holds nothing, renames the folder every row's own `local.localPath` names (the stored path plus trailing whitespace). It answers 409 and moves nothing when the rows disagree or one has no file URL. Pinned by `storage.controller.move-local.test.ts` ("a folder whose name ends in a space").

- **A storage failure is one line whose cause names the vendor's status and code** (#6376). Storage code used to log the vendor's text and then throw a 503 with no cause, so one failure was up to three lines and a misconfigured bucket read like a throttle. Rejected: logging the vendor error at the failure site.
- **Vendor text lives outside the error's metadata** (#6390). Kept in `metadata.originalError`, it reached the log and, in development, the answer. The local provider also wraps a raw `fs` failure of `openObject` and `listObjects`, so an absolute path never reaches a line.

## Changing this code

### Adding a provider
- Implement `StorageServiceInterface` in `providers/<name>.provider.ts`; wrap every vendor error with `vendorFailure`.
- Add the vendor to `StorageVendor`, `storageTypes` (`configuration_manager/constants/constants.ts`), `isValidStorageVendor`, `getStorageVendor`, and the `switch` in `StorageService.initializeStorageAdapter`, with its config type in `config/storage.config.ts`.
- Saving its settings: a case in `createStorageConfig` (`configuration_manager/controller/cm_controller.ts`) and its schema in `configuration_manager/validator/validators.ts`.
- Its URL field on the document: the `Document` type, `DocumentPatch`, both document repositories (`mongo.ts`, `pg.ts`) and a PostgreSQL migration under `backend/db/` (root AGENTS.md).
- Search `storage.controller.ts` and `storage.upload.service.ts` for `StorageVendor.` branches (direct upload, URL fields, local-only paths) and decide each one.
- Add a backend to `tests/stores/storage-adapters.itest.ts` and `.github/workflows/storage-backends.yml` if an emulator exists.

### Adding a provider method
- Required if every provider can serve it; otherwise optional, with the delegating method in `StorageServiceAdapter` and a test for the rejection.

### Adding or changing a route
- Pass vendor failures through `storageUnavailable` (writes, removals, checks) or let the provider's `StorageError` through (reads). Keep the OpenAPI file in sync.

### Removing
- Removing a vendor also removes its URL field handling and leaves existing rows readable.

## Tests

From `backend/nodejs/apps`:

```bash
npx cross-env TS_NODE_PROJECT=tsconfig.test.json mocha --grep 'Storage routes log each failure once'
npx cross-env TS_NODE_PROJECT=tsconfig.test.json mocha --grep 'vendorFailure|storageCause|provider wraps keep the vendor status and code'
npx cross-env TS_NODE_PROJECT=tsconfig.test.json mocha --grep 'AmazonS3Adapter|AzureBlobStorageAdapter|LocalStorageAdapter'
npx cross-env TS_NODE_PROJECT=tsconfig.test.json mocha --grep 'withWriteWindow'
```

- `tests/modules/storage/storage.logging-once.test.ts`: status, level and cause of each failure; no vendor text, path or URL on any line.
- `tests/modules/storage/providers/`: each provider with its SDK stubbed.
- Real servers: `tests/stores/storage-adapters.itest.ts` runs one backend per process (`STORAGE_IT_BACKEND=s3` with MinIO, or `azure` with Azurite); `.github/workflows/storage-backends.yml` shows the environment it needs. Google Cloud Storage has no run there yet.

## Keeping this file true

When a rule, decision, helper, file or checklist here changes, update this file in the same PR. If what storage logs changes, update docs/logging.md "Storage (Node)" too. Cite files and symbols, not line numbers.

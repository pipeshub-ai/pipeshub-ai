# Configuration manager — agent guide

This module serves the org's settings under `/api/v1/configurationManager`: sign-in methods, SMTP, file storage, AI models, web search, Slack bots, public URLs, platform flags and connector OAuth apps, all kept in the key-value store. Read this before you add or change a settings route, change how a setting is stored, or touch the audit line a save writes.

Rules shared by every Node module are in [../AGENTS.md](../AGENTS.md); repo-wide rules are in the root [AGENTS.md](../../../../../../AGENTS.md). Errors and the error middleware are in [libs/AGENTS.md](../../libs/AGENTS.md) and [libs/middlewares/AGENTS.md](../../libs/middlewares/AGENTS.md). What these routes log is in [docs/logging.md](../../../../../../docs/logging.md), sections ["Configuration manager (Node)"](../../../../../../docs/logging.md#configuration-manager-node) and ["Configuration audit events (Node)"](../../../../../../docs/logging.md#configuration-audit-events-node).

## How it fits

```mermaid
flowchart LR
  Admin["Admin request<br/>userAdminCheck"] --> R["cm_routes.ts"]
  Svc["Service request<br/>/internal/, scoped token"] --> R
  R -->|"saves"| AS["adminStore<br/>auditedConfigStore(serviceStore)"]
  R -->|"reads, /internal/ writes"| SS["serviceStore<br/>KeyValueStoreService"]
  AS -->|"write accepted"| Audit["config.&lt;section&gt;.&lt;action&gt;<br/>audit logger"]
  AS --> KV[("Key-value store")]
  SS --> KV
  R --> Ev["Event producers<br/>kafka_events.service.ts"]
```

- `createConfigurationManagerRouter` builds two views of one store. `serviceStore` is the plain `KeyValueStoreService`. `adminStore` is the same store wrapped by `auditedConfigStore`, so each `set`, `delete` or successful `compareAndSet` writes one audit line after the store accepted it.
- Handlers are factories that take the store they write through (`createSmtpConfig(adminStore, ...)`, `setAtlassianOauthConfig(serviceStore)` on the `/internal/` twin). The route picks the store; the handler does not know which it got.
- Other modules write the same audit event family with `auditSettingsChange` after a proxied save; that rule is in the parent guide.

## Files

| File | What it does |
| --- | --- |
| `routes/cm_routes.ts` | Every `/configurationManager` route, the `serviceStore` / `adminStore` split, auth and validation per route |
| `controller/cm_controller.ts` | The handlers: storage, SMTP, sign-in, platform, Slack bots, web search, AI models, public URLs |
| `utils/config-audit.ts` | `configSection`, `auditedConfigStore`, `auditConfigChange`, `auditSettingsChange` |
| `utils/maskConfigSecrets.ts` | `CONFIG_SECRET_PLACEHOLDER`, the `mask*Config` helpers, `restoreSecretPlaceholders` |
| `utils/storageSettings.ts` | `decodeStoredStorageSettings`, `storageSettingsForAdmin` (the admin's read of the storage settings), `azureSettingsForService` (the storage service's read), `restoreStorageSecretPlaceholders` |
| `utils/secretReveal.ts` | `canRevealSecrets`: the admin's `?reveal=true`, refused for an OAuth-app token |
| `services/aiModelsConfig.repository.ts` | `AiModelsConfigRepository`: `read`, `readWithDigest`, `mutate` and `mutateIfDigest` of the AI models document |
| `paths/paths.ts` | `configPaths`, the store key of each setting |
| `services/kafka_events.service.ts` | `SyncEventProducer`, `EntitiesEventProducer`, `AiConfigEventProducer` |
| `services/migration.service.ts`, `services/migrations/` | Boot-time migrations of stored settings |
| `validator/validators.ts` | The zod schemas the routes validate with |

## Rules

**An admin route that saves a setting is given `adminStore`, never `serviceStore`.**
The audit line comes from the store wrapper, so a handler built with `serviceStore` saves silently. `serviceStore` is for reads and for `/internal/` routes, where a service saves what it owns; the comments next to both in `cm_routes.ts` say so. Pinned by `config-audit.test.ts` ("covers the 38 admin write routes", which lists each route with its exact events, and "what is not audited" for the internal writes).

**A save writes no INFO line of its own.**
The audit line is the record of the change. The HTTP test asserts that a save produces only the audit line and the access line at INFO or above.

**A new store key gets a section.**
`configSection` maps a key to its section by prefix; a key no entry matches is audited as `config.other.*`. Add the prefix to `SECTIONS` in `utils/config-audit.ts`, a case to the `configSection` table in `config-audit.test.ts`, and the row to the section table in docs/logging.md.

**A setting saved through another store writes its own line.**
The MCP access policy is saved through `McpAccessPolicyStore`, not the wrapped store, so `putMcpAccessPolicy` in `modules/mcp/routes/mcp-access.routes.ts` calls `auditConfigChange(configPaths.mcpAccessPolicy, 'update')` after the write. Do the same for any other store, and only after the write succeeded.

**The audit line names the section, never the key, a field or a value.**
`auditSettingsChange` takes only `target` (shown when it is a PipesHub id) and `reason` (a snake_case code). Do not add fields to it.

**Never log a stored value, or text that quotes one.**
`JSON.parse`'s message quotes the start of the text it could not read. Attach a failed parse as the cause through `safeCause(error)` (`libs/errors/backend-error.ts`), which replaces it with `response was not valid JSON`, as `parseSlackBotStore` does. An AI model the health check refuses logs one WARNING `ai_model.health_check.failed` with `model_type`, `provider` and `status`, never the provider's text, which can quote the key. An S3 storage save the check refuses is answered 400 by `createStorageConfig` itself, with the error middleware's `code`, `message` and `requestId` but no `metadata` (in development the middleware's answer also carried `metadata.s3HealthCheck`), and `markRequestError(res, 'bad_request')`: its message quotes the vendor's text (the IAM user, the bucket, the object path) for the admin's dialog, and the error middleware would log it. Pinned by `cm.logging-once.test.ts` ("stored settings that do not parse", "AI model health checks", "an S3 storage save the check refuses") and `cm_controller.storedJsonParse.test.ts`.

**A list setting is rewritten with compare-and-set, never read then `set`.**
Slack bots, web search providers and the AI models document hold many entries in one key. Their writes use `compareAndSet` and retry when another write landed first; AI models go through `AiModelsConfigRepository.mutate` (or `mutateIfDigest`, which refuses when the document changed since the caller read it). A plain `set` after a read drops a concurrent change. A write that loses every attempt answers 409 through `CompareAndSetExhaustedError` (a `ConflictError` the error middleware logs at ERROR with `setting` and `attempts`, so a stuck store still alerts) with a sentence asking the reader to reload and save again (`SLACK_BOT_SETTINGS_CHANGED`, `SYSTEM_PROMPTS_CHANGED`, `WEB_SEARCH_SETTINGS_CHANGED`, and `AiModelsConfigConflictError` with `AI_MODELS_SETTINGS_CHANGED` for the AI models document), never a plain `Error`, which the error middleware turns into a 500. Slack bot settings that cannot be decrypted refuse the write (`SecretUnavailable`, 503 `CONFIG_UNREADABLE`) rather than starting from an empty list that would overwrite every bot. Pinned by `cm_controller.storedSettings.test.ts` ("retries after a concurrent write…", "refuses to add a bot instead of replacing every stored bot…") and `cm_controller.save-conflict.http.test.ts`.

**The AI models document is edited in place, never rebuilt from a request body.**
The document holds more than the model lists: the role assignments and the stored AI mode (`aiMode`, written only by `PUT /ai-mode`) live in it too. A writer that saved a document built from its own body would drop them, and a Private org would be read as cloud. So every writer, including the bulk `POST /aiModelsConfig`, changes only its keys inside `mutate`, and the repository has no whole-document replace. Pinned by `tests/modules/ai_mode/ai-mode-preserved.test.ts`.

**Secrets leave masked unless the admin asked to see them.**
Unless `HIDE_SECRET_CONFIG` is `false` (unset hides them), a read masks secret fields with `CONFIG_SECRET_PLACEHOLDER` unless `canRevealSecrets(req)`, which an OAuth-app token never passes. A save that gets the placeholder back keeps the stored value (`restoreSecretPlaceholders`) and refuses a placeholder with nothing to restore. Pinned by `cm_controller.authSecrets.test.ts`. Storage credentials (the S3 access key ID and secret access key, the Azure account key or connection string, the Google service account key) are never revealed, whatever `HIDE_SECRET_CONFIG` says, and `GET /storageConfig` is session-only like the save, because its answer names the bucket, account and container. Pinned by `cm_controller.test.ts` and `session-only-sensitive-writes.http.test.ts`.

**A kept storage credential stays with its identity and its destination.**
`restoreStorageSecretPlaceholders` keeps the S3 pair whole (or the secret for the same access key ID) only for the stored bucket and region, and the Azure key or connection string only for the stored account, endpoint suffix, protocol and container, and the Google key only for the stored bucket, so a kept credential is never run against a bucket, container or host the caller picks; a field added to the S3 save schema must join `S3_DESTINATION_FIELDS` (a test fails otherwise). A placeholder anywhere else is refused. A save that kept one writes with `swapStoredStorageSettings`, a compare-and-set against the value it read, never retried (409 `STORAGE_SETTINGS_CHANGED` when another save landed during the checks), and a failed S3 check with a kept pair answers the failed capabilities without the vendor's text, which names the principal the read masks. Azure and Google Cloud Storage saves are checked first (`checkAzureBlobAccess`, `checkGcsAccess`). Pinned by `cm_controller.test.ts` ("a secret sent back as the placeholder").

**A change never takes away the last way to sign in because of mail.**
A route that deletes the mail settings or turns mail off is wrapped in `afterSignInCheck` (`modules/auth/utils/signInChanges.ts`) with a check that refuses it (400 `sign_in_needs_mail`) when people can sign in now and could not without mail. The route says what it does: `DELETE` is always checked, the on/off route wraps its check in `whenTurningMailOff`; never let a check infer the change from fields its route does not validate. The check refuses nothing when sign-in already fails, so such an install stays repairable. The sign-in policy save runs under the same `oneSignInChangeAtATime`, which orders the two within one server process; between processes a turn also holds the organization admin lock (`underOrgAdminLock`). Every write of a sign-in change is preceded by `confirmSignInLock` (503, nothing stored, when the store has ended the lock). A store can still end it during the write: the change stands, an error line names it, and routers that use `reportsLostSignInLock` add `signInCheckAdvised: true` to the answer (a handler that answers inside its turn calls `lookAtSignInLock` first). Only the check and the store run under it: the policy save asks whether the caller is an admin before it takes the turn, and the mail handler calls `signInChangeStored` before anything that can hang. Which methods work is answered by `anyMethodWorks` / `everyStepPassable`: one method known to work settles it, whatever the order. Pinned by `tests/modules/auth/sign-in-lockout.http.test.ts`.

**Every route says who may call it.**
`/internal/` routes check a scoped service token first and never take a user session; every other route needs a signed-in user and `userAdminCheck`, except the routes in `MEMBER_ROUTES` and `PUBLIC_ROUTES` of `cm_routes.guards.test.ts`, which walks the real router.

**Read `/services/storage` and `/services/endpoints` with `parseKvObject`.**
Older writers stored these keys as a JSON string of JSON; `parseKvObject` (`libs/utils/kv-object.utils.ts`) reads both forms. Write them back with one `JSON.stringify`.

## Decisions

- **Audit at the store, not in each handler** (#6377). One wrapper covers the 37 admin write routes, and a new route that is given `adminStore` gets its line with no code. Rejected: a line in every handler, which a new route would forget. The wrapper is a `Proxy` whose other members are bound to the real store, so a reconnect never forks it.
- **A compare-and-set that did not write has no line** (#6377), so a retried write is one line.
- **Failures are logged once, by the error middleware** (#6353). Handlers used to log a failure and pass it on, with the provider's text and the stored settings in the line.
- **Unencrypted keys are one JSON layer, read in both forms** (#6363). A Python writer used to store `/services/endpoints` and `/services/storage` as a JSON string of JSON, which broke Node's start. Writes are now one layer, and Node reads both so values already stored keep working without a rewrite.

## Changing this code

### Adding a settings route
- Validate the body with a schema from `validator/validators.ts`, and guard it with `userAdminCheck` unless it belongs in `MEMBER_ROUTES` (then add it there with a reason).
- Pass `adminStore` to a handler that saves. Add the route and its events to `ADMIN_WRITES` in `config-audit.test.ts` and update the route count.
- For a new key: add it to `configPaths`, its section to `SECTIONS`, and the docs/logging.md row.
- Mask its secrets on read and restore placeholders on save, as the existing settings do.
- Keep `backend/nodejs/apps/src/modules/api-docs/pipeshub-openapi.yaml` in sync (root AGENTS.md).

### Adding an `/internal/` route
- Use `authMiddleware.scopedTokenValidator(...)` and `serviceStore`; add it to `INTERNAL_WRITES` ("what is not audited") in `config-audit.test.ts`.

### Editing a stored setting's shape
- Values already stored must still read: either read both shapes (as `parseKvObject` does) or add a boot-time migration in `services/migrations/` and run it from `MigrationService` (`migration.service.ts`), as `web_search_duckduckgo_default.migration.ts` is.

### Removing a route or setting
- Remove it from `ADMIN_WRITES` (and the count), its `SECTIONS` entry if nothing else saves under that prefix, its docs/logging.md row and its OpenAPI entry.

## Tests

From `backend/nodejs/apps`:

```bash
npx cross-env TS_NODE_PROJECT=tsconfig.test.json mocha --grep 'Configuration audit events'
npx cross-env TS_NODE_PROJECT=tsconfig.test.json mocha --grep 'Configuration manager routes log each failure once'
npx cross-env TS_NODE_PROJECT=tsconfig.test.json mocha --grep 'Configuration manager routes: who may call them'
npx cross-env TS_NODE_PROJECT=tsconfig.test.json mocha --grep 'Configuration manager stored settings'
```

- `tests/modules/configuration_manager/config-audit.test.ts`: the section map, the wrapper, every admin write route over HTTP, what is not audited.
- `tests/modules/configuration_manager/cm.logging-once.test.ts`: one failure line per request, no stored or provider text.
- `tests/modules/configuration_manager/routes/cm_routes.guards.test.ts`: who may call each route.
- `tests/modules/configuration_manager/controller/`: handlers, secrets, stored-settings races, unparseable values.

## Keeping this file true

When a rule, decision, helper, file or checklist here changes, update this file in the same PR. If the audit events change, update docs/logging.md "Configuration audit events (Node)" too. Cite files and symbols, not line numbers.

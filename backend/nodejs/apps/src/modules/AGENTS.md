# Node feature modules — agent guide

Each folder here is one feature of the Node API: its routes, controllers and services. Many of them do little more than check auth and pass the request on to a Python service. Read this before you add or change a route in any module, and read the module's own guide (table at the end) when it has one.

Repo-wide rules are in the root [AGENTS.md](../../../../../AGENTS.md). Errors and the HTTP client are in [libs/AGENTS.md](../libs/AGENTS.md); the error middleware, `guardPathParams`, `bindPathLogFields` and validation are in [libs/middlewares/AGENTS.md](../libs/middlewares/AGENTS.md). What a request logs is in [docs/logging.md](../../../../../docs/logging.md).

## How it fits

```mermaid
sequenceDiagram
  participant C as Client
  participant R as Router (guardPathParams, bind*LogFields)
  participant H as Controller
  participant P as Python service
  participant E as Error middleware
  C->>R: /api/v1/connectors/:connectorId/...
  R->>H: path params checked, ids bound to the log context
  H->>P: executeConnectorCommand (writes upstream.call.end)
  P-->>H: { statusCode, data }
  alt 2xx
    H-->>C: handleConnectorResponse answers with the data
    H->>H: audit line, if the route saves a setting
  else non-2xx or no answer
    H->>E: next(handleBackendError(...))
    E-->>C: one error answer, one http.request.error line
  end
```

These modules use the whole pattern (`executeConnectorCommand`, then `handleConnectorResponse`, failures through `handleBackendError` to `next`): `tokens_manager`, `knowledge_base`, `toolsets`, `mcp_servers`, `api_toolsets` and `local_repos`. `crawling_manager` reads the connector with `fetchConnectorInstanceSummary` (any 2xx with a connector is a success) and makes its access decision on what that returns. `artifacts`, `projects`, `enterprise_search` and `auth` call `executeConnectorCommand` and map failures with `handleBackendError` without the response helper.

## Files

| File | What it does |
| --- | --- |
| `tokens_manager/utils/connector.utils.ts` | The shared proxy helpers: `executeConnectorCommand`, `handleConnectorResponse`, `handleBackendError`, `bindConnectorLogFields`, `fetchConnectorInstanceSummary` (one connector read for an access or state check: crawling, toggle, resync), and the Local FS desktop refusals |
| `../libs/errors/backend-error.ts` | The real `handleBackendError`: maps a service's answer to an `HttpError` (a 4xx keeps the service's words, a 5xx gets `operation` in plain words) |
| `../libs/middlewares/safe-path-params.middleware.ts` | `guardPathParams` and `bindPathLogFields` |
| `../libs/commands/connector_service/connector.service.command.ts` | `ConnectorServiceCommand`, which `executeConnectorCommand` wraps |
| `configuration_manager/utils/config-audit.ts` | `auditSettingsChange`, the `config.<section>.<action>` audit line |

## Rules

**A proxied call is `executeConnectorCommand`, then `handleConnectorResponse`; a failure goes to `next`, never answered or logged at the call site.**
`handleConnectorResponse` throws `handleBackendError(...)` on a non-2xx and a `NotFoundError` on a 2xx whose body is missing or `null` (a 204 is answered 204, a JSON `false` or `0` is relayed), so the catch block only does `next(handleBackendError(error, operation))`. `handleBackendError` returns an error that is already mapped unchanged, so mapping twice is safe. The call's `upstream.call.end` and the error middleware's `http.request.error` are the request's lines; a `logger.error` in the catch would log the failure twice. See [docs/logging.md](../../../../../docs/logging.md) "Connector proxy (Node)", "Toolset and MCP server proxies (Node)" and "Knowledge base (Node)". Pinned by `tests/modules/tokens_manager/routes/connectors.routes.logging-once.test.ts`.

**The custom source push door (`custom_source/routes.ts`) is the exception to the rule above.** `app.ts` mounts it ahead of the body parsers with the same rate limiter, plug-in middleware and query-name guard as every other route, and its own `relay.ts` sends the body as it came, once, and passes `Retry-After`, `ETag` and `If-Match`, and `Location` of a success only (a redirect would name the service's own address). Its failures still go through `handleBackendError` and the error middleware. Do not mount those guards with a path prefix: they read `req.path`, which a prefix shortens. Pinned by `tests/modules/custom_source/door.test.ts`.

**A refusal on a request path throws an `HttpError` subclass, never a plain `Error`.**
The error middleware answers anything that is not a `BaseError` as a 500 with "Something went wrong on PipesHub's side", so a plain `Error` for a missing item, a bad value or a lost compare-and-set tells the reader our code broke. The exceptions are mapped in `libs/middlewares/error.middleware.ts`: a body-parser, malformed-path or multipart error is a 4xx, and a call to another PipesHub service that got no answer (connection refused or reset, host not found) is a 503, or 504 on a timeout, wherever it was thrown; so a 503 or 504 means the other service was unreachable, not that this code broke. Throw `NotFoundError`, `BadRequestError`, `ConflictError` or `ForbiddenError` with a sentence that says what failed and what to do, and no ids or internals; which one is "Which status a refusal gets" in [libs/AGENTS.md](../libs/AGENTS.md). A rule enforced below the controller (a schema hook, a repository check) throws the same class, as `serviceAccountAdminRoleError` in `user_management/constants/service-account.constants.ts` does. ESLint's `no-restricted-syntax` refuses `throw new Error` and `throw Error` in `controller/` and `controllers/` folders (`eslint.config.mjs`); a genuine server fault there is disabled on its line with the reason. Pinned by `tests/modules/configuration_manager/controller/cm_controller.save-conflict.http.test.ts` and `tests/modules/user_management/schema/service-account-rules.http-status.test.ts`.

**A route that answers its own error logs it itself.**
`next(err)` works after headers are out too: the error middleware logs the failure and closes the unfinished response (`closeStartedResponse`). Answer an error yourself only when the route needs a different answer, as the KB record stream (a stream `error` event after the handler returned) and the upload batch (`streamKbUpload` reports each failure as an event) do, and add the route to "Routes that answer their own errors (Node)" in [docs/logging.md](../../../../../docs/logging.md).

**An audit line goes on the line after `handleConnectorResponse(...)` returns, in the handler.**
`auditSettingsChange('connector', 'update', { target, reason })` in `tokens_manager/controllers/connector.controllers.ts` and `oauth.controllers.ts`, and the same call for `toolset`, `mcp_server` and `api_toolset` in the `toolsets`, `mcp_servers` and `api_toolsets` controllers (#6398), runs only when the helper did not throw, so only a 2xx Node read gets a line. Never write it from a `res.on('finish')` middleware: a client that leaves before the answer must still get its line. The events and reasons are in "Configuration audit events (Node)" in [docs/logging.md](../../../../../docs/logging.md). Pinned by `tests/modules/tokens_manager/routes/connectors.routes.settings-audit.test.ts` (including "a save whose client left before the service answered is still one audit line").

**Register `guardPathParams` first, then the log-field binding, before the routes.**
`guardPathParams` refuses a path param that would add a segment to the service URL; `bindPathLogFields` (or `bindConnectorLogFields`, its connector version) then puts only checked values on every line of the request. Both are `router.param` handlers, so they run in the order registered. Every param a handler pastes into a service URL is guarded. Examples: `tokens_manager/routes/connectors.routes.ts`, `knowledge_base/routes/kb.routes.ts`, `toolsets/routes/toolsets_routes.ts`, `mcp_servers/routes/mcp_servers.routes.ts`. `crawling_manager` binds `connector_id` with `bindLogContext` only after its access check ("Crawling jobs (Node)" in docs/logging.md).

**Keep `handleBackendError` in `connector.utils.ts` a function, not `export { … } from`.**
A re-export compiles to a getter, and the suites for `toolsets` and `mcp_servers` replace the property with `sinon.stub(connectorUtils, 'handleBackendError')`. The comment on the export says so.

**A Local FS desktop refusal is answered with `respondLocalFsDesktopRefusal`, not `handleBackendError`.**
Python refuses a Local FS sync with a 409 whose `detail` starts with a code (`DESKTOP_OFFLINE`, `DESKTOP_UNCLAIMED`, `DESKTOP_OWNED_BY_OTHER_DEVICE`). `handleBackendError` would turn it into a plain `ConflictError` the client cannot branch on, so `toggleConnectorInstance` checks `localFsRefusalFromBackend(response)` before `handleConnectorResponse` and answers the 409 with `code` and `details` itself. Node's own pre-check (`localFsSyncRefusal`, in the toggle and in `resyncConnectorRecords`) answers the same way. The helpers are pinned by `tests/modules/tokens_manager/utils/connector.utils.test.ts`; the settings-audit test pins that the refusal writes no audit line.

**Do not reshape a service's error answer in the module.**
`handleBackendError` already decides what the reader sees: a Python 4xx `detail` as written, a 5xx replaced by the operation in plain words. The one exception is a 401 or 403 to a call made with a credential Node minted: pass `{ credential: 'service' }` and it is a 502 with `serverFailureMessage`, the upstream status as its cause. That call's `upstream.call.end` still says `status=401 error_class=auth_expired`, because the transport cannot know whose credential it was. See [libs/AGENTS.md](../libs/AGENTS.md).

**A call that can run long sets its own timeout, with a comment saying why.**
`executeConnectorCommand` takes `{ timeoutMs, retries }`. `api_toolsets` sets `API_TOOLSETS_PROXY_TIMEOUT_MS` above the longest Python-side work, and `local_repos` sets `LOCAL_REPOS_PROXY_TIMEOUT_MS` for a batch of files.

## Decisions

- **Failures are logged once, by the error middleware** (#5516, #6268). Call sites used to log and then pass the error on, so one failure was two or three lines without the connector. Rejected: logging in each controller, which cannot know the error's class or the request's final status.
- **Audit lines are written by the handler, not by a response hook** (#6392). Rejected: a `res.on('finish')` middleware, which loses the line when the browser leaves before the answer and has to guess whether the service saved anything.
- **`handleBackendError` lives in `libs/errors/backend-error.ts` and is re-exported from `connector.utils.ts`.** Every module that calls a PipesHub service maps failures the same way; the re-export keeps existing imports and test stubs working.
- **Local FS refusals keep their code** (#3139). The desktop app needs to tell "offline", "never set up" and "owned by another device" apart.

**Every route is in the route inventory, and a middleware that serves a router of its own says so.**
`integration-tests/helper/node_routes.json` lists each route the API serves with its middleware chain; the admin-route suite reads admin-gated routes and "is this route served" from it. `scripts/route-inventory/generate.ts` builds it from the routers with stub containers, and the Node unit job runs it with `--check`. A function mounted with `use` that hands requests to a router it builds or switches must expose that router (`servingRouter` or `routerBuiltOnFirstUse` in `libs/http/serving-router.ts`), or the build fails; one that only refuses or passes on is marked with `servesNoRoute(handler, why)` from the same file. A plug-in fills a router it mounted in `ctx.onRoutes`, not `ctx.onStart`. Pinned by `tests/scripts/route-inventory.test.ts`.

## Changing this code

### Adding a proxied route
- Use `executeConnectorCommand` and `handleConnectorResponse` from `tokens_manager/utils/connector.utils.ts`; do not write another response helper. `handleConnectorResponse` answers a 204 with an empty 204 and treats another 2xx whose body is missing or `null` as not found.
- Catch with `next(handleBackendError(error, '<operation in plain words>'))`. No `logger.error` or `logger.warn` for a failure you pass on. A call that sends a token Node minted instead of the caller's bearer checks `statusCode` itself and throws `handleBackendError(response, '<operation>', { credential: 'service' })` on a non-2xx, before any `handleConnectorResponse`: that helper maps without the option, and the catch then passes its `BaseError` through unchanged, so the refusal would still answer 401 or 403.
- `encodeURIComponent` each path param in the service URL, add it to the router's `guardPathParams`, and bind its id with `bindPathLogFields` after the guard.
- If the route saves a setting, call `auditSettingsChange` after the success answer (`handleConnectorResponse`, or your own 204) and add the event to the table in "Configuration audit events (Node)".
- Keep `backend/nodejs/apps/src/modules/api-docs/pipeshub-openapi.yaml` in sync (root AGENTS.md).
- Regenerate the route inventory (`npm run routes:inventory` in `backend/nodejs/apps`) after adding, removing or re-guarding any route.

### Adding a module
- Add its routes, controller and tests under `tests/modules/<module>/`. Follow the rules above for any call to a Python service.
- A guide of its own only when it passes the test in the root guide's "Writing and keeping a guide", and only after the user agrees: `<module>/AGENTS.md` with a `CLAUDE.md` holding `@AGENTS.md`, added to the table below.

### Removing a route
- Remove its `guardPathParams` and binding entries if no other route uses the param, its OpenAPI entry, and any audit row in docs/logging.md.

## Tests

From `backend/nodejs/apps`:

```bash
npm test
npx cross-env TS_NODE_PROJECT=tsconfig.test.json mocha --grep 'Connector routes: a request is logged once'
npx cross-env TS_NODE_PROJECT=tsconfig.test.json mocha --grep 'Connector settings saved by the connector service'
```

- `tests/modules/tokens_manager/routes/connectors.routes.logging-once.test.ts`: one failure line, `connector_id` on every line, nothing from the controller.
- `tests/modules/tokens_manager/routes/connectors.routes.settings-audit.test.ts`: one audit line per 2xx save, none for a non-2xx, a timeout or a Local FS refusal.
- `tests/modules/tokens_manager/routes/toolsets.routes.settings-audit.test.ts`: the same for toolset, MCP server and API toolset saves.
- `tests/modules/tokens_manager/utils/connector.utils.test.ts`: `handleBackendError` mapping, `handleConnectorResponse`, `fetchConnectorInstanceSummary`, the Local FS refusal helpers.
- `tests/modules/{toolsets,mcp_servers,api_toolsets,local_repos,crawling_manager}/`: each proxy's controller and routes.

## Module guides

| Guide | Covers |
| --- | --- |
| [user_management/AGENTS.md](./user_management/AGENTS.md) | Users, groups, teams, org settings: the admin invariants and the user audit lines |
| [configuration_manager/AGENTS.md](./configuration_manager/AGENTS.md) | Org settings in the key-value store: `adminStore` vs `serviceStore`, the `config.<section>.<action>` audit line, secrets and stored values |
| [storage/AGENTS.md](./storage/AGENTS.md) | File storage and its providers (local, S3, Azure Blob, Google Cloud Storage): vendor failures, 503 vs 500, adding a provider |
| [dashboards/AGENTS.md](./dashboards/AGENTS.md) | Saved dashboards: who may read and write them, the switch, the query service's tile routes, what no log line may say |
| [oauth_provider/AGENTS.md](./oauth_provider/AGENTS.md) | The OAuth 2.0 server, apps and personal access tokens: RFC 6749 answers, refusal vs our failure, success lines |

## Keeping this file true

When a rule, decision, helper name, file or checklist here changes, update this file in the same PR, and add a row to the table above when a module gets its own guide. Cite files and symbols, not line numbers.

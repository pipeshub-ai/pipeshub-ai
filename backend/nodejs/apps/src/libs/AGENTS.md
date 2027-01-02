# Node libs: errors and upstream calls — agent guide

This guide covers `libs/errors/` (what a failed request tells the caller, and how a Python service's error becomes a Node answer) and `libs/http/` (how Node calls the other PipesHub services, and which calls are retried). Read it before you add an error class, map a failed call, add a call to another service, or change retries.

Repo-wide rules are in the root [AGENTS.md](../../../../../AGENTS.md); its "Logging and errors" section already says that a Python 4xx `detail` reaches the user. The middlewares that answer and log a failed request have their own guide: [middlewares/AGENTS.md](./middlewares/AGENTS.md). The logging contract is [docs/logging.md](../../../../../docs/logging.md); for calls, read its ["Upstream calls (Node)"](../../../../../docs/logging.md#upstream-calls-node) section.

## How it fits

```mermaid
flowchart LR
  Ctrl["Controller"] --> Cmd["Service command<br/>libs/commands, fetchWithRetry"]
  Ctrl --> Ax["Default axios instance<br/>RETRY_POLICY, reads only"]
  Cmd --> UF["upstreamFetch<br/>checkUpstreamUrl, upstream.call.end"]
  Ax --> Ad["installUpstreamLogging adapter<br/>upstream.call.end, request id"]
  UF --> Py["Python service"]
  Ad --> Py
  Ad --> Ext["Third party"]
  Ctrl -->|"catch: next(handleBackendError(e, operation))"| EM["Error middleware"]
```

- `index.ts` instruments the default axios instance (`installUpstreamLogging(axios)`) and installs its retries (`axiosRetry(axios, RETRY_POLICY)`). The knowledge base's own axios instance is instrumented in `modules/knowledge_base/utils/utils.ts`.
- `registerAppUpstreams` (`modules/tokens_manager/config/config.ts`) registers the service base URLs from config with `addUpstreams`. Only those bases can be reached through `upstreamFetch`.
- A controller that catches a failed call passes `handleBackendError(error, operation)` to `next`. The error middleware then logs it once and answers (see the middlewares guide).

## Files

| File | What it does |
| --- | --- |
| `errors/base.error.ts` | `BaseError` (code, message, status, metadata), `withCause` and `withLogMessage` |
| `errors/http.errors.ts` | `HttpError` and one class per status (`BadRequestError`, `InternalServerError`, `ServiceUnavailableError`, …) |
| `errors/backend-error.ts` | `handleBackendError`, `unansweredCallError`, `unansweredKind`, `safeCause` |
| `errors/reader-friendly.ts` | `markClientSafe`, `isClientSafeError`, `READER_WRITTEN_MESSAGES`, `READER_WRITTEN_FILE_MESSAGES`, `isReaderWritten`, `serverFailureMessage`, `keepDeliberateWording` |
| `errors/*.errors.ts` (Kafka, Redis, etcd, database, storage, …) | Infrastructure errors: `BaseError`s, not `HttpError`s, so the error middleware replaces their text on a 5xx |
| `http/upstream-call.ts` | `upstreamFetch`, `checkUpstreamUrl`, `installUpstreamLogging`, `upstreamTarget`, the `upstream.call.end` line |
| `http/retry-policy.ts` | `RETRY_POLICY` for the default axios instance, and `isSafeMethod`, the methods a service command resends |
| `commands/command.interface.ts` | `BaseCommand`: `buildUrl` (checks the URL), `sanitizeHeaders` (adds the request id), `fetchWithRetry` |
| `utils/error-class.ts` | `classifyError`, `levelFor`: the class and level of a failure |

## Rules

**Map a failed call to another PipesHub service with `handleBackendError(error, operation)`.** It reads every shape the service commands and axios return. A `BaseError` passes through unchanged, so mapping twice is safe. It logs nothing: the call's `upstream.call.end` and the error middleware's `http.request.error` report the failure. Tested in `backend-error.test.ts`.

**A 4xx keeps the service's words; a 5xx gets ours.** For the 4xx statuses `errorForStatus` names (400, 401, 403, 404, 409 and 422 among them) the message is the body's `detail`, `reason`, `message` or `msg`, or, from another Node service, its `error.message` (the error middleware's body). A FastAPI validation array is joined into one sentence (`detailText`), never shown as `[object Object]`: each entry's `msg`, with the field's label in front when the sentence does not name it (`Email: Field required`), and its fields go to `error.fieldErrors` (`metadata.fieldErrors`). When the body also carries a top-level `message` (the query service's `{message, detail}`), that summary is the message. An object `detail` without a code is read for its `message`, then a string `error`, never stringified to JSON; its other fields (`currentUpdatedAt`, `usedByAgents`, `blockers`) go to `metadata.relayedDetails`, which the error middleware sends as `error.details` on a 4xx. 429, 503 and 504 keep their status so the caller retries (`transientError`). A 502 whose body carries a typed refusal (`reasonCode` or `code`) stays a 502 `BadGatewayError` with that code, so the reader can tell which dependency refused; its message is still `serverFailureMessage(operation)`. A 502 or 504 the connector service marks with `X-Source-Outage: 1` keeps its words: the connected app failed (Confluence answered 503), and the connector's sentence names it and says what to do. Any other 5xx becomes a 502 `BadGatewayError` (a 501 stays 501) with `serverFailureMessage(operation)`, carrying `{ status }` as its cause so the log classes it `upstream_5xx`, not `internal`. The upstream's own 5xx text stays in that service's log, under the same request id. Because the 4xx words reach the user, the Python side must keep them client-safe (root guide).

**A 401 or 403 to a call made with a credential Node minted is our 502, not the caller's refusal.** A call that sends a token Node signed (a scoped service token such as `scopedStorageServiceJwtGenerator` or `entityUserWriteJwtGenerator`), not the caller's own bearer, maps its answer with `handleBackendError(error, operation, { credential: 'service' })`. A 401 or 403 is then a 502 with `serverFailureMessage(operation)`, no `reasonCode`, and `{ status }` as its cause, which `classifyError` classes `misconfigured` (ERROR): a rotated secret or a missing scope is our configuration. Every other status maps as without the option. Relayed as it came, the browser would refresh its session or say it lacks permission. Tested in `backend-error.test.ts` ("a refusal of a credential Node minted") and `service-credential.http.test.ts`.

**Write `operation` as the end of "PipesHub tried to …".** For example `'create the organisation'`. `serverFailureMessage` builds the sentence and lowercases a leading capital.

**429, 503 and 504 are transient and keep `Retry-After`.** `transientError` keeps a 429's own words. A 503 or 504 keeps the service's words only when `isReaderWritten` matches them, or when the connector service marked a 504 with `X-Source-Outage` (above); otherwise the reader gets a fixed sentence and a retry hint. The `retry-after` header travels as `metadata.retryAfter`, and the error middleware sends it on.

**A call that got no answer is 503, or 504 on a timeout.** `unansweredKind` is the one definition of "unreachable" (fetch's `fetch failed`, a network code in the cause, an answer cut before its end (`isAnswerCutShort`: undici's `HTTPParserError` "Invalid EOF state", which may have no code), axios with a request and no response, a `TimeoutError`). Both `unansweredCallError` and `classifyError` use it. The error middleware applies `unansweredCallError` to any error that is not a `BaseError`, so a thrown fetch failure anywhere answers 503 with `SERVICE_UNAVAILABLE_MESSAGE`. A body whose detail is the string `ECONNREFUSED` is also a 503. Tested in `backend-error.test.ts` ("when the service cannot be reached", "unansweredCallError").

**Never put the HTTP client's or a caught error's text in front of a reader.** `handleBackendError` ignores the error's own message when it says "status code" (axios's `Request failed with status code 503`). A cause with no status goes through `safeCause`, which turns a `SyntaxError` into `response was not valid JSON` because `JSON.parse`'s message quotes the body.

**Never build an `HttpError` from caught or upstream text.** The error middleware shows any `HttpError` message as written, 5xx included. Use `serverFailureMessage(operation)` for a failure, `markClientSafe` on an error whose sentence you wrote, and `keepDeliberateWording` for a guard clause's `HttpError` caught by the same `catch` that handles an outage. `no-caught-text-in-5xx.test.ts` walks `src/` and fails on an `InternalServerError` built from `error.message`, `String(error)` or a response's data.

**A service's 5xx sentence is shown only from the allowlist, or when the connector service marks it with `X-Source-Outage`.** Python sets the mark only for a `ReaderWrittenInitError`: a text written there that quotes neither the app's answer nor the network. To let one through, add the exact text to `READER_WRITTEN_MESSAGES` with a comment naming the file and constant it comes from, and a case in `backend-error-reaches-client.test.ts`. Matching is exact after whitespace is collapsed; a sentence that only looks readable is not enough.

**A sentence about the reader's own file goes in the second list.** `isReaderWritten` has two paths: an exact entry of `READER_WRITTEN_MESSAGES`, or, for a 503 that starts with the name of the file the reader uploaded, a tail in `READER_WRITTEN_FILE_MESSAGES`. The tail path accepts `<file name> <tail>` with a non-empty name of at most 512 characters and nothing else, so only the name varies. Add a tail there with a comment naming the Python function that builds the sentence, and keep that function returning `f"{file_name} " + tail`. `backend/python/tests/unit/services/chat_attachments/test_reader_written_tails.py` builds each of those sentences in Python and fails when its tail and the list here differ, in either direction.

**Which status a refusal gets.** Pick the class by what is wrong with the request, judged by RFC 9110:

| The request … | Answer |
| --- | --- |
| conflicts with the target's current state: it is already in the state asked for, or clashes with another object (a duplicate, an app already linked, a file on another storage vendor, a run still going) | 409 `ConflictError`, same sentence |
| names a target that does not exist, or one the caller may not know exists | 404 `NotFoundError` |
| reaches a feature whose routes disappear while it is off (the agent-harness namespace, publications) | 404 with its `*_DISABLED` code |
| is refused by a rule about this caller on something they can see (a policy, an owner's choice, a token scope) | 403 `ForbiddenError` |
| needs something an admin must set up or turn on first (the org's email) | 400 `BadRequestError` with a `reasonCode` |
| is malformed, or asks for what can never succeed (activating a revoked OAuth app) | 400 `BadRequestError` |
| failed because our own store or queue failed | 5xx, never a 4xx: a crawling run that could not be cleared stays 500, while one still running is 409 |

Older duplicate refusals in `user_management` (an email already in use, an invite already accepted) still answer 400; do not copy them. Pinned by `tests/modules/enterprise_search/controller/archive-state-conflict.test.ts` and `tests/modules/crawling_manager/routes/cm_routes.http.test.ts`.

**Attach a cause with `withCause`, not by building a message.** It adds a non-enumerable `cause`, so the log line shows why and the response body never carries it. An existing cause is kept.

**A message that names people gets a log sentence with `withLogMessage`.** A 4xx whose sentence must name people, a project or a file for the reader keeps it as its message and calls `withLogMessage(error, text)` with fixed text; the logger prints that text instead (docs/logging.md, "Personal data"). Tested in `logger.module-loggers.test.ts` ("error serialisation") and `error.middleware.test.ts` ("log level").

**Calls to PipesHub services go through a service command or `upstreamFetch`; third parties use axios or an SDK.** `checkUpstreamUrl` refuses anything that is not an `http:`/`https:` URL without credentials under a registered base, by whole path segments and after decoding, so `..%2F` cannot climb out. A redirect is followed only to a URL that passes the same check. A refused URL is never sent, writes no `upstream.call.end`, answers 500 with `serverFailureMessage('reach one of its services')`, and is not retried (`isUpstreamRefusal`). Which check refused is the error's `cause` (`{ reason }`), so it is in the `http.request.error` line and never in the body. Never send a third-party URL through `upstreamFetch`. Tested in `upstream-call.test.ts` ("upstreamFetch sends only to a registered PipesHub service", "follows a redirect only to a registered service") and `upstream-refusal.reaches-client.test.ts`.

**The request id goes to PipesHub services only.** A command adds it in `sanitizeHeaders` (`injectRequestHeaders`). A direct `upstreamFetch` call adds `injectRequestHeaders` to its own headers; `upstreamFetch` does not. The axios adapter sets it only when `upstreamTarget(url).internal` is true, replacing any `x-request-id` copied from the client.

**Each attempt writes one `upstream.call.end`; do not log the call again.** Success is DEBUG, a failure is at its class's level, and nothing in the line carries the URL, headers, body or error text. The fields and levels are in docs/logging.md, ["Upstream calls (Node)"](../../../../../docs/logging.md#upstream-calls-node).

**The default axios instance retries reads only.** `RETRY_POLICY` retries GET, HEAD and OPTIONS (`isSafeRequestError`) up to 3 times with exponential backoff. It never retries a write, a call we cancelled, a timeout, or a 4xx other than a 429; a 429 is retried only when its `Retry-After` is 5 seconds or less. A replayed PUT writes a second revision and a replayed DELETE answers 404 for a delete that worked. `index.ts` is the only file allowed to install retries; `retry-policy.test.ts` fails when any other file under `src/` imports axios-retry's default export.

**A service command resends a read, and a write only when its connection was refused.** `fetch` throws only when no answer came, and a write may already be applied by then. So `fetchWithRetry` resends an attempt that threw only when the command's `method` is GET, HEAD or OPTIONS (`isSafeMethod`, the list `RETRY_POLICY` uses), or when the connection was refused (`ECONNREFUSED`: nothing was sent). A write whose connection dropped is sent once, and its error reaches the caller. A command class's own `shouldRetry` predicate can only narrow this: `ConnectorServiceCommand` skips timeouts, and `AIServiceCommand.executeStream` retries only a refused connection. A caller cannot set one. It stops on an abort and on a URL `checkUpstreamUrl` refuses. Tested in `command.write-retry.test.ts` and `command.interface.test.ts` ("which methods are resent").

## Decisions

- **An unreachable service answers 503, not 500** (#4949). A 500 told the reader and the log that our code broke when a service was down.
- **5xx wording is an allowlist, not a filter.** Earlier code guessed from a message's shape whether it was readable. `connector-service connection refused at 10.0.0.4` reads like a sentence and still names our topology, so only text we wrote, listed in `READER_WRITTEN_MESSAGES` or marked by the connector service (`X-Source-Outage`) is shown.
- **A mapped 5xx carries `{ status }` as its cause** (#5630), so an upstream 500 is `upstream_5xx` at WARNING on the request's lines, not an ERROR blamed on Node.
- **One `upstream.call.end` per attempt, written by the transport** (#5630), so no call site logs its calls and a retry is visible as a new line.
- **Service calls go only to registered bases** (#6192). `upstreamFetch` used to pass any URL to `fetch`, and `buildUrl` checked only the scheme and credentials. One check (`checkUpstreamUrl`) now covers commands and raw callers, and a command is refused before its retry loop instead of being retried.
- **A refusal's reason is logged, not sent** (#7098). The 500 carried `Blocked request: …`, our own check's wording, because the error middleware shows any `HttpError` message as written. Rejected: replacing the text in the error middleware (it couples the middleware to the HTTP client, and every other reader of the message still gets the reason) and a non-`HttpError` class (the reason would still be the message, and the code would change).
- **A refused minted credential is a 502, marked at the call site.** Only the call site knows which credential it sent, so it passes `{ credential: 'service' }`. Rejected: marking the command or the token (the mapper never sees either), guessing from the answer's text, and making every 401/403 a 502 unless marked (about 190 calls send the caller's own bearer, and a missed one would hide a real expired session).
- **The default instance retries reads only** (#6290). Retrying every method resent writes the upstream had already applied.
- **Service commands resend reads, and writes only when the connection was refused** (#7058). `fetchWithRetry` retried every method, so a write whose answer was lost was applied again. A refused connection is still retried, because nothing was sent.

## Changing this code

### Adding a call to a PipesHub service

- [ ] Use the service's command, or `upstreamFetch` with `injectRequestHeaders` on the headers.
- [ ] The service's base URL is registered in `registerAppUpstreams`.
- [ ] Path params pasted into the URL are guarded (middlewares guide).
- [ ] On failure, `next(handleBackendError(error, '<what PipesHub tried to do>'))`, with no log line of your own.
- [ ] A call that sends a token Node minted, not the caller's bearer, passes `{ credential: 'service' }` to the first `handleBackendError` that sees its non-2xx answer (not `handleConnectorResponse`, which maps without it; a mapped error passes through unchanged).
- [ ] Check the returned `statusCode` before you answer success: `execute()` resolves on a non-2xx, it does not throw. In `modules/` that is `handleConnectorResponse`; elsewhere throw `handleBackendError(...)` on a non-2xx.
- [ ] A write is never resent after a dropped connection, only after a refused one. A write that must not be resent even then passes `retries: 1` (`ConnectorServiceCommand`, or `executeConnectorCommand(..., { retries: 1 })`). A read gets up to three attempts by default; `execute()` does not retry its timeout.
- [ ] On `AIServiceCommand` the same write passes `maxAttempts: 1`; it has no `retries`. Its default is three attempts for both `execute()` and `executeStream()`, which a write gets only when its connection was refused.

### Adding a call to a third party

- [ ] Use axios or the vendor's SDK, never `upstreamFetch`.
- [ ] Forward no `x-request-id` or MCP relay header.
- [ ] A retry for a write is designed explicitly, not inherited from `RETRY_POLICY`.

### Adding an error class or a message

- [ ] A new HTTP status error extends `HttpError` in `http.errors.ts`; its message is written for the reader.
- [ ] A new infrastructure error extends `BaseError`, not `HttpError`, so its text stays in the log.
- [ ] A new status in `errorForStatus` keeps the 4xx/5xx split and gets a case in `backend-error.test.ts`.
- [ ] A Python 5xx sentence meant for readers (other than a connector's `ReaderWrittenInitError`, which is marked) goes in `READER_WRITTEN_MESSAGES` (or, when it starts with the reader's file name, its tail in `READER_WRITTEN_FILE_MESSAGES`), with its source named and a test.
- [ ] `UnauthorizedError` (401) only when the request's own bearer or session is refused or, on an anonymous route, the credential it submits (`WrongCredentialError`): every client refreshes or drops its token on a 401. Behind `authenticate`, a wrong form field is a `BadRequestError`, an unknown target a `NotFoundError`, a refusal a `ForbiddenError` (`tests/modules/auth/wrong-credential-sites.test.ts`).

### Editing the retry policy or upstream registry

- [ ] Retries stay installed only in `index.ts`.
- [ ] `retry-policy.test.ts` and `upstream-call.test.ts` still pass, and docs/logging.md "Upstream calls (Node)" still describes the behaviour.

### Removing

- [ ] Removing a reader-written message from Python also removes it from `READER_WRITTEN_MESSAGES` or `READER_WRITTEN_FILE_MESSAGES` and its test.

## Tests

From `backend/nodejs/apps`, run the whole suite with `npm test`. Select tests with `--grep` and a `describe` title; a file path on the mocha command line still runs the whole suite, because `.mocharc` sets `spec`.

```bash
npx cross-env TS_NODE_PROJECT=tsconfig.test.json mocha --grep 'handleBackendError|unansweredCallError'
npx cross-env TS_NODE_PROJECT=tsconfig.test.json mocha --grep 'upstream-call'
npx cross-env TS_NODE_PROJECT=tsconfig.test.json mocha --grep 'RETRY_POLICY'
npx cross-env TS_NODE_PROJECT=tsconfig.test.json mocha --grep 'a 500 never repeats what the failure said'
```

| Test file (`tests/libs/`) | Pins |
| --- | --- |
| `errors/backend-error.test.ts` | 4xx words kept, 5xx replaced, transient statuses, unreachable, a refused minted credential, logs nothing |
| `errors/service-credential.http.test.ts` | Over real routes: a refused minted credential is a 502 classed `misconfigured`; a refused caller's bearer is relayed |
| `errors/backend-error-reaches-client.test.ts` | What the mapper writes is what the client sees; the allowlist |
| `errors/no-caught-text-in-5xx.test.ts` | No `InternalServerError` built from caught or upstream text anywhere in `src/` |
| `http/upstream-call.test.ts` | One line per attempt, registered destinations, redirects, the axios adapter |
| `http/upstream-call.flow.test.ts` | What a request logs about its upstream call |
| `http/upstream-refusal.reaches-client.test.ts` | A refused URL answers a fixed 500; the reason is in the log line only |
| `http/retry-policy.test.ts` | Reads only, which failures retry, installed only in `index.ts`; `isSafeMethod` and its match with axios-retry's list |
| `commands/command.interface.test.ts` | `fetchWithRetry` (which methods are resent) and `buildUrl` |
| `commands/command.write-retry.test.ts` | Every command sends a write once when its connection drops, and resends a read, against a real socket |

## Keeping this file true

When you change a rule, a decision, a file or symbol named here, or a checklist step, update this file in the same PR. If the change touches the error middleware or the path-param guards, update [middlewares/AGENTS.md](./middlewares/AGENTS.md) too. Cite files and symbols, not line numbers.

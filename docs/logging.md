# Logging

Goal: from the logs alone, tell **what** happened, **why**, and **with whom**. This page is the contract every logging change
follows. The Python side is `backend/python/app/utils/logger.py`; Node mirrors the line shape and field names, except
the order of the fields after ` | ` (see "Text" below).

## Configuration (Python)

| Env var | Values | Default | Effect |
| --- | --- | --- | --- |
| `LOG_LEVEL` | `debug`, `info`, `warn`/`warning`, `error`, `critical` (any case) | `info` | Level of the `app` logger, of every `create_logger` logger, and of the root logger. Root never goes below `info`, so third-party libraries never log at debug by accident (some log whole requests, prompts and bodies there). Use `debug`, `info`, `warn` or `error`: Node reads the same variable. |
| `LOG_LEVELS` | `name=LEVEL,name=LEVEL` | empty | Per-logger levels, applied last. Any logger can be named, `root` included. `LOG_LEVELS=app.services.graph_db=DEBUG,aiokafka=WARNING`. `LOG_LEVELS=root=DEBUG` opens third-party debug output on purpose. |
| `LOG_FORMAT` | `text`, `json` | `text` | Both runtimes: Node reads it at start-up (`Logger.applyEnv`) with the same line shape. |
| `DB_SLOW_QUERY_MS` | milliseconds, `0` = off | `500` | A database client call (ArangoDB, Neo4j) or Postgres statement that succeeds after at least this long writes `db.query.slow` at WARNING. An unusable value means `500`. |
| `DB_SLOW_QUERY_LEVEL` | `INFO`, `WARNING` | unset | The level of every `db.query.slow` record. Unset: WARNING for the graph and Postgres clients, INFO for the vector store's. Set `INFO` once slow calls are counted by statement (`fingerprint`) and no longer read one by one. |
| `DB_SLOW_QUERY_STATEMENT` | `template`, `off` | `template` | `off` leaves `statement` out of `db.query.slow` and `db.query.failed` and keeps `fingerprint`. |
| `DB_SLOW_QUERY_PARAMETERS` | `true`, `false` | `false` | `true` adds `parameters`, the bound values of the statement (each cut to 200 characters). They are the deployment's data: leave it off unless a statement cannot be understood without them. |
| `VECTOR_SLOW_SEARCH_MS`, `VECTOR_SLOW_WRITE_MS` | milliseconds, `0` = off | `1000`, `2000` | A vector store call that takes at least this long writes `db.query.slow`: the first for reads, the second for writes (an upsert is allowed it once per 500 points). |

A bad value never stops a service: an unknown `LOG_LEVEL` (or `notset`) means `info`, a malformed `LOG_LEVELS` entry is skipped,
an unknown `LOG_FORMAT` means `text`; each logs one warning. Values are read at import and again whenever they change before a
`create_logger` call (so a `.env` loaded later is honoured), and once more at service start-up (`install_log_redaction` in each
lifespan). Per-service files keep the format they were opened with.

Without a `LOG_LEVELS` entry, `opensearch` stays at `WARNING` and, when `DATA_STORE=neo4j`, `neo4j.notifications` at `ERROR`.
The successful (2xx) request lines of httpx and httpx2 (the MCP 2.x client) are always dropped; failures are kept, with credentials cut from the URL and email addresses masked in its path.

`LOG_LEVEL` does not reach first-party loggers named outside `app` (`agent_loop.events`, `sync_point`,
`pipeshub.attachment_audit`, `parsing_main`, `extraction_main`, `docker_proxy`); name them in `LOG_LEVELS` until they are renamed.

## One stream

Every logger, `logging.getLogger(__name__)` and `create_logger(name)` alike, writes through one handler on the root logger, to
**stdout**, with one formatter and redaction. Colour (yellow WARNING, red ERROR) is added only when stdout is a terminal.
`create_logger` adds no console handler of its own; it adds `logs/<name>.log` when the logging provider keeps files, and that file
holds only the lines of that logger and its children. stdout is the complete record.

Exceptions: uvicorn's own handlers (`uvicorn` on stderr, `uvicorn.access` on stdout). Under `LOG_FORMAT=json` they get the JSON
formatter at service start-up; the few lines uvicorn writes before that stay text. query, connectors and indexing run uvicorn
with `access_log=False` (`http.request.end` replaces the access line), and uvicorn's `Exception in ASGI application` is dropped
for an exception that `http.request.end` already logged. If a script configures the root logger before
it imports `app.utils.logger` (its own `basicConfig`), its handler is kept and no console handler is added.

## Line shape

Text (default):

```
2026-11-05 23:48:47,497 - connector_service - INFO - [req:<id> thr:<thread> task:<task>] [sync.py:42] - sync_run.end | connector_id=c1 status="ok two" duration_ms=812
```

The `[req:…]` part appears only while a request, message or job context is bound. Fields come after ` | ` as `key=value`,
separated by single spaces: first the line's own fields in the order they were passed, then the bound context (org, user,
topic, message and record ids), so a reader, and an alert preview cut at a few hundred characters, sees what happened first.
That order is Python's; Node still prints the bound identity first. A field whose value is `None` is left out. A traceback
follows on the next lines.

JSON (`LOG_FORMAT=json`): one object per line.

```json
{"timestamp": "2026-11-05T23:48:47.497Z", "level": "info", "logger": "connector_service", "filename": "sync.py", "line": 42, "message": "sync_run.end", "request_id": null, "connector_id": "c1", "status": "ok two", "duration_ms": 812}
```

| Key | Value |
| --- | --- |
| `timestamp` | UTC, ISO 8601, milliseconds, `Z` |
| `level` | lowercase level name, the same in both runtimes: `debug`, `info`, `warning`, `error`, `critical` |
| `logger` | the Python logger name (Node's `service` is its module or facade name; the process tier is `service_tier`) |
| `filename`, `line` | the call site |
| `message` | the message with `%` arguments applied |
| `request_id` | the bound request id, or `null` |
| fields | each `extra=` field with its JSON type (NaN and infinities as strings; a number the credential rule in Redaction masks as `"[REDACTED]"`); a field named like a standard key does not replace it, and `stack` is reserved (left out in text and JSON) |
| `stack` | traceback and `stack_info`, when present |

A logging provider (`app/utils/structured_logging`) may supply its own console formatter, decide whether per-service files are
kept, and decide how the org and user are shown: `log_identity` turns `{org_id, user_id}` into the `org_id`/`user_id` fields
(the OSS provider returns them raw; the default of the interface shows neither), and `hash_org_id` sets
`record.organization_id_hash`, an attribute for the provider's own formatter that the OSS text and JSON do not print. A provider
formatter still gets redaction; to print the context fields it calls `app.utils.logger.log_record_fields(record)`.

### Field values in text

A value is printed bare if it matches `^[A-Za-z0-9._:@/-]+$` (letters, digits and `.` `_` `:` `@` `/` `-`, so
snake_case values such as `error_class=rate_limited` stay bare); otherwise it is printed as a JSON string (`json.dumps(str(v),
ensure_ascii=False)` in Python, `JSON.stringify(String(v))` in Node). Booleans print as `true`/`false`; `None`/`null`/`undefined`
are left out. Use ints for numbers. These vectors are the shared test table for both runtimes (each line is
`[input, rendered]`; `null` rendered means the field is left out):

```json quoting-vectors
["c1", "c1"]
["65f0a1b2c3d4e5f6a7b8c9d0", "65f0a1b2c3d4e5f6a7b8c9d0"]
["sync_run.end", "sync_run.end"]
["rate_limited", "rate_limited"]
["web_search", "web_search"]
["job:kh_restamp", "job:kh_restamp"]
["_", "_"]
["a/b:c@d-e_f", "a/b:c@d-e_f"]
["ok two", "\"ok two\""]
["", "\"\""]
["a,b", "\"a,b\""]
["a+b", "\"a+b\""]
["it's", "\"it's\""]
["ü", "\"ü\""]
["x#1", "\"x#1\""]
["(1)", "\"(1)\""]
["a\"b", "\"a\\\"b\""]
["a=b", "\"a=b\""]
["a|b", "\"a|b\""]
["a\\b", "\"a\\\\b\""]
["line1\nline2", "\"line1\\nline2\""]
["tab\there", "\"tab\\there\""]
["\u0001", "\"\\u0001\""]
[12, "12"]
[-3, "-3"]
[0, "0"]
[true, "true"]
[false, "false"]
[null, null]
```

## Context and fields (Python)

Who and which work a line belongs to are added to **every** line from what is bound, with no change at the call site:

| Field | From |
| --- | --- |
| `org_id`, `user_id` | one source: `app.core.org_context` when bound (a system context has neither), else the model call's principal (`services/model_identity/call_context`; `user_id` only for a user), else the request context's org. Through the provider's `log_identity`. |
| `ctx_kind`, `ctx_source` | the OrgContext, when it is not a user's: `ctx_kind=job ctx_source=job:kh_restamp`, `ctx_kind=service ctx_source=scoped_jwt`. Python only. |
| `conversation_id`, `agent_id`, `record_id`, `connector_id`, `workload` | the model call context |
| bound ids | `bind_log_fields` / `log_fields` |
| `extra=` fields | the call site; an `extra=` value replaces a bound one, never `org_id`, `user_id`, `ctx_kind` or `ctx_source` |

Identity comes first, then the call context's ids, then bound ids, then `extra=` fields. Tests read them with
`log_record_fields(record)`.

```python
from app.utils.logging_fields import bind_log_fields, log_event, log_fields, log_once

with log_fields(connector_id=cid, run_id=run_id):          # every line inside gets them
    ...
bind_log_fields(run_id=run_id)                              # at the top of a task: lasts as long as the task
log_event(logger, "sync_run.end", status="ok", duration_ms=812)
if log_once(f"envelope:stripped:{topic}", 30): ...          # bounded keys only, prefixed with the module
```

- Bindable ids (`LOG_FIELD_NAMES`): `conversation_id`, `agent_id`, `run_id`, `parent_run_id`, `agent_run_id`, `attempt`, `connector_id`,
  `connector_type`, `record_id`, `kb_id`, `tool`, `tool_call_id`, `mcp_server_id`, `toolset_id`, `job`, `template_id`, and for credential
  refresh `refresh_kind`, `trigger`, `provider`, `scheduled_by`, `owner_id`, for broker messages `topic`, `message_id`,
  `event_type`, and for the user a step acts on `target_user_id` and `source_user_id` (see "Personal data"). A module that
  needs another adds it there and here. A name with
  a credential word in it (`token`, `secret`, `credential`, …) is masked like a secret, so ids never use one. Another key, or `org_id`/`user_id`, raises `ValueError`. `None` values are skipped. Pass literal keyword
  arguments, not a `**dict`. Do not hold `log_fields` across `yield` in an async generator.
- `log_event(logger, event, /, *, level=logging.INFO, **fields)`: message = the event name; `None` values, identity names and record
  attribute names are dropped; `[file:line]` is the caller's.
- Work entering with no request: `org_context.for_org` / `system` / `bind` also scope the request context (same root, or a new
  `sys-` root; the org of the scope), so job lines show `[req:sys-…]` and messages published there carry `requestId` and `orgId`.
  `org_context.spawn_detached(coro, name=…)` gives the task a fresh `sys-<name>-<hex>` root; a sync started under it mints its own.
  That root is shared by everything the task does and travels in what it publishes, so a loop that publishes per-unit work
  uses `run_periodic` or binds a root per unit.
  `await run_periodic(name, interval_s, fn)` (`app.core.periodic`; start it with `spawn_detached`) runs each tick in a fresh context
  with its own root and `job=<name>`, and ends it with `job.tick.end` (DEBUG on success, the failure's level otherwise).
- **Threads.** The context is copied by `asyncio.create_task`, `spawn_in_request`, `asyncio.to_thread` and
  `run_coroutine_threadsafe`. It is **not** copied by `loop.run_in_executor`, `ThreadPoolExecutor.submit`, `threading.Thread`, queue
  workers or child processes. There, run the work in a copy:
  `loop.run_in_executor(ex, contextvars.copy_context().run, fn, *args)`,
  `ex.submit(contextvars.copy_context().run, functools.partial(fn, **kwargs))`, or capture `copy_context()` when enqueuing and have
  the worker call `ctx.run(job)`. This also carries the OrgContext into the thread (`org_context.current()` then succeeds there), so
  test it.

## Failures

```python
from app.utils import error_class

try:
    ...
except Exception as e:
    error_class.log_failure(logger, "sync_run.end", e, connector_id=cid)   # where the error is handled, once
    raise
```

- `classify_error(exc_or_status)` is one of `auth_expired`, `forbidden`, `not_found`, `rate_limited`, `timeout`, `upstream_5xx`,
  `bad_request`, `conflict`, `unavailable`, `cancelled`, `misconfigured`, `internal`. `misconfigured` is **our** configuration: the
  LLM provider rejected our key, no LLM is configured, an OAuth client registration was rejected, or a service token was refused.
  A credential refresh, and the code exchange of the connector and toolset OAuth callbacks, also class a token URL that cannot
  be sent to (no `https://`), a token endpoint that answers 2xx without a token, or a token field that is not a timestamp or a
  number of seconds, as `misconfigured` (see Credential refresh).
  `auth_expired` is a user's or a connector's grant that expired or was revoked. A connector's own error for that carries no HTTP
  status, so its type declares `log_error_class = "auth_expired"` (`ReconnectRequiredError` does); undeclared, it reads as
  `internal` and alerts on every sync until the owner reconnects. Google's own
  `RefreshError` is read that way on `sync_run.end` and `task.failed` only (`google_sign_in_class`): a Vertex AI model raises it for a
  refused service account key, which can be ours and stays `internal`. The first decisive exception in the chain wins,
  outermost first (`__cause__`, else `__context__` unless `from None`). OAuth error codes are read before the HTTP status, our
  own `HTTPException` 5xx counts as `internal`, and our programming errors (`KeyError`, `TypeError`, …) stop the walk. It never raises.
  A broker or store driver's own connection or timeout error (aiokafka, redis-py, asyncpg; none of them is a builtin
  `ConnectionError`) is `unavailable` or `timeout`, so `retry_later` accepts it. A refused Redis password or ACL stays `internal`, even when
  raised while reconnecting (redis-py derives some of those from its `ConnectionError`). A gRPC error (Qdrant's default
  transport) is classed by its status, as the HTTP status it stands for: `UNAVAILABLE` and `CANCELLED` (over grpc.aio, Qdrant's
  transport, our own cancellation is `asyncio.CancelledError`, so a `CANCELLED` is the other side's) are `unavailable`, `DEADLINE_EXCEEDED` is `timeout`. A refused key
  or permission (`UNAUTHENTICATED`, `PERMISSION_DENIED`) stays `internal`, as a refused Redis password does.
  Domain codes (`ParseErrorCode`, `MCPFailureReason`) go in their own field (`code=`, `reason=`).
- **Levels** (`level_for(error_class)`): `internal` and `misconfigured` → ERROR, `cancelled` → INFO, every other class → WARNING.
- `log_failure(logger, event, exc, /, *, level=None, error_class=None, include_error_text=True, **fields)` adds `error_class` (an
  explicit one wins: an LLM transport passes `"misconfigured"` for a provider 401/403), `error_type`, `error_message` (message and
  cause chain, URLs, account ids and secrets masked, at most 300 characters), `event_name` and `outcome="failure"`. The stack is
  written once, on the first line for that exception at ERROR or above. A later `log_failure` of the same exception, or of one
  raised `from` it, is DEBUG unless it asks for a higher level. `include_error_text=False` leaves `error_message` out and prints
  each exception in the stack as `Type: <message omitted>`, for errors whose text can echo what was sent (an MCP or OpenAPI server's
  answer quoting tool arguments). That record carries the stack as `exc_text` only, with no `exc_info`, so a handler that formats
  `exc_info` itself cannot print the message either. Tests check such a line with `tests/support/log_capture.py`:
  `failure_line(records, event, error_class, level, *values)` and `assert_text_free(records, *values)`.
- `logged_level(exc)` is the highest level `log_failure` already wrote `exc` (or an exception it was raised `from`) at, or `None`.
  A per-unit line that must keep its level when several units fail with one shared exception checks it: `log_failure` when it is
  `None` or lower, else `log_event` at the unit's level with the error fields (see "Tool calls and MCP").
- A lifecycle `*.end` line that must stay at INFO when the work failed uses `log_event(..., level=level_for(cls), error_class=cls,
  outcome="failure")`. `outcome` is `success`, `failure`, `partial` or `skipped` (cancellation is `failure` with `error_class=cancelled`).
- Outside the logs the same rule holds. A model's or a driver's error text never goes into a client frame, a tool result, a run's
  `AgentResult.error`, the timeline or a trace: write `failure_reason(exc)` instead (`bad_request: content_filter
  (BadRequestError, HTTP 400)`: class, the provider's code as `provider_code(exc)` reads it, the innermost type, the status).
  The raw text a user-facing classifier needs is `AgentResult.error_detail`, a private attribute no dump carries.
  Opik never receives the exception: a failed span or trace records `failure_reason` and a frames-only stack
  (`stack_text_without_messages`), and the LangChain callback (`TextFreeOpikTracer`) records the same for a failed run.
- `app.agents.agent_loop.error_classification` also has a `classify_error` (user-facing text). Where both are in scope, import this
  module qualified, as above.

## HTTP requests (Python)

`install_request_logging(app)` (`app/api/middlewares/request_log.py`) is called by `query_main`, `connectors_main` and
`indexing_main` where they used to add `RequestContextMiddleware`. It writes one `http.request.end` per request when the
response is done (for a stream, when it ends), inside the request's context: the line has the request id and the org and user
the auth middleware bound.

| Event | Level | Fields |
| --- | --- | --- |
| `http.request.end` | INFO; DEBUG for a `/health*` answer below 400; INFO for a 4xx (WARNING for `reason=org_mismatch`); WARNING for a 5xx answered without an exception; an unhandled exception: ERROR with its stack (`internal`); an `HTTPException` of 500 or more that was raised: its class's level; WARNING at most, with no second stack, for an exception already logged; INFO with `error_class=cancelled reason=client_disconnect` when the client left before the answer was complete (see "When the client leaves" below) | `method`, `route`, `status`, `duration_ms` (left out where a route asks for it with `leave_out_duration`, because the time of its answer is held to a rule), `client_ip`, `outcome`, `error_class` (4xx, 5xx), `reason`, and for an exception the `log_failure` fields plus `cause_type` |
| `auth.unexpected_error` | ERROR (`internal`) | the `log_failure` fields without `error_message`; the stack with each exception as `Type: <message omitted>`. Written by the auth gate's catch-alls (`auth.py`), which answer the 500 `auth_error` |

- `route` is the template (`/api/v1/kb/{kb_id}`), the same one `MetricsMiddleware` uses (`app/utils/route_template.py`); a request
  refused before routing gets the route it would have reached. `unmatched` when no route matches. The raw path and the query
  string are never logged.
- `status` is what the client received (for a client that left before the answer, what the route answered), and the level
  follows it: an `HTTPException(500)` an edition handler answers with 402
  is an INFO 4xx line. An unhandled exception before anything was sent is answered here with 500
  `{"detail": "Internal server error"}` (the same body in all three services) and the connection stays open; for a
  GET, HEAD or OPTIONS whose exception is an outage, 503 + `Retry-After: 5` (see below). A stream that fails
  midway keeps the status already sent, with `outcome=failure`; the exception is re-raised, so uvicorn closes the connection.
- **An exception is logged once, here.** A route raises (`raise HTTPException(500, …) from e`); it does not log and re-raise. An
  exception nobody handled is `internal` at ERROR with its stack, whatever its class (a leaked `ConnectionError` is our
  bug: its route has no catch-all). A
  raised `HTTPException` with nothing in its chain is classified by its status (500 `internal`, 503 `unavailable`, 504 `timeout`),
  one raised `from` a failure by that failure. A request whose exception was already logged (lower down, or behind another
  request that failed with the same object) still gets its own line, WARNING at most, without the stack.
- **A raised 500 whose cause is an outage is answered 503.** When a route's catch-all raises `HTTPException(500, …)` from (or
  while handling) a failure `error_class.retry_later` accepts (a store or service that could not answer: `unavailable` or
  `timeout`), the hand-over answers 503 with `Retry-After: 5` (a header the route set wins) and the route's own `detail`. The
  line keeps the route's exception and its hints: `status=503`, the cause's class, WARNING, and no `error_message` (the route's exception
  is stamped `hide_text`). A bug stays a 500: the walk stops at our own error types, and a group counts only when every member
  is an outage. `CommitOutcomeUnknown` stays a 500 too, anywhere in the chain or a group, since the write may have landed (logged
  `unavailable`). So does a 500 the route raised with `retry_safe = False`, for a write it knows partly landed (a connector
  create that left its connector behind); its line keeps the cause's class. A group of outages logs
  `unavailable`. Any other status, a 500 with no cause
  and a 500 raised `from None` are answered as raised. A handler registered before `install_request_logging` gets the 503,
  with the route's 500 as its `__cause__`. An exception nobody handled is answered 503 + `Retry-After: 5` (body `SOMETHING_WENT_WRONG`) only for a GET, HEAD
  or OPTIONS whose exception is an outage (the same test, `CommitOutcomeUnknown` included): a read can be sent again, as
  Node's own retry policy resends only these methods. Its line stays `internal` at ERROR with its stack, `status=503`.
  Any other method keeps the 500, since a write may have partly landed: its route needs a catch-all.
- The client-facing `detail` is not a field. It appears only inside a 5xx line's `error_message` (the exception's text), redacted.
- The 503 that `app/utils/user_lookup.py` answers for a failed user, org, document or record read stamps its cause
  `hide_text`, so that line has no `error_message`: a driver's text can quote what was sent.
- **Auth refusals** in `app/api/middlewares/auth.py` and `admin_gate.py` raise `AuthRejected` (an `HTTPException`; the client
  gets the same status, detail and headers), whose `reason` this line carries: `missing_header`, `bad_scheme`, `missing_token`,
  `repeated_header` (a credential header sent more than once),
  `no_scopes`, `expired`, `invalid_token`, `scope_not_accepted`, `missing_org`, `session_ended`, `token_revoked`, `unconfirmed`
  (503: Node could not confirm the session), `unauthenticated`, `service_token_not_allowed`, `service_token_required`,
  `insufficient_scope`, `org_mismatch`, `not_admin`, `auth_error` and `auth_config` (both 500). A refusal is INFO because an expired
  session is routine; `org_mismatch` (a service token naming another org) is WARNING. Alert on `reason`, not on the level.
  A store or service the check needs that could not answer (`error_class.retry_later`) is not a refusal: the gate answers the
  user-lookup 503 (`Retry-After: 5`, no `reason`, class `unavailable` or `timeout`, no `error_message`); a secret that
  cannot be read for another reason is `auth_config` (500), logged without the store's text (its cause is stamped
  `hide_text`). `auth_error` is an exception the gate did not expect (a bug, or a secret of the wrong shape): the check did
  not finish, so it answers 500 "Internal server error" with no `WWW-Authenticate`, never a 401 that would tell the client
  to drop a token that is fine. It is logged once where it is caught, as `auth.unexpected_error` (ERROR, `internal`, no
  `error_message`, the stack without messages), and the request's line is WARNING (`internal`, `cause_type`, no stack).
  What a client sends never reaches it: a non-ASCII `Authorization` header is `bad_scheme`, and a forwarded header value
  outside ASCII is not sent on to Node.
- Code that turns a failure into a response itself (the auth middleware's 401, a route that answers a 200 after a dependency
  failed) hands it over with `mark_request_failure(request, exc=None, /, *, error_class=None, reason=None,
  include_error_text=True)`. The line then logs it as a failure whatever the status: a 2xx or 3xx and a 5xx at the class's
  level (with the stack once for `internal`), a 4xx at INFO. `error_class` and `reason` win over the ones read from `exc`; a
  marked bare `HTTPException` is classed by its own status, not by the one answered. `include_error_text=False` keeps its text
  off the line, as in `log_failure`. An `HTTPException` raised `from` the marked one (`raise HTTPException(502) from e` after
  marking `e`) takes all its hints. An exception that escapes unhandled takes `error_class` and `reason` only when it is the
  marked object itself: `BaseHTTPMiddleware` re-raises with the implicit context as the cause, so a bug raised while handling a
  marked failure stays `internal` with its stack. `include_error_text=False` covers any exception whose chain (cause, or
  unsuppressed context, as in the text) holds the marked one.
  `exc` may be None for a failure with no exception (an OAuth callback that answers a redirect); `error_class` is then required
  (TypeError otherwise), and the line has no `error_type`, `error_message`, `cause_type` or stack. An `HTTPException` raised
  anywhere below is handed over by the exception handler, which then calls the handler registered before it.
- Ids: `bind_request_log_fields(request, toolset_id=…)` puts them on the route's lines and on this one. A router binds its path
  parameters with `dependencies=[Depends(path_log_fields(instance_id="toolset_id"))]` (an async dependency: a sync one runs in
  a thread, and the route's own lines would lose the binding). A path value is bound only when it is shaped like an id (letters,
  digits, `._:-`, at most 128), the rule Node applies to an id field it binds from a route's params; an email, a name with a
  space or a path is not bound, and a single token such as `ada` still is. A request value written into a message goes
  through `shown_id` (`app/utils/logging_fields.py`), which gives `[not an id]` for anything else. A route marks the
  `HTTPException` it raises, not its cause, then raises it `from` the cause. `add_request_log_fields(request, oauth_error=…)` adds
  a bounded event field to this line only.
- `cause_type` is the type name of the innermost cause (`__cause__`, else `__context__` unless suppressed; a group counts as its
  first leaf), on a failure line whose exception has a chain (`error_class.has_chain`; omitted otherwise, since it would repeat
  `error_type`; `http.request.end` and `index.end` follow this rule); it is a type name only, so it stays with
  `include_error_text=False`. For `HTTPException from MCPOAuthError from httpx.ConnectError` the line has
  `error_type=HTTPException cause_type=ConnectError`: the middle domain error is not on the line. A route that needs its domain
  code there marks it with `reason=`.
- `client_ip` is the peer as uvicorn resolves it (`FORWARDED_ALLOW_IPS`, default loopback), usually the Node API, and only when it
  parses as an IP address. The end user's address is on Node's `http.request.end` with the same `request_id`.
- **When the client leaves.** The middleware reads `receive` itself, one message ahead of the app, so it sees an
  `http.disconnect` whenever it arrives, even while a route is still working on a plain response (uvicorn drops that answer
  silently). What the line says depends on when it saw the client leave (`_end_outcome`, in this order):

  | Seen | Line |
  | --- | --- |
  | an exception escaped the route | the exception's line, whatever else: `ClientDisconnect` (a body read after the client left) is `cancelled reason=client_disconnect`, a cancelled request `cancelled`, anything else `internal` with its stack |
  | after `http.response.start`, before the last body message; or the client was not seen leaving and the last body message never came | `cancelled`, whatever the status or a marked failure: the client never got the whole answer (a `BaseHTTPMiddleware` below may still send a last body message after the disconnect) |
  | before `http.response.start` (the route answered after the client left) | a 4xx, a 5xx or a marked failure keeps its own line; a 2xx, a 3xx or no answer is `cancelled` |
  | never, or after the last body message was handed over | the normal line |

  "After the last body message was handed over" includes the time the server is still writing it: from this middleware that
  cannot be told apart from uvicorn's `http.disconnect` for a complete response (measured: in the indexing layout it arrives
  before `send` returns for every small answer), so a client that leaves while a large last message is being written is
  logged by the normal line.
- Limits: an org bound by a route dependency (not by the auth middleware) runs in a child task, so the line has no `org_id`
  from it (only the request context's org, without `user_id`). An exception raised by `MetricsMiddleware` or
  `RequestContextMiddleware` themselves gets uvicorn's line only. A middleware added before `install_request_logging` sits
  inside it, so the crash 500 sent here does not pass through it: an edition that adds `CORSMiddleware` adds it after
  `install_request_logging`, so that it wraps that 500 and the CORS headers stay. A mounted sub-app (`app.mount`) gets one line,
  but its `route` lacks the mount prefix and its own `HTTPException`s are not handed over: install on the sub-app too. None of
  the three services mounts one. Because the middleware reads `receive` first, uvicorn answers `Expect: 100-continue` as soon
  as the request starts; in query and connectors that is before an auth refusal (`100 Continue`, then `401`). When a route
  never reads a body larger than one message, or reads it only after its slow work, the line does not see the client leave
  (the read-ahead holds one message and waits for the route). A client that leaves before its request reaches a route that
  answers without awaiting anything can still be logged `success` when no `BaseHTTPMiddleware` sits below this middleware
  (indexing): the last body message is handed over before the read-ahead has read the disconnect. `request.is_disconnected()` sees the disconnect in a route with
  no `BaseHTTPMiddleware` between it and this middleware (indexing); behind the auth middleware (query, connectors) its poll
  is still cancelled before it reads.
- Node writes the same event and fields (`HttpAccess`, `access-log.middleware.ts`). Node also logs the error on its own
  `http.request.error` line; Python logs it on this one.
- Node: `http.request.error` has `error_message`, the error's message on one line, redacted and cut at 160 characters, so
  the first line says why (a Slack preview shows little more). It is the one free-text field in Node's ` | k=v` suffix; the
  full error stays in `metadata.error` in text format, and in the top-level `error` field with `LOG_FORMAT=json`.
- Node: a request a route's schema refuses (`ValidationMiddleware`: the zod schema, the array/key/depth guard, the
  stack-overflow net, and a value a schema callback can't read, which gets a fixed message and no field) writes no line
  of its own. `http.request.error` (WARNING, `bad_request`) names each issue in
  `error.metadata.errors` as `field`, `code` and `message`, never the issue's `value`; the route's `params` are on the line
  as on every `http.request.error`. A key the caller made up (an unknown field, a record key) is named, and a few rules quote
  an enum-like value the caller sent in `message` (a duplicate model id), as the 400 body does.
  The OAuth endpoints (`/oauth2/token`, `/revoke`, `/introspect`, `/register`, `/device_authorization`) answer their own
  schema refusals (see the OAuth provider below).
- Node: `params` on `http.request.error` names the route's params: an id as sent (letters, digits, `._:-`, at most
  128), any other value (an email, a name, a file path) as `[not an id]`. A path param bound to a request field is
  bound only when it fits: an id field (`connector_id`, `kb_id`, …) takes an id, `connector_type` a name (letters,
  digits, spaces, `_.:-`). This covers `params` and the bound fields: a one-word value (`ada`, `report.pdf`) or a
  first-and-last name still fits, and an error message the connector service wrote is passed on as written.
- Node: `Rate limit exceeded` and `XSS sanitization middleware error` carry `path`: the request path (mount included, no
  query) with each segment that is not an id as `[not an id]`, by the same rule as `params`, cut at a `/` so that it is
  at most 256 characters, `…` included, and no segment is split. `Rejected client-supplied conversation history` carries no path (the
  request's `http.request.error` has the route).
  A segment made only of letters, digits and `._:-` is shown, so a single-word name, a dotted name, a number or a name
  split across segments still appears.
- Node: a 401 for a credential the request submitted (a sign-in code, a password, a CAPTCHA, an identity-provider token) that
  is wrong, expired or already used is a `WrongCredentialError`, logged `error_class=bad_request`, and so is a session token that
  does not verify (a wrong signature, or not a token), also in `socket.auth.rejected`; any other refusal of the request's own
  session or token stays `auth_expired`. The client is told no more than before. `status=401 error_class=bad_request` on `http.request.end` selects credential guessing.
- Node: a 401 `auth_expired` for a request that sent neither `Authorization`, `x-session-token` nor the SAML sign-in
  handoff cookie (an anonymous caller, such as the probe an MCP client sends before it starts OAuth) writes its
  `http.request.error` at INFO, with the same class. A token, session or handoff cookie that was sent and refused stays
  WARNING, and so does a refusal an audit event names (a sign-in step sent without its session, a scoped link with no
  token).
- Node: the 404 of `GET /api/v1/build-info` where it is not offered writes its `http.request.error` at INFO,
  with the same class (`not_found`) and `error_type`. A plain `NotFoundError` stays WARNING; an
  `ExpectedRefusalError` is INFO whatever its status.
- `connector.route.failed` (`log_failure`, no text), `op=rollback`: a connector create (`connectors/api/router.py`) that fails
  after its instance write takes back its config and then the instance (an OAuth app it created or updated is left as it is).
  `step` is the one it could not undo, `config` or `instance` (also when the instance's own org edge was not written), with
  `connector_id`. It stops there, and the instance stays for the admin to finish or delete. After a failed `step=instance` the
  org edge is put back when the graph answers. Where it did not (ArangoDB removes a connector's edges before its node), the
  instance is missing from the connector list but still holds its name: `DELETE /api/v1/connectors/<connector_id>` with the
  logged id starts its removal. The request's failure is on its own line.
  The same event, without `step`, is a connector or OAuth app route's catch-all (`op=create`, `auth_config`, `filters_sync`,
  `config`, `rename`, `toggle`, `toggle_handoff`, `toggle_unhide`, `oauth_app_create`, `oauth_app_update`, `oauth_app_delete`, with `connector_id` or
  `connector_type`/`config_id`; `download_link`, the record download link, with `record_id`): `unavailable` (or `timeout` for a store that timed out) at WARNING for a store outage, and
  the request answers 503, except an `op=config` save that signs the connector out or tried to write an OAuth app, which answers
  500 (a retry would skip the sign-out); `internal` at ERROR for a bug; never the store's error text. `op=toggle_handoff`: a turn on whose `appEnabled` was published but whose record of it (`handedOffSeq`) could not be written. The same request still clears the off markers and answers success when that lands; when the clear fails too (`op=toggle_unhide` follows), a retried on cannot tell it from one still being published, so it answers 500 even for a store outage, and turning the connector off and on again shows the records. `op=toggle_unhide`: a turn on whose `appEnabled` was published and recorded but whose off markers could not be cleared, so the connector syncs with its records still hidden; it answers 503 with `Retry-After` when the store could not answer and 500 otherwise, and turning the connector on again clears them (a retried on clears only after a recorded handoff of the connector's last toggle, so one that lands while another on is still publishing leaves the markers; an off whose publish failed and was reverted keeps the handoff of the on it restores).
- `storage.download_link.refused` (WARNING, `BlobStorage.get_download_url`): storage would not sign a named S3/Azure link for
  the record download link, so the download falls back to the stream. Fields `org_id`, `document_id` and storage's `status`;
  never the URL or a token. A file gone from storage (404) is not logged here: the link route answers 404.

## Connector sync runs

`run_sync_task` (`app/connectors/core/sync/sync_runner.py`) is the one body every sync runs in. It binds `run_id` and
`connector_id` for the run; the entry points (`EventService.process_event`, `ConnectorFactory.create_and_start_sync`) bind
`connector_id` and `connector_type` (the instance's stored type once it is read, not the event's name). `org_id` comes from the
consumer's or the boot job's OrgContext. So every line of a run, the connector's own included, carries them.

| Event | Level | Fields |
| --- | --- | --- |
| `sync_run.start` | INFO | `sync_type` (`full`, `incremental`) |
| `sync_run.end` | INFO; WARNING for `partial`, for `parts_failed` or a lost lease; a failure at its class's level, except an incomplete sync (below) | `sync_type`, `duration_ms`, `outcome`, `reason`, `full_sync_cut_short=true` when the next sync runs in full, the run's counts and `backoff_wait_ms` (below); on failure the `log_failure` fields |
| `sync_run.refused` | INFO | `reason` (the admission) |
| `sync_start.refused` | INFO; WARNING for `live_run_full_not_recorded` | `reason`: `live_run_recorded` (a request at the concurrency limit met a run in progress and was recorded on it, nothing queued), `live_run_stopped` (the run was asked to stop: the request is dropped) or `live_run_full_not_recorded` (a full sync met a run in progress: the catch-up is recorded as an incremental one and the full sync is not); `trigger`: `event`, `boot` or `failed_start`. Counted as `pipeshub_activity_total{activity="sync_start_refused_<trigger>",status="<reason>"}` |
| `sync_start.queue_read_failed` | WARNING | the `log_failure` fields: the connector's row could not be read when its request was queued; the request is redelivered (event handler) or logged (boot, failed start) |
| `sync_start.queue_write_failed` | WARNING | the `log_failure` fields: a write that records or queues the request failed; handled as above |
| `sync_run.superseded` | WARNING | `outcome=failure`: the run's heartbeat found the connector no longer its own (another run started, or another process marked this one failed after it showed no progress for the stale window). The run stops and writes no status |
| `sync_run.start_failed` | the failure's level | the `log_failure` fields |
| `sync_step.failed` | ERROR, WARNING for an optional step | `step` (`status_write`, `idle_write`, `drain`, `unlink`, …), the `log_failure` fields |

`outcome` on `sync_run.end`: `success`; `partial` (a run, full or incremental, that went past a part of the source it could not read, or a change it gave up on, counted in `parts_unread`; or a full sync that
finished but did not unlink what it did not see: the connector skipped part of the source, or the group-member write or the unlink failed);
`skipped` with `reason=<code>` (the connector declined, e.g. `DESKTOP_OFFLINE`); `failure` with `error_class=cancelled` and
`reason` = `requested`, `shutdown`, `cancelled` or `lease_lost` for a stop; `failure` with the exception's class otherwise. A
failed run's exception is logged once there; `SyncTaskManager` then logs it at DEBUG (`task.failed`).
A run that went on past parts of the source it could not read fails with the class of what it skipped: the source's
(a Graph 403 is `forbidden`; a part given only a reason, such as "unreadable", takes the class of the error behind it
when the call site passes it, and is `unavailable` when the call site says the source's answer failed or came back cut),
or `internal` once a part failed in our own code or was given a reason with neither. Only
`internal` is an ERROR. SharePoint's `SyncHealth` does this.
The line for one skipped part (a folder, a user, an item) is written with `log_skipped_part` (`log_skipped_failure` for an event line): a WARNING, or an ERROR with
its stack when the cause is a bug in our own code. The run's `sync_run.end` counts them in `parts_failed`, and is a WARNING
when there are any, so a connector that skips the same part on every run shows it there.
A connector's own "incomplete" error (a type whose name contains `Incomplete`, such as `IncompleteSyncError`), when it
did not stamp a class and its class would otherwise be an ERROR, is a WARNING until the third failed run in a row
(`MAIL_AFTER_FAILED_SYNCS`, when the owner is mailed), then an ERROR. If the count cannot be read, it is an ERROR. One
whose class is already below ERROR (an unstamped timeout, say) keeps that level however many runs fail. `task.failed`
for the same exception is DEBUG at either level.

Counts on `sync_run.end`, each left out when 0. Unlike `agent_turn.end`, which prints its zero counts, a sync line stays
short: a count that is absent is 0.
- `records_new`: not stored before. A placeholder (a stand-in for a parent not synced yet) is not counted; the real record
  that replaces it counts as new.
- `records_updated`: stored before, and its source revision changed, it came back from the trash, or it was renamed onto
  a new external id.
- `records_unchanged`: stored before with the same source revision and saved again, which a full sync does to every record.
  Its name, place or access may still have been refreshed.
- `records_deleted`: removed or sent to the trash, descendants included. A delete of something not stored counts nothing.
- `records_failed`: a batch of new or changed records that failed for good, a record the schema refused, or a delete the
  store refused. A single-record update that fails raises to the connector and is not counted.
- `records_skipped`, the sum of `skipped_owned_elsewhere` (its id belongs to another org or connector), `skipped_in_trash`
  (a user deleted it; the delete holds until the purge) and `skipped_not_content` (a system file such as `Thumbs.db`).
- `parts_unread`: folders, drives, spaces, mailboxes or whole listings the run could not read and went past. Any makes the run
  `partial`. One item that failed inside a folder that was read is not counted while the connector retries it; a change it
  gave up on, and went past, is.
- `backoff_wait_ms`: how long this run's own calls kept the connector's `ResiliencePolicy` gate shut after a 429, a
  retryable 5xx or a network error, counted once however many calls waited behind it. Only clients built on
  `ResiliencePolicy` report it. A client that retries by itself (python-gitlab, the Google and Microsoft SDKs) does not, so
  no field there means "not measured", not "no wait". A backoff armed outside the run (a webhook or an API call on the same
  connector) is not counted, even when it held the run's calls.

A write counts once its transaction commits; deletes count after theirs. Limits: on a deadlock retry,
`retry_on_deadlock` re-runs the whole `on_new_records` call, so `records_unchanged` and `records_failed` can count again
records an earlier attempt stored or refused; likewise a connector that sends a failed batch again counts it failed, then
new, unless it says so (`sent_again_if_failed`, as OneDrive does): then only what fails alone counts. A slice whose transaction timed out, or lost an ArangoDB write conflict, is not a whole-call retry: `on_new_records`
writes that slice's records again in halves and keeps the halved size for the rest of the call, so only the records of
slices that never committed count failed. A record that still loses a write conflict alone is written again up to five times
with growing waits, then fails the call. A slice the schema refused is written again one record per transaction, and a timeout on one of those is retried
the same way. A run retries two timed-out writes in all (`run_context.GraphTimeoutBudget`), each under a 30 s transaction limit
on Neo4j; the next timeout fails the run, which stores `stopReason: graph_busy` in `lastSyncSummary`, as does a run whose
writes kept colliding with other writers past their retries. A run whose start status could not be written keeps
`stopReason: start_not_recorded`, whatever made that write fail. Work the run hands to `loop.run_in_executor` (which does not copy the context), or that a connector leaves running
after `run_sync` returns, is not counted. On Neo4j with `NEO4J_EXPLICIT_TRANSACTIONS=false` the single-record updates
(content, metadata, moves and permissions) commit each statement on their own, so one that fails part-way is not counted
although some of it stayed; batch writes still run in a real transaction. Records a connector writes to the graph without
the processor are not counted. A rename or move that the connector sends through `on_records_moved` rewrites the
stored record in place and is not counted either, unless the old record is missing and the move falls back to a plain add.

## Connector deletes (Python)

A delete runs in the background (`EventService._run_delete`; [indexing-service.md](./indexing-service.md), "Deleting a
connector"). Each line carries `org_id`, `connector_id` and the `log_failure` fields.

| Event | Level | Meaning |
| --- | --- | --- |
| `connector_delete.request_unanswered` | WARNING | a store did not say whether the connector is marked `DELETING` or its delete recorded, so the request did not fail; if either is so, the delete goes on |
| `connector_delete.left_marked` | WARNING | a delete was refused or failed and its `DELETING` mark could not be cleared; nothing is deleted, and the storage-release loop clears the mark within 35 minutes |
| `connector_delete.event_not_sent` | WARNING | the delete event was not sent; the storage-release loop starts the delete |
| `connector_delete.try_failed` | WARNING; ERROR for the last try | one try failed; `retry_in_s` is the wait before the next one, absent on the last |
| `connector_delete.not_put_back` | the failure's level | the connector could not be put back: it stays `DELETING` and its delete goes on |
| `connector_delete.cleanup_failed` | the failure's level | the graph rows are gone, a later step failed; the storage-release loop goes on with it |

## Crawling jobs (Node)

The crawling manager (`backend/nodejs/apps/src/modules/crawling_manager`) schedules each connector's sync and starts it on each
tick.

- **A schedule request** (`/api/v1/crawlingManager/:connector/:connectorId/...`) binds `connector_id` and `connector_type` once
  access is decided, so the request's lines, the access line included, carry them. A change writes one INFO line from the
  scheduler (`Crawling job scheduled successfully`, `Successfully removed crawling job`, `Job paused successfully`,
  `Job resumed successfully`, `All jobs removed successfully`) and the access line; its steps are DEBUG. A failure is logged once,
  by the error middleware; the scheduler and the controller only throw.
- **A tick** writes one `crawling_job.end`, with `connector_id`, `connector_type` and the job's `org_id` bound for the run. Every
  failure of the run is that line, a failed org lookup before the crawl included; a job whose org is gone or not an id writes a
  WARNING `Skipping crawling job: …` instead:

| Field | Value |
| --- | --- |
| `outcome` | `success`, `skipped` (`reason=desktop_offline`: a Local FS connector with no desktop connected), or `failure` |
| `error_class`, `error` | on failure; the level is `levelFor(error_class)`, so a broker outage is WARNING and our bug ERROR with the stack |
| `attempt` | BullMQ's attempt for this run, 1-based; each retry is its own run with its own line |
| `duration_ms`, `job_id` | the run's time; the queue's job id |

  A success or skip is INFO. BullMQ's own `failed` event is DEBUG: it repeats the end line, or follows a stall, which the
  `Job stalled` WARNING reports.
- **A reconcile** (a connector's saved sync settings applied to its schedule) writes one `connector schedule reconcile` line with
  `connector_id`, `connector_type`, `duration_ms` and `outcome` `success` or `failure`; the case is `reason`:

| `reason` | `outcome` | Level |
| --- | --- | --- |
| `scheduled`, `unchanged`, `removed`, `noop` | `success` | INFO |
| `invalid_input`, `invalid_config` (also a schedule the scheduler refuses) | `failure` | WARNING |
| `queue_failed` (after its retries; with `error_class` and the error) | `failure` | `levelFor(error_class)` |

  Each retry before that is a WARNING `connector schedule reconcile: retrying after error` with `attempt`. `is_active`,
  `selected_strategy` and `interval_minutes` are metadata.
- **A schedule sweep** that cannot read the schedules or the connector list changes nothing and writes one
  `Connector schedule sweep aborted; nothing changed` with `error_class` and the error, at `levelFor(error_class)`: an unreachable
  connector service is WARNING; our bug, or the service refusing this server's own token (401/403, `misconfigured`), ERROR with the
  stack. The next sweep tries again.

## Messaging consumers

The Redis Streams and Kafka consumers handle each delivery inside `message_log.delivery`
(`app/services/messaging/message_log.py`). It binds `topic` (the Kafka topic or Redis stream) and `message_id` (the Redis entry id,
or `<topic>-<partition>-<offset>` on Kafka); then the producer's request id, before the envelope is checked; then, once it is
verified, the envelope's org and user, `event_type`, and the payload's `record_id` and `connector_id`. Every line of the delivery
carries them: the handler's own, and the ack, retry or dead-letter decision. Before verification, and on a rejected envelope,
`org_id` is the org the producer claims, not a verified one. The indexing consumers bind the same for a record's whole run
(`message_log.bound_message`), the main-loop recovery and dead-letter path included; their end line is `index.end` (see "Indexing").

| Event | Level | Fields |
| --- | --- | --- |
| `message.end` | INFO for `success` and `skipped`; WARNING when the message will be retried; ERROR when it is dead-lettered (acknowledged or committed and dropped: nothing else records it), whatever the class: a retried failure is a WARNING until the last attempt fails; a cancelled delivery INFO | `outcome`, `disposition` (`ack`, `retry`, `dead_letter`), `reason`, `code`, `attempt`, `duration_ms`, `size_bytes`; when an exception ended it, `error_class` and `error_type`, and `error_message` except for an unparseable message or a failure the handler already logged |

- A consume loop (Kafka, Redis Streams and its broadcast reader, PostgreSQL) that fails outside a delivery (a read, a drain,
  a claim, the broker or store down) sleeps briefly and reads again. Each
  failure is `consumer.loop_failed` at WARNING with `consecutive` and `retry_in_s`, and every 30th in a row (half a minute
  of a broker that stays down) is ERROR; a pause of 10 s without a failure starts the count again
  (`message_log.LoopFailures`). A loop that ends on an error writes `consumer.loop_stopped` at ERROR. An entry the Redis
  indexing loop could not start stays pending and is recovered later: `consumer.message_failed` at WARNING.
- Exactly one `message.end` per delivery, written after the broker call (XACK, commit, seek) that carries out the decision,
  except a dead-letter: Kafka writes it before the commit (a failed commit counts as settled there), Redis Streams right after
  the XACK and before the retry count is cleared, so a stop while settling never leaves a dropped message without its ERROR.
  A delivery that ends any other way (an error in the ack, a stop mid-handler) is `failure` with `disposition=retry`: the entry
  stays pending, the offset is read again. A redelivery is a new delivery with its own line. One exception: a stop in the short
  window after an ack's XACK or commit, while the retry count is cleared, also says `retry` for a message already settled.
- `attempt` is the number of this delivery: 1 for a new message; after failures, the failure count with a retry tracker, or Redis's
  delivery count (`times_delivered`) without one.
- Kafka with no retry tracker commits a failed message: `disposition=dead_letter`. Redis with none leaves it pending: `retry`.
- `reason`: `duplicate` (the envelope was already handled), `already_settled` (Kafka: the offset was settled before), `no_value`,
  `handler_false` (the handler asked for the message again, e.g. a user whose org does not exist yet), `exception`, `unparseable` (not JSON, not an envelope, or not a valid
  message), `envelope_rejected` with `code` (`bad_signature`, `stale`, `malformed`, `org_mismatch`, `no_key`, …),
  `attempts_exhausted` (dead-lettered before running again), `no_handler`, `cancelled`. A rejected envelope is ERROR with no stack:
  most codes are our own configuration (a key rotation, a backlog older than the age limit), and each drops every message on the topic.
- A handler logs its own failure once (`entity_event.failed`, `message.handler_failed`, `ai_config.refresh_failed`, and
  `entity_event.step_failed` with `step` for a step whose failure the handler raises and a redelivery redoes) at WARNING,
  as the message will be read again; `message.end` does not repeat its text, except on the dead-letter line, which is the ERROR and carries it. A
  step the handler logs and gets past (the message is acknowledged, as `send_sync_event` is under `appEnabled`), or that a
  redelivery cannot finish (`erase_skill_author`: the records go before the files), keeps its class's level: no later line
  records it. PostgreSQL's `message.handler_failed` keeps its
  class's level on the last attempt and for a failure that is never retried. A handler returns true when done or when the
  message is not for it (skipped at DEBUG), false only to ask for it again, and raises on failure, so the consumer's classifier
  decides: a terminal error (4xx, validation, `NonRetryableError` for a malformed message) is dead-lettered on its first delivery,
  a transient one is retried. The sync handler's connector build (an init event, or the lazy init that start, resync and
  reindex do) raises its failure the same way and logs nothing itself: the consumer's line (`message.end`; `message.handler_failed` on
  Postgres) is its only line. A user event's failure carries
  `target_user_id`, the user the event is about (`user_id` is who sent it). `target_user_id` is not passed through the provider's
  `log_identity`.
- The message value and its payload are never logged whole. Lines carry only the ids taken from it (`record_id`, `connector_id`,
  `target_user_id`). A message that cannot be parsed logs its `size_bytes`; a validation error's text is left out (it quotes the
  payload's values). A handler's other exception text is logged as raised, so an error that quotes a payload value carries it.
- Work a handler starts in its own context (the sync task manager) keeps the message's ids; `message.end` is written when the
  delivery ends, not when that work does. The connector link passes started by `userAdded` run as an org job instead
  (`ctx_kind=job ctx_source=job:connector_link`), with only `connector_id`.

### Node consumers, stores and reconnects

- **Redis Streams.** A delivery that fails stays pending, so `Error processing Redis stream message` (a new entry, `attempt=1`)
  and `Error recovering pending message` (a claimed one, `attempt` its delivery count) are WARNING, with `stream` and `entryId`.
  The give-up is the one ERROR: `Set aside a message after its last delivery failed`, after `maxDeliveries` (3). The broadcast
  subscriber's `Error processing Redis stream message` stays ERROR: it passes the message, and no other process gets that copy.
  A pending entry the stream's retention trimmed before it was handled (XAUTOCLAIM reports it deleted) is lost: one ERROR
  `Pending messages were trimmed before they were handled` per claim, with `stream`, `group` and `count`. XPENDING and XACK
  failures each add up on their own (a successful read, or the other command, says nothing about them): one ERROR
  `Redis stream acknowledgements keep failing`, with `group`, `command` and `down_ms`, once one has failed for 30 seconds.
- **Kafka.** `Error processing message` is WARNING when the offset is left uncommitted, so the message comes again (a frozen or
  absent store, whatever the commit mode, or a handler failure under manual commit), and ERROR when it is skipped (an
  unreadable or refused message, or any other failure under auto-commit). It has `topic`, `partition` and `offset`. KafkaJS retries a message with no give-up, so a partition
  stuck on failures for 30 seconds writes one ERROR, with `stuck_ms`; a message that gets through on the partition ends it.
- **Something that retries by itself** (the Redis client's reconnects, the Redis Streams read and broadcast loops and their
  XAUTOCLAIM, and the Mongo,
  Kafka and Redis Streams health checks) is WARNING on each failure, and one ERROR once it has been failing for 30 seconds
  (`OUTAGE_ERROR_AFTER_MS`, about as long as a Python consume loop takes to escalate), with `down_ms`. A success ends the
  outage; the next one alerts again (`libs/utils/outage-level.ts`). The Redis client's `ready` event ends its outage at once;
  when no `ready` came, 30 seconds without a failure also ends it. The checks and loops see each success, so a check run only
  every 30 seconds or more still adds its failures up to one outage. The crawling worker and the connector schedule sweep write
  only the first WARNING and the one ERROR of a lost connection to their job store; any other error of theirs is ERROR each time.
- **The janitor** (`libs/services/janitor/runner.ts`) tries a failed task again on a later tick. `Janitor tick failed`,
  `Janitor batch failed; it resumes from its cursor` and `Janitor task skipped: the data retention settings could not be read`
  are at `levelFor(error_class)`, with `task`, `error_class`, `error` and, for the settings store, `reason` (`timeout` or
  `unreachable`): an outage is a WARNING on each try, our own bug an ERROR. Settings that cannot be decrypted are
  `misconfigured`, an ERROR. Before setup the skipped line is DEBUG.

## Indexing

The indexing consumers (Redis Streams and Kafka, `app/services/messaging/*/indexing_consumer.py`, and the PostgreSQL broker's
`PgMessagingConsumer(indexing=True)`) open a `RecordTimeline` (`app/utils/indexing_timing.py`) for each delivery that reaches a
record, and write **one** `index.end` line when it ends, in the `finally` after the releases. P8's `bound_message` gives it the
delivery's ids on Redis and Kafka; on PostgreSQL the line is written in the root the delivery ran in (the envelope's request id,
or the one minted for an envelope without one), binds its org and notes `record_id`, `event_type` and `connector_id` from the payload.

| Event | Level | Fields |
| --- | --- | --- |
| `index.end` | see below | `outcome` (`success`, `skipped`, `failure`), `disposition` (`ack`, `retry`, `dead_letter`), `reason`, `attempt`, `tier`, `duration_ms`, `record_id`, `event_type`; timings `wait_slot_ms`, `held_ms`, `pre_parse_ms`, `parse_wait_ms`, `parse_ms`, `post_parse_ms`, `stages` (busy time per step, largest first, steps under 50 ms left out), `slow_steps`, graph totals (when the record made a graph call) `graph_calls`, `graph_ms`, `graph_server_ms`, `graph_pool_ms`, `graph_loop_late_ms`, `graph_client_ms`, `record_reads` (milliseconds to 0.01; `GRAPH_CALL_METRICS=off` omits them); what was learned on the way: `extension`, `mime_type` (as the file-type registry knows them, else `unknown`: never the text of a name or a MIME parameter), `size_bytes`, `blocks`, `chunks`, `failed_batches`, `page` (an OCR page), `block_group` (the block group a failure was in), `duplicate_of` (the shared virtual record id; absent while the twin is still being indexed), `timeout_s`, `phase` (`enrichment`, `after_indexing_complete`), `code` (a hand-back's type), `late_seconds` (the message's age when it ran past the envelope's signature age: it had only waited in the broker, was opened in time before, or shadow mode let it run, see `docs/org-context.md`), `pool` (the slot a parse-slot wait ran out on), and for a stage job `stage`, `job`, `stage_outcome` (`completed`, `retry`, `paused`, `failed`), `stage_attempt` and, for a superseded run, `owner_attempt` (the attempt that owns the state now), and for a state a newer release owns, `foreign_status` (the status it wrote); for an exception, the `log_failure` fields and `cause_type` |

Levels and outcome:
- `ack`: `success`, or `skipped` when the handler noted a skip (`reason`: `duplicate`, `already_indexed`, `replayed` (an exact
  replay of a delivery that completed the record), `not_found`, `in_trash`, `stage_moved`, `no_stage_state`, `connector_missing`,
  `connector_inactive`, `parse_now_refused`, `folder`, `unsupported_type`, `too_large` (a file too large to read), `metadata_file`, `code_file_skipped` (a generated or oversized code file), `no_virtual_record_id`, `stored_content_missing` (a vector-only reindex whose stored blocks could not be read; the
  record is marked failed, and `index.blob_read_failed` says why), `nothing_to_rerun` (a stage re-run that dispatched no job: a
  newer release owns the revision, or every stage was current), `duplicate_envelope` (PostgreSQL)). INFO.
- A stage delivery that did no work is `skipped` with `reason`: `stale` (its revision is gone), `unchanged` (inputs and output already
  current), `duplicate` (the job was already settled), `not_applicable` (the stage did not apply), `foreign_state` (a newer release
  owns its state), `superseded` (another run took the state over; the run's result was not recorded). INFO.
- Handed back without an attempt counted: `skipped`, `retry`; `reason=requeued` is WARNING (waiting on capacity), or the level the
  hand-back asks for (a paused stage job that wakes into the same outage is DEBUG), `contended` INFO.
- Put back in line until its source's rate limit resets (a content fetch answered 429 with `Retry-After`): `skipped`, `ack`,
  `reason=rate_limited`, INFO; DEBUG for a record of a connector its source paused, which is not fetched at all (the pause itself
  is one INFO line when it starts, and one with the count once the worker next sees it has ended).
- A failure that will be retried: `failure`, `retry`, at WARNING whatever its class. The dead-letter line is the ERROR.
- Dead-lettered: `reason=terminal` (the content: a corrupt, password-protected or unsupported file) at the class's level, WARNING for
  a user's file; `attempts_exhausted`, `backstop` (handed back too many times) and `unfinished_attempts` (a crash loop) are ERROR:
  a human reindexes the record. Kafka with no retry tracker commits the failure: `dead_letter`, `reason=no_retry_tracker`.
  On PostgreSQL the hand-back backstop does not drop the row: it nacks it as a failed attempt (`retry`, `reason=backstop`,
  WARNING), and the delivery limit dead-letters it later (`attempts_exhausted`, ERROR). A hand-back that names itself
  (`give_up_label`, a same-bytes skip that cannot finish) is the exception: it is dead-lettered at the backstop
  (`dead_letter`, `reason=backstop`, ERROR), with no later retry. A terminal failure there keeps the
  specific reason `_process` found (`envelope_rejected` with `code`, `unparseable`, `no_handler`) instead of `terminal`, at ERROR
  like the other non-content dead-letters.
- `shutdown` and `cancelled` are INFO, and so is a record deleted while it was being indexed. A delivery cancelled before a
  broker call confirmed its settlement is `disposition=retry` (it is redelivered), `success` when the record was already
  indexed; one cancelled after a confirmed ack keeps `ack`. A source that refused the item
  (its 4xx with a stored reason) and ended the record as terminal is `reason=source_refused` at its class's level, WARNING; a
  retried or exhausted refusal keeps its retry reason.
- A branch that leaves the entry pending (`requeue_failed`, `count_failed`, Redis's `no_retry_tracker`, and `ack_failed` when the
  replacement was sent but the original's ack failed) is `disposition=retry` whatever the handler reached.
- `disposition=ack` on Kafka under fair scheduling records the local settlement (the offset marked done on the commit
  watermark), not that Kafka committed that offset: an earlier offset still in flight holds the watermark back, and a restart
  before it advances can read the offset again (the redelivery is deduped).
- `reason=claim_lost`: the delivery no longer owns its message, so nothing was settled. On PostgreSQL the ack, nack or dead
  update matched no row (a newer claim of it exists); on Kafka the partition was revoked under it (also after a hand-back's
  replacement was published, or when a give-up had already told the sink: then it is not `dead_letter`).
- `reason=nack_failed` / `dead_letter_failed` (PostgreSQL): the nack or dead update raised, so nothing was settled; the error
  propagates and the expired claim hands the row out again. `index.end` keeps the record's own exception. WARNING; an indexed record
  stays `success`.
- `reason=queued_copies_release_failed`: the record finished (or was already indexed), but its queued copies could not be
  released; the delivery is retried so the redelivery can release them.
- `phase=after_indexing_complete`: a timeout in the bookkeeping after `INDEXING_COMPLETE`, not the record's budget (`timeout_s` is
  only written when that budget ran out). A timeout raised inside the handler before `INDEXING_COMPLETE` has neither.
- `timeout_s` is the record's configured processing budget. The embedding stall timer (`RecordProgress`) can end the same
  budget earlier; its `embed cut (stall)` line says so, and `duration_ms` is the time the attempt ran.
- The ack or commit failed after the record was indexed (`reason=ack_failed` or `commit_failed`): `success` (or `skipped`,
  for a delivery the handler skipped), `retry`, WARNING; the redelivery is deduped. No attempt is counted and nothing is
  re-published for it. A handler that raised after `INDEXING_COMPLETE` is still a `failure` when the settlement of its retry then fails. An ack that fails while dead-lettering leaves the entry pending: `retry`, `reason=ack_failed`.
  On Kafka in FIFO mode, a dead-letter whose commit fails (`reason=commit_failed`) is read again, so the sink can be told twice,
  which is harmless; an `attempts_exhausted` one comes back with a fresh attempt count. Under fair scheduling it is not
  read again: the next commit covers its offset.
- A failure with no exception and no class is WARNING, except the dead-letters above (`unfinished_attempts`, `backstop`),
  which stay ERROR.
- `error_class` is `classify_error`'s, except that a `DocumentProcessingError` whose direct cause is a programming error
  (`KeyError`, `AttributeError`, `TypeError`, `NameError`, `AssertionError`) is `internal`: a bug in our parse code. A library that
  wraps its own `KeyError` (docling on a zip renamed `.docx`) stays the user's content, `bad_request`. Retries do not read this.
- No `error_message` when a link of the chain, or a member of an exception group in it, is a content error or a pydantic
  `ValidationError` (`error_class.quotes_content`): the processor copies the parser's text, which quotes the file name, and a
  validation error quotes the message's values. A page fan-out keeps the `page` of the first page that failed. The stack written at ERROR then shows each exception as `Type: <message omitted>`.
- `INDEXING_TIMING_LOGS=false` silences only `index.slow_step`; the timing fields stay on `index.end`.

Rules for the code on the path:
- Inner layers (the record handler, the event processor, the processor, the sinks, the stage worker) raise what they cannot handle
  without logging it, and `indexing_timing.note(...)` what the line should say. The consumer notes `disposition` and `attempt`
  only after the broker call (XACK, re-queue, commit) returns, and reason codes, never free text.
- `tests/unit/core/test_indexing_log_once.py` lists the `except` blocks on the path that may still log and raise.
- A stage job (`StageJobHandler`) notes `stage`, `job` and `record_id` on the delivery's timeline: one `index.end` per stage delivery.
- A double failure (the status write fails after the record failed) re-raises the record's error `from` the status-write error, so
  that line's `cause_type` and stack come from the status write.

Other lines on the path, each once:

| Event | Level | When |
| --- | --- | --- |
| `index.slow_step` | WARNING | a step ran past `INDEXING_SLOW_STEP_SECONDS`; `step`, `duration_ms`, `threshold_ms`, `detail`, `record_id`; at most three per step per record |
| `index.parse_fallback` | its class's level: WARNING; ERROR for `misconfigured` (an API mismatch between indexing and Docling, or a refused service token) | Docling could not parse the PDF or could not be asked, and the PdfPlumber path runs next. `parser=docling`, `reason` (Docling's `errorCode` in lower case such as `parse_failed`, `parse_timeout`; `invalid_input`, `too_large`, `unreadable`; `unavailable`), `status` (Docling's HTTP status, when it answered), and the `log_failure` fields without `error_message`. `unavailable` also covers a 5xx or a 429 without `Retry-After` that outlived the retries and a connection lost mid-answer (Docling answers a file it cannot parse with a 422 and its code, never a 5xx); `error_class` then says which. Only a client-side request error (ours, such as a wrong URL scheme) has no `reason` |
| `service.health_check_failed` | its class's level: WARNING for an outage (refused, dropped or timed out), ERROR for our bug | a BaseServiceClient's recovery probe (Docling, parsing, extraction) failed while its breaker was open; `upstream` (the service name), no text (httpx's can quote the URL) |
| `service.call_failed` | WARNING (`unavailable`) for a connection dropped mid-answer (`ReadError`, `RemoteProtocolError`); ERROR (`internal`) for any other request error the client does not retry (a wrong URL scheme, a header httpx refuses) | a BaseServiceClient call failed without a retry or a breaker count; `upstream`, `operation`, `error_type`, no text. The caller's own line (`index.parse_fallback`) keeps its level |
| `index.download_fallback` | WARNING | the signed-URL download failed; the connector stream is tried next (no text: it can carry the URL) |
| `index.dependency_unavailable` | INFO; WARNING once the record has waited 15 minutes | a record was handed back, with no attempt used, because a service it needs (the parsing service, or Docling) is unavailable: `record_id`, `dependency`, `waited_s` (since the outage began), `next_wait_s`, `cause_type` (`waited_s` counts from the start of this outage, carried in the message) |
| `index.requeue_failed` | WARNING | the re-queue of a failed or handed-back record failed; it stays pending (no text) |
| `index.ack_failed` | WARNING | Redis: the replacement was sent, but the original's ack failed; it stays pending and is deduped when redelivered (no text) |
| `index.count_failed` | WARNING | Redis: the retry tracker could not count the failed attempt; the entry stays pending (no text) |
| `index.commit_failed` | WARNING | Kafka: the offset commit failed (no text) |
| `index.status_write_failed` | WARNING | the record's FAILED or QUEUED status could not be written; the record's own error is still raised |
| `index.post_ack_failed` | WARNING | Redis: cleanup after a successful record's XACK raised |
| `index.retry_clear_failed` | WARNING | the retry tracker could not clear a settled delivery's count; the settlement stands (`tracking_id`) |
| `index.blob_read_failed` | WARNING | a vector-only reindex could not read the stored blocks; the record is marked failed |
| `index.ack_failed` | WARNING | Redis: the XACK of a dead-letter failed; the entry stays pending (no text; `index.end` keeps the record's own exception) |
| `index.dedup_normalize_failed` | WARNING | HTML could not be normalised for duplicate detection; the raw bytes are hashed instead (no text: it can carry the document) |
| `index.task_failed` | per class | a processing task ended with an exception nobody handled; DEBUG for one already written (by `index.end`, `index.requeue_failed` or `index.commit_failed`) |
| `stage.abandon_failed` | WARNING | a dead-lettered stage job could not be marked FAILED (no text when it quotes content) |
| `stage.follow_up_failed` | WARNING | a failed stage's follow-up hook (releasing queued copies) could not run |
| `stage.force_answer_failed` | WARNING | a forced stage run ended, but the note that its request is answered could not be written: another copy of its job may run the stage again |
| `stage.run_failed` | WARNING | a stage failed after another worker took its job over (`reason=superseded`): the failure's only trace |

On Redis and Kafka, deliveries that end before the timeline opens write no `index.end`: an unparseable message (a WARNING, the
sink's `Discarded an unparseable message` ERROR, and on Kafka also `Dead-lettered`), a backoff wait cut short by shutdown, a pending
entry that is no longer ours, a record already claimed in this process (DEBUG). PostgreSQL opens the timeline before it decodes the
message, so an unparseable message there is one `index.end` (`dead_letter`, `reason=unparseable`); the sink's line is DEBUG.

`blob_storage.py`, the Excel parser, the parse pool and VLM OCR are on that list too: they raise without logging, and log only on a
branch that carries on (a retry attempt, a fallback, a `None` for a caller that can do without). The guard reads both `except`
blocks and `if` branches, so a status check that logs the answer and then raises it is caught too. A storage answer's body is
carried on the raised error (`StorageRequestRejectedError.detail`) or written at DEBUG, never logged at ERROR before the raise.
Still written before the raise, as the parse pool's own events at INFO and WARNING, not the record's: a worker replaced for its
memory or time limit (INFO), and one that died or used up its CPU time (WARNING). VLM OCR notes a document none of whose pages it
could read at INFO. Known limitation: the other parsers and `docling_processor` can still log their own lines before `index.end`.
docling's own loggers can print the file name.

The background passes below write their failure through `log_failure`, at its class's level: an outage of the graph, the vector
store or storage is a WARNING on each pass, our own bug an ERROR with its stack. Other background loops keep their own lines.
The connector sweeps write one line per failed org (`connector_sweep.org_failed`, bound to the org, no text); the tick's own
line is then DEBUG, as it is raised from that org's error.

| Event | Level | When |
| --- | --- | --- |
| `named_entity_sweep.pass_failed`, `named_entity_completion.pass_failed`, `entity_index_rebuild.tick_failed`, `vector_membership_backfill.tick_failed`, `property_projection_sweep.pass_failed`, `code_edge_reconcile.sweep_failed`, `connector_sweep.tick_failed` (`sweep`), `connector_sweep.org_failed` (`sweep`), `janitor.tick_failed` (`janitor_task`), `janitor.batch_failed` (`janitor_task`, `consecutive`; it resumes from its cursor after a backoff), `record_title.flush_failed` | its class's | a pass failed; the next one runs as planned (no text: a driver's message can carry a host, a query or content) |
| `index.abandoned_release_failed` | its class's | a copy this run no longer needs could not be released; its mapping row stays for the orphan sweep (no text) |
| `membership.repair_request_failed` | its class's | a connector walk could not be asked for after a membership write failed; the stale marker is redone anyway (no text) |
| `blob.metadata_read_failed` | its class's | reconciliation metadata could not be read, and the caller goes on without it (no text: it can carry the signed URL) |
| `excel.header_generation_failed`, `csv.header_generation_failed` | its class's; a refused model key ERROR once per org and hour (`model_key_level`) | generic column names stand in for the table's headers (`fallback`, `columns`; no text: the prompt holds cell values) |
| `csv.header_detection_failed` | as above | the table is read as having no header row (`fallback`; no text, as above) |

A record a repair gave up on is one WARNING, not an alert: it is healed when the record is next indexed.
`points_repair.given_up` (still no vector points after its re-index; reported once per content revision, remembered with the
repair's state so a restart does not report it again, and kept in the process until that state write lands; the marker is
kept as long as the record's revision is among the last 5,000 the repair tried (`TRIED_CAP`), so a record dropped from
that list and later found without points again is reported again), and
`giving up on record` from `named_entity_completion`, `named_entity_persist_retry` and `duplicate_reconcile`. A points repair
pass that newly gives up on `POINTS_REPAIR_ALERT_GIVEN_UP` (20) records or more writes one ERROR,
`points_repair.given_up_surge` (org and count): that is a loss of vector data, not one record's content.

## Agent loop events (Python)

One chat turn is reconstructable from these lines; each carries the bound `org_id`, `user_id`, `conversation_id`,
`agent_id` and (inside the run) `run_id`.

| Event | Level | Fields |
| --- | --- | --- |
| `agent_turn.end` | INFO; WARNING for `max_turns` and for an error no other line reported; `level_for(error_class)` for a pre-loop rejection | `stop_reason`, `end_event`, `turns`, `tool_calls`, `tool_errors`, `llm_calls`, `tokens_in`, `tokens_out`, `cache_read_tokens`, `cache_write_tokens`, `cache_write_1h_tokens` (all three left out when no call reported cache counts), `duration_ms`, `model`, `mode`, `spans` (when `PIPESHUB_CHAT_TIMING` is on, the default), `error_class`, `code` |
| `agent_turn.failed` | `log_failure` policy | a turn that crashed (before `agent_turn.end`, which is then INFO) |
| `llm_call.end` | INFO; DEBUG for a failed attempt. `llm_call.retry` or `llm_call.failed` reports a failed attempt; for a client disconnect, `agent_turn.end` with `stop_reason=client_disconnect` reports it. | `source`, `provider`, `model`, `duration_ms`, `tokens_in`, `tokens_out`, `cache_read_tokens`, `cache_write_tokens`, `cache_write_1h_tokens`, `tokens_uncached` (left out when the provider reported no cache counts), `finish_reason`, `tools_offered`, `tool_calls`, `attempt`, `outcome`; on failure `error_class`, `error_type`, `status` |
| `llm_call.retry` | WARNING | `attempt`, `max_attempts`, `status`, `error_class`, `delay_ms` |
| `llm_call.failed` | `log_failure` policy | `turn`, `error_class`, `error_type`, `error_message` |

- `stop_reason`: `done`, `awaiting_input` (a clarifying question or an approval card), `max_turns`, `guardrail`, `cancelled`
  (the user pressed Stop), `client_disconnect` (the Node to Python connection dropped; Node keeps a run going when the browser
  leaves, so a closed tab ends `done`), `error`. `end_event` is the agent library's exit (`agent_complete`,
  `agent_complete_partial`, `agent_complete_after_max_turns`, `agent_failed`, `llm_call_failed`, `guardrail_blocked`,
  `turn_blocked`, `agent_blocked`, `agent_cancelled`, `context_budget_exceeded`, `task_complete`). `code` is the error code the
  client received.
- `llm_calls` and the token totals sum the request's usage ledger: every model call through the request's transports plus tool-made
  calls that report usage (grep generation, entity linking). Failed calls report no usage, so `llm_calls` need not equal the number
  of `llm_call.end` lines.
- A provider 401/403 on a model call is `misconfigured` (the key was refused), not `auth_expired`. In SaaS the key is mostly the
  customer's own, so every `log_failure` line whose exception chain holds a provider's refusal of the key (an OpenAI- or
  Anthropic-style 401/403, LiteLLM's included, or the agent transport's `TransportError` 401/403) and that passes no
  `level` is ERROR the first time for the org within an hour and WARNING after (`error_class.model_key_level`), whichever
  call site writes it: `llm_call.failed`, `structured_llm.failed`, the parser, OCR, extraction and search lines alike. That is
  one alert per org and hour in each process (the gate is `log_once`'s, process-local; each service worker and replica keeps
  its own), which still catches a key of ours. A `misconfigured` failure that is not a model key (a refused service token)
  keeps its ERROR every time.
- A model failure the transport named without an HTTP status takes the class its status would have given
  (`llm_error_class`): a content filter, a context that does not fit, or a model that cannot take tools `bad_request`; a
  used-up balance (`insufficient_quota`) `rate_limited`; a model the endpoint does not have `not_found`. Each is WARNING:
  the customer's model or account, which only the workspace admin can change. A used-up balance is not sent again within the
  call, although it answers 429: waiting a few seconds never refills it. The caller still gets the outage it got before, so
  indexing pauses the record without spending an attempt (one WARNING per pause) and finishes it once the balance is topped up.
- `duration_ms` on a bridge's `agent_turn.end` counts from the bridge start; on a route exit (agent route) it counts from the request.

## Tool calls and MCP (Python)

`ToolExecutor.call_tool` binds `tool`, `tool_call_id` and the tool's `log_ids` (`mcp_server_id` or `toolset_id`) for the whole
call, so every line logged while a tool runs (approval gate, action, MCP client) carries them. A sub-agent the call starts
(`agent_tool`, `handoff`, `best_of_n`, a detached spawn) inherits them; the children of a `spawn_agent` batch, launched before
the calls are dispatched, bind their own call's `tool` and `tool_call_id`.

| Event | Level | Fields |
| --- | --- | --- |
| `tool_call.end` | success and skipped INFO; failure at `level_for(error_class)`, WARNING when unclassified; parked for approval DEBUG | `kind` (builtin, mcp, openapi, sub_agent), `outcome`, `deny_reason` (on `reason=denied`: rule, default_rule, unattended, rules_unavailable, approval_busy, approval_not_saved, consecutive_failures, middleware_error), `reason` (exception, tool_error, bad_args, malformed_args, unknown_tool, denied, declined, expired, unavailable, duplicate, awaiting_approval, blocked, server_error, stopped, cancelled_before_execution), `error_code` (on a failed result: unavailable, timeout, rate_limited, auth, not_found, invalid_call, or failed when the tool named no reason), `error_class`, `error_type`, `status`, `mcp_reason`, `duration_ms` (the run, without an approval wait) |
| `tool.blocked` | WARNING, once per streak | `tool_path`, `consecutive_failures`, `kind` (`failures`: the calls kept failing, the tool is blocked; `outage`: its service was unavailable, the tool is paused) |
| `mcp.connect.end` | success DEBUG, failure INFO | `mcp_server_id`, `transport`, `mode`, `protocol_version`, `outcome`, `error_class`, `mcp_reason`, `status`, `error_type`, `cause_type` (the innermost cause's type), `duration_ms` |
| `mcp.retry` | WARNING; `reason=renegotiate` INFO | `mcp_server_id`, `op` (connect, list, call), `reason` (token_refresh, resend, relist, renegotiate), `error_type` |
| `mcp.discover.end` | a failure at its class's level, INFO for a sign-in failure with `source=listing`; skipped (`reason=no_attached_tools`, `listing_deadline`) WARNING | `mcp_server_id`, `outcome`, `error_class`, `mcp_reason`, `error_type`, `source` (turn, listing), `reason` (when skipped), `duration_ms` |
| `mcp.result.schema_mismatch` | WARNING (the result is kept) | `error_type` |
| `mcp.redirect_refused` | WARNING (the call fails with a blocked-URL error) | `mcp_server_id`, `target_host` |
| `mcp.session.ended` | WARNING, when a closed connection had a recorded cause | `mcp_server_id`, `error_type` |
| `mcp.load.end` | INFO, once per turn | `servers`, `servers_loaded`, `tools_listed`, `failed` |
| `mcp.instance_tool_rules_not_removed` | `log_failure` at WARNING (the server's delete goes on) | `mcp_server_id`, `error_class`, `error_type` |
| `openapi.retry` | WARNING | `status`, `reason` |
| `tool_approval.run_failed` | DEBUG in practice: the executor already logged it | `error_class`, `error_type` |
| `mcp.route.failed`, `toolset.route.failed` | the failure's class's level | `op` (the step), `error_class`, `error_type`, `error_message` (our own errors only; not for a provider or factory call), the bound ids |

- **Routes** (`api/routes/mcp_servers.py`, `toolsets.py`, `api_toolsets.py`): a request's failure is on its `http.request.end`, with
  `mcp_server_id`, `toolset_id` or `agent_id`, `reason`, and no server or provider text. `*.route.failed` is only for a step the route
  swallows and goes on without (counting a toolset's users, cancelling a refresh task). An MCP listing writes one
  `mcp.discover.end source=listing` per server it couldn't list (INFO when it only needs a sign-in); `source=turn` is a chat
  turn's. `toolset.route.failed op=load_instances` also appears on agent chat requests (`get_authenticated_toolsets`). An OAuth
  callback's failure is on the line with `outcome=failure` and the body's `error` code as `reason`; a provider's `error=` is
  `reason=provider_error` with `oauth_error` (a code RFC 6749 or OpenID Connect defines, else `other`) and is never ERROR.
  The connector OAuth callback (`connectors/api/router.py`) does the same for its token exchange (`reason=server_error`, no text:
  the error can quote the token URL's query or the provider's answer), a provider's `error=`, and an unknown connector
  (`reason=instance_not_found`). Once the caller is allowed the connector, the line carries `connector_id` and `connector_type`;
  a missing or unreadable OAuth configuration is then `misconfigured` (`reason=config_not_found`, `oauth_config_fetch_error`).
  A callback that is not for the sign-in in progress (a stale or replayed state, a used code, or a code another callback
  claimed: `OAuthStateError`) is `bad_request` at WARNING on both the connector and the toolset callback, as on the MCP
  one; so are the connector callback's missing `code` or `state` (`reason=missing_parameters`) and a state it cannot
  decode or that is not a string `state` and `connector_id` (`reason=invalid_state`, no text), and a toolset callback
  state that cannot be decoded or is not a string `state`, `instance_id` and `user_id` (`reason=OAuthConfigError`). The toolset callback's line carries `toolset_id`
  (and `agent_id` for an agent's sign-in) only once the instance is found for the caller: the state is the caller's own text.
  Both callbacks class their token exchange's failure as a refresh classes the same answer
  (`credential_refresh_log.token_endpoint_error_class`): an unusable token URL, a 2xx answer that is not a token or whose
  `error` is neither a dead grant nor busy, and a token field that cannot be parsed are ERROR `misconfigured`. A 2xx answer
  that refuses the code itself (Slack `invalid_code`, `code_already_used`; GitHub `bad_verification_code`), which only a code
  exchange can get, is the user's stale or wrong code: WARNING `bad_request`.
  A successful sign-in is that line with `outcome=success` and `has_refresh_token`. No field of the provider's token answer
  (scopes, `uid`, `account_id`, `team_id`, `token_type`) is logged: the route serves every connector and can't tell an opaque
  id from a login.
- **Agent routes** (`api/routes/agent.py`, everything but chat): the request's line carries `agent_id` (the path's, or the new
  agent's on create) or `template_id`, and `shared_with_org=true|false` when a create or an update shares or unshares the agent.
  A failure of ours is a 500 raised from its cause (`_route_failure`), classed by the cause and without the store's text. The store
  refusing the caller's values is a 400 at INFO: a schema rejection of the agent or template document a create or an update writes
  from the body (`reason=schema_rejected`, counted by `record_schema_rejection`), or a cause classed `bad_request` (a database data
  error). A schema rejection of a document the route built (a permission edge, a tool node, a template's copy) is our drift: a 500
  at ERROR, `reason=schema_rejected`, counted too.
  `agent.route.failed` (`log_failure`, no text) is a step the route goes on without: `op=attach_mcp_server` (`mcp_server_id`; the
  create answers `partial_success`), `cleanup` (`collection`, `nodes`; tidy-up after a failed save), `rollback`, `enrich_models`,
  `size_knowledge_limit`, `remove_mcp_credentials`, `cancel_refresh`, and in the readiness check `read_action_owner` (`instance_id`; the action then reads as `unknown`). `agent.skill.skipped` (INFO, `reason` unknown, not_owned or
  inactive, `skill`) is a skill a save named but could not link; `agent.model.unknown` (DEBUG, `model_key`) and
  `agent.model.default_effort_ignored` (INFO, `model_key`, `error_type`) are read-time notes. `agent.audit` (INFO, `action=create`,
  `agent_id`, `created_via` `ui` or `chat`, and for an agent drafted from a chat `source_conversation_id`) records a created agent;
  who created it, and in which org, are the line's `user_id` and `org_id`, and no name, prompt or handle is logged. A graph provider that answers an
  outage with None or `[]` still reads as "not found" or an empty list there.

- Every tool call has exactly one `tool_call.end` at INFO or above, whatever the exit: run, raised, denied, blocked, malformed,
  duplicate, skipped by Stop before it ran, or a parked call once its card is settled. A card never answered leaves only the DEBUG line.
  A call the executor never reached has none: when the turn's event stream or checkpoint store fails first, the turn fails and
  `agent_turn.failed` reports it. The success line at
  INFO is an agreed exception to "no more INFO": it is the one line per unit of work that says which tool ran, for whom, how long.
- A tool hands a failure to the executor as `ToolOutput(cause=exc, end_fields={...})` or raises; it never logs and returns.
  The executor logs it once (`log_failure`, so the stack prints only for `internal` and `misconfigured`). Calls that fail with one
  shared exception (a shared MCP listing, a memoised lookup) each keep their line at their own level, and the stack prints once:
  when `error_class.logged_level(exc)` says it was already written at that level, the line is a `log_event` with the error fields.
- Tool, MCP, OpenAPI and OAuth failures never log the error's text (`include_error_text=False`): a server's answer can quote the
  arguments. A refused redirect logs only the target's host, and an ended MCP session only the cause's type. Nor a STDIO server's stderr: it can echo earlier calls' arguments and its environment. What the model sees (`ToolOutput.error`, an `isError` result, an HTTP body) is never a field. That text keeps the API's own words, which the model needs to correct its call. Before the model, the tool card, the
  transcript and the trace get a failed output, `ToolExecutor` masks what it can recognise as a credential, on a best-effort
  basis: known token shapes and `name: value` pairs in its text (`redact_secrets_in_text`), and the value under a
  credential-named key in its data (`password`, `apiKey`: the same name rule). A credential with no known shape, outside
  such a name, is not caught. A tool that answers a soft failure as a success builds its payload with `error_data(exc)`, which
  masks its text the same way.
- `mcp.connect.end` (like `llm_call.end`) is an operation record: it stays at INFO when it failed, and the layer that retries or
  gives up (`mcp.retry`, `mcp.discover.end`, `tool_call.end`) logs the severity.
- `app.agents.mcp.failure.mcp_error_class` maps an MCP failure: `classify_error` first, then what its `MCPFailureReason` means; a
  server's JSON-RPC error is `bad_request` (invalid request, params or method) or `upstream_5xx`.

## Agent wiring (Python)

Approvals, sub-agents and the build of each turn's agent. Every line carries the bound `org_id`, `user_id`, `conversation_id`,
`agent_id` and `run_id` (the turn's); a sub-agent's lines also carry `agent_run_id` (its own run) and `parent_run_id` (the run
that spawned it: the turn's `run_id` for a child of the root, the parent's `agent_run_id` deeper down). So `run_id=X` finds the
whole spawn tree, `agent_run_id=C` one child, and `parent_run_id` rebuilds the tree.

| Event | Level | Fields |
| --- | --- | --- |
| `agent.build.end` | INFO, once per turn (`PipesHubAgentFactory.create`) | `mode`, `loop`, `tools`, `tools_registered`, `toolsets_failed`, `tool_disclosure`, `toolsets_grouped`, `toolsets_pinned`, `domain_agents`, `code_execution` (enabled, disabled, unavailable), `sandbox_network`, `has_knowledge`, `skills`, `duration_ms`: counts and enums, never names |
| `code_execution.unavailable` | WARNING, once per process | `error_type` (the deployment's `SANDBOX_MODE` can't be used) |
| `toolset.load_failed` | `log_failure`, no error text; `not_authenticated` is `auth_expired` (WARNING) | `toolset`, `outcome`, `reason` (not_authenticated, error) |
| `toolset.group_failed`, `tool.build_failed` | `log_failure` | `toolset` / `tool` |
| `toolset.client.retry` | WARNING | `toolset`, `attempt`, `max_attempts`, `error_type`, `delay_ms` |
| `intent.fallback` | INFO when the run's own layer already logged the failure (`end_event` in `turn_log.LOGGED_BY_THE_LAYER`); else WARNING | `reason` (run_failed, empty, error), `end_event` |
| `tool_approval.requested` | INFO; a card that couldn't be saved WARNING | `approval_id`, `source` (mcp, toolset), `kind`, `personal`, `outcome`, `reason=not_saved` |
| `tool_approval.answered` | INFO, exactly once per answer; `reason=other_user` WARNING (`error_class=forbidden`); a claim that failed is `log_failure` | `approval_id`, `decision` (approved, declined, expired, already_answered, refused, unavailable, claim_failed, ignored), `reason` (other_user, other_conversation, not_found, in_progress, tool_gone, stopped, not_resumable), `remember`, `remembered` (saved, not_allowed, block_kept, failed), `ran`, `status` (completed, failed, blocked), `tool`, `tool_call_id`, `mcp_server_id` or `toolset_id` |
| `tool_approval.rules_unavailable`, `tool_approval.rule_not_saved`, `tool_approval.outcome_not_kept` | `log_failure` when the store raised; WARNING `error_class=unavailable` when it said no | `source` / `rule`, `step` / `approval_id` |
| `sub_agent.end` | INFO, once per child (`AgentRuntime.run_child`) | `agent_run_id`, `parent_run_id`, `role`, `spawn_depth`, `team_id`, `outcome` (success, partial, failure), `end_event`, `error_class`, `error_type` (raised), `turns`, `duration_ms` |
| `sub_agent.detached_failed`, `sub_agent.failed` | `log_failure`, no error text (a failed prerequisite's quotes the child's error) | a detached child that couldn't run; a best_of_n candidate that raised |
| `middleware.failed` | `log_failure`, no error text | `middleware`, `context` (the hook context's type); a fail-closed pipeline also denies with `deny_reason=middleware_error` |
| `orchestrator.dispatch.end` | INFO; `orchestrator.dispatch.failed` `log_failure` (falls back to LLM dispatch) | `steps`, `outcome` |
| `turn_scope.check_failed`, `prefetch.failed` (no error text), `agent_turn.cleanup_failed` (`step`) | `log_failure` | the turn carries on |
| `repo_instructions.resolve_failed` | `log_failure`, no error text; a timeout is `timeout` | the repo-instructions refresh failed or timed out and is retried on the next refresh, at most 3 times per run |
| `repo_instructions.fetch_failed` | `log_failure`, no error text; content that is unavailable is `unavailable` (WARNING), at most 3 times per file per run | `record_id` |

- An approval answer is logged once whatever happens next: on the decided path the line is written first in `_settle`'s `finally`,
  before the outcome is kept and before the card's row is shown, so Stop or a client disconnect while the approved call runs is
  `decision=approved ran=true status=failed reason=stopped`. Join the asking turn and the answer by `approval_id`; the call's own
  line is `tool_call.end` (`tool_call_id`). The call's arguments are never logged.
- A spawn the library refuses is the spawn call's `tool_call.end` at WARNING, no stack: `reason=max_spawn_depth`, or
  `reason=dependency_failed` for a failed prerequisite and for the batch's validation errors (duplicate task_id, self-dependency,
  unknown dependency, unresolved tools, cycle), both `error_class=bad_request`.
- A domain agent (`AgentTool`) whose child failed shows as `tool_call.end reason=sub_agent_failed` with the child's class; a
  `spawn_agent` call returns its child's result as content, so its `tool_call.end` is a success and the child's failure is on `sub_agent.end`.
- A long-lived task first started inside a child keeps that child's `agent_run_id` (for example an MCP session's reader that a
  child's call opened) (inferred). Programmatic dispatch binds its synthetic call ids (`programmatic_spawn_<step>_<hex>`) as the
  children's `tool_call_id`; they have no `tool_call.end`.

## Model calls outside the agent loop (Python)

A model provider puts its response body in the exception message, and the body can echo the prompt, the document or the
account's email. So a failed model or embedding call is never logged with its text: the line that handles it calls
`log_failure(..., include_error_text=False)` (class, type, the site's ids, a text-free stack at ERROR), and a retry or skip note
names `error_type` instead of the error; some notes add `cause_type` (the innermost cause), so a missing `cause_type` does not
mean the error had no cause. Lines that only relay the error (log, then raise)
are not written: the handler above logs it once. An answer that does not fit the schema is `bad_request` (WARNING), not `internal`.

| Event | Level | Fields |
|---|---|---|
| `structured_llm.failed` | `log_failure` policy; a reply that does not fit the schema `bad_request` | `schema`, `attempt` (0 = the first call, n = reflection n) |
| `All N reflection attempts for <schema> failed` | WARNING | the summary after the reflections: each attempt's own `structured_llm.failed` line carries its class's level, and most callers fall back. The first reply's parse failure is a WARNING naming the schema and the error's type, never its text (it quotes the reply) |
| `llm_stream.failed` | `log_failure` policy | the no-tools chat answer; the SSE error event is still sent |
| `table_summary.failed` | `log_failure` policy | `parser` (`csv`, `excel`); a plain summary is used |
| `document_extraction.failed` | `log_failure` policy; a failure with no cause: `bad_request` (no usable answer) or `unavailable` (open circuit) | `record_id` |
| `extraction.fallback_failed` | `log_failure` policy | `kind` (`document`, `code`) |
| `document_classify.failed` | as `document_extraction.failed` | the extraction service's route; `org_id` from the call scope |
| `vlm_ocr.page_failed` | `log_failure` policy | `page`, `attempts`; the page is indexed empty, unless no page was read: then the document fails with the last error |
| `grep_generation.failed` | `log_failure` policy | `attempt`; an answer that does not parse is an INFO note with the parser error's `error_type`, and its commands are recovered from the raw answer |
| `record_extract.failed` | `log_failure` policy | `record_id`; the plain read is returned |
| `image_generation.failed` | `log_failure` policy | `provider`, `model`, `mode` (`generate`, `edit`) |
| `skill_index.embed_failed` | `log_failure` policy | `step` (`skill`, `bulk`, `query`), `count`, `total`; keyword search is used |
| `entity_index.upsert_failed` | `log_failure` policy | `batch_start`, `count` |
| `search.failed` | `log_failure` policy | the search's catch-all (a query embedding that was refused or could not be served lands here) |
| `parse.drain_answered` | WARNING for a parse cut at the deadline, INFO for one refused because the service was already stopping | the parsing service answered `/api/v1/parse` with the marked 503 (`X-Parsing-Draining: 1`, code `PARSE_DRAINING`) because it is stopping; `outcome` (`drained`, `refused_while_stopping`), `answer_seconds` (`PARSING_DRAIN_ANSWER_SECONDS`, on a cut parse). The indexing service sends the file again once and spends no attempt for it |
| `parse.failed` | `log_failure` policy | `provider`, `parse_ms`; the parsing service's catch-all. An error VLM OCR already logged (no page read) keeps this line at its level, without a second stack |
| `parse.refused_memory` | WARNING for `full` (at most one per 30 s), ERROR for `never_fits` (at most one per 10 min; throttled apart from the warning, so a warning never hides the terminal error) | `reason` (`full`, `never_fits`, `host_short` when only the host's memory shortfall keeps a quiet pod from holding it, or `make_way` for a request that gives way to one that has waited longer), `footprint_bytes` or `limit_bytes`, `min_limit_bytes`; the parsing service's memory guard refused a parse (429 or terminal 422). No file name, content or org id |
| `parse.would_refuse_memory` | WARNING, at most one per 30 s | `reason`, `footprint_bytes`; the guard in `observe` mode would have refused |
| `parse.memory_persistently_full` | ERROR, once per 10 min | `limit_bytes`, `used_bytes`, `price_bytes`; nothing runs and a measured price has been refused for 5 minutes on a pod that a fresh one of this size would hold: the file is admitted and `/health` carries `persistently_full` |
| `parse.memory_reclaim_slow` | WARNING, at most one per 30 s | `seconds`; the guard's reclaim of idle workers did not finish in time under the admission lock: the decision went on as if nothing was given back, so a pod that runs nothing answers 429 (no admission alone, no declined fallback) until a reclaim finishes (the slow reclaim is not cancelled; the next decision waits for that same one, since a new one would find the stopped worker's handle gone and return at once) |
| `pod_memory.setting_ignored` | WARNING | `setting`, `default`; `POD_MEMORY_HEADROOM_FRACTION` (finite, at least 0 and below 1) or `POD_MEMORY_HEADROOM_MIB` (finite, at least 0) was set to a value the guard refuses: the default is used |
| `parse.fallback_declined` | WARNING | `after` (`docling_failed`, `docling_unavailable`); the PdfPlumber fallback of a PDF found no memory headroom beside what Docling kept while the parse was alone in the pod, and runs anyway as it did before the guard (a 429 here would never clear). No file name, content or org id |
| `parse.admitted_unpriced` | WARNING, at most one per 30 s | `footprint_bytes`, `used_bytes`; a price that is only an extrapolation did not fit a pod that runs nothing: the parse runs as it did before the guard |
| `parse.docling_conversion_stuck` | ERROR, at most one per 10 min | `seconds`; Docling has reported a conversion in flight for ten minutes with nothing of ours running; `/health` carries `docling_stuck` |
| `parse.docling_models_unreported` | ERROR, at most one per 10 min | `used_bytes`; Docling did not report its models loaded for ten minutes on a pod whose reading is at least a loaded pod's base: the reading is taken as the truth (`/health` carries `docling_models_unreported`) |
| `docling.preload_failed` | ERROR | the Docling service could not load its PDF models before it answered (deadline or failure); it serves and `/health` reports `models_loaded: false` |
| `docling.parse_failed` | `log_failure` policy, no text; WARNING with `reason=abandoned` for a conversion that failed after its caller left | the Docling service's `/parse-pdf` catch-all. No record name and no error text: Docling's errors quote the file and the document. A lane wait answered 429 is not a failure line |
| `docling.health_check_failed` | `log_failure` policy | `DoclingService.health_check` raised (docling_main's `/health` then answers unhealthy) |
| `docling.start_failed` | `log_failure` policy, with the masked text | DoclingService could not start (docling_main's lifespan); uvicorn then prints its own startup-failure traceback and the process exits |
| `title_lookup.failed` | `log_failure` policy (`EntitySearchTimedOut` is `timeout`, a WARNING) | the lookup of records by name beside a search (route and knowledge-graph tool); the search answers without it |
| `search.records_gone` | WARNING | `records`; the vector store matched records the graph no longer has (deleted since they were indexed) |
| `search.vector_db_empty` | INFO | nothing is indexed yet for the org; the answer tells the user |
| `assistant_agent.part_unread` | `log_failure` policy | `part` (`toolsets`, `mcp_servers`, `knowledge_bases`, `connectors`, `knowledge`); the assistant agent is built without that part |

## Credential refresh

The connector, toolset and MCP token refresh services log through `app/utils/credential_refresh_log.py`, so one
refresh of one credential reads the same everywhere:

| Event | Level | Fields |
| --- | --- | --- |
| `credential_refresh.scheduled` | INFO when the refresh time is new, DEBUG when a scan re-arms the same one | `next_refresh_at` (UTC), `delay_s` |
| `credential_refresh.start` | DEBUG | |
| `credential_refresh.end` | INFO on success; a failure at its class's level | `outcome`, `reason` (`adopted`, `superseded`, `invalid_grant`, `config_missing`, `no_access_token`, `malformed_token`, `save_failed`, `recursion`, `lock_contention`, `lock_lost`, `credential_removed`; MCP also `no_credential`, `invalid_token_record`, `no_refresh_token`, `no_token_url`, `url_blocked`, `host_unresolved`), `duration_ms`, and on failure `error_class`, `error_type`, `error_message`, `http_status`, `oauth_error`. Toolsets add `oauth_app` (`linked` to an admin OAuth app, or `unlinked`: a fact, not a warning; it is normal for a personal instance). When the caller is cancelled after the exchange began, connectors and toolsets finish the save first and the line says how that ended |
| `credential_refresh.check_failed` | the failure's level; DEBUG when the attempt's `end` already logged it | as a failed `end` |
| `credential_refresh.strike` | INFO | `strike` (`2/3`), `counted` (false: the rejected token was already rotated; MCP adds `reason`: `rotated`, `within_window`, `not_saved`), the cause's `error_class` and `oauth_error` |
| `credential_refresh.deauthenticated` | WARNING | `reason` (`refresh_token_invalid`; MCP also `oauth_client_rejected`), `strikes`, `app_disabled_event` (connectors: `sent`, or `not_sent` when the bus can't be reached; the connector is turned off under the revoked mark before the event, which only stops its sync; `reason=unfinished_switch_off` and `strikes=0` when the refresh scan finishes a switch-off; `reason=owed_switch_off_notice` and `strikes=0` when the scan sends the event and owner notice of a switch-off whose sender stopped or failed before they went out: the `isActive: false` write also sets `switchOffNoticePendingAt`, removed only once the event and the notice are out (or there is no one to tell), and the scan takes over one older than five minutes, once, while the connector is still revoked, signed out and off; a sign-in removes it, and a failed removal logs `deauthenticate_failed` and repeats one notice) |
| `credential_refresh.not_scheduled`, `.deauthenticate_failed`, `.app_disabled_event_failed`, `.revoked_mark_failed` | WARNING, ERROR, by class | `reason` / failure fields; `deauthenticate_failed` has `reason=not_updated` when the write changed nothing, `not_found` when the record is gone, and is a WARNING with `outcome=skipped reason=signed_in_again` when a sign-in replaced the rejected credential before the switch-off (the strike was for the old token), or `reason=mark_removed` when the revoked mark was removed between the strike's mark and its switch-off (a sign-in, or a take-back); a refused switch-off sends no `appDisabled` and tells no one; the `isActive: false` write that follows is made only while the mark is set, the connector is signed out and still on: refused, it logs `reason=mark_removed` (a sign-in landed) or `reason=already_off` (another scan or process turned it off first), publishes nothing and tells no one, so the owner is told once; a switch-off whose process stopped after its statement (signed out under the mark, still on) is finished by the next refresh scan, which tells the owner; `revoked_mark_failed` has two causes: when writing the strike's mark fails, the connector is left signed in, so the next refresh scan strikes again; when taking back the strike's own mark fails (a sign-in had replaced the rejected credential, also `deauthenticate_failed` `reason=signed_in_again`), no strike follows and a refresh never clears a mark, so each refresh scan of that process retries the take-back, only while the stored mark is still the one it wrote, and stops once a later strike switches the connector off under the mark (the take-back is refused once the connector is switched off, in any process); a restart before one succeeds leaves the mark, and with `recordsWhenOff=hide` the records hide a day after it until a sign-in or a connection test clears it; MCP adds `strike` |
| `credential_refresh.skipped` | WARNING | `outcome=skipped`, `reason` (`lock_wait_timeout`: another refresh of the same credential holds its lock) |
| `oauth_token.field_ignored` | WARNING, at most once an hour per process | `field` (`refresh_token_expires_in`): a value that is not a number of seconds was dropped to none. Nothing reads it, so the token still works |

Every line in a refresh carries `refresh_kind` (`connector`, `toolset`, `mcp`), `trigger` (`scan`, `scheduled`, `on_demand`), the
kind's ids (connectors: `connector_id`, `connector_type`; toolsets: `toolset_id` and `owner_id`, the user id or agent key the
sign-in belongs to; MCP: `mcp_server_id` and `owner_id`), `provider` (the connector or toolset type; MCP lines have no
`provider`), and the org as a job context when nothing else bound one. A timer
firing gets its own `sys-credential_refresh-` root, with `scheduled_by` naming the root that armed it. Exactly one `end` is
written per attempt, by the code that calls the token endpoint. A misconfigured credential (no OAuth client, the provider
rejected our client, a token URL that cannot be sent to, a 2xx answer with no token, or a token field that cannot be
parsed, `reason=malformed_token`: `created_at` or `expires_in` for connectors and toolsets, any token field for MCP) is ERROR with a stack once per credential
per hour and DEBUG in between. A 2xx answer whose `error` is a dead-grant code (`invalid_grant`, `bad_refresh_token`, ...) is
`auth_expired`, like the same code on a 400: the user signs in again. A 2xx answer whose `error` says the provider is busy or down is `unavailable`, `rate_limited` or `upstream_5xx`,
and a programming error raised while handling one stays `internal`. `trigger` is set by the refresh
scope and never inherited from a sync's own `trigger`. The toolset service has no on-demand refresh: its lines say `trigger=scan`
or `scheduled`, and `on_demand` only on the `scheduled` line written when a sign-in completes.

Every MCP refresh, whoever starts it (the background service, the refresh route, tool listing or discovery, an agent's 401), goes
through `app/agents/mcp/token_refresh.py`, which writes its `end`; `duration_ms` includes waiting for another process's refresh lock.
Connector, toolset and API-action refreshes take the same kind of lock, shared by every process (`app/utils/cluster_refresh_lock.py`):
a refresh that waited for it re-reads the stored token and ends `adopted` when another process already renewed it, `superseded`
when a sign-in stored newer credentials meanwhile, `lock_contention` when the lock stayed taken, `lock_lost` when it expired
before the new token was stored (nothing is stored), and `credential_removed` when the credential was removed meanwhile
(it is not written back). A token request times out after 20 s, a third of the lock's 60 s TTL. An API-action
renewal writes no `credential_refresh` lines: a lock it could not get, or lost, reaches the caller as an error on the tool call.
A refusal that says the sign-in can't be renewed (a dead grant, or the provider refusing our client) is a strike on the
credential record, whichever path saw it, at most one per 5 minutes; the third signs it out with `deauthReason`, and a
success clears the count. A refused request shape (`invalid_request`, `invalid_scope`, `unsupported_grant_type`) is no
such strike; only the background service counts it, in process. The refresh route signs nobody out itself.
The tool call and discovery lines of the same failure carry the same `error_class` and keep their own level. Per-turn MCP lines
classed `misconfigured` share one hourly ERROR per server and class (`tool_call.end`, `mcp.discover.end` turn and listing); the
others in that hour are DEBUG. A token host that does not resolve is `host_unresolved` (`unavailable`, WARNING); only a URL the
guard refuses by policy is `url_blocked` (`misconfigured`).

Nothing a token endpoint answered is logged as text: its body, and the token URL and redirect URI in the exception message, can
quote the refresh token in prose no redactor recognises. When the exception chain holds such an answer, or an unusable token URL
(aiohttp's error text is the URL, query included), every failure line of
a refresh service (`log_refresh_failure`) leaves the text out of `error_message` and the stack (each exception shows as
`Type: <message omitted>`) and logs `http_status` and `oauth_error` instead. A `created_at` or `expires_in` that cannot be parsed,
or whose sum leaves the range of a date, is named (`OAuth token field 'created_at' is malformed`), never quoted, and the token is
not saved. A `refresh_token_expires_in` that cannot be parsed is dropped and the token is saved (`oauth_token.field_ignored` above).

## Database queries (Python)

The ArangoDB and Neo4j clients (`arango_http_client.py`, `neo4j_client.py`) and the Postgres runtime (`app/core/db/uow.py`,
which every Postgres graph provider runs through) write one record per call that failed or was slow, through
`app/utils/db_query_log.py`. A call that succeeds in time writes nothing.

| Event | Level | Fields |
| --- | --- | --- |
| `db.query.failed` | `level_for(error_class)`: WARNING, except `internal` and `misconfigured` (ERROR), and DEBUG for a code the caller declared expected with `db_query_log.expecting` (claiming an existing stage state: unique-constraint violation; Neo4j's wait for the replacement indexes at start, `_await_indexes_online`: a failed procedure call, an index still populating; a Neo4j cascade delete refused for transaction memory, which `_delete_nodes_by_keys` splits and sends again) | `backend` (`arango`, `neo4j`, `postgres`), `op` (the client method, or `fetch`/`execute`/... and `begin`, `prologue`, `check_alive`, `commit`, `copy`, `rollback_to` on Postgres), `site` (Postgres `/* pipeshub:<site> */` tag), `caller`, `code` (ArangoDB errorNum, Neo4j code, SQLSTATE), `status` (ArangoDB HTTP status), `error_class`, `error_type`, `duration_ms`, `outcome`; Neo4j memory limit adds `bulk`, `size`; Postgres adds `db_request_id` |
| `db.query.slow` | WARNING, or `DB_SLOW_QUERY_LEVEL` | `backend`, `db_system` (the store as every slow record names it: `neo4j`, `arangodb`, `postgresql`, `qdrant`), `op`, `site`, `caller`, `duration_ms`, `threshold_ms`; Postgres `db_request_id`; Neo4j `server_ms` and the statement fields below. A graph client or the Postgres runtime does not write it within `db_query_log.slow_queries_untold`, for an answer that must not tell how long it took, and leaves `duration_ms` out of `db.query.failed` there; a vector store (`slow_log.py`) writes its own as ever. (At DEBUG the record query still writes how much it scanned and in what time: do not run the query service at DEBUG where dashboards are on) |
| `db.query.retry` | WARNING | `backend=neo4j`, `op`, `reason=connection_lost`, `error_type` |
| `db.connect.failed`, `db.disconnect.failed`, `db.schema.failed`, `db.edge.failed` | `log_failure` | `backend`, `op` (schema or edge) |
| `db.schema.read_timed_out`, `db.schema.no_time_left` | WARNING | `collection`, `timeout_s`: an ArangoDB schema update whose live-schema read did not finish within its timeout, or left no time for the write; no write was sent |
| `graph.provider.step_failed` | `log_failure` with `include_error_text=False`; an explicit level where the step says so (DEBUG for an expected fallback such as full-text search being unavailable); the PostgreSQL code-graph sweep's per-org line is a `log_event` at WARNING, with `error_class` and `error_type` and no stack, because the pass raises its first failure after the loop and that handler logs it | `op` (the provider method), `step` (snake_case: `departments_seed`, `kh_scope_page_enrichment`, `rollback`, `batch_delete`, ...; Neo4j schema setup names the statement group, such as `unique id constraints`, and adds `statement`, our own DDL), and the step's id fields (`connector_id`, `record_id`, `agent_id`, `kb_id`, `collection`, `target_org_id`, `attempt`) |
| `graph.provider.failed` | `log_failure` with `include_error_text=False`; DEBUG for Neo4j's edition read (`op=_supports_existence_constraints`: an edition that cannot be read is tried as Enterprise) | `op` (the provider method that answered its default instead of raising), and the id fields its old message named (`connector_id`, `record_id`, `agent_id`, `kb_id`, `collection`); `service_type` on ArangoDB `update_user_sync_state` |
| `graph.provider.duplicates_removed` | WARNING | `op=ensure_pipeline_schema`, `removed` (stage states removed so their unique constraint could be created) |

- **A graph record names its statement, never a value.** `fingerprint` is sixteen hex characters of the SHA-256 of the
  statement's template and `statement` is the template, cut to 2000 characters: the Cypher as the code wrote it, `$name`
  parameters as written, every quoted string and number replaced by `?`, a bracketed list of them by `[?..]`, white space
  single (`db_query_log.statement_template`). One statement has one fingerprint whatever it was run with, in every service, so
  slow calls are counted by statement. With them: `rows` (returned), `query_type` (`r`, `w`, `rw`, `s`), `database`,
  `available_ms` (the server's time to the first row: planning and the work before it); after a retry inside the call they
  are those of the run the server spent longest on. `server_ms`
  against `duration_ms` tells a heavy statement from a wait for a pooled connection or the event loop. `db.query.failed`
  carries `fingerprint` and `statement` too, and so does an ArangoDB record (its AQL, `@name` bind variables as written). Comments are left out of the template, a name in backticks is kept as written, and
  only the first 20,000 characters of a statement are read (a quote still open there takes the rest with it). It is a text rule, not a parser: a value the code writes into
  a label or property name is not a literal and stays. `DB_SLOW_QUERY_STATEMENT=off` keeps the fingerprint
  alone; `DB_SLOW_QUERY_PARAMETERS=true` adds the bound values as `parameters` and is off by default. Neo4j Community
  writes no query log and has no metrics endpoint, so this record is the statement-level view of it: lock wait, CPU,
  page hits and the plan are not in it, and are read with `PROFILE` when a statement is analysed.
- **A slow vector store call writes the same record.** `app/services/vector_db/slow_log.py`, from the traffic lanes
  (`traffic.py`), for every governed call whose duration says something about the store (not index builds): `backend` and
  `db_system` are the provider (`qdrant`), `op` the provider method, `collection`, `caller`, `duration_ms` (the store call,
  without the wait for a lane permit), `loop_held_ms`, `threshold_ms`, `outcome` (`success`, `failure`, `cancelled`), and
  `statement`: the op and the fields its filter names, such as `scroll scroll_filter=must(metadata.orgId)
  should(connectorIds[])` (`[]` marks a field matched against a list), with its `fingerprint`. Flags and sizes are
  `arg_<name>`: `arg_limit`, `arg_with_payload`, `arg_points` (how many points an upsert carried), `arg_requests` (searches
  in a batch). No filter value, id, payload or vector is written. INFO unless `DB_SLOW_QUERY_LEVEL` says otherwise.
- **A graph provider that re-raises writes nothing.** A Neo4j, ArangoDB or PostgreSQL provider method whose handler re-raises
  (as is, or `raise … from e`) has no log line of its own: `db.query.failed` (with `caller`, the provider method) and the handler
  that catches the exception are the record of that failure. A Neo4j knowledge-hub listing that ran out of transaction memory
  still writes `kh.listing.out_of_memory` (WARNING, `connector_id`, `duration_ms`, no error) before it is refused as too large or
  busy.
- **A graph provider step that fails and carries on writes one text-free line.** A handler that goes on (a best-effort step,
  a fallback, a rollback after a failure, one batch of several) writes `graph.provider.step_failed` with `op` and `step`
  through `log_failure(..., include_error_text=False)`, never a logger call of its own: the provider also catches errors that are
  not the driver's (a row's validation, a `KeyError` naming a value), so the text is left out even when nothing stamped it.
  Where such a handler can also re-raise (`if raise_on_error: raise`), the raise comes first, so a re-raised failure is logged
  once, by the handler that catches it. A public method whose whole body is the `try` writes `graph.provider.failed`.
- **A graph provider that answers a default writes one text-free line.** A handler that answers `None`, `[]`, `False`, `0` or a
  failure dict instead of raising writes `graph.provider.failed` with `op` through `log_failure(..., include_error_text=False)`.
  Where it can also re-raise (`if raise_on_error: raise`, ArangoDB's `if transaction: raise`), the raise comes first. No other
  log call sits in a provider `except` handler. A handler that falls back and answers anyway is a step, not the method's
  failure: a cached or batched read that falls back to the live or per-record query (`step=cache_lookup`, `batch_query`), a
  Neo4j knowledge-hub shadow or verify read that fails (`shadow_split`, `scope_query`), and a Neo4j hinted read whose index is
  still being built (`op=_execute_hinted`, `step=unhinted_fallback`, `index`, WARNING, once per index). A shadow browse that
  split cannot decide writes `kh.browse.shadow_skipped` (INFO, `reason=split_undecided`).

- **One record per call, outside the client's own retries.** A write conflict the ArangoDB or Neo4j client retries and wins
  writes nothing; one it gives up on writes one record. A Neo4j leader election (`NotALeader`,
  `ForbiddenOnReadOnlyDatabase`: the member refused the statement before running it) is `unavailable`, like a lost
  connection. Retries above the client (`KernelDB.run`, the KB push, a provider
  transaction its owner re-runs) write one record per lost attempt. `duration_ms` is the whole client call, including the
  client's own back-off and every cursor page; a Postgres record is one statement.
- **An operation record that uses its class's level.** Unlike `mcp.connect.end` and `llm_call.end`, which stay below ERROR and
  leave the severity to the layer that gives up, `db.query.failed` is ERROR for our own bug (an AQL, Cypher or SQL error) or our
  configuration: many provider methods still swallow database errors, and the record can be the only ERROR line. It does not mark
  the exception as logged, so the handler's `log_failure` keeps its level and prints the one stack.
- **No driver text, ever.** Driver messages can quote bound values (a Neo4j constraint names the clashing value; a Postgres data
  error or asyncpg's encoding error quotes the input). The record carries `code` and `error_class` instead, and the client stamps
  the exception (`error_class.mark_error(exc, error_class, hide_text=True)`; without a class, `mark_error(exc, hide_text=True)` only
  hides the text and leaves the class to `classify_error`), so `classify_error` returns its class and `log_failure` leaves `error_message` out and
  prints the stack as `Type: <message omitted>` for any chain, or exception group member, that holds it. This also hides the
  server's own text for our bugs (an ArangoDB 1501 "syntax error … near …" reads `code=1501 caller=…`): diagnose from `code`,
  `caller` and `site`, and never add a database error's `{e}` or `str(e)` back to a log line. Our own texts stay visible when
  they chain no stamped error (raised outside its `except`, as the Neo4j memory-limit hint is, or `from None`); an exception
  raised `from` a stamped error, or while handling one, loses its message too, and keeps its type and frames. A
  `logger.exception` or `exc_info=True` record of such a chain prints the same text-free stack, exception-group members
  included: its `exc_info` is None and its `exc_text` holds the stack, and a filter reads the exception with
  `error_class.record_exception(record)`. A message that embeds the error's text is not covered: `traceback.format_exc()`
  (log with `exc_info=True` instead), `%s` of the error, and asyncio's "Task exception was never retrieved", whose message holds
  the task's `repr` with the exception's text. So a provider never copies the cause's text into the message of the error it
  raises `from` it (`GraphQueryError(f"...: {e}")`): a caller's `f"... {err}"` would print it.
- **A PostgreSQL connection the pool could not open writes no record**: no statement exists yet. Its error is stamped text-hidden
  all the same. An outage is `ConnectionLost("cannot connect")`, class `unavailable`: an OS error, a connection exception
  (08xxx, PgBouncer's own refusals included, even a permanent one such as its auth misconfiguration), a shutdown or start-up
  (57P01-57P03) or a full server (53300). `KernelDB.run` retries it, except 53300 (`TooManyConnections`), which neither `run` nor the
  vector search retries (every attempt would fork a backend on a full server). Any other server refusal is the asyncpg error itself (28P01 names the database user). Diagnose from `cause_type`:
  `ConnectionRefusedError` (the host answered, the port is closed), `gaierror` (DNS), `OSError` (no route),
  `InvalidPasswordError`, `CannotConnectNowError`, `TooManyConnectionsError`. The configured DSN names the host. What is lost
  is a plain `OSError`'s errno and which host of a multi-host DSN failed.
- **Classes.** Only our bugs and our configuration are ERROR classes. Conflicts and lost races (ArangoDB 1200, 1210, 29, 1654,
  1655; Neo4j constraint, deadlock, entity lost to a delete; Postgres 23xxx, 40001, 40P01) are `conflict`; ArangoDB 18 and 1500,
  Neo4j transaction timeouts and Postgres 57014/55P03 are `timeout`; Postgres 22xxx, 54xxx, 23502 and 23514, and Neo4j data
  exceptions (GQL status 22xxx), are `bad_request` (a value or a size a caller handles), even when our own parameter caused them.
- **`caller` and `[file:line]`** are the first frame past the client and the provider forwarders (`db_query_log.FORWARDERS`: the
  app-lock head, the write-conflict retry loops, the knowledge hub's `_kh_query` and the wrappers under it, `execute_query`): a
  provider method such as `batch_create_edges`, never `_run_under_app_lock`, or the service code that called `execute_query`. A
  knowledge-hub statement whose plan this process has not made yet is planned (`EXPLAIN`) in a task of its own, with `caller=unknown` unless its
  context carries a caller. The per-statement graph metrics use the same name, so a
  wait for the app lock has no name of its own: it shows in the server time of the method that took it. In a Postgres provider
  transaction the statement runs in another task, so `_Txn.run` finds the caller while its stack is live and hands it over; the
  unit's own `begin` and `prologue` there have `caller=unknown`. The planning of a Knowledge Hub listing statement on Neo4j is
  a task too, and `_kh_run` hands its caller over the same way.

## Search access reads (Python)

A search that cannot read what its user may access, or a graph read around it, writes one `log_failure` line where it handles the
failure, without the error's text (`include_error_text=False`): the graph's text can carry the database host, the query and the
record content. Like any `log_failure` line it is DEBUG when the same exception, or its cause, was already logged at its level or
higher, so at a WARNING threshold a handled failure can leave no event. The user is the bound `user_id`; the graph key is never
logged. Diagnose from `error_class`, `error_type` and the `db.query.failed` record of the same call. When the batch access read
fails and no graph client recorded it (no `db.query.failed` for it or for an exception it was raised `from`: a PostgreSQL
connection the pool could not open, or our own bug), `check_access` first logs a `check_access failed …` line with only the
counts and the error's class name, at that class's level (WARNING for `unavailable`, ERROR for `internal`). The
`PermissionVerificationUnavailableError` it raises has a fixed message and keeps the driver's error as its cause; its chain
is always text-hidden, so an `exc_info` record of it prints each exception as `Type: <message omitted>`.

| Event | What the search does next | Fields |
| --- | --- | --- |
| `search.access_unreadable`, `search.selection_unreadable`, `search.entity_filter_unavailable`, `search.hit_check_failed` | answers that access could not be checked (an entity lookup: a search error) | the `log_failure` fields |
| `search.remembered_scope_unreadable`, `search.record_id_retry_failed` | clears the memo and retries normal scope resolution / keeps the container results | the `log_failure` fields |
| `container_search.verification_unavailable` | marks the attempt degraded | `vrid_count` |
| `search.notice_gate_failed`, `search.demo_setting_failed`, `demo_data.list_failed`, `record_open.demo_setting_failed` | no access notices / excludes no demo connector / opens the record by id (a record route) | the `log_failure` fields |
| `search.batch_fetch_failed` | fetches the records one by one | `collection` (`files`, `mails`) |
| `search.record_storage_unavailable` (ERROR) | leaves that record out (storage could not say whether its stored text exists: unknown, not gone) and sets `searchIncomplete` and `searchDegraded` | the `log_failure` fields, `record_id` |
| `search.diversity_read_failed`, `search.connector_types_unreadable` | keeps the plain result / searches every collection | the `log_failure` fields |
| `search.location_access_failed`, `search.location_failed` | shows an App-only Location when permitted and available; otherwise omits it | the `log_failure` fields |

## Auth audit events (Node)

Every security decision of sign-in, lockout, OTP, password reset and change, SSO, JIT provisioning, sign-out and the sign-in
policy is one INFO line on the `audit` logger (`libs/services/audit.ts`), message = the event. Fields: `org_id`, `actor` (the
account the decision is about; null for an unknown account), `target` (an admin action's account), `outcome`, `reason`,
`auth_method` (an `AuthMethodType` value; anything else is `other`). Never an email, name, IP, password, code or token: the
access line has `client_ip` and the same `request_id`.

| Event | Outcome | `reason` on failure | `auth_method` |
| --- | --- | --- | --- |
| `auth.sign_in` | `success`, `partial` (a step passed, more required), `failure` | `unknown_user`, `bad_password`, `no_password`, `bad_otp`, `no_otp`, `otp_expired`, `otp_already_used`, `locked`, `account_disabled`, `service_account`, `account_changed`, `method_not_allowed`, `captcha_failed`, `no_session`, `session_expired`, `sso_token_invalid`, `sso_token_expired`, `sso_wrong_tenant`, `sso_no_email`, `sso_email_mismatch`, `no_account`, `account_removed` | yes |
| `auth.account.lock` | `success`, `reason=too_many_attempts` | | `password`, `otp` |
| `auth.account.unlock` | `success`, `reason=block_expired` or `admin`; `target` = the account | | |
| `auth.otp.send` | `success`, `failure` | `unknown_user`, `locked`, `account_disabled` | `otp` |
| `auth.password_reset.request` | `success`, `failure` | `unknown_user`, `captcha_failed`, `account_disabled` | |
| `auth.password_setup.request` | `success` | | |
| `auth.password_reset.complete` | `success`, `failure` | `no_token`, `token_invalid`, `token_expired`, `link_used`, `locked`, `unknown_user` | |
| `auth.password.change` | `success`, `failure` | `bad_current_password`, `captcha_failed`, `locked` | |
| `auth.account.setup` | `success` | | `password` |
| `auth.email.change` | `success` (`reason=link` or `sso_mail_claim`), `failure` | `no_token`, `token_invalid`, `token_expired`, `link_used`, `email_taken` | |
| `auth.sign_out` | `success` | | |
| `auth.session.refresh` | `failure` only | `no_token`, `token_invalid`, `token_expired`, `session_ended`, `account_inactive`, `no_credentials`, `locked` | |
| `auth.policy.update` | `success`, `failure` | `not_admin` | |
| `auth.jit_provision` | `success` | | `google`, `microsoft` |
| `auth.email.verify` | `failure` only | `no_token`, `token_invalid`, `token_expired` (the `org:email:verify` and `email:verified` scopes; EE mounts their routes) | |

How a refusal gets its line: the code that refuses throws its error tagged with `refusal(error, reason)` (`authRefusal` in
`modules/auth/utils/sign-in-audit.ts` checks the code). The tag is invisible to the client and to the logs. The handler, or the
refusing middleware (`authSessionMiddleware`; `scopedTokenValidator` for the refresh, password-reset and email-validation
scopes only), calls `auditRefusal` once in its catch; it writes a line only for a reason its event may carry
(`AUTH_AUDIT_REASONS`). An untagged error is a system failure: no audit line, and the error middleware logs it once.
Not audited: body validation 400s, rate limits, regular-JWT failures on authenticated routes, and service-to-service scoped tokens.
Each still has its `http.request.error` (or the limiter's) line.

## User and group audit events (Node)

Every change to a user account, a group or a group membership is one INFO line on the `audit` logger, written right after the
store write that makes it, with the same fields as the auth events: `org_id`, `actor` (the admin or user who made the change),
`target` (the account; the group for `group.create`, `group.update` and `group.delete`; the affected user on membership lines),
`outcome`, `reason`, and `group_id` (the group) on membership lines. Never an email, name,
role name, group name or field value: a role change is told by the event and its reason.

| Event | Outcome | `reason` | Notes |
| --- | --- | --- | --- |
| `user.create` | `success`, `partial`, `failure` | success: `demo_password` (a demo account got a starting password), else none; partial: `kept_after_failure` (the create failed after the account was saved, and the account was kept because removing it could have left the organisation without an admin, the removal itself failed, or an invite restored it meanwhile; followed by `user.role.change` `new_admin` when it is kept as the admin it was created as); failure: `email_taken`, `password_not_allowed`, `admin_limit` (created as admin past the organisation's admin limit) | |
| `user.invite` | `success`, `failure` | success: `new`, `reinvite`, `resend`; failure: `not_admin`, `admin_limit` | `new` is written when the account is created, even if its mail then fails; `reinvite` and `resend` only after the mail was accepted |
| `user.restore` | `success` | `invite` | a removed account brought back by an invite, as a member; an admin invite then logs `user.role.change promote` |
| `user.role.change` | `success`, `failure` | success: `promote`, `demote`, `new_admin` (created or invited as admin); failure: `not_admin`, `last_admin`, `admin_limit` | "who made U an admin" is this one event |
| `user.update` | `success`, `failure` | success: `profile`, `sign_in_state` (an admin set whether the user has signed in); failure: `not_admin` | a user's own first sign-in is `auth.sign_in`, not this |
| `user.email_change.request` | `success`, `failure` | failure: `not_self`, `email_taken` | the verification link was sent; the change itself is `auth.email.change reason=link` when the link is opened |
| `user.delete` | `success`, `failure` | failure: `not_member` (only members can be deleted) | |
| `group.create` | `success` only | | `target` = the group; a reserved name or type is refused as a validation 400, before any audit line |
| `group.update`, `group.delete` | `success`, `failure` | failure: `protected_group` (the everyone/admin groups) | `target` = the group |
| `group.member.add`, `group.member.remove` | `success`, `failure` | success: `already_member` / `not_member` on every found pair when the store reports no group changed (also when other requested groups are missing); failure: `not_found` | one line per user × group; invites with groups write `group.member.add` too. On Postgres the store counts live groups, not changed ones, so a no-op is a plain success and `already_member` / `not_member` never fire |
| `org.create` | `success` | | `actor` = the first admin, `org_id` = the new org |

Refusals use the same tags as the auth events (`userRefusal` / `auditUserRefusal` in `modules/user_management/utils/user-audit.ts`,
lists in `USER_AUDIT_REASONS`). Not audited: route-guard refusals (`userAdminCheck`, `userAdminOrSelfCheck`, …), validation 400s,
display-picture changes, and system failures (the error middleware logs those once).

## Org settings, team and service-account audit events (Node)

The same mechanism and fields for changes to the org's own settings (`/api/v1/org`), to teams and to service accounts and their
keys. Three more fields, each only on the lines it applies to:

- `team_id`: the team, on team membership lines (the target is the user). The org's default All team is `all_<org id>`.
- `key_id`: a service-account key's record id, never the key itself. It is the `id` that the mint answer and the key list show.
- `scopes`: the scopes a key was issued with, sorted and comma-joined (`kb:read,semantic:write`).

Team decisions are made by the team service (Python). Node writes the line from that service's answer: 2xx is a success, 403 is
`not_owner`, 404 is `not_found` (the team, or the caller, is unknown to the team service), and 409 is `name_taken`.

| Event | Outcome | `reason` | Notes |
| --- | --- | --- | --- |
| `org.update`, `org.delete` | `success` | | the org is `org_id`; an update that names no known field is still written |
| `org.logo.update` | `success` | `set`, `removed` | |
| `org.onboarding.update` | `success` | `configured`, `not_configured`, `skipped` | |
| `team.create` | `success`, `failure` | success: `no_team_id` (the team service's answer named no team: no target and no member lines); failure: `name_taken` | `target` = the new team; one `team.member.add` per member listed (the creator, who joins as owner, is not) |
| `team.update` | `success`, `failure` | failure: `not_owner`, `not_found`, `name_taken` | success only when the name or description was sent (an empty description counts); a refused PUT writes one `team.update` failure, whatever it asked for |
| `team.delete` | `success`, `failure` | failure: `not_owner`, `not_found`, `protected_team` (the All team) | |
| `team.member.add`, `team.member.remove`, `team.member.role.change` | `success` | | one line per user; written from the request after the team service accepted it, so an owner's own add and an owner-to-owner role change, which the team service skips, still get a line |
| `service_account.create` | `success`, `failure` | failure: `name_taken` | written at the write, so it is there even when the request then fails publishing the change |
| `service_account.update` | `success`, `failure` | success: `profile`, `disable`, `enable`; failure: `restoring` (enable of an account an earlier version only partly restored), `not_found` | one PATCH can write two lines (`profile` and `disable`; or `enable` and then a `not_found` failure when the account is deleted between the two writes, since the enable was already saved); enabling an enabled account still writes `enable` |
| `service_account.delete` | `success`, `failure` | failure: `not_found` | the key revocations it causes are part of this line |
| `service_account.token.create` | `success`, `failure` | failure: `account_disabled`, `scope_denied` (`agent:execute`), `token_limit`, `not_found` | `key_id` and `scopes` on success |
| `service_account.token.revoke` | `success`, `failure` | failure: `not_found` | `key_id` on both |

A key rotation is a `service_account.token.create` followed by a `service_account.token.revoke` of the old `key_id` on the same
target: no endpoint changes a key's scopes after it is minted. `not_found` on a service account also covers an id from another
org, so a probe across orgs is audited.

Not audited: route-guard refusals (`userAdminCheck`, `requireScopes`), validation 400s (including an unknown scope and the team
service's 400s: no name, the last owner, people who are gone), and system failures. **Known gap:** the team service's
`update_team` is not atomic. It saves a rename and member removals before checks that can still answer 400 or 500, and those
saved changes get no line here; the team service's own log has them.

## Dashboard audit events (Node)

The same mechanism, for the dashboards people save (`/api/v1/dashboards`). `target` is the dashboard's id unless a row says otherwise,
and `version` the version a change made. `origin` is `proposal` when an answer had suggested this very dashboard to the same
person, `copy` for a copy of a dashboard they could open, else `page`. Never a title, a definition, a filter value or a number of theirs.

| Event | Outcome | `reason` | Notes |
| --- | --- | --- | --- |
| `dashboard.create` | `success`, `failure` | failure, of a copy that was written and not given: `access_ended`, `not_confirmed` | `version` and `origin` on success; none for a request sent again with its `Idempotency-Key`, which makes nothing. After `access_ended` nobody can open the copy; after `not_confirmed` its owner may, when only the store's answer was lost |
| `dashboard.save` | `success`, `failure` | failure: `not_found` | `version` and `origin` on success, also when the owner took out what they cannot open; a save that lost against another one (409) writes none |
| `dashboard.restore` | `success`, `failure` | failure: `not_found` | an earlier version saved once more; `version` is the new one; none when it lost against another save, the version is no longer kept, or its readers have to be told first (409) |
| `dashboard.delete` | `success`, `failure` | failure: `not_found` | |
| `dashboard.open` | `failure` | `not_found` | opening it, or asking for its results or its versions |
| `dashboard.share`, `dashboard.unshare` | `success`, `failure` | failure: `not_found` | `count`: the people named in the request, so not how many were added or taken off; `version` of the words that were shared |
| `dashboard.admin_unshare` | `success`, `failure` | failure: `not_found` | an administrator took every reader off; the actor is the administrator, `count` how many read it |
| `dashboard.hand_over`, `dashboard.give_back` | `success` | | a delete gave a person's dashboards to an admin, a restore gave them back; `target` is the person, `count` how many; none is written for none |

`not_found` is one reason for a dashboard of another person, of another organisation and for none, as the answer is; an id that is no
id is `invalid_id`. A refused definition is a 400 whose log line holds the code of the refusal and not its path, which can hold the
author's own words.

A request whose answer depends on a person, a container or a parent that a dashboard names writes `http.request.end` and
`upstream.call.end` without `duration_ms` (`leaveTimeOutOfLogs`): how long it took could tell whether that person found something.

## Pins (Node)

`pins.source_failed` (WARNING): a store that a person's list of pins depends on could not be read; the list is answered without it.
`kind` is `dashboard` or `artifact`, and `error_class` the class of the failure. For files it comes beside the `upstream.call.end` of the
call. Never which item, nor how many are hidden: that would tell of items the person may not know of. Pinning is no audit event.

## Configuration audit events (Node)

Every settings change an admin saves through the configuration manager (`/api/v1/configurationManager`) is one INFO line on
the `audit` logger, written right after the key-value store accepted the write: `config.<section>.update`, or
`config.<section>.delete` when a whole setting is removed (today only the SMTP settings; removing one model, provider or Slack
bot rewrites its list, so it is an update). The admin routes write through an audited store
(`modules/configuration_manager/utils/config-audit.ts`), so an admin route that saves a setting gets its line without code
of its own, as long as it is given that store (`adminStore` in `cm_routes.ts`, not the unaudited `serviceStore`). Fields as
the other audit events: `org_id`, `actor` (the admin), `outcome=success`; `target` and `reason` are null. Never the stored
key, a field name or a value: the event names the settings, nothing else.

| Section | Settings |
| --- | --- |
| `storage` | file storage (local, S3, Azure Blob) |
| `smtp` | mail server settings, turning mail on or off, removing them |
| `auth_microsoft`, `auth_google` | sign-in with Microsoft and Google |
| `platform` | platform settings and feature flags |
| `slack_bot` | Slack bots (add, change, remove) |
| `system_prompt` | the custom system prompts |
| `ai_models` | AI models, their providers, defaults, roles, connection credentials and identity forwarding |
| `ai_identity_policy` | the identity policy for an AI gateway |
| `mcp_access` | what the org's `/mcp` endpoint allows |
| `web_search` | web search providers and settings |
| `public_urls` | the frontend and connector public URLs |
| `metrics` | metrics collection |
| `connector_google_workspace`, `connector_atlassian`, `connector_onedrive`, `connector_sharepoint` | connector OAuth apps and credentials saved from the admin settings |

`auth_azure_ad`, `auth_sso`, `auth_oauth`, `auth_github` and `inheritance` name settings that only the enterprise
edition's admin routes save; a path no section names is `other`.
One action that saves several settings writes one line per saved setting. A compare-and-set retry writes a line only for the
write that took. A save whose later step fails (the mail service did not reload the new SMTP settings) still has its line:
the setting was stored.

Settings the connector service saves (Node proxies the request to it) are written the same way by the route's handler, once
Node read the service's 2xx answer: `config.<section>.create`, `config.<section>.update` or `config.<section>.delete`, with
`target` the object's id and `reason` saying which part changed. The handler writes the line, not a middleware on the
response, so a save whose browser left before the answer still has its line. The object's id is also on every line of the
request (`connector_id`, `toolset_id`, `mcp_server_id`); `target` is it only when it is a PipesHub id (otherwise `target`
is null and `reason` is `invalid_id`). An API toolset's id is not one, so its lines have no `target` and name it only in
`toolset_id`. The connector, toolset and MCP server routes are open to members for their own (a personal connector,
toolset or MCP server), so `config.connector.*`, `config.toolset.*` and `config.mcp_server.*` lines include a member's own;
Node cannot tell personal from org-wide, and `actor` says who.

| Event | Route | `reason` | `target` |
| --- | --- | --- | --- |
| `config.connector.create` | `POST /api/v1/connectors/` | | the new connector's id, from the service's answer |
| `config.connector.update` | `PUT /:connectorId/config` | `settings` | the connector |
| `config.connector.update` | `PUT /:connectorId/config/auth` | `auth` | the connector |
| `config.connector.update` | `PUT /:connectorId/config/filters-sync`, `POST /:connectorId/filters` | `filters_sync` | the connector |
| `config.connector.update` | `PUT /:connectorId/name` | `rename` | the connector |
| `config.connector.update` | `POST /:connectorId/toggle` | `sync_enable`, `sync_disable`, `agent_enable`, `agent_disable`; `toggle` when the request flips the current state (no `enabled`), which Node does not know | the connector |
| `config.connector.update` | `PATCH /:connectorId/permissions/filter` | `permission_filter` | the connector |
| `config.connector.update` | `PUT /:connectorId/records-when-off` | `records_when_off` | the connector |
| `config.connector.delete` | `DELETE /:connectorId` | | the connector |
| `config.connector_oauth_app.create` | `POST /api/v1/oauth/:connectorType` | | the new OAuth app's id, from the service's answer |
| `config.connector_oauth_app.update` | `PUT /api/v1/oauth/:connectorType/:configId` | | the OAuth app |
| `config.connector_oauth_app.delete` | `DELETE /api/v1/oauth/:connectorType/:configId` | | the OAuth app |
| `config.toolset.create` | `POST /api/v1/toolsets/instances` | | the new toolset's id, from the service's answer |
| `config.toolset.update` | `PUT /api/v1/toolsets/instances/:instanceId` | `settings` | the toolset |
| `config.toolset.update` | `PUT /api/v1/toolsets/instances/:instanceId/tool-rules` | `tool_rules` | the toolset |
| `config.toolset.delete` | `DELETE /api/v1/toolsets/instances/:instanceId` | | the toolset |
| `config.toolset_oauth_app.update` | `PUT /api/v1/toolsets/oauth-configs/:toolsetType/:oauthConfigId` | | the OAuth app |
| `config.toolset_oauth_app.delete` | `DELETE /api/v1/toolsets/oauth-configs/:toolsetType/:oauthConfigId` | | the OAuth app |
| `config.mcp_server.create` | `POST /api/v1/mcp-servers/instances` | | the new MCP server's id, from the service's answer |
| `config.mcp_server.update` | `PUT /api/v1/mcp-servers/instances/:instanceId` | `settings` | the MCP server |
| `config.mcp_server.update` | `PUT`, `DELETE /api/v1/mcp-servers/instances/:instanceId/logo` | `logo` | the MCP server |
| `config.mcp_server.update` | `PUT /api/v1/mcp-servers/instances/:instanceId/oauth-config` | `oauth_app` | the MCP server |
| `config.mcp_server.delete` | `DELETE /api/v1/mcp-servers/instances/:instanceId` | | the MCP server |
| `config.api_toolset.create` | `POST /api/v1/api-toolsets/instances` | | none |
| `config.api_toolset.update` | `PUT /api/v1/api-toolsets/instances/:instanceId` | `settings` | none (`toolset_id`) |
| `config.api_toolset.update` | `PUT /api/v1/api-toolsets/instances/:instanceId/shared-credentials` | `shared_credential_set` | none (`toolset_id`) |
| `config.api_toolset.update` | `DELETE /api/v1/api-toolsets/instances/:instanceId/shared-credentials` | `shared_credential_removed` | none (`toolset_id`) |
| `config.api_toolset.delete` | `DELETE /api/v1/api-toolsets/instances/:instanceId` | | none (`toolset_id`) |

The line means Node read the service's 2xx. A save the service made whose answer Node did not get (a timeout, a connection
cut after the service committed, a 2xx whose body does not parse) has no audit line; its error and access lines, and the
connector service's own line with the same `request_id`, record the attempt. A create resent after a cut connection (the
connector, connector OAuth app and toolset creates are sent up to three times) may have been made twice with one line.

OAuth clients (Developer Settings, `/api/v1/oauth-clients`) are saved by Node itself: the controller writes
`config.oauth_client.*` once the OAuth app service returned (it throws on a refusal or a failure, which then has no line),
with `target` the app's id (as above, an id that is not a PipesHub id gives `target` null and `reason` `invalid_id`
instead of the table's reason). Any member registers and manages their own apps, so these lines include a member's own apps;
`actor` says who. The service's own INFO lines (`OAuth app created`, `OAuth app suspended`, …, with `app_id`, and
`client_id` where the service has it) stay next to the audit line.

| Event | Route | `reason` | `target` |
| --- | --- | --- | --- |
| `config.oauth_client.create` | `POST /api/v1/oauth-clients/` | | the new app's id |
| `config.oauth_client.update` | `PUT /:appId` | `settings` | the app |
| `config.oauth_client.update` | `PUT /:appId/token-identity` | `token_identity` | the app |
| `config.oauth_client.update` | `POST /:appId/regenerate-secret` | `secret_rotate` | the app |
| `config.oauth_client.update` | `POST /:appId/suspend`, `POST /:appId/activate` | `suspend`, `activate` | the app |
| `config.oauth_client.update` | `POST /:appId/revoke-all-tokens` | `tokens_revoked` | the app |
| `config.oauth_client.delete` | `DELETE /:appId` | | the app |

Not audited: writes by other services on the configuration manager's `/internal/` routes (service tokens), reads,
validation 400s and other refusals before the write, system failures (the error middleware logs those once), boot-time
migrations, and writes that are not settings: a member's own credentials and sign-ins, OAuth callbacks, agent
credentials, and operations such as sync, reindex and test.

## Upstream calls (Node)

Every call through a service command or an instrumented axios instance writes one `upstream.call.end` line **per attempt**,
from `backend/nodejs/apps/src/libs/http/upstream-call.ts`: the service commands in `libs/commands` (through `upstreamFetch`)
and every call on the default axios instance (instrumented in `index.ts`) or the knowledge base's own instance. A retry,
`fetchWithRetry`'s or axios-retry's, is a new line. The default instance's retries (`libs/http/retry-policy.ts`,
installed in `index.ts`) cover reads only (GET, HEAD, OPTIONS): a write (POST, PATCH, PUT, DELETE) is sent once, and a
call we cancelled is not retried. Not covered, so they write no line: the raw `fetch` to a signed upload URL
(`knowledge_base/utils/utils.ts`, `uploadFileToSignedUrl`), the S3 health check's signed GET
(`storage/utils/s3-health-check.util.ts`), the Slack events proxy in `app.ts` (an `http.request` to the local Slack bot that
passes the client's headers, its `x-request-id` included, on as they came), and the cloud SDKs (AWS, Azure, Google), which use
their own HTTP clients.

| Field | Value |
| --- | --- |
| `upstream` | `query`, `connector`, `indexing`, `nodejs` (Node's own services over HTTP), or `external`. Named from the URLs `loadAppConfig` reads; a registered base matches by exact origin and whole path segments. Not `service`: that key names the logger. |
| `method`, `status` | `status` only when an answer came |
| `route` | a PipesHub service: the path with every id-like segment (ids, numbers, encoded text, emails, file names, anything upper-case) as `:id`. Anything else: the host only. |
| `duration_ms` | `fetch` (commands, `upstreamFetch`): the attempt's start to the answer's headers. axios: to the adapter's answer, which for a non-stream response is after the body is read, so it includes the transfer. A chat stream (`AIServiceCommand.executeStream`): to the stream's end. Any other stream, axios `responseType: 'stream'` included, ends at its headers; a failure midway there is reported by the request's own lines. |
| `attempt` | 1-based |
| `outcome`, `error_class` | `success`, or `failure` with the class (`classifyError`): an answer by its status, no answer by the error |
| `network_code` | no answer only: the first string `code` in the error's cause chain, or axios's own (`ECONNREFUSED`, `ENOTFOUND`, `UND_ERR_SOCKET`, `ECONNABORTED`) |

- **Levels.** Success is DEBUG: the access line is the request's INFO line, and the service's own end line has the same
  request id. A failure takes `levelFor(error_class)`: WARNING for an upstream 4xx, 5xx, timeout or outage, INFO when we
  cancelled it, ERROR when the request could not be made (our bug). A path with a `health` segment (`/health`,
  `/health/graph-db`) is a probe and DEBUG whatever its outcome, for internal and external targets alike. That includes a
  path word a user chose: a skill named `health` makes its calls' lines DEBUG (its request's own lines still report a failure). Unlike
  `llm_call.end`, a failed attempt is not lowered to DEBUG: the axios adapter cannot know whether axios-retry will try again,
  so both transports report each attempt at its class's level.
- **What it never has:** the URL, the query string, headers, bodies, or the error's message. The line is a fact about the
  call, not the error report: the request's `http.request.error` still logs the failure once. `handleBackendError` logs
  nothing; a 5xx it maps carries `{ status }` as its cause, so an upstream 500 is `upstream_5xx` (WARNING) on the request's
  lines too, and is answered 502 (501 stays 501; 503 and 504 stay transient). A 4xx it passes on keeps its status and the
  service's words in its message (405/406 and the hop's own 407/411/414/417/421/426/431 are our wiring: a 500
  `internal`; a 408 is a 504 `timeout`), except a 401 or 403 to a call made with a credential Node minted
  (`{ credential: 'service' }`): that is a 502 with `serverFailureMessage`, the upstream status as its cause, classed
  `misconfigured` (ERROR) on the request's lines. The call's own `upstream.call.end` still says `status=401` or `403` with
  `auth_expired` or `forbidden`: the transport cannot know whose credential it was. A 5xx's own detail
  stays in the service's log. A service command keeps the status of an error answer whose body is not JSON (a proxy's HTML
  page), so it is classed by that status, not as our `internal` parse failure.
  A controller that passes a failure to `next` does not log it itself (see "Connector proxy (Node)").
- **Request id.** A call to a PipesHub service always carries the request's sanitised root id, replacing an `x-request-id`
  copied from the client (`injectRequestHeaders`, and the axios adapter). The gateway never adds one for a third party.
- **Streams.** The chat stream's line is written when the body ends (DEBUG), fails midway (`unavailable`, with the 200), or
  is aborted by us (`cancelled`, INFO). A consumer that destroys the stream without aborting the call does not end it early:
  the line is written when the service ends the body.
- **Retries.** An `AIServiceCommand`'s `timeoutMs` is one budget across its attempts and backoff waits: once it, or the
  caller's signal, is spent, no further attempt starts, so a timed-out call writes one `timeout` line.
- **Known gaps.** A caller that expects a 404 (an existence check) still gets a WARNING `not_found` line: the transport
  cannot know what the caller expects.
- **Destination.** `upstreamFetch` (and so every service command) sends only to a registered PipesHub service
  (`checkUpstreamUrl`): an `http:`/`https:` URL without credentials, on a registered origin and under its base path by whole
  segments. A command checks in `buildUrl`, before its retry loop. A refused URL is never sent and writes no
  `upstream.call.end`; the request's `http.request.error` reports it once (500, `internal`), without the URL; the reason
  (`Blocked request: …`) is the error's `cause.reason`, and the client gets a fixed sentence. A redirect is
  followed only to a URL that passes the same check. The registry is `registerAppUpstreams` in `loadAppConfig`; a reload adds
  its bases and keeps the earlier ones, so a container built before it still reaches its service. Calls on an axios instance
  are not checked; a third-party call uses axios or an SDK.
- **New calls** use a command or axios, so they get the line; do not log the call again at the call site. A new raw `fetch`
  to a PipesHub service goes through `upstreamFetch` and adds `injectRequestHeaders`; a third party is reached with axios
  or an SDK, never `upstreamFetch`, and the request id and MCP relay header must not reach it (the axios adapter adds them
  only for registered internal targets).

## Toolset and MCP server proxies (Node)

The toolset (`/api/v1/toolsets`), MCP server (`/api/v1/mcp-servers`) and API toolset (`/api/v1/api-toolsets`) routes pass each
request on to the connector service and write no line of their own for a failure they pass on: the error middleware's
`http.request.error` is the one failure line, at its class's level, each call has its `upstream.call.end`, and a read or a
change is told by the access line. `toolset_id` (a toolset or API toolset instance), `mcp_server_id` and `agent_id` are bound
from the path (`bindPathLogFields`, after `guardPathParams`), the names the connector service uses, so every line of a request
about one instance carries it. An OAuth callback's outcome is the connector service's line, under the same request id.

## Routes that answer their own errors (Node)

Some routes write their error answer themselves instead of passing it to the error middleware, so `http.request.error` does not
run. Each says why it failed on the request's lines:

- **The OpenAI-compatible API** (`modules/openai_compat`) answers in OpenAI's error shape, before or inside its stream.
  `noteRunFailure` marks the access line with the failure's class (`markRequestError`), so a failure inside a 200 stream is
  `outcome=failure`, and a client that went away (an abort, "stop generating") is `cancelled`. Our own bug is one ERROR
  `openai_compat.request.failed` with the stack. A failure no HTTP answer stands behind, whatever its status (a `RUN_ERROR` frame, a stream
  that ended without an answer, a 204 with no body, an upload with no result), is one WARNING `openai_compat.request.failed` with `code` (a snake_case code, else
  `unknown_error`). So is our API unreachable, slow, or dropping the connection midway: `code` is `upstream_disconnected` for a
  connection dropped after the answer started, else the class, with `network_code` (`UND_ERR_SOCKET`, `ECONNREFUSED`; absent when the error has no code, as for an answer cut before its last chunk). A failure our own API
  answered (a 404, a 500) adds no line: that request logged it, and it carries this request's id, because these calls go
  through `upstreamFetch` with `injectRequestHeaders` and so also write `upstream.call.end`.
- **The skills export** (`GET /skills/:name/export`) passes the skills service's text answer through as it came. A 5xx there
  marks the access line `upstream_5xx`, as its `upstream.call.end` says, not `internal`. The other skills routes pass an error
  answer to the error middleware (`handleBackendError`), which logs it.
- **The desktop proxy** answers a desktop that is offline (409), slow (504) or refusing (502) itself; the access line's class
  comes from that status.
- **The storage settings save** (`POST /api/v1/configurationManager/storageConfig`) answers a save the S3 settings check
  refuses itself: 400 with the error middleware's `code` (`HTTP_BAD_REQUEST`), message and `requestId` but no `metadata` (in
  development the middleware's answer also carried `metadata.s3HealthCheck`), because the message quotes the vendor's text
  (the IAM user, the bucket, the object path) for the admin's dialog and the middleware would log it. It marks the access
  line `bad_request`. The check's WARNING lines record which operation failed, with the vendor's status and code when the
  failure has them; the admin's 400 carries the full reason (see "Storage (Node)").
- **The AI mode change** (`PUT /configurationManager/ai-mode`) refuses a request through the error middleware before its
  stream starts; after that, a failure is the stream's last `error` event, inside a 200. A model the health check refuses is
  one WARNING `ai_model.health_check.failed` with `model_type` and `provider` (and `error_class` when the check could not
  run), never the provider's text, and marks the access line `bad_request` (or that class). A 503 the AI service sent before
  the check ran is the same WARNING with `error_class`, marks the access line with that class, and ends the stream with the
  relayed 503 (`unavailableBeforeCheck`), not as a refused model. A document another write changed
  since the preview marks it `conflict`, with no line of its own. A save that failed, and did not land when the document is
  read again, is one `ai_mode.save.failed` at `levelFor(error_class)` with the error, and marks the access line with that class.
  A save that landed although the call failed has its audit line written when the job records it again; when that fails
  too, one ERROR `ai_mode.save.unaudited` with `error_class` (`conflict` when the settings changed again in between).
  A saved change whose reload event the broker refused is the ERROR `broker.event.publish_failed`, marks the access line
  `unavailable`, and ends the stream with `AI_MODE_PUBLISH_FAILED`.
- **The OAuth provider** (`/oauth2/token`, `/device_authorization`, `/revoke`, `/introspect`, `/register`, the `/authorize`
  redirect, the OIDC bearer check, and `/userinfo`) answers in RFC 6749 shape (`modules/oauth_provider/utils/oauth-failure.ts`). A refusal (an OAuth
  error, or a deliberate `BadRequestError`, `NotFoundError`, `UnauthorizedError` or `ForbiddenError`) keeps its 4xx and its
  RFC code: a dead, rotated or unknown refresh token is `invalid_grant`. It writes one DEBUG `oauth.request.refused` with
  `code` (a request its schema refuses adds `errors`, each issue's `field` and `code`, never a value), and a wrong
  client credential marks the access line `bad_request`. A rate-limited call to one of these endpoints is `429
  temporarily_unavailable` with Retry-After and the limiter's `Rate limit exceeded` line. Anything else is ours, whatever its status (a
  stored secret that no longer decrypts, a lock timeout's 409, a driver error): one `oauth.request.failed` at
  `levelFor(classifyRequestError(error, 500))` with the error, the access line marked with that class, and the answer
  `500 server_error` (`/revoke`, `/introspect`, the token-exchange grant of `/token`, the bearer check and `/userinfo`'s account read: `503 temporarily_unavailable`, so the client keeps
  the token and retries; a `ServiceUnavailableError`, such as an identity being restored, also `503`, with its own sentence; `/authorize`: a
  `server_error` redirect) with a fixed description.
  `server_error` is never a refusal's code. A change that succeeds (an OAuth app, a personal access token, a code or token
  grant, an agent registration) is written by the service that made the write, never also by the controller (an OAuth
  client's controller adds only its `config.oauth_client.*` audit line); a step the change runs keeps its own line
  (`OAuth tokens generated`, `All tokens revoked for app`). The lines carry `client_id`, `app_id`, `pat_id` or
  `registration_id`; `user_id` is the request's user (the request's own identity wins; on the token endpoint, the user the
  grant acts for), and the user a token is minted for or revoked from is `target_user_id`. A delegation's user (whom a
  service account may act for) is `subject_user_id`, and the admin who granted or revoked it is `granted_by` / `revoked_by`.
  A personal access token's name is not logged.

The MCP endpoint (`modules/mcp`) passes its failures to the error middleware, and writes one INFO `mcp.tool_call.end` per tool
call: `tool`, `duration_ms`, `outcome` (`failure` when the tool answered an error), `client_id` (the OAuth app) and
`argument_names` (never the values), with the caller's `org_id` and `user_id` from the request. `MCP request completed` is DEBUG,
with `jsonrpc_method`.

## Knowledge base (Node)

The knowledge base routes (`/api/v1/knowledgeBase`) pass each request on to the connector service and write no line of their
own for a failure they pass on: the error middleware's `http.request.error` is the one failure line, at its class's level, each
call has its `upstream.call.end`, and a read or a change is told by the access line. `kb_id` and `record_id` are bound from the
path (`bindPathLogFields`, after `guardPathParams`). The record stream answers its own errors: a status the connector service
answered is relayed with no line of its own; no answer is 504 (timeout) or 503 (unreachable), and a stream that breaks
midway is one WARNING. A refused signed-URL upload is one WARNING with `status`; the storage vendor's body is never read.

An upload batch writes one `kb.upload.batch.end` line when it ends, with `outcome` (`success`, `partial` or `failure`),
`duration_ms`, and `files`, `succeeded` and `failed` (counts, the same as the stream's `done` summary: a file the processor
rejected or storage refused counts as failed). It is INFO, unless the indexing step failed: then it is at
the level of its `error_class`, with `status` when the service answered and `error` when it threw (our own failure is ERROR,
with the stack). A batch that stops on our own error before its `done` summary (for example, the upload token cannot be
made) writes ERROR `Streaming upload failed` with the stack in its place, so every batch still ends in one line. Each file's
outcome is its own event on the upload's stream, not a line; a file's failure is DEBUG with `error_class`.

## Chat streams (Node)

The other conversation, search-history and agent routes (`es_controller.ts`) write no line of their own for a failure they
pass on: the error middleware's `http.request.error` is the one failure line, at its class's level, so a 404 the query service
answered is a WARNING, not an ERROR.

Each enterprise-search chat stream (`streamChat`, `addMessageStream`, `streamAgentConversation`,
`addMessageStreamToAgentConversation`, the two regenerate routes, and the `*Internal` routes that call them) writes exactly one
`chat_stream.end` line, from `backend/nodejs/apps/src/modules/enterprise_search/utils/chat-stream-run.ts`. Once the conversation
exists, `conversation_id` (and `agent_id`, the agent key) is bound to the request, so the stream's later lines, the AI call's
`upstream.call.end` and the access line carry it too.

| Field | Value |
| --- | --- |
| `reason` | how the **client** stream ended: `completed`, `cancelled` (Stop), `upstream_error`, `rejected` (our own deliberate 4xx inside the stream, such as regenerating a message that is not the last), `internal_error`, `client_disconnect` (the browser left before the response ended; `outcome`, `error_class` and `code` still say how the detached run ended) |
| `outcome` | `success`, `failure` or `partial` (a Stop, or the detached-run cap) |
| `error_class` | for an error the AI service reported in the stream, the class of the HTTP status its `code` maps to (`CODE_STATUS` in `chat-stream-run.ts`, the AI service's own table): `bad_request` for a configuration the user must fix (`mcp_server_config_missing`), `rate_limited`, `timeout`, `upstream_5xx` for `server_error` or an unknown code; the error's class otherwise. A failed stream also records its class on the request context (`markRequestFailed`), for a tracing plug-in to end the request's server span in error |
| `code` | the AI service's error code (`RUN_ERROR.code`, a failure answer's `errorCode`), `unknown_error` when it is not a snake_case token, `no_response` when the stream ended with neither an answer nor an error, `detached_cap` for the cap |
| `events`, `bytes`, `ttfb_ms` | SSE frames (`\n\n`) and bytes received from the AI service; the handler's start to its first byte (absent when none came) |
| `duration_ms`, `route` | the handler's start to the end line; the route template |
| `error`, `error_type` | `internal_error`: the error (with its stack) and its type. `rejected`: `error_type` only |

The level, by the first matching row:

| The stream ended | `reason` | Level |
| --- | --- | --- |
| a Stop | `cancelled` | INFO |
| an error answer | `upstream_error` | WARNING: only the stream shows it |
| an answer (also after a `RUN_ERROR`) | `completed` | INFO |
| a `RUN_ERROR`, or no answer at all | `upstream_error` | WARNING: only the stream shows it |
| the AI call failed (its open, or the stream midway) with a class other than `internal` or `misconfigured` | `upstream_error` | INFO: the call's `upstream.call.end` already reported it at its level |
| our own 4xx inside the stream | `rejected` | `levelFor(class)` (WARNING) |
| anything else (a failed save, a blocked URL, a body-less answer) | `internal_error` | `levelFor(class)`: ERROR with the stack |
| the detached-run cap fired and the partial answer was saved | `client_disconnect` | WARNING |

- **The call line owns an AI-call failure.** The end line does not repeat it at WARNING; it says how the client stream ended.
  A failure that never got a WARNING call line (our own: a blocked URL, an answer with no body) is ERROR on the end line.
- **No content.** No answer text, prompt or frame data is logged, and no error text from the AI service; only an `internal_error`
  (our own failure) logs its error and stack. A frame that does not parse is
  `chat_stream.bad_frame` with `frame` (`RUN_FINISHED`, `RUN_ERROR` at WARNING; `CUSTOM` at DEBUG) and its `bytes`.
- **The browser leaving** is DEBUG (`Client disconnected; …`), in the request's context; the end line reports it when the
  detached run ends. The cap writes no line of its own.
- **No end line** when no stream exists yet: a draining server, `Query is required`, an ownership or validation refusal before the
  stream's headers, and regenerate's checks before its stream. The request's own `http.request.error` line covers them.
- **Known duplicate.** A failed save still logs ERROR twice: the persistence helper's own line and the end line.

## Configuration manager (Node)

The configuration manager routes (`/api/v1/configurationManager`) write no line of their own for a failure they pass on: the
error middleware's `http.request.error` is the one failure line, at its class's level (a refused setting is WARNING
`bad_request`, a key-value store outage ERROR `internal` with one stack), and the access line records the request. A failure
Node wraps keeps what caused it as the error's `cause`: the AI model registry unreachable (503), a container reload that
failed, unreadable Slack bot settings (a `JSON.parse` failure reads `response was not valid JSON`, never the stored text).

- **A save that lost every compare-and-set attempt.** The Slack bot, custom system prompt, web search settings and AI models
  saves answer 409 (`CompareAndSetExhaustedError`), but the `http.request.error` line is ERROR `conflict`, not WARNING: real
  contention rarely wins every attempt, a stuck store does. The error's metadata has `setting` (`slack_bot`, `system_prompt`,
  `web_search`, `ai_models`) and `attempts`, never a value.

- **AI model health check.** A model the AI service's health check refuses, when it is added or updated, is answered with the
  reason for the admin's dialog and one WARNING `ai_model.health_check.failed` with `status` (the check's), `model_type` and
  `provider` in its metadata; never the provider's text, which can quote part of the key. A bulk save whose check fails with
  a 5xx is a 500 whose cause is `{ status }`, never the check's body.
- **AI model rate-limit save that lost a race.** A save that changes only an embedding model's `rateLimit` skips the health
  check; if another save changes the active embedding model (or this model's default mark) before it is written, the route
  answers 409 itself in the documented `{ status, message }` shape. It marks the access line `conflict` and writes one
  WARNING `ai_model.rate_limit_save.conflict` with `model_type`, `provider` and `reason=active_embedding_changed`; never a
  stored value.
- **AI model sign-in changed during a check.** If another save changes how a model signs in while this one is being
  checked, the route answers 409 itself in the `{ status, message }` shape, marks the access line `conflict` and writes
  one WARNING `ai_model.sign_in_changed.conflict` with `model_type` and `provider`.
- **S3 storage check.** A storage save the S3 settings check refuses is answered 400 by the route itself, with each failed
  check's reason for the admin's dialog; the check's WARNING lines are the failure's record (see "Storage (Node)").
- **Embedding model download.** A progress stream that loses the embedding server is one WARNING
  (`Lost connection to embedding server`); the stream tells the browser.
- **Events.** The config event producers write DEBUG `broker.event.published` with `event_type` and `topic`, and ERROR
  `broker.event.publish_failed` when a publish fails (the save already succeeded, so this is the only line).

## Mail delivery (Node)

Each mail job the mail consumer takes from the broker writes exactly one `mail.send.end` line
(`backend/nodejs/apps/src/modules/mail/services/mail.consumer.ts`), after its last attempt. `org_id` comes from the job's envelope.

| Field | Value |
| --- | --- |
| `outcome` | `success`, `failure`, or `skipped` (not attempted) |
| `reason` | failure: `permanent` (the server refused the message), `indeterminate` (the send deadline passed while the server may still deliver it, so it is not retried), `unavailable` (sending is paused after repeated connection failures), `attempts_exhausted`, `budget_exhausted` (no time left for another attempt), `link_failed`, `exception`; skipped: `smtp_not_configured`, `invalid_payload`, `smtp_optional` (a mail sent only if SMTP is set, at INFO) |
| `error_class` | from `mailErrorClass` (`modules/mail/types/mail-event.types.ts`), below |
| `attempt` | turns of the retry loop (0 when none ran). A turn that could not read the SMTP settings counts, though nothing was sent: a job whose settings were unreadable and then missing ends `smtp_not_configured` with `attempt=1` |
| `smtp_code` | the server's reply code (`550`), when it answered |
| `email_template_type`, `duration_ms` | the template (`loginWithOTP`); the job's start to the line |

`mailErrorClass` reads the reply code first, whatever nodemailer's own `code` says:

| Failure | `error_class` | Level |
| --- | --- | --- |
| any 4xx reply (greylisting `450`, `421`, `454`) | `unavailable` | WARNING |
| `530` / `535`, `EAUTH`, a 5xx to `MAIL FROM` (`553` sender rejected, `550` relaying denied), nodemailer's `Invalid sender`, an untrusted TLS certificate or a failed TLS upgrade (`ETLS`) | `misconfigured`: our SMTP settings, every mail fails | ERROR |
| a 5xx to `RCPT TO` or `DATA`, no or invalid recipients, a message larger than the server allows | `bad_request`: this message or recipient | WARNING |
| a 5xx to another command, `EPROTOCOL` | `upstream_5xx` | WARNING |
| a refused or lost connection | `unavailable` | WARNING |
| a connection or send timeout | `timeout` | WARNING |
| an unknown template, anything else | `internal` | ERROR, with the stack when an exception caused it |

A sent mail is INFO; a skipped one is WARNING (`invalid_payload`) or ERROR (`smtp_not_configured`, `misconfigured`). Each retry is
DEBUG `mail.send.retry` (`attempt`, `error_class`, `smtp_code`, `next_retry_ms`).

- **Never logged:** the server's reply (it quotes the recipient: `550 5.1.1 <alice@…>: Recipient address rejected`), recipients,
  the subject, template data (sign-in codes, links) or the message value. A failed write of the mail's audit record logs only
  `error_class` and `error_type`: a store's message can quote the record. The admin notification for a failed mail still names
  the recipients and the reply; that is product text, not a log line.
- **The direct route** (`POST /api/v1/mail/emails/sendEmail`) writes no line of its own: the request's `http.request.error` is
  the one line. A failure the server caused carries a text-free `{ status }` cause, so it is `upstream_5xx`, `unavailable` or
  `timeout` (WARNING), and the client gets that status: 502 (a refused message or a server error), 503 (a temporary refusal
  or a lost connection) or 504 (the deadline passed). Our own failures (an unknown template, our sender refused) stay a 500
  `internal` (ERROR). A refused login or an unreachable server is answered 502 with the admin sentence and is `upstream_5xx`.
  SMTP not set up, or email turned off, is stopped before the send with a 400 `smtp_not_configured`; only email turned off
  while a send is already under way still ends `internal`.
- The notification consumer logs a skipped or failed message with its `type` and `size_bytes`, never its value (a
  `mail.deliveryFailed` notification quotes the recipients). Producers log each publish at DEBUG (`broker.event.published`,
  `event_type`, `topic`).

## Storage (Node)

The storage routes (`/api/v1/document`) write no line of their own for a failure they pass on: the error middleware's
`http.request.error` is the one failure line. When the storage vendor fails a write, a removal or a read check, the answer is
503 (WARNING `unavailable`) and the error's `cause` is `{ status, code }`: the vendor's HTTP status and its error code
(`AccessDenied`, `NoSuchBucket`, `SlowDown`, Azure's `AuthorizationFailure`, a local disk's `ENOENT` or `EACCES`), so a
misconfigured bucket and a throttle read differently. A read the vendor fails still answers 500 (ERROR `internal`), with the
vendor's status and code in the error's `metadata`. The vendor's text is never logged: it can quote the bucket, the object
path and the file name. The providers (`storage/providers/*.ts`) read the status and code through `vendorFailure`
(`storage/providers/vendor-failure.ts`) and hand the text to the error as `vendorText`, never its metadata; a local read's
disk failure is wrapped the same way. Only the S3 settings check reads `vendorText`, for the admin's dialog; its lines never
carry it. A local file the open cannot find (`ENOENT`) is a 404 (WARNING `not_found`) only when its folder is there before and
after the open; a missing folder (an unmounted storage root) is a 500 whose line's `error_message` is
`storage.local_folder_missing`, and any other failure to open the file (`ENOTDIR` included) is a 500 with the OS code as its
`cause`.

- Each upload, update, read, copy, rename and removal is DEBUG, with the object path and never its URL.
- A connector's storage release writes one INFO `Deleted storage documents for a connector` (`connector_id`, `deleted`) when
  it is done, however many calls waited for it. If it fails, the requests that wait log it as any other failure; if none
  waits any more (the last was answered 202), it writes one WARNING `A connector storage release failed after its last
  caller left` with `connector_id`, `error_type` and the vendor's `status` and `code`.
- The S3 client (`storage/providers/s3-client.ts`, service `S3Client`) writes one WARNING per process, on first storage use,
  when storage takes its endpoint from an old variable (`AWS_ENDPOINT_URL_S3`, or `AWS_ENDPOINT_URL`) instead of
  `PIPESHUB_STORAGE_S3_ENDPOINT`, or when one of those is set next to it while other AWS SDKs in the container (boto3, so the
  S3 connector) still read it. The message is fixed (`LEGACY_ENDPOINT_WARNINGS`): `variable` names the old variable and
  `storage_variable` the new one; the endpoint's value is never logged. With `AWS_IGNORE_CONFIGURED_ENDPOINT_URLS=true` an old
  variable next to the new one is not warned about, and the fallback warning says storage is its only reader.
- A document whose saved S3 URL names a host the store is not configured with (an endpoint since renamed or moved) is read
  from the configured store. The first such read of each document in a process writes one WARNING `A stored S3 URL names a
  host the store is not configured with; its key is read from the configured store` with `document_id` and the URL's `host`,
  never the key. A saved URL the provider cannot read is a 400 `STORAGE_URL_UNPARSEABLE` whose metadata holds the URL's
  origin and the document id, never its path.
- The S3 settings check (run when an admin saves the storage settings) writes one INFO `S3 health check completed` with each
  check's `capability` and `passed`; a passed check is DEBUG, and a failed one WARNING (the admin's settings) with `status` and
  `code` when the failure has them (the vendor's for an S3 call, the HTTP status for the signed GET), never its text. A save
  the check refuses is answered 400 by `createStorageConfig` itself, its message quoting the vendor for the admin's dialog,
  so it has no `http.request.error` line; the access line is `bad_request`. When the save kept a stored key pair, the
  message names the failed capabilities only, never the vendor's text.
- The Azure Blob settings check (`checkAzureBlobAccess`, run when an admin saves Azure Blob settings) writes one WARNING
  `Azure Blob Storage settings check failed` with `outcome` (`refused` or `unavailable`) and the vendor's `status` and
  `code`, never its text. `createStorageConfig` answers the save itself, 400 for `refused` and 503 for `unavailable`, with a
  fixed message, so the WARNING is the failure's one line; the access line is `bad_request` or `unavailable`.
- A document whose blob moved but whose record did not is ERROR (`moveTree: blob relocated but the record update failed`): it
  needs a human. Ids go in fields (`document_id`, `connector_id`), never in the message.
- `POST /internal/move-tree` onto its own path (body strings arrive trimmed, so a path ending in a space can equal its
  stored twin) answers 200 `{moved: 0}` and touches nothing. A local move whose files are at neither path is a 404
  `not_found` whose metadata holds no path.
- The indexing writer's relocation of a stored copy (`blob_storage.py`, `_relocate_stored_copy`) writes `blob.relocate.end`
  (INFO `success`; DEBUG `skipped` with `reason=nothing_at_source` when move-tree finds nothing at the source, a 404
  included: the document was just written and reads go through its stored URL) or, when the storage service cannot be
  reached or answers another error, WARNING `blob.relocate.failed` (`log_failure`, no error text) and the copy stays where
  its row says. Both carry `virtual_record_id`, `record_id` and `document_id`, never a path: paths hold record names.

## Connector proxy (Node)

The connector routes (`/api/v1/connectors`, `backend/nodejs/apps/src/modules/tokens_manager`) and the OAuth app config routes
pass each request on to the connector service. They write no line of their own for a failure they pass on: the error
middleware's `http.request.error` is the one failure line, at its class's level, and each call has its `upstream.call.end`.
A read or a change is told by the access line; the connector service logs the change it made under the same request id.
`connector_id`, `connector_type` and `record_id` are bound from the path (`bindConnectorLogFields`, after `guardPathParams`), so
the call, error and access lines of a request about one connector all carry it.

After a sync toggle or a sync-settings save, the schedule is brought in line in the background, and that reconcile writes one
`connector schedule reconcile` line:

| Case | Level | `outcome` | `reason` | Other fields |
| --- | --- | --- | --- | --- |
| one read of the connector's settings (by id, with a service token) failed | DEBUG (its call line or the service already logged it); ERROR for a 2xx without the connector, one of another org, or our own bug | `failure` | `non_2xx`, `not_readable`, `no_envelope`, `other_org`, `no_type`, `request_failed` | `status`, `error` |
| every read failed (3 tries); the hourly repair applies the settings | WARNING | `failure` | `snapshot_failed` | `attempt` |
| every read failed, and recording the change for the hourly repair failed too | ERROR `Could not record a schedule change for the hourly repair` (with `error`), before the WARNING above | | | |

When that ERROR appears and no earlier change of the connector is still pending, the hourly repair does not pick this
change up: save the connector's sync settings again once the connector service answers.
| the reconcile itself | the orchestrator's line (crawling manager) | | | |

A failure after the reconcile (recording it for the hourly repair, or our own bug) is `Background schedule reconcile failed …`
at its class's level; when the orchestrator threw, it already logged the failure and this line is WARNING. `Access explanation
requested` (an admin asking why a person can or cannot read a record) is one INFO line with `record_id`, `status`, `code`,
`outcome`, and `target_user_id` and `admitted` in the metadata.

### Legacy Google Workspace routes (Node)

`POST /api/v1/connectors/getTokenFromCode` and `POST /api/v1/connectors/internal/refreshIndividualConnectorToken` write no line of
their own for a failure: each call to Google's token endpoint has its `upstream.call.end` (with Google's `status`), and the
request has its one `http.request.error`. A failed call to the configuration manager is answered 500 as before. A 5xx's status is the
error's cause, so it is the service's class (`upstream_5xx`, `unavailable`, `timeout`; WARNING); any other answer, a 408 included,
stays `internal` (ERROR). Its body is never logged (it can hold stored credentials). A Google
client id or secret that is not configured is ours: 500 `internal` (ERROR). A refresh that succeeds writes `Access token refreshed
successfully` (INFO); a config reload writes `Connector configuration updated successfully`. A repeat consent that Google answers
without a refresh token keeps the user's stored one and writes `Google sent no refresh token; keeping the stored one` (INFO, no
token values); when none is stored, or the stored one has expired, the request answers 400 (`bad_request`, WARNING) and writes
nothing. The `appEnabled` event the code
exchange publishes is `broker.event.published` (DEBUG, with `event_type` and `topic`). When it cannot be published, the request
answers 503 and its one `http.request.error` (`unavailable`, WARNING) carries the broker error as the cause; the producer writes no
line of its own.

### Health probe (Node)

`GET /api/v1/health` (the Helm probe) checks the stores, the graph and vector databases through the connector service, and
`GET /api/v1/health/services` (the Docker health check and the app's health notice) checks the Python services. Each writes one
`health.check.changed` line when a check's state changes: WARNING when it turns `unhealthy` or `unknown` (the connector service
refused the connection), INFO when it is `healthy` again, DEBUG while a probe finds the state the last one found. The first probe
of a healthy check is DEBUG; a pod that starts before the connector service writes one WARNING per check that needs it and then one
INFO each. The line has `status` (the check's HTTP status), `error_class` and `reason`, with `check`, `state` and `previous` in the
metadata. The state is kept per process.

| `check` | Route | `reason` |
|---|---|---|
| `graph_db`, `vector_db` | `/health` | `timeout`, `request_failed`, `connector_refused` |
| `redis` (the cache, whichever store holds it), `message_broker`, `mongodb` or `postgres`, `kv_store` (etcd only) | `/health` | `timeout`, `check_failed` |
| `query`, `connector` | `/health/services` | `timeout`, `request_failed`, `connection_refused`, `degraded` (a 200 that says so), `unexpected_answer` |

A service's answer body is never logged. The other Python services on `/health/services` do not make its answer unhealthy and
write no line there. A store type the Python services have not written yet is DEBUG (the answer says `pending`). An unexpected failure of
`GET /api/v1/health` goes to the error middleware: one `http.request.error` and a 500.

The Node process asks `query`, `connector`, `indexing` and `docling` for their health itself every 30 seconds
(`watchServiceOutages`; no route has to be called, so it works under Helm with no dashboard open), and writes one ERROR
`health.service.down` with `service`, `state` and `down_s` when one has not been serving for 5 minutes, the container's
start period, so a normal start never alerts. It asks the way readiness does (`probeServiceHealth`: no proxy, no redirect,
no retry), and serving is what readiness counts: a 2xx that says `healthy` or `degraded` (a connector service still syncing). It is the alert for a Python service that is down entirely, whose own lines are
warnings. One per outage: a serving answer ends it. `embedding`, `parsing` and `extraction` are not watched (embedding may be
absent, or download its model for minutes).

`GET /api/v1/health/ready` (the Helm readiness probe, for an image that lists `ready-probes`) writes
`health.ready.service_up` (INFO) once per local service, the first time it answers `healthy` or `degraded` with a 2xx, and
`health.ready.open` (INFO) once, when the last one has; both carry `waited_ms` (since the route was set up, after the
stores and containers are initialised) in the metadata, and the first also `service` (`query`, `connector`, `indexing`,
`kh_read`). A probe that finds a service still starting writes its access line, `http.request.end` with status 503 at
DEBUG (any other 5xx from the route stays WARNING). A pod still not ready after 2 minutes writes one
`health.ready.still_waiting` (WARNING, on the next probe), then at most one every 5 minutes, with `waiting_for` (the names of
the services not yet up, comma-separated) and `waited_ms` in the metadata. After `health.ready.open` the route asks no service
again and writes nothing more.

### Stored configuration (Node)

At start-up the Node services read their broker, cache and database settings from the key-value store. When a stored value
cannot be read or decrypted, the environment's defaults are used, as before, and one WARNING `Stored config unreadable; using
the environment defaults` names the `path`. An unreadable deployment record is rewritten with the Node-owned keys only, with one
WARNING. Neither line logs the error's message for a parse failure: it would quote the decrypted value.

## Configuration store and graph transactions (Python)

- A config read that fails writes one `config.read_failed` (`log_failure` with `config_path`, no error text): WARNING when
  the store could not answer, ERROR otherwise. An encrypted store that answers `None` writes it; with `raise_on_error=True`
  the store raises without logging and `ConfigurationService.get_config` writes it before raising, so a caller that logs the
  raised error again with `log_failure` gets DEBUG.
- A feature-flag read that fails answers the flags' defaults and writes `feature_flags.read_failed` with `flags` and
  `fallback`: `log_failure`, or, when the store already wrote `config.read_failed` for the same error, a WARNING
  `log_event` with the class and type and no text.
- A connector graph transaction that fails is rolled back with one line naming the error's type and store code, never its
  text: WARNING for a write conflict or an outage (the caller retries or reports it), ERROR for anything else.

## Redaction

Both formats redact: the whole text line (message, fields, traceback; in Node, the message, metadata and traceback, not the
typed fields such as `route`), and in JSON every string value. Credentials (bearer and basic tokens, JWTs, known key shapes, URL
passwords and query secrets, private keys, this process's secret env values, and `name=value` pairs whose name is a credential)
are replaced by `[REDACTED]`. A URL whose host a browser and a lenient parser read differently (a `/`, `?` or `#` in the user info, a port that is
not a number, a `%` in the host, a `\` in the authority) is replaced whole by `<redacted-url>` in both runtimes, whatever its case of scheme or
quoting; ordinary URLs (`https://host/p?email=a@b.com`, `medium.com/@alice`, `localhost:8080`) are unchanged. In Node, the text a `JSON.parse` error quotes (`Unexpected token 'x', "…" is not valid JSON`) is
`[REDACTED]`, offending character included, in the message, the metadata and a traceback: it is the start of what failed to
parse, which may be a stored setting or a request body. In text (the message, a traceback, the text format's field list, and any
JSON string value that holds such pairs), a pair value that only describes the credential is kept: a bare
`None`, `null`, `true`, `false`, `undefined`, `present` or `missing`; a time under a time name (`token_expires_at=1730000000`,
`refresh_token_expires_in: 7776000`, also with a fraction, but not a negative number such as `token_ttl=-1` and not
`updated_password=…`); and an `http(s)` URL with no query, fragment or userinfo under `token_url`, `token_uri`, `token_endpoint`,
`authorization_url` or `authorization_endpoint`. A field whose **name** is a credential (`token`, `apiKey`, …) is redacted in both
formats when its value is a string or an object, so a URL or an ISO time passed as a string field stays masked; the rules above
apply to `name=value` pairs inside text, not to a field's own string value. Booleans are always kept, and `None` is `null` in JSON
and left out in text. A number (a Python `int` or `float`) under a credential name follows the pair rule in both formats: it is
kept when it is a non-negative integer of up to 6 digits (`token_count=12`) or a non-negative number in plain decimal form under a
time name (`token_expires_at=1730000000`, `token_expires_in=3600.5`); any other number under a credential name
(`password=73915528`, `token_count=12345678`, `token_ratio=0.5`, `token_ttl=-1`, `1e+16`, NaN) is `"[REDACTED]"` in text and JSON
alike. Other numeric types (`Decimal`, numpy scalars) take the string path and are masked under a credential name. Redaction is a
safety net; it cannot recognise content, so the rules below still apply.

## Personal data

Log lines never carry an email or a person's name (full, display, first or last name, username, login), and never a whole user
object or list. Org and user ids are opaque and may be logged. Never mask (`a***@x.com`), truncate, keep only the domain, or hash an
email: it is still personal data, and an id says more.

Which id replaces it:

- **`target_user_id`**: the PipesHub user id (the users `_id`; `userId` on a graph user) of the user a step acts on, and only
  where the code holds that id: Node `user._id` or `req.user.userId`, Python graph `User.user_id`, or a connector's `created_by`.
  Never `AppUser.id` (a fresh uuid each sync run) or a graph key, which support cannot match. `user_id` stays the caller's id, set
  from the bound context.
- **`source_user_id`**: the provider's id of an external account, and only where that id is opaque: a Google directory id, a
  Microsoft Graph object id, an Atlassian Cloud `accountId`, a Box, Dropbox (`dbmid:`/`dbid:`), Salesforce, GitLab, GitHub (the
  numeric id, not the login), Linear, Notion, Zammad or BookStack id. Some connectors' ids can be an email or a login, so they never
  log one: Gmail individual (`source_user_id` is the address), Nextcloud (the uid is a login), Jira and Confluence Data Center (the
  key can be the username), a Dropbox invitee's `Permission.external_id`, connector core (it can't tell which connector's id it
  has), and every connector that fills `source_user_id` from `user.source_user_id or user.id or user.email`.
- **Neither**: drop the value. Where a count helps, use a counter the code already keeps or the sync run's stats, and keep the
  summary at the old line's level.

In a per-user loop, bind the id once inside the per-user coroutine: `with log_fields(source_user_id=user.source_user_id):` at the
top of the function that `gather` runs. `gather` runs each coroutine in a task that copies the context at the `gather` call, so a
binding made around `asyncio.gather(...)` reaches every coroutine, and all users' lines would carry the same id: bind only fields
they share there (`connector_id`). A binding made while the coroutines are only being created, and ended before `gather`, reaches
none of them. A line about one user's result logged after `gather` passes the id with `extra=`.

If an exception's text can quote an email (a driver error, `Email already in use: <address>`), keep its class only: in Python
pass `include_error_text=False` to `log_failure` (it logs the text by default, and the redactor masks secrets, not emails); in
Node, drop the address from the thrown message. A Node refusal whose sentence must name people or things for the reader ("Carol
isn't in Launch Plan") keeps that sentence as its message and gives the log a fixed one with `withLogMessage(error, text)`
(`libs/errors/base.error.ts`): the logger prints that text as the error's message, in the stack's first line too, and the
client is still answered with the message.

**Finding a user's lines (support).** Get the PipesHub id from the admin console (Users, open the user: the profile URL has
`userId=<id>`) or `GET /api/v1/users?search=<email>` (`_id`), then filter on `user_id=<id>` (requests made by that user) or
`target_user_id=<id>` (sign-in, user management, connector-creator, notification socket and queue, and OAuth token mint and
revoke lines); a delegation's grant and revoke lines carry the person as `subject_user_id=<id>`. A connector's per-user
lines carry `source_user_id`: find that id for the email in the provider's admin console (Google Admin user id, Entra object
id, Atlassian account id, Box or Salesforce user id). For a connector with no opaque id (the list above), per-user lines carry
only `connector_id` and counts: reproduce with a one-user sync, or read the run's `sync_run.end` stats.

**CI.** `.github/scripts/new_lint_findings.py log-pii` (scanner `scripts/log_pii.py`, which reads TypeScript through
`scripts/log_pii_ts.cjs`) fails a pull request that adds an email or a person's name to a log call under `backend/python/app` or
`backend/nodejs/apps/src`, in a new call or in one that already logs one (each value counts): `user.email`, `user_email`, `payload["email"]`, `m.get("emailAddress")`,
`extra={"email": …}`, `{ email }`, `member.name`, `full_name` of a user, `users`. Like the emoji check it counts per file, so
ones already on main do not fail and moving one to another file counts as new. Names of connectors, files, tools, groups and
repos are not findings (`group.email` either), and neither are ids, counts, flags or settings about email (`email_count`,
`bool(user.email)`, `email_format`, `mail_server`), nor a bare `name` or `user` in Python, nor a field named `user` (`{ user: userId }`). It reads names, not values, so an email stored in an id-named field (`source_user_id`, `external_id`) or copied to another
variable is not caught: the rules above still apply, and tests use `tests/support/log_capture.py` (`assert_not_logged`,
`assert_not_logged_mock`) or Node's `assertNotLogged` (`tests/helpers/mock-logger.ts`) with the email seeded into id fields too.
A real false positive is better renamed (`repo_full_name`, `entry` for a tar member); otherwise mark the line of the flagged value
with `# log-pii: ok <reason>` (`// log-pii: ok <reason>` in TypeScript). The mark covers only the values on its line, must be a
comment and must give a reason, and each new one is shown to reviewers as a `LOG-PII-OK` warning. Run the scanner's tests locally
with `TS_MODULE=backend/nodejs/apps/node_modules/typescript python3 -m unittest discover -s scripts -p 'test_*.py'`.

## Conventions

- **Bind ids once** where work enters: an HTTP request, a broker message, a scheduled tick. Never thread ids through call sites.
- **Message = static text or an event name**; ids and values go in fields, not into the message string:
  `logger.info("sync_run.end", extra={"connector_id": cid, "duration_ms": ms})`.
- **Event names** are dotted lowercase: `sync_run.end`, `tool_call.end`, `http.request.end`.
- **Field names** are snake_case and the same in Python and Node: `org_id`, `user_id`, `request_id`, `conversation_id`, `agent_id`,
  `run_id`, `parent_run_id`, `attempt`, `connector_id`, `connector_type`, `record_id`, `kb_id`, `tool`, `tool_call_id`,
  `mcp_server_id`, `toolset_id`, `job`, `template_id`, `workload`, `target_user_id`, `source_user_id`, `duration_ms`, `status`, `error_class`,
  `error_type`, `outcome`, `method`, `route`, `client_ip`, `reason`, `topic`, `message_id`, `event_type`, `disposition`. Node
  audit lines also have `actor`, `target`, `group_id` and `auth_method`. Python also has `ctx_kind`, `ctx_source`, `target_org_id` (the org a cross-org job acted on, outside its bound context), `error_message`
  and `cause_type`, plus `upstream` (on `service.health_check_failed` and `service.call_failed`) and `operation` (on `service.call_failed`); Node's `error` is an object (`error.message`), and Node has `error_message` on `http.request.error` only. Node also has `caused_by_request_id` (see below), `smtp_code` and `email_template_type` (on `mail.send.end`), `upstream` and `network_code` (on
  `upstream.call.end`), `code`, `events`, `bytes`, `ttfb_ms` and `frame` (on `chat_stream.*`), and `citation_id` (on
  `citation_verify.*`, as Python logs it). A Node name that is not a
  typed field (`target_user_id` and `admitted` on the connector explain line; `files`, `succeeded` and `failed` on
  `kb.upload.batch.end`) is kept in the JSON `metadata`, not the ` | k=v`
  suffix; `outcome` is a field only as `success`, `failure`, `partial` or `skipped`.
- **`caused_by_request_id`** (Node only) is the id of the request that scheduled the work, such as a crawl a person set up. The
  scheduled run keeps its own root in `request_id`, so its lines stay one chain. Searching for this field finds the runs one request
  caused, with limits: agent schedule firings do not keep the request that created the schedule, and crawl jobs stored before this
  field existed have no `requestId`, so their runs carry no `caused_by_request_id`.
- **Fields are scalars**: ids, sizes, counts, enums. Never pass a config, a request, a response or a document as a field.
- **Log an error once**, at the layer that handles it, with `error_class.log_failure` (see "Failures"). Lower layers raise
  (`raise … from e`), they do not log and re-raise.
- **Levels**: ERROR = our fault, needs a human. WARNING = degraded, retried, or an upstream 4xx. INFO = lifecycle, about one line
  per unit of work. DEBUG = per item.
  In a sync, the run's own steps (users, groups, the list of containers) keep their lifecycle lines. A container the run syncs
  as a whole (a project, a space, a mailbox, a channel, a bucket, a site, one user's drive) gets one INFO line: its finish line
  with counts where there is one, otherwise its start line. Everything else about a container is DEBUG: an item inside it (a
  record, file, message, folder, attachment), its start line when it has a finish line, a line for one type or one batch of it,
  its filters, sync mode, checkpoint or query, what the run removed from it or read again, a container with nothing to do, a
  container that was removed, and one handled change event. A run step that looks for what is gone keeps its start and finish
  lines; a second count of the same removals, and a line saying nothing was removed, are DEBUG (`sync_run.end` carries
  `records_deleted`). Two kinds of line about a container stay INFO because they are rare and explain a run that does more
  or less than usual: why this run reads the container in full (its branch, path or filter changed, a one-time migration),
  and that part of it was held back (a listing that did not cover everything, a share of the run that is spent).
- **Never log** secrets, tokens, request or response bodies, prompts, document content, emails or names. Log ids, sizes, counts and
  enums. Org and user ids are opaque ids and may be logged; the provider can hash or hide them. Emails and names: see "Personal
  data", which CI checks.
- **No emoji** in log text: the level already says it. CI (`.github/scripts/new_lint_findings.py log-emoji`, scanner
  `scripts/log_emoji.py`) fails a pull request that adds an emoji log call to a file under `backend/python/app`; ones already on
  main do not fail, and moving one to another file counts as new. It reads the direct arguments of any method named after a
  level, so `warnings.warn("✅")` counts too.
- **No blank error text**: `str()` of a timeout and of many other errors is empty, so `f"Fetch failed: {e}"` ends in a colon.
  A message built by hand writes `error_text(e)` (`app.utils.error_class`): `Type: message`, or the type alone where the
  message is empty, masked and capped like `error_message`. It leaves the causes out, so it logs no text `{e}` did not. A
  failure line still uses `log_failure`.
- `scripts/log_readable.py <file or directory>...`, run from the repository root, removes emoji from log text and rewrites
  `{e}`, `{str(e)}` and `%s`-argument `e` in log calls to `error_text(e)`; then run `ruff check --select I --fix` on the
  files it changed.
- Don't change behaviour to add logging.

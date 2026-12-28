# Database runtime (`app/core/db`)

An asyncpg runtime for PostgreSQL behind a connection pooler in transaction mode. Nothing in the app constructs it
unless a feature selects PostgreSQL; the existing stores are untouched.

```python
db = KernelDB(DbConfig.from_env("query"))        # PG_CORE_URL, PG_JOBS_URL, PG_POOLER, PG_STRICT
await db.start()                                 # pools, login check, capability probe, profile epoch

async with db.uow(write=True) as tx:             # one attempt; the org comes from app.core.org_context
    rows = await tx.fetch("/* pipeshub:docs.list */ SELECT id FROM docs WHERE org_id = $1", org_id)

result = await db.run(fn, write=True)            # re-runs fn on 40001 / 40P01 and a safe connection loss
```

* **No org parameter.** `uow()` reads `org_context.current()`; without it `MissingOrgContext` is raised before a
  connection is acquired. `jobs_uow()` needs a `for_org` or `system` context and a jobs DSN.
* **Prologue** (one statement, `uow.py`): switches to `pipeshub_<service>` and writes `app.org_id`,
  `app.request_id` (sanitised), `statement_timeout`, `lock_timeout`, `plan_cache_mode`, `work_mem` with
  `set_config(..., true)`; write UoWs also call `kernel.assert_profile_epoch`. A role other than `none` before the
  switch is a session `SET ROLE` left by an earlier client: `SessionRoleLeak`, the connection is closed. The login
  parses this statement, so write UoWs need the login to hold USAGE on `kernel` and EXECUTE on the fence.
* **No session state, no client reset.** `PooledConnection` sends no reset query. The pooler must run the targeted
  reset (`server_reset_query`, `server_reset_query_always = 1`; the one the tests use is in `backend/db/tests/test_integration.py`). `pg.pooler=azure_pgbouncer` (no prepared-statement
  tracking) turns the asyncpg statement cache off.
* **A unit fails or commits, never half.** A statement error that the body catches leaves the transaction aborted; the unit
  then raises `FailedTransaction` instead of reporting success. Recover inside a unit only with
  `async with tx.savepoint("name"):` (the error is re-raised after `ROLLBACK TO`). Raw `SAVEPOINT`/`ROLLBACK`/`COMMIT` and
  statements that re-bind `app.*`, `role` or `session_authorization` are refused (runtime `UowUsageError`, and the lint).
* **A setting is changed only by its plain name and only for the unit:** `SET LOCAL name = ..` or `set_config('name', value, true)`
  with the name written out. The unit's own (`app.*`, `role`, `session_authorization`, `standard_conforming_strings`) are not changed,
  also not in `settings=`, and statements that run other SQL (`DO`, `CALL`, ..) are refused. `set_config`, `pg_settings`,
  `query_to_xml`, `ts_stat` and `ts_rewrite` are looked for in the whole text, on purpose more widely than the server reads a name:
  `data$set_config` or `'pg_settings'` is refused too. Use another name, or pass the text as a parameter.
* **The server is asked before COMMIT.** Write units run `SELECT now()` right before COMMIT; an aborted transaction
  (`InFailedSQLTransactionError`) raises `FailedTransaction` and rolls back, whatever path caused it (COPY, cancellation,
  anything the flag misses). A unit whose task was cancelled inside it also fails. `BEGIN`/`COMMIT`/`ROLLBACK`/`END`/
  `ABORT`/`SAVEPOINT`/`RELEASE`/`PREPARE TRANSACTION` are refused at runtime (`UowUsageError`), not only by the lint.
* **Protocol-level check.** After every statement the connection must still report an open transaction. A statement
  that ended it (an early COMMIT or ROLLBACK that slipped past the text guard through E-strings, nested comments or quoted
  identifiers) raises `UowUsageError`, fails the unit and discards the connection. An early COMMIT cannot be undone once it
  happened; it is detected immediately and the unit fails loudly. (`COMMIT; BEGIN` in one statement string does not show in
  the connection status; a write unit still catches it, because the `now()` asked before COMMIT differs from the one the unit
  started with, and the text guard refuses the plain forms.)
* **Read units hand their transaction on** (`lane.py`; the main pool of the query service only). A read unit that ended well does not wait for its
  `COMMIT`. The next unit takes the connection over: one with the same `BEGIN` text (org, role, request, limits) goes on in the open transaction, if
  that is `READ COMMITTED` and nothing was changed in it (its `now()` is then up to 0.25 s old); any other ends it in the message that begins its
  own. When none comes, it is committed after 2 ms (20 ms while the event loop is behind).
* **No nesting.** A unit started inside an open one (same task or a child task) raises `UowUsageError` at once; pass `tx`.
  An async generator that holds a unit must be consumed under the org that created it.
* **Prepared statements:** `statement_cache_size` is 0 for every pooler profile; only `PG_POOLER=none` (direct) caches.
* **Errors** (`errors.py`): `SerializationConflict`, `DeadlockDetected` (retried), `DbTimeout`/`LockTimeout`/`PoolTimeout`
  (not retried), `ConnectionLost(retry_safe)`, `CommitOutcomeUnknown`, `SessionRoleLeak`, `ProfileEpochMismatch`,
  `PrologueFailed`, `CapabilityError`. Other asyncpg errors pass through unchanged. A connection that cannot be opened
  (`pool.acquire`, `create_pool`) is `ConnectionLost("cannot connect")` for the OS, 08xxx, 57P01-57P03 and 53300 (`pool.connect_failure`);
  only 53300 (`TooManyConnections`) is not retried, by `run` or by the vector search.
* **Timeouts by class** (`config.py`): query 5 s, api 15 s, indexing 60 s, jobs 15 min; an `org_limits` hook
  (`KernelDB(cfg, org_limits=async fn(org) -> OrgLimits | None)`, default `app.edition.db_org_limits()`) can only lower them.
  The client waits at most the class's budget plus 10 s for any reply (`TimeoutClass.reply_ms`, asyncpg `command_timeout` on
  every pool): past it the connection is dropped and the unit fails with `ConnectionLost` (`CommitOutcomeUnknown` for a COMMIT),
  so a connection that went silent never holds a unit forever (`tests/integration/pg_fault/test_connection_loss.py`).
  The bound follows the pool's class, not a unit's lowered budget. It also cuts a wait in PgBouncer's queue for a server
  connection (before, `query_wait_timeout`, 120 s by default, ended it), and a whole `executemany` batch (the server times
  each row). No reply before BEGIN and the prologue answered is not retried by `run` (`retry_safe` false): the wait may be the
  pooler's queue, which a re-run only lengthens. After they answered, the unit holds a server connection, so the path is dead and
  the usual rule applies (COMMIT not sent; idempotent, or none of the unit's own statements answered), as in Node. A pooled
  connection above `PG_POOL_MIN` idle for `PG_POOL_IDLE_SECONDS` (180 s) is closed, before the 4-minute idle timeout of common
  cloud load balancers drops it without a reset. asyncpg keeps the `PG_POOL_MIN` floor open however long it is idle, so a
  connection idle that long is first asked `SELECT 1` (`pool.went_silent`, `PING_S` = 2 s): no reply or an error, and it is
  terminated and the unit takes the next one (a newly opened connection is not pinged). Nothing of the unit has been sent, so
  this is not a re-run of it. `PG_POOL_IDLE_SECONDS=0` turns off both the idle close and the ping. The wait for a connection
  (`pool_wait_ms`, or the statement budget) covers the pings and replacements too: past it, `PoolTimeout`.
  Once a statement of the unit is lost (`Tx.lost`), later statements and `ROLLBACK TO` fail with that loss and the unit never
  commits, even if the body caught the error: a reply that never came may still come.
* **Capabilities** (`capabilities.py`, `backend/db/capabilities.yaml`): floors and tested-up-to versions as data.
* **Login check** (`login_check.py`, `backend/db/lib/login_check.sql`): `start` refuses, whatever `PG_STRICT` says, when the main
  login, the jobs login or the reserved database (`PG_RESERVED_DATABASE`, when it is set) reaches a role that can read around row
  security: a superuser, BYPASSRLS, REPLICATION, CREATEROLE, a managed service's administrator group,
  `pg_read_all_data`/`pg_write_all_data`, the server-file roles, a role whose policies are `USING (true)` (`pipeshub_backup`,
  `pipeshub_import`, `pipeshub_vetted_*`, and `pipeshub_jobs` except on the jobs pool), an owner of a SECURITY DEFINER function, or
  an owner of a table with row security. The role switch is no boundary (any statement can `RESET ROLE`), so membership counts with
  or without INHERIT or SET. A runtime connects with a `pipeshub_<service>_login` or `pipeshub_jobs`, never an administrator or
  `pipeshub_migrate`. The check runs on the login's own session before any role switch (under the service role `pg_stat_ssl` hides
  the session's TLS row), with `search_path` pinned to `pg_catalog, pg_temp` so no other schema can shadow a catalog name. Not
  checked: `PG_LISTEN_URL`, which runs only `LISTEN`, and `pg_monitor`/`pg_read_all_stats`, which show other sessions' statement
  text but no rows.
* **Catalog and lints** (`catalog.py`, `sql_lint.py`): tag every statement `/* pipeshub:<module>.<fn> */`; record with
  `catalog.recording()`, export JSON, and run `explain_gate` in tests; `sql_lint.scan_paths` flags session SQL,
  string-built SQL and untagged statements in modules that use the runtime; `org_predicate_violations` (needs
  `sqlglot`, a dev dependency) requires `<alias>.org_id = $n` on partitioned tables.

Tests: `tests/unit/core/db` (pure) and `tests/integration/db` (real PostgreSQL + PgBouncer from local binaries; see
the module docstring for the environment variables).

import { AsyncLocalStorage } from 'node:async_hooks';
import { createHash } from 'node:crypto';
import type { Kysely } from 'kysely';
import {
  MissingOrgContext,
  OrgContext,
  SYSTEM_ORG_ID,
  SystemContextNotAllowed,
  currentOrgContext,
  currentOrgContextOrSystem,
} from '../context/orgContext';
import { QueryCatalog } from './catalog';
import {
  ConnectionLost,
  DbFenced,
  DbReadOnly,
  DbTimeout,
  FailedTransaction,
  PoolTimeout,
  DeadlockDetected,
  LockNotAvailable,
  PrologueFailed,
  SerializationFailure,
  SessionRoleLeak,
  UowUsageError,
  WriteIsolationRefused,
  isConnectionLoss,
  isRetryable,
  mapPgError,
} from './errors';
import { kyselyOn } from './kysely';
import { Logger } from '../services/logger.service';
import { TAG_RE, lintSql } from './lint';
import { LockKey, lockKeyArgs } from './lock-keys';
import { emitPlatformEvent } from '../platform-events';

export type Isolation = 'read_committed' | 'repeatable_read' | 'serializable';
export type Pooler =
  'pgbouncer_txn' | 'none' | 'azure_pgbouncer' | 'pgbouncer_session';

/** The slice of `pg.PoolClient` the runtime uses. */
export interface PgClient {
  query(q: {
    text: string;
    values?: unknown[];
    name?: string;
    query_timeout?: number;
  }): Promise<{ rows: unknown[]; rowCount: number | null; command?: string }>;
  release(destroy?: boolean | Error): void;
  /** pg's ReadyForQuery status: 'I' idle (no transaction), 'T' in a transaction, 'E' failed transaction. */
  getTransactionStatus?(): string | null;
  on?(event: 'error', listener: (e: Error) => void): unknown;
  removeListener?(event: 'error', listener: (e: Error) => void): unknown;
}
/** The slice of `pg.Pool` the runtime uses. */
export interface PgPool {
  connect(): Promise<PgClient>;
  /** node-postgres' own counts, when the pool has them: open, open and unused, callers waiting. */
  totalCount?: number;
  idleCount?: number;
  waitingCount?: number;
}

export interface UowOptions {
  /** Role suffix: `node` runs as `pipeshub_node`. Defaults to the runtime's service. */
  service?: string;
  /** Read-only unless set. A write in a read-only unit fails with DbReadOnly. */
  write?: boolean;
  timeoutMs?: number;
  lockTimeoutMs?: number;
  isolation?: Isolation;
  /** Also set `app.org_lineage` (computed by the server). */
  lineage?: boolean;
  /** Force custom plans for this transaction; the only mode in which named statements are accepted. */
  customPlan?: boolean;
  /** Retry on connection loss even after statements ran (never after COMMIT was sent). */
  idempotent?: boolean;
  /** Run with no org (`app.org_id = ''`): lookups that happen before the org is known. Explicit, never inferred. */
  preOrg?: boolean;
  workMem?: string;
}

export interface PgRuntimeConfig {
  pool: PgPool;
  /** Only processes that run jobs have one. */
  jobsPool?: PgPool;
  /** The import login's pool, where a process holds it beside the jobs login's (a test stack); `service: 'import'` units
   * run on it. Absent, they run on `jobsPool` (the copy's own process, whose jobs pool is the import login). */
  importPool?: PgPool;
  defaultService: string;
  pooler?: Pooler;
  /** Write units call `fn(epoch)` in the prologue. `fn` is a schema-qualified function name. */
  fence?: { fn: string; epoch: number | (() => number) };
  /** Every unit is read-only, whatever the caller asked for: the shadow-read runtime (DOC_STORE=shadow) must never write. */
  readOnly?: boolean;
  catalog?: QueryCatalog;
  /** May only lower the class defaults. */
  orgLimits?: (
    ctx: OrgContext,
  ) => { timeoutMs?: number; lockTimeoutMs?: number } | undefined;
  sleep?: (ms: number) => Promise<void>;
}

export interface StatementConfig {
  text: string;
  values?: unknown[];
  /** Named statements are planned once and may turn generic; accepted only in a `customPlan` unit. */
  name?: string;
}

export type UowResult<R = Record<string, unknown>> = {
  rows: R[];
  rowCount: number | null;
};

// timeouts by class (ms): [statement, lock]
const CLASS_TIMEOUTS: Record<string, [number, number]> = {
  node: [15_000, 2_000],
  query: [5_000, 2_000],
  connectors: [60_000, 5_000],
  indexing: [60_000, 5_000],
  jobs: [900_000, 5_000],
  // the one-off copy of an existing install: its statements read and write whole tables (a verify counts a million rows), like a job's
  import: [900_000, 5_000],
};
// How much longer than the unit's statement budget a query waits for a reply. The server ends a statement at its
// statement_timeout and answers; no reply by then plus this means the server or the path to it is gone.
export const REPLY_SLACK_MS = 10_000;
const MAX_RETRIES = 3;
const DIVISION_BY_ZERO = '22012';
const RETRY_BASE_MS = 10;
const SERVICE_RE = /^[a-z][a-z0-9_]{0,30}$/;
const FENCE_FN_RE = /^[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*$/;
const REQUEST_ID_RE = /^[A-Za-z0-9._:-]{1,64}$/;
/** A prologue value that may stand in the text as a quoted literal: nothing in it can end or escape the quotes. */
const LITERAL_RE = /^[A-Za-z0-9._:-]{0,128}$/;

/** Client headers reach `app.request_id`, so anything outside the safe shape is replaced by a hash. */
export function sanitizeRequestId(raw: string | null | undefined): string {
  if (raw && REQUEST_ID_RE.test(raw)) return raw;
  return `invalid-${createHash('sha256')
    .update(raw ?? '')
    .digest('hex')
    .slice(0, 12)}`;
}

const BEGIN: Record<Isolation, string> = {
  read_committed: 'BEGIN ISOLATION LEVEL READ COMMITTED',
  repeatable_read: 'BEGIN ISOLATION LEVEL REPEATABLE READ',
  serializable: 'BEGIN ISOLATION LEVEL SERIALIZABLE',
};

/**
 * One statement, one round trip. `pre` reads the role before the switch (the guard); the LATERAL is correlated
 * to it so it runs after. The fence column is selected so the planner cannot drop the call.
 * The login needs USAGE/EXECUTE on the fence function, because the statement is checked before the role switch.
 * JIT is off in every unit: its statements read rows by key, and a key list's estimate passes jit_above_cost at a few thousand keys,
 * where compiling costs 100-400 ms for a read of a few ms. Set here, it holds on any server (a managed one's configuration is not ours).
 */
function prologueSql(
  fence: string | undefined,
  v: (n: number) => string,
): string {
  // The fence reads the unit's org from app.org_id, which `pre` sets: `s` reads pre.org, so it runs after the materialized `pre`
  // (an order given by that dependency, not by the order of expressions in one select list, which PostgreSQL does not define).
  return `WITH pre AS MATERIALIZED (SELECT current_setting('role') AS r, set_config('app.org_id', ${v(2)}, true) AS org)
SELECT pre.r, s.fence, s.ts FROM pre, LATERAL (
  SELECT set_config('role', ${v(1)}, true), set_config('app.request_id', ${v(3)}, true),
         set_config('app.user_id', ${v(4)}, true), set_config('statement_timeout', ${v(5)}, true),
         set_config('lock_timeout', ${v(6)}, true), set_config('plan_cache_mode', ${v(7)}, true),
         set_config('work_mem', ${v(8)}, true), set_config('jit', 'off', true),
         now()::text AS ts,
         ${fence ? `CASE WHEN ${v(9)}::boolean THEN ${fence}(${v(10)}::int) END` : 'NULL::int'} AS fence
  WHERE pre.r IS NOT NULL AND pre.org IS NOT NULL) s`;
}

const lower = (base: number, ...want: Array<number | undefined>): number =>
  Math.min(base, ...want.filter((w): w is number => w !== undefined));

/**
 * `c` with a reply bound on every query: no reply within `ms` fails the query ('Query read timeout', a ConnectionLost, so the
 * connection is destroyed) instead of holding the unit forever on a connection that went silent.
 *
 * node-pg rejects a timed-out query but keeps the connection, and a late reply could leave the transaction usable. So once a query
 * is lost, `lost` holds its error and every later query fails with it unsent: a unit that caught the error never commits there.
 */
function withReplyBound(
  c: PgClient,
  ms: number,
): PgClient & { readonly lost: Error | undefined } {
  // node-pg starts query_timeout when query() is called, so a statement queued behind another of the unit (Promise.all) would be
  // timed from the queue: send them one after another, in call order as node-pg's own queue does, each timed from when it goes out
  let last: Promise<unknown> = Promise.resolve();
  let lost: Error | undefined;
  return {
    query: (q) => {
      const run = last.then(() => {
        if (lost !== undefined) throw lost;
        return c.query({ ...q, query_timeout: ms }).catch((e: unknown) => {
          if (isConnectionLoss(e)) lost ??= e as Error; // node-pg rejects with Error objects
          throw e;
        });
      });
      last = run.catch(() => undefined);
      return run;
    },
    get lost() {
      return lost;
    },
    release: (d) => c.release(d),
    getTransactionStatus: c.getTransactionStatus?.bind(c),
    on: c.on?.bind(c),
    removeListener: c.removeListener?.bind(c),
  };
}

interface Binding {
  role: string;
  orgId: string;
  userId: string;
  requestId: string;
  ctx?: OrgContext;
}

class Attempt {
  statements = 0;
  commitSent = false;
  /** The transaction timestamp of a write unit; a different one before COMMIT means the transaction ended early. */
  startedAt?: string;
  /** The connection no longer holds the unit's transaction; it is discarded, never returned to the pool. */
  broken = false;
}

export class Tx {
  private active = true;
  /** @internal run by the runtime after COMMIT, outside the unit; dropped when the attempt rolls back */
  readonly committedHooks: Array<() => void | Promise<void>> = [];
  constructor(
    private readonly client: PgClient,
    private readonly run: Attempt,
    private readonly rt: PgRuntime,
    readonly opts: UowOptions,
    readonly service: string,
    readonly orgId: string,
    readonly requestId: string,
  ) {}

  end(): void {
    this.active = false;
  }

  get isActive(): boolean {
    return this.active;
  }

  /**
   * Run `fn` once this unit has committed, after its connection is released; never if it rolls back, nor for an
   * attempt that a retry replaces. An async `fn` is awaited before the unit returns, so what it records is in place
   * when the caller answers. A throw or rejection is logged, not raised.
   */
  afterCommit(fn: () => void | Promise<void>): void {
    this.committedHooks.push(fn);
  }

  /**
   * Run `fn` so that a failure inside it can be caught without aborting the transaction (a duplicate key that is
   * handled, a timeout on one optional statement). Rolls back to the savepoint and rethrows when `fn` throws.
   */
  async savepoint<T>(name: string, fn: () => Promise<T>): Promise<T> {
    if (!/^[a-z_][a-z0-9_]{0,40}$/.test(name))
      throw new UowUsageError(`bad savepoint name '${name}'`);
    await this.exec({ text: `SAVEPOINT ${name}` });
    const hooks = this.committedHooks.length;
    try {
      const out = await fn();
      await this.exec({ text: `RELEASE SAVEPOINT ${name}` });
      return out;
    } catch (e) {
      // what the rolled-back work announced did not happen
      this.committedHooks.length = hooks;
      try {
        await this.exec({ text: `ROLLBACK TO SAVEPOINT ${name}` });
        await this.exec({ text: `RELEASE SAVEPOINT ${name}` });
      } catch {
        // the connection is gone or the transaction cannot continue; the original error is the useful one
      }
      throw e;
    }
  }

  query<R = Record<string, unknown>>(
    textOrConfig: string | StatementConfig,
    values?: unknown[],
  ): Promise<UowResult<R>> {
    const cfg =
      typeof textOrConfig === 'string'
        ? { text: textOrConfig, values }
        : textOrConfig;
    return this.rt.runStatement(this, cfg) as Promise<UowResult<R>>;
  }

  /** @internal */
  async exec(cfg: StatementConfig): Promise<UowResult> {
    if (!this.active)
      throw new UowUsageError(
        'the unit of work has finished; do not keep its handle',
      );
    this.run.statements++;
    try {
      const res = (await this.client.query(cfg)) as UowResult;
      // a statement that smuggled a COMMIT/ROLLBACK past the text guard leaves the connection idle
      if (this.client.getTransactionStatus?.() === 'I') {
        this.run.broken = true;
        throw new FailedTransaction();
      }
      return res;
    } catch (e) {
      throw mapPgError(e);
    }
  }

  /** Blocks until the lock is free, then holds it to commit. */
  async advisoryXactLock(
    key: LockKey,
    objectId: number,
    shared = false,
  ): Promise<void> {
    const fn = shared
      ? 'pg_advisory_xact_lock_shared'
      : 'pg_advisory_xact_lock';
    await this.query(
      `/* pipeshub:kernel.advisory_lock */ SELECT ${fn}($1::int, $2::int)`,
      lockKeyArgs(key, objectId),
    );
  }

  /** Returns false when someone else holds it. */
  async tryAdvisoryXactLock(
    key: LockKey,
    objectId: number,
    shared = false,
  ): Promise<boolean> {
    const fn = shared
      ? 'pg_try_advisory_xact_lock_shared'
      : 'pg_try_advisory_xact_lock';
    const r = await this.query<{ ok: boolean }>(
      `/* pipeshub:kernel.try_advisory_lock */ SELECT ${fn}($1::int, $2::int) AS ok`,
      lockKeyArgs(key, objectId),
    );
    return r.rows[0]?.ok === true;
  }

  /** A Kysely builder bound to this transaction. Every statement it sends carries `tag` and passes the same guards. */
  db<DB = Record<string, never>>(tag: string): Kysely<DB> {
    if (!TAG_RE.test(`/* pipeshub:${tag} */`))
      throw new UowUsageError(`bad statement tag '${tag}'`);
    return kyselyOn<DB>((text, values) =>
      this.query({
        text: `/* pipeshub:${tag} */ ${text}`,
        values: [...values],
      }),
    );
  }
}

export class PgRuntime {
  private readonly pooler: Pooler;
  private readonly sleep: (ms: number) => Promise<void>;

  constructor(private readonly cfg: PgRuntimeConfig) {
    if (!SERVICE_RE.test(cfg.defaultService))
      throw new UowUsageError(`bad service '${cfg.defaultService}'`);
    if (cfg.fence && !FENCE_FN_RE.test(cfg.fence.fn))
      throw new UowUsageError(`bad fence function '${cfg.fence.fn}'`);
    this.pooler = cfg.pooler ?? 'pgbouncer_txn';
    this.sleep = cfg.sleep ?? ((ms) => new Promise((r) => setTimeout(r, ms)));
  }

  /** Org unit: the org comes from the ambient OrgContext. A missing context fails before any connection is taken. */
  async withUow<T>(opts: UowOptions, fn: (tx: Tx) => Promise<T>): Promise<T> {
    const b = this.bindOrg(opts);
    refuseNesting();
    return this.retrying(this.cfg.pool, b, opts, fn);
  }

  /** Job processes only: the jobs pool and role. A system context runs with no org. */
  async withJobsUow<T>(
    opts: UowOptions,
    fn: (tx: Tx) => Promise<T>,
  ): Promise<T> {
    if (!this.cfg.jobsPool)
      throw new UowUsageError('this process has no jobs pool');
    let ctx: OrgContext;
    try {
      ctx = currentOrgContextOrSystem();
    } catch (e) {
      this.countMissing(e);
    }
    refuseNesting();
    // `service: 'import'` is the one-off copy of an existing install: a login of its own, on this pool
    const service = opts.service === 'import' ? 'import' : 'jobs';
    const b = this.binding(service, ctx.orgId ?? '', ctx);
    const pool =
      service === 'import'
        ? (this.cfg.importPool ?? this.cfg.jobsPool)
        : this.cfg.jobsPool;
    return this.retrying(pool, b, { ...opts, service }, fn);
  }

  private countMissing(e: unknown): never {
    if (e instanceof MissingOrgContext)
      emitPlatformEvent('db.unit_of_work.refused', {
        reason: 'org_context_missing',
      });
    throw e;
  }

  private binding(service: string, orgId: string, ctx?: OrgContext): Binding {
    if (!SERVICE_RE.test(service))
      throw new UowUsageError(`bad service '${service}'`);
    return {
      role: `pipeshub_${service}`,
      orgId,
      userId: ctx?.userId ?? '',
      requestId: sanitizeRequestId(ctx?.requestId),
      ctx,
    };
  }

  private bindOrg(opts: UowOptions): Binding {
    const service = opts.service ?? this.cfg.defaultService;
    if (opts.preOrg) return this.binding(service, '');
    let ctx: OrgContext;
    try {
      ctx = currentOrgContext();
    } catch (e) {
      this.countMissing(e);
    }
    if (ctx.orgId === SYSTEM_ORG_ID)
      throw new SystemContextNotAllowed(ctx.source);
    return this.binding(service, ctx.orgId as string, ctx);
  }

  private async retrying<T>(
    pool: PgPool,
    b: Binding,
    opts: UowOptions,
    fn: (tx: Tx) => Promise<T>,
  ): Promise<T> {
    if (this.cfg.readOnly === true && opts.write === true)
      opts = { ...opts, write: false };
    const service = b.role.slice('pipeshub_'.length);
    const write = opts.write ?? false;
    const isolation = opts.isolation ?? 'read_committed';
    if (write && isolation !== 'read_committed')
      throw new WriteIsolationRefused(isolation);
    const started = process.hrtime.bigint();
    let retries = 0;
    let connRetries = 0;
    for (;;) {
      const run = new Attempt();
      try {
        const out = await this.attempt(pool, b, opts, run, fn);
        emitPlatformEvent('db.unit_of_work.completed', {
          service,
          outcome: 'commit',
          durationSeconds: secondsSince(started),
        });
        return out;
      } catch (e) {
        // no reply before the first statement is not retried: the wait may be the pooler's queue, which a retry only lengthens
        const lostEarly =
          (e instanceof ConnectionLost &&
            !e.commitSent &&
            !(e.noReply && run.statements === 0) &&
            (run.statements === 0 || opts.idempotent === true)) ||
          (e instanceof PoolTimeout && (!write || opts.idempotent === true));
        if (isRetryable(e) && retries < MAX_RETRIES) {
          const code = (e as SerializationFailure | DeadlockDetected)
            .sqlstate as string;
          emitPlatformEvent('db.unit_of_work.retried', { cause: code });
          await this.sleep(backoff(retries++));
        } else if (lostEarly && connRetries < 1) {
          connRetries++;
          emitPlatformEvent('db.unit_of_work.retried', {
            cause: 'connection',
          });
          await this.sleep(backoff(0));
        } else {
          emitPlatformEvent('db.unit_of_work.completed', {
            service,
            outcome: outcomeOf(e),
            durationSeconds: secondsSince(started),
          });
          throw e;
        }
      }
    }
  }

  private async attempt<T>(
    pool: PgPool,
    b: Binding,
    opts: UowOptions,
    run: Attempt,
    fn: (tx: Tx) => Promise<T>,
  ): Promise<T> {
    const waited = process.hrtime.bigint();
    const statementMs = this.statementMs(b, opts);
    let client: ReturnType<typeof withReplyBound>;
    try {
      client = withReplyBound(
        await pool.connect(),
        statementMs + REPLY_SLACK_MS,
      );
    } catch (e) {
      throw mapPgError(e);
    }
    emitPlatformEvent('db.connection.acquired', {
      waitSeconds: secondsSince(waited),
    });
    if (pool.totalCount !== undefined) {
      emitPlatformEvent('db.pool.sampled', {
        total: pool.totalCount,
        idle: pool.idleCount ?? 0,
        waiting: pool.waitingCount ?? 0,
      });
    }
    let destroy = false;
    let tx: Tx | undefined;
    let out: T;
    // The pool detaches its own handler while a client is checked out; a connection killed between two statements
    // would otherwise be an uncaught 'error' event. The next statement reports the loss.
    const onClientError = (): void => {
      destroy = true;
    };
    client.on?.('error', onClientError);
    try {
      try {
        const pro = await this.begin(client, b, opts, statementMs);
        const row = pro.rows[0] as { r?: string; ts?: string } | undefined;
        const leaked = row?.r;
        run.startedAt = row?.ts;
        if (leaked !== 'none') {
          destroy = true;
          emitPlatformEvent('db.connection.session_role_leaked');
          throw new SessionRoleLeak(String(leaked));
        }
        if (opts.lineage) {
          await client.query({
            text: "/* pipeshub:kernel.org_lineage */ SELECT set_config('app.org_lineage', array_to_string(kernel.org_lineage(current_setting('app.org_id')), ','), true)",
          });
        }
      } catch (e) {
        throw this.prologueError(e);
      }
      tx = new Tx(
        client,
        run,
        this,
        opts,
        b.role.slice('pipeshub_'.length),
        b.orgId,
        b.requestId,
      );
      const unit = tx;
      out = await unitStorage.run(unit, () => fn(unit));
      if (client.lost !== undefined) throw client.lost; // the unit caught it
      await this.commit(client, run, opts.write === true);
    } catch (e) {
      const mapped = mapPgError(e, run.commitSent);
      if (mapped instanceof ConnectionLost || run.broken) destroy = true;
      if (!run.commitSent && !(mapped instanceof ConnectionLost)) {
        try {
          await client.query({ text: 'ROLLBACK' });
        } catch {
          destroy = true;
        }
      }
      throw mapped;
    } finally {
      tx?.end();
      client.removeListener?.('error', onClientError);
      client.release(destroy || undefined);
    }
    // the unit has committed: a failing hook is logged, never the unit's failure (a caller would retry and write twice)
    for (const hook of tx.committedHooks) {
      try {
        await hook();
      } catch (e) {
        Logger.getInstance({ service: 'PgUow' }).warn(
          'uow.after_commit_failed',
          { error_type: e instanceof Error ? e.name : typeof e },
        );
      }
    }
    return out;
  }

  /**
   * A write unit's COMMIT has a check before it in the same message: the transaction timestamp must still be the prologue's. A statement that
   * ended the transaction and began another (`COMMIT; BEGIN`) changes it. Then, and in an aborted transaction, the check fails, and the server
   * does not run the COMMIT behind it.
   */
  private async commit(
    client: PgClient,
    run: Attempt,
    write: boolean,
  ): Promise<void> {
    const check = `/* pipeshub:kernel.commit_probe */ SELECT 1 / (now()::text = '${String(run.startedAt).replace(/'/g, "''")}')::int;\n`;
    run.commitSent = true;
    let done: { command?: string };
    try {
      const answer: unknown = await client.query({
        text: `${write ? check : ''}COMMIT`,
      });
      // a message of two statements answers with a list of two results
      done = (Array.isArray(answer) ? answer[1] : answer) as {
        command?: string;
      };
    } catch (e) {
      const m = mapPgError(e, true);
      if (m instanceof ConnectionLost) throw m;
      // the server refused, so nothing is committed, and the transaction may still be open: the caller rolls it back
      run.commitSent = false;
      const ended = (e as { code?: string }).code === DIVISION_BY_ZERO;
      if (!ended && !(m instanceof FailedTransaction)) throw e;
      run.broken = true;
      throw new FailedTransaction();
    }
    // COMMIT of an aborted transaction answers ROLLBACK without an error: the writes are gone
    if (done.command === 'ROLLBACK') throw new FailedTransaction();
  }

  private prologueError(e: unknown): unknown {
    // 55000 is what the profile epoch function raises on a mismatch
    if ((e as { code?: string }).code === '55000') return new DbFenced(e);
    const m = mapPgError(e);
    const passThrough = [
      ConnectionLost,
      DbFenced,
      DbReadOnly,
      DbTimeout,
      FailedTransaction,
      PoolTimeout,
      LockNotAvailable,
      SerializationFailure,
      DeadlockDetected,
      SessionRoleLeak,
    ];
    if (passThrough.some((c) => m instanceof c)) return m;
    return new PrologueFailed(e, (e as { code?: string }).code);
  }

  /** BEGIN and the prologue: one message and one round trip, unless a value has to be sent as a parameter. */
  private async begin(
    client: PgClient,
    b: Binding,
    opts: UowOptions,
    statementMs: number,
  ): Promise<{ rows: unknown[] }> {
    const begin =
      BEGIN[opts.isolation ?? 'read_committed'] +
      (opts.write ? '' : ' READ ONLY');
    const values = this.prologueValues(b, opts, statementMs);
    const fence = this.cfg.fence?.fn;
    if (values.every((v) => v == null || LITERAL_RE.test(String(v)))) {
      const literal = (n: number): string => {
        const v = values[n - 1];
        return v == null ? 'NULL' : `'${String(v)}'`;
      };
      // a message of several statements answers with a list of their results
      const results = (await client.query({
        text: `${begin};\n${prologueSql(fence, literal)}`,
      })) as unknown as { rows: unknown[] }[];
      return results[results.length - 1] as { rows: unknown[] };
    }
    await client.query({ text: begin });
    return client.query({
      text: prologueSql(fence, (n) => `$${String(n)}`),
      values,
    });
  }

  private timeouts(b: Binding): [number, number] {
    return CLASS_TIMEOUTS[b.role.slice('pipeshub_'.length)] ?? [15_000, 2_000];
  }

  /** The unit's statement_timeout: its class's, lowered by the caller or the org's limits. */
  private statementMs(b: Binding, opts: UowOptions): number {
    const lim = b.ctx ? this.cfg.orgLimits?.(b.ctx) : undefined;
    return lower(opts.timeoutMs ?? this.timeouts(b)[0], lim?.timeoutMs);
  }

  private prologueValues(
    b: Binding,
    opts: UowOptions,
    statementMs: number,
  ): (string | number | boolean | null)[] {
    const lock = this.timeouts(b)[1];
    const lim = b.ctx ? this.cfg.orgLimits?.(b.ctx) : undefined;
    const values: (string | number | boolean | null)[] = [
      b.role,
      b.orgId,
      b.requestId,
      b.userId,
      String(statementMs),
      String(lower(opts.lockTimeoutMs ?? lock, lim?.lockTimeoutMs)),
      opts.customPlan ? 'force_custom_plan' : 'auto',
      opts.workMem ?? null,
    ];
    if (this.cfg.fence) {
      const e = this.cfg.fence.epoch;
      values.push(opts.write === true, typeof e === 'function' ? e() : e);
    }
    return values;
  }

  /** @internal */
  async runStatement(tx: Tx, st: StatementConfig): Promise<UowResult> {
    const problems = lintSql(st.text);
    if (problems.length)
      throw new UowUsageError(`statement refused: ${problems.join('; ')}`);
    if (st.name && !this.namedAllowed(tx)) {
      throw new UowUsageError(
        'named statements are accepted only in a customPlan unit behind a pooler that tracks them',
      );
    }
    this.cfg.catalog?.record(st.text, st.values ?? []);
    const t0 = process.hrtime.bigint();
    try {
      return await tx.exec(st);
    } finally {
      const site = /pipeshub:(\S+)/.exec(st.text)?.[1] ?? 'untagged';
      emitPlatformEvent('db.query.completed', {
        service: tx.service,
        site,
        access: tx.opts.write ? 'write' : 'read',
        durationSeconds: secondsSince(t0),
      });
    }
  }

  private namedAllowed(tx: Tx): boolean {
    return tx.opts.customPlan === true && this.pooler !== 'azure_pgbouncer';
  }
}

const unitStorage = new AsyncLocalStorage<Tx>();

/** The unit of work running in this async context, if any: code that is handed no `tx` joins it instead of nesting. */
export function activeUnit(): Tx | undefined {
  const t = unitStorage.getStore();
  return t?.isActive ? t : undefined;
}

/**
 * Runs `fn` outside any unit of work open in this async context, so a unit started inside it is a new one on its own
 * connection (it commits independently of the caller's unit). The caller of this must not itself hold a connection it
 * waits on: it needs a second one from the pool.
 */
export function outsideUnit<T>(fn: () => T): T {
  return unitStorage.exit(fn);
}

/** A unit inside a unit takes a second connection and can exhaust the pool; pass `tx` down instead. */
function refuseNesting(): void {
  if (unitStorage.getStore()?.isActive)
    throw new UowUsageError(
      'a unit of work cannot start inside another; pass tx down',
    );
}

function backoff(n: number): number {
  return RETRY_BASE_MS * 2 ** n * (0.5 + Math.random());
}

function secondsSince(t0: bigint): number {
  return Number(process.hrtime.bigint() - t0) / 1e9;
}

function outcomeOf(e: unknown): string {
  return e instanceof Error ? e.constructor.name : 'error';
}

let current: PgRuntime | undefined;

/** Select PostgreSQL for this process. Nothing calls this unless a feature opts in. */
export function configurePg(rt: PgRuntime | undefined): void {
  current = rt;
}

export function pgRuntime(): PgRuntime {
  if (!current)
    throw new UowUsageError('PostgreSQL is not configured for this process');
  return current;
}

export async function withUow<T>(
  opts: UowOptions,
  fn: (tx: Tx) => Promise<T>,
): Promise<T> {
  return pgRuntime().withUow(opts, fn);
}

export async function withJobsUow<T>(
  opts: UowOptions,
  fn: (tx: Tx) => Promise<T>,
): Promise<T> {
  return pgRuntime().withJobsUow(opts, fn);
}

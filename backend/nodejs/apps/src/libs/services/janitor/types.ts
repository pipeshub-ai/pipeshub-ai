import type { Logger } from '../logger.service';
import type { KeyValueStoreService } from '../keyValueStore.service';
import type { ResolvedRetention } from '../../janitor/data-retention';
import type { AttemptLedger } from './state';
import type { AppConfig } from '../../../modules/tokens_manager/config/config';

/** The key-value operations the janitor uses; an org-scoped store fits as long as `/services/janitor/` stays global. */
export type JanitorKv = Pick<
  KeyValueStoreService,
  'get' | 'set' | 'compareAndSet' | 'listKeysInDirectory'
>;

export interface JanitorBatchResult {
  processed: number;
  /** Would-delete in dry-run. */
  deleted: number;
  /** Kept by a rule (a keep-set, attempts exhausted). */
  skipped: number;
  failed: number;
  /** Run another batch in this tick. */
  more: boolean;
  /** Replaces the stored cursor when set. */
  cursor?: Record<string, unknown>;
  backlog?: number;
}

export interface JanitorTaskSwitches {
  enabled: boolean;
  dryRun: boolean;
}

export interface JanitorContext {
  settings: ResolvedRetention;
  task: JanitorTaskSwitches;
  cursor: Record<string, unknown>;
  attempts: AttemptLedger;
  now: Date;
  logger: Logger;
  /** Aborted once the runner has given up on this batch (it ran past the tick's budget) and may release the lease. */
  signal?: AbortSignal;
}

/**
 * One kind of clean-up the Node janitor runs. Rules every task follows:
 * - one batch is one bounded unit (at most 5000 rows); the runner saves the returned cursor before the next batch,
 *   so a crash resumes from it, and checks the tick's time budget only between batches;
 * - stores in order: blob, vector, key-value and document store first, the graph last;
 * - every store call goes through `libs/repositories` or the key-value service, on every backend;
 * - a second run with nothing left reports `deleted: 0` and changes nothing;
 * - in dry-run (`ctx.task.dryRun`) it writes nothing and counts would-deletes in `deleted`;
 * - an item that keeps failing goes through `ctx.attempts`: once blocked it is skipped and counted in `skipped`;
 * - the runner does not cancel a batch it gave up on, so a task checks `ctx.signal` before a destructive write.
 */
export interface JanitorTask {
  /** camelCase, unique across the Python and Node services. */
  name: string;
  /** Default schedule; `JANITOR_<NAME>_INTERVAL_SECONDS` overrides it. */
  intervalMs: number;
  /** False: runs on every replica (the work must be idempotent per replica). */
  leased: boolean;
  defaultEnabled: boolean;
  /** Destructive tasks ship true unless their design says otherwise. */
  defaultDryRun: boolean;
  /** `dataRetention` keys it reads. */
  settingKeys: readonly string[];
  /** False drops the task at start (e.g. a PostgreSQL-only target on a MongoDB deployment). */
  available(): boolean;
  runBatch(ctx: JanitorContext): Promise<JanitorBatchResult>;
}

/** What the registry and an edition's task factories get. */
export interface JanitorDeps {
  logger: Logger;
  /** The unscoped key-value store. */
  kv: KeyValueStoreService;
  /** Service endpoints and signing secrets; tasks that call other services are left out without it. */
  appConfig?: AppConfig;
}

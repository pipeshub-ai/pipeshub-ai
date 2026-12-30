import { randomUUID } from 'crypto';
import type { Logger } from '../logger.service';
import { spawnDetached, system, systemTick } from '../../context/orgContext';
import {
  envBool,
  envSeconds,
  ResolvedRetention,
  taskSwitches,
  upperSnake,
} from '../../janitor/data-retention';
import {
  ConfigStoreUnavailable,
  SecretUnavailable,
} from '../../errors/encryption.errors';
import { emitPlatformEvent } from '../../platform-events';
import { classifyError, levelFor } from '../../utils/error-class';
import { JanitorLease, LeaseFactory, nullLease } from './lease';
import { readRetention } from './settings';
import { AttemptLedger, TaskState, loadState, saveState } from './state';
import type {
  JanitorBatchResult,
  JanitorKv,
  JanitorTask,
  JanitorTaskSwitches,
} from './types';

export const Outcome = {
  NOT_LEADER: 'not_leader',
  DISABLED: 'disabled',
  NOT_DUE: 'not_due',
  FINISHED: 'finished',
  PAUSED: 'paused',
  // saved with the first batch: a run cut short (crash, lost lease) resumes on the next tick
  RUNNING: 'running',
  LOST_LEASE: 'lost_lease',
  FAILED: 'failed',
  SETTINGS_UNREADABLE: 'settings_unreadable',
} as const;
export type Outcome = (typeof Outcome)[keyof typeof Outcome];

const DEFAULT_STARTUP_GRACE_MS = 120_000;
const DEFAULT_TICK_MS = 60_000;
const BACKOFF_BASE_MS = 60_000;
// A run skipped on unreadable settings is tried again this soon, not a whole interval later: it may be a walk half done.
export const SETTINGS_RETRY_MS = 60_000;

/** Thrown by a settings store when there is nothing to read yet (no org set up): skipped quietly, not an error. */
export class JanitorNotSetUpError extends Error {
  constructor(message = 'not set up yet: no organisation exists') {
    super(message);
    this.name = 'JanitorNotSetUpError';
  }
}
const COUNT_KEYS = ['processed', 'deleted', 'skipped', 'failed'] as const;

export interface JanitorRunnerOptions {
  tasks: JanitorTask[];
  /** Where `dataRetention` is read (an edition may point it at one fixed org). */
  settingsStore: () => Promise<Pick<JanitorKv, 'get'>>;
  /** Unscoped: task states are deployment-wide. */
  stateStore: JanitorKv;
  lease: LeaseFactory;
  logger: Logger;
  clock?: () => number;
  tickMs?: number;
  startupGraceMs?: number;
  maxBatchesPerTick?: number;
  maxTickMs?: number;
  owner?: string;
  readSettings?: (store: Pick<JanitorKv, 'get'>) => Promise<ResolvedRetention>;
}

export function taskIntervalMs(task: JanitorTask): number {
  const s = envSeconds(`JANITOR_${upperSnake(task.name)}_INTERVAL_SECONDS`);
  return s === null ? task.intervalMs : s * 1000;
}

function isDue(state: TaskState, intervalMs: number, now: number): boolean {
  if (state.nextAt !== null && now < state.nextAt) return false;
  // a paused run resumes on the next tick; a failed or skipped one once its retry time (nextAt) has passed
  if (
    state.lastOutcome === Outcome.PAUSED ||
    state.lastOutcome === Outcome.RUNNING ||
    state.lastOutcome === Outcome.FAILED ||
    state.lastOutcome === Outcome.SETTINGS_UNREADABLE
  )
    return true;
  return state.lastRunAt === null || now - state.lastRunAt >= intervalMs;
}

/** The level and fields of a failure the janitor retries: an outage is a warning on each try, our own fault an error. */
function describeFailure(error: unknown): {
  level: ReturnType<typeof levelFor>;
  fields: { error: string; error_class: string; reason?: string };
} {
  // A stored value we cannot decrypt is a 503 to a request, but no retry fixes it: our configuration, not an outage.
  const errorClass =
    error instanceof SecretUnavailable ? 'misconfigured' : classifyError(error);
  const reason: unknown =
    error instanceof ConfigStoreUnavailable ||
    error instanceof SecretUnavailable
      ? error.metadata?.reason
      : undefined;
  return {
    level: levelFor(errorClass),
    fields: {
      error: error instanceof Error ? error.message : String(error),
      error_class: errorClass,
      ...(typeof reason === 'string' && { reason }),
    },
  };
}

/**
 * Rejects when `work` has not settled in `ms`, and aborts `signal` then. The work is not cancelled: once the tick
 * gives up, the lease is released and another replica may take the task, so a task with side effects checks
 * `ctx.signal` before each one.
 */
function withinMs<T>(
  work: (signal: AbortSignal) => Promise<T>,
  ms: number,
): Promise<T> {
  const controller = new AbortController();
  let timer: NodeJS.Timeout | undefined;
  const timeout = new Promise<never>((_, reject) => {
    timer = setTimeout(() => {
      const error = new Error(`batch took longer than ${String(ms)} ms`);
      // Settled first: work that an abort listener resolves would otherwise win the race and count as finished.
      reject(error);
      controller.abort(error);
    }, ms);
    timer.unref();
  });
  // A synchronous throw from `work` becomes a rejection here, so the timer below is still cleared.
  const running = new Promise<T>((resolve) => {
    resolve(work(controller.signal));
  });
  return Promise.race([running, timeout]).finally(() => {
    clearTimeout(timer);
  });
}

/** Set variables that shorten a window below its floor or force a task live; meant for tests, so said loudly. */
export function retentionEnvOverrides(
  env: NodeJS.ProcessEnv = process.env,
): string[] {
  return Object.keys(env)
    .filter(
      (k) =>
        (env[k] ?? '').trim() !== '' &&
        ((k.startsWith('DATA_RETENTION_') && k.endsWith('_SECONDS')) ||
          (k.startsWith('JANITOR_') && k.endsWith('_DRY_RUN'))),
    )
    .sort();
}

/**
 * `NAME (value)`, with the value as the janitor reads it. Text it cannot read is not printed. Not `NAME=value`: the log
 * redaction masks such a pair when a task's name holds a word like `credential`.
 */
function describeOverride(name: string): string {
  if (name.endsWith('_DRY_RUN')) {
    const dryRun = envBool(name);
    return `${name} (${dryRun === null ? 'ignored, not true or false' : String(dryRun)})`;
  }
  const seconds = envSeconds(name);
  return `${name} (${seconds === null ? 'ignored, not a number' : `${String(seconds)} s`})`;
}

export const janitorDisabled = (
  env: NodeJS.ProcessEnv = process.env,
): boolean => (env.JANITOR_DISABLED ?? '').trim().toLowerCase() === 'true';

/**
 * The Node janitor: one loop that ticks every task in turn. A tick checks the interval, takes the task's lease, reads
 * the settings (unreadable means nothing runs), applies the task's `enabled` switch, then runs batches until the task
 * reports no more, the batch or time budget is spent (`paused`; the next tick continues) or the lease is lost. The
 * state is saved after every batch.
 */
export class JanitorRunner {
  private readonly clock: () => number;
  private readonly owner: string;
  private readonly leases = new Map<string, JanitorLease>();
  private timer: NodeJS.Timeout | null = null;
  private loop: Promise<void> | null = null;
  private stopped = false;

  constructor(private readonly opts: JanitorRunnerOptions) {
    this.clock = opts.clock ?? Date.now;
    this.owner = opts.owner ?? `janitor:${randomUUID()}`;
  }

  get tasks(): readonly JanitorTask[] {
    return this.opts.tasks;
  }

  start(): void {
    if (this.timer || this.stopped) return;
    const grace = envSeconds('JANITOR_STARTUP_GRACE_SECONDS');
    const graceMs =
      grace !== null
        ? grace * 1000
        : (this.opts.startupGraceMs ?? DEFAULT_STARTUP_GRACE_MS);
    this.opts.logger.info('Janitor started', {
      tasks: this.opts.tasks.map((t) => t.name),
    });
    const overrides = retentionEnvOverrides();
    if (overrides.length > 0)
      this.opts.logger.warn(
        'Janitor: these variables override the data retention settings, the floors and dry-run included',
        { variables: overrides.map(describeOverride) },
      );
    this.schedule(graceMs);
  }

  private schedule(ms: number): void {
    if (this.stopped) return;
    // the timer outlives the caller's context: a tick must not carry whichever org was bound when it was created
    this.timer = spawnDetached(() =>
      setTimeout(
        systemTick(() => {
          this.loop = this.runAll().finally(() => {
            this.loop = null;
            const tick = envSeconds('JANITOR_TICK_SECONDS');
            this.schedule(
              tick !== null && tick > 0
                ? tick * 1000
                : (this.opts.tickMs ?? DEFAULT_TICK_MS),
            );
          });
        }, 'janitor'),
        ms,
      ),
    );
    this.timer.unref();
  }

  async stop(): Promise<void> {
    this.stopped = true;
    if (this.timer) clearTimeout(this.timer);
    this.timer = null;
    if (this.loop) await this.loop;
    for (const lease of this.leases.values()) {
      try {
        await lease.release();
      } catch {
        // the lease lapses on its own
      }
    }
  }

  private async runAll(): Promise<void> {
    for (const task of this.opts.tasks) {
      if (this.stopped) return;
      try {
        await this.tick(task);
      } catch (error) {
        const { level, fields } = describeFailure(error);
        this.opts.logger[level]('Janitor tick failed', {
          task: task.name,
          ...fields,
        });
        emitPlatformEvent('janitor.task.ran', {
          task: task.name,
          outcome: Outcome.FAILED,
        });
      }
    }
  }

  private leaseFor(task: JanitorTask): JanitorLease {
    if (!task.leased) return nullLease;
    let lease = this.leases.get(task.name);
    if (!lease) {
      lease = this.opts.lease(task.name, this.owner);
      this.leases.set(task.name, lease);
    }
    return lease;
  }

  /** One task: run it if it is due and this replica holds its lease. */
  async tick(task: JanitorTask): Promise<Outcome> {
    const intervalMs = taskIntervalMs(task);
    const first = await loadState(this.opts.stateStore, task.name);
    if (!isDue(first, intervalMs, this.clock())) return Outcome.NOT_DUE;
    const lease = this.leaseFor(task);
    if (!(await lease.tryAcquire())) {
      this.opts.logger.debug('Janitor task: not leader', { task: task.name });
      emitPlatformEvent('janitor.task.ran', {
        task: task.name,
        outcome: Outcome.NOT_LEADER,
      });
      return Outcome.NOT_LEADER;
    }
    let outcome: Outcome;
    try {
      outcome = await system(`janitor.${task.name}`, () =>
        this.run(task, lease, intervalMs),
      );
    } finally {
      if (task.leased) await lease.release();
    }
    emitPlatformEvent('janitor.task.ran', {
      task: task.name,
      outcome: outcome,
    });
    return outcome;
  }

  private async run(
    task: JanitorTask,
    lease: JanitorLease,
    intervalMs: number,
  ): Promise<Outcome> {
    const store = this.opts.stateStore;
    // read again under the lease: another replica may have run the task since the first read
    const state = await loadState(store, task.name);
    const now = this.clock();
    if (!isDue(state, intervalMs, now)) return Outcome.NOT_DUE;
    let settings: ResolvedRetention;
    try {
      const settingsStore = await this.opts.settingsStore();
      settings = await (this.opts.readSettings ?? readRetention)(settingsStore);
    } catch (error) {
      // Before setup there are no settings and nothing to clean: logged at debug, so a fresh install logs no error.
      const message =
        'Janitor task skipped: the data retention settings could not be read';
      if (error instanceof JanitorNotSetUpError) {
        this.opts.logger.debug(message, {
          task: task.name,
          error: error.message,
        });
      } else {
        const { level, fields } = describeFailure(error);
        this.opts.logger[level](message, { task: task.name, ...fields });
      }
      state.service = 'node';
      state.lastOutcome = Outcome.SETTINGS_UNREADABLE;
      state.nextAt = now + Math.min(intervalMs, SETTINGS_RETRY_MS);
      await saveState(store, task.name, state);
      return Outcome.SETTINGS_UNREADABLE;
    }
    const switches = taskSwitches(settings, task.name, {
      enabled: task.defaultEnabled,
      dryRun: task.defaultDryRun,
    });
    state.service = 'node';
    state.enabled = switches.enabled;
    state.dryRun = switches.dryRun;
    if (!switches.enabled) {
      state.lastRunAt = now;
      state.lastOutcome = Outcome.DISABLED;
      await saveState(store, task.name, state);
      return Outcome.DISABLED;
    }
    if (
      state.lastOutcome !== Outcome.PAUSED &&
      state.lastOutcome !== Outcome.RUNNING
    )
      state.lastCounts = {};
    const counts: Record<string, number> = {};
    for (const k of COUNT_KEYS) counts[k] = state.lastCounts[k] ?? 0;
    state.lastRunAt = now;
    state.lastOutcome = Outcome.RUNNING;
    const ledger = new AttemptLedger(state.attempts, now, {
      logger: this.opts.logger,
    });
    const maxTickMs = this.opts.maxTickMs ?? 300_000;
    const deadline = this.clock() + maxTickMs;
    const maxBatches = this.opts.maxBatchesPerTick ?? 50;
    for (let batches = 0; ;) {
      if (batches > 0 && !(await lease.refresh())) {
        this.opts.logger.warn('Janitor task lost its lease; it stops here', {
          task: task.name,
          batches,
        });
        return Outcome.LOST_LEASE;
      }
      const started = this.clock();
      let result: JanitorBatchResult;
      try {
        // A batch that hangs past the lease would let a second replica run the same cursor.
        result = await withinMs(
          (signal) =>
            task.runBatch({
              settings,
              task: switches,
              cursor: { ...state.cursor },
              attempts: ledger,
              now: new Date(this.clock()),
              logger: this.opts.logger,
              signal,
            }),
          maxTickMs,
        );
      } catch (error) {
        return this.failed(task, state, counts, intervalMs, error);
      }
      emitPlatformEvent('janitor.batch.finished', {
        task: task.name,
        durationSeconds: Math.max(0, this.clock() - started) / 1000,
      });
      batches += 1;
      this.apply(task, state, counts, result, switches);
      let outcome: Outcome | null = null;
      if (!result.more) outcome = Outcome.FINISHED;
      else if (batches >= maxBatches || this.clock() >= deadline)
        outcome = Outcome.PAUSED;
      if (outcome !== null) {
        state.lastOutcome = outcome;
        state.consecutiveFailures = 0;
        state.nextAt = null;
        if (outcome === Outcome.FINISHED) state.lastFinishedAt = this.clock();
      }
      // saved after every batch: a crash resumes from the last saved cursor
      await saveState(store, task.name, state);
      if (outcome !== null) {
        const total =
          (counts.processed ?? 0) +
          (counts.deleted ?? 0) +
          (counts.failed ?? 0);
        if (total > 0 || outcome === Outcome.PAUSED)
          this.opts.logger.info(`janitor ${task.name} ${outcome}`, {
            ...counts,
            dryRun: switches.dryRun,
          });
        return outcome;
      }
    }
  }

  private apply(
    task: JanitorTask,
    state: TaskState,
    counts: Record<string, number>,
    result: JanitorBatchResult,
    switches: JanitorTaskSwitches,
  ): void {
    for (const k of COUNT_KEYS)
      counts[k] = (counts[k] ?? 0) + Math.max(0, Math.trunc(result[k] || 0));
    state.lastCounts = { ...counts };
    for (const k of ['deleted', 'skipped', 'failed'] as const)
      emitPlatformEvent('janitor.items.processed', {
        task: task.name,
        result: k,
        count: result[k] || 0,
        dryRun: switches.dryRun,
      });
    if (result.cursor !== undefined) state.cursor = result.cursor;
    if (result.backlog !== undefined) {
      state.backlog = result.backlog;
      emitPlatformEvent('janitor.backlog.measured', {
        task: task.name,
        pending: result.backlog,
      });
    }
    if (switches.dryRun && result.deleted > 0)
      this.opts.logger.info(
        `janitor ${task.name} dry-run: would delete ${result.deleted}`,
        {
          processed: result.processed,
          skipped: result.skipped,
          failed: result.failed,
        },
      );
  }

  private async failed(
    task: JanitorTask,
    state: TaskState,
    counts: Record<string, number>,
    intervalMs: number,
    error: unknown,
  ): Promise<Outcome> {
    state.consecutiveFailures += 1;
    state.lastOutcome = Outcome.FAILED;
    state.lastCounts = { ...counts };
    const backoff = Math.min(
      intervalMs,
      BACKOFF_BASE_MS * 2 ** state.consecutiveFailures,
    );
    state.nextAt = this.clock() + backoff;
    const { level, fields } = describeFailure(error);
    this.opts.logger[level](
      'Janitor batch failed; it resumes from its cursor',
      {
        task: task.name,
        consecutiveFailures: state.consecutiveFailures,
        ...fields,
      },
    );
    await saveState(this.opts.stateStore, task.name, state);
    return Outcome.FAILED;
  }
}

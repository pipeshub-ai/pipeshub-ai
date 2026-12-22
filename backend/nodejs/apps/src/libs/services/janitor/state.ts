import type { Logger } from '../logger.service';
import { DAY_MS } from '../../janitor/data-retention';
import type { JanitorKv } from './types';

/**
 * Each janitor task's saved progress at `/services/janitor/<name>/state`. The JSON shape is the Python janitor's
 * (`app/services/janitor/state.py`), so the status endpoint reads both the same way.
 */
export const STATE_PREFIX = '/services/janitor/';
export const MAX_ATTEMPTS = 5;
export const ATTEMPTS_RESET_MS = 7 * DAY_MS;
export const ATTEMPTS_CAP = 1000;

export const stateKey = (name: string): string =>
  `${STATE_PREFIX}${name}/state`;

export interface AttemptEntry {
  n: number;
  first: number;
}

export interface TaskState {
  /** 'python' or 'node' */
  service: string;
  cursor: Record<string, unknown>;
  lastRunAt: number | null;
  lastFinishedAt: number | null;
  lastOutcome: string;
  lastCounts: Record<string, number>;
  dryRun: boolean;
  enabled: boolean;
  consecutiveFailures: number;
  nextAt: number | null;
  backlog: number | null;
  attempts: Record<string, AttemptEntry>;
}

export const emptyState = (service = 'node'): TaskState => ({
  service,
  cursor: {},
  lastRunAt: null,
  lastFinishedAt: null,
  lastOutcome: '',
  lastCounts: {},
  dryRun: false,
  enabled: true,
  consecutiveFailures: 0,
  nextAt: null,
  backlog: null,
  attempts: {},
});

const isObject = (v: unknown): v is Record<string, unknown> =>
  v !== null && typeof v === 'object' && !Array.isArray(v);

const intOrNull = (v: unknown): number | null =>
  typeof v === 'number' && Number.isFinite(v) ? Math.trunc(v) : null;

/** A stored value as an object; a JSON string may be encoded twice (Python's dict through Redis). */
export function parseStored(raw: unknown): unknown {
  let value = raw;
  for (let i = 0; i < 2 && typeof value === 'string'; i += 1)
    value = JSON.parse(value);
  return value;
}

export function stateFromStored(raw: unknown, service = 'node'): TaskState {
  const s = parseStored(raw);
  if (!isObject(s)) return emptyState(service);
  const counts: Record<string, number> = {};
  if (isObject(s.lastCounts))
    for (const [k, v] of Object.entries(s.lastCounts)) {
      const n = intOrNull(v);
      if (n !== null) counts[k] = n;
    }
  const attempts: Record<string, AttemptEntry> = {};
  if (isObject(s.attempts))
    for (const [item, e] of Object.entries(s.attempts)) {
      if (!isObject(e)) continue;
      const n = intOrNull(e.n);
      const first = intOrNull(e.first);
      if (n !== null && first !== null) attempts[item] = { n, first };
    }
  return {
    service: typeof s.service === 'string' && s.service ? s.service : service,
    cursor: isObject(s.cursor) ? s.cursor : {},
    lastRunAt: intOrNull(s.lastRunAt),
    lastFinishedAt: intOrNull(s.lastFinishedAt),
    lastOutcome: typeof s.lastOutcome === 'string' ? s.lastOutcome : '',
    lastCounts: counts,
    dryRun: s.dryRun === true,
    enabled: s.enabled !== false,
    consecutiveFailures: intOrNull(s.consecutiveFailures) ?? 0,
    nextAt: intOrNull(s.nextAt),
    backlog: intOrNull(s.backlog),
    attempts,
  };
}

/** The task's state; empty when none is saved. A failed read throws: the tick is skipped. */
export async function loadState(
  kv: JanitorKv,
  name: string,
): Promise<TaskState> {
  return stateFromStored(await kv.get<string>(stateKey(name)));
}

export async function saveState(
  kv: JanitorKv,
  name: string,
  state: TaskState,
): Promise<void> {
  // secret-writes: not a configuration key (a janitor task's state, plain text by the key registry, never a secret)
  await kv.set<string>(stateKey(name), JSON.stringify(state));
}

/**
 * Failed attempts per item, kept in the task's state. An item that failed `maxAttempts` times is blocked until
 * `resetAfterMs` after its first failure, then tried again from zero, so one item that always fails is skipped and
 * counted instead of holding the cursor. Items are task-defined ids (`org:<id>`), never secrets or emails.
 */
export class AttemptLedger {
  private warnedCap = false;

  constructor(
    private readonly entries: Record<string, AttemptEntry>,
    private readonly nowMs: number,
    private readonly opts: {
      maxAttempts?: number;
      resetAfterMs?: number;
      cap?: number;
      logger?: Logger;
    } = {},
  ) {
    for (const [item, e] of Object.entries(entries))
      if (this.expired(e)) Reflect.deleteProperty(entries, item);
  }

  private get maxAttempts(): number {
    return this.opts.maxAttempts ?? MAX_ATTEMPTS;
  }

  private expired(e: AttemptEntry): boolean {
    return (
      this.nowMs - e.first >= (this.opts.resetAfterMs ?? ATTEMPTS_RESET_MS)
    );
  }

  attempts(item: string): number {
    const e = this.entries[item];
    return e === undefined || this.expired(e) ? 0 : e.n;
  }

  blocked(item: string): boolean {
    return this.attempts(item) >= this.maxAttempts;
  }

  fail(item: string): void {
    const e = this.entries[item];
    if (e !== undefined && !this.expired(e)) {
      e.n += 1;
      return;
    }
    Reflect.deleteProperty(this.entries, item);
    const cap = this.opts.cap ?? ATTEMPTS_CAP;
    while (Object.keys(this.entries).length >= cap) {
      let oldest: string | null = null;
      for (const [k, v] of Object.entries(this.entries))
        if (
          oldest === null ||
          v.first < (this.entries[oldest]?.first ?? Infinity)
        )
          oldest = k;
      if (oldest === null) break;
      Reflect.deleteProperty(this.entries, oldest);
      if (!this.warnedCap) {
        this.warnedCap = true;
        this.opts.logger?.warn(
          'Janitor attempt ledger is full; dropping the oldest',
          { cap },
        );
      }
    }
    this.entries[item] = { n: 1, first: this.nowMs };
  }

  ok(item: string): void {
    Reflect.deleteProperty(this.entries, item);
  }

  get size(): number {
    return Object.keys(this.entries).length;
  }
}

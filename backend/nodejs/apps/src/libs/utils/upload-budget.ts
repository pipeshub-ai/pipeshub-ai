import { parsePositiveIntSafe } from './env.utils';

const MIB = 1024 * 1024;
export const DEFAULT_UPLOAD_IDLE_TIMEOUT_SECONDS = 60;
export const DEFAULT_UPLOAD_MEMORY_BUDGET_MB = 512;

/** One request's share of an `UploadMemoryBudget`. */
export interface UploadReservation {
  /** Takes `bytes` more for a body whose length was not declared; false when they do not fit beside other uploads. */
  grow(bytes: number): boolean;
  /** Gives the share back. Safe to call more than once. */
  release(): void;
}

/**
 * The request bytes that uploads buffered in memory may hold at once, across the process (F11). A retry of a large
 * upload while the dropped first attempt still held its body put two copies in memory and got Node killed; past
 * this budget a new upload is refused with a time to retry instead.
 *
 * An upload that does not fit is still admitted while the other uploads together hold at most half the budget: its
 * route's own byte cap bounds it, so a file the size limit allows is not refused because small uploads are in flight
 * (the web app's concurrent batches, an indexing write), while a second large upload beside a first still is.
 */
export class UploadMemoryBudget {
  private inUse = 0;
  private holders = 0;

  constructor(readonly limitBytes: number) {}

  get bytesInUse(): number {
    return this.inUse;
  }

  /** The requests holding a share, however small. */
  get holderCount(): number {
    return this.holders;
  }

  /** Whether `bytes` more fit beside the `others` bytes the other uploads hold (see the class note). */
  private fits(others: number, bytes: number): boolean {
    return others + bytes <= this.limitBytes || others <= this.limitBytes / 2;
  }

  tryReserve(bytes: number): UploadReservation | null {
    if (!this.fits(this.inUse, bytes)) return null;
    this.holders += 1;
    this.inUse += bytes;
    let held = bytes;
    let released = false;
    return {
      grow: (more: number): boolean => {
        if (released) return false;
        if (!this.fits(this.inUse - held, held + more)) return false;
        this.inUse += more;
        held += more;
        return true;
      },
      release: (): void => {
        if (released) return;
        released = true;
        this.holders -= 1;
        this.inUse -= held;
      },
    };
  }
}

/** How uploads are bounded beyond their byte cap: the idle cutoff for every upload, the budget for in-memory ones. */
export interface UploadGuard {
  /** An upload that sends nothing for this long is cut. */
  idleTimeoutMs: number;
  budget: UploadMemoryBudget;
}

// setTimeout fires at once for a delay past 2^31 - 1 ms, which would cut every upload.
const MAX_TIMER_MS = 2 ** 31 - 1;

/** The guard from `UPLOAD_IDLE_TIMEOUT_SECONDS` and `UPLOAD_MEMORY_BUDGET_MB`; a blank or malformed value keeps the default. */
export function uploadGuardFromEnv(
  env: NodeJS.ProcessEnv = process.env,
): UploadGuard {
  // Compose passes an unset setting as an empty value.
  const setting = (name: string): string | undefined => {
    const value = env[name]?.trim();
    return value === undefined || value === '' ? undefined : value;
  };
  const idleSeconds = parsePositiveIntSafe(
    setting('UPLOAD_IDLE_TIMEOUT_SECONDS'),
    DEFAULT_UPLOAD_IDLE_TIMEOUT_SECONDS,
    'UPLOAD_IDLE_TIMEOUT_SECONDS',
  );
  const budgetMb = parsePositiveIntSafe(
    setting('UPLOAD_MEMORY_BUDGET_MB'),
    DEFAULT_UPLOAD_MEMORY_BUDGET_MB,
    'UPLOAD_MEMORY_BUDGET_MB',
  );
  return {
    idleTimeoutMs: Math.min(idleSeconds * 1000, MAX_TIMER_MS),
    budget: new UploadMemoryBudget(budgetMb * MIB),
  };
}

let processGuard: UploadGuard | undefined;

/** The process's one guard: every upload route shares the budget, read from the environment on first use. */
export function processUploadGuard(): UploadGuard {
  processGuard ??= uploadGuardFromEnv();
  return processGuard;
}

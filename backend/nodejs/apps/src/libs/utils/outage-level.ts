/** How long a store or broker may keep failing before one line alerts: the Python consume loops escalate after about as long. */
export const OUTAGE_ERROR_AFTER_MS = 30_000;

/**
 * The level for each failure of something that retries by itself (a reconnect, a consume loop): `warn`, and `error` once,
 * when it has been failing for `afterMs`. A success ends the outage, so the next one can alert again.
 *
 * Some sources report their errors but never their recovery (the Redis client's `error` events): for them a quiet spell
 * of `afterMs` without a failure also ends the outage. A caller that sees each success and calls `recovered()` (a health
 * check, a delivery) passes `seesRecovery`, so failures further apart than `afterMs` still add up to one outage.
 */
export class OutageLevel {
  private since: number | undefined;
  private last = 0;
  private alerted = false;
  private began = false;
  private readonly now: () => number;
  private readonly seesRecovery: boolean;

  constructor(
    private readonly afterMs = OUTAGE_ERROR_AFTER_MS,
    options: { now?: () => number; seesRecovery?: boolean } = {},
  ) {
    this.now = options.now ?? (() => Date.now());
    this.seesRecovery = options.seesRecovery ?? false;
  }

  failed(): 'warn' | 'error' {
    const at = this.now();
    if (
      !this.seesRecovery &&
      this.since !== undefined &&
      at - this.last >= this.afterMs
    )
      this.recovered();
    this.began = this.since === undefined;
    this.since ??= at;
    this.last = at;
    if (this.alerted || at - this.since < this.afterMs) return 'warn';
    this.alerted = true;
    return 'error';
  }

  /** Whether the last failure was the first of its outage. */
  get justBegan(): boolean {
    return this.began;
  }

  /** Milliseconds since the outage began, 0 when there is none. */
  downMs(): number {
    return this.since === undefined ? 0 : this.now() - this.since;
  }

  recovered(): void {
    this.since = undefined;
    this.alerted = false;
  }
}

/**
 * An `error` listener that logs an outage when it begins and once more if it lasts, not at every reconnect attempt.
 * A caller that sees the client's `ready` event calls `recovered()`, so an outage soon after is logged as a new one.
 */
export const oncePerOutage = (
  log: (level: 'warn' | 'error', error: unknown) => void,
): ((error: unknown) => void) & { recovered: () => void } => {
  const outage = new OutageLevel();
  const onError = (error: unknown): void => {
    const level = outage.failed();
    if (level === 'error' || outage.justBegan) log(level, error);
  };
  return Object.assign(onError, {
    recovered: (): void => {
      outage.recovered();
    },
  });
};

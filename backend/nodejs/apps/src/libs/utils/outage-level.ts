/** How long a store or broker may keep failing before one line alerts: the Python consume loops escalate after about as long. */
export const OUTAGE_ERROR_AFTER_MS = 30_000;

/**
 * The level for each failure of something that retries by itself (a reconnect, a consume loop): `warn`, and `error` once,
 * when it has been failing for `afterMs`. A success ends the outage, and so does a quiet spell of `afterMs` without a
 * failure (some sources report errors but never their recovery), so the next one can alert again.
 */
export class OutageLevel {
  private since: number | undefined;
  private last = 0;
  private alerted = false;

  constructor(
    private readonly afterMs = OUTAGE_ERROR_AFTER_MS,
    private readonly now: () => number = () => Date.now(),
  ) {}

  failed(): 'warn' | 'error' {
    const at = this.now();
    if (this.since !== undefined && at - this.last >= this.afterMs)
      this.recovered();
    this.since ??= at;
    this.last = at;
    if (this.alerted || at - this.since < this.afterMs) return 'warn';
    this.alerted = true;
    return 'error';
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

/**
 * Whether a connection a person names for a schedule is one of that app which they may use: an org connection or their
 * own personal one. False for every other, so another person's answers like one that does not exist. Rejects when the
 * question cannot be answered (`ConnectionUncheckedError`), so nothing is stored.
 */
export interface ConnectionAccess {
  usable(
    authorization: string,
    app: string,
    instanceId: string,
  ): Promise<boolean>;
  /** The app of a connection the person may use; null when they may use none by that id. Rejects as `usable` does. */
  appOf(authorization: string, instanceId: string): Promise<string | null>;
}

/** The connection could not be checked just now: not a "no". `cause` says why, for the log. */
export class ConnectionUncheckedError extends Error {
  constructor(cause: string) {
    super(`Connection check failed: ${cause}`);
    this.name = 'ConnectionUncheckedError';
  }
}

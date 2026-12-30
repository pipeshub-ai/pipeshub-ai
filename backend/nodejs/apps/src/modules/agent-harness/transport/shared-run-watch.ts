/** Who asks to watch a run that is not theirs, live. */
export interface SharedRunWatch {
  orgId: string;
  sessionId: string;
  runId: string;
  /** Who asks. */
  viewerId: string;
  /** Whose run it is. */
  actorId: string;
}

/** Whether `watch` may be told the run live; false: the run reads to them as one that does not exist. */
export type SharedRunWatchPolicy = (watch: SharedRunWatch) => Promise<boolean>;

let policy: SharedRunWatchPolicy | undefined;

/**
 * Sets the build's rule for watching another person's run live, once at startup; undefined clears it. Without one,
 * every participant the session shows the run to may watch it, as its shared view.
 */
export function setSharedRunWatch(
  next: SharedRunWatchPolicy | undefined,
): SharedRunWatchPolicy | undefined {
  const previous = policy;
  policy = next;
  return previous;
}

/** Whether another participant may watch the run live. A rule that fails says no. */
export async function maySharedWatch(watch: SharedRunWatch): Promise<boolean> {
  if (policy === undefined) return true;
  try {
    return await policy(watch);
  } catch {
    return false;
  }
}

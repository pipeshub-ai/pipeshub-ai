/**
 * Who to tell that outbox rows were committed in this process: the dispatchers subscribe here, so a store can wake them
 * without importing the dispatcher (which imports the stores).
 */
const listeners = new Set<() => void>();

/** Calls `listener` after every committed append; the returned function unsubscribes. */
export function onOutboxAppended(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function outboxAppended(): void {
  for (const listener of listeners) listener();
}

/** What a wake needs of a MongoDB session: to hear when it ends. */
interface EndingSession {
  once(event: 'ended', listener: () => void): unknown;
}

const endingSessions = new WeakSet<EndingSession>();

/**
 * MongoDB: wakes the dispatchers once rows written with `session` can be claimed, which is when its transaction ended
 * (once per session, however many rows it wrote); without a session, now. A session never ended leaves them to the poll.
 */
export function outboxAppendedWith(
  session: EndingSession | null | undefined,
): void {
  if (!session) return outboxAppended();
  // a handle that cannot say when it ends (a test's fake) leaves the rows to the poll
  if (typeof session.once !== 'function') return;
  if (endingSessions.has(session)) return;
  endingSessions.add(session);
  session.once('ended', outboxAppended);
}

import { Logger } from '../services/logger.service';

/**
 * Work that must follow a commit and never a rollback, for the document store's transactions (the PostgreSQL unit has its
 * own, `Tx.afterCommit`). A write made in a transaction registers its follow-up against the transaction's session; the
 * unit of work runs them once the transaction has committed, and drops them when it aborts or is run again.
 */
type Session = object;
const pending = new WeakMap<Session, Array<() => Promise<void>>>();

/** True for a session that is in the middle of a transaction (so the work has to wait for its end). */
export const inTransaction = (session: unknown): session is Session =>
  typeof session === 'object' &&
  session !== null &&
  (session as { inTransaction?: () => boolean }).inTransaction?.() === true;

/** Runs `fn` at the commit of the session's transaction, or now when there is none. */
export async function afterCommit(
  session: unknown,
  fn: () => Promise<void>,
): Promise<void> {
  if (!inTransaction(session)) {
    await fn();
    return;
  }
  const list = pending.get(session) ?? [];
  list.push(fn);
  pending.set(session, list);
}

/** An attempt starts (or is run again): what an earlier attempt registered is dropped. */
export function discardAfterCommit(session: Session): void {
  pending.delete(session);
}

/** The transaction committed: runs what it registered. A failure is logged, the commit stands. */
export async function runAfterCommit(session: Session): Promise<void> {
  const list = pending.get(session) ?? [];
  pending.delete(session);
  for (const fn of list) {
    try {
      await fn();
    } catch (error) {
      // The type only: a store or driver error's text can carry key names or values.
      Logger.getInstance({ service: 'AfterCommit' }).warn(
        'after_commit.failed',
        { error_type: error instanceof Error ? error.name : typeof error },
      );
    }
  }
}

/** Commits a transaction the caller opened itself, then runs what its writes registered for after the commit. */
export async function commitAndFollowUp(session: {
  commitTransaction(): Promise<unknown>;
}): Promise<void> {
  await session.commitTransaction();
  await runAfterCommit(session);
}

/** Aborts a transaction the caller opened itself and drops what its writes registered for after the commit. */
export async function abortAndDiscard(session: {
  abortTransaction(): Promise<unknown>;
}): Promise<void> {
  discardAfterCommit(session);
  await session.abortTransaction();
}

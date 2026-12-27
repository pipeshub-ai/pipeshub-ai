import { isLockTimeout } from '../../../../../libs/repositories/errors';
import type { Tx } from '../../../../../libs/repositories/uow';
import { Logger } from '../../../../../libs/services/logger.service';
import { inShortTransaction } from './turn-run';
import { LeaseLostError, type RunHold } from './run-lease';

const logger = Logger.getInstance({ service: 'Turn writes' });

const refused = (hold: RunHold): LeaseLostError => {
  logger.warn('A turn wrote nothing: another run has its chat', {
    runId: hold.runId,
  });
  return new LeaseLostError(hold.runId);
};

/**
 * Runs a terminal write only while the run still holds its chat. Where the store has transactions the renew and `fn`
 * share one; on a standalone MongoDB they are sequential and a takeover between them is accepted. Given the caller's
 * unit (`outer`), both join it, so they commit or roll back with the caller's other writes.
 */
export async function fencedWrite<T>(
  hold: RunHold,
  fn: (tx: Tx | null) => Promise<T>,
  outer?: Tx | null,
): Promise<T> {
  if (outer) {
    if (!(await hold.renew(outer))) throw refused(hold);
    return fn(outer);
  }
  const write = (): Promise<T> =>
    inShortTransaction(async (tx) => {
      if (!(await hold.renew(tx))) throw refused(hold);
      return fn(tx);
    });
  try {
    return await write();
  } catch (error: unknown) {
    // A row was held too long by another write (a redaction of the chat): once more, or the turn's answer is lost.
    if (!isLockTimeout(error)) throw error;
    return write();
  }
}

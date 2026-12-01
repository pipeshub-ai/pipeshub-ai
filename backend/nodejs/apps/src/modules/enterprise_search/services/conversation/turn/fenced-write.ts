import type { Tx } from '../../../../../libs/repositories/uow';
import { inShortTransaction } from './turn-run';
import { LeaseLostError, type LeaseHandle } from './run-lease';

/**
 * Runs a terminal write only while the run still holds its lease. Where the store has transactions the renew and `fn`
 * share one; on a standalone MongoDB they are sequential and a takeover between them is accepted.
 */
export async function fencedWrite<T>(
  lease: LeaseHandle,
  fn: (tx: Tx | null) => Promise<T>,
): Promise<T> {
  return inShortTransaction(async (tx) => {
    if (!(await lease.renew(tx))) throw new LeaseLostError(lease.runId);
    return fn(tx);
  });
}

import type { Tx } from '../../../../../libs/repositories/uow';
import { inShortTransaction } from './turn-run';
import { LeaseLostError, type LeaseHandle } from './run-lease';

/**
 * Runs a terminal write only while the run still holds its lease. Where the store has transactions the renew and `fn`
 * share one; on a standalone MongoDB they are sequential and a takeover between them is accepted. Given the caller's
 * unit (`outer`), both join it, so they commit or roll back with the caller's other writes.
 */
export async function fencedWrite<T>(
  lease: LeaseHandle,
  fn: (tx: Tx | null) => Promise<T>,
  outer?: Tx | null,
): Promise<T> {
  if (outer) {
    if (!(await lease.renew(outer))) throw new LeaseLostError(lease.runId);
    return fn(outer);
  }
  return inShortTransaction(async (tx) => {
    if (!(await lease.renew(tx))) throw new LeaseLostError(lease.runId);
    return fn(tx);
  });
}

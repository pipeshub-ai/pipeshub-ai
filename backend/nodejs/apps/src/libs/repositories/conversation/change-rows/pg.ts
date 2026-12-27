/**
 * Change rows on PostgreSQL: appended to the shared outbox in the unit of the write that caused them, so they commit or
 * roll back with it.
 */
import type { Tx as PgKernelTx } from '../../../db';
import { PgTx } from '../../pg';
import { PgOutboxRepository } from '../../outbox/pg';
import { changeEvents } from '../changes';
import type { ConversationChange } from '../types';

const outbox = new PgOutboxRepository();

/** Appends the change rows in unit `k`: one statement for every row of the write, however many conversations it changed. */
export async function appendPgChanges(
  k: PgKernelTx,
  changes: readonly ConversationChange[],
): Promise<void> {
  await outbox.appendMany(changeEvents(changes), new PgTx(k));
}

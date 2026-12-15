/**
 * Change rows on MongoDB: appended to the shared outbox in the write's own transaction, queued with the transaction's
 * other writes where the server batches them (`transactionWrites`).
 */
import type { ClientSession } from 'mongoose';
import { OutboxEvent } from '../../outbox/schema/outbox.schema';
import { outboxAppendedWith } from '../../outbox/wake';
import { transactionWrites } from '../../agent-harness/transaction-writes/mongo';
import { MongoUnitOfWork, sessionOf } from '../../mongo';
import { isReplicaSet } from '../../../utils/replica-set';
import type { Tx } from '../../uow';
import { changeEvents } from '../changes';
import type { ConversationChange } from '../types';
import { Logger } from '../../../services/logger.service';

const logger = new Logger({ service: 'conversation-change-rows' });

/**
 * Appends the change rows in `session`'s transaction. With none (a standalone server), the write before them is
 * already committed: a failed append is logged, not thrown, so its caller never reports a saved write as failed (an
 * edit would then skip putting the old question back). The reconciliation repairs a lost row, as after a crash.
 */
export async function appendChanges(
  changes: readonly ConversationChange[],
  session: ClientSession | null | undefined,
): Promise<void> {
  if (session) return appendIn(changes, session);
  try {
    await appendIn(changes, null);
  } catch (error) {
    logger.warn('conversation_changes.append_failed', {
      changes: changes.length,
      errorType: error instanceof Error ? error.name : typeof error,
    });
  }
}

async function appendIn(
  changes: readonly ConversationChange[],
  session: ClientSession | null,
): Promise<void> {
  const events = changeEvents(changes);
  if (events.length === 0) return;
  // One command for the whole write, however many conversations it changed.
  await transactionWrites.insert(session ?? null, OutboxEvent, events, () =>
    OutboxEvent.insertMany(events, {
      ordered: true,
      ...(session ? { session } : {}),
    }),
  );
  // This process's dispatchers take the rows at once; another process hears of them through its insert stream or poll.
  outboxAppendedWith(session);
}

/**
 * Runs a write and its change rows in one transaction: the caller's, else one of its own on a replica set. A
 * standalone server has no transactions, so there they are applied one after the other, as every other write there
 * is; a crash between them loses the row, which the reconciliation of what the rows feed repairs.
 */
export async function inChangeUnit<T>(
  tx: Tx | undefined,
  fn: (tx: Tx | undefined) => Promise<T>,
): Promise<T> {
  if (sessionOf(tx) !== undefined || !isReplicaSet()) return fn(tx);
  return new MongoUnitOfWork(true).run((own) => fn(own));
}

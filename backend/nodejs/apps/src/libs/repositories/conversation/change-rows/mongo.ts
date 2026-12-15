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

const logger = new Logger({ service: 'conversation-repository' });

/**
 * Appends the change rows in `session`'s transaction. Without one (a standalone server) the write before them has
 * already committed: a row that cannot be written is logged and skipped, so the caller's work after the write (cleanup,
 * an erasure request) still runs, and the reconciliation of what the rows feed repairs the missed notification.
 */
export async function appendChanges(
  changes: readonly ConversationChange[],
  session: ClientSession | null | undefined,
): Promise<void> {
  const events = changeEvents(changes);
  if (events.length === 0) return;
  // One command for the whole write, however many conversations it changed.
  const append = transactionWrites.insert(
    session ?? null,
    OutboxEvent,
    events,
    () =>
      OutboxEvent.insertMany(events, {
        ordered: true,
        ...(session ? { session } : {}),
      }),
  );
  if (session) await append;
  else {
    const written = await append.then(
      () => true,
      (error: unknown) => {
        // The error's class only: a driver's message can quote the document.
        logger.warn('conversation_changes.append_skipped', {
          reason: 'outbox_write_failed',
          error_class: errorClassOf(error),
          change_rows: events.length,
        });
        return false;
      },
    );
    if (!written) return;
  }
  // This process's dispatchers take the rows at once; another process hears of them through its insert stream or poll.
  outboxAppendedWith(session);
}

const errorClassOf = (error: unknown): string =>
  (error instanceof Error ? error.name : 'unknown')
    .replace(/([a-z0-9])([A-Z])/g, '$1_$2')
    .replace(/[^A-Za-z0-9]+/g, '_')
    .toLowerCase();

/**
 * Runs a write and its change rows in one transaction: the caller's, else one of its own on a replica set. A
 * standalone server has no transactions, so there they are applied one after the other, as every other write there
 * is; a crash or a failed append between them loses the row (`appendChanges`), which the reconciliation of what the
 * rows feed repairs.
 */
export async function inChangeUnit<T>(
  tx: Tx | undefined,
  fn: (tx: Tx | undefined) => Promise<T>,
): Promise<T> {
  if (sessionOf(tx) !== undefined || !isReplicaSet()) return fn(tx);
  return new MongoUnitOfWork(true).run((own) => fn(own));
}

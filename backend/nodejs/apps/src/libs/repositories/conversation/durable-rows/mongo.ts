/**
 * The durable harness's row writes on MongoDB (`appendDurableRows`): a run's rows, its session's state and its history
 * ledger, in one read and one write of the session (PERF-E2), batched with the transaction's other writes where the
 * server can take them (`transactionWrites`).
 */
import { ClientSession, QueryFilter, Types } from 'mongoose';
import { ChatSession } from '../../../../modules/enterprise_search/schema/chat.session.schema';
import { ChatSessionMessage } from '../../../../modules/enterprise_search/schema/chat.session.message.schema';
import Citation from '../../../../modules/enterprise_search/schema/citation.schema';
import type {
  IChatSessionDocument,
  IChatSessionMessageDocument,
  IMessage,
} from '../../../../modules/enterprise_search/types/conversation.interfaces';
import { storedForm } from '../../../../modules/enterprise_search/utils/utils';
import { transactionWrites } from '../../agent-harness/transaction-writes/mongo';
import { ConflictError } from '../../errors';
import { sessionOf } from '../../mongo';
import { messageOf } from '../row-writer/mongo';
import { appendChanges } from '../change-rows/mongo';
import type { Tx } from '../../uow';
import {
  MAX_CONVERSATION_ERRORS,
  type CitationDto,
  type DurableRows,
  type DurableRowsWrite,
  type DurableRunState,
  type DurableSessionScope,
  type HarnessLedgerDto,
  type MessageDto,
  type NewMessage,
} from '../types';

/** What a durable write sets on the session besides the rows it appends. */
interface SessionWrite {
  $set?: Record<string, unknown>;
  $unset?: Record<string, unknown>;
  $push?: Record<string, unknown>;
}

interface LedgerRow {
  nextSeq?: number;
  harnessLedger?: HarnessLedgerDto | null;
  rev?: number;
}

/** The key a transaction attempt records, with `transactionWrites.own`, for a session it created or bound in its org. */
export const ownedSessionKey = (ref: {
  orgId: string;
  sessionId: string;
}): string => `chatSession:${ref.orgId}/${ref.sessionId}`;

const plainLedger = (ledger: HarnessLedgerDto): HarnessLedgerDto => ({
  seq: ledger.seq,
  digest: ledger.digest,
  ...(ledger.diverged === true ? { diverged: true } : {}),
});

/** The run's durable session, as its actor may write it. */
const durableSessionFilter = (
  ref: { sessionId: string; orgId: string },
  scope: DurableSessionScope,
): QueryFilter<IChatSessionDocument> => ({
  _id: ref.sessionId,
  orgId: ref.orgId,
  // A collaborator's run writes the session admission bound it to (SS2).
  ...(scope.collaborator ? {} : { userId: scope.actorId }),
  ...(scope.agentKey !== undefined
    ? { agentKey: scope.agentKey, sessionType: 'agent' }
    : { sessionType: 'chat' }),
  harnessVersion: 'durable-v1',
  isDeleted: false,
});

const MODEL_FIELDS = [
  'modelKey',
  'modelName',
  'modelProvider',
  'chatMode',
  'modelFriendlyName',
  'reasoningEffort',
] as const;

/** The run's state as a session update: the model field by field, as the legacy save sets it. */
const sessionWriteOf = (state: DurableRunState | undefined): SessionWrite => {
  if (state === undefined) return {};
  const $set: Record<string, unknown> = {};
  for (const field of MODEL_FIELDS) {
    const value = state.modelInfo?.[field];
    if (value != null) $set[`modelInfo.${field}`] = value;
  }
  if (state.lastActivityAt !== undefined)
    $set.lastActivityAt = state.lastActivityAt;
  if (state.status !== undefined) $set.status = state.status;
  if (state.failedRunBy !== undefined)
    $set.failedRunBy = new Types.ObjectId(state.failedRunBy);
  if (typeof state.failReason === 'string') $set.failReason = state.failReason;
  const $unset = state.failReason === null ? { failReason: 1 } : undefined;
  if (state.appendError === undefined)
    return { $set, ...($unset && { $unset }) };
  const { requestedBy, ...error } = state.appendError;
  return {
    $set,
    ...($unset && { $unset }),
    $push: {
      conversationErrors: {
        $each: [
          {
            ...error,
            timestamp: new Date(),
            ...(requestedBy !== undefined
              ? { requestedBy: new Types.ObjectId(requestedBy) }
              : {}),
          },
        ],
        $slice: -MAX_CONVERSATION_ERRORS,
      },
    },
  };
};

const citationDto = (citation: InstanceType<typeof Citation>): CitationDto => ({
  _id: String(citation._id),
  content: citation.content,
  chunkIndex: citation.chunkIndex,
  citationType: citation.citationType,
  metadata: { ...citation.metadata },
});

/**
 * Appends the rows to the session the scope admits (or, without one, the session of that id in the org) and applies
 * the run's state to it, accounted in the session's ledger (a session with no ledger, one that ran durably before T3,
 * is left for its next admission to re-import). The rows' `seq` follow the session's counter, read in this
 * transaction: a concurrent writer of the session conflicts on its update. They are stored as the legacy row writer
 * stores them (`storedForm`), each with a change stamp from the session's `rev`, which the same write moves past them.
 * `accounted` with its `rev`: the session as the transaction already wrote it, not read again; its counters are used
 * only once that session is found in its org, unless the transaction attempt itself created or bound it
 * (`ownedSessionKey`). Citations are saved after the rows, and only when a session matched.
 */
export async function appendDurableRows(
  ref: { sessionId: string; orgId: string },
  rows: DurableRows,
  write: DurableRowsWrite,
  unit: Tx,
): Promise<MessageDto[] | null> {
  const tx: ClientSession | null = sessionOf(unit) ?? null;
  const known = write.accounted;
  const filter: QueryFilter<IChatSessionDocument> =
    write.scope !== undefined
      ? durableSessionFilter(ref, write.scope)
      : { _id: ref.sessionId, orgId: ref.orgId, isDeleted: { $ne: true } };
  // Counters this transaction attempt took when it created or bound the session are current by construction (a
  // concurrent write of the session conflicts with it), so the session is not read again (PERF-E3). Any other held
  // counters are checked against the session as it stands, and the change stamps follow its current `rev`. An empty
  // append is checked too, since no insert would refuse it on the unique (session, seq) index: one of no rows, and one
  // whose builder returns none, which is known only once it has run. A deletion of a session the attempt holds writes
  // that session too, so it conflicts with the attempt like any other concurrent write.
  const trusted =
    known?.rev !== undefined &&
    transactionWrites.owns(tx, ownedSessionKey(ref)) &&
    !(Array.isArray(rows) && rows.length === 0);
  // In a batch a read does not see the queued writes: the counters and ledger this attempt's own appends left stand in
  // for the session's (none yet: the session as stored, or the counters the bind took).
  const countersKey = `${ownedSessionKey(ref)}\u0000counters`;
  const queued: LedgerRow | undefined =
    tx !== null && transactionWrites.batching(tx)
      ? transactionWrites.recall<LedgerRow>(tx, countersKey)
      : undefined;
  const read = async (): Promise<
    (LedgerRow & { _id: Types.ObjectId; orgId: Types.ObjectId }) | null
  > => {
    const stored = await ChatSession.findOne(
      known !== undefined
        ? { _id: ref.sessionId, orgId: ref.orgId, isDeleted: { $ne: true } }
        : filter,
    )
      .select('+nextSeq +harnessLedger')
      .session(tx)
      .lean();
    const found = stored !== null && queued ? { ...stored, ...queued } : stored;
    if (found === null || known === undefined) return found;
    if ((found.nextSeq ?? 0) !== known.lastSeq) {
      throw new ConflictError(
        'The conversation changed while its run was being saved. Try again.',
      );
    }
    // The ledger the unit holds (a bind may have planned it), at the session's current counters.
    return { ...found, harnessLedger: known.ledger };
  };
  // A second append of this attempt with the counters its first one already used: refused before any row is built.
  if (
    trusted &&
    queued?.nextSeq !== undefined &&
    queued.nextSeq !== known.lastSeq
  )
    throw new ConflictError(
      'The conversation changed while its run was being saved. Try again.',
    );
  const before = trusted
    ? {
        _id: new Types.ObjectId(ref.sessionId),
        orgId: new Types.ObjectId(ref.orgId),
        nextSeq: known.lastSeq,
        harnessLedger: known.ledger,
        rev: known.rev,
      }
    : await read();
  if (before === null) return null;
  const citations =
    'build' in rows
      ? rows.citations.map(
          ({ id, ...fields }) =>
            new Citation(id !== undefined ? { ...fields, _id: id } : fields),
        )
      : [];
  const messages: ReadonlyArray<NewMessage> =
    'build' in rows ? rows.build(citations.map(citationDto)) : rows;
  if (trusted && messages.length === 0) {
    const current =
      tx !== null && transactionWrites.batching(tx)
        ? (queued?.nextSeq ?? known.lastSeq)
        : ((
            await ChatSession.findOne({ _id: ref.sessionId, orgId: ref.orgId })
              .select('+nextSeq')
              .session(tx)
              .lean()
          )?.nextSeq ?? 0);
    if (current !== known.lastSeq) {
      throw new ConflictError(
        'The conversation changed while its run was being saved. Try again.',
      );
    }
  }
  const nextSeq = before.nextSeq ?? 0;
  const rev = before.rev ?? 0;
  const stored = messages.map(
    (message, index) =>
      new ChatSessionMessage({
        ...storedForm(message as IMessage),
        sessionId: before._id,
        orgId: before.orgId,
        seq: nextSeq + index + 1,
        changeRev: rev + index + 1,
      }) as IChatSessionMessageDocument,
  );
  // As a read of them gives them: the ledger digests what a later import reads.
  const asRead = stored.map(
    (message) =>
      message.toObject({ flattenMaps: true }) as IMessage & { seq: number },
  );
  const ledger = before.harnessLedger
    ? write.ledgerAfter(plainLedger(before.harnessLedger), nextSeq, asRead)
    : null;
  if (tx !== null)
    transactionWrites.keep(tx, countersKey, {
      nextSeq: nextSeq + stored.length,
      rev: rev + stored.length,
      harnessLedger: ledger ?? before.harnessLedger,
    } satisfies LedgerRow);
  if (stored.length > 0) {
    await transactionWrites
      .insert(tx, ChatSessionMessage, stored, () =>
        ChatSessionMessage.insertMany(stored, { ordered: true, session: tx }),
      )
      .catch((error: unknown) => {
        // Held counters another append already used (outside a batch, where none is kept): the unique (session, seq)
        // index refuses them, and the caller is told it may retry, as on every other path.
        if ((error as { code?: unknown }).code === 11000)
          throw new ConflictError(
            'The conversation changed while its run was being saved. Try again.',
          );
        throw error;
      });
    // Queued with the rows: no round trip of its own where the server batches the transaction's writes.
    await appendChanges(
      [
        {
          orgId: String(before.orgId),
          sessionId: String(before._id),
          kind: 'messages.added',
          messageIds: stored.map((row) => String(row._id)),
        },
      ],
      tx,
    );
  }
  const sessionWrite = sessionWriteOf(write.state);
  const $set = {
    ...sessionWrite.$set,
    ...(ledger !== null ? { harnessLedger: ledger } : {}),
  };
  // The stamps the rows took, as the legacy row writer takes them with their `seq`.
  const $inc =
    stored.length > 0 ? { nextSeq: stored.length, rev: stored.length } : {};
  const update = {
    ...(Object.keys($inc).length > 0 ? { $inc } : {}),
    ...(Object.keys($set).length > 0 ? { $set } : {}),
    ...(sessionWrite.$unset !== undefined
      ? { $unset: sessionWrite.$unset }
      : {}),
    ...(sessionWrite.$push !== undefined ? { $push: sessionWrite.$push } : {}),
  };
  // A string: the id-filter guard takes no other form, and the model casts it.
  const own = { _id: before._id, orgId: String(before.orgId) };
  await transactionWrites.update(
    tx,
    ChatSession,
    { name: 'updateOne', filter: own, update },
    () => ChatSession.updateOne(own, update, { session: tx ?? undefined }),
  );
  if (citations.length > 0) {
    // Alone (MongoDB before 8), each is saved as the legacy save saved it.
    await transactionWrites.insert(tx, Citation, citations, () =>
      Promise.all(citations.map((citation) => citation.save({ session: tx }))),
    );
  }
  return stored.map(messageOf);
}

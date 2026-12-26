import type { ClientSession } from 'mongoose';
import type { SealedContent } from '../../../../modules/agent-harness/domain/data-protection';
import type { PayloadRef } from '../../../../modules/agent-harness/domain/journal';
import type {
  JournalRecordIndex,
  JournalRecordRef,
  StoredEventContent,
} from '../../../../modules/agent-harness/ports/journal-record-index';
import type { Tx } from '../../uow';
import { asMongoSession, MAJORITY_WRITE } from '../durable-transaction/mongo';
import {
  AgentJournalPayloadModel,
  SessionEventModel,
  SessionStreamCounterModel,
} from '../journal/schema/journal.schema';
import { mongoPayloadId } from '../payload-store/mongo';
import {
  AgentJournalRecordRefModel,
  type JournalRecordRefDocument,
  recordRefId,
} from './schema/journal-record-index.schema';

const refOf = (doc: JournalRecordRefDocument): JournalRecordRef => ({
  recordId: doc.recordId,
  sessionId: doc.sessionId,
  streamId: doc.streamId,
  runId: doc.runId,
  seq: doc.lastSeq,
});

/** The journal's record index on MongoDB (`agentJournalRecordRefs`) and the content rewrite of `sessionEvents`. */
export class MongoJournalRecordIndex implements JournalRecordIndex<Tx> {
  async record(
    orgId: string,
    refs: readonly JournalRecordRef[],
    txHandle?: Tx | ClientSession,
  ): Promise<void> {
    if (refs.length === 0) return;
    const tx = asMongoSession(txHandle);
    await AgentJournalRecordRefModel.bulkWrite(
      refs.map((ref) => ({
        updateOne: {
          filter: { _id: recordRefId(orgId, ref) },
          update: {
            $setOnInsert: {
              orgId,
              recordId: ref.recordId,
              sessionId: ref.sessionId,
              streamId: ref.streamId,
              runId: ref.runId,
            },
            // A later event's seq always moves it: the write an appender makes is one a concurrent forget waits for.
            $max: { lastSeq: ref.seq },
          },
          upsert: true,
        },
      })),
      tx !== undefined
        ? { session: tx, ordered: false }
        : { ordered: false, ...MAJORITY_WRITE },
    );
  }

  async find(
    orgId: string,
    recordIds: readonly string[],
  ): Promise<JournalRecordRef[]> {
    if (recordIds.length === 0) return [];
    const docs = await AgentJournalRecordRefModel.find({
      orgId,
      recordId: { $in: [...recordIds] },
    })
      .read('primary')
      .lean();
    return docs.map(refOf);
  }

  async forget(
    orgId: string,
    streamId: string,
    refs: readonly Pick<JournalRecordRef, 'recordId' | 'runId'>[],
    throughSeq: number,
  ): Promise<void> {
    if (refs.length === 0) return;
    await AgentJournalRecordRefModel.deleteMany(
      {
        _id: {
          $in: refs.map((ref) => recordRefId(orgId, { ...ref, streamId })),
        },
        orgId,
        lastSeq: { $lte: throughSeq },
      },
      MAJORITY_WRITE,
    );
  }

  async recordIdsAfter(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<{ recordIds: string[]; next: string | null }> {
    const docs = await AgentJournalRecordRefModel.find(
      after === null ? { orgId } : { orgId, recordId: { $gt: after } },
      { _id: 0, recordId: 1 },
    )
      .sort({ recordId: 1, streamId: 1 })
      .limit(limit)
      .lean();
    const recordIds = [...new Set(docs.map((d) => d.recordId))];
    const last = docs[docs.length - 1]?.recordId;
    return {
      recordIds,
      next: docs.length === limit && last !== undefined ? last : null,
    };
  }

  async unindexedStreams(orgId: string, limit: number): Promise<string[]> {
    const docs = await SessionStreamCounterModel.find(
      { orgId, refsIndexed: { $ne: true } },
      { _id: 0, streamId: 1 },
    )
      .limit(limit)
      .read('primary')
      .lean();
    return docs.map((d) => d.streamId);
  }

  async markIndexed(orgId: string, streamId: string): Promise<void> {
    await SessionStreamCounterModel.updateOne(
      { orgId, streamId },
      { $set: { refsIndexed: true } },
      MAJORITY_WRITE,
    );
  }

  async rewrite(
    txHandle: Tx | ClientSession,
    orgId: string,
    event: { streamId: string; seq: number },
    was: StoredEventContent,
    next: { sealed: SealedContent } | { payloadRef: PayloadRef },
  ): Promise<boolean> {
    const session = asMongoSession(txHandle);
    const written = await SessionEventModel.collection.updateOne(
      {
        orgId,
        streamId: event.streamId,
        seq: event.seq,
        erased: { $ne: true },
        ...(was.ct !== undefined ? { 'sealed.ct': was.ct } : {}),
        ...(was.payloadHash !== undefined
          ? { 'payloadRef.hash': was.payloadHash }
          : {}),
      },
      { $set: next },
      { session },
    );
    return written.matchedCount === 1;
  }

  async markRewritten(
    orgId: string,
    streamId: string,
    runId: string,
    txHandle?: Tx | ClientSession,
  ): Promise<void> {
    const session =
      txHandle === undefined ? undefined : asMongoSession(txHandle);
    // In a transaction its writes take the transaction's concern; on their own, a majority's.
    const write = session === undefined ? MAJORITY_WRITE : { session };
    const [top] = await SessionEventModel.collection
      .find(
        { orgId, runId, rev: { $exists: true } },
        { projection: { _id: 0, rev: 1 }, ...(session ? { session } : {}) },
      )
      .sort({ rev: -1 })
      .limit(1)
      .toArray();
    const carried = typeof top?.rev === 'number' ? top.rev : 0;
    // One atomic step on the stream's counter: every stamp is a value no other stamp of the stream gets.
    const counter =
      (await SessionStreamCounterModel.collection.findOneAndUpdate(
        { orgId, streamId },
        [
          {
            $set: {
              rev: { $add: [{ $max: [{ $ifNull: ['$rev', 0] }, carried] }, 1] },
            },
          },
        ],
        { returnDocument: 'after', ...write },
      )) as { rev?: number } | null;
    if (typeof counter?.rev !== 'number') return;
    await SessionEventModel.collection.updateMany(
      { orgId, runId },
      [{ $set: { rev: { $max: [{ $ifNull: ['$rev', 0] }, counter.rev] } } }],
      write,
    );
  }

  async dropPayloads(
    txHandle: Tx | ClientSession,
    orgId: string,
    refs: readonly string[],
  ): Promise<void> {
    const ids = refs.flatMap((ref) => {
      const id = mongoPayloadId(orgId, ref);
      return id === null ? [] : [id];
    });
    if (ids.length === 0) return;
    await AgentJournalPayloadModel.deleteMany(
      { _id: { $in: ids }, orgId },
      { session: asMongoSession(txHandle) },
    );
  }
}

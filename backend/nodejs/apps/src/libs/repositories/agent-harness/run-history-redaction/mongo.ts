import { type ClientSession } from 'mongoose';
import {
  HISTORY_FIELDS,
  type RunHistoryRedactionStore,
  type StoredHistoryFields,
  type StoredRunHistory,
} from '../../../../modules/agent-harness/ports/run-history-redaction';
import type { Tx } from '../../uow';
import type { ConversationRepository } from '../../conversation/types';
import { MongoConversationRepository } from '../../conversation/mongo';
import { REDACT_PAGE } from '../../conversation/record-redaction';
import { asMongoSession } from '../durable-transaction/mongo';
import {
  AgentAdmissionReceiptModel,
  AgentRunModel,
} from '../execution/schema/execution.schema';
import { AgentMemoryModel } from '../memory/schema/memory.schema';

const pages = <T>(list: readonly T[]): T[][] => {
  const out: T[][] = [];
  for (let i = 0; i < list.length; i += REDACT_PAGE)
    out.push(list.slice(i, i + REDACT_PAGE));
  return out;
};

/** A history field as stored or absent, as a filter: an absent one must still be absent. */
const unchanged = (before: StoredHistoryFields): Record<string, unknown> =>
  Object.fromEntries(
    HISTORY_FIELDS.map((field) => [
      `input.${field}`,
      before[field] === undefined ? { $exists: false } : before[field],
    ]),
  );

/** A run document's paths as its admission receipt holds them (`result.run`). */
const prefixed = <T>(fields: Record<string, T>): Record<string, T> =>
  Object.fromEntries(
    Object.entries(fields).map(([path, value]) => [
      `result.run.${path}`,
      value,
    ]),
  );

/** `RunHistoryRedactionStore` on MongoDB: `chatSessionMessages` and `citations`, `agentRuns`, `agentMemories`. */
export class MongoRunHistoryRedactionStore implements RunHistoryRedactionStore<
  Tx | ClientSession
> {
  /** The conversation repository of the same store: the reads that find a record's rows go through it. */
  constructor(
    private readonly conversations: Pick<
      ConversationRepository,
      'rowsNamingRecords'
    > = new MongoConversationRepository(),
  ) {}

  namingRows(
    orgId: string,
    recordIds: readonly string[],
  ): Promise<{ rowIds: string[]; sessionIds: string[] }> {
    // Conversations are read through their repository (the write seam), not here.
    return this.conversations.rowsNamingRecords(orgId, recordIds);
  }

  async runsWithHistory(
    orgId: string,
    sessionIds: readonly string[],
  ): Promise<StoredRunHistory[]> {
    const out: StoredRunHistory[] = [];
    for (const page of pages(sessionIds)) {
      const runs = await AgentRunModel.find(
        {
          orgId,
          sessionId: { $in: page },
          $or: [
            { 'input.historyRef': { $exists: true } },
            { 'input.historySealed': { $exists: true } },
            { 'input.previousConversations.0': { $exists: true } },
          ],
        },
        {
          runId: 1,
          sessionId: 1,
          ...Object.fromEntries(HISTORY_FIELDS.map((f) => [`input.${f}`, 1])),
        },
      ).lean();
      for (const run of runs) {
        const input = ((run as { input?: unknown }).input ?? {}) as Record<
          string,
          unknown
        >;
        const history: StoredHistoryFields = {};
        for (const field of HISTORY_FIELDS)
          if (input[field] !== undefined) history[field] = input[field];
        out.push({ runId: run.runId, sessionId: run.sessionId, history });
      }
    }
    return out;
  }

  async replaceHistory(
    tx: Tx | ClientSession,
    orgId: string,
    runId: string,
    before: StoredHistoryFields,
    after: StoredHistoryFields,
  ): Promise<boolean> {
    const $set: Record<string, unknown> = {};
    const $unset: Record<string, ''> = {};
    for (const field of HISTORY_FIELDS) {
      if (after[field] !== undefined) $set[`input.${field}`] = after[field];
      else if (before[field] !== undefined) $unset[`input.${field}`] = '';
    }
    const update = {
      ...(Object.keys($set).length > 0 ? { $set } : {}),
      ...(Object.keys($unset).length > 0 ? { $unset } : {}),
    };
    const session = asMongoSession(tx);
    // The driver's write: a cast through the schema would rewrite the mixed input.
    const run = (await AgentRunModel.collection.findOneAndUpdate(
      { orgId, runId, ...unchanged(before) },
      update,
      { session, projection: { _id: 0, sessionId: 1 } },
    )) as { sessionId?: unknown } | null;
    if (run === null) return false;
    // The admission receipt keeps the run's input for a retried admit: it gets the same history, its key and
    // payload hash as they were, so the retry still resolves to this admission. Only a receipt that kept the input: one
    // that left it out (a collaborator's queued turn) is given no history.
    await AgentAdmissionReceiptModel.collection.updateMany(
      {
        'result.sessionId': run.sessionId,
        'result.run.runId': runId,
        'result.run.input': { $type: 'object' },
      },
      {
        ...(Object.keys($set).length > 0 ? { $set: prefixed($set) } : {}),
        ...(Object.keys($unset).length > 0 ? { $unset: prefixed($unset) } : {}),
      },
      { session },
    );
    return true;
  }

  async memoriesNaming(
    orgId: string,
    recordIds: readonly string[],
    runIds: readonly string[],
    sessionIds: readonly string[],
  ): Promise<string[]> {
    const found = await AgentMemoryModel.find(
      {
        orgId,
        $or: [
          { 'label.sources.recordId': { $in: [...recordIds] } },
          ...(runIds.length > 0 ? [{ runId: { $in: [...runIds] } }] : []),
          ...(sessionIds.length > 0
            ? [
                {
                  sessionId: { $in: [...sessionIds] },
                  'label.complete': { $ne: true },
                },
              ]
            : []),
        ],
      },
      { memoryId: 1 },
    ).lean();
    return found.map((m) => m.memoryId);
  }
}
